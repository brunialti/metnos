"""metnos_http_server — HTTP API Phase 1.

Espone:
- /agent/health, /.well-known/metnos.json, /agent/turn, /agent/devices/me
- /admin (dashboard), /admin/changes (+actions, ADR 0158), /admin/executors
  (+stats), /admin/runs, /admin/safety, /admin/turns

Stile uniforme col `runtime.agent_server` (porta 8765 pairing): aiohttp
bare, niente decorator-routing, helper `_error`, ROUTES come tuple list,
middleware funzionali. Auth tramite admin key file + device pairing
token + bypass LAN trusted (vedi `http_auth.auth_middleware`).

Avvio standalone:
    python3 -m metnos_http_server [--host 0.0.0.0 --port 8770]
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

# The daemon is the central execution-policy startup point. Operators can
# still lower or disable the pool explicitly; absent overrides, only signed
# and equivalence-verified executor classes are eligible.
os.environ.setdefault("METNOS_EXECUTOR_PARALLEL", "1")
os.environ.setdefault("METNOS_EXECUTOR_MAX_CLASS", "3")
# Conservative cross-step waves are independently switchable.  Admission is
# still read-only + signed class > 0 + verified equivalence, and any explicit
# deployment value (notably ``0`` for rollback) wins over this default.
os.environ.setdefault("METNOS_ENGINE_PARALLEL_STEPS", "1")

# Resolve once before importing routes/runtime workers. Child executors inherit
# the same capability profile and never need to inspect GPUs or LLM frameworks.
from llm_concurrency import initialize_environment as _init_llm_concurrency
_LLM_CONCURRENCY = _init_llm_concurrency()

from aiohttp import web

import http_async_tasks
import http_routes_admin
import http_routes_agent
import http_routes_durable_workloads
import http_routes_stack
from http_auth import auth_middleware, get_or_create_admin_key, turn_origin_middleware
from http_app_state import (
    ADMIN_KEY, CATALOG_PROVIDER, DURABLE_ARTIFACT_DOWNLOADS,
    DURABLE_ARTIFACT_STORE_FACTORY, DURABLE_SSE_COUNTS,
    DURABLE_WORKLOAD_STORE_FACTORY, SCHEDULER_V2, SSE_RESPONSES, STARTED_AT,
    TURN_POOL, TUTOR_BOOTSTRAP_TASK, STARTUP_FAILURE, STARTUP_REASON, app_get,
)
from http_turn_pool import HttpTurnPool
from logging_setup import get_logger
from process_lock import ProcessLock

log = get_logger(__name__)
log.info(
    "llm_concurrency framework=%s gpu_count=%d batching=%s "
    "parallelism_class=%d max_in_flight=%d executor_parallel=%s "
    "engine_parallel_steps=%s",
    _LLM_CONCURRENCY.framework, _LLM_CONCURRENCY.gpu_count,
    _LLM_CONCURRENCY.batching, _LLM_CONCURRENCY.parallelism_class,
    _LLM_CONCURRENCY.max_in_flight,
    os.environ.get("METNOS_EXECUTOR_PARALLEL", "0"),
    os.environ.get("METNOS_ENGINE_PARALLEL_STEPS", "0"),
)

DEFAULT_HOST = os.environ.get("METNOS_HTTP_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("METNOS_HTTP_PORT", "8770"))
# Lockfile sotto PATH_USER_STATE (rispetta METNOS_USER_STATE per
# storage isolato test/e2e). Override esplicito via METNOS_HTTP_LOCKFILE.
from runtime import config as _C  # noqa: E402
LOCKFILE = Path(os.environ.get(
    "METNOS_HTTP_LOCKFILE",
    str(_C.PATH_USER_STATE / "http_server.lock"),
))


@web.middleware
async def user_language_middleware(request: web.Request, handler):
    """Propaga alla richiesta la lingua autorevole dell'istanza."""
    import i18n as _i18n
    with _i18n.instance_language_context():
        return await handler(request)


def _build_catalog_provider():
    """Load lazily through the shared, revision-aware catalog cache."""
    def get():
        try:
            from loader import load_catalog
            return load_catalog()
        except Exception as e:
            log.warning("catalog load failed: %s", e)
            return []
    return get


@web.middleware
async def maintenance_middleware(request: web.Request, handler):
    """Keep authenticated repair, not arbitrary execution, after failed boot."""
    failure = app_get(request.app, STARTUP_FAILURE, "")
    if not failure or getattr(request.match_info, "http_exception", None):
        return await handler(request)
    allowed = {
        http_routes_agent.health, http_routes_agent.well_known,
        http_routes_stack.stack_health,
        http_routes_admin.admin_login, http_routes_admin.admin_logout,
        http_routes_admin.admin_home, http_routes_admin.admin_services,
        http_routes_admin.admin_service_action,
        http_routes_admin.admin_periodic_service_config,
        http_routes_admin.admin_lre_feature_action,
        http_routes_admin.admin_virt, http_routes_admin.admin_virt_save,
        http_routes_admin.admin_virt_reset,
    }
    if request.match_info.handler not in allowed:
        return web.json_response(
            {"error": "runtime_unavailable", "reason": failure}, status=503,
        )
    return await handler(request)


# --- app factory -------------------------------------------------------------

_CLOSED_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _closed_reason(exc: BaseException) -> str:
    """Name a startup failure by its stable code, never by its detail.

    Birth and store errors carry a closed ``code`` (``catalog_lock_timeout``,
    ``lock_timeout``...); their detail may hold private paths and stays out.
    """
    code = getattr(exc, "code", None)
    if isinstance(code, str) and _CLOSED_CODE.fullmatch(code):
        return code
    return type(exc).__name__


def make_app(*, admin_key: str | None = None) -> web.Application:
    """Costruisce l'app aiohttp con middleware auth + routes registrate."""
    # Authority-dependent execution stays closed on failure, but the operator
    # must retain authenticated access to configuration and lifecycle repair.
    startup_failure = startup_reason = ""
    from executor_birth_bootstrap import require_birth_runtime_before_workers
    try:
        require_birth_runtime_before_workers()
    except Exception as exc:
        startup_failure = "birth_runtime_unavailable"
        startup_reason = _closed_reason(exc)
        log.error("HTTP maintenance only: Birth startup failed (%s: %s)",
                  type(exc).__name__, startup_reason)

    # Prompt integrity is required for agent work, not authenticated repair.
    import prompt_loader
    try:
        prompt_loader.validate_invariant()
    except Exception as exc:
        if not startup_failure:
            startup_failure = "prompt_catalog_invalid"
            startup_reason = _closed_reason(exc)
        log.error("HTTP maintenance only: prompt validation failed (%s: %s)",
                  type(exc).__name__, _closed_reason(exc))

    # client_max_size: cap del body request. 50 MB per accomodare upload
    # multipart di foto reference (drag&drop ADR 0092). Foto JPEG/HEIC/PNG
    # tipiche 2-15 MB ognuna, max 10 file = ~100-150 MB worst case; 50 MB
    # copre il caso comune (≤ 5 foto media risoluzione).
    app = web.Application(
        client_max_size=50 * 1024 * 1024,
        middlewares=[auth_middleware, turn_origin_middleware, user_language_middleware, maintenance_middleware],
    )
    app[STARTED_AT] = time.time()
    app[STARTUP_FAILURE] = startup_failure
    app[STARTUP_REASON] = startup_reason
    app[ADMIN_KEY] = (
        admin_key if admin_key is not None else get_or_create_admin_key())
    app[CATALOG_PROVIDER] = (lambda: []) if startup_failure else _build_catalog_provider()
    from durable_workloads.storage import DurableWorkloadStore
    from durable_workloads.artifacts import ArtifactDownloadRegistry, ArtifactRepository, ArtifactStore
    app[DURABLE_WORKLOAD_STORE_FACTORY] = DurableWorkloadStore.open

    def _open_durable_artifact_store():
        repository = ArtifactRepository.open()
        try:
            return ArtifactStore(_C.PATH_DURABLE_ARTIFACTS, repository)
        except Exception:
            repository.close()
            raise

    app[DURABLE_ARTIFACT_STORE_FACTORY] = _open_durable_artifact_store
    app[DURABLE_ARTIFACT_DOWNLOADS] = ArtifactDownloadRegistry()
    app[DURABLE_SSE_COUNTS] = {}
    turn_pool = HttpTurnPool()
    app[TURN_POOL] = turn_pool

    async def _close_turn_pool(_app):
        # Running Python calls cannot be killed safely. shutdown(wait=False)
        # rejects/cancels queued work while allowing already-running calls to
        # finish; process shutdown remains bounded by the service manager.
        turn_pool.close()
        log.info("http turn pool stopped: %s", turn_pool.stats())

    async def _start_monitor(_app):
        from monitor_capture import start_collector
        start_collector()

    async def _stop_monitor(_app):
        from monitor_capture import stop_collector
        await asyncio.to_thread(stop_collector)

    app.on_startup.append(_start_monitor)
    app.on_cleanup.append(_stop_monitor)
    app.on_cleanup.append(_close_turn_pool)
    log.info("http turn pool ready: %s", turn_pool.stats())

    for method, path, handler in (
        list(http_routes_agent.ROUTES)
        + list(http_routes_durable_workloads.ROUTES)
        + list(http_routes_admin.ROUTES)
        + list(http_routes_stack.ROUTES)
    ):
        app.router.add_route(method, path, handler)

    # Set di SSE pending: usato da _turn_sse per registrarsi e da
    # close_active_sse per chiudere pulitamente al shutdown del server.
    app[SSE_RESPONSES] = set()
    app.on_shutdown.append(http_routes_agent.close_active_sse)

    if startup_failure:
        # No scheduler, producer-dependent jobs, index upgrades or automatic
        # identity synchronization may run in maintenance-only mode.
        return app

    # RM-0003: documentazione pubblicata, fonti supplementari selezionate,
    # manifest ammessi e registri runtime formano un solo artefatto firmato.
    # Il fallimento è fail-soft rispetto al motore: i turni operativi restano
    # disponibili e il boundary Tutor rende MSG_TUTOR_UNAVAILABLE sulle sole
    # domande di aiuto.
    # La compilazione e' un compito di SFONDO, mai un prerequisito dell'ascolto:
    # a catalogo freddo (prima installazione, ambiente di test) impiega minuti e
    # dentro `on_startup` terrebbe il server irraggiungibile per tutto quel
    # tempo, contraddicendo il fail-soft dichiarato qui sopra.
    async def _compile_tutor_catalog():
        try:
            from tutor.catalog import compile_catalog
            digest = await asyncio.get_running_loop().run_in_executor(
                None, compile_catalog)
            log.info("tutor F2 knowledge catalog ready: %s", digest)
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            log.error("tutor F2 bootstrap unavailable: %s", ex)

    async def _bootstrap_tutor(app):
        if os.environ.get("METNOS_TUTOR", "1").strip().lower() in {
                "0", "false", "no", "off"}:
            log.info("tutor disabled by METNOS_TUTOR")
            return
        app[TUTOR_BOOTSTRAP_TASK] = asyncio.create_task(
            _compile_tutor_catalog())

    async def _stop_tutor_bootstrap(app):
        task = app_get(app, TUTOR_BOOTSTRAP_TASK)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    app.on_startup.append(_bootstrap_tutor)
    app.on_shutdown.append(_stop_tutor_bootstrap)

    # TurnEventLog: bind del loop asyncio per le notifiche cross-thread
    # (run_turn gira in executor, scrive eventi via call_soon_threadsafe).
    async def _bind_turn_events_loop(app):
        import asyncio as _a
        from turn_events import TurnEventLog
        TurnEventLog.get().bind_loop(_a.get_running_loop())
    app.on_startup.append(_bind_turn_events_loop)

    # ADR 0093: task async per build asincrona indici immagine.
    # 3 task: healthcheck stale + notification dispatch + tmp sweeper.
    # Cancellati on_shutdown; restartati al boot del daemon.
    if os.environ.get("METNOS_HTTP_DISABLE_BUILD_TASKS") != "1":
        http_async_tasks.register_async_tasks(app)

    # ADR 0112: scheduler v2 co-host. SchedulerDaemon vive come asyncio.Task
    # nel loop dell'HTTP server (no daemon standalone). Cutover staged:
    # in questa fase v2 gestisce SOLO i task user (la cui v1 era rotta per
    # il drift in-memory cross-process). I 5 builtin ager continuano via
    # metnos-scheduler.service v1 finche' PR7 non promuove tutto a v2.
    try:
        from scheduler_v2 import SchedulerDaemon, DEFAULT_DB_PATH
        from scheduler_v2 import builtin_callbacks as _bcb
        from scheduler_v2 import daemon_handle as _dh
        from scheduler_v2 import migrate_v1 as _mig
        # Migrazione user-only al primo boot. Idempotente: se i nomi sono
        # gia' in v2, skip. Best-effort: errori warning, non bloccano boot.
        try:
            import config as _C  # ADR 0148 rename-resilient
            import recurring_tasks as _recurring_tasks
            # The v1 registry remains the authority source for task mandates.
            # Upgrade it before scheduler_v2 reads or executes existing rows.
            _recurring_tasks.init_db()
            recurring_db = _C.DB_RECURRING_TASKS
            state_db = _C.DB_SCHEDULER
            summary = _mig.migrate(
                recurring_db=recurring_db, state_db=state_db,
                target_db=Path(DEFAULT_DB_PATH).expanduser(),
                include_user=True, include_builtin=True,
            )
            log.info("scheduler_v2 migrate: %s", summary)
        except Exception as ex:
            log.warning("scheduler_v2 migration at boot failed: %s", ex)
        sched = SchedulerDaemon(Path(DEFAULT_DB_PATH).expanduser())
        _bcb.install_default_callbacks(sched)
        # Idempotente: seed delle 7 entries di sistema se non gia' presenti
        # (post-migration di solito gia' ci sono; questo copre il caso DB pulito).
        try:
            _bcb.install_default_jobs(sched)
        except Exception as ex:
            log.warning("scheduler_v2 install_default_jobs: %s", ex)
        app[SCHEDULER_V2] = sched

        async def _start_sched(_app):
            await sched.start()
            _dh.set_active(sched)
            log.info("scheduler_v2 started, db=%s pool=%d",
                     sched.db_path, sched.pool_size)

        async def _stop_sched(_app):
            _dh.clear()
            await sched.stop()
            log.info("scheduler_v2 stopped")

        app.on_startup.append(_start_sched)
        app.on_shutdown.append(_stop_sched)
    except Exception as ex:
        log.warning("scheduler_v2 init failed (non-fatal): %s", ex)

    # PR4 (8/5/2026): upgrade incrementale schema indici v1 -> v2 al boot.
    # Async di default (non blocca boot); arricchisce entries esistenti
    # con i campi di `index_schema.ENRICHMENTS` mancanti, riusando
    # vectors.npy. Idempotente: se gia' a INDEX_SCHEMA_VERSION skip.
    try:
        import index_schema_upgrade as _isu
        _u_stats = _isu.upgrade_existing_indices_at_boot()
        log.info("index_schema_upgrade at boot: %s", _u_stats)
    except Exception as ex:
        log.warning("index_schema_upgrade at boot failed: %s", ex)

    # Sync pairings.db → users.user_channels: riconcilia bootstrap pair
    # (Telegram default_chat_id, /pair PAIR.<token>) coi binding identita'
    # multi-user (ADR 0083). Idempotente, deterministico (§7.9).
    # Senza questo, /admin/users/<id> mostra channels=[] anche per host
    # bootstrappato. Best-effort: errori loggano warning, non bloccano boot.
    try:
        import users_pairings_sync as _ups
        _stats = _ups.sync_pairings_to_user_channels()
        log.info("users_pairings_sync at boot: %s", _stats)
    except Exception as ex:
        log.warning("users_pairings_sync at boot failed: %s", ex)

    # Sync users.email → user_channels(channel="mail"): popola il pairing
    # email implicito dai dati anagrafici. Senza, send_messages(via_channel=
    # "mail") fallisce con channel_not_paired:email per utenti con email
    # nota in users ma assente da user_channels (14/5/2026). Idempotente §7.9.
    try:
        import users_email_sync as _ues
        _e_stats = _ues.sync_users_email_to_user_channels()
        log.info("users_email_sync at boot: %s", _e_stats)
    except Exception as ex:
        log.warning("users_email_sync at boot failed: %s", ex)

    # Active sessions schema (Phase 7 Phase 1, 12/5/2026): garantisce
    # `active_sessions` table in users.db. Idempotente.
    try:
        import active_sessions as _as
        _as.init_db()
        log.info("active_sessions schema ready")
    except Exception as ex:
        log.warning("active_sessions init at boot failed: %s", ex)

    return app


# TODO: per restart pulito aggiungere a /etc/systemd/system/metnos-http.service:
#   KillMode=mixed
#   TimeoutStopSec=5
# poi `sudo systemctl daemon-reload`. Combinato con on_shutdown handler sopra,
# il restart dara' 5s alle SSE attive per chiudersi prima di SIGKILL.


# --- runners -----------------------------------------------------------------

async def _serve(host: str, port: int,
                 ready: asyncio.Event | None = None,
                 stop: asyncio.Event | None = None) -> None:
    app = make_app()
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    log.info("metnos_http_server listening on %s:%d", host, port)
    if ready is not None:
        ready.set()
    try:
        if stop is not None:
            await stop.wait()
        else:
            while True:
                await asyncio.sleep(3600)
    finally:
        await runner.cleanup()
        log.info("metnos_http_server stopped")


def run_standalone(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> None:
    logging.basicConfig(
        level=os.environ.get("METNOS_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # Optional domain settings are validated at their invocation boundary;
    # an invalid SMTP preference must not make its repair UI unstartable.
    lock = ProcessLock(LOCKFILE)
    lock.acquire()
    try:
        asyncio.run(_serve(host, port))
    except KeyboardInterrupt:
        log.info("KeyboardInterrupt, shutting down")
    finally:
        lock.release()


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="Metnos HTTP API server")
    p.add_argument("--host", default=DEFAULT_HOST)
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = p.parse_args()
    run_standalone(args.host, args.port)
