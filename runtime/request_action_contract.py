"""Signed declaration of actions that require authority from the request."""
from __future__ import annotations

import re


ACTION_MESSAGE_KEYS = {
    "delete": "MSG_ACTION_DELETE", "move": "MSG_ACTION_MOVE",
    "send": "REQUEST_ACTION_SEND", "share": "REQUEST_ACTION_SHARE",
}
ACTIONS = frozenset(ACTION_MESSAGE_KEYS)
FOLDER_CHECK = "_request_action_folder"
_SELECTOR = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*")
_SELECTOR_FIELDS = ("targets", "destinations", "scope")


class UnresolvedAction(ValueError):
    """A signed selector needs a value resolved by the execution boundary."""


def _valid_condition(condition, properties):
    if not isinstance(condition, dict):
        return False
    name = condition.get("arg")
    spec = properties.get(name) if isinstance(name, str) else None
    if not isinstance(spec, dict):
        return False
    if set(condition) == {"arg", "equals"}:
        value = condition["equals"]
        if type(value) is bool:
            return spec.get("type") == "boolean" and type(spec.get("default")) is bool
        return isinstance(value, str) and value in (spec.get("enum") or ())
    return (set(condition) == {"arg", "folder_role"}
            and spec.get("type") == "string" and condition["folder_role"] == "trash")


def validate_request_actions(manifest: dict) -> list[str]:
    execution = manifest.get("execution") or {}
    if "request_actions" not in execution:
        return []
    rules = execution["request_actions"]
    if not isinstance(rules, list) or not 1 <= len(rules) <= 8:
        return ["execution.request_actions must contain 1..8 rules"]
    if (execution.get("parallelism_class", 0) != 0
            or execution.get("effect") == "read_only"):
        return ["execution.request_actions requires serial, non-read-only execution"]
    properties = (manifest.get("args") or {}).get("properties") or {}
    for index, rule in enumerate(rules, 1):
        label = f"execution.request_actions rule {index}"
        if not isinstance(rule, dict) or set(rule) - {
                "action", "object", "when", *_SELECTOR_FIELDS}:
            return [f"{label}: invalid fields"]
        action, object_kind = rule.get("action"), rule.get("object")
        if not isinstance(action, str) or action not in ACTIONS | {"none"}:
            return [f"{label}: invalid action"]
        when = rule.get("when")
        if index == len(rules):
            if "when" in rule or action == "none":
                return [f"{label}: last rule must be an unconditional guarded action"]
        elif not isinstance(when, list) or not 1 <= len(when) <= 3 or not all(
                _valid_condition(condition, properties) for condition in when):
            return [f"{label}: conditions must reference typed arguments"]
        if action == "none":
            if set(rule) != {"action", "when"}:
                return [f"{label}: non-mutating rule may only specify action and conditions"]
            if not all(type(condition.get("equals")) is bool for condition in when):
                return [f"{label}: non-mutating rule needs Boolean mode selectors"]
            continue
        if not isinstance(object_kind, str) or not _SELECTOR.fullmatch(object_kind):
            return [f"{label}: missing object"]
        if not rule.get("targets") and not rule.get("destinations"):
            return [f"{label}: missing targets or destinations"]
        for field in _SELECTOR_FIELDS:
            selectors = rule.get(field, [])
            if not isinstance(selectors, list) or any(
                    not isinstance(selector, str) or not _SELECTOR.fullmatch(selector)
                    or selector.split(".", 1)[0] not in properties for selector in selectors):
                return [f"{label}: {field} must select declared arguments"]
    return []


def _matches(condition, args, properties, folder_role):
    name = condition["arg"]
    value = args.get(name, (properties.get(name) or {}).get("default"))
    if "equals" in condition:
        expected = condition["equals"]
        return type(value) is type(expected) and value == expected
    if folder_role not in {"ordinary", "trash"}:
        raise UnresolvedAction("destination folder role requires provider resolution")
    return folder_role == condition["folder_role"]


def rule_for(executor, args, *, folder_role=None):
    """Select an authenticated rule. ``None`` means opt-out or no covered effect."""
    policy = getattr(executor, "execution_policy", {}) or {}
    rules = policy.get("request_actions")
    if rules is None:
        return None
    if not rules:
        raise ValueError("invalid signed request action declaration")
    properties = (getattr(executor, "args_schema", {}) or {}).get("properties") or {}
    for rule in rules:
        if all(_matches(condition, args, properties, folder_role)
               for condition in rule.get("when", ())):
            return rule if rule["action"] != "none" else None
    raise ValueError("signed request action declaration has no matching default")


def folder_probe_arguments(executor, args):
    """Send the read-only backend probe only the signed operation selectors."""
    rules = executor.execution_policy["request_actions"]
    selectors = {selector.partition(".")[0] for rule in rules
                 for field in _SELECTOR_FIELDS for selector in rule.get(field, ())}
    selectors.update(condition["arg"] for rule in rules for condition in rule.get("when", ()))
    return {name: args[name] for name in selectors if name in args}


def folder_check_result(check, *, role, effective):
    """Return the resolution in probe mode, or stop if it changed before the effect."""
    binding = {"role": role, "effective": effective}
    if role not in {"ordinary", "trash"} or (check is not True and check != binding):
        return {"ok": False, "error_class": "unresolved_request_action"}
    if check is True:
        return {"ok": True, FOLDER_CHECK: binding}
    return None
