"""Counts of stopped actions. Only fingerprints and structured labels are stored."""
from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import closing

from monitor_store import monitor_directory


log = logging.getLogger(__name__)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS stopped (
    fingerprint TEXT PRIMARY KEY, code TEXT NOT NULL, action TEXT NOT NULL,
    source TEXT NOT NULL, count INTEGER NOT NULL, last_seen REAL NOT NULL
)
"""


def record(fingerprint, *, code, action, source):
    path = monitor_directory() / "stopped-actions.sqlite"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=0.05)) as db, db:
            db.execute(_SCHEMA)
            row = db.execute(
                "INSERT INTO stopped VALUES (?, ?, ?, ?, 1, ?) "
                "ON CONFLICT(fingerprint) DO UPDATE SET "
                "count = stopped.count + 1, last_seen = excluded.last_seen, "
                "source = COALESCE(NULLIF(excluded.source, ''), stopped.source) RETURNING count",
                (fingerprint, code, action, source, time.time()),
            ).fetchone()
            return row[0]
    except (OSError, sqlite3.Error):
        log.warning("Monitor could not record a stopped request action", exc_info=True)
        return 1


def recent():
    path = monitor_directory() / "stopped-actions.sqlite"
    if not path.is_file():
        return []
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=0.05)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(
                "SELECT code, action, source, count FROM stopped ORDER BY last_seen DESC LIMIT 50")]
    except (OSError, sqlite3.Error):
        log.debug("Monitor could not read stopped request actions", exc_info=True)
        return []
