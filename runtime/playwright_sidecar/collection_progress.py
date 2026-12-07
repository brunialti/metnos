"""Counts for the caller of one active browser collection."""
from __future__ import annotations

import re
import secrets
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Event, Thread

ENV = "METNOS_BROWSER_COLLECTION_PROGRESS"
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")


@dataclass
class _Reading:
    pages: int = 0


_active: dict[str, _Reading] = {}
_current: ContextVar[_Reading | None] = ContextVar("collection_progress", default=None)


@asynccontextmanager
async def track(token):
    """Keep the count visible only while the authorized action owns the session."""
    if not isinstance(token, str) or not _TOKEN.fullmatch(token) or token in _active:
        yield
        return
    reading = _active[token] = _Reading()
    scope = _current.set(reading)
    try:
        yield
    finally:
        _current.reset(scope)
        del _active[token]


def publish(pages: int) -> None:
    reading = _current.get()
    if reading is not None:
        reading.pages = pages


def pages_read(token) -> int | None:
    reading = _active.get(token) if isinstance(token, str) else None
    return reading.pages if reading is not None else None


def _poll(token, stop, update):
    from messages import get
    from playwright_sidecar.session_client import collection_count

    previous = None
    while not stop.wait(2):
        try:
            pages = collection_count(token).get("pages")
            if type(pages) is int and pages > 0 and pages != previous:
                if stop.is_set():
                    return
                update(get("MSG_COLLECTION_PAGES_PROGRESS", done=pages))
                previous = pages
        except Exception:
            return  # Optional progress cannot interrupt the action.


@contextmanager
def watch(executor, env, *, enabled):
    """Relay broker checkpoints without changing executor input or output."""
    from executor_progress import current

    env.pop(ENV, None)
    update = getattr(current(), "update_free", None)
    if not enabled or not callable(update) or not any(
        cap.get("name") == "network:sites" for cap in getattr(executor, "capabilities", ()) or ()
    ):
        yield
        return
    stop = Event()
    try:
        token = secrets.token_urlsafe(24)
        Thread(target=_poll, args=(token, stop, update), daemon=True).start()
    except (OSError, RuntimeError):
        pass
    else:
        env[ENV] = token
    try:
        yield
    finally:
        stop.set()
        env.pop(ENV, None)
