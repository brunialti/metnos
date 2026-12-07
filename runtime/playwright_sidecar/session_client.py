# SPDX-License-Identifier: MIT
"""session_client — client sincrono per il session-broker (spec sites §3.1).

Usato dagli executor `open/login/read/close_sites` (subprocess in sandbox) per
parlare col broker via `urllib.request`, senza trascinare aiohttp. Gli executor
NON vedono mai un segreto: passano `owner`/`url`/`session_id` e ricevono
metadata (§10.6). Determinismo §7.9: nessun LLM, nessun retry silenzioso.

Contratto: ogni funzione ritorna SEMPRE un dict. In caso di sidecar irraggiungibile
→ `{ok:false, error_class:"sidecar_down"}` (degrade onesto §2.8).
"""
from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.request

from playwright_sidecar import contract as _contract
from playwright_sidecar.collection_progress import ENV as _COLLECTION_PROGRESS_ENV
from playwright_sidecar import login_navigation as _navigation

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8771
DEFAULT_TIMEOUT_S = 90.0
LOGIN_TIMEOUT_S = 150.0
ACTION_TIMEOUT_S = _navigation.COLLECTION_TIMEOUT_S + 30.0


def _local_contract_failure() -> dict | None:
    status = _contract.source_status()
    if status["contract_aligned"]:
        return None
    return _contract.failure("client_source_stale", process="session_client")


def _response_contract_failure(headers) -> dict | None:
    received = headers.get(_contract.HEADER_NAME) if headers is not None else None
    if _contract.same_fingerprint(received, _contract.LOADED_FINGERPRINT):
        return None
    return _contract.failure(
        "client_sidecar_contract_mismatch",
        peer_fingerprint=received or "missing",
        process="session_client")


def _post(endpoint: str, payload: dict, *, host: str = DEFAULT_HOST,
          port: int = DEFAULT_PORT, timeout_s: float = DEFAULT_TIMEOUT_S) -> dict:
    local_failure = _local_contract_failure()
    if local_failure is not None:
        return local_failure
    url = f"http://{host}:{port}{endpoint}"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={
            "Content-Type": "application/json",
            _contract.HEADER_NAME: _contract.LOADED_FINGERPRINT,
        })
    import monitor_capture as monitor
    transport_env = {}
    child = monitor.prepare_child(transport_env)
    if child is not None:
        req.add_header(monitor.TRANSPORT_HEADER, "1")
        upstream = monitor.upstream_from_env(transport_env)
        if upstream:
            req.add_header(monitor.UPSTREAM_HEADER,
                           json.dumps(upstream, separators=(",", ":")))
    result = None
    try:
        result = _post_response(req, timeout_s=timeout_s)
        return result
    finally:
        if child is not None:
            child.finish(result)


def _post_response(req, *, timeout_s: float) -> dict:
    """Read one broker response, preserving the existing failure contract."""
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            contract_failure = _response_contract_failure(resp.headers)
            if contract_failure is not None:
                return contract_failure
            raw = resp.read()
            try:
                obj = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError as e:
                return {"ok": False, "error": f"invalid json response: {e}",
                        "error_class": "unknown"}
            return obj if isinstance(obj, dict) else {
                "ok": False, "error": "response not a dict", "error_class": "unknown"}
    except urllib.error.HTTPError as e:
        try:
            obj = json.loads(e.read().decode("utf-8", errors="replace"))
            if isinstance(obj, dict):
                contract_failure = _response_contract_failure(e.headers)
                if contract_failure is not None:
                    if obj.get("error_class") == _contract.ERROR_CLASS:
                        return obj
                    return contract_failure
                return obj
        except Exception:
            pass
        return {"ok": False, "error": f"broker http {e.code}",
                "error_class": "sidecar_down"}
    except urllib.error.URLError as e:
        return {"ok": False, "error": f"broker unreachable: {e.reason}",
                "error_class": "sidecar_down"}
    except socket.timeout:
        return {"ok": False, "error": f"broker timeout after {timeout_s}s",
                "error_class": "timeout"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}",
                "error_class": "unknown"}


def session_open(*, owner: str, url: str, allowlist=None,
                 session_label: str = "", approval_token: str | None = None,
                 task_name: str | None = None,
                 owner_user_id: str | None = None,
                 task_owner_user_id: str | None = None,
                 credential_mode: str = "default",
                 stealth: bool = False,
                 stealth_techniques: list[str] | None = None,
                 browser_mode: str = "headless",
                 auto_allow_resources: bool = False,
                 lang: str | None = None,
                 **kw) -> dict:
    return _post("/session/open", {"owner": owner, "url": url,
                                   "owner_user_id": owner_user_id,
                                   "allowlist": allowlist,
                                   "session_label": session_label,
                                   "approval_token": approval_token,
                                   "task_name": task_name,
                                   "task_owner_user_id": task_owner_user_id,
                                   "credential_mode": credential_mode,
                                   "stealth": bool(stealth),
                                   "stealth_techniques": (
                                       list(stealth_techniques or [])),
                                   "browser_mode": browser_mode,
                                   "auto_allow_resources": bool(
                                       auto_allow_resources),
                                   "lang": lang}, **kw)


def session_read(*, session_id: str, owner: str | None = None,
                 include_screenshot: bool = True,
                 include_forms: bool = False, goal: str = "", **kw) -> dict:
    return _post("/session/read", {"session_id": session_id, "owner": owner,
                                   "goal": goal,
                                   "include_screenshot": include_screenshot,
                                   "include_forms": include_forms}, **kw)


def session_login(*, session_id: str, owner: str | None = None,
                  domain: str | None = None,
                  form_hint: str | None = None,
                  approval_token: str | None = None,
                  one_time_code: str | None = None,
                  credential_mode: str = "default", **kw) -> dict:
    kw.setdefault("timeout_s", LOGIN_TIMEOUT_S)
    return _post("/session/login", {"session_id": session_id, "owner": owner,
                                    "domain": domain,
                                    "form_hint": form_hint,
                                    "approval_token": approval_token,
                                    "one_time_code": one_time_code,
                                    "credential_mode": credential_mode}, **kw)


def session_user_control(*, action: dict, proof: str, **kw) -> dict:
    kw.setdefault("timeout_s", 25.0)
    return _post("/session/user-control", {"action": action, "proof": proof}, **kw)


def session_screenshot(*, session_id: str, owner: str | None = None, **kw) -> dict:
    return _post("/session/screenshot", {"session_id": session_id,
                                          "owner": owner}, **kw)


def session_close(*, session_id: str | None = None, owner: str | None = None,
                  all: bool = False, **kw) -> dict:
    return _post("/session/close", {"session_id": session_id, "owner": owner,
                                    "all": all}, **kw)


def session_act(*, session_id: str, owner: str, action: str,
                value_ref: str | None = None,
                approval_token: str | None = None,
                goal_query: str | None = None,
                record_mode: bool = False,
                done_when: str | None = None,
                scope: str | None = None, continuation_id: str | None = None,
                download_request: dict | None = None, **kw) -> dict:
    kw.setdefault("timeout_s", ACTION_TIMEOUT_S)
    progress = os.environ.get(_COLLECTION_PROGRESS_ENV)
    return _post("/session/act", {
        "session_id": session_id, "owner": owner, "action": action,
        "value_ref": value_ref, "approval_token": approval_token,
        "goal_query": goal_query, "done_when": done_when,
        "record_mode": record_mode,
        "scope": scope, "continuation_id": continuation_id,
        **({"progress": progress} if progress else {}),
        **({"download_request": download_request} if download_request is not None else {}),
    }, **kw)


def collection_count(token: str, **kw) -> dict:
    kw.setdefault("timeout_s", 1.0)
    return _post("/session/collection-progress", {"progress": token}, **kw)


def session_download_transfer(*, session_id: str, owner: str, captured: dict,
                              target, timeout_s: float = 120.0,
                              host: str = DEFAULT_HOST, port: int = DEFAULT_PORT):
    """Consume one captured handle; never reopen the website or retry a POST."""
    from sites_downloads import DownloadError
    failure = _local_contract_failure()
    if failure:
        raise DownloadError(failure['error_class'])
    body = json.dumps({'session_id': session_id, 'owner': owner,
                       'handle': captured['handle']}).encode()
    req = urllib.request.Request(f'http://{host}:{port}/session/download/stream',
        data=body, method='POST', headers={'Content-Type': 'application/json',
                                         _contract.HEADER_NAME: _contract.LOADED_FINGERPRINT})
    deadline = min(time.monotonic() + timeout_s, captured.get('deadline_monotonic', float('inf')))
    timeout_s = deadline-time.monotonic()
    if timeout_s <= 0:
        raise DownloadError('download_transfer_timeout')
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as response:
            failure = _response_contract_failure(response.headers)
            if failure:
                raise DownloadError(failure['error_class'])
            if (response.headers.get('Content-Length') != str(captured['bytes'])
                    or response.headers.get('X-Metnos-Content-SHA256') != captured['sha256']):
                raise DownloadError('download_integrity_failed')
            remaining = captured['bytes']
            while remaining:
                if time.monotonic() >= deadline:
                    raise DownloadError('download_transfer_timeout')
                data = response.read(min(64 * 1024, remaining))
                if not data:
                    raise DownloadError('download_integrity_failed')
                target.write(data)
                remaining -= len(data)
    except DownloadError:
        raise
    except Exception as exc:
        raise DownloadError('download_transfer_failed') from exc


def session_download_ack(*, session_id: str, owner: str, captured: dict, **kw) -> dict:
    kw.setdefault('timeout_s',5)
    return _post('/session/download/ack', {'session_id': session_id, 'owner': owner,
                 'handle': captured['handle'], 'sha256': captured['sha256']}, **kw)


def _primitive(endpoint: str, *, session_id: str, owner: str,
               approval_token: str | None = None, **payload) -> dict:
    return _post(f"/session/{endpoint}", {
        "session_id": session_id, "owner": owner,
        "approval_token": approval_token, **payload,
    })


def session_goto(*, session_id: str, owner: str, url: str, **kw) -> dict:
    return _primitive("goto", session_id=session_id, owner=owner, url=url, **kw)


def session_click(*, session_id: str, owner: str, target: str, **kw) -> dict:
    return _primitive("click", session_id=session_id, owner=owner,
                      target=target, **kw)


def session_fill(*, session_id: str, owner: str, target: str,
                 value_ref: str | None = None, **kw) -> dict:
    return _primitive("fill", session_id=session_id, owner=owner,
                      target=target, value_ref=value_ref, **kw)


def session_submit(*, session_id: str, owner: str, target: str, **kw) -> dict:
    return _primitive("submit", session_id=session_id, owner=owner,
                      target=target, **kw)


def session_wait(*, session_id: str, owner: str, seconds: int = 2, **kw) -> dict:
    return _primitive("wait", session_id=session_id, owner=owner,
                      seconds=seconds, **kw)
