"""Closed audit metadata; never an input to planning or authorization."""
from contextlib import contextmanager
from contextvars import ContextVar

ORIGINS = frozenset({"browser", "telegram", "admin_key", "scheduler", "internal", "unknown"})
_current = ContextVar("turn_origin", default="unknown")


def normalize_origin(value):
    return value if isinstance(value, str) and value in ORIGINS else "unknown"


@contextmanager
def origin_scope(value):
    token = _current.set(normalize_origin(value))
    try:
        yield
    finally:
        _current.reset(token)


def resolve_origin(*, channel="", parent_turn_id="", origin=""):
    if parent_turn_id:
        try:
            from turn_feedback import _load_turn
            return normalize_origin((_load_turn(parent_turn_id) or {}).get("origin"))
        except Exception:
            # Missing audit metadata must never stop the resumed operation.
            return "unknown"
    if origin in ORIGINS:
        return origin
    if channel and channel not in {"http", "telegram"}:
        return "internal"
    from treated_issues_guard import is_scheduled_turn
    if is_scheduled_turn():
        return "scheduler"
    current = _current.get()
    if current != "unknown":
        return current
    return {"telegram": "telegram", "http": "unknown"}.get(channel, "internal")
