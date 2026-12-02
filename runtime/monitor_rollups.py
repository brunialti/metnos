# SPDX-License-Identifier: MIT
"""Hourly and daily Monitor distributions, without request or call detail."""
from __future__ import annotations

import hashlib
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


def _rollup_schema(table):
    # Each row counts equal observations in a bucket. The distribution keeps
    # exact percentiles and lets both totals and rates merge across buckets.
    return f"""CREATE TABLE IF NOT EXISTS {table} (
      grain INTEGER NOT NULL, started_at TEXT NOT NULL, scope TEXT NOT NULL,
      payload TEXT NOT NULL, weight INTEGER NOT NULL,
      PRIMARY KEY(grain, started_at, scope, payload)) WITHOUT ROWID;"""


ROLLUP_SCHEMA = "\n".join(_rollup_schema(table) for table in ROLLUP_TABLES) + """
CREATE TABLE IF NOT EXISTS expired_details (digest BLOB PRIMARY KEY, day TEXT NOT NULL) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS expired_details_day ON expired_details(day);
"""


def bucket_floor(instant, grain):
    return instant.replace(minute=0, second=0, microsecond=0,
                           hour=instant.hour if grain == HOUR else 0)


def _sql_floor(column, grain):
    return f"substr({column},1,13)||':00:00.000000Z'" if grain == HOUR else (
        f"substr({column},1,10)||'T00:00:00.000000Z'")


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
    sources = (
        ("request_rollups", "r.started_at", f"json_array({request_scope})", request_payload,
         "FROM latest r WHERE r.started_at>=:oldest"),
        ("call_rollups", "c.started_at", f"json_array({request_scope},{call_dims},{unattributed})", call_payload,
         "FROM expired_requests e JOIN segments s USING(request_id) JOIN calls c USING(segment_id) "
         f"LEFT JOIN latest r ON r.request_id=e.request_id WHERE c.started_at>=:oldest "
         f"AND (r.payload IS NOT NULL OR {unattributed})"),
    )
    for table, started, scope, payload, source in sources:
        _merge(connection, table,
               latest + f"SELECT CASE WHEN {started}<:hourly THEN {DAY} ELSE {HOUR} END AS grain,"
               f"CASE WHEN {started}<:hourly THEN {_sql_floor(started, DAY)} ELSE {_sql_floor(started, HOUR)} END "
               f"AS bucket,{scope} AS cohort,{payload} AS metrics,COUNT(*) {source} "
               "GROUP BY grain,bucket,cohort,metrics", params)
    connection.create_function("monitor_detail_digest", 2, detail_digest, deterministic=True)
    connection.execute(latest + "INSERT OR IGNORE INTO expired_details "
                       f"SELECT monitor_detail_digest(request_id,'request'),{_sql_floor('started_at', DAY)} "
                       "FROM latest WHERE started_at>=:oldest", params)
    connection.execute("INSERT OR IGNORE INTO expired_details "
                       f"SELECT monitor_detail_digest(s.segment_id,'segment'),{_sql_floor(':detail', DAY)} "
                       "FROM expired_requests e JOIN segments s USING(request_id)", params)
    return True
