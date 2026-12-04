# SPDX-License-Identifier: MIT
"""Hourly and daily Monitor distributions, without request or call detail."""
from __future__ import annotations

import hashlib
import json
import math
import sys
from collections import Counter
from datetime import datetime, timedelta

DETAIL_DAYS = 30
HOURLY_DAYS = 90
RETENTION_DAYS = 365
HOUR = 3600
DAY = 86400
REQUEST_SCOPE = ("owner_id", "channel", "origin", "status")
CALL_MODEL = ("provider", "level", "physical_model_key")
CALL_FIELDS = ("input_tokens", "output_tokens", "call_wall_ms", "prefill_tokens", "prefill_ms",
               "generation_tokens", "generation_ms", "status", "physical_model_requested",
               "physical_model_reported", "physical_model_attested", "binding_revision")
ROLLUP_TABLES = ("request_rollups", "call_rollups")
REQUEST_HISTOGRAM_SCOPE = (*REQUEST_SCOPE, "models")
CALL_ROLLUP_SCOPE = (*REQUEST_SCOPE, *CALL_MODEL, "unattributed")
CALL_HISTOGRAM_SCOPE = (*CALL_ROLLUP_SCOPE, "unattested_error")


def _rollup_schema(table):
    # Each row counts equal observations in a bucket. The distribution lets
    # totals and rates merge across buckets and is readable by older releases.
    return f"""CREATE TABLE IF NOT EXISTS {table} (
      grain INTEGER NOT NULL, started_at TEXT NOT NULL, scope TEXT NOT NULL,
      payload TEXT NOT NULL, weight INTEGER NOT NULL,
      PRIMARY KEY(grain, started_at, scope, payload)) WITHOUT ROWID;"""


ROLLUP_SCHEMA = "\n".join(_rollup_schema(table) for table in ROLLUP_TABLES) + """
CREATE TABLE IF NOT EXISTS expired_details (digest BLOB PRIMARY KEY, day TEXT NOT NULL) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS expired_details_day ON expired_details(day);
"""


_LOG_STEP = math.log(1.09)
_LOG_MAX = math.log(sys.float_info.max)
_ZERO_BIN = -100_000  # Below the log of every positive SQLite REAL.

HISTOGRAM_SCHEMA = """
CREATE TABLE IF NOT EXISTS duration_histograms (
  kind TEXT NOT NULL, grain INTEGER NOT NULL, started_at TEXT NOT NULL,
  scope TEXT NOT NULL, wall TEXT, active TEXT,
  PRIMARY KEY(kind,grain,started_at,scope)
) WITHOUT ROWID;
"""


CONTINUOUS_SCHEMA = """
CREATE TABLE IF NOT EXISTS monitor_closed_windows (
  grain INTEGER NOT NULL, started_at TEXT NOT NULL, revision INTEGER, progress TEXT,
  PRIMARY KEY(grain,started_at)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS monitor_closed_metrics (
  kind TEXT NOT NULL, grain INTEGER NOT NULL, started_at TEXT NOT NULL,
  part INTEGER NOT NULL, scope TEXT NOT NULL, measures TEXT NOT NULL,
  PRIMARY KEY(kind,grain,started_at,part,scope)
) WITHOUT ROWID;
"""


class _Histogram:
    def __init__(self):
        self.bins = Counter()

    def step(self, value):
        if value is not None and math.isfinite(value):
            bucket = math.floor(math.log(value) / _LOG_STEP) if value > 0 else _ZERO_BIN
            self.bins[bucket] += 1

    def finalize(self):
        return json.dumps(self.bins, separators=(",", ":")) if self.bins else None


class _MergeHistogram(_Histogram):
    def step(self, histogram):
        if histogram:
            self.bins.update(json.loads(histogram))


def _merge_histograms(left, right):
    merged = _MergeHistogram()
    merged.step(left)
    merged.step(right)
    return merged.finalize()


def register_histograms(connection):
    connection.create_aggregate("monitor_histogram", 1, _Histogram)
    connection.create_aggregate("monitor_merge_histograms", 1, _MergeHistogram)
    connection.create_function("monitor_add_histograms", 2, _merge_histograms, deterministic=True)


def histogram_percentiles(current, historical, expected):
    merged = _MergeHistogram()
    merged.step(current)
    merged.step(historical)
    if not expected or merged.bins.total() != expected:
        return None, None
    median_rank, tail_rank = (expected + 1) // 2, (expected * 95 + 99) // 100
    median = None
    count = 0
    for bucket, weight in sorted(merged.bins.items(), key=lambda item: int(item[0])):
        count += weight
        if count >= median_rank:
            index = int(bucket)
            center = 0.0 if index == _ZERO_BIN else math.exp(min((index + 0.5) * _LOG_STEP, _LOG_MAX))
            if median is None:
                median = center
            if count >= tail_rank:
                return median, center


def bucket_floor(instant, grain):
    return instant.replace(minute=0, second=0, microsecond=0,
                           hour=instant.hour if grain == HOUR else 0)


def _sql_floor(column, grain):
    return f"substr({column},1,13)||':00:00.000000Z'" if grain == HOUR else (
        f"substr({column},1,10)||'T00:00:00.000000Z'")


def _dirty_windows(instants):
    # Keep this in SQLite so an older writer using schema 3 also invalidates
    # derived data when it updates the same index after a rollback.
    return "\n".join(
        "INSERT INTO monitor_closed_windows(grain,started_at) "
        f"SELECT {grain},{_sql_floor('observed_at', grain)} FROM ({instants}) "
        "WHERE observed_at IS NOT NULL AND "
        f"{_sql_floor('observed_at', grain)}<=(SELECT MAX(started_at) FROM monitor_closed_windows "
        f"WHERE grain={grain}) ON CONFLICT(grain,started_at) DO UPDATE SET revision=NULL,progress=NULL;"
        for grain in (HOUR, DAY)
    )


def continuous_schema():
    affected_calls = ("SELECT c.started_at FROM calls c JOIN segments s USING(segment_id) "
                      "WHERE s.request_id=NEW.request_id")
    changes = (
        ("request_insert", "INSERT ON requests", "", "SELECT NEW.started_at AS observed_at UNION ALL "
         "SELECT started_at FROM requests WHERE request_id=NEW.request_id AND revision="
         "(SELECT MAX(revision) FROM requests WHERE request_id=NEW.request_id AND revision<NEW.revision) "
         f"UNION ALL {affected_calls}"),
        ("request_delete", "DELETE ON requests", "", "SELECT OLD.started_at AS observed_at"),
        ("call_insert", "INSERT ON calls", "", "SELECT NEW.started_at AS observed_at"),
        ("call_update", "UPDATE ON calls", "WHEN OLD.payload IS NOT NEW.payload OR OLD.started_at IS NOT NEW.started_at",
         "SELECT OLD.started_at AS observed_at UNION ALL SELECT NEW.started_at"),
        ("call_delete", "DELETE ON calls", "", "SELECT OLD.started_at AS observed_at"),
        ("segment_scope", "UPDATE ON segments", "WHEN OLD.request_id IS NOT NEW.request_id OR "
         "(json_extract(OLD.payload,'$.event')='unattributed') IS NOT "
         "(json_extract(NEW.payload,'$.event')='unattributed')",
         "SELECT started_at AS observed_at FROM calls WHERE segment_id=NEW.segment_id"),
    )
    return CONTINUOUS_SCHEMA + "\n".join(
        f"CREATE TRIGGER IF NOT EXISTS monitor_closed_{name} AFTER {change} {when} BEGIN\n"
        f"{_dirty_windows(instants)}\nEND;" for name, change, when, instants in changes)


def history_cutoffs(detail_cutoff):
    detail = datetime.fromisoformat(detail_cutoff)
    return tuple(bucket_floor(detail - timedelta(days=age - DETAIL_DAYS), DAY)
                 .isoformat(timespec="microseconds").replace("+00:00", "Z")
                 for age in (HOURLY_DAYS, RETENTION_DAYS))


def detail_digest(value, kind="request"):
    return hashlib.sha256(f"{kind}\0{value}".encode()).digest()


def _json_fields(source, names):
    return ",".join(f"'{name}',json_extract({source},'$.{name}')" for name in names)


def _merge(connection, table, select, params):
    connection.execute(
        f"INSERT INTO {table}(grain,started_at,scope,payload,weight) {select} "
        "ON CONFLICT(grain,started_at,scope,payload) DO UPDATE SET weight=weight+excluded.weight", params)


def unattested_error(status, reported):
    return f"({status} IN ('error','timeout','cancelled') AND COALESCE({reported},'')='')"


def _merge_archived_histograms(connection, select, params):
    connection.execute(
        "INSERT INTO duration_histograms(kind,grain,started_at,scope,wall,active) " + select +
        " ON CONFLICT(kind,grain,started_at,scope) DO UPDATE SET "
        "wall=monitor_add_histograms(wall,excluded.wall),active=monitor_add_histograms(active,excluded.active)",
        params)


def archive_expired(connection, detail_cutoff, *, has_detail):
    hourly, oldest = history_cutoffs(detail_cutoff)
    params = {"hourly": hourly, "oldest": oldest, "detail": detail_cutoff}
    archive_changed = False
    for table in ROLLUP_TABLES:
        _merge(connection, table,
               f"SELECT {DAY},{_sql_floor('started_at', DAY)} AS day,scope,payload,SUM(weight) "
               f"FROM {table} WHERE grain={HOUR} AND started_at>=:oldest AND started_at<:hourly "
               "GROUP BY day,scope,payload", params)
        removed = connection.execute(
            f"DELETE FROM {table} WHERE (grain={HOUR} AND started_at<:hourly) OR "
            f"(grain={DAY} AND started_at<:oldest)", params).rowcount
        archive_changed |= removed > 0
    _merge_archived_histograms(connection,
        f"SELECT kind,{DAY},{_sql_floor('started_at', DAY)} AS day,scope,"
        "monitor_merge_histograms(wall),monitor_merge_histograms(active) FROM duration_histograms "
        f"WHERE grain={HOUR} AND started_at>=:oldest AND started_at<:hourly GROUP BY kind,day,scope", params)
    removed = connection.execute(
        f"DELETE FROM duration_histograms WHERE (grain={HOUR} AND started_at<:hourly) OR "
        f"(grain={DAY} AND started_at<:oldest)", params).rowcount
    archive_changed |= removed > 0
    connection.execute("DELETE FROM expired_details WHERE day<:oldest", params)
    if not has_detail:
        return archive_changed

    # Only the last revision of a request contributes. A call has its own
    # bucket, and retains the request's filter dimensions after deletion.
    latest = """WITH latest AS (
      SELECT r.* FROM expired_requests e JOIN requests r USING(request_id)
      WHERE r.revision=(SELECT MAX(v.revision) FROM requests v WHERE v.request_id=e.request_id)
        AND r.payload IS NOT NULL
    ) """
    request_scope = ",".join(f"r.{name}" for name in REQUEST_SCOPE)
    request_payload = (f"json_object({_json_fields('r.payload', ('models', 'e2e_wall_ms', 'e2e_active_ms'))},"
                       "'coverage',json_object('dropped_events',json_extract(r.payload,'$.coverage.dropped_events'),"
                       "'chain_complete',json_extract(r.payload,'$.coverage.chain_complete'),"
                       "'calls_complete',json_extract(r.payload,'$.coverage.calls_complete')),"
                       "'metrics',json_object('tokens',json_extract(r.payload,'$.metrics.tokens'),"
                       "'request_output_tps',json_extract(r.payload,'$.metrics.request_output_tps')))")
    call_dims = ",".join(f"c.{name}" for name in CALL_MODEL)
    unattributed = "json_extract(s.payload,'$.event')='unattributed'"
    call_payload = f"json_object({_json_fields('c.payload', CALL_MODEL + CALL_FIELDS)})"
    call_error = unattested_error("json_extract(c.payload,'$.status')",
                                  "json_extract(c.payload,'$.physical_model_reported')")
    sources = (
        ("request", "r.started_at", request_scope, request_payload,
         "json_extract(r.payload,'$.models')", "json_extract(r.payload,'$.e2e_wall_ms')",
         "json_extract(r.payload,'$.e2e_active_ms')",
         "FROM latest r WHERE r.started_at>=:oldest"),
        ("call", "c.started_at", f"{request_scope},{call_dims},{unattributed}", call_payload,
         call_error, "json_extract(c.payload,'$.call_wall_ms')", "NULL",
         "FROM expired_requests e JOIN segments s USING(request_id) JOIN calls c USING(segment_id) "
         f"LEFT JOIN latest r ON r.request_id=e.request_id WHERE c.started_at>=:oldest "
         f"AND (r.payload IS NOT NULL OR {unattributed})"),
    )
    for kind, started, scope, payload, extra, wall, active, source in sources:
        bucket = (f"CASE WHEN {started}<:hourly THEN {DAY} ELSE {HOUR} END AS grain,"
                  f"CASE WHEN {started}<:hourly THEN {_sql_floor(started, DAY)} "
                  f"ELSE {_sql_floor(started, HOUR)} END AS bucket")
        _merge(connection, f"{kind}_rollups",
               latest + f"SELECT {bucket},json_array({scope}) AS cohort,{payload} AS metrics,COUNT(*) {source} "
               "GROUP BY grain,bucket,cohort,metrics", params)
        _merge_archived_histograms(connection,
            latest + f"SELECT '{kind}',{bucket},json_array({scope},{extra}) AS cohort,"
            f"monitor_histogram({wall}),monitor_histogram({active}) {source} "
            "GROUP BY grain,bucket,cohort", params)
    connection.create_function("monitor_detail_digest", 2, detail_digest, deterministic=True)
    connection.execute(latest + "INSERT OR IGNORE INTO expired_details "
                       f"SELECT monitor_detail_digest(request_id,'request'),{_sql_floor('started_at', DAY)} "
                       "FROM latest WHERE started_at>=:oldest", params)
    connection.execute("INSERT OR IGNORE INTO expired_details "
                       f"SELECT monitor_detail_digest(s.segment_id,'segment'),{_sql_floor(':detail', DAY)} "
                       "FROM expired_requests e JOIN segments s USING(request_id)", params)
    return True
