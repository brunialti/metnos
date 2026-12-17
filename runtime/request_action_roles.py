"""Match signed destinations and targets to the asserted part of the request."""
from __future__ import annotations

import re
from dataclasses import replace
from email.utils import parseaddr
from pathlib import PurePath

from args_extractor import _EMAIL_RE, _extract_emails, _extract_paths
from detection_lexicon import phrase_spans
from naming_grammar import parse_name
from request_action_authority import _file_values, _mask, _object_matches, _phrases, _sources
from request_grounding import _path_key, _says_path


def _slots(data, selector, path=()):
    if isinstance(data, list):
        for i, row in enumerate(data):
            yield from _slots(row, selector, (*path, i))
    elif not selector:
        if data is not None and data is not False and data != "":
            yield path, data
    elif isinstance(data, dict) and selector[0] in data:
        yield from _slots(data[selector[0]], selector[1:], (*path, selector[0]))


def _readings():
    """Only observations from identified readers, never arbitrary plan values."""
    history, catalog, _ = _sources.get()
    for step in history:
        if not getattr(step, "ok", False) or getattr(step, "kind", "live") not in {"live", "done"} or step.tool not in catalog:
            continue
        name = parse_name(step.tool)
        if not name or name.verb not in {"read", "find"}:
            continue
        result = step.result or {}
        for row in result.get("entries") or [result]:
            if isinstance(row, dict) and row.get("ok") is not False:
                yield name, step, row


def reading_source(source):
    readers = {}
    for name, step, _ in _readings():
        readers[id(step)] = (step, name)
    items = list(readers.values())
    selected = [(s, name) for s, name in items if s.tool == source] or items
    if not selected:
        return "", "", ()
    step, name = selected[0]
    kinds = {"files": "MSG_ACTION_ROLE_DOC" if name.verb == "read" else "MSG_ACTION_ROLE_NAME",
             "messages": "MSG_ACTION_ROLE_MAIL", "urls": "MSG_ACTION_ROLE_PAGE",
             "contacts": "MSG_ACTION_ROLE_REGISTER", "persons": "MSG_ACTION_ROLE_REGISTER"}
    same = all(s.tool == step.tool for s, _ in selected)
    key = kinds.get(name.obj) if same else None
    return step.tool if same else "", key or "MSG_ACTION_ROLE_SOURCE", [s for s, _ in selected]


def _named(value, text):
    return bool(value and re.search(r"(?<![\w./@+-])" + re.escape(str(value)) +
                                    r"(?![\w./@+-])", text, re.I))


def _linked(text, link):
    """Only the value immediately governed by a destination marker."""
    masked = _mask(text)
    other = {"recipient_link": ("copy_link", "hidden_copy_link"), "copy_link": ("hidden_copy_link",)}
    excluded = [span for k in other.get(link, ()) for span in _phrases(k, masked)]
    for start, end in _phrases(link, masked):
        if any(lo <= start < hi for lo, hi in excluded) or _phrases("negation", masked[:end]):
            continue
        yield text[end:].lstrip(" \t:'’")


def _starts(text, value):
    if not isinstance(value, str) or not value:
        return False
    return bool(re.match(re.escape(value) + r"(?=$|\s|[,;!?])", text, re.I))


def _folder_names(text):
    from path_alias import _user_dir_aliases, list_alias_candidates

    for rest in _linked(text, "place_link"):
        for start, end in _phrases("folder_word", rest):
            if not rest[:start].strip():
                rest = rest[end:].lstrip()
                break
        if not rest:
            continue
        if rest[0] in '"“«':
            end = {'"': '"', '“': '”', '«': '»'}[rest[0]]
            rest, close, _ = rest[1:].partition(end)
            if not close or not rest:
                continue
        yield rest
        name = rest.split()[0].casefold()
        if name in (_user_dir_aliases() or {}):
            candidates = list_alias_candidates(name)
            if len(candidates) == 1:
                yield candidates[0]["path"]


def _source_spec(source):
    masked = _mask(source)
    for concept, obj, field in (("file_name_source", "files", "name"),
                                ("document_source", "files", "content"),
                                ("mail_source", "messages", "body"),
                                ("page_source", "urls", "body_text")):
        labels = _phrases(concept, masked)
        if not labels:
            continue
        end = max(hi for _, hi in labels)
        qualifier = source[end:].strip()
        for lo, hi in _phrases("content_link", qualifier):
            if lo == 0:
                qualifier = qualifier[hi:].strip()
                break
        return obj, field, qualifier


def _source_rows(spec, readings):
    """A named record must match as well as the kind of reader."""
    if not spec:
        return
    obj, field, qualifier = spec
    for name, step, row in readings:
        if name.obj != obj or field != "name" and name.verb != "read":
            continue
        if qualifier:
            path = (row.get("metadata") or {}).get("path") or row.get("path") or step.args.get("path")
            labels = (path, PurePath(path).name if isinstance(path, str) else None,
                      row.get("url"), *parseaddr(str(row.get("from") or "")))
            if not any(isinstance(v, str) and qualifier.strip('"“”«»').casefold() == v.casefold()
                       for v in labels):
                continue
        yield step, row, field


def _values(data):
    if isinstance(data, str):
        yield data
    elif isinstance(data, (list, dict)):
        for item in data.values() if isinstance(data, dict) else data:
            yield from _values(item)


def _source_values(step, row, field):
    """Only a complete file can establish that a mailbox is unique."""
    if field == "content":
        meta = row.get("metadata") or row
        if (step.result.get("truncated") or row.get("truncated") or meta.get("read_offset")
                or meta.get("bytes") != meta.get("file_size")):
            return
        if field not in row:
            rows, headers = row.get("rows"), row.get("headers") or []
            if (not isinstance(rows, list) or len(rows) != row.get("row_count")
                    or len(row.get("all_sheets", [])) > 1 or len(set(headers)) != len(headers)
                    or any(_extract_emails(h) for h in headers)):
                return
            field = "rows"
    yield from _values(row.get(field))


def _destination(text, *, folder=False):
    masked = _mask(text)
    link = _phrases("delegate_folder" if folder else "delegate_address", masked)
    if len(link) != 1 or _phrases("negation", masked):
        return None
    # Merely mentioning an address in the content is not a delegation.
    prefix = text[:link[0][0]]
    marker = "place_link" if folder else "recipient_link"
    if not any(not rest or (0, len(rest)) in _phrases("article", rest)
               for rest in (piece.strip() for piece in _linked(prefix, marker))):
        return None
    if not folder:
        tail = text[link[0][1]:].lstrip(" \t:").rstrip(".")
        if _EMAIL_RE.match(tail):
            return None
    return link[0]


def _linked_source(text, *, folder=False):
    span = _destination(text, folder=folder)
    if not span:
        return None
    tail = text[span[1]:].lstrip(" \t:")
    if folder:
        return _source_spec(tail)
    # The source follows a preposition, independently of the words qualifying the address.
    masked = _mask(tail)
    links = [*_phrases("place_link", masked), *_phrases("content_link", masked)]
    if links:
        source = tail[min(links)[1]:].lstrip(" \t'’")
        if spec := _source_spec(source):
            return spec
        for start, name, _, ext in _file_values(source):
            if ext and not ext.isdecimal() and not start and source.strip('"“”«» .!?,') == name:
                return "files", "content", name
    # Destination specified, but no usable source. Ask even if the plan suggests the actor.
    return "", "", ""


def complete_requested_actions(intent, query, context=None):
    """Complete routing once from the person's own words. Grant no permission."""
    from request_action_authority import evidence, request_text

    if intent.kind in ("conversation", "metnos_help") or not intent.is_complete():
        return
    request = evidence(request_text(query, context))
    if not request.actions:
        return
    actions = list(intent.actions or [{"verb": intent.verb, "object": intent.object}])
    pairs = {(a.get("verb"), a.get("object")) for a in actions}
    start = len(actions)
    for verb, obj, clause in request.clauses:
        if (verb, obj) not in pairs:
            actions.append({"verb": verb, "object": obj})
            pairs.add((verb, obj))
        if (verb, obj) == ("send", "messages") and (source := _linked_source(clause)):
            if source[0] and ("read", source[0]) not in pairs:
                actions.insert(0, {"verb": "read", "object": source[0]})
                pairs.add(("read", source[0]))
    if len(actions) > start:
        intent.actions = actions


def address_source(request):
    clauses = [text for verb, obj, text in request.clauses if (verb, obj) == ("send", "messages")]
    if len(clauses) == 1:
        return _linked_source(clauses[0])


def _mail_rule(executor, args):
    from request_action_authority import rules_at_plan

    return any("messages.to" in r.get("destinations", ()) and r["action"] == "send"
               for r in rules_at_plan(executor, args))


def prepare_address(plan, source, catalog):
    """Don't search for an unspecified source or have a model infer the destination."""
    from execution_effects import resolve_execution_effect
    from request_action_authority import rules_at_plan

    if not source or len(plan.steps) < 2 or plan.steps[-1].tool != "final_answer":
        return plan
    *prefix, send, end = plan.steps
    if not _mail_rule(catalog.get(send.tool), send.args):
        return plan
    args = send.args
    rows = args.get("messages")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return plan
    row = rows[0]
    if set(row) - {"body", "subject", "to_user"} or send.if_prev_entries_nonempty:
        return plan
    # Only the address may depend on the preparation. Preserve other operations and gates.
    body = {k: v for k, v in row.items() if k != "to_user"}
    if set(args) - {"messages", "to_user"} or any("${" in v for v in _values(body)):
        return plan
    keep = []
    for index, step in enumerate(prefix):
        name = parse_name(step.tool)
        tool = catalog.get(step.tool)
        if (tool is None or not name or step.if_prev_entries_nonempty or rules_at_plan(tool, step.args)
                or resolve_execution_effect(tool, step.args) not in {None, "read_only"}):
            return plan
        if name.verb == "extract":
            continue
        if (name.verb not in {"find", "read"} or source[0] and name.obj != source[0]
                or source[2] and len(keep) != index):
            return plan
        if source[2]:
            keep.append(step)
    return replace(plan, steps=[*keep, replace(send, args={"messages": [body]}), end],
                   final_message="")


def bind_address(source, executor, args, history, catalog):
    """Discard user lookup entirely. Obtain email only from the actual signed reader."""
    if not source or not _mail_rule(executor, args):
        return args
    rows = args.get("messages")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return args
    from request_action_authority import bind_origin

    with bind_origin(args, history, catalog):
        matches = list(_source_rows(source, _readings()))
    address = ""
    if source[2] and len(matches) == 1:
        found = {v for part in _source_values(*matches[0]) for v in _extract_emails(part)}
        if len(found) == 1:
            address, = found
    out = dict(args, messages=[])
    default = out.pop("to_user", None)
    for row in rows:
        item = row.copy()
        if item.pop("to_user", default) is not None or not item.get("to"):
            item["to"] = address if len(rows) == 1 else ""
        out["messages"].append(item)
    return out


def recipient_line(source, executor, args, result=None):
    """Show the approved mailbox. For completion require the transport's matching receipt."""
    if not source or not _mail_rule(executor, args):
        return ""
    rows = args.get("messages")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return ""
    address = rows[0].get("to")
    if not isinstance(address, str) or address not in _extract_emails(address):
        return ""
    from messages import get

    line = get("MSG_ACTION_ROLE_RECIPIENT").capitalize() + " · " + address
    if result is None:
        return line
    sent = result.get("results") if isinstance(result, dict) else None
    if (not isinstance(sent, list) or len(sent) != 1 or not isinstance(sent[0], dict)
            or not result.get("ok") or result.get("failed") or result.get("fail_count")):
        return ""
    record = sent[0]
    if record.get("rejected_recipients"):
        return get("MSG_MUTATE_PARTIAL", n=1, detail=line)
    if record.get("to") not in (address, [address]) or not record.get("ok", record.get("id")):
        return ""
    return get("MSG_ACTION_DONE") + "\n" + line


def _delegated(value, text, readings, path, *, folder=False, reply=False):
    from engine.executor import _referenced_steps

    masked = _mask(text)
    if _phrases("negation", masked):
        return False
    sender = _phrases("delegate_sender", masked)
    extract = _extract_paths if folder else _extract_emails
    if sender and not folder:
        rest = text[max(end for _, end in sender):].strip()
        if rest:
            candidates = [(step, row, "from") for step, row, field in _source_rows(_source_spec(rest), readings)
                          if field == "body"]
        else:
            candidates = [(step, row, "from") for name, step, row in readings if name.obj == "messages"]
    elif not reply:
        candidates = list(_source_rows(_linked_source(text, folder=folder), readings))
    else:
        return False
    if len(candidates) != 1:
        return False
    step, row, field = candidates[0]
    history, _, raw = _sources.get()
    # A reference in another field (e.g. the body) cannot attest the recipient.
    leaf = raw
    for part in path:
        if isinstance(leaf, dict) and part in leaf or (isinstance(leaf, list) and isinstance(part, int)
                                                      and part < len(leaf)):
            leaf = leaf[part]
        else:
            break
    refs = _referenced_steps({"value": leaf, "from_step": raw.get("from_step")}, list(history))
    if refs and refs != [step]:
        return False
    found = {v for part in _source_values(step, row, field) for v in extract(part)}
    if reply:
        return len(found) == 1 and value in (row.get("id"), row.get("uid"), row.get("message_id"))
    return found == {value}


def _recipient(value, key, text, readings, context, path):
    if key == "in_reply_to":
        return _delegated(value, text, readings, path, reply=True)
    link = {"cc": "copy_link", "bcc": "hidden_copy_link"}.get(key, "recipient_link")
    portions = tuple(_linked(text, link))
    if any(_starts(rest, value) for rest in portions):
        return True
    if link == "recipient_link":
        if _phrases("own_recipient", _mask(text)):
            from engine.executor import _build_runtime_resolvers

            if key == "to_user" and value in (context.get("actor") or "host",
                                                context.get("owner_user_id"), "${RUNTIME:actor}"):
                return True
            if value and value == _build_runtime_resolvers(context).get("actor_email"):
                return True
        if key != "to_user" and _delegated(value, text, readings, path):
            return True
    addresses = set()
    for name, _, row in readings:
        if name.obj not in {"persons", "contacts"}:
            continue
        if any(_starts(rest, row.get("name")) for rest in portions):
            for part in _values([row.get("email"), row.get("emails")]):
                addresses.update(_extract_emails(part))
    return addresses == {value}


def _root(template, args):
    """Keep the root literal. The backend derives rel_path inside the
    partition from resolved paths and excludes user fields of that name."""
    from string import Formatter

    if "{" not in template:
        return template
    root, _, suffix = template.partition("{")
    if not root.endswith(("/", "\\")):
        return None
    try:
        for literal, key, spec, conv in Formatter().parse("{" + suffix):
            if (key not in (None, "name", "stem", "ext", "rel_path", "date_year", "date_yymmdd", "date_yyyymmdd")
                    or spec or conv or literal.strip("/\\._-") or ".." in literal):
                return None
    except ValueError:
        return None
    for row in args.get("entries") or []:
        if not isinstance(row, dict):
            return None
        name = row.get("name")
        if name and (not isinstance(name, str) or re.search(r"[/\\:]", name) or name in {".", ".."}):
            return None
    return root.rstrip("/\\") or "/"


def _source_bases(subject):
    for rest in _linked(subject, "source_link"):
        quoted = re.match(r'["“«](/[^"”»]+)["”»]', rest)
        paths = [quoted[1]] if quoted else _extract_paths(rest)[:1]
        if paths and paths[0].startswith("/") and (quoted or _starts(rest, paths[0])):
            yield PurePath(paths[0])


def _personal_names(subject, kind):
    for item in re.finditer(r'["“«]([^"”»\n]+)["”»]', subject):
        yield item[1]
    # The clause starts at the asserted verb and ends before the destination.
    # A bare name must occupy the object slot, never a word in a description.
    words = subject.split()
    if len(words) < 2 or not (name := re.fullmatch(r"([\w-]+(?:\.[\w-]+)*)[.!?]?", words[-1])):
        return
    prefix = words[1:-1]
    if len(prefix) == 2 and (0, len(prefix[0])) in _phrases("article", prefix[0]):
        prefix = prefix[1:]
    if ((len(prefix) == 1 and prefix[0].isalpha() and (0, kind) in _object_matches(prefix[0]))
            or (not prefix and "." in name[1])):
        yield name[1]


def _personal_paths(subject, owner, kind):
    if not owner:
        return
    from person_files import absolute, root

    for name in _personal_names(subject, kind):
        if not _path_key(name) and ".." not in PurePath(name).parts:
            if kind == "dirs":
                path = PurePath(name)
                yield str(PurePath(absolute(str(path.parent), root(owner))) / path.name)
            else:
                yield absolute(name, root(owner))


def _path_match(value, text):
    if _path_key(value):
        return _says_path(value, text)
    return any(m[1] == value for m in re.finditer(r'["“«]([^"”»]+)["”»]', text))


def _same_folder(root, named):
    return (_path_key(root) == _path_key(named) if _path_key(root)
            else root == named.rstrip("/\\"))


def _target(value, subject, rule, readings, bases, personal):
    from engine.executor import _referenced_steps

    if isinstance(value, bool):
        return bool(phrase_spans("parser.compound.total_quantifier", subject))
    if not isinstance(value, (str, int)):
        return False
    if isinstance(value, str) and ("/" in value or "\\" in value):
        path = PurePath(value)
        if ".." not in path.parts and any(base in path.parents for base in bases):
            return True
        if value in personal or _path_match(value, subject):
            return True
    elif _named(value, subject):
        return True
    history, _, raw = _sources.get()
    refs = _referenced_steps(raw, list(history))
    for name, step, row in readings:
        if name.obj != rule["object"] or step not in refs:
            continue
        if value not in (row.get("path"), row.get("id"), row.get("file_id"), row.get("uid")):
            continue
        if _named(row.get("name"), subject):
            return True
        base = step.args.get("base_path")
        if base and _path_match(base, subject) and isinstance(value, str):
            path = PurePath(value)
            if ".." not in path.parts and PurePath(base) in path.parents:
                return True
    return False


def _literal_folder(rest, name):
    # In "folder of the folder Photos", "of" is not a second collection.
    quoted = (f'"{name}"', f"«{name}»", f"“{name}”")
    link = any((0, len(name)) in _phrases(key, name) for key in ("group_link", "clause_break", "article"))
    return any(rest.startswith(value) and (len(rest) == len(value) or rest[len(value)] in " \t\n,;!?")
               for value in (quoted if link else (*quoted, name)))


def _group_source(prefix, readings, obj, context):
    """The named collection and paths returned by the referenced grouped search."""
    from engine.executor import _referenced_steps
    from partitioned_runs import _children_parent, is_partitioned, policy_of
    from person_files import absolute, root

    history, catalog, raw = _sources.get()
    if context.get("_gate_approved") and context.get("_row_consent"):
        raw = {"from_step": context["_row_consent"].get("source_step")}
    refs = _referenced_steps(raw, list(history))
    if len(refs) != 1 or not is_partitioned(refs[0].result):
        return None, set()
    step = refs[0]
    policy = policy_of(catalog.get(step.tool))
    if not policy or policy["kind"] != "directory":
        return None, set()
    base = step.args.get(policy["arg"])
    groups = step.args.get(policy["list_arg"])
    if groups:
        if base or not isinstance(groups, list) or len(groups) != 1 or not isinstance(groups[0], str):
            return None, set()
        base = _children_parent(groups[0])
    elif step.args.get("group_by") != "first_level":
        return None, set()
    masked = _mask(prefix)
    if (not isinstance(base, str) or not base or ".." in re.split(r"[/\\]", base)
            or _phrases("negation", masked)
            or not any(_literal_folder(prefix[end:].lstrip(), base)
                       for _, end in _phrases("folder_word", masked))):
        return None, set()
    paths = {row["path"] for name, source, row in readings
             if source is step and name.verb == "find" and name.obj == obj and isinstance(row.get("path"), str)}
    owner = context.get("owner_user_id")
    if owner and not _path_key(base):
        base = absolute(base, root(owner))
    if groups:  # A child-only search cannot return a file directly in the parent.
        from partitioned_runs import _first_level_partition, _flavour
        parent = _flavour(base).normpath(base)
        paths = {path for path in paths if _first_level_partition(base, path) != parent}
    return base, paths


def _group_destination(text, template, rows, base):
    from partitioned_runs import _first_level_partition, _flavour

    match = re.fullmatch(r"\{partition\}/([^/\\:{}]+)/\{(?:rel_path|name)\}", template)
    if not base or not match or match[1] in {".", ".."} or not rows:
        return False
    if not any(_literal_folder(rest[end:].lstrip(), match[1])
               for rest in _linked(text, "place_link")
               for start, end in _phrases("folder_word", _mask(rest))
               if not (lead := rest[:start].strip()) or (0, len(lead)) in _phrases("article", lead)):
        return False
    flavour = _flavour(base)
    for row in rows:
        path = row.get("path") if isinstance(row, dict) else None
        partition = _first_level_partition(base, path)
        if (not partition or row.get("partition") != partition
                or ".." in re.split(r"[/\\]", path)):
            return False
        relative = flavour.relpath(path, partition)
        name = flavour.basename(path)
        if (row.get("rel_path", relative) != relative or row.get("name", name) != name
                or name in {"", ".", ".."} or re.search(r"[/\\:]", name)):
            return False
    return True


def uncertain_roles(request, rule, args, context):
    """Return only argument positions and roles. No read values enter a prompt."""
    clauses = [text for action, kind, text in request.clauses
               if (action, kind) == (rule["action"], rule["object"])]
    text = clauses[0] if len(clauses) == 1 else ""
    readings = tuple(_readings())
    # A destination cannot justify a source file. An explicit source
    # directory can supply its children, never a sibling or a traversal.
    masked = _mask(text)
    folder = rule["action"] in {"move", "delete"}
    links = ("place_link",) if folder else ("place_link", "recipient_link")
    limit = min((lo for k in links for lo, _ in _phrases(k, masked)),
                default=len(text)) if rule.get("destinations") else len(text)
    subject = "" if _phrases("negation", masked[:limit]) else text[:limit]
    bases = tuple(_source_bases(subject))
    personal = set(_personal_paths(subject, context.get("owner_user_id"), rule["object"])) if rule["object"] in {"files", "dirs"} else set()
    template = args.get("dst_template")
    grouped = folder and isinstance(template, str) and template.startswith("{partition}")
    if grouped:
        prefix = request.text.partition(text)[0] if text else ""
        base, paths = _group_source(prefix, readings, rule["object"], context)
    for selector in rule.get("targets", ()):
        for path, value in _slots(args, selector.split(".")):
            if grouped and selector in {"entries.path", "entries.src"}:
                if selector != "entries.path" or not isinstance(value, str) or value not in paths:
                    yield path, "target"
            elif not _target(value, subject, rule, readings, bases, personal):
                yield path, "target"
    dest = list(rule.get("destinations", ()))
    if "messages.in_reply_to" in rule.get("scope", ()):
        dest.append("messages.in_reply_to")
    if rule["action"] == "share" and args.get("type") == "anyone":
        if not _phrases("public_share", _mask(text)):
            yield ("type",), "audience"
    if "messages.to" in dest and _linked_source(text):
        for i, row in enumerate(args.get("messages") or ()):
            if isinstance(row, dict) and not row.get("to"):
                yield ("messages", i, "to"), "recipient"
    for selector in dest:
        for path, value in _slots(args, selector.split(".")):
            if grouped and selector == "dst_template":
                if not _group_destination(text, template, args.get("entries"), base):
                    yield path, "folder"
            elif folder:
                root = _root(value, args) if isinstance(value, str) else None
                if not root or not (any(_same_folder(root, v) for v in _folder_names(text))
                                    or _delegated(root, text, readings, path, folder=True)):
                    yield path, "folder"
            elif not isinstance(value, str) or not _recipient(value, selector.split(".")[-1], text, readings, context, path):
                yield path, "recipient"


def answered_arguments(args, slots, values):
    """Fill just the challenged leaves. No step, placeholder or template syntax."""
    from copy import deepcopy

    out = deepcopy(args)
    for i, (path, role) in enumerate(slots):
        value = values.get(f"role{i}")
        if (not isinstance(value, str) or not value.strip() or any(c in value for c in "\r\n\0{}")):
            return None
        value = value.strip()
        if any((0, len(value)) in phrase_spans("confirm." + polarity, value)
               for polarity in ("yes", "no")):
            return None
        parent = out
        for key in path[:-1]:
            parent = parent[key]
        key = path[-1]
        old = parent[key]
        if role in {"recipient", "audience"}:
            field = next(part for part in reversed(path) if isinstance(part, str))
            if ((field in {"to", "cc", "bcc", "email", "in_reply_to"} or "@" in value)
                    and _extract_emails(value) != [value]) or re.search(r"[,;<>]", value):
                return None
            if role == "audience":
                if "@" not in value:
                    return None
                parent.update(type="user", email=value)
                continue
            if key == "in_reply_to":
                del parent[key]
                parent["to"] = value
                continue
        if role == "folder" and key == "dst_template":
            if ".." in PurePath(value).parts:
                return None
            if isinstance(old, str) and "{" in old:
                value = value.rstrip("/\\") + "/{name}"
            if not _root(value, out):
                return None
        if isinstance(old, bool):
            return None
        if isinstance(old, int):
            if not value.isdecimal():
                return None
            value = int(value)
        parent[key] = value
    return out
