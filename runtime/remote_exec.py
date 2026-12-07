"""runtime.remote_exec — ponte fra il dispatch e gli executor remoti.

Quando il placement decide `device`, il runtime NON esegue `invoke_executor`
locale: accoda un'invocazione firmata (invocations.enqueue_invocation) e
attende il result consegnato dal client via POST /agent/result. Il result
ha la stessa shape §2.6 di un executor locale: il chiamante non distingue.

Errori onesti §2.8 (mai silenzio):
- device mai raggiunto entro la deadline -> ok:false + ERR_DEVICE_TIMEOUT
  (l'invocazione resta in coda finche' il device non ri-polla; il turno
  corrente pero' si chiude con l'errore, niente attese indefinite).
"""
from __future__ import annotations

import os
import stat
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import invocations  # noqa: E402
from messages import get as _msg  # noqa: E402
from manifest_lint import description_purpose  # noqa: E402

from logging_setup import get_logger
log = get_logger(__name__)

# Margine oltre la deadline_ms dell'invocazione prima di dichiarare timeout
# lato server (il client ha bisogno di un giro di poll per prenderla).
WAIT_MARGIN_S = 15

# Deadline scalata per invocazioni MUTANTI di massa (stopgap A.0, bug live
# 1ba8e2c4 6/7: delete di 681 file sotto deadline 30s → job-object uccide il
# processo A METÀ: esecuzione parziale reale, results persi, undo orfano,
# final che dichiara il falso). 1s/item, cap 10min. Il fix pieno è il
# chunking per-invocazione (spec fase 7 A.0).
SCALE_MIN_ITEMS = 10
SCALE_S_PER_ITEM = 1
SCALE_CAP_S = 600

# Each 128 KiB needs a signed read, a destination check and a further check
# during the PC's full hash reread. Live e7f7e4e2 (6/11/2026) completed 1,038
# requests in 96.9 s: about 450 KiB/s including verification, not 1 MB/s.
# Budget 250 kB/s, leaving roughly a twofold margin for that measured cost;
# the 600 s cap and every per-chunk permission check remain unchanged.
TRANSFER_FLOOR_BYTES_PER_S = 250_000


def _scaled_timeout_s(timeout_s: int, args: dict | None,
                      reversibility: str, *, owner: str = "",
                      executor=None) -> int:
    """Timeout effettivo per l'invocazione remota. Read-only invariati;
    mutanti con vettori grandi (>SCALE_MIN_ITEMS) → base + 1s/item, cap
    SCALE_CAP_S. Deterministico §7.9 (conta il max fra gli arg lista)."""
    if reversibility == "read_only":
        return int(timeout_s)
    n_items = max((len(v) for v in (args or {}).values()
                   if isinstance(v, list)), default=0)
    scaled = int(timeout_s)
    if n_items > SCALE_MIN_ITEMS:
        scaled = max(scaled, 30 + n_items * SCALE_S_PER_ITEM)
    moved = _server_source_bytes(args, owner=owner, executor=executor)
    if moved is None:
        scaled = SCALE_CAP_S
    elif moved:
        scaled = max(scaled, int(timeout_s) + moved // TRANSFER_FLOOR_BYTES_PER_S)
    return scaled if scaled == int(timeout_s) else min(SCALE_CAP_S, scaled)


def _server_source_bytes(args: dict | None, *, owner: str = "",
                         executor=None) -> int | None:
    """Size of the regular server files named as sources (a stat, never a
    read): only how long the transfer may take, never what is allowed.

    A source outside the service's reach is measured by the owner's host
    component under the owner's grant, as the copy itself reads it (live
    turn 140cb92c, 2/11/2026: a directory of the owner only). None when
    that size stays unknown: the transfer then gets the cap.
    """
    args = args or {}
    sources = [(entry.get("path") or entry.get("src")) if isinstance(entry, dict) else None
               for entry in args.get("entries") or ()]
    sources += list(args.get("paths") or ()) if isinstance(args.get("paths"), list) else []
    total = 0
    for source in sources:
        if not isinstance(source, str) or not os.path.isabs(source):
            continue
        try:
            info = os.stat(source)
        except PermissionError:
            size = _granted_size(owner, executor, args, source)
            if size is None:
                return None
            total += size
            continue
        except (OSError, ValueError):
            continue
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
    return total


# §7.13: le chiavi ERR_DEVICE_* vivono nel catalogo seed
# (install/data/i18n_seed.sqlite, IT+EN) e si risolvono via _msg() puro.
# Guard di presenza: tests/runtime/i18n/test_seed_i18n_gate_keys.py.


def _granted_size(owner: str, executor, args: dict, path: str) -> int | None:
    if not owner or executor is None:
        return None
    try:
        import server_filesystem as server
        import server_filesystem_host as host
        return host.source_size(owner, server.manifest_for(executor), args, path)
    except (OSError, ValueError, TypeError, LookupError):
        return None


def invoke_remote(executor, args: dict, device_id: str, *,
                  timeout_s: int = 30,
                  turn_id: str | None = None,
                  reversibility: str | None = None,
                  env_injections: dict | None = None,
                  actor: str = "", channel: str = "", conversation_id: str = "",
                  invocation_id: str | None = None,
                  dispatch_key: str | None = None,
                  execution_context: object | None = None) -> dict:
    """Esegue `executor` sul device remoto e ritorna il result (shape §2.6).

    `executor` e' la dataclass loader.Executor (serve name + revertible).
    Bloccante come invoke_executor locale: il chiamante e' il runtime sync.
    """
    from devices import get_device
    dev = get_device(device_id)
    dev_name = dev.name if dev else device_id[:12]

    rev = reversibility or (
        "revertible" if getattr(executor, "revertible", False) else "read_only")
    timeout_s = _scaled_timeout_s(timeout_s, args, rev,
                                  owner=getattr(dev, "owner_user_id", "") or "",
                                  executor=executor)
    deadline_ms = int(timeout_s) * 1000
    # METNOS_TURN_ID nell'env del sandbox device (bug live 1ba8e2c4, 6/7): il
    # client fa env_clear() → senza iniezione l'executor revertibile scrive i
    # blob in `_history/no_turn/blob` invece che per-turno, e l'undo device
    # (ADR 0183) non li ritrova. Viaggia SOLO nel payload firmato (mTLS), mai a
    # riposo sul device. `env_injections` esplicito ha precedenza.
    env = dict(env_injections or {})
    # The device package has no model-usage envelope (`llm_telemetry` is not
    # in DEVICE_SUPPORT_FILES): requesting one made every device executor
    # stop on its import inside a turn (live turn fbd6ade1, 30/10/2026).
    env.pop("METNOS_CAPTURE_MODEL_USAGE", None)
    if turn_id:
        env.setdefault("METNOS_TURN_ID", turn_id)
    # Lingua istanza (§7.13): il device rende i messaggi user-facing (repertorio
    # i18n bundleato con lo shim) nella lingua del SERVER. Senza METNOS_LANG
    # cadrebbe su 'en' (default shim) — un'istanza `it` mostrerebbe messaggi in
    # inglese. Viaggia nel payload firmato come l'env sopra, mai a riposo.
    try:
        import i18n as _i18n
        env.setdefault("METNOS_LANG", _i18n.current_lang())
    except Exception:
        pass
    wait_started = time.monotonic()
    try:
        invocation_id = invocations.enqueue_invocation(
            device_id,
            executor.name,
            args or {},
            turn_id=turn_id,
            scope="device",
            reversibility=rev,
            env_injections=env or None,
            deadline_ms=deadline_ms,
            origin_actor=actor or "",
            origin_channel=channel or "",
            origin_conversation_id=conversation_id if channel == "http" else "",
            invocation_id=invocation_id,
            dispatch_key=dispatch_key,
            execution_context=execution_context,
        )
    except invocations.RefusedForUser as refused:
        return {"ok": False, "error": str(refused), "error_class": "needs_user_action"}

    wait_s = timeout_s + WAIT_MARGIN_S
    result = invocations.wait_result(
        invocation_id, wait_s,
        withdraw_unpolled=bool(turn_id and (actor or channel) and execution_context is None),
    )
    observed_ms = round((time.monotonic() - wait_started) * 1000)
    if result == "withdrawn":
        code = "ERR_DEVICE_WORK_WITHDRAWN"
        return {"ok": False, "error": _msg(code, name=dev_name),
                "error_class": "device_error", "error_code": code,
                "invocation_id": invocation_id, "device_id": device_id,
                "_undo": {"outcome": "no_effect"}}
    if result is None:
        log.warning("invocation %s senza result entro %ds (device %s)",
                    invocation_id, wait_s, device_id[:12])
        # A.0 (fase 7): il turno smette di attendere ma l'invocazione RESTA in
        # coda — il device può completarla più tardi. Marcala ABBANDONATA così
        # il submit tardivo chiude l'undo orfano (§2.8: mai un'op mutante che
        # gira e resta non annullabile). Messaggio ONESTO sull'incertezza.
        invocations.mark_abandoned(invocation_id)
        try:
            info = invocations.get_invocation(invocation_id) or {}
        except Exception as exc:
            log.warning("Stato dell'invocazione dopo il timeout non disponibile: %r", exc)
            info = {}
        code = ("ERR_DEVICE_RECEIVED_TIMEOUT" if info.get("delivered_at")
                else "ERR_DEVICE_TIMEOUT")
        return {
            "ok": False,
            "error": _msg(code, name=dev_name, seconds=wait_s),
            "error_class": "remote_timeout",
            "error_code": code,
            "invocation_id": invocation_id,
            "device_id": device_id,
        }

    # Il result e' gia' verificato (device_sig) da complete_invocation.
    # L'output COMPLETO dell'executor (§2.6: entries|results MA anche le chiavi
    # di dominio come total_lines/by_path/summary) viaggia in `payload`: il
    # runtime lo consuma ESATTAMENTE come un result locale. Senza questo il
    # round-trip perdeva tutto ciò che non era `entries` (bug live 3/7:
    # compute_files_loc → n_processed 5 ma entries [] e nessun dato LOC).
    # I metadati di trasporto (sandbox, elapsed_ms) vanno sotto `_remote`,
    # namespaced per non collidere con le chiavi dell'executor.
    payload = result.get("payload")
    readable_failure = isinstance(payload, dict) and (
        isinstance(payload.get("ok"), bool) or bool(payload.get("error_code"))
    )
    if not result.get("ok") and not readable_failure:
        # complete_invocation has stored the authenticated original, including
        # diagnostics. Only the localized failure crosses back into the turn.
        error_class = result.get("error_class")
        code = "ERR_DEVICE_OUTPUT_UNREADABLE"
        action = description_purpose(getattr(executor, "description", "")) or executor.name
        return {
            "ok": False,
            "error_class": (error_class if error_class in (
                "timeout", "non_json", "execution_interrupted") else "device_error"),
            "error_code": code,
            "error": _msg(code, action=action, device=" ".join(dev_name.split())),
            "invocation_id": invocation_id,
            "device_id": device_id,
        }
    if isinstance(payload, dict) and payload:
        merged = dict(payload)
        # Closed native error codes are localized at the server boundary;
        # transport signatures continue to cover the original device bytes.
        from filesystem_permissions import ERROR_CODES
        if merged.get("error_code") in ERROR_CODES:
            merged["error"] = _msg(merged["error_code"])
        for failed in merged.get("failed") or []:
            if isinstance(failed, dict) and failed.get("error_code") in ERROR_CODES:
                failed["error"] = _msg(failed["error_code"])
        merged.setdefault("ok", bool(result.get("ok")))
        remote_meta = {
            "device_id": device_id,
            "invocation_id": invocation_id,
            "sandbox": result.get("sandbox"),
            "elapsed_ms": result.get("elapsed_ms"),
            "server_observed_ms": observed_ms,
        }
        # Telemetria calcolata lato server: non cambia il wire firmato. Le
        # colonne epoch sono additive e restano null sui record storici.
        try:
            info = invocations.get_invocation(invocation_id) or {}
            created = info.get("created_epoch")
            delivered = info.get("delivered_epoch")
            completed = info.get("completed_epoch")
            device_elapsed = result.get("elapsed_ms")
            if isinstance(created, (int, float)) and isinstance(delivered, (int, float)):
                remote_meta["queue_ms"] = max(
                    0, round((delivered - created) * 1000))
            if isinstance(delivered, (int, float)) and isinstance(completed, (int, float)):
                delivered_to_completed = max(
                    0, round((completed - delivered) * 1000))
                remote_meta["delivered_to_completed_ms"] = delivered_to_completed
                if isinstance(device_elapsed, (int, float)):
                    remote_meta["non_executor_ms"] = max(
                        0, delivered_to_completed - round(device_elapsed))
            if isinstance(created, (int, float)) and isinstance(completed, (int, float)):
                remote_meta["roundtrip_ms"] = max(
                    0, round((completed - created) * 1000))
        except Exception as exc:  # best-effort: mai rompere un result valido
            log.debug("remote timing telemetry unavailable: %r", exc)
        merged["_remote"] = remote_meta
        return merged
    # Client pre-payload (0.2.5 e precedenti, non ancora reinstallato): thin
    # body coi soli campi §6.3. Fallback trasparente durante il rollout.
    result.setdefault("ok", False)
    return result
