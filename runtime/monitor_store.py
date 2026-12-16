# SPDX-License-Identifier: MIT
"""Archivio analitico Monitor in SQLite con conservazione a più risoluzioni.

Nessuna funzione di questo modulo va chiamata nel percorso di una query LLM.
Il raccoglitore consegna qui gli eventi già fuori dal turno.
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import logging
import os
import sqlite3
import stat
import time
from collections.abc import Iterable, Mapping
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from functools import cache, lru_cache
from pathlib import Path
from typing import Any

from audit_jsonl import append_bounded_jsonl
from monitor_events import count, identifier, normalize_event, timestamp
from monitor_metrics import METRIC_FIELDS
from monitor_requests import derive_request, process_alive
from monitor_rollups import (
    DAY, DETAIL_DAYS, HISTOGRAM_SCHEMA, HOUR, RETENTION_DAYS, ROLLUP_SCHEMA,
    archive_expired, bucket_floor, continuous_schema, detail_digest, register_histograms,
)
from monitor_sql import StatisticalReader

INDEX_VERSION = 3
LEGACY_INDEX_NAME = "index.sqlite3"
INDEX_NAME = f"index-v{INDEX_VERSION}.sqlite3"
MAX_LINE_BYTES = 4 * 1024 * 1024
MAX_SCAN_BYTES = 16 * 1024 * 1024
VACUUM_PAGES = 128
PRUNE_BATCH = 512
MIGRATION_TIMEOUT = 120
SUMMARY_STALL_ATTEMPTS = 3
log = logging.getLogger(__name__)
_SCHEMA = """
CREATE TABLE meta (revision INTEGER NOT NULL, epoch TEXT NOT NULL);
INSERT INTO meta VALUES (0, lower(hex(randomblob(16))));
CREATE TABLE segments (segment_id TEXT PRIMARY KEY, turn_id TEXT,
  parent_turn_id TEXT, owner_id TEXT, request_id TEXT, chain_complete INTEGER,
  payload TEXT NOT NULL);
CREATE INDEX segment_turn ON segments(turn_id, owner_id);
CREATE INDEX segment_parent ON segments(parent_turn_id, owner_id);
CREATE INDEX segment_request ON segments(request_id);
CREATE TABLE calls (call_id TEXT PRIMARY KEY, segment_id TEXT NOT NULL,
  provider TEXT, level TEXT, physical_model_key TEXT, started_at TEXT, payload TEXT NOT NULL);
CREATE INDEX call_segment ON calls(segment_id, started_at, call_id);
CREATE INDEX call_model ON calls(provider, physical_model_key, started_at);
CREATE INDEX call_time ON calls(started_at);
CREATE TABLE requests (request_id TEXT NOT NULL, revision INTEGER NOT NULL,
  started_at TEXT, owner_id TEXT, channel TEXT, origin TEXT, status TEXT,
  payload TEXT, PRIMARY KEY(request_id, revision));
CREATE INDEX request_time ON requests(started_at, request_id, revision);
CREATE INDEX request_owner ON requests(owner_id, started_at);
CREATE INDEX request_status ON requests(status, started_at);
CREATE TABLE processes (epoch_key TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE ingest (device INTEGER NOT NULL, inode INTEGER NOT NULL,
  position INTEGER NOT NULL, invalid_lines INTEGER NOT NULL,
  truncations INTEGER NOT NULL, skipping INTEGER NOT NULL, PRIMARY KEY(device, inode));
CREATE TABLE retention (singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  cutoff TEXT NOT NULL, pruned_at TEXT NOT NULL);
INSERT INTO retention VALUES (1,'','');
"""
_EXPIRY_SCHEMA = """
CREATE TABLE detail_expiry (request_id TEXT PRIMARY KEY, activity_at TEXT NOT NULL) WITHOUT ROWID;
CREATE INDEX detail_expiry_time ON detail_expiry(activity_at,request_id);
CREATE TABLE schema2_migration (release_sequence INTEGER, migrated_at TEXT NOT NULL,
  legacy_revision INTEGER NOT NULL);
"""
_EXPIRY_SELECT = """
SELECT s.request_id,MAX(max(COALESCE(json_extract(s.payload,'$.started_at'),''),
  COALESCE(json_extract(s.payload,'$.finished_at'),''),
  COALESCE(json_extract(s.payload,'$.recorded_at'),''),COALESCE(c.started_at,'')))
FROM segments s LEFT JOIN calls c ON c.segment_id=s.segment_id
LEFT JOIN requests r ON r.request_id=s.request_id AND r.revision=
  (SELECT MAX(v.revision) FROM requests v WHERE v.request_id=s.request_id)
WHERE s.request_id IS NOT NULL {scope}
GROUP BY s.request_id
HAVING MAX(json_extract(s.payload,'$.finished_at') IS NULL
  AND json_extract(s.payload,'$.event')<>'unattributed')=0
  AND MAX(COALESCE(r.status IN ('in_progress','awaiting_input'),0))=0
"""


class _IndexPreparing(sqlite3.OperationalError):
    sqlite_errorcode = sqlite3.SQLITE_BUSY


def index_busy(error: sqlite3.DatabaseError) -> bool:
    code = getattr(error, "sqlite_errorcode", 0) & 0xFF
    return code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}


@lru_cache(maxsize=16)
def _report_legacy_error(legacy: Path, error_type: str) -> None:
    log.warning("Monitor schema 2 kept at %s after %s", legacy, error_type)


@cache
def _installed_release() -> int | None:
    root = Path(__file__).resolve().parents[1]
    if not root.name.isdecimal():
        return None
    from executor_birth_distribution_assembler import (
        DEFAULT_RELEASE_ROOT_TEXT_V1, DEPLOYMENT_DESCRIPTOR_PATH_V1,
        DistributionAssemblerError, decode_deployment_descriptor_v1,
    )
    if root.parent != Path(DEFAULT_RELEASE_ROOT_TEXT_V1):
        return None
    descriptor = root / DEPLOYMENT_DESCRIPTOR_PATH_V1
    try:
        deployment = decode_deployment_descriptor_v1(descriptor.read_bytes())
    except (OSError, DistributionAssemblerError) as error:
        _report_legacy_error(descriptor, type(error).__name__)
        return None
    return deployment.release_sequence if deployment.installation_root == str(root) else None


def monitor_directory() -> Path:
    # Configurazione letta solo quando un componente apre l'archivio.
    import config as C
    return Path(C.PATH_USER_DATA) / "monitor"


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def append_events(path: Path, events: Iterable[Mapping[str, Any]], *,
                  max_bytes: int = 8 * 1024 * 1024) -> Path:
    """Compatibilità per importazioni JSONL storiche e fixture offline."""
    return append_normalized_events(path, [normalize_event(row) for row in events], max_bytes=max_bytes)


def append_normalized_events(path: Path, events: Iterable[Mapping[str, Any]], *,
                             max_bytes: int = 8 * 1024 * 1024) -> Path:
    """Solo dopo normalize_event: evita di ripetere la normalizzazione nel writer."""
    return append_bounded_jsonl(path, events,
                                max_bytes=max_bytes, backup_count=None)


def persist_normalized_events(path: Path, events: Iterable[Mapping[str, Any]]) -> None:
    """Solo thread raccoglitore: commit analitico, senza duplicare un giornale JSONL."""
    with MonitorIndex(path.parent) as index:
        index.record_events(events)


class MonitorIndex:
    """Un lettore/scrittore HTTP. Nessun thread o collegamento creato all'import."""

    def __init__(self, directory: Path | None = None, *, alive=process_alive):
        self.directory = Path(directory) if directory is not None else monitor_directory()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.directory / INDEX_NAME
        self.alive = alive
        if not self._index_exists(self.path):
            self._prepare_index()
        self.connection = sqlite3.connect(self.path, timeout=1.0)
        self.connection.row_factory = sqlite3.Row
        try:
            if self.connection.execute("PRAGMA user_version").fetchone()[0] != INDEX_VERSION:
                raise ValueError("unsupported_monitor_index_version")
            # Ordinamenti dei percentili su disco, cache per connessione 4 MiB.
            self.connection.execute("PRAGMA temp_store=FILE")
            self.connection.execute("PRAGMA cache_size=-4096")
            register_histograms(self.connection)
            if not self.connection.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='duration_histograms'"
            ).fetchone():
                self.connection.execute(HISTOGRAM_SCHEMA)
            if not self.connection.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='monitor_closed_windows'"
            ).fetchone():
                self.connection.executescript("BEGIN IMMEDIATE;" + continuous_schema() + "COMMIT;")
            self._sync_schema2()
        except Exception:
            self.connection.close()
            raise

    @staticmethod
    def _index_exists(path):
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(mode):
            raise OSError("monitor_index_not_regular")
        return True

    @contextmanager
    def _migration_lock(self):
        lock_path = self.path.with_suffix(".lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise _IndexPreparing("monitor_index_preparing") from None
            yield
        finally:
            os.close(fd)

    def _prepare_index(self):
        with self._migration_lock():
            if not self._index_exists(self.path):
                self._build_index()

    @staticmethod
    def _open_legacy(path):
        return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1))

    def _build_index(self):
        legacy = self.directory / LEGACY_INDEX_NAME
        stage = self.path.with_suffix(".new")
        staged_files = [stage, *(Path(str(stage) + suffix) for suffix in ("-journal", "-wal", "-shm"))]
        for path in staged_files:
            path.unlink(missing_ok=True)
        os.close(os.open(stage, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
        try:
            self.connection = sqlite3.connect(stage, timeout=MIGRATION_TIMEOUT)
            self.connection.row_factory = sqlite3.Row
            register_histograms(self.connection)
            try:
                existing = self._index_exists(legacy)
                if existing:
                    # The predecessor opens the verified original at this name.
                    deadline = time.monotonic() + MIGRATION_TIMEOUT

                    def check_copy_deadline(*_):
                        if time.monotonic() > deadline:
                            raise sqlite3.OperationalError("monitor_index_copy_timeout")

                    with self._open_legacy(legacy) as source:
                        migrated_at = timestamp(datetime.now(timezone.utc).isoformat())
                        source.backup(self.connection, pages=256, progress=check_copy_deadline)
                    self._check_index()
                self._migrate_schema()
                if existing:
                    with self.connection:
                        self.connection.execute("BEGIN IMMEDIATE")
                        revision = self.connection.execute("SELECT revision FROM meta").fetchone()[0]
                        self.connection.execute("INSERT INTO schema2_migration VALUES (?,?,?)",
                                                (_installed_release(), migrated_at, revision))
                        self._prune(force=True, initial=True)
                    self.connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
                    self.connection.execute("VACUUM")
                    self._check_index()
                self.connection.execute("PRAGMA journal_mode=WAL")
                if self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    raise sqlite3.OperationalError("monitor_compaction_busy")
            finally:
                self.connection.close()
            os.replace(stage, self.path)
            fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            for path in staged_files:
                path.unlink(missing_ok=True)

    def _sync_schema2(self):
        release = _installed_release()
        if release is None:
            return
        legacy = self.directory / LEGACY_INDEX_NAME
        try:
            if not self._index_exists(legacy):
                return
            migration = self.connection.execute("SELECT * FROM schema2_migration").fetchone()
            if not migration or migration["release_sequence"] is None:
                return
            retire = release > migration["release_sequence"]
            if not retire:
                with self._open_legacy(legacy) as source:
                    if source.execute("SELECT revision FROM meta").fetchone()[0] == migration["legacy_revision"]:
                        return
            with self._migration_lock():
                if self._index_exists(legacy):
                    self._replay_legacy(legacy)
                    if retire:
                        companions = [Path(str(legacy) + suffix) for suffix in ("-journal", "-wal", "-shm")]
                        for path in (*companions, legacy):
                            if self._index_exists(path):
                                path.unlink()
        except (OSError, ValueError, sqlite3.DatabaseError) as error:
            if isinstance(error, sqlite3.DatabaseError) and index_busy(error):
                raise
            if legacy.exists():
                _report_legacy_error(legacy, type(error).__name__)

    def _replay_legacy(self, legacy):
        with self.connection, self._open_legacy(legacy) as source:
            self.connection.execute("BEGIN IMMEDIATE")
            source.execute("BEGIN")
            migration = self.connection.execute("SELECT * FROM schema2_migration").fetchone()
            revision = source.execute("SELECT revision FROM meta").fetchone()[0]
            if revision <= migration["legacy_revision"]:
                return
            self._record_events(self._legacy_events(source, migration))
            self.connection.execute("UPDATE schema2_migration SET legacy_revision=?", (revision,))

    @staticmethod
    def _legacy_events(source, migration):
        for (request_id,) in source.execute(
            "SELECT r.request_id FROM requests r WHERE r.started_at>? AND r.revision>? AND r.payload IS NOT NULL "
            "AND r.revision=(SELECT MAX(v.revision) FROM requests v WHERE v.request_id=r.request_id)",
            (migration["migrated_at"], migration["legacy_revision"]),
        ):
            for segment_id, payload in source.execute(
                "SELECT segment_id,payload FROM segments WHERE request_id=?", (request_id,),
            ):
                event = json.loads(payload)
                event["calls"] = [json.loads(row[0]) for row in source.execute(
                    "SELECT payload FROM calls WHERE segment_id=?", (segment_id,),
                )]
                yield event

    def _check_index(self):
        if self.connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise sqlite3.DatabaseError("monitor_index_check_failed")

    def _migrate_schema(self):
        version = self.connection.execute("PRAGMA user_version").fetchone()[0]
        finish = ROLLUP_SCHEMA + HISTOGRAM_SCHEMA + _EXPIRY_SCHEMA + f"PRAGMA user_version={INDEX_VERSION}; COMMIT;"
        if version == 0:
            self.connection.executescript("PRAGMA auto_vacuum=INCREMENTAL; BEGIN;" + _SCHEMA + finish)
            return
        if version == 1:
            self.connection.executescript(
                "BEGIN IMMEDIATE; CREATE INDEX IF NOT EXISTS call_time ON calls(started_at); "
                "CREATE TABLE IF NOT EXISTS retention (singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                "cutoff TEXT NOT NULL, pruned_at TEXT NOT NULL); "
                "INSERT OR IGNORE INTO retention VALUES (1,'',''); " + finish)
        elif version == 2:
            self.connection.executescript("BEGIN IMMEDIATE;" + finish)
        else:
            raise ValueError("unsupported_monitor_index_version")
        with self.connection:
            self.connection.execute("INSERT INTO detail_expiry " + _EXPIRY_SELECT.format(scope=""))

    def close(self) -> None:
        self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _segment(self, segment_id: str) -> dict[str, Any] | None:
        row = self.connection.execute("SELECT payload FROM segments WHERE segment_id=?",
                                      (segment_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def _apply(self, event: dict[str, Any]) -> str | None:
        cutoff = self.connection.execute("SELECT cutoff FROM retention").fetchone()[0]
        activity = max((value for row in (event, *event["calls"])
                        for name in ("started_at", "finished_at", "recorded_at")
                        if (value := row.get(name))), default="")
        # Un vecchio file importato o una consegna ritardata non resuscita dati
        # già scaduti. Una catena ancora presente può ricevere completamenti.
        if cutoff and activity < cutoff and not self._segment(event["segment_id"]):
            return None
        if event["event"] == "process_started":
            self.connection.execute("INSERT OR IGNORE INTO processes VALUES (?,?)",
                                    (_json(event["process_epoch"]), _json(event)))
            return None
        segment_id = event["segment_id"]
        previous = self._segment(segment_id)
        if previous is None and self._detail_expired(segment_id, "segment"):
            return None
        if event["turn_id"]:
            duplicate = self.connection.execute(
                "SELECT segment_id FROM segments WHERE turn_id=? AND segment_id<>?",
                (event["turn_id"], segment_id)).fetchone()
            if duplicate:
                raise ValueError("turn_identity_conflict")
        segment = dict(previous or event)
        segment.pop("calls", None)
        if previous:
            for name in ("turn_id", "parent_turn_id", "owner_id", "job_ref"):
                if previous[name] is not None and event[name] is not None and (
                    previous[name] != event[name]
                ):
                    raise ValueError("segment_identity_conflict")
            finishing = event["event"] in {"segment_finished", "job_finished"}
            for name, value in event.items():
                if name in {"calls", "event", "schema_version"} or value is None:
                    continue
                if name in {"outcome", "active_ms", "finished_at", "wait_expires_at"}:
                    if not finishing:
                        continue
                    if previous["finished_at"] and event["finished_at"] < previous["finished_at"]:
                        continue
                if name in {"calls_started", "calls_closed", "dropped_calls", "dropped_events"}:
                    value = max(value, previous[name] or 0)
                    segment[name] = value
                elif previous.get(name) is None or finishing:
                    segment[name] = value
            if finishing:
                segment["event"] = event["event"]
        encoded = _json(segment)
        changed = previous is None or encoded != _json(previous)
        self.connection.execute(
            "INSERT INTO segments(segment_id,turn_id,parent_turn_id,owner_id,payload) VALUES (?,?,?,?,?) "
            "ON CONFLICT(segment_id) DO UPDATE SET turn_id=excluded.turn_id, "
            "parent_turn_id=excluded.parent_turn_id,owner_id=excluded.owner_id,payload=excluded.payload",
            (segment_id, segment["turn_id"], segment["parent_turn_id"], segment["owner_id"], encoded))
        for call in event["calls"]:
            old = self.connection.execute("SELECT segment_id,payload FROM calls WHERE call_id=?",
                                          (call["call_id"],)).fetchone()
            if old:
                if old["segment_id"] != segment_id:
                    raise ValueError("call_attribution_conflict")
                saved = json.loads(old["payload"])
                for name in ("provider", "level", "physical_model_key", "parent_call_id"):
                    if saved[name] and call[name] and saved[name] != call[name]:
                        raise ValueError("call_identity_conflict")
                merged = {name: value if value is not None else saved.get(name)
                          for name, value in call.items()}
                for field in METRIC_FIELDS:
                    if call[field] is None and saved[field] is not None:
                        merged[field] = saved[field]
                        merged["metric_sources"][field] = saved["metric_sources"][field]
                        merged["missing_reasons"].pop(field, None)
                if saved["status"] == "late" or call["status"] == "unknown":
                    merged["status"] = saved["status"]
                call = merged
            call_payload = _json(call)
            changed = changed or old is None or old["payload"] != call_payload
            self.connection.execute(
                "INSERT INTO calls VALUES (?,?,?,?,?,?,?) ON CONFLICT(call_id) DO UPDATE "
                "SET payload=excluded.payload, provider=excluded.provider,level=excluded.level, "
                "physical_model_key=excluded.physical_model_key,started_at=excluded.started_at",
                (call["call_id"], segment_id, call["provider"], call["level"],
                 call["physical_model_key"], call["started_at"], call_payload))
        if event["event"] in {"call_late", "segment_finished", "job_finished"} and segment["finished_at"]:
            observed = self.connection.execute(
                "SELECT COUNT(*) FROM calls WHERE segment_id=?", (segment_id,)).fetchone()[0]
            if observed > (segment["calls_closed"] or 0):
                segment["calls_closed"] = observed
                self.connection.execute("UPDATE segments SET payload=? WHERE segment_id=?",
                                        (_json(segment), segment_id))
                changed = True
        return segment_id if changed else None

    def _root(self, segment: dict[str, Any]) -> tuple[str, bool]:
        row, visited = segment, set()
        while row["parent_turn_id"]:
            if row["segment_id"] in visited:
                return "segment:" + min(visited), False
            visited.add(row["segment_id"])
            parent = self.connection.execute(
                "SELECT payload FROM segments WHERE turn_id=? AND owner_id IS ?",
                (row["parent_turn_id"], row["owner_id"])).fetchall()
            if len(parent) != 1:
                # La radice non è osservata. Non fondere con una richiesta di
                # un altro proprietario solo perché il riferimento coincide.
                return "segment:" + row["segment_id"], False
            row = json.loads(parent[0][0])
        root = row["turn_id"] or ("job:" + row["job_ref"] if row["job_ref"] else
                                  "segment:" + row["segment_id"])
        return root, bool(row["turn_id"] or row["job_ref"])

    def _refresh(self, changed: set[str], revision: int) -> None:
        pending, affected, roots = list(changed), set(), set()
        while pending:
            segment_id = pending.pop()
            if segment_id in affected:
                continue
            affected.add(segment_id)
            segment = self._segment(segment_id)
            old = self.connection.execute("SELECT request_id FROM segments WHERE segment_id=?",
                                          (segment_id,)).fetchone()[0]
            if old:
                roots.add(old)
            root, complete = self._root(segment)
            roots.add(root)
            self.connection.execute("UPDATE segments SET request_id=?,chain_complete=? WHERE segment_id=?",
                                    (root, int(complete), segment_id))
            if segment["turn_id"]:
                pending.extend(row[0] for row in self.connection.execute(
                    "SELECT segment_id FROM segments WHERE parent_turn_id=? AND owner_id IS ?",
                    (segment["turn_id"], segment["owner_id"])))
        for root in roots:
            self._snapshot(root, revision, activity_changed=True)

    def _snapshot(self, root: str, revision: int, *, activity_changed=False) -> bool:
        rows = self.connection.execute("SELECT payload,chain_complete FROM segments WHERE request_id=?",
                                       (root,)).fetchall()
        if rows and any(json.loads(row[0])["event"] != "unattributed" for row in rows):
            calls = self.connection.execute("SELECT c.payload FROM calls c JOIN segments s "
                                             "ON c.segment_id=s.segment_id WHERE s.request_id=?", (root,))
            segments = [json.loads(row[0]) for row in rows]
            parents = [row["parent_turn_id"] for row in segments if row["parent_turn_id"]]
            linear = len(parents) == len(set(parents))
            view = derive_request(root, segments,
                                  [json.loads(row[0]) for row in calls],
                                  chain_complete=linear and all(row[1] for row in rows), alive=self.alive)
        else:
            view = None
        payload = _json(view) if view else None
        previous = self.connection.execute("SELECT payload FROM requests WHERE request_id=? "
                                           "ORDER BY revision DESC LIMIT 1", (root,)).fetchone()
        changed = previous is None or previous[0] != payload
        if changed:
            self.connection.execute("INSERT OR REPLACE INTO requests VALUES (?,?,?,?,?,?,?,?)",
                                    (root, revision, view and view["started_at"], view and view["owner_id"],
                                     view and view["channel"], view and view["origin"], view and view["status"],
                                     payload))
        if changed or activity_changed:
            self.connection.execute("DELETE FROM detail_expiry WHERE request_id=?", (root,))
            self.connection.execute(
                "INSERT INTO detail_expiry " + _EXPIRY_SELECT.format(scope="AND s.request_id=?"), (root,))
        return changed

    def _refresh_states(self) -> None:
        """Scadenze e processi morti possono cambiare senza una nuova riga JSONL."""
        roots = self.connection.execute(
            "SELECT r.request_id FROM requests r WHERE r.revision=(SELECT MAX(s.revision) "
            "FROM requests s WHERE s.request_id=r.request_id) "
            "AND r.status IN ('in_progress','unknown','awaiting_input')").fetchall()
        if not roots:
            return
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            revision = self.connection.execute("SELECT revision FROM meta").fetchone()[0] + 1
            changed = [self._snapshot(row[0], revision) for row in roots]
            if any(changed):
                self.connection.execute("UPDATE meta SET revision=?", (revision,))

    def record_events(self, events: Iterable[Mapping[str, Any]], *, now=None) -> None:
        """Persistenza di un piccolo gruppo già normalizzato, fuori dal turno LLM."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self._prune(now=now)
            self._record_events(events)
        self._maintain_closed(now=now)

    def _record_events(self, events) -> None:
        changed = {segment for event in events if (segment := self._apply(event))}
        if changed:
            revision = self.connection.execute("SELECT revision FROM meta").fetchone()[0] + 1
            self._refresh(changed, revision)
            self.connection.execute("UPDATE meta SET revision=?", (revision,))

    def prune(self, *, now=None) -> int:
        """Esegue al più un'ora di diradamento in una transazione."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            removed = self._prune(now=now, force=True)
        self._maintain_closed(now=now)
        return removed

    def _maintain_closed(self, *, now=None):
        now = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
        deadline = time.monotonic() + 0.1
        db = self.connection

        def stop_step():
            nonlocal expired
            expired = time.monotonic() >= step_deadline
            return expired

        try:
            # Readers and collectors reopen the same index between retries.
            db.execute("CREATE TABLE IF NOT EXISTS monitor_closed_status ("
                       "id INTEGER PRIMARY KEY CHECK(id=1), interrupts INTEGER NOT NULL, streak INTEGER NOT NULL)")
            while time.monotonic() < deadline:
                step_deadline = time.monotonic() + 0.5
                expired = False
                db.set_progress_handler(stop_step, 1000)
                try:
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        if self._pending_import_bytes(self.legacy_paths()) or not self._advance_closed(now):
                            return
                        db.execute("UPDATE monitor_closed_status SET streak=0 WHERE streak>0")
                except sqlite3.OperationalError as error:
                    if not expired or getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_INTERRUPT:
                        raise
                    break
                finally:
                    db.set_progress_handler(None, 0)
            else:
                return
            with db:
                streak = db.execute(
                    "INSERT INTO monitor_closed_status VALUES (1,1,1) ON CONFLICT(id) DO UPDATE SET "
                    "interrupts=interrupts+1, streak=streak+1 RETURNING streak").fetchone()[0]
            if streak == SUMMARY_STALL_ATTEMPTS:
                log.warning("Monitor closed summaries not advancing after %d interrupted steps", streak)
        except (OSError, ValueError, sqlite3.DatabaseError) as error:
            # A derived window can be retried. The event batch is already durable.
            if not index_busy(error):
                log.warning("Monitor summary update deferred: %s", type(error).__name__)

    def _advance_closed(self, now):
        connection = self.connection
        closed_hour = timestamp(bucket_floor(now, HOUR).isoformat())
        oldest = timestamp(bucket_floor(now - timedelta(days=RETENTION_DAYS), DAY).isoformat())
        expired = connection.execute("SELECT grain,started_at FROM monitor_closed_windows "
                                     "WHERE started_at<? LIMIT 1", (oldest,)).fetchone()
        if expired:
            connection.execute("DELETE FROM monitor_closed_metrics WHERE grain=? AND started_at=?", tuple(expired))
            connection.execute("DELETE FROM monitor_closed_windows WHERE grain=? AND started_at=?", tuple(expired))
            return True
        hours = connection.execute("SELECT MIN(started_at),MAX(started_at) FROM monitor_closed_windows "
                                   "WHERE grain=?", (HOUR,)).fetchone()
        dirty_hour = connection.execute("SELECT started_at,progress FROM monitor_closed_windows "
                                        "WHERE grain=? AND revision IS NULL ORDER BY started_at LIMIT 1",
                                        (HOUR,)).fetchone()
        revision = connection.execute("SELECT revision FROM meta").fetchone()[0]
        if dirty_hour:
            self._close_hour(*dirty_hour, revision)
            return True
        if hours[0]:
            first_day = bucket_floor(datetime.fromisoformat(hours[0]), DAY)
            next_hour = datetime.fromisoformat(hours[1]) + timedelta(hours=1)
            if self._close_day(first_day, next_hour, revision):
                return True
            start = timestamp(next_hour.isoformat())
        else:
            first = (connection.execute(f"SELECT MIN(started_at) FROM {table} WHERE started_at>=?",
                                        (oldest,)).fetchone()[0] for table in ("requests", "calls"))
            start = min((value for value in first if value), default=closed_hour)
            start = timestamp(bucket_floor(datetime.fromisoformat(start), HOUR).isoformat())
        if start >= closed_hour:
            return False
        connection.execute("INSERT INTO monitor_closed_windows(grain,started_at) VALUES (?,?)", (HOUR, start))
        self._close_hour(start, None, revision)
        return True

    def _close_hour(self, start, progress, revision):
        connection = self.connection
        end = timestamp((datetime.fromisoformat(start) + timedelta(hours=1)).isoformat())
        if progress:
            kind, after, part = json.loads(progress)
        else:
            connection.execute("DELETE FROM monitor_closed_metrics WHERE grain=? AND started_at=?", (HOUR, start))
            kind, after, part = "request", ("", 0), 0
        while True:
            rows = connection.execute(
                f"SELECT started_at,rowid FROM {kind}s WHERE started_at>=? AND started_at<? "
                "AND (started_at,rowid)>(?,?) ORDER BY started_at,rowid LIMIT ?", (start, end, *after, PRUNE_BATCH)
            ).fetchall()
            if rows:
                through = tuple(rows[-1])
                StatisticalReader.write_closed_part(connection, kind, start, end, revision, part, after, through)
                progress = _json((kind, through, part + 1))
                break
            if kind == "call":
                progress = None
                break
            kind, after, part = "call", ("", 0), 0
        connection.execute("UPDATE monitor_closed_windows SET revision=?,progress=? WHERE grain=? AND started_at=?",
                           (None if progress else revision, progress, HOUR, start))

    def _close_day(self, first_day, hour_boundary, revision):
        connection = self.connection
        row = connection.execute("SELECT MIN(started_at) FROM monitor_closed_windows WHERE grain=? "
                                 "AND revision IS NULL", (DAY,)).fetchone()
        if row[0]:
            day = datetime.fromisoformat(row[0])
        else:
            latest = connection.execute("SELECT MAX(started_at) FROM monitor_closed_windows WHERE grain=?",
                                        (DAY,)).fetchone()[0]
            day = datetime.fromisoformat(latest) + timedelta(days=1) if latest else first_day
        end = day + timedelta(days=1)
        if end > hour_boundary:
            return False
        start, stop = (timestamp(value.isoformat()) for value in (day, end))
        connection.execute("DELETE FROM monitor_closed_metrics WHERE grain=? AND started_at=?", (DAY, start))
        StatisticalReader.write_closed_day(connection, start, stop)
        connection.execute("INSERT INTO monitor_closed_windows(grain,started_at,revision) VALUES (?,?,?) "
                           "ON CONFLICT(grain,started_at) DO UPDATE SET revision=excluded.revision",
                           (DAY, start, revision))
        return True

    def _prune(self, *, now=None, force=False, initial=False) -> int:
        now = now or datetime.now(timezone.utc)
        state = self.connection.execute("SELECT cutoff,pruned_at FROM retention").fetchone()
        if not force and state[1] and now - datetime.fromisoformat(state[1]) < timedelta(hours=1):
            return 0
        if self._pending_import_bytes(self.legacy_paths()):
            return 0
        target = max(state[0], timestamp((now - timedelta(days=DETAIL_DAYS)).isoformat(), required=True))
        first = self.connection.execute("SELECT activity_at FROM detail_expiry WHERE activity_at<? "
                                        "ORDER BY activity_at LIMIT 1", (target,)).fetchone()
        cutoff = target
        if first and first[0] and not initial:
            hour_end = bucket_floor(datetime.fromisoformat(first[0]), HOUR) + timedelta(hours=1)
            cutoff = min(target, timestamp(hour_end.isoformat(), required=True))
        self.connection.execute("CREATE TEMP TABLE IF NOT EXISTS expired_requests (request_id TEXT PRIMARY KEY)")
        self.connection.execute("DELETE FROM expired_requests")
        self.connection.execute(
            "INSERT INTO expired_requests SELECT request_id FROM detail_expiry WHERE activity_at<? "
            "ORDER BY activity_at,request_id LIMIT ?", (cutoff, -1 if initial else PRUNE_BATCH))
        removed = self.connection.execute("SELECT COUNT(*) FROM expired_requests").fetchone()[0]
        history_changed = archive_expired(self.connection, target, has_detail=bool(removed))
        self.connection.execute("DELETE FROM calls WHERE segment_id IN (SELECT segment_id FROM segments "
                                "WHERE request_id IN (SELECT request_id FROM expired_requests))")
        for table in ("segments", "requests", "detail_expiry"):
            self.connection.execute(f"DELETE FROM {table} WHERE request_id IN (SELECT request_id FROM expired_requests)")
        pending = self.connection.execute("SELECT activity_at FROM detail_expiry WHERE activity_at<? "
                                          "ORDER BY activity_at LIMIT 1", (target,)).fetchone()
        cutoff = max(state[0], pending[0]) if pending else target
        self.connection.execute("DELETE FROM processes WHERE COALESCE(json_extract(payload,'$.started_at'),'')<?",
                                (cutoff,))
        self.connection.execute("UPDATE retention SET cutoff=?,pruned_at=?",
                                (cutoff, "" if pending else timestamp(now.isoformat(), required=True)))
        if history_changed:
            self.connection.execute("UPDATE meta SET revision=revision+1,epoch=lower(hex(randomblob(16)))")
        if not initial:
            self.connection.execute(f"PRAGMA incremental_vacuum({VACUUM_PAGES})").fetchall()
        return removed

    def legacy_paths(self):
        return sorted(self.directory.glob("events-*.jsonl*"))

    def _pending_import_bytes(self, paths):
        pending = 0
        for path in paths:
            try:
                info = path.stat()
            except FileNotFoundError:
                # La rotazione può togliere il nome fra l'elenco e la lettura.
                # Rimanda la soglia senza far fallire il lotto che sta scrivendo.
                return pending + 1
            cursor = self.connection.execute("SELECT position FROM ingest WHERE device=? AND inode=?",
                                             (info.st_dev, info.st_ino)).fetchone()
            consumed = cursor[0] if cursor and cursor[0] <= info.st_size else 0
            pending += info.st_size - consumed
        return pending

    def ingest(self, paths: Iterable[Path], *, max_events: int = 1000) -> dict[str, int]:
        """Legge solo righe complete. Posizione per inode: rinomina ≠ nuova acquisizione."""
        if type(max_events) is not int or not 1 <= max_events <= 10000:
            raise ValueError("invalid_ingest_limit")
        paths = tuple(paths)
        changed: set[str] = set()
        read = invalid = scanned_bytes = 0
        with self.connection:
            # Un solo commit del batch: RELEASE del primo SAVEPOINT altrimenti
            # sincronizza ogni riga e lascia eventi senza cursore dopo un errore.
            if not self.connection.in_transaction:
                # Prenota la scrittura prima di leggere il cursore: due pagine
                # concorrenti non devono aggiornare uno snapshot WAL superato.
                self.connection.execute("BEGIN IMMEDIATE")
            self._prune()
            for path in paths:
                if read >= max_events or scanned_bytes >= MAX_SCAN_BYTES:
                    break
                fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                with os.fdopen(fd, "rb") as source:
                    stat = os.fstat(source.fileno())
                    key = (stat.st_dev, stat.st_ino)
                    old = self.connection.execute("SELECT * FROM ingest WHERE device=? AND inode=?", key).fetchone()
                    position = old["position"] if old else 0
                    truncated = position > stat.st_size
                    skipping = bool(old["skipping"]) if old and not truncated else False
                    source.seek(0 if truncated else position)
                    bad = 0
                    while read < max_events and scanned_bytes < MAX_SCAN_BYTES:
                        position = source.tell()
                        line = source.readline(MAX_LINE_BYTES + 1)
                        scanned_bytes += len(line)
                        if not line:
                            break
                        if skipping or len(line) > MAX_LINE_BYTES:
                            if not skipping:
                                bad += 1
                                read += 1
                            skipping = not line.endswith(b"\n")
                            continue
                        if not line.endswith(b"\n"):
                            source.seek(position)
                            break
                        self.connection.execute("SAVEPOINT monitor_line")
                        try:
                            event = normalize_event(json.loads(line))
                            segment = self._apply(event)
                            if segment:
                                changed.add(segment)
                        except (ValueError, TypeError, UnicodeError, RecursionError):
                            self.connection.execute("ROLLBACK TO monitor_line")
                            bad += 1
                        self.connection.execute("RELEASE monitor_line")
                        read += 1
                    self.connection.execute("INSERT OR REPLACE INTO ingest VALUES (?,?,?,?,?,?)",
                                            (*key, source.tell(), (old["invalid_lines"] if old else 0) + bad,
                                             (old["truncations"] if old else 0) + int(truncated),
                                             int(skipping)))
                    invalid += bad
            if changed:
                revision = self.connection.execute("SELECT revision FROM meta").fetchone()[0] + 1
                self._refresh(changed, revision)
                self.connection.execute("UPDATE meta SET revision=?", (revision,))
        self._maintain_closed()
        return {"lines_read": read, "invalid_lines": invalid, "segments_changed": len(changed),
                "pending_bytes": self._pending_import_bytes(paths)}

    def get_request(self, request_id: str) -> dict[str, Any] | None:
        request_id = identifier(request_id, required=True)
        self._refresh_states()
        row = self.connection.execute("SELECT payload FROM requests WHERE request_id=? "
                                      "ORDER BY revision DESC LIMIT 1", (request_id,)).fetchone()
        if not row or row[0] is None:
            return None
        view = json.loads(row[0])
        view["segments"] = [json.loads(row[0]) for row in self.connection.execute(
            "SELECT payload FROM segments WHERE request_id=?", (request_id,))]
        view["calls"] = [json.loads(row[0]) for row in self.connection.execute(
            "SELECT c.payload FROM calls c JOIN segments s ON c.segment_id=s.segment_id "
            "WHERE s.request_id=? ORDER BY c.started_at,c.call_id", (request_id,))]
        return view

    def _detail_expired(self, value: str, kind: str) -> bool:
        return self.connection.execute("SELECT 1 FROM expired_details WHERE digest=?",
                                       (detail_digest(value, kind),)).fetchone() is not None

    def request_detail_expired(self, request_id: str) -> bool:
        return self._detail_expired(identifier(request_id, required=True), "request")

    def list_requests(self, filters: Mapping[str, Any], *, limit: int = 50,
                      cursor: str | None = None) -> dict[str, Any]:
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("invalid_page_limit")
        return self._read_requests(filters, limit=limit, cursor=cursor)

    def _read_requests(self, filters: Mapping[str, Any], *, limit: int,
                       cursor: str | None = None) -> dict[str, Any]:
        self._refresh_states()
        allowed = {"from", "to", "owner_id", "channel", "origin", "status",
                   "provider", "level", "physical_model_key"}
        if set(filters) - allowed:
            raise ValueError("invalid_filter")
        values = {name: timestamp(filters.get(name), required=True) for name in ("from", "to")}
        delta = datetime.fromisoformat(values["to"]) - datetime.fromisoformat(values["from"])
        if not timedelta(0) < delta <= timedelta(days=RETENTION_DAYS):
            raise ValueError("invalid_period")
        values.update({name: identifier(filters[name], required=True) for name in allowed - {"from", "to"}
                       if filters.get(name) is not None})
        digest = hashlib.sha256(_json(values).encode()).hexdigest()
        state = self.connection.execute("SELECT revision,epoch FROM meta").fetchone()
        revision, epoch = state[0], state[1]
        after = None
        if cursor:
            try:
                if len(cursor) > 2048:
                    raise ValueError("cursor_too_long")
                token = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
                if token["epoch"] != epoch or token["filters"] != digest or count(token["revision"]) is None or (
                    token["revision"] > revision
                ):
                    raise ValueError("cursor_context_mismatch")
                revision = token["revision"]
                after = (timestamp(token["started_at"], required=True),
                         identifier(token["request_id"], required=True))
            except (ValueError, TypeError, KeyError, UnicodeError) as exc:
                raise ValueError("invalid_cursor") from exc
        clauses = ["r.payload IS NOT NULL", "r.started_at>=?", "r.started_at<?"]
        parameters: list[Any] = [revision, revision, values["from"], values["to"]]
        model_filters = {"provider": 0, "level": 1, "physical_model_key": 2}
        for name in allowed - {"from", "to"} - model_filters.keys():
            if name in values:
                clauses.append(f"r.{name}=?")
                parameters.append(values[name])
        selected = [name for name in model_filters if name in values]
        if selected:
            clauses.append("EXISTS (SELECT 1 FROM json_each(r.payload,'$.models') m WHERE " +
                           " AND ".join(f"json_extract(m.value,'$[{model_filters[name]}]')=?"
                                        for name in selected) + ")")
            parameters.extend(values[name] for name in selected)
        if after:
            clauses.append("(r.started_at,r.request_id)<(?,?)")
            parameters.extend(after)
        parameters.append(limit + 1)
        rows = self.connection.execute(
            "SELECT r.payload FROM requests r WHERE r.revision<=? AND r.revision="
            "(SELECT MAX(s.revision) FROM requests s WHERE s.request_id=r.request_id "
            "AND s.revision<=?) AND " + " AND ".join(clauses) +
            " ORDER BY r.started_at DESC,r.request_id DESC LIMIT ?", parameters).fetchall()
        items = [json.loads(row[0]) for row in rows[:limit]]
        next_cursor = None
        if len(rows) > limit:
            last = items[-1]
            next_cursor = base64.urlsafe_b64encode(_json({"filters": digest, "revision": revision, "epoch": epoch,
                "started_at": last["started_at"], "request_id": last["request_id"]}).encode()).decode()
        return {"schema_version": "metnos.monitor/1", "filters": values,
                "items": items, "next_cursor": next_cursor, "revision": revision}

    def aggregate_source(self, filters: Mapping[str, Any], *, cap: int = 100_000) -> dict[str, Any]:
        """Intero filtro, indipendente dalla pagina; limite dichiarato al client."""
        if type(cap) is not int or not 1 <= cap <= 100_000:
            raise ValueError("invalid_aggregation_limit")
        page = self._read_requests(filters, limit=cap)
        values = page["filters"]
        # Le richieste sono selezionate per l'inizio della radice; le chiamate
        # per il proprio inizio, anche quando la radice precede il periodo.
        clauses = ["c.started_at>=?", "c.started_at<?"]
        parameters = [page["revision"], values["from"], values["to"]]
        scope = [name for name in ("owner_id", "channel", "origin", "status") if values.get(name)]
        if scope:
            clauses.append("r.payload IS NOT NULL")
            for name in scope:
                clauses.append(f"r.{name}=?")
                parameters.append(values[name])
        else:
            clauses.append("(r.payload IS NOT NULL OR json_extract(s.payload,'$.event')='unattributed')")
        for name in ("provider", "level", "physical_model_key"):
            if filters.get(name):
                clauses.append(f"c.{name}=?")
                parameters.append(filters[name])
        parameters.append(cap + 1)
        rows = self.connection.execute(
            "SELECT c.payload,s.request_id,json_extract(s.payload,'$.event') AS event "
            "FROM calls c JOIN segments s ON s.segment_id=c.segment_id "
            "LEFT JOIN requests r ON r.request_id=s.request_id AND r.revision="
            "(SELECT MAX(v.revision) FROM requests v WHERE v.request_id=s.request_id AND v.revision<=?) WHERE " +
            " AND ".join(clauses) + " ORDER BY c.started_at,c.call_id LIMIT ?", parameters).fetchall()
        calls = []
        for row in rows[:cap]:
            call = json.loads(row["payload"])
            call["request_id"] = row["request_id"]
            call["attribution"] = "unattributed" if row["event"] == "unattributed" else "request"
            calls.append(call)
        return {"requests": page["items"], "calls": calls, "filters": page["filters"],
                "truncated": bool(page["next_cursor"]) or len(rows) > cap,
                "revision": page["revision"]}

    def health(self, *, now: datetime | None = None) -> dict[str, Any]:
        row = self.connection.execute("SELECT COALESCE(SUM(invalid_lines),0), "
                                      "COALESCE(SUM(truncations),0) FROM ingest").fetchone()
        latest = self.connection.execute(
            "SELECT MAX(COALESCE(json_extract(payload,'$.finished_at'), "
            "json_extract(payload,'$.started_at'))) FROM segments").fetchone()[0]
        now = now or datetime.now(timezone.utc)
        collectors = []
        # Si leggono prima gli ultimi heartbeat: la storia dei processi
        # terminati non deve nascondere i raccoglitori correnti.
        paths = []
        for path in self.directory.glob("health-*.json"):
            try:
                paths.append((path.stat().st_mtime_ns, path))
            except OSError:
                continue
        for _, path in sorted(paths, reverse=True)[:256]:
            try:
                with path.open() as source:
                    payload = json.loads(source.read(64 * 1024))
                observed = timestamp(payload.get("observed_at"), required=True)
                alive = self.alive(payload.get("process_epoch"))
                payload["alive"] = alive
                payload["stale"] = alive is True and not payload.get("stopped") and (
                    now - datetime.fromisoformat(observed)).total_seconds() > 10
                collectors.append(payload)
            except (OSError, ValueError, TypeError, AttributeError):
                continue
        acquired = [item.get("latest_event_at") for item in collectors if item.get("latest_event_at")]
        active = [item for item in collectors if item["alive"] is True and not item.get("stopped")]
        history_truncated = len(paths) > 256
        interrupts = None
        if self.connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='monitor_closed_status'"
        ).fetchone():
            interrupts = self.connection.execute("SELECT interrupts FROM monitor_closed_status").fetchone()
        return {"invalid_lines": row[0], "truncations": row[1],
                "summary_interrupts": interrupts[0] if interrupts else 0,
                "latest_event_at": max(acquired) if acquired else latest,
                "revision": self.connection.execute("SELECT revision FROM meta").fetchone()[0],
                "collectors": collectors, "stale": any(item["stale"] for item in collectors),
                "collector_history_truncated": history_truncated,
                "available": bool(active),
                "active_write_errors": sum(count(item.get("write_errors")) or 0 for item in active),
                "dropped_events": (sum(count(item.get("dropped_events")) or 0 for item in collectors)
                                   if collectors and not history_truncated else None),
                "write_errors": (sum(count(item.get("write_errors")) or 0 for item in collectors)
                                 if collectors and not history_truncated else None)}
