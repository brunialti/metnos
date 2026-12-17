# SPDX-License-Identifier: MIT
"""Lettura amministrativa Monitor; indice e aggregazioni fuori dal loop HTTP."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

from aiohttp import web

from http_render import _error, render_template, wants_html
from monitor_metrics import call_rates
from monitor_requests import derive_request
from monitor_rollups import HOURLY_DAYS, RETENTION_DAYS
from monitor_store import MonitorIndex
from monitor_sql import StatisticalReader
from monitor_views import MAX_BUCKETS, adapt_request, build_timeline, build_view
from request_action_contract import ACTION_MESSAGE_KEYS

log = logging.getLogger(__name__)
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
FILTERS = ("channel", "origin", "status", "provider", "level", "physical_model_key", "owner_id")
PERIOD_DAYS = {"24h": 1, "7d": 7, "90d": HOURLY_DAYS, "365d": RETENTION_DAYS}


def _iso(instant):
    return instant.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _filters(query, *, now=None):
    now = now or datetime.now(timezone.utc)
    period = query.get("period", "custom" if query.get("from") or query.get("to") else "24h")
    if period == "custom":
        start, end = query.get("from"), query.get("to")
    elif period == "today" or period in PERIOD_DAYS:
        start = _iso(now.replace(hour=0, minute=0, second=0, microsecond=0)
                     if period == "today" else now - timedelta(days=PERIOD_DAYS[period]))
        end = _iso(now)
    else:
        raise ValueError("invalid_period")
    filters = {"from": start, "to": end}
    filters.update({name: query[name] for name in FILTERS if query.get(name)})
    return filters, period


def _options(source):
    import messages
    def choices(name):
        return [{"value": value, "label": value} for value in source[name]]
    return {"channels": choices("channel"),
            "origins": [{"value": name, "label": messages.get("UI_MONITOR_ORIGIN_" + name.upper())}
                        for name in ("interactive", "background", "test")],
            "statuses": [{"value": name, "label": messages.get("UI_MONITOR_STATUS_" + name.upper())} for name in (
                "completed", "in_progress", "awaiting_input", "interrupted", "expired", "unknown")],
            "providers": choices("provider"), "levels": choices("level"),
            "physical_models": source["physical_models"]}


def _read(query, view, request_id=None):
    filters, period = _filters(query)
    limit = int(query.get("limit", "50"))
    if not 1 <= limit <= 200:
        raise ValueError("invalid_page_limit")
    chart_points = int(query.get("chart_points", str(MAX_BUCKETS)))
    if chart_points < 1:
        raise ValueError("invalid_chart_points")
    selected = None
    grouping = query.get("model_grouping", "identity")
    if grouping not in {"identity", "physical"}:
        raise ValueError("invalid_model_grouping")
    if "series_keys" in query:
        try:
            selected = json.loads(query["series_keys"])
        except (ValueError, TypeError):
            raise ValueError("invalid_series_selection") from None
        if (not isinstance(selected, list) or len(selected) > 12 or
                not all(isinstance(key, str) and len(key) <= 1024 for key in selected)):
            raise ValueError("invalid_series_selection")
    with MonitorIndex() as index:
        health = None
        try:
            ingest = index.ingest(index.legacy_paths())
        except sqlite3.OperationalError:
            # A failing write also affects maintenance done at the start of a read.
            health = index.health()
            if health["active_write_errors"] < 2:
                raise
            log.debug("Monitor maintenance failed; reading saved data", exc_info=True)
            ingest = {}
        detail = index.get_request(request_id) if request_id else None
        if request_id and detail is None:
            return {"detail_expired": True} if index.request_detail_expired(request_id) else None
        page = index.list_requests(filters, limit=limit, cursor=query.get("cursor"))
        # Una fotografia SQLite per tutte le SELECT, senza caricare lo storico.
        with index.connection:
            index.connection.execute("BEGIN")
            reader = StatisticalReader(index.connection, page["filters"], page["revision"],
                                       model_grouping=grouping, chart_points=chart_points)
            result = reader.build(selected)
            result["filter_options"] = _options(reader.options())
            result["historical_resolution"] = reader.history_resolution
        result["filters"] = {**page["filters"], "period": period,
                             "origin": page["filters"].get("origin", ""),
                             "model_grouping": grouping}
        result["health"] = health if health is not None else index.health()
        result["health"]["ingest"] = ingest
        result["health"]["truncated"] = False
        result["latest_event_at"] = result["health"]["latest_event_at"]
        result["next_cursor"] = page["next_cursor"]
        result["revision"] = page["revision"]
        # Il cursore conserva la revisione: i dati correnti arricchiscono solo
        # i nomi dei modelli, senza sostituire stato o metriche della pagina.
        result["items"] = [adapt_request(row, result["charts"]["available_series"]) for row in page["items"]]
        if view == "models":
            from llm_router import planner_service_info

            result.update(planner_service_info())
            result["items"] = result["model_items"]
            for field in ("input_tokens", "output_tokens"):
                result["summary"][field] = result["summary"][f"call_{field}"]
        if view == "overview":
            from monitor_request_actions import recent

            result["stopped_actions"] = recent()
        if detail is not None:
            result["request"] = build_view([detail], detail["calls"], filters["from"], filters["to"])["items"][0]
            result["calls"] = [{**call, **call_rates(call)} for call in detail["calls"]]
            result["timeline"] = build_timeline(detail["calls"])
            result["segments"] = [{**segment, "status": derive_request(
                segment["segment_id"], [segment], [], chain_complete=False,
                alive=index.alive)["status"],
                "turn_url": "/agent/turns/" + quote(segment["turn_id"], safe="")
                if segment.get("turn_id") else None} for segment in detail["segments"]]
        return result


async def _serve(request, *, data=False, export=False):
    import messages
    if request.get("role") != "admin":
        return _error(403, "monitor_admin_required", messages.get("UI_MONITOR_READ_ERROR"))
    view = request.query.get("view", "overview") if data or export else (
        "models" if request.path.endswith("/models") else
        "detail" if request.match_info.get("request_id") else
        "requests" if request.path.endswith("/requests") else "overview")
    if view not in {"overview", "requests", "models", "detail"}:
        return _error(400, "monitor_invalid_view", messages.get("UI_MONITOR_READ_ERROR"))
    request_id = request.match_info.get("request_id") or request.query.get("request_id")
    if view == "detail" and not request_id:
        return _error(400, "monitor_request_required", messages.get("UI_MONITOR_READ_ERROR"))
    try:
        payload = await asyncio.to_thread(_read, dict(request.query), view, request_id)
    except ValueError as exc:
        log.exception("Monitor reader rejected the request")
        return _error(400, str(exc), messages.get("UI_MONITOR_READ_ERROR"))
    except Exception:
        log.exception("Monitor reader failed")
        return _error(503, "monitor_unavailable", messages.get("UI_MONITOR_READ_ERROR"))
    if payload is None:
        return _error(404, "monitor_request_not_found", messages.get("UI_MONITOR_NO_REQUESTS"))
    if payload.get("detail_expired"):
        if not (data or export) and wants_html(request):
            return web.Response(text=render_template("monitor.html", view="detail", detail_expired=True),
                                status=410, content_type="text/html", headers=HEADERS)
        response = _error(410, "monitor_request_detail_expired", messages.get("UI_MONITOR_DETAIL_EXPIRED"))
        response.headers.update(HEADERS)
        return response
    generated = _iso(datetime.now(timezone.utc))
    parameters = {**payload["filters"], "period": "custom", "limit": request.query.get("limit", "50")}
    page_path = "/admin/monitor/requests" if view == "requests" else "/admin/monitor"
    if request.query.get("series_keys"):
        parameters["series_keys"] = request.query["series_keys"]
    payload["next_url"] = (page_path + "?" + urlencode({**parameters, "cursor": payload["next_cursor"]})
                           if payload["next_cursor"] and view != "models" else None)
    payload["export_url"] = "/admin/monitor/export?" + urlencode({**parameters, "view": view,
        **({"cursor": request.query["cursor"]} if request.query.get("cursor") else {}),
        **({"request_id": request_id} if request_id else {})})
    user_id = request.get("authenticated_user_id")
    storage_scope = hashlib.sha256(f"metnos-monitor:{user_id}".encode()).hexdigest()[:24] if user_id else None
    context = {"view": view, "monitor": payload, "filter_options": payload.pop("filter_options"),
               "monitor_storage_scope": storage_scope, "action_message_keys": ACTION_MESSAGE_KEYS}
    if export:
        # Dettaglio e pagina esportano esattamente la vista consultata.
        exported = ({name: payload[name] for name in ("request", "calls", "segments", "timeline")}
                    if view == "detail" else
                    {"items": payload["items"], "next_cursor": payload["next_cursor"]})
        return web.json_response({"schema_version": "metnos.monitor/1", "generated_at": generated,
            "filters": payload["filters"], **exported, "coverage": payload["coverage"],
            "health": payload["health"]}, headers={**HEADERS,
            "Content-Disposition": 'attachment; filename="monitor.json"'})
    if data:
        payload["html"] = {"summary": render_template("_monitor_summary.html", **context)
                           if view != "detail" else "",
                           "requests": render_template("_monitor_table.html", **context)}
    elif wants_html(request):
        return web.Response(text=render_template("monitor.html", **context),
                            content_type="text/html", headers=HEADERS)
    return web.json_response({"schema_version": "metnos.monitor/1", "generated_at": generated, **payload},
                             headers=HEADERS)


async def monitor(request):
    return await _serve(request)


async def monitor_data(request):
    return await _serve(request, data=True)


async def monitor_export(request):
    return await _serve(request, export=True)


ROUTES = (
    ("GET", "/admin/monitor", monitor),
    ("GET", "/admin/monitor/data", monitor_data),
    ("GET", "/admin/monitor/requests", monitor),
    ("GET", "/admin/monitor/models", monitor),
    ("GET", "/admin/monitor/export", monitor_export),
    ("GET", "/admin/monitor/requests/{request_id}", monitor),
)
