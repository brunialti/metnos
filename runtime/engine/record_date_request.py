"""Honor explicit date roles at the boundary between two plan steps."""
from datetime import datetime

from detection_lexicon import mapping, match_any
from messages import get as _msg
from record_dates import ObservedDates, chat_date, date_fields, date_role, instant


CHOICE = "_record_date_choice"
_CONCEPT = "record.date_role"
_MODIFICATION_FIELD = "mtime"


def operands(schema):
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict):
        return None
    kinds = {name: spec.get("semantic_type") for name, spec in properties.items()
             if isinstance(spec, dict)}
    selector = next((name for name, kind in kinds.items() if kind == "record_date_selector"), None)
    bound_field = next((name for name, kind in kinds.items() if kind == "record_date_bound_field"), None)
    if not (selector or bound_field):
        return None
    bounds = tuple(name for name, kind in kinds.items() if kind == "record_modified_date_bound")
    return {"selector": selector, "bound_field": bound_field, "bounds": bounds if bound_field else ()}


def requested_role(query):
    matches = {role for role, forms in mapping(_CONCEPT).items() if match_any(forms, query)}
    return matches.pop() if len(matches) == 1 else None


def resolve(operand, args, wanted, source):
    """Use the real rows and producer types, without changing the saved plan."""
    rows = args.get("entries")
    if not isinstance(rows, list) or not rows:
        return None
    observed = ObservedDates({"field_roles": source.get("entry_field_roles"),
                              "request_instant": args.get("request_instant")})
    declared = [field for field in observed.fields if any(
        isinstance(row, dict) and row.get(field) not in (None, "") for row in rows[:200])]
    fields = dict(date_fields(rows, declared))
    selector = operand.get("selector")
    selected = args.get(selector)
    use_selector = isinstance(selected, str) and (date_role(selected) or selected in fields)
    use_bounds = any(args.get(name) for name in operand.get("bounds", ()))
    if not (use_selector or use_bounds):
        return None
    default = selected if use_selector else _MODIFICATION_FIELD
    original = fields.get(default) or date_role(default)
    if fields.get(default) == wanted:
        field = default
    else:
        field = next((name for name, role in fields.items() if role == wanted), None)
        if field is None:
            specific = {name: role for name, role in fields.items() if role != "dated"}
            field = default if default in fields else next(
                (name for name, role in specific.items() if role == original), None)
            if field is None and (len(fields) == 1 or specific):
                field = next(iter(fields))
    if field is not None:
        if use_selector:
            args[selector] = field
        if use_bounds and field != _MODIFICATION_FIELD:
            args[operand["bound_field"]] = field
    return {"requested": wanted, "field": field, "used": fields.get(field)}


def label(role):
    match role:
        case "created":
            return _msg("MSG_RECORD_DATE_CREATED")
        case "modified":
            return _msg("MSG_RECORD_DATE_MODIFIED")
        case "dated":
            return _msg("MSG_RECORD_DATE_OTHER")
    raise KeyError(role)


def display(value):
    seconds = instant(value)
    if seconds is None:
        return value
    moment = datetime.fromtimestamp(seconds, ObservedDates({}).zone)
    return chat_date(moment) + moment.strftime(" %H:%M:%S")


def notice(choice):
    wanted = label(choice["requested"])
    if not choice["used"]:
        return _msg("MSG_RECORD_DATE_UNAVAILABLE", wanted=wanted)
    used = label(choice["used"])
    if choice["requested"] == choice["used"]:
        return _msg("MSG_RECORD_DATE_USED", used=used)
    return _msg("MSG_RECORD_DATE_FALLBACK", wanted=wanted, used=used)


def ask(tool, args, choice):
    return {"ok": False, "decision": "needs_inputs", "needs_inputs": {
        "title": _msg("MSG_RECORD_DATE_CHOICE_TITLE"),
        "dialog": [{"var": "decision", "prompt": _msg(
            "MSG_RECORD_DATE_CHOICE_PROMPT", wanted=label(choice["requested"]),
            used=label(choice["used"])), "schema": {"kind": "choice", "choices": [
                {"label": _msg("MSG_RECORD_DATE_CHOICE_YES", used=label(choice["used"])),
                 "value": "approve"},
                {"label": _msg("MSG_RECORD_DATE_CHOICE_NO"), "value": "decline"},
            ]}}],
        "on_complete": {"type": "gate_dispatch", "on_approve": {"tool": tool, "args": args}},
        "timeout_s": 3600,
    }}
