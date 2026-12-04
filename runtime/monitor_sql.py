# SPDX-License-Identifier: MIT
"""Statistiche Monitor in SQLite; solo risultati aggregati escono dal DB.

I parametri sono già validati da MonitorIndex.list_requests. Le SELECT non
hanno limiti sui campioni. Per i periodi lunghi i percentili combinano
istogrammi. Solo i grafici sono limitati a 500 intervalli e 12 serie.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta

from monitor_rollups import (
    CALL_FIELDS, CALL_HISTOGRAM_SCOPE, CALL_MODEL, CALL_ROLLUP_SCOPE, DAY, HOUR,
    REQUEST_HISTOGRAM_SCOPE, REQUEST_SCOPE, bucket_floor, histogram_percentiles, history_cutoffs, unattested_error,
)
from monitor_views import MAX_BUCKETS, MAX_SERIES, _BUCKET_SECONDS, _identity


def _cell(value, known, total, **extra):
    return {"value": value, "known": known, "total": total, **extra}


def _rate(row, name):
    numerator, duration = row.get(name + "_tokens") or 0, row.get(name + "_ms") or 0
    return _cell(1000 * numerator / duration if duration else None,
                 row.get(name + "_known") or 0, row.get("total", 0),
                 numerator=numerator, denominator_ms=duration, max=row.get(name + "_max"))


def _call_cells(row):
    total = row.get("total", 0)
    result = {name: _cell(row.get(name), row.get(name + "_known", 0), total,
                          complete=row.get(name + "_known", 0) == total)
              for name in ("input_tokens", "output_tokens")}
    result.update({name: _rate(row, name) for name in (
        "prefill_tps", "generation_tps", "call_output_tps")})
    result.update({name: _cell(row.get(name), row.get("duration_known", 0), total,
                               max=row.get("call_max_ms"))
                   for name in ("call_mean_ms", "call_p50_ms", "call_p95_ms")})
    complete = row.get("complete", 0)
    result["coverage_pct"] = _cell(100 * complete / total if total else None, complete, total)
    return result


def _request_cells(row):
    total, complete = row.get("total", 0), row.get("complete", 0)
    result = {"request_output_tps": _rate(row, "request_output_tps"),
              "coverage_pct": _cell(100 * complete / total if total else None, complete, total),
              "dropped_events": _cell(row.get("drops"), row.get("drops_known", 0), total)}
    for percentile in ("p50", "p95"):
        result[f"e2e_{percentile}_ms"] = _cell(row.get(f"wall_{percentile}_ms"),
                                                row.get("wall_known", 0), total, max=row.get("wall_max_ms"))
    return result


def _percentiles(field, rank, count, prefix):
    # Rango più vicino: ceil(n * p). I nulli sono ordinati dopo i valori.
    ranks = ((50, f"({count}+1)/2"), (95, f"({count}*95+99)/100"))
    return ",".join(f"MAX(CASE WHEN {rank}>=({target}) AND {rank}-weight<({target}) "
                    f"THEN {field} END) AS {prefix}_p{pct}_ms" for pct, target in ranks)


def _rank(field, partition, identity):
    return (f"SUM(weight) OVER (PARTITION BY {partition} ORDER BY {field} IS NULL,{field},{identity} "
            "ROWS UNBOUNDED PRECEDING)")


def _rate_fields(name):
    return f"{name}_tokens", f"{name}_ms", f"{name}_known", f"{name}_max"


def _rate_columns(tokens, duration, name, condition="1"):
    valid = f"({condition}) AND {tokens} IS NOT NULL AND {duration}>0"
    tokens_field, duration_field, known_field, max_field = _rate_fields(name)
    return (f"COALESCE(SUM(CASE WHEN {valid} THEN weight*{tokens} END),0) AS {tokens_field}, "
            f"COALESCE(SUM(CASE WHEN {valid} THEN weight*{duration} END),0) AS {duration_field}, "
            f"COALESCE(SUM(CASE WHEN {valid} THEN weight END),0) AS {known_field}, "
            f"MAX(CASE WHEN {valid} THEN 1000.0*{tokens}/{duration} END) AS {max_field}")


def _call_columns():
    rates = ",".join(_rate_columns(tokens, duration, name) for tokens, duration, name in (
        ("prefill_tokens", "prefill_ms", "prefill_tps"),
        ("generation_tokens", "generation_ms", "generation_tps"),
        ("output_tokens", "call_wall_ms", "call_output_tps")))
    return (
        "SUM(weight) AS total, "
        "SUM(weight*(input_tokens IS NOT NULL)) AS input_tokens_known,SUM(weight*input_tokens) AS input_tokens, "
        "SUM(weight*(output_tokens IS NOT NULL)) AS output_tokens_known,SUM(weight*output_tokens) AS output_tokens, "
        "SUM(weight*(call_wall_ms IS NOT NULL)) AS duration_known, MAX(call_wall_ms) AS call_max_ms, "
        "TOTAL(weight*call_wall_ms) AS duration_sum_ms, " + rates + ","
        "SUM(weight*(input_tokens IS NOT NULL AND output_tokens IS NOT NULL "
        "AND call_wall_ms IS NOT NULL)) AS complete, "
        "SUM(weight*(status IN ('error','timeout','cancelled'))) AS errors,"
        "SUM(weight*unattributed) AS unattributed,SUM(weight*unattested_error) AS unattested_errors"
    )


def _request_projection():
    fields = {"wall": "e2e_wall_ms", "active": "e2e_active_ms", "drops": "coverage.dropped_events",
              "chain_complete": "coverage.chain_complete", "calls_complete": "coverage.calls_complete",
              "request_rate": "metrics.request_output_tps"}
    projections = [f"json_extract(payload,'$.{path}') AS {name}" for name, path in fields.items()]
    for name in ("input_tokens", "output_tokens"):
        path = f"metrics.tokens.{name}"
        projections.extend((f"json_extract(payload,'$.{path}.value') AS {name}",
            f"COALESCE(json_extract(payload,'$.{path}.known_calls'),0) AS {name}_known",
            f"CASE WHEN COALESCE(json_extract(payload,'$.{path}.total_calls_known'),1) "
            f"THEN json_extract(payload,'$.{path}.total_calls') END AS {name}_expected",
            f"json_extract(payload,'$.{path}.complete') AS {name}_raw_complete"))
    return ",".join(projections)


def _request_completeness():
    return ",".join(f"COALESCE({name}_raw_complete AND {name}_expected IS NOT NULL "
                    f"AND {name}_known={name}_expected,0) AS {name}_complete"
                    for name in ("input_tokens", "output_tokens"))


def _request_columns():
    counters = []
    for name in ("input_tokens", "output_tokens"):
        counters.extend((f"SUM(weight*{name}) AS {name}", f"SUM(weight*{name}_known) AS {name}_known",
            f"CASE WHEN COUNT({name}_expected)=COUNT(*) "
            f"THEN SUM(weight*{name}_expected) END AS {name}_expected",
            f"MIN({name}_complete) AS {name}_complete"))
    return (
        "SUM(weight) AS total,SUM(weight*(status='completed')) AS completed, "
        "SUM(weight*(status='completed' AND chain_complete AND calls_complete "
        "AND input_tokens_complete AND output_tokens_complete "
        "AND active IS NOT NULL AND wall IS NOT NULL)) AS complete, "
        "SUM(weight*drops) AS drops,SUM(weight*(drops IS NOT NULL)) AS drops_known,"
        "SUM(weight*(wall IS NOT NULL)) AS wall_known, MAX(wall) AS wall_max_ms, "
        "SUM(weight*(active IS NOT NULL)) AS active_known," +
        _rate_columns("output_tokens", "wall", "request_output_tps",
                      "status='completed' AND output_tokens_complete AND "
                      "output_tokens_expected>0 AND request_rate IS NOT NULL") + "," + ",".join(counters)
    )


_TOKEN_COLUMNS = tuple(name + suffix for name in ("input_tokens", "output_tokens") for suffix in ("", "_known"))
_CALL_METRICS = ("total", *_TOKEN_COLUMNS, "duration_known", "call_max_ms", "duration_sum_ms", "complete",
                 "errors", "unattributed", "unattested_errors",
                 *_rate_fields("prefill_tps"), *_rate_fields("generation_tps"), *_rate_fields("call_output_tps"),
                 "identity_sample", "wall_histogram")
_REQUEST_METRICS = ("total", "completed", "complete", "drops", "drops_known", "wall_known", "active_known",
                    "wall_max_ms", *_TOKEN_COLUMNS, "input_tokens_expected", "output_tokens_expected",
                    "input_tokens_complete", "output_tokens_complete",
                    *_rate_fields("request_output_tps"),
                    "wall_histogram", "active_histogram")
_COMPACT_SCOPE = {"request": REQUEST_HISTOGRAM_SCOPE,
                  "call": (*REQUEST_SCOPE, *CALL_MODEL, "unattested_error", "physical_model_requested",
                           "physical_model_reported", "physical_model_attested", "binding_revision")}
_COMPACT_METRICS = {"request": _REQUEST_METRICS, "call": _CALL_METRICS}


def _merge_columns(kind):
    columns = []
    for name in _COMPACT_METRICS[kind]:
        if name.endswith("_expected"):
            expression = f"CASE WHEN COUNT({name})=COUNT(*) THEN SUM({name}) END"
        else:
            if name.endswith("_histogram"):
                aggregate = "monitor_merge_histograms"
            elif name.endswith(("_max", "_max_ms")):
                aggregate = "MAX"
            elif name.endswith("_complete") or name == "identity_sample":
                aggregate = "MIN"
            else:
                aggregate = "SUM"
            expression = f"{aggregate}({name})"
        columns.append(f"{expression} AS {name}")
    return ",".join(columns)


def _unpack(column, names):
    return ",".join(f"json_extract({column},'$[{position}]') AS {name}"
                    for position, name in enumerate(names))


def _compact(kind, slot):
    """Produce sufficient statistics from detailed or archived observations."""
    if kind == "request":
        cohort = "cohort"
        projected = ("request_id,weight,status,"
                     "json_array(owner_id,channel,origin,status,json_extract(payload,'$.models')) AS cohort,"
                     f"{slot} AS slot," + _request_projection())
        analytical = "SELECT *," + _request_completeness() + " FROM compact_projected"
        fields = (_request_columns() + ",monitor_histogram(wall) FILTER (WHERE request_id<>'') AS wall_histogram,"
                  "monitor_histogram(active) FILTER (WHERE request_id<>'') AS active_histogram")
    else:
        projected = ("call_id,started_at,payload,weight,unattributed,owner_id,channel,origin,request_status,"
                     "provider,level,physical_model_key," +
                     ",".join(f"json_extract(payload,'$.{name}') AS {name}" for name in CALL_FIELDS) +
                     f",{slot} AS slot")
        scope = ("request_status" if name == "status" else name for name in _COMPACT_SCOPE[kind])
        cohort = "json_array(" + ",".join(scope) + ")"
        analytical = ("SELECT *," + unattested_error("status", "physical_model_reported") +
                      " AS unattested_error FROM compact_projected")
        identity_fields = (*CALL_MODEL, "physical_model_requested", "physical_model_reported",
                           "physical_model_attested")
        identity = ",".join(f"'{name}',payload->'$.{name}'" for name in identity_fields)
        fields = (_call_columns() + ",monitor_histogram(call_wall_ms) FILTER (WHERE call_id<>'') AS wall_histogram,"
                  f"MIN(json_array(started_at,hex(call_id),json_object({identity}))) AS identity_sample")
    return (f", compact_projected AS (SELECT {projected} FROM scoped_{kind}s), compact_analytical AS ({analytical}), "
            f"compact AS (SELECT slot,{cohort} AS cohort,{fields} FROM compact_analytical "
            "GROUP BY slot,cohort) ")


def _rollup_source(table, dimensions, values="weight,payload"):
    fields = ",".join(f"json_extract(scope,'$[{i}]') AS {name}" for i, name in enumerate(dimensions))
    return (f"(SELECT started_at,{values},{fields} FROM {table} "
            f"WHERE :history_resolution>0 AND started_at<:to AND ((grain={HOUR} AND started_at>=:hour_from) "
            f"OR (grain={DAY} AND started_at>=:day_from)))")


def _iso(instant):
    return instant.isoformat(timespec="microseconds").replace("+00:00", "Z")


class StatisticalReader:
    def __init__(self, connection, filters, revision, *, model_grouping="identity", chart_points=MAX_BUCKETS):
        self.connection, self.filters = connection, filters
        self.grouping = model_grouping
        self.start, self.end = (datetime.fromisoformat(filters[name]) for name in ("from", "to"))
        cutoff = connection.execute("SELECT cutoff FROM retention").fetchone()[0]
        self.history_resolution = 0
        if cutoff and filters["from"] < cutoff:
            hourly, _ = history_cutoffs(cutoff)
            self.history_resolution = DAY if filters["from"] < hourly else HOUR
        archive_starts = {name: bucket_floor(self.start, grain).isoformat(timespec="microseconds")
                          .replace("+00:00", "Z") for name, grain in (("hour_from", HOUR), ("day_from", DAY))}
        if self.history_resolution:
            self.start = bucket_floor(self.start, self.history_resolution)
        seconds = (self.end - self.start).total_seconds()
        self.use_histograms = bool(self.history_resolution or seconds > 7 * DAY)
        grain = self.history_resolution or 1
        points = min(chart_points, MAX_BUCKETS)
        self.bucket_seconds = next((size for size in _BUCKET_SECONDS if size % grain == 0
                                    and seconds / size <= points),
                                   math.ceil(seconds / (grain * points)) * grain)
        self.use_closed = self.bucket_seconds >= HOUR and bool(connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='monitor_closed_windows'").fetchone())
        if self.use_closed:
            grain = DAY if self.bucket_seconds % DAY == 0 else HOUR
            self.start = bucket_floor(self.start, grain)
            seconds = (self.end - self.start).total_seconds()
            if seconds > points * self.bucket_seconds or self.bucket_seconds % grain:
                self.bucket_seconds = math.ceil(seconds / (grain * points)) * grain
            self.use_histograms = True
        self.bucket_count = math.ceil(seconds / self.bucket_seconds)
        self.params = {**filters, **archive_starts, "revision": revision, "bucket_seconds": self.bucket_seconds,
                       "history_resolution": self.history_resolution,
                       "bucket_from": _iso(self.start)}
        if self.use_closed:
            self._closed_ranges(revision)

    def _closed_ranges(self, revision):
        start, end = self.filters["from"], self.filters["to"]
        daily = self.bucket_seconds % DAY == 0 and self.start == bucket_floor(self.start, DAY)
        windows = self.connection.execute(
            "SELECT grain,started_at FROM monitor_closed_windows WHERE revision<=? "
            "AND started_at>=? AND started_at<? AND (grain=? OR ?) ORDER BY started_at,grain DESC",
            (revision, start, end, HOUR, daily))
        used, spans = [], []
        cursor = start
        for grain, stamp in windows:
            if stamp < cursor:
                continue
            boundary = _iso(datetime.fromisoformat(stamp) + timedelta(seconds=grain))
            if boundary > end:
                continue
            if cursor < stamp:
                spans.append((cursor, stamp))
            cursor = boundary
            used.append((grain, stamp))
        if cursor < end:
            spans.append((cursor, end))
        self.params.update(closed_windows=json.dumps(used), raw_spans=json.dumps(spans))

    @staticmethod
    def _request_conditions(filters, models):
        conditions = [f"r.{name}=:{name}" for name in REQUEST_SCOPE if name in filters]
        selected = [f"json_extract(m.value,'$[{index}]')=:{name}"
                    for index, name in enumerate(CALL_MODEL) if name in filters]
        if selected:
            conditions.append(f"EXISTS (SELECT 1 FROM json_each({models}) m WHERE " +
                              " AND ".join(selected) + ")")
        return conditions

    @staticmethod
    def _archived_call_conditions(filters):
        return [f"c.{name}=:{name}" for name in REQUEST_SCOPE + CALL_MODEL if name in filters]

    @classmethod
    def _scope(cls, filters, *, archives=True, spans=False, bounded_kind=None):
        scope = [f"r.{name}=:{name}" for name in REQUEST_SCOPE if name in filters]
        calls = ["c.started_at>=:from", "c.started_at<:to", *scope,
                 *(f"c.{name}=:{name}" for name in CALL_MODEL if name in filters)]
        calls.append("r.payload IS NOT NULL" if scope else
                     "(r.payload IS NOT NULL OR json_extract(s.payload,'$.event')='unattributed')")
        request_fields = "r.started_at,r.owner_id,r.channel,r.origin,r.status,r.payload"
        call_fields = "c.started_at,c.provider,c.level,c.physical_model_key,c.payload"
        call_scope = "{source}.owner_id,{source}.channel,{source}.origin,{source}.status AS request_status"
        request_filter = " AND ".join(["r.payload IS NOT NULL",
                                       *cls._request_conditions(filters, "json_extract(r.payload,'$.models')")])
        if bounded_kind:
            alias = bounded_kind[0]
            bound = (f"({alias}.started_at,{alias}.rowid)>(:after_at,:after_rowid) "
                     f"AND ({alias}.started_at,{alias}.rowid)<=(:through_at,:through_rowid)")
            if bounded_kind == "request":
                request_filter += " AND " + bound
            else:
                calls.append(bound)
        archived_filter = " AND ".join(cls._archived_call_conditions(filters)) or "1"
        span = ""
        request_table, call_table = "requests r", "calls c"
        if spans:
            span = ("spans AS (SELECT json_extract(value,'$[0]') AS lo,json_extract(value,'$[1]') AS hi "
                    "FROM json_each(:raw_spans)), ")
            request_table = "spans b CROSS JOIN requests r ON r.started_at>=b.lo AND r.started_at<b.hi"
            call_table = "spans b CROSS JOIN calls c ON c.started_at>=b.lo AND c.started_at<b.hi"
        latest = ("(SELECT MAX(v.revision) FROM requests v WHERE v.request_id={request_id} "
                  "AND v.revision<=:revision)")
        requests = (f"SELECT r.request_id,{request_fields},1 AS weight FROM {request_table} "
                    f"WHERE r.started_at>=:from AND r.started_at<:to AND {request_filter} "
                    f"AND r.revision={latest.format(request_id='r.request_id')}")
        call_rows = (f"SELECT c.call_id,{call_fields},1 AS weight,"
                     "json_extract(s.payload,'$.event')='unattributed' AS unattributed, "
                     f"{call_scope.format(source='r')} FROM {call_table} JOIN segments s ON s.segment_id=c.segment_id "
                     f"LEFT JOIN requests r ON r.request_id=s.request_id AND r.revision="
                     f"{latest.format(request_id='s.request_id')} WHERE " + " AND ".join(calls))
        if archives:
            requests += (f" UNION ALL SELECT '',{request_fields},r.weight FROM "
                         f"{_rollup_source('request_rollups', REQUEST_SCOPE)} r WHERE {request_filter}")
            call_rows += (f" UNION ALL SELECT '',{call_fields},c.weight,c.unattributed,{call_scope.format(source='c')} "
                          f"FROM {_rollup_source('call_rollups', CALL_ROLLUP_SCOPE)} c WHERE {archived_filter}")
        return f"WITH {span}scoped_requests AS ({requests}), scoped_calls AS ({call_rows}) "

    @classmethod
    def write_closed_part(cls, connection, kind, start, end, revision, part, after, through):
        # This writer shares the scope and aggregates of the HTTP reader.
        parameters = {"kind": kind, "from": start, "to": end, "revision": revision, "part": part,
                      "after_at": after[0], "after_rowid": after[1],
                      "through_at": through[0], "through_rowid": through[1]}
        measures = ",".join(_COMPACT_METRICS[kind])
        connection.execute(cls._scope({}, archives=False, bounded_kind=kind) + _compact(kind, "0") +
            "INSERT INTO monitor_closed_metrics "
            f"SELECT :kind,{HOUR},:from,:part,cohort,json_array({measures}) FROM compact", parameters)

    @staticmethod
    def write_closed_day(connection, start, end):
        for kind, fields in _COMPACT_METRICS.items():
            unpacked = _unpack("measures", fields)
            measures = ",".join(fields)
            connection.execute(
                f"WITH parts AS (SELECT scope,{unpacked} FROM monitor_closed_metrics WHERE kind=:kind "
                f"AND grain={HOUR} AND started_at>=:start AND started_at<:end), "
                f"combined AS (SELECT scope,{_merge_columns(kind)} FROM parts GROUP BY scope) "
                f"INSERT INTO monitor_closed_metrics SELECT :kind,{DAY},:start,0,scope,json_array({measures}) "
                "FROM combined", {"kind": kind, "start": start, "end": end})

    def _rows(self, sql, **params):
        return [dict(row) for row in self.connection.execute(self._scope(self.filters) + sql,
                                                            {**self.params, **params})]

    def _closed_rows(self, kind, slot, *, metrics=True):
        alias = kind[0]
        if kind == "request":
            conditions = self._request_conditions(self.filters, "r.models")
        else:
            conditions = self._archived_call_conditions(self.filters)
        filters = " AND ".join(conditions) or "1"
        input_fields = _unpack("scope", _COMPACT_SCOPE[kind])
        statistic_fields = "," + _unpack("m.measures", _COMPACT_METRICS[kind]) if metrics else ""
        return (f"SELECT * FROM (SELECT {slot} AS slot,{input_fields}{statistic_fields} "
                "FROM json_each(:closed_windows) w CROSS JOIN monitor_closed_metrics m "
                f"ON m.kind='{kind}' AND m.grain=json_extract(w.value,'$[0]') "
                f"AND m.started_at=json_extract(w.value,'$[1]')) {alias} WHERE {filters}")

    def _closed_input(self, kind, slot):
        names = ",".join(_COMPACT_METRICS[kind])
        return (self._scope(self.filters, spans=True) + _compact(kind, slot) +
                f", observations AS (SELECT slot,{_unpack('cohort', _COMPACT_SCOPE[kind])},{names} FROM compact "
                f"UNION ALL {self._closed_rows(kind, slot)}) ")

    def _closed_calls(self, selected, buckets):
        identity = "json_array(provider,level,physical_model_key)" if self.grouping == "identity" else (
            "json_array(provider,physical_model_key)")
        if buckets:
            slot = self._bucket("started_at")
            groups = ("SELECT *,'bucket' AS scope,model_key AS series FROM analytical "
                      "WHERE NOT unattested_error AND model_key IN (SELECT value FROM json_each(:selected))")
            metadata = ""
        else:
            slot = "-1"
            groups = ("SELECT *,'all' AS scope,'' AS series FROM analytical UNION ALL "
                      "SELECT *,'model',model_key FROM analytical WHERE NOT unattested_error")
            metadata = (",json_group_array(DISTINCT physical_model_requested) FILTER (WHERE scope='model' "
                        "AND COALESCE(physical_model_requested,'')<>'') AS physical_models_requested,"
                        "json_group_array(DISTINCT binding_revision) FILTER (WHERE scope='model' "
                        "AND COALESCE(binding_revision,'')<>'') AS binding_revisions,"
                        "json_group_array(DISTINCT level) FILTER (WHERE scope='model') AS levels")
        columns = _merge_columns("call")
        parameters = {**self.params, "selected": json.dumps(selected)}
        rows = [dict(row) for row in self.connection.execute(
            self._closed_input("call", slot) +
            f", analytical AS (SELECT *,{identity} AS model_key FROM observations), grouped AS ({groups}) "
            f"SELECT scope,series,slot,{columns}{metadata} FROM grouped GROUP BY scope,series,slot", parameters)]
        projection = f"{identity} AS model_key,unattested_error,{slot} AS slot"
        historical = self._histograms("call", CALL_HISTOGRAM_SCOPE, projection,
                                      self._archived_call_conditions(self.filters), groups, "scope,series,slot", ("wall",),
                                      selected=parameters["selected"])
        self._add_percentiles(rows, historical, ("scope", "series", "slot"), (("call", "duration_known", "wall"),))
        for row in rows:
            row["identity_payload"] = json.dumps(json.loads(row.pop("identity_sample"))[2])
            row["call_mean_ms"] = row["duration_sum_ms"] / row["duration_known"] if row["duration_known"] else None
        return rows

    def _closed_requests(self):
        slot = self._bucket("started_at")
        groups = "SELECT * FROM analytical UNION ALL SELECT wall,active,-1 FROM analytical"
        columns = _merge_columns("request")
        rows = [dict(row) for row in self.connection.execute(
            self._closed_input("request", slot) +
            f", combined AS (SELECT * FROM observations UNION ALL SELECT -1,"
            f"{','.join((*_COMPACT_SCOPE['request'], *_REQUEST_METRICS))} FROM observations) "
            f"SELECT slot,{columns} FROM combined GROUP BY slot", self.params)]
        historical = self._histograms("request", REQUEST_HISTOGRAM_SCOPE, slot + " AS slot",
                                      self._request_conditions(self.filters, "r.models"), groups, "slot", ("wall", "active"))
        self._add_percentiles(rows, historical, ("slot",), (("wall", "wall_known", "wall"),
                                                           ("active", "active_known", "active")))
        return rows

    def _histograms(self, kind, dimensions, projected, conditions, groups, keys, fields, **params):
        if not self.history_resolution:
            return {}
        source = _rollup_source("duration_histograms", dimensions, "kind,wall,active")
        predicate = " AND ".join([f"kind='{kind}'", *conditions])
        columns = ",".join(f"monitor_merge_histograms({field}) AS {field}" for field in fields)
        rows = self.connection.execute(
            f"WITH analytical AS (SELECT wall,active,{projected} FROM {source} {kind[0]} "
            f"WHERE {predicate}), grouped AS ({groups}) "
            f"SELECT {keys},{columns} FROM grouped GROUP BY {keys}", {**self.params, **params})
        return {tuple(row[name] for name in keys.split(",")): row for row in rows}

    def _add_percentiles(self, rows, historical, keys, metrics):
        for row in rows:
            archived = historical.get(tuple(row[name] for name in keys), {})
            for name, known, histogram in metrics:
                # If an older release discarded the detail, its rollup still
                # counts towards expected coverage, but has no histogram.
                p50, p95 = histogram_percentiles(row.pop(histogram + "_histogram"),
                                                archived[histogram] if archived else None, row[known])
                row[name + "_p50_ms"], row[name + "_p95_ms"] = p50, p95
                if row[known] and p50 is None:
                    self.missing_percentiles = True

    def _bucket(self, column):
        # strftime('%s') tronca le frazioni; julianday perde precisione ai bordi.
        # I timestamp persistiti sono UTC a sei decimali; aritmetica intera µs.
        def micros(value):
            return (f"(CAST(strftime('%s',substr({value},1,19)||'Z') AS INTEGER)*1000000 + "
                    f"CAST(substr({value},21,6) AS INTEGER))")
        return f"CAST(({micros(column)}-{micros(':bucket_from')})/(:bucket_seconds*1000000) AS INTEGER)"

    def _calls(self, selected, *, buckets=False):
        if self.use_closed:
            return self._closed_calls(selected, buckets)
        identity = "json_array(provider,level,physical_model_key)" if self.grouping == "identity" else (
            "json_array(provider,physical_model_key)")
        projected = ("call_id,weight,unattributed," +
                     ",".join(f"json_extract(payload,'$.{name}') AS {name}" for name in CALL_FIELDS) +
                     f",{identity} AS model_key")
        if buckets:
            projected += f",{self._bucket('started_at')} AS bucket"
            groups = ("SELECT *,'bucket' AS scope,model_key AS series,bucket AS slot FROM analytical "
                      "WHERE NOT unattested_error AND model_key IN (SELECT value FROM json_each(:selected))")
            identity_rank = identity_columns = ""
        else:
            projected += ",started_at,level,payload"
            groups = ("SELECT *,'all' AS scope,'' AS series,-1 AS slot FROM analytical UNION ALL "
                      "SELECT *,'model',model_key,-1 FROM analytical WHERE NOT unattested_error")
            identity_rank = (", ROW_NUMBER() OVER (PARTITION BY scope,series,slot ORDER BY started_at,call_id) "
                             "AS identity_rank")
            first = ("json_extract(MIN(json_array(started_at,hex(call_id),payload)),'$[2]')"
                     if self.use_histograms else "MAX(CASE WHEN identity_rank=1 THEN payload END)")
            identity_columns = (
                f", {first} AS identity_payload, "
                "json_group_array(DISTINCT physical_model_requested) FILTER (WHERE scope='model' "
                "AND COALESCE(physical_model_requested,'')<>'') AS physical_models_requested, "
                "json_group_array(DISTINCT binding_revision) FILTER (WHERE scope='model' "
                "AND COALESCE(binding_revision,'')<>'') AS binding_revisions, "
                "json_group_array(DISTINCT level) FILTER (WHERE scope='model') AS levels")
        partition = "scope,series,slot"
        if self.use_histograms:
            ranked = ""
            percentiles = "monitor_histogram(call_wall_ms) FILTER (WHERE call_id<>'') AS wall_histogram"
            source = "grouped"
        else:
            ranked = (", ranked AS (SELECT *," + _rank("call_wall_ms", partition, "call_id") +
                      f" AS duration_rank, SUM(weight*(call_wall_ms IS NOT NULL)) OVER (PARTITION BY {partition}) "
                      "AS duration_count" + identity_rank + " FROM grouped)")
            percentiles = _percentiles("call_wall_ms", "duration_rank", "duration_count", "call")
            source = "ranked"
        rows = self._rows(
            f", projected AS (SELECT {projected} FROM scoped_calls), "
            f"analytical AS (SELECT *,{unattested_error('status', 'physical_model_reported')} "
            "AS unattested_error FROM projected), "
            f"grouped AS ({groups}){ranked} SELECT {partition}," + _call_columns() + "," + percentiles +
            identity_columns + f" FROM {source} GROUP BY {partition}", selected=json.dumps(selected))
        for row in rows:
            row["call_mean_ms"] = row["duration_sum_ms"] / row["duration_known"] if row["duration_known"] else None
        if self.use_histograms:
            projection = f"{identity} AS model_key,unattested_error"
            if buckets:
                projection += f",{self._bucket('started_at')} AS bucket"
            archived = self._histograms("call", CALL_HISTOGRAM_SCOPE, projection,
                self._archived_call_conditions(self.filters), groups, partition, ("wall",), selected=json.dumps(selected))
            self._add_percentiles(rows, archived, partition.split(","), (("call", "duration_known", "wall"),))
        return rows

    def _requests(self):
        if self.use_closed:
            return self._closed_requests()
        groups = "SELECT *,-1 AS slot FROM analytical UNION ALL SELECT *,bucket FROM analytical"
        if self.use_histograms:
            ranked = ""
            percentiles = ("monitor_histogram(wall) FILTER (WHERE request_id<>'') AS wall_histogram,"
                           "monitor_histogram(active) FILTER (WHERE request_id<>'') AS active_histogram")
            source = "grouped"
        else:
            ranked = (", ranked AS (SELECT *," + _rank("wall", "slot", "request_id") + " AS wall_rank, "
                      "SUM(weight*(wall IS NOT NULL)) OVER (PARTITION BY slot) AS wall_count, " +
                      _rank("active", "slot", "request_id") + " AS active_rank, "
                      "SUM(weight*(active IS NOT NULL)) OVER (PARTITION BY slot) AS active_count FROM grouped)")
            percentiles = (_percentiles("wall", "wall_rank", "wall_count", "wall") + "," +
                           _percentiles("active", "active_rank", "active_count", "active"))
            source = "ranked"
        rows = self._rows(
            ", projected AS (SELECT request_id,status,weight," + _request_projection() + "," +
            self._bucket("started_at") +
            " AS bucket FROM scoped_requests), analytical AS (SELECT *," +
            _request_completeness() + " FROM projected), "
            f"grouped AS ({groups}){ranked} "
            "SELECT slot," + _request_columns() + "," + percentiles + f" FROM {source} GROUP BY slot")
        if self.use_histograms:
            archived = self._histograms("request", REQUEST_HISTOGRAM_SCOPE, self._bucket("started_at") + " AS bucket",
                self._request_conditions(self.filters, "r.models"), groups, "slot", ("wall", "active"))
            self._add_percentiles(rows, archived, ("slot",), (("wall", "wall_known", "wall"),
                                                           ("active", "active_known", "active")))
        return rows

    def options(self):
        if self.use_closed:
            return self._closed_options()
        result = {}
        for name, table in (("channel", "scoped_requests"), ("provider", "scoped_calls"),
                            ("level", "scoped_calls")):
            result[name] = [row["value"] for row in self._rows(
                f"SELECT DISTINCT {name} AS value FROM {table} WHERE COALESCE({name},'')<>'' ORDER BY value")]
        result["physical_models"] = self._rows(
            "SELECT DISTINCT physical_model_key AS value, "
            "COALESCE(NULLIF(json_extract(payload,'$.physical_model_reported'),''),"
            "NULLIF(json_extract(payload,'$.physical_model_requested'),''),physical_model_key) AS label "
            "FROM scoped_calls WHERE COALESCE(physical_model_key,'')<>'' ORDER BY value,label")
        return result

    def _closed_options(self):
        prefix = self._scope(self.filters, spans=True) + ", request_options AS (SELECT channel FROM scoped_requests UNION ALL "
        prefix += f"SELECT channel FROM ({self._closed_rows('request', '-1', metrics=False)})), "
        raw_fields = ("provider,level,physical_model_key,json_extract(payload,'$.physical_model_reported') "
                      "AS physical_model_reported,json_extract(payload,'$.physical_model_requested') "
                      "AS physical_model_requested")
        closed_fields = "provider,level,physical_model_key,physical_model_reported,physical_model_requested"
        prefix += (f"call_options AS (SELECT {raw_fields} FROM scoped_calls UNION ALL "
                   f"SELECT {closed_fields} FROM ({self._closed_rows('call', '-1', metrics=False)})) ")
        result = {}
        for name, table in (("channel", "request_options"), ("provider", "call_options"), ("level", "call_options")):
            result[name] = [row[0] for row in self.connection.execute(
                prefix + f"SELECT DISTINCT {name} FROM {table} WHERE COALESCE({name},'')<>'' ORDER BY {name}",
                self.params)]
        result["physical_models"] = [dict(row) for row in self.connection.execute(
            prefix + "SELECT DISTINCT physical_model_key AS value,COALESCE(NULLIF(physical_model_reported,''),"
            "NULLIF(physical_model_requested,''),physical_model_key) AS label FROM call_options "
            "WHERE COALESCE(physical_model_key,'')<>'' ORDER BY value,label", self.params)]
        return result

    def build(self, series_keys=None):
        self.missing_percentiles = False
        # Il primo risultato contiene solo riepilogo e una riga per modello.
        rows = self._calls([])
        all_calls = next((row for row in rows if row["scope"] == "all"), {})
        models = {row["series"]: row for row in rows if row["scope"] == "model"}
        available, items = [], []
        for key, row in sorted(models.items()):
            identity = _identity(json.loads(row["identity_payload"]))
            identity.update(key=key, model_grouping=self.grouping)
            if self.grouping == "physical":
                identity.update(level=None, levels=sorted(json.loads(row["levels"]),
                                key=lambda value: (value is None, value or "")))
            available.append(identity)
            cells = _call_cells(row)
            item = {**identity, "calls": row["total"], "errors": row["errors"],
                    "coverage": {"known": row["complete"], "expected": row["total"]},
                    "input_tokens_mean": row["input_tokens"] / row["input_tokens_known"]
                        if row["input_tokens_known"] else None}
            for field in ("physical_models_requested", "binding_revisions"):
                item[field] = sorted(json.loads(row[field]))
            for name, cell in cells.items():
                item[name] = ({"value": cell["value"], "known": cell["known"], "expected": cell["total"],
                               "complete": cell["known"] == cell["total"]}
                              if name in {"input_tokens", "output_tokens"} else cell["value"])
            items.append(item)
        requested = [key for key in dict.fromkeys(series_keys if series_keys is not None else models)
                     if key in models]
        if series_keys is None:
            requested.sort()
        selected = requested[:MAX_SERIES]
        # Questa SELECT limita le serie, mai i campioni dei gruppi selezionati.
        bucket_calls = {(row["series"], row["slot"]): row for row in self._calls(selected, buckets=True)
                        if row["scope"] == "bucket"} if selected else {}
        request_rows = {row["slot"]: row for row in self._requests()}
        requests = request_rows.get(-1, {})
        call_cells, request_cells = _call_cells(all_calls), _request_cells(requests)
        summary = {"request_count": requests.get("total", 0), "completed_requests": requests.get("completed", 0),
                   "call_count": all_calls.get("total", 0),
                   "incomplete_requests": requests.get("total", 0) - requests.get("complete", 0),
                   "dropped_events": requests.get("drops") or 0,
                   "unattributed_calls": all_calls.get("unattributed") or 0,
                   "calls_without_attested_model_on_error": all_calls.get("unattested_errors") or 0,
                   "request_output_tps": request_cells["request_output_tps"]["value"]}
        for name in ("input_tokens", "output_tokens"):
            known = requests.get(name + "_known", 0)
            complete = bool(requests.get(name + "_complete", not requests))
            summary[name] = {"value": (requests.get(name) or 0) if known or complete else None,
                             "known": known, "expected": requests.get(name + "_expected", 0),
                             "complete": complete}
            cell = call_cells[name]
            summary["call_" + name] = {"value": cell["value"] if all_calls else 0,
                                       "known": cell["known"], "expected": cell["total"],
                                       "complete": cell["known"] == cell["total"]}
        for name in ("prefill_tps", "generation_tps", "call_output_tps", "call_mean_ms", "call_p50_ms", "call_p95_ms"):
            summary[name] = call_cells[name]["value"]
        for prefix in ("active", "wall"):
            for suffix in ("p50_ms", "p95_ms"):
                summary[prefix + "_" + suffix] = requests.get(prefix + "_" + suffix)
        series = []
        identities = {item["key"]: item for item in available}
        for key in selected:
            metrics = {name: [] for name in call_cells}
            for slot in range(self.bucket_count):
                for name, cell in _call_cells(bucket_calls.get((key, slot), {})).items():
                    if name in {"input_tokens", "output_tokens"} and cell["known"]:
                        cell["value"] /= cell["known"]
                    metrics[name].append(cell)
            series.append({**identities[key], "metrics": metrics})
        request_series = {name: [] for name in request_cells}
        for slot in range(self.bucket_count):
            for name, cell in _request_cells(request_rows.get(slot, {})).items():
                request_series[name].append(cell)
        coverage = {"requests": {"known": requests.get("complete", 0), "total": requests.get("total", 0)},
                    "calls": {"known": all_calls.get("complete", 0), "total": all_calls.get("total", 0)},
                    "unbucketed_requests": 0, "unbucketed_calls": 0}
        for name in ("prefill_tps", "generation_tps", "call_output_tps", "request_output_tps"):
            cell = request_cells[name] if name == "request_output_tps" else call_cells[name]
            coverage[name] = {field: cell[field] for field in ("known", "total")}
        return {"model_grouping": self.grouping, "summary": summary, "model_items": items, "coverage": coverage,
                **({"percentiles_unavailable": True} if self.missing_percentiles else {}),
                "charts": {"model_grouping": self.grouping, "bucket_seconds": self.bucket_seconds,
                    "bucket_starts": [(self.start + timedelta(seconds=slot * self.bucket_seconds)).isoformat()
                                      .replace('+00:00', 'Z') for slot in range(self.bucket_count)],
                    "series": series, "requests": {"metrics": request_series}, "available_series": available,
                    "selected_series_keys": selected, "total_series": len(available),
                    "truncated": len(requested) > MAX_SERIES, "omitted_series": len(available) - len(selected)}}
