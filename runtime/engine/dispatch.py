"""engine/dispatch.py — orchestrator dei 4 layer (entry point engine v2).

Sequence:
  1. Fastpath (L0) lookup → hit → execute direct, done.
  2. Autopath (L1) lookup → hit → execute cached framework.
  3. Validator (L2) optional → pre-execute check.
  4. Engine (L3) = Proposer → Validator (opt) → Executor → on error Recovery → on out_of_scope Terminator.

Entry point single: dispatch.run_turn(query, intent, catalog, invoke_executor_cb, ...).

§7.3 universality: il dispatcher non sa nulla di domain. Solo orchestrazione layer.
"""
from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Iterator
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass
from functools import wraps
from pathlib import Path, PureWindowsPath
from typing import Optional, Callable

from .types import (
    Intent, Framework, RunResult, StepSpec, is_device_failure, result_error_classes,
)
from .partition_plans import PartitionDestinationError
from .executor import (
    DEFAULT_MAX_STEPS, Executor, compute_execution_fingerprint,
    compute_framework_hash, resolve_query_canonical_args,
)
from .routing_pool import build_routing_pool
from .partition_sheets import complete_partition_sheets
from . import fastpath as _fp
from . import autopath as _ap
from . import (
    is_fastpath_enabled, is_autopath_enabled, is_validator_enabled,
    is_output_policy_enabled,
)
from executor_helpers import catalog_names
from request_action_contract import ACTION_MESSAGE_KEYS
from request_grounding import guards as _request_grounding_guards, preserve_named_file_folders
import detection_lexicon_seed_reconciliation as _reconciliation_lex
# SoT delle operazioni singolari ratificate (ADR 0002): il loro oggetto non
# esiste nel vocabolario chiuso, quindi nessun allineamento per-oggetto le
# riguarda.
from vocab import SINGULAR_EXECUTOR_NAMES as _SINGULAR_EXECUTORS

from .turn_diagnostics import collect as _collect_turn, observe as _turn_measure

log = logging.getLogger(__name__)

_PLANNING_MEASURE = ContextVar("planning_measure_scope", default=None)
_PARTITION_LOCAL_OWNER = ContextVar("partition_local_owner", default="")
_SITE_INVOCATION_URL = ContextVar("site_invocation_url", default="")


class _MeasureObserverFailed(BaseException):
    """An observer failure must escape ordinary engine exception handlers."""


def _require_execution():
    if _PLANNING_MEASURE.get() is not None:
        raise _MeasureObserverFailed()


def _measure(operation, *args):
    scope = _PLANNING_MEASURE.get()
    if scope is None:
        return
    try:
        current, state, observe, finish = scope
        if current.get() is not state:
            raise _MeasureObserverFailed()
        (finish if operation == "finish" else observe)(*args)
        if operation == "finish" or current.get() is not state:
            raise _MeasureObserverFailed()
    except Exception:
        raise _MeasureObserverFailed() from None


def _explicit_start_lre_framework(
    query: str,
    catalog: list,
    *,
    runtime_ctx: Optional[dict] = None,
) -> Optional[Framework]:
    """Build the fail-closed compatibility route for an explicit LRE call.

    ``start_lre`` is a technical entry point, not a natural-language routing
    hint.  It is therefore deterministic only when the request repeats one
    registered profile and supplies at least one absolute source path.  Any
    missing or ambiguous field falls through to the ordinary planner.
    """

    text = query if isinstance(query, str) else ""
    if re.search(r"(?<![A-Za-z0-9_])start_lre(?![A-Za-z0-9_])", text) is None:
        return None

    start_executor = next(
        (item for item in (catalog or [])
         if getattr(item, "name", "") == "start_lre"),
        None,
    )
    schema = getattr(start_executor, "args_schema", None) or {}
    profile_values = (
        ((schema.get("properties") or {}).get("profile") or {}).get("enum")
        or []
    )
    matched_profiles = [
        profile for profile in profile_values
        if isinstance(profile, str)
        and re.search(
            rf"(?<![A-Za-z0-9_.-]){re.escape(profile)}"
            rf"(?![A-Za-z0-9_.-])",
            text,
        )
    ]
    if len(matched_profiles) != 1:
        return None

    raw_paths = re.findall(
        r"(?:/[^\s,;]+|[A-Za-z]:[\\/][^\s,;]+)",
        text,
    )
    paths: list[str] = []
    for raw_path in raw_paths:
        path = raw_path.rstrip(".!?:)]}\"'")
        is_windows_absolute = bool(re.fullmatch(
            r"[A-Za-z]:[\\/].+", path,
        ))
        if path and (os.path.isabs(path) or is_windows_absolute) \
                and path not in paths:
            paths.append(path)
    if not paths:
        return None

    args = {"profile": matched_profiles[0], "paths": paths}
    rc = runtime_ctx or {}
    from messages import get as _msg
    prompt = _msg(
        "MSG_APPROVAL_QUESTION",
        action=(
            f"start_lre(profile={matched_profiles[0]}, paths={len(paths)})"
        ),
    )
    approval = StepSpec(tool="get_approval", args={
        "prompt": prompt,
        "on_approve": {"tool": "start_lre", "args": args},
        "timeout_s": 3600,
        "channel": rc.get("channel") or "",
        "actor": rc.get("actor") or "",
    })
    return Framework(
        steps=[approval, StepSpec(tool="final_answer", args={})],
        final_message="",
    )


@dataclass
class DispatchResult:
    """Risultato di run_turn. Sempre coerente con RunResult ma annotato
    con quale layer ha risposto."""
    final_text: str
    final_kind: str
    match_source: str  # 'fastpath' | 'autopath' | 'engine' | 'recovery' | 'terminator'
    framework_hash: str
    elapsed_ms: int
    run: Optional[RunResult] = None
    framework: Optional[Framework] = None
    error_class: str = ""
    # §2.11 errore-runtime→form: osservazione needs_inputs (form get_inputs) che
    # il runtime a valle presenta all'utente invece dell'errore secco. Popolato
    # ONLY when final_kind == "needs_inputs".
    needs_inputs_obs: Optional[dict] = None
    # A durable admission is observable work, not inline executor completion.
    durable_admission: Optional[dict] = None
    # The L0 rows this turn was served from or wrote. A ✗ on the turn removes
    # exactly these (`turn_feedback`): the row a similar request was served
    # from, and the row written under the planning text of a device or site
    # request, are not found from the words the person typed.
    fastpath_rows: tuple = ()
    planning: Optional[dict] = None


def _admit_finalized_long_work(
    framework: Framework,
    callback: Optional[Callable[[Framework], Optional[dict]]],
    *,
    started_at: float,
) -> Optional[DispatchResult]:
    """Translate the optional durable-admission port into a terminal result."""

    if callback is None or framework.request_action_rejection is not None:
        return None
    try:
        outcome = callback(framework)
    except Exception as exc:  # a callback failure must never execute inline
        from messages import get as _msg_get

        log.warning("automatic durable admission failed: %s", type(exc).__name__)
        outcome = {
            "ok": False,
            "error": _msg_get("ERR_LRE_SUBMISSION_FAILED"),
            "error_class": "operation_failed",
        }
    if outcome is None:
        return None
    if not isinstance(outcome, dict) or not isinstance(outcome.get("ok"), bool):
        from messages import get as _msg_get

        outcome = {
            "ok": False,
            "error": _msg_get("ERR_LRE_SUBMISSION_FAILED"),
            "error_class": "contract_violation",
        }
    accepted = outcome["ok"] is True
    admission = dict(outcome)
    if not accepted:
        admission["rejected_steps"] = [
            {"tool": step.tool, "args": sorted(step.args)}
            for step in framework.steps
        ]
    final_text = outcome.get("final_message_hint") or outcome.get("error") or ""
    return DispatchResult(
        final_text=str(final_text),
        final_kind="answer" if accepted else "error",
        match_source="lre",
        framework_hash=compute_framework_hash(framework),
        elapsed_ms=int((time.time() - started_at) * 1000),
        framework=framework,
        durable_admission=admission,
        error_class="" if accepted else str(
            outcome.get("error_class") or "operation_failed"
        ),
    )


def _canonical_framework_for_record(query: str, framework: Framework,
                                    catalog: Optional[list]) -> Framework:
    """Applica ai piani DA REGISTRARE la stessa ri-risoluzione degli slot
    query-specific che Executor.run applica a ESECUZIONE
    (resolve_query_canonical_args: account mail, time_window). Lo store L0
    deve riflettere cio' che esegue (§2.8): senza, un piano ereditato dal
    champion L1 veniva cachato con gli arg della query d'ORIGINE (bug live
    11/6/2026, riga «controlla tutte le mie mailbox ultime 24 ore» con
    account='metnos_system' e zero finestra) — esecuzione corretta a
    runtime, store disonesto, query_specific=0 errato (il piano con
    finestra relativa e' 0a-only per costruzione, vedi CONTENT_ARG_KEYS).
    Ritorna il framework originale se nessun arg cambia."""
    schema_map = {getattr(e, "name", None): getattr(e, "args_schema", None)
                  for e in (catalog or [])}
    changed = False
    new_steps = []
    for s in framework.steps:
        if s.tool and s.tool != "final_answer" and isinstance(s.args, dict):
            new_args = resolve_query_canonical_args(
                s.tool, dict(s.args), query,
                args_schema=schema_map.get(s.tool))
            if new_args != s.args:
                changed = True
            new_steps.append(StepSpec(
                tool=s.tool, args=new_args,
                if_prev_entries_nonempty=s.if_prev_entries_nonempty))
        else:
            new_steps.append(s)
    if not changed:
        return framework
    return Framework(steps=new_steps, fillers=framework.fillers,
                     final_message=framework.final_message)


def _should_cache_plan(framework, query, *, exact_repeat: bool = False) -> bool:
    """Igiene cache L0/L1 (Roberto 15/6): NON registrare un piano che bakeizza un
    VALORE NUMERICO preso dalla query (id/conteggio). Un valore baked darebbe a
    L1 valori baked e, servito per somiglianza, risponderebbe a una query con
    valore diverso. Bug live: delete_tasks(id=42) su «cancella task 40». La
    GARANZIA hard è comunque a serve-time (`_mutating_args_grounded`); questa è
    prevenzione a monte. §7.9 universale.
    (Generalizzazione+re-bind dei valori in L1 = TODO Fable, fix completo.)

    `exact_repeat` (15/11/2026): the caller records the plan for the identical
    sentence only (L0: `fastpath` serves such a row by its exact text, never by
    similarity), so the number check does not apply. Before, any digit of the
    request found in an argument kept even the identical sentence from being
    remembered, and it was planned again every time.

    ESENZIONE (1/7/2026): le chiavi CONTENT_ARG_KEYS/_GLOB_ARG_KEYS sono
    query-specific PER COSTRUZIONE (is_query_specific → 0a-only, mai 0b/L1
    champion) e il replay 0a ri-risolve gli slot (resolve_query_canonical_args):
    il loro numero non discrimina male. Senza esenzione, `time_window=
    "last-24h"` per «ultime 24 ore» bloccava la cache dell'INTERA classe
    «ultimi N giorni/ore/mesi» — progettata cacheabile 0a (fastpath.py, 12/6) —
    e ogni ripetizione ripagava L3. `delete_tasks(ids=[42])` resta bloccato
    (chiave non-content)."""
    # Tool context-dependent (undo/get_inputs/get_approval): il replay fuori
    # dal turno d'origine è scorretto — L0 li rifiuta già in record_success,
    # qui si copre anche il record_observation L1 (un champion col consent-gate
    # baked verrebbe servito a turni interattivi che non lo richiedono).
    if any((getattr(s, "tool", "") or "") in _fp.NON_CACHEABLE_TOOLS
           for s in (getattr(framework, "steps", []) or [])):
        return False
    from .executor import _GLOB_ARG_KEYS, bakes_query_number
    if not exact_repeat and bakes_query_number(
            [getattr(s, "args", None) for s in
             (getattr(framework, "steps", []) or [])], query):
        return False
    # Piani MATERIALIZZATI (bug live anom-1/anom-2, 7/7): uno step MUTANTE
    # con una LISTA literal i cui valori NON compaiono nella query = valori
    # risolti dai RESULT del turno (from_step già materializzato) → il
    # replay 0b canonicalizza quei literal su path nuovi e serve piani
    # incoerenti (delete di 1 file su 4; piano «file e directory» a una
    # query «solo file»). Cacheable SOLO se ogni elemento è nella query
    # (§4.2 caso degenere N=1 literal). Gemello della policy «L1 no baked».
    from pipeline_effects import MUTATING_TOOL_PREFIXES as _MUT_PFX
    _q = (query or "").lower()
    for s in (getattr(framework, "steps", []) or []):
        tool = getattr(s, "tool", "") or ""
        if not any(tool.startswith(p) for p in _MUT_PFX):
            continue
        for k, v in (getattr(s, "args", {}) or {}).items():
            # Esenti SOLO i glob (pattern generici riusabili): i content-key
            # (paths, names…) NON sono esenti QUI — negli step mutanti sono
            # proprio i literal materializzati del bug (l'esenzione content
            # vale per il check numerico, dove il replay ri-risolve gli slot).
            if k in _GLOB_ARG_KEYS or not isinstance(v, list) or not v:
                continue
            if not all(isinstance(x, str) for x in v):
                continue
            # Confine: SOLO elementi PATH-like (con separatore / o \) —
            # il bug è sui path filesystem materializzati; gli slug/id
            # risolti (es. chosen_slugs=[mario-rossi]) restano cacheable
            # per policy (test_fastpath_efficacy) con la garanzia hard a
            # serve-time (_mutating_args_grounded). Wildcard = pattern
            # generico riusabile, esente per valore.
            if any(("/" in x or "\\" in x)
                   and (not any(c in x for c in "*?"))
                   # Destinazione create-only unica per esecuzione: non è un
                   # path materializzato da un result precedente. Il token
                   # viene risolto JIT dal runtime corrente, quindi il replay
                   # exact-match non può sovrascrivere il run precedente.
                   and "${RUNTIME:turn_id}" not in x
                   and x.lower() not in _q for x in v):
                return False
    return True


def _leg_committed_mutations(run) -> list[str]:
    """Tool mutanti già COMMITTATI nel leg fallito (anti-doppia-esecuzione,
    2/7/2026). Delega a pipeline_effects.committed_mutations (SoT §7.9);
    fallback conservativo: ogni mutante con ok=True conta come committato."""
    steps = getattr(run, "steps", None) or []
    try:
        from pipeline_effects import committed_mutations
        return committed_mutations(steps)
    except Exception:
        prefixes = ("delete_", "move_", "send_", "write_",
                    "set_", "create_", "change_", "share_", "render_")
        return [s.tool for s in steps
                if getattr(s, "ok", False)
                and getattr(s, "kind", "live") == "live"
                and any((s.tool or "").startswith(p) for p in prefixes)]


def _ungrounded_mutating_args(framework, query) -> list[tuple[str, str, str]]:
    """INVARIANTE serve-time L0/L1 (GARANZIA, Roberto 15/6). Un piano servito da
    cache (L0) o generalizzato (L1) che contiene uno step MUTANTE è eseguibile
    SOLO se ogni valore DISCRIMINANTE dei suoi arg (numero/id, slug owner/name)
    compare nella query CORRENTE. Se anche uno solo manca → quel valore viene da
    un'ALTRA query → RIFIUTA (re-plan). Invariante hard, indipendente dal
    record-side: nessuna azione distruttiva parte MAI da cache con un target che
    la query corrente non nomina (bug delete_tasks id=42 su «cancella task 40»).
    §7.9. I read non sono toccati (zero impatto su latenza)."""
    try:
        from pipeline_effects import MUTATING_TOOL_PREFIXES
    except Exception:
        MUTATING_TOOL_PREFIXES = ("delete_", "move_", "send_", "write_",
                                  "set_", "create_", "change_", "share_")
    qn = (query or "").lower()
    ungrounded: list[tuple[str, str, str]] = []
    path_keys = frozenset({
        "path", "paths", "dest", "destination", "output_path",
    })
    for s in (getattr(framework, "steps", []) or []):
        tool = getattr(s, "tool", "") or ""
        if not any(tool.startswith(p) for p in MUTATING_TOOL_PREFIXES):
            continue
        for k, v in (getattr(s, "args", {}) or {}).items():
            if k in ("from_step", "from_steps"):
                continue
            vs = str(v)
            # Cartella create-only per-turno: il segmento che contiene il
            # turn_id è generato dal runtime e garantisce un target nuovo. Va
            # ignorato come discriminante, mentre la BASE letterale resta nel
            # controllo sottostante (Documenti/A vs Documenti/B). Scope
            # deliberatamente stretto: solo create_* e soli arg path-like;
            # delete/move/send/update non ricevono alcuna esenzione.
            if (tool.startswith("create_") and k in path_keys
                    and "${RUNTIME:turn_id}" in vs):
                vs = re.sub(
                    r"[^/\\\s]*\$\{RUNTIME:turn_id\}[^/\\\s]*",
                    " ", vs)
            # I PLACEHOLDER non sono valori baked dalla query: `${stepN.field}`
            # (pipe da uno step a monte), `${RUNTIME:...}`, `${FILLER:...}` sono
            # risolti a RUNTIME col dato corrente — non discriminano la query.
            # Cache-key bug (24/6): create_events(start="${step1.entries.0.start}")
            # faceva fallire il grounding (token «step1»/«entries»/«0» non in
            # query) → ogni ripetizione re-pianificava (hit-rate ~1% sui compound
            # propose+fire). Skip i valori interamente-placeholder. §7.9.
            if "${" in vs:
                # Rimuovi i placeholder ${...} prima del check: ciò che resta
                # (eventuali literal misti) viene comunque verificato.
                vs = re.sub(r"\$\{[^}]*\}", " ", vs)
            for tok in re.findall(r"\d+|[a-z0-9._-]+/[a-z0-9._-]+", vs.lower()):
                if tok not in qn:
                    ungrounded.append((tool, str(k), tok))
    return ungrounded


def _mutating_args_grounded(framework, query) -> bool:
    """True se tutti i discriminanti di ogni step mutante sono nella query.

    La policy fail-closed è implementata da ``_ungrounded_mutating_args``;
    questa forma booleana preserva l'API usata dai test e dai chiamanti.
    """
    return not _ungrounded_mutating_args(framework, query)


def _run_is_cacheworthy(run: RunResult) -> bool:
    """No-cache-on-error (Roberto 9/7): un run va in cache (L0 record / L1
    observation) SOLO se efficace — `final_kind=answer`, non abortito, e
    nessun mutante eseguito a 0 effetto reale. Un turno in errore/degenere
    cachato si auto-perpetua (ri-servito in millisecondi bypassando il
    proposer) — è una delle 3 modalità di fallimento L0/L1 viste live 9/7.
    Best-effort sul check mutazioni (fallisce → non blocca, come L0)."""
    if run is None or run.final_kind != "answer" or run.aborted_reason:
        return False
    if any(not getattr(s, "ok", True) for s in (run.steps or [])):
        return False  # step fallito nel mezzo (final honesto ma piano rotto)
    try:
        from pipeline_effects import ineffective_mutations
        if ineffective_mutations(run.steps):
            return False
    except Exception as ex:  # noqa: BLE001 — best-effort ma non muto (§2.8)
        log.warning("cacheworthy: efficacy-check fallito (permetto): %r", ex)
    return True


def _maybe_record_fastpath(query: str, intent: Intent,
                            framework: Framework, run: RunResult,
                            origin: str = "auto",
                            catalog: Optional[list] = None) -> int:
    """Auto-produzione L0 (11/6/2026; classe estesa 12/6/2026): un turno
    completato con SUCCESSO da un piano la cui query esatta NON è ancora in
    cache 0a diventa fastpath: alla ripetizione della stessa query il piano
    parte in millisecondi senza LLM né scan. Sorgenti (origin):
      - 'auto'     — piano PIENO (engine, anche dopo recovery riuscita);
      - 'autopath' — hit L1: il piano di cluster vale anche per la query
        esatta. Bug live 11/6/2026: «controlla tutte le mie mailbox ultime
        24 ore» non registrava MAI perché la famiglia read|messages aveva
        già una skill L1 → ogni ripetizione ripagava embed+scan L1 invece
        del lookup hash 0a;
      - 'cosine'   — hit 0b: il piano servito appartiene a un'ALTRA query
        canonica; registrarlo sotto l'hash di QUESTA promuove la prossima
        ripetizione identica a 0a (niente scan O(N)).
    MAI da hit 0a: la riga esiste già (lookup._touch ne traccia l'uso).
    Le condizioni di cacheabilità (≥1 step-executor, no tool
    context-dependent, no literal temporale assoluto, pertinenza 0a/0b)
    vivono in fastpath.record_success. Best-effort: il fallimento non blocca
    il turno ma non è silenzioso (§2.8: log).

    Criterio di EFFICACIA (12/6/2026, bug live 1dcc8307): `final_kind=answer`
    NON basta — un piano il cui step MUTANTE (delete/move/send/...) ha avuto
    0 effetto reale (n_*=0 / ok=False; es. delete_credentials «not found»)
    è un piano «ok ma a vuoto»: cacharlo lo auto-perpetua e ri-serve il
    misroute in millisecondi bypassando il proposer. Confine deterministico
    §7.9 in pipeline_effects.ineffective_mutations: SOLO i mutanti eseguiti
    a 0-effetto bloccano; un producer (find/read/list) a 0 risultati è un
    esito VALIDO cacheabile; un mutante saltato dalla guard condizionale o
    senza output contabile non è giudicabile e non blocca. Costo del falso
    positivo (mutante legittimamente a vuoto, es. «sposta lo spam» con 0
    spam): il piano si cacherà alla prima esecuzione CON effetto — un
    re-planning in più, mai un misroute perpetuato.

    Returns the id of the row written, 0 when nothing was: the turn keeps it
    so that a ✗ on the turn removes that row (`DispatchResult.fastpath_rows`)."""
    if not is_fastpath_enabled():
        return 0
    if not _run_is_cacheworthy(run):
        return 0
    # A successful read is not a successful write.  In particular, a
    # `find_packages` miss used to be cached for an explicit install request:
    # the executor was healthy, but the requested side effect was absent.
    # Check the intent/framework contract before teaching L0 the plan.
    if (_dropped_required_verbs(framework, query, intent, catalog)
            or _prohibited_plan_verbs(framework, query)):
        log.info("[L0 fastpath] skip record: required action absent from plan")
        return 0
    # Cacheabilità L0 (vedi _should_cache_plan). A plan that holds a number of
    # the request is recorded for the identical sentence only: fastpath keeps
    # such a row out of similarity, so «cancella task 40» is never served the
    # plan of «cancella task 42».
    if not _should_cache_plan(framework, query, exact_repeat=True):
        return 0
    try:
        from pipeline_effects import ineffective_mutations
        ineff = ineffective_mutations(run.steps)
    except Exception as ex:  # best-effort ma non silenzioso (§2.8)
        log.warning("fastpath efficacy-check fallito (registro comunque): %r", ex)
        ineff = []
    if ineff:
        log.info("[L0 fastpath] skip record: step mutante a 0 effetto reale "
                 "%s — piano 'ok a vuoto' non cacheabile (criterio efficacia)",
                 ineff)
        return 0
    # Efficacia estesa (16/6, turn e591854e/71117eef): un piano che DICHIARA
    # un mutante NON-guardato (senza if_prev_entries_nonempty) ma il turno ha
    # 0 effetto reale (0 items E 0 mutations — il mutante e' stato auto-skippato
    # su input vuoto da _mutating_input_is_empty, quindi assente da run.steps e
    # invisibile a ineffective_mutations) NON va cachato: cacharlo auto-perpetua
    # il misroute «no-location→files→0→skip→cache→ri-serve». §7.9.
    #   Confine (vs test_skipped_conditional_mutant_not_blocked): un mutante
    # con if_prev_entries_nonempty=True e' GUARDATO — il piano anticipa la
    # vuotezza come esito NORMALE («svuota lo spam» con 0 spam = piano corretto,
    # vuoto oggi) → cacheabile. Solo il mutante NON-guardato a 0-effetto e'
    # sintomo di piano malformato/misroutato → bloccato. Prima dell'auto-skip
    # questo mutante eseguiva con entries=[] e ineffective_mutations lo coglieva
    # (riga entries==[]); l'auto-skip ha spostato qui quel confine.
    try:
        from pipeline_effects import (pipeline_effect_counts,
                                       MUTATING_TOOL_PREFIXES)
        _c = pipeline_effect_counts(run.steps)
        _declared_unguarded_mutant = any(
            any((getattr(s, "tool", "") or "").startswith(p)
                for p in MUTATING_TOOL_PREFIXES)
            and not getattr(s, "if_prev_entries_nonempty", False)
            for s in (framework.steps or []))
        if (_c and _c.get("items", 0) == 0 and _c.get("mutations", 0) == 0
                and _declared_unguarded_mutant):
            log.info("[L0 fastpath] skip record: mutante non-guardato dichiarato "
                     "ma 0 effetto reale (0 items/0 mutations) — piano inefficace "
                     "non cacheabile")
            return 0
    except Exception as ex:
        log.warning("fastpath noop-check fallito (registro comunque): %r", ex)
    try:
        framework = _canonical_framework_for_record(query, framework, catalog)
        fp_id = _fp.record_success(query, framework, intent=intent,
                                   origin=origin, catalog=catalog)
        if fp_id:
            log.info("[L0 fastpath] auto-record fp_id=%d (origin=%s)",
                     fp_id, origin)
        return int(fp_id or 0)
    except Exception as ex:
        # WARNING, non debug (§2.8): a livello debug questo ramo era
        # invisibile in prod (INFO) e ha nascosto per giorni la causa-radice
        # delle 0 righe (IntegrityError approved_at, fix 11/6/2026).
        log.warning("fastpath.record_success fallita (best-effort): %r", ex)
        return 0


def _apply_ordering_clause(framework: Framework, query: str,
                           catalog: Optional[list]) -> Framework:
    """Normalizzazione deterministica «ordina/raggruppa per X» (§7.9,
    bug live 12/6/2026 T38/T39): qualunque layer abbia prodotto il piano
    (fastpath/autopath/engine/recovery), la clausola di ordinamento della
    query CORRENTE viene tradotta in uno step `sort_entries(by=X)` +
    `group_by=X` sul describe terminale — l'output riflette la chiave
    richiesta invece del raggruppamento intrinseco per tema. Applicata nel
    funnel di dispatch (non nel proposer): un piano cachato/ereditato resta
    un template di STRUTTURA, la clausola si ri-deriva dalla query a ogni
    esecuzione (stessa filosofia di resolve_query_canonical_args).
    Idempotente, no-op senza clausola. Best-effort: mai blocca il turno."""
    try:
        from ordering_clause import apply_to_framework
        names = catalog_names(catalog)
        names.discard(None)
        normalized = apply_to_framework(framework, query,
                                        catalog_names=names or None)
        if normalized is not framework:
            log.info("[ordering_clause] piano normalizzato: %s",
                     [s.tool for s in normalized.steps])
        return normalized
    except Exception as ex:
        log.warning("ordering_clause noop (best-effort): %r", ex)
        return framework


def _enforce_missing_clauses(framework: Framework, intent, query: str,
                             catalog: Optional[list]) -> Framework:
    """§7.9 fallback DETERMINISTICO (Roberto 17/6): se dopo skeleton-hint +
    re-propose una clausola RICHIESTA di `intent.actions` resta SCOPERTA, APPENDI
    lo step mancante (tool object-aligned dal catalog + `from_step` all'ultimo
    step-dati + args derivabili dalla query: `store` da «store <X>»). Inserito
    PRIMA di final_answer, in ordine intent.actions. È l'ENFORCEMENT (ultima
    risorsa) dopo che il proposer NON-VINCOLANTE non ha coperto la clausola:
    garantisce la STRUTTURA; gli args semantici fini (es. status) restano
    dell'LLM/entries. Conservativo: appende SOLO se deriva un tool reale; mai
    inventa tool. No-op senza clausole scoperte. Best-effort."""
    try:
        still = _dropped_required_verbs(
            framework, query, intent, catalog, require_source_links=False)
        if not still:
            return framework
        steps = list(getattr(framework, "steps", None) or [])
        if not steps:
            return framework
        names = catalog_names(catalog)
        names.discard(None)
        from compound_decomposer import derive_tool_name
        from .types import StepSpec
        from detection_lexicon_seed_routing import capture_store_target
        # GAP-B residue (redesign): in v3 il derive delle clausole SCOPERTE e'
        # provider-aware → un compound github che enforce-a la clausola send
        # appende send_messages_github, NON il generico (P1 gatea il pool ma
        # l'enforce ricostruiva il tool col derive provider-blind).
        _q = query
        # from_step = ultimo step-executor (1-based) prima del final_answer
        exec_n = sum(1 for s in steps if (s.tool or "") != "final_answer")
        store = capture_store_target(query or "")
        new_steps: list = []
        for a in (getattr(intent, "actions", None) or []):
            v = a.get("verb") if isinstance(a, dict) else None
            o = a.get("object") if isinstance(a, dict) else None
            if not v or v not in still:
                continue
            tool = derive_tool_name(v, o, names, query=_q)
            if not tool:
                continue
            args: dict = {}
            if exec_n >= 1:
                args["from_step"] = exec_n
            if o == "entries" and store:
                args["store"] = store
            new_steps.append(StepSpec(tool=tool, args=args))
            still.discard(v)
            exec_n += 1  # i nuovi step si concatenano
        if not new_steps:
            return framework
        # inserisci prima di final_answer (se presente), altrimenti in coda
        out = [s for s in steps if (s.tool or "") != "final_answer"]
        out.extend(new_steps)
        finals = [s for s in steps if (s.tool or "") == "final_answer"]
        out.extend(finals or [])
        framework.steps = out
        log.info("[enforce_clauses] appended %d step(s) per clausole scoperte: %s",
                 len(new_steps), [s.tool for s in new_steps])
        return framework
    except Exception as ex:
        log.warning("enforce_missing_clauses noop (best-effort): %r", ex)
        return framework


def _ensure_extract_clause(framework: Framework, intent, query: str,
                           catalog: Optional[list]) -> Framework:
    """§7.9 (bug live 21/6, banco compound-extract-create): la clausola «estrai»
    e' un TRANSFORM INTERMEDIO (produce record strutturati che il consumer
    create/write piping-consuma). Il proposer la droppa spesso e
    `_enforce_missing_clauses` non la recupera (append IN CODA → dopo il create,
    inutile; e derive(extract,messages) andava a None). Qui la INSERIAMO nella
    POSIZIONE giusta — subito dopo l'ultimo PRODUTTORE — con rewiring dei
    `from_step` (i consumer del produttore ora consumano l'extract; i ref a valle
    slittano +1). Scatta se l'intent ha {extract,*}.

    DUE casi (bug live 22/6 «missing 'fields'»): (1) extract_entries ASSENTE →
    INSERISCE con `fields` derivati dalla clausola «estrai X e Y» quando
    disponibili; (2) PRESENTE ma SENZA `fields` → li RIEMPIE quando derivabili.
    In assenza di schema esplicito l'executor usa la propria inferenza bounded.
    Mai eccezioni."""
    try:
        steps = list(getattr(framework, "steps", None) or [])
        if not steps:
            return framework
        import naming_grammar as _ng
        from compound_decomposer import (PRODUCER_VERBS as _PV,
                                         derive_extract_fields,
                                         derive_sink_fields)

        def _verb(s):
            nc = _ng.parse_name(getattr(s, "tool", "") or "")
            return nc.verb if nc else ""
        actions = getattr(intent, "actions", None) or []
        _has_intent_extract = any(isinstance(a, dict)
                                  and (a.get("verb") or "") == "extract"
                                  for a in actions)
        # STRUTTURA (intent flaky-safe, turn bb977a14): un sink columns-declaring
        # che consuma un CONTENT-reader (Doc/pdf/mail/url: testo GREZZO) SENZA
        # extract → i record vanno estratti nelle colonne dichiarate. L'intent
        # DROPPA spesso la clausola-extract IMPLICITA («crea un foglio con i dati:
        # X,Y,Z» non ha un verbo «estrai»); la STRUTTURA la impone. NON per
        # list_/find_/get_files (metadata gia' strutturata) ne' read_*_spreadsheet
        # (righe, FIX-4 passthrough). Richiede fields derivabili (schema-marker).
        _CONTENT_READERS = {"read_files", "read_files_doc", "read_files_pdf",
                            "read_files_html", "read_messages", "read_urls",
                            "read_urls_html", "get_urls", "read_sites"}
        _derived_fields = derive_extract_fields(query)
        _sink_fields = derive_sink_fields(query)
        _spreadsheet_sinks = [
            s for s in steps
            if _verb(s) in ("create", "write")
            and (getattr(s, "tool", "") or "").endswith("_spreadsheet")
        ]
        # Uno spreadsheet dichiara il proprio schema attraverso `columns`.
        # Se il planner ha preservato la richiesta naturale ma non l'argomento,
        # usa gli stessi campi che guideranno l'extract intermedio.
        # A sheet whose columns the planner declared with their sources
        # (`column_specs`) has its schema already: words read from the
        # sentence must not be laid over it. Planned on 16/11/2026: «a sheet
        # with two columns (…), create the subfolder …, move there …» gave
        # six `columns` beside two declared ones, and the sheet refused.
        from tabular_records import has_explicit_column_sources as _declares
        if _sink_fields or _derived_fields:
            for _sink in _spreadsheet_sinks:
                _sa = dict(getattr(_sink, "args", None) or {})
                if not _sa.get("columns") and not _declares(_sa):
                    _sa["columns"] = list(_sink_fields or _derived_fields)
                    _sink.args = _sa
        _need_by_structure = False
        if not _has_intent_extract:
            _has_reader = any((s.tool or "") in _CONTENT_READERS for s in steps)
            _has_col_sink = any(
                _verb(s) in ("create", "write")
                and ((getattr(s, "args", None) or {}).get("columns")
                     or _declares(getattr(s, "args", None) or {}))
                for s in steps)
            # A site page is never a table and an authenticated one is refused
            # by the sink: the records are extracted even with no declared
            # schema (live Fastweb 9696d5b6, 1/11/2026).
            _site_pages_to_sheet = bool(_spreadsheet_sinks) and any(
                (s.tool or "") == "read_sites" for s in steps)
            if (_has_reader and _has_col_sink and _derived_fields) or _site_pages_to_sheet:
                _need_by_structure = True
                log.info("[ensure_extract] trigger STRUTTURALE (content-reader → "
                         "columns-sink, intent senza extract)")
        if not _has_intent_extract and not _need_by_structure:
            return framework
        from .types import StepSpec
        # extract_entries GIA' presente: il proposer a volte lo emette SENZA
        # `fields`. Preferisci la derivazione deterministica quando possibile;
        # altrimenti l'executor applica la propria inferenza bounded.
        # Riempi `fields` DETERMINISTICAMENTE dalla clausola «estrai X e Y». Non
        # ne inseriamo un secondo. Se la query e' opaca → lascia com'e' (errore-
        # guida onesto a valle).
        # SINK BULK a valle (create/write con `columns`) → l'extract deve prendere
        # TUTTI i record, non i primi 20 (default): alza max_per_text (turn 8167889d).
        # A sheet takes every record whatever declares its schema: `columns`
        # or `column_specs` (live Fineco 597237b3, 3/11/2026: four pages cut
        # at 20 movements behind a `column_specs` sheet).
        _bulk_sink = bool(_spreadsheet_sinks) or any(
            _verb(s) in ("create", "write")
            and (getattr(s, "args", None) or {}).get("columns")
            for s in steps)

        def _producer_tool(extract_args: dict) -> str:
            pos = extract_args.get("from_step")
            if isinstance(pos, str) and pos.isdigit():
                pos = int(pos)
            if isinstance(pos, int) and 1 <= pos <= len(steps):
                return (getattr(steps[pos - 1], "tool", "") or "")
            return ""

        def _apply_bulk_limits(extract_args: dict, producer: str) -> None:
            """Keep document limits and bounded per-source collection extraction.

            Link traversal remains opt-in because it has different semantics.
            """
            if not _bulk_sink:
                return
            if producer not in {"read_messages", "read_events"}:
                extract_args.setdefault("max_per_text", _BULK_EXTRACT_CAP)
                return
            extract_args.setdefault("max_per_text", 20)
            extract_args.setdefault("max_total", _BULK_EXTRACT_CAP)
            extract_args.setdefault("max_sources", _BULK_EXTRACT_CAP)
            requests_links = bool(re.search(
                r"\b(?:apri|segui|visita|open|follow|visit)\w*"
                r"(?:\W+\w+){0,3}\W+(?:link|collegament\w*|url)\b",
                query or "", re.IGNORECASE))
            if not requests_links:
                extract_args.setdefault("drill_down", False)

        existing = next((s for s in steps
                         if (getattr(s, "tool", "") or "") == "extract_entries"),
                        None)
        if existing is not None:
            ea = getattr(existing, "args", None) or {}
            if not ea.get("fields"):
                _ef = _derived_fields
                if _ef:
                    ea["fields"] = _ef
                    log.info("[ensure_extract] fields riempiti su extract_entries "
                             "esistente: %s", _ef)
            if not ea.get("instruction") and query:
                ea["instruction"] = query
            if _bulk_sink:
                _apply_bulk_limits(ea, _producer_tool(ea))
                log.info("[ensure_extract] policy bulk su extract esistente: "
                         "producer=%s per_text=%s sources=%s batch=%s",
                         _producer_tool(ea), ea.get("max_per_text"),
                         ea.get("max_sources"), ea.get("batch_size"))
            existing.args = ea
            return framework

        # L'extract va PRIMA del primo CONSUMER mutante (create/write/send/...):
        # cosi' produce i record che il consumer piping-usa. Ignora produttori
        # SPURI dopo il consumer.
        _CONSUMERS = {"create", "write", "send", "move", "delete", "share", "set"}
        ci = next((i for i, s in enumerate(steps) if _verb(s) in _CONSUMERS),
                  len(steps))
        pi = -1  # ultimo PRODUTTORE prima del consumer
        for i in range(ci):
            if _verb(steps[i]) in _PV:
                pi = i
        if pi < 0:  # nessun produttore prima del consumer → ultimo in assoluto
            for i, s in enumerate(steps):
                if _verb(s) in _PV:
                    pi = i
        if pi < 0:
            return framework  # nessun produttore → niente da estrarre
        prod_1b = pi + 1          # indice 1-based del produttore
        k = prod_1b + 1           # indice 1-based dove vivra' l'extract
        # Rewiring from_step PRIMA dell'insert: chi consumava il produttore ora
        # consuma l'extract. Lo SLITTAMENTO degli indici lo fa `insert_steps`
        # (unico posto che rimappa from_step, ${stepN} e final_message insieme);
        # qui resta solo il RICABLAGGIO, che e' semantica di questa guardia.
        # Deriva `fields` DETERMINISTICAMENTE dalla clausola «estrai X e Y»
        # quando sono espliciti. Se la query non li espone, l'executor inferisce
        # internamente un piccolo schema: il guard non conosce il dominio.
        ins_args = {"from_step": prod_1b}
        _fields = _derived_fields
        if _fields:
            ins_args["fields"] = _fields
        if query:
            ins_args["instruction"] = query
        if _bulk_sink:
            _apply_bulk_limits(ins_args, getattr(steps[pi], "tool", "") or "")
        framework.steps = steps
        new_step = StepSpec(tool="extract_entries", args=ins_args)
        insert_steps(framework, pi + 1, [new_step])
        for s in framework.steps:
            if s is new_step:
                continue
            if (getattr(s, "args", None) or {}).get("from_step") == prod_1b:
                s.args["from_step"] = k
        steps = framework.steps
        log.info("[ensure_extract] extract_entries inserito @1b=%d (dopo "
                 "produttore @%d) fields=%s", k, prod_1b, _fields or "—")
        return framework
    except Exception as ex:
        log.warning("ensure_extract_clause noop (best-effort): %r", ex)
        return framework


def _ensure_extracted_period_scope(framework: Framework, intent, query: str,
                                   catalog: Optional[list]) -> Framework:
    """Preserve a Sites collection's calendar periods until its schema exists.

    The period filter is inserted and consumers are rewired now; its field is
    bound from the actual extraction result before invocation. A date is
    always a period (a year, a month, a day or a range, completed with the
    current period). The scope comes from the connected goal, never from
    arbitrary numbers or a source-message period elsewhere in the request.
    """
    try:
        from filter_field_resolver import site_collection_periods

        steps = list(getattr(framework, "steps", None) or [])
        scoped = [(i, periods) for i, step in enumerate(steps)
                  if getattr(step, "tool", "") == "extract_entries"
                  and (periods := site_collection_periods(steps, i + 1, query))]
        if len(scoped) != 1:
            return framework
        ex_idx, periods = scoped[0]
        extract_pos = ex_idx + 1
        filter_args = {"from_step": extract_pos,
                       "where_periods": [list(period) for period in periods]}
        if any((getattr(step, "tool", "") or "") == "filter_entries"
               and (getattr(step, "args", None) or {}).get("from_step") ==
               extract_pos
               and (getattr(step, "args", None) or {}).get("where_periods") ==
               filter_args["where_periods"]
               for step in steps):
            return framework

        filter_pos = extract_pos + 1
        idx_map = {i: (i if i < extract_pos else
                       filter_pos if i == extract_pos else i + 1)
                   for i in range(1, len(steps) + 1)}
        new_steps = [StepSpec(
            tool=step.tool,
            args=_remap_step_refs(dict(getattr(step, "args", {}) or {}),
                                  idx_map),
            if_prev_entries_nonempty=step.if_prev_entries_nonempty,
        ) for step in steps]
        # L'extract resta nella sua posizione: il suo input punta al producer,
        # non al filtro appena inserito. Solo i riferimenti a valle devono
        # consumare il sottoinsieme filtrato.
        new_steps[ex_idx].args = dict(getattr(steps[ex_idx], "args", {}) or {})
        new_steps.insert(ex_idx + 1, StepSpec(
            tool="filter_entries", args=filter_args))
        log.info("[period_scope] filter_entries inserted after extract: periods=%s",
                 periods)
        return Framework(
            steps=new_steps,
            fillers=getattr(framework, "fillers", {}) or {},
            final_message=_remap_step_refs(
                getattr(framework, "final_message", ""), idx_map),
        )
    except Exception as ex:
        log.warning("ensure_extracted_period_scope noop (best-effort): %r", ex)
        return framework


def _fs_container_of(path: str) -> Optional[str]:
    """Cartella-contenitore di un path glob/wildcard, OS-agnostica (posix e
    Windows). «/tmp/x/*»→«/tmp/x»; «C:\\d\\Downloads\\*»→«C:\\d\\Downloads».
    None se il path non è un glob di primo livello (niente wildcard nell'ultimo
    segmento)."""
    if not isinstance(path, str) or not path:
        return None
    import ntpath
    import posixpath
    mod = ntpath if ("\\" in path) else posixpath
    parent, leaf = mod.split(path)
    if any(w in leaf for w in ("*", "?", "[")):
        return parent.rstrip("\\/") or parent
    return None


def _norm_dir(path: str) -> str:
    """Normalizzazione leggera per confronto contenitore↔target: strip di
    separatori/wildcard finali, OS-agnostica. Non risolve symlink (i path
    remoti non sono stat-abili dal server)."""
    if not isinstance(path, str):
        return ""
    return path.rstrip("*").rstrip("\\/") or path


def _scope_dirs_clause_to_contents(framework: Framework, intent, query: str,
                                   catalog: Optional[list]) -> Framework:
    """§2.9 (decisione Roberto 7/7): «cancella i file E le directory NELLA
    cartella X» scopa la clausola dirs ai CONTENUTI di X, non al contenitore.

    Il proposer emette `delete_dirs(paths=[X], force=true)` dove X è la STESSA
    cartella-contenitore della clausola file fratella (`delete_files(paths=[X/*])`
    o un produttore `find_files(base_path=X)`) → rimuove X RICORSIVAMENTE:
    sparisce anche X e i file annidati (over-deletion, turno reale e6259280).
    Fix: inserisci `find_dirs(base_path=X)` e ripunta `delete_dirs` a
    `from_step` → colpisce le SOTTODIRECTORY di X, non X. X sopravvive. `force`
    preservato (l'utente vuole le directory rimosse, non svuotate).

    DISCRIMINANTE (conservativo): scatta SOLO se `delete_dirs` bersaglia
    ESATTAMENTE la cartella che una clausola FILE fratella tratta da contenitore.
    «cancella la cartella X» (senza clausola file) → nessun contenitore-candidato
    → NON si tocca: rimuovere X è ciò che l'utente chiede. best-effort."""
    try:
        steps = list(getattr(framework, "steps", None) or [])
        if not steps:
            return framework
        names = catalog_names(catalog)
        if "find_dirs" not in names or "delete_dirs" not in names:
            return framework  # catalogo privo dei tool → non riscrivere
        from empty_folder_removal import requested
        if requested(query):
            return framework

        def _args(s):
            return getattr(s, "args", None) or {}

        # Contenitori-candidati: cartelle che una clausola FILE tratta da
        # contenitore (find_files/delete_files base_path, o glob paths X/*).
        containers = set()
        for s in steps:
            tool = getattr(s, "tool", "") or ""
            a = _args(s)
            if tool in ("find_files", "delete_files"):
                bp = a.get("base_path")
                if isinstance(bp, str) and bp:
                    containers.add(_norm_dir(bp))
                for p in (a.get("paths") or []):
                    c = _fs_container_of(p)
                    if c:
                        containers.add(_norm_dir(c))
        if not containers:
            return framework

        # delete_dirs che bersaglia ESATTAMENTE un contenitore (paths=[X], niente
        # wildcard, niente from_step: target esplicito = la cartella-contenitore).
        from .types import StepSpec
        rewrote = False
        for dd in list(steps):
            if (getattr(dd, "tool", "") or "") != "delete_dirs":
                continue
            a = _args(dd)
            if a.get("from_step") is not None:
                continue  # già scopato a un produttore (non è il caso rotto)
            paths = a.get("paths")
            if not (isinstance(paths, list) and len(paths) == 1
                    and isinstance(paths[0], str)):
                continue
            if any(w in paths[0] for w in ("*", "?", "[")):
                continue  # glob esplicito = intento diverso, non toccare
            target = _norm_dir(paths[0])
            if target not in containers:
                continue  # bersaglia una sottodir NOMINATA, non il contenitore
            # Nessuno step consuma questo delete_dirs (è terminale): sicuro
            # spostarlo in coda senza rinumerare i from_step esistenti.
            my_idx = steps.index(dd) + 1  # 1-based
            if any(isinstance(_args(s).get("from_step"), int)
                   and _args(s)["from_step"] == my_idx for s in steps):
                continue
            force = a.get("force")
            body = [s for s in steps if s is not dd
                    and (getattr(s, "tool", "") or "") != "final_answer"]
            finals = [s for s in steps if (getattr(s, "tool", "") or "")
                      == "final_answer"]
            body.append(StepSpec(tool="find_dirs", args={"base_path": target}))
            fd_idx = len(body)  # 1-based posizione di find_dirs nel piano finale
            nd_args: dict = {"from_step": fd_idx}
            if force is not None:
                nd_args["force"] = force
            body.append(StepSpec(tool="delete_dirs", args=nd_args))
            steps = body + finals
            rewrote = True
            log.info("[scope_dirs] delete_dirs(paths=[%s]) → find_dirs(base=%s)"
                     "→delete_dirs(from_step=%d): scopato ai contenuti, X resta",
                     target, target, fd_idx)
        if rewrote:
            framework.steps = steps
        return framework
    except Exception as ex:
        log.warning("scope_dirs_clause noop (best-effort): %r", ex)
        return framework


def _ensure_health_arg(framework: Framework, query: str,
                       catalog: Optional[list]) -> Framework:
    """§7.9: completa il contratto delle query di salute del sistema.

    `include_health=true` rende disponibili le sezioni generali, ma su Windows
    non attiva da solo il provider hardware gestito: questo richiede selettori
    espliciti. Perciò una panoramica di stato richiede anche la temperatura
    CPU, che il formatter mostra nel blocco completo; una domanda mirata a RAM,
    disco, rete ecc. conserva invece la raccolta selettiva. La stessa regola
    ripara i piani di temperatura privi dei selettori. Tutte le forme naturali
    provengono dal lessico multilingue. Best-effort e idempotente."""
    try:
        steps = getattr(framework, "steps", None) or []
        if not query:
            return framework
        from tool_grammar import _strip_fs_paths
        lexical_query = _strip_fs_paths(query)
        hw = _dl_match("system.status_query", lexical_query)
        focus_sections: set[str] = set()
        try:
            import detection_lexicon as _dl
            fmap = _dl.mapping("health.section_focus") or {}
            ql = lexical_query.lower()
            focus_sections = {
                str(section) for section, forms in fmap.items()
                if _dl.match_any(forms, ql)
            }
        except Exception:  # noqa: BLE001
            focus_sections = set()
        has_process_step = any(
            (getattr(s, "tool", "") or "") == "get_processes"
            for s in steps)
        if (not hw and focus_sections
                and (_dl_match("machine.reference", lexical_query)
                     or has_process_step)):
            hw = True
        # Compound file+health (turn ddd828a6, 20/7): l'align per oggetto può
        # trasformare il corretto `get_processes(include_health=true)` in
        # `get_files(include_health=true)` perché l'intent primario è files.
        # `include_health` NON appartiene al contratto get_files: è quindi una
        # prova strutturale, non un'euristica. Ripristina il producer health e
        # scarta gli args file-specific ormai incoerenti. Copre anche il caso
        # get_files vuoto quando un find_files separato soddisfa già i file.
        names = catalog_names(catalog)
        has_file_producer = any(
            (getattr(s, "tool", "") or "") in {"find_files", "list_dirs"}
            for s in steps)
        for s in steps:
            tool = (getattr(s, "tool", "") or "")
            a = getattr(s, "args", None)
            a = a if isinstance(a, dict) else {}
            wrong_health_contract = tool != "get_processes" and bool(
                a.get("include_health"))
            empty_get_files = (bool(hw) and tool == "get_files"
                               and has_file_producer
                               and not any(a.get(k) for k in
                                           ("entries", "paths", "from_step")))
            if (wrong_health_contract or empty_get_files) \
                    and "get_processes" in names:
                runtime_args = {k: v for k, v in a.items()
                                if str(k).startswith("_")}
                runtime_args["include_health"] = True
                runtime_args["top"] = 1
                s.tool = "get_processes"
                s.args = runtime_args
                log.info("[health_arg §7.9] %s incompatibile → "
                         "get_processes(include_health=true)", tool)
        health_steps = [
            s for s in steps
            if (getattr(s, "tool", "") or "") == "get_processes"
            and bool((getattr(s, "args", None) or {}).get("include_health"))
        ]
        if not hw and not health_steps:
            return framework
        wants_temperature = (
            "thermal" in focus_sections
            or ((hw or bool(health_steps)) and not focus_sections)
        )
        for s in steps:
            if (getattr(s, "tool", "") or "") == "get_processes":
                a = getattr(s, "args", None)
                if not isinstance(a, dict):
                    a = {}
                    s.args = a
                if not a.get("include_health"):
                    a["include_health"] = True
                    log.info("[health_arg §7.9] get_processes: include_health "
                             "forzato (query hardware/status)")
                # Il provider gestito interpreta le due liste come una sola
                # selezione tipizzata: aggiungerle soltanto quando entrambe
                # sono assenti evita di alterare una richiesta esplicita.
                if (wants_temperature
                        and not a.get("sensor_domains")
                        and not a.get("sensor_types")):
                    a["sensor_domains"] = ["cpu"]
                    a["sensor_types"] = ["temperature"]
                    log.info("[health_arg §7.9] get_processes: selezione "
                             "termica CPU aggiunta (stato/temperatura)")
        return framework
    except Exception as ex:  # noqa: BLE001 — best-effort
        log.warning("ensure_health_arg noop (best-effort): %r", ex)
        return framework


def _normalize_result_folder_exclusion(framework: Framework, query: str,
                                       catalog: Optional[list]) -> Framework:
    """Rende effettiva l'esclusione degli output `Risultati_Metnos_*`.

    Il proposer può applicare il predicato a `name` (che contiene solo il nome
    file) oppure alterare il token in `Risultati_Menos_*`: entrambi lasciano
    rientrare gli XLSX dei run precedenti. Quando la query NOMINA quella famiglia
    e usa una forma negativa, il solo predicato corretto è sul `path` completo.
    Il regex è lo stesso del workflow documentale canonico ed è idempotente.
    """
    try:
        import unicodedata

        folded = unicodedata.normalize("NFKD", query or "").casefold()
        folded = "".join(ch for ch in folded
                         if not unicodedata.combining(ch))
        collapsed = folded.replace("_", "").replace("-", "").replace(" ", "")
        mentions_results = "risultatimetnos" in collapsed
        from detection_lexicon_seed_routing import native_manual_matches
        excludes = native_manual_matches(
            "routing.result_folder_exclusion", folded,
        )
        if not (mentions_results and excludes):
            return framework
        steps = getattr(framework, "steps", None) or []
        canonical = r"^(?!.*[\\/]Risultati_Metnos_[^\\/]+(?:[\\/]|$)).*$"
        last_file_producer = None
        changed = False
        for idx, step in enumerate(steps, 1):
            tool = (getattr(step, "tool", "") or "")
            if tool in {"find_files", "list_dirs"}:
                last_file_producer = idx
                continue
            if tool != "filter_entries" or last_file_producer is None:
                continue
            args = getattr(step, "args", None)
            args = args if isinstance(args, dict) else {}
            if args.get("where_field") != "path" \
                    or args.get("where_regex") != canonical \
                    or "name_regex" in args:
                args.pop("name_regex", None)
                args["where_field"] = "path"
                args["where_regex"] = canonical
                args["from_step"] = last_file_producer
                step.args = args
                changed = True
        if changed:
            log.info("[result_scope §7.9] esclusione Risultati_Metnos_* "
                     "normalizzata sul path completo")
        return framework
    except Exception as ex:  # noqa: BLE001 — best effort
        log.warning("normalize_result_folder_exclusion noop: %r", ex)
        return framework


def _enrich_move_source_dir(framework: Framework, query: str,
                            catalog: Optional[list]) -> Framework:
    """§7.9 (follow-up move-enumeration): «sposta i file DA una cartella X a Y».

    Il proposer passa la CARTELLA X come singola dir-entry a move_files
    (`entries=[{path:X}]`) → il safety-net la rifiuta (è una directory, serve
    allow_dirs) e 0 file si spostano. Ma l'utente vuole i FILE DENTRO X: serve un
    produttore. Fix: inserisci `find_files(base_path=X)` prima del move e ripunta
    move a `from_step`.

    DISCRIMINANTE (conservativo, solo move_files — mai delete): scatta SOLO se la
    query matcha `fs.files_in_folder` («i file da/in <cartella>», lessico IT+EN) E
    la sorgente del move è una SINGOLA path bare (no glob) senza from_step.
    «sposta la cartella X» (senza «file») NON matcha → X si sposta com'è."""
    try:
        if not (query and _dl_match("fs.files_in_folder", query)):
            return framework
        names = catalog_names(catalog)
        if "find_files" not in names:
            return framework
        steps = list(getattr(framework, "steps", None) or [])
        from .types import StepSpec
        rewrote = False
        for mv in list(steps):
            if (getattr(mv, "tool", "") or "") != "move_files":
                continue
            a = getattr(mv, "args", None) or {}
            if a.get("from_step") is not None:
                continue  # già una catena produttore→move
            src = None
            ents = a.get("entries")
            if (isinstance(ents, list) and len(ents) == 1
                    and isinstance(ents[0], dict)):
                src = ents[0].get("path")
            if src is None:
                ps = a.get("paths")
                if isinstance(ps, list) and len(ps) == 1 and isinstance(ps[0], str):
                    src = ps[0]
            if not (isinstance(src, str) and src.strip()):
                continue
            if any(w in src for w in ("*", "?", "[")):
                continue  # glob esplicito = intento diverso, non toccare
            my_idx = steps.index(mv)              # 0-based
            old_mv_1b = my_idx + 1                # 1-based del move PRIMA dell'insert
            # Lo slittamento degli indici e' di `insert_steps`: rimappa
            # from_step, ${stepN} e final_message insieme. Il move si ricabla
            # subito sotto, quindi il suo from_step slittato viene sovrascritto.
            framework.steps = steps
            insert_steps(framework, my_idx,
                         [StepSpec(tool="find_files", args={"base_path": src})])
            steps = framework.steps
            mv.args = {k: v for k, v in a.items()
                       if k not in ("entries", "paths")}
            mv.args["from_step"] = old_mv_1b      # = pos 1-based del find_files
            rewrote = True
            log.info("[move_enum §7.9] move_files(dir=%s) → find_files(base=%s)"
                     "→move_files(from_step=%d): enumera i file", src, src,
                     old_mv_1b)
        if rewrote:
            framework.steps = steps
        return framework
    except Exception as ex:  # noqa: BLE001 — best-effort
        log.warning("enrich_move_source_dir noop (best-effort): %r", ex)
        return framework


# Argument that carries the centre of a geographic search.  It is a manifest
# contract, not a tool name: any executor declaring it takes part in the guard
# below, and `find_places` is only its first consumer.
_GEO_CENTER_ARG = "near"
# The single authority on where the requested subject is. The guard never reads a
# position itself: it wires the plan to this producer, so freshness, source
# ranking and the "I do not know where you are" outcome stay in one place.
_GEO_CENTER_PRODUCER = "get_location"
# Field of the producer's result that carries {lat, lon, ...}.
_GEO_CENTER_FIELD = "location"


def _declares_geo_center(tool: str, catalog: Optional[list]) -> bool:
    """True when the tool's manifest declares the geographic-centre argument."""
    for entry in (catalog or ()):
        if _entry_name(entry) != tool:
            continue
        props = _entry_schema(entry).get("properties")
        return isinstance(props, dict) and _GEO_CENTER_ARG in props
    return False


def _geo_center_is_usable(value) -> bool:
    """True when the planned centre will still be a centre at run time.

    A value the runtime cannot resolve is not a centre, it is a hole that the
    executor silently drops.  Turn 7e0f69a1 planned — and cached —
    `near={"lat": "${RUNTIME:lat}", "lon": "${RUNTIME:lon}"}`, placeholders
    with no resolver: the argument was discarded before the call and the
    search ran with no centre at all.  A step reference stays usable, because
    the producer materialises it.
    """
    if value in (None, "", {}, []):
        return False
    # `0` is the project-wide unset placeholder (§2.4): a centre at (0, 0) is
    # the example being copied verbatim, not a point in the Gulf of Guinea.
    coords = value if isinstance(value, dict) else None
    if isinstance(coords, dict) and isinstance(coords.get("location"), dict):
        coords = coords["location"]
    if isinstance(coords, dict):
        try:
            if (float(coords.get("lat", 1)) == 0.0
                    and float(coords.get("lon", 1)) == 0.0):
                return False
        except (TypeError, ValueError):
            pass

    def _texts(node):
        if isinstance(node, str):
            yield node
        elif isinstance(node, dict):
            for item in node.values():
                yield from _texts(item)
        elif isinstance(node, (list, tuple)):
            for item in node:
                yield from _texts(item)

    usable = True
    for text in _texts(value):
        if "${step" in text or "{{step" in text:
            return True
        if "${" in text or "{{" in text:
            usable = False
    return usable


def _ensure_proximity_center(framework: Framework, query: str,
                             catalog: Optional[list]) -> Framework:
    """§7.9: a search "near where I am" needs a centre, or it ranks by fame.

    Turn 7e0f69a1 ("where is the nearest pharmacy to where I am") planned
    `find_places(queries=["farmacia"])` with no centre: the provider answered
    with namesakes in Padova, Cagliari, Lucca and Bergamo while the asker was
    in Rome.  The machine did know where it stood — `get_location` reads the
    installation position — but nothing in the plan asked it.

    Missing centres use the actor, or the explicitly requested server subject.
    A centre naming that server is an identity to resolve, not a city to append
    to a POI query. Real coordinates, named places and producer references stay
    intact. Reuse only a producer for the same subject. Idempotent on cache hits.
    """
    try:
        if not (query and _dl_match("geo.self_proximity", query)):
            return framework
        names = catalog_names(catalog)
        if _GEO_CENTER_PRODUCER not in names:
            return framework
        steps = list(getattr(framework, "steps", None) or [])
        if not steps:
            return framework
        import target_device
        target = target_device.resolve_target(query, [])
        # Execution adjuncts ("search on the server near me") do not make the
        # server the geographic subject. Nominal subject mentions stay intact
        # in the resolver's cleaned query; execution adjuncts are removed.
        query_subject = ("server" if target.status == "ok" and target.explicit
                         and target.target == target_device.SERVER
                         and target.cleaned_query == query else "actor")
        from .types import StepSpec
        for consumer in list(steps):
            tool = getattr(consumer, "tool", "") or ""
            if not _declares_geo_center(tool, catalog):
                continue
            args = getattr(consumer, "args", None)
            args = args if isinstance(args, dict) else {}
            centre = args.get(_GEO_CENTER_ARG)
            server_centre = target_device.is_server_reference(centre)
            # A planned reference is not authority to substitute the actor
            # for an explicitly requested server. Repair only references to
            # the known location producer, leaving all other data untouched.
            wrong_subject = False
            ref = (re.fullmatch(r"\$\{step([1-9][0-9]*)(?:\.location)?\}", centre)
                   if isinstance(centre, str) else None)
            if query_subject == "server" and ref:
                current_steps = list(framework.steps)
                index = int(ref.group(1)) - 1
                if index < len(current_steps):
                    source = current_steps[index]
                    wrong_subject = (source.tool == _GEO_CENTER_PRODUCER
                                     and ((source.args or {}).get("subject", "actor") != "server"
                                          or (source.args or {}).get("verify")))
            if not server_centre and not wrong_subject and _geo_center_is_usable(centre):
                continue
            subject = "server" if server_centre else query_subject
            # Identity, not equality: two structurally identical steps are
            # distinct positions in the plan and `index()` would return the
            # first one for both.
            steps = list(getattr(framework, "steps", None) or [])
            pos = next((i for i, s in enumerate(steps) if s is consumer), -1)
            if pos < 0:
                continue
            producer_1b = next(
                (i + 1 for i, s in reversed(list(enumerate(steps[:pos])))
                 if (getattr(s, "tool", "") or "") == _GEO_CENTER_PRODUCER
                 and (s.args or {}).get("subject", "actor") == subject
                 and not (s.args or {}).get("verify")),
                0)
            if not producer_1b:
                insert_steps(framework, pos,
                             [StepSpec(tool=_GEO_CENTER_PRODUCER,
                                       args={"subject": subject})])
                producer_1b = pos + 1
            # insert_steps has already remapped any other step references.
            consumer.args = dict(consumer.args or {})
            consumer.args[_GEO_CENTER_ARG] = (
                "${step%d.%s}" % (producer_1b, _GEO_CENTER_FIELD))
            log.info("[proximity §7.9] %s: search centre taken from the "
                     "%s position (step %d)", tool, subject, producer_1b)
        return framework
    except Exception as ex:  # noqa: BLE001 — best-effort
        log.warning("ensure_proximity_center noop (best-effort): %r", ex)
        return framework


# Fratelli-FILESYSTEM (§2.2): `files` e `dirs` sono facce dello stesso dominio
# — «elenca i FILE della cartella X» si serve con list_dirs (container enum).
# Un intent-object `files` NON delegittima uno step `dirs` (e viceversa):
# senza, l'align DEMOLIVA il piano corretto cachato (list_dirs → get/find_files
# a seconda dell'ordine-hash del set, turni 2cd8862a/68f28b01) — stesso
# principio del filesystem-siblings in route_disambiguation.
_FS_SIBLING_OBJECTS = frozenset({"files", "dirs"})


def _fs_equivalent(step_obj: str, intent_objs) -> bool:
    """True se `step_obj` soddisfa uno degli `intent_objs` via l'equivalenza
    filesystem files↔dirs, o via il CARRIER §2.2: un producer files/dirs
    soddisfa un intent images/texts — le ops generiche per path NON duplicano
    `files` (turn a4f1f12c: «carica le foto di /tmp/dir» → il producer
    legittimo è find_files sulla cartella; la guard non deve riscriverlo in
    find_images_indices, che vuole un criterio semantico, non un path)."""
    from vocab import FILE_CARRIER_OBJECTS
    return (step_obj in _FS_SIBLING_OBJECTS
            and any(o in _FS_SIBLING_OBJECTS or o in FILE_CARRIER_OBJECTS
                    for o in (intent_objs or ())))


def _consumes_upstream(step) -> bool:
    """Vero se il passo gia' consuma l'uscita di un passo precedente.

    E' il discriminante fra un produttore MAL ASSEGNATO e un fratello scelto
    DELIBERATAMENTE. Due turni reali con lo stesso intent {get, places} e lo
    stesso strumento find_places:
      - «dimmi la via piu' vicina» → find_places(query="via"): ignora la
        posizione appena calcolata e cerca la parola. E' il misroute.
      - «dimmi le 3 vie piu' vicine e il quartiere» → find_places(queries=
        ["street"], near={lat,lon}): consuma la posizione ed e' la ricerca di
        prossimita' giusta, che `get_places` non saprebbe fare.
    Chi consuma il passo a monte ha una ragione per esistere: non si tocca.
    """
    args = getattr(step, "args", None) or {}
    if args.get("from_step"):
        return True

    def _refers(value) -> bool:
        # Stessa regex del rimappatore degli indici: il riferimento fra passi
        # ha una forma sola, e non se ne inventa una seconda qui.
        if isinstance(value, str):
            return bool(_STEPREF_RE.search(value))
        if isinstance(value, dict):
            return any(_refers(v) for v in value.values())
        if isinstance(value, (list, tuple)):
            return any(_refers(v) for v in value)
        return False

    return any(_refers(value) for value in args.values())


def _wire_upstream_producer(framework: Framework, step, entry) -> None:
    """Collega il passo corretto al produttore che lo precede (§4.1).

    Chi riscrive lo strumento deve lasciare il passo ESEGUIBILE: cambiare il
    verbo senza ricollegare l'ingresso produce un passo giusto e muto, che
    fallisce per argomento mancante. Il collegamento fra passi e' `from_step`,
    e si applica solo quando lo schema del nuovo strumento lo dichiara, il
    passo non ha gia' un ingresso, e il produttore a monte e' UNO SOLO: con
    piu' candidati la scelta non e' deterministica e si lascia stare.
    """
    schema = _entry_schema(entry) or {}
    properties = schema.get("properties") or {}
    if "from_step" not in properties:
        return
    args = getattr(step, "args", None) or {}
    if any(key in args and args[key] not in (None, "", [], {})
           for key in ("from_step", "entries", "coords")):
        return
    steps = list(getattr(framework, "steps", None) or [])
    try:
        position = steps.index(step)
    except ValueError:
        return
    import naming_grammar as _ng
    from vocab import PRODUCER_VERBS
    upstream = [index for index, other in enumerate(steps[:position], start=1)
                if (lambda nc: nc and nc.verb in PRODUCER_VERBS)(
                    _ng.parse_name(getattr(other, "tool", "") or ""))]
    if len(upstream) != 1:
        return
    step.args = {**args, "from_step": upstream[0]}


def _align_framework_action_pairs(framework: Framework, intent, query: str,
                                  catalog: Optional[list]) -> Framework:
    """§7.9: un'azione dell'intent si copre con la COPPIA (verbo, oggetto).

    `enforce_missing_clauses` verifica la proiezione VERBO, `enforce_missing_objects`
    quella OGGETTO. Un piano puo' soddisfarle entrambe senza soddisfare nessuna
    coppia, e li' nessuna guardia guarda: e' un produttore mal assegnato.

    Misurato sul turno «dimmi la via piu' vicina» (intent {get, places}): il
    piano era get_location + find_places, quindi il verbo `get` risultava
    coperto da get_location e l'oggetto `places` da find_places, mentre la
    coppia chiesta — reverse-geocoding da coordinate — non la eseguiva nessuno.
    L'utente riceveva una tabella vuota di ricerche testuali della parola
    «via».

    Deterministica e senza vocabolario: legge solo la grammatica dei nomi,
    l'intent e il catalogo. Riscrive un solo passo, e soltanto quando
    l'intent dissente in modo esplicito:
      - la coppia chiesta esiste come strumento reale e NON e' gia' nel piano
        (un `find` legittimo come precursore di un `get` chiesto resta intatto,
        perche' li' la coppia e' gia' coperta dal suo passo);
      - il passo da correggere produce l'oggetto giusto col verbo sbagliato, e
        la sua coppia non e' a sua volta un'azione chiesta;
      - le operazioni singolari (ADR 0002) non si toccano: il loro oggetto non
        esiste nella grammatica.
    """
    try:
        import naming_grammar as _ng
        from vocab import PRODUCER_VERBS

        actions = [a for a in (getattr(intent, "actions", None) or [])
                   if isinstance(a, dict)]
        if not actions:
            verb = (getattr(intent, "verb", "") or "").lower()
            obj = (getattr(intent, "object", "") or "").lower()
            if verb and obj:
                actions = [{"verb": verb, "object": obj}]
        steps = [s for s in (getattr(framework, "steps", None) or [])
                 if (getattr(s, "tool", "") or "") != "final_answer"]
        if not actions or not steps:
            return framework

        names = catalog_names(catalog)
        by_name = {_entry_name(e): e for e in (catalog or [])}
        wanted = {((a.get("verb") or "").lower(), (a.get("object") or "").lower())
                  for a in actions}
        wanted.discard(("", ""))

        parsed = {}
        for step in steps:
            tool = getattr(step, "tool", "") or ""
            nc = _ng.parse_name(tool) if tool else None
            if nc and nc.verb and nc.obj:
                parsed[id(step)] = (tool, nc)

        def _is_covered(verb: str, obj: str) -> bool:
            # Un produttore filesystem soddisfa il fratello (files↔dirs): la
            # copertura si valuta con la stessa equivalenza del resto del
            # motore, altrimenti list_dirs sembrerebbe non coprire {list,files}.
            return any(nc.verb == verb
                       and (nc.obj == obj or _fs_equivalent(nc.obj, [obj]))
                       for _tool, nc in parsed.values())

        changed = False
        for verb, obj in sorted(wanted):
            # Solo coppie PRODUTTRICI. Una clausola consumatrice (write, create,
            # send...) non si copre riscrivendo un produttore: si distruggerebbe
            # il flusso dei dati — misurato, la guardia trasformava list_dirs in
            # write_files su «elenca i file e mettili in un foglio».
            if not verb or not obj or verb not in PRODUCER_VERBS:
                continue
            if _is_covered(verb, obj):
                continue
            target = f"{verb}_{obj}"
            if target not in names:
                continue
            for step in steps:
                entry = parsed.get(id(step))
                if not entry:
                    continue
                tool, nc = entry
                if tool in _SINGULAR_EXECUTORS or nc.verb == verb:
                    continue
                # Oggetto ESATTO: l'equivalenza filesystem serve a riconoscere
                # una copertura legittima, non a giustificare una riscrittura
                # fra fratelli — quella e' materia dell'allineamento oggetti.
                if nc.obj != obj:
                    continue
                if (nc.verb, nc.obj) in wanted or nc.verb not in PRODUCER_VERBS:
                    continue
                # Il passo serve gia' un'altra coppia chiesta, per equivalenza?
                # Allora non e' mal assegnato: sta facendo il suo lavoro.
                if any(other_verb == nc.verb
                       and _fs_equivalent(nc.obj, [other_obj])
                       for other_verb, other_obj in wanted):
                    continue
                if _consumes_upstream(step):
                    continue
                candidate = by_name.get(target)
                if candidate is None:
                    continue
                # Gli argomenti del verbo sbagliato non valgono per quello
                # giusto: si conformano allo schema del nuovo strumento invece
                # di sopravvivergli addosso.
                previous_args = getattr(step, "args", None) or {}
                step.args = _candidate_args(
                    candidate, previous_args, framework,
                    query, [query], exclude_step=step)
                _wire_upstream_producer(framework, step, candidate)
                # A rewrite that leaves the step unable to run is not an
                # alignment. Measured on «dov'e' il Duomo di Milano»: the
                # intent read {get, places}, so the correct find_places became
                # get_places, which accepts only coordinates — the name in the
                # request had nowhere to go and the turn died on a missing
                # argument. The oracle is the Validator's own, so this guard
                # cannot produce a step the Validator would then reject.
                from .validator import args_contract_error
                contract_error = args_contract_error(
                    step.args, _entry_schema(candidate))
                if contract_error:
                    step.args = previous_args
                    log.info("[action_pair] %s NON riscritto in %s: il nuovo "
                             "contratto resta insoddisfatto (%s)",
                             tool, target, contract_error)
                    continue
                log.info("[action_pair] %s → %s (coppia %s+%s scoperta)",
                         tool, target, verb, obj)
                step.tool = target
                # La copertura si rilegge da `parsed`, che qui viene aggiornato:
                # non esiste un insieme separato da tenere allineato.
                parsed[id(step)] = (target, _ng.parse_name(target))
                changed = True
                break
        if changed:
            log.info("[action_pair] piano riallineato: %s",
                     [getattr(s, "tool", "") for s in
                      (getattr(framework, "steps", None) or [])])
    except Exception as ex:  # noqa: BLE001 — §2.8: il piano resta valido
        log.warning("align_framework_action_pairs noop: %r", ex)
    return framework


def _align_framework_objects(framework: Framework, intent,
                             catalog: Optional[list]) -> Framework:
    """§7.9 deterministico: ri-allinea il tool di uno step quando il proposer
    ha scelto un FRATELLO con l'OGGETTO SBAGLIATO che l'intent NON ha chiesto.

    Bug live 17/6/2026: clausola intent {find,issues} ma Metis compone
    `find_pulls_github` (object=pulls) benche' il prefilter ranki
    `find_issues_github` #1 (prefilter giusto, LLM sbaglia il fratello). Causa
    radice del misroute compound github (issue->pull). Generale (qualunque
    verbo/oggetto): scatta SOLO se l'oggetto scelto e' ASSENTE fra gli oggetti
    che l'intent ha decomposto per quel verbo E un oggetto-intent per quel
    verbo mappa a un tool reale del catalog (stesso qualifier/provider) ->
    swap. Basso falso-positivo: richiede che l'intent dissenta ESPLICITAMENTE.
    No-op senza intent.actions o se l'oggetto gia' combacia. Best-effort."""
    try:
        actions = getattr(intent, "actions", None) or []
        steps = getattr(framework, "steps", None) or []
        # MONO-intent (9/7, turn «stato del server»→get_proposals): l'extractor
        # popola `actions` SOLO sui compound → il guard era NO-OP su tutti i
        # turni mono, proprio dove il proposer locale sbaglia più spesso il
        # fratello («come sta il server»→read_urls_html/wttr.in!). Sintetizza
        # la singola action dal verb/object top-level: stesso contratto.
        if not actions:
            _v = (getattr(intent, "verb", "") or "").lower()
            _o = (getattr(intent, "object", "") or "").lower()
            if _v and _o:
                actions = [{"verb": _v, "object": _o}]
        if not actions or not steps:
            return framework
        by_verb: dict = {}
        for a in actions:
            v = a.get("verb") if isinstance(a, dict) else None
            o = a.get("object") if isinstance(a, dict) else None
            if v and o:
                by_verb.setdefault(v, [])
                if o not in by_verb[v]:
                    by_verb[v].append(o)
        if not by_verb:
            return framework
        names = catalog_names(catalog)
        names.discard(None)
        import naming_grammar as _ng
        changed = False
        for st in steps:
            tool = getattr(st, "tool", None)
            nc = _ng.parse_name(tool) if tool else None
            if not nc:
                continue
            # Operazioni intrinsecamente singolari (ADR 0002,
            # `vocab.SINGULAR_EXECUTOR_NAMES`): `now` e `location` NON sono
            # oggetti del vocabolario chiuso, quindi l'intent non puo'
            # nominarli e sceglie per forza il vicino ammesso — `places` per
            # una domanda sulla propria posizione, `numbers` in un compound
            # con data. Un disaccordo d'oggetto qui non e' prova di fratello
            # sbagliato: e' il limite del vocabolario. Riallineare
            # riscriveva get_location→get_places («dove sono?» rispondeva
            # con un elenco di luoghi) e get_now→get_processes.
            if tool in _SINGULAR_EXECUTORS:
                continue
            intent_objs = by_verb.get(nc.verb)
            if not intent_objs or nc.obj in intent_objs \
                    or _fs_equivalent(nc.obj, intent_objs):
                continue  # verbo non decomposto, o oggetto gia' corretto/equivalente
            for o2 in intent_objs:
                cand = "_".join([nc.verb, o2]
                                + ([nc.qualifier] if nc.qualifier else []))
                if cand in names and cand != tool:
                    st.tool = cand
                    changed = True
                    break
                cand2 = f"{nc.verb}_{o2}"
                if cand2 in names and cand2 != tool:
                    st.tool = cand2
                    changed = True
                    break
        # 2a pass — oggetto ESTRANEO a TUTTO l'intent su step PRODUTTORE.
        # Bug live 21/6 (fatture Anthropic): clausola {find,messages} ma il
        # proposer-LLM compone `read_urls_html` (verbo `read` non fra i verbi
        # intent → il pass per-verbo sopra lo manca; object `urls` MAI chiesto
        # dall'intent). Generale: un produttore (read/find/get/list) con oggetto
        # assente da ogni oggetto-intent e' un misroute → riallinea al primo
        # oggetto-produttore dell'intent non gia' coperto. Intent-driven
        # (richiede dissenso esplicito), §7.9 deterministico, no LLM.
        try:
            from compound_decomposer import (PRODUCER_VERBS as _PRODV,
                                             derive_tool_name as _derive)
            all_objs = {o for lst in by_verb.values() for o in lst}
            producer_objs = [a.get("object") for a in actions
                             if isinstance(a, dict)
                             and a.get("verb") in _PRODV and a.get("object")]
            if all_objs and producer_objs:
                # v3 (banco caso 3): un produttore con oggetto preso SOLO da una
                # clausola CONSUMER (es. read_files per «salvali in un csv») e' un
                # fantasma del proposer flaky → riallinea o DROP. Vedi helper.
                if _align_foreign_producers_v3(framework, producer_objs,
                                               _PRODV, _derive, names, _ng):
                    changed = True
                    steps = getattr(framework, "steps", steps)
        except Exception as ex:
            log.warning("align_objects foreign-obj noop: %r", ex)
        if changed:
            log.info("[align_objects] tool ri-allineati all'intent: %s",
                     [s.tool for s in steps])
        return framework
    except Exception as ex:
        log.warning("align_objects noop (best-effort): %r", ex)
        return framework


def _entry_schema(entry) -> dict:
    """Return an executor args schema for object or mapping catalog entries."""
    if isinstance(entry, dict):
        schema = entry.get("args_schema") or entry.get("args")
    else:
        schema = getattr(entry, "args_schema", None)
    return schema if isinstance(schema, dict) else {}


def _entry_name(entry) -> str:
    return ((entry.get("name") if isinstance(entry, dict)
             else getattr(entry, "name", None)) or "")


def _intent_source_links(framework: Framework, actions):
    """Yield the linked action indexes and their matched plan positions."""
    links = [(index, a["source_action"]) for index, a in enumerate(actions, 1)
             if isinstance(a, dict) and a.get("source_action")]
    if not links:
        return
    source_ids = {source for _, source in links}

    from naming_grammar import parse_name
    from vocab import PRODUCER_VERBS

    pairs = [(a.get("verb"), a.get("object")) if isinstance(a, dict) else (None, None)
             for a in actions]
    parsed = {pos: parse_name(step.tool) for pos, step in enumerate(framework.steps, 1)}
    positions = {}
    for pair in dict.fromkeys(pairs):
        action_ids = [i for i, value in enumerate(pairs, 1) if value == pair]
        plan_ids = [i for i, nc in parsed.items() if nc and (nc.verb, nc.obj) == pair]
        if len(action_ids) == len(plan_ids):
            positions.update(zip(action_ids, plan_ids))

    for action_id in dict.fromkeys(i for link in links for i in link):
        if action_id in positions:
            continue
        verb, obj = pairs[action_id - 1]
        family = PRODUCER_VERBS if verb in PRODUCER_VERBS else {"create", "write"}
        matches = [i for i, nc in parsed.items()
                   if nc and i not in positions.values() and verb in family
                   and nc.verb in family and (nc.obj == obj or (
                       action_id not in source_ids and _fs_equivalent(nc.obj, [obj])))]
        if len(matches) == 1:
            positions[action_id] = matches[0]

    for action_id, source_id in links:
        yield action_id, source_id, positions.get(source_id), positions.get(action_id)


def _source_vector_inputs(schema):
    from from_step_projection import projection_can_fill

    return {name for name in schema.get("required") or [] if projection_can_fill(schema, [name])}


def _source_feeds(steps, origin, target, entries):
    from from_step_projection import (from_step_alternatives,
                                      has_explicit_from_step_alternative,
                                      without_restated_rows)

    pending, seen = [target], set()
    while pending:
        position = pending.pop()
        if position == origin:
            return True
        if position in seen:
            continue
        seen.add(position)
        step = steps[position - 1]
        args = without_restated_rows(step.args or {})
        schema = _entry_schema(entries.get(step.tool))
        alternatives = from_step_alternatives(schema)
        if has_explicit_from_step_alternative(args, schema):
            refs = _step_refs([args.get(name) for name in alternatives])
        elif args.get("from_step") or args.get("from_steps"):
            refs = _step_refs({"from_step": args.get("from_step"), "from_steps": args.get("from_steps")})
        else:
            inputs = _source_vector_inputs(schema)
            can_pipe = alternatives or "from_step" in (schema.get("properties") or {})
            refs = _step_refs([args.get(name) for name in inputs] if inputs or can_pipe else args)
        pending.extend(ref for ref in refs if origin <= ref < position)
    return False


def _bind_intent_sources(framework: Framework, intent, query: str,
                         catalog: Optional[list]) -> Framework:
    """Use source actions as the row inputs of their planned consumers."""
    actions = getattr(intent, "actions", None) or []
    if not any(a.get("source_action") for a in actions if isinstance(a, dict)):
        return framework
    from from_step_projection import from_step_alternatives, has_explicit_from_step_alternative

    entries = {_entry_name(entry): entry for entry in catalog or []}
    steps = framework.steps
    for action_id, source_id, source, target in _intent_source_links(framework, actions):
        if source is None or target is None or source >= target:
            log.info("[intent_sources] unresolved action link %d ← %d", action_id, source_id)
            continue
        step = steps[target - 1]
        if _source_feeds(steps, source, target, entries):
            continue
        args = step.args or {}
        schema = _entry_schema(entries.get(step.tool))
        props = schema.get("properties") or {}
        vector_inputs = _source_vector_inputs(schema)
        if (has_explicit_from_step_alternative(args, schema)
                or args.get("from_step") or args.get("from_steps")
                or any(args.get(name) for name in vector_inputs)
                or not ("from_step" in props or from_step_alternatives(schema) or vector_inputs)):
            log.info("[intent_sources] unbound action link %d ← %d", action_id, source_id)
            continue
        step.args = {key: value for key, value in args.items()
                     if key not in vector_inputs or value}
        step.args["from_step"] = source
    return framework


def _entry_can_produce_object(entry, requested_obj: str) -> bool:
    """Prove object compatibility from naming grammar and typed schema.

    A same-object producer is directly compatible.  ``files`` and ``dirs``
    remain interchangeable only inside their filesystem sibling class.  A
    generic filesystem producer may satisfy a content-kind object (images,
    audio, documents, ...) only when its manifest declares a ``file_globs``
    argument: that typed selector is the evidence that the output can actually
    be restricted to the requested kind.
    """
    import naming_grammar as _ng
    nc = _ng.parse_name(_entry_name(entry))
    if not nc or not nc.obj or not requested_obj:
        return False
    if nc.obj == requested_obj:
        return True
    if nc.obj in _FS_SIBLING_OBJECTS and requested_obj in _FS_SIBLING_OBJECTS:
        return True
    try:
        from file_kinds import (FILE_KIND_EXTENSIONS,
                                canonical_objects_for_kinds)
        kind_objects = canonical_objects_for_kinds(FILE_KIND_EXTENSIONS)
    except Exception:
        kind_objects = set()
    if nc.obj not in _FS_SIBLING_OBJECTS or requested_obj not in kind_objects:
        return False
    props = (_entry_schema(entry).get("properties") or {})
    return any(isinstance(spec, dict)
               and spec.get("semantic_type") == "file_globs"
               for spec in props.values())


def _affinity_chunks(query: str, verb: str, obj: str) -> list[str]:
    """Return clause chunks semantically aligned with one requested action."""
    try:
        from compound_decomposer import split_query_chunks, detect_chunk_action
        chunks = split_query_chunks(query)
    except Exception:
        chunks = []
        detect_chunk_action = None
    aligned: list[str] = []
    for chunk in chunks:
        try:
            action = detect_chunk_action(chunk) if detect_chunk_action else None
        except Exception:
            action = None
        if not action or action[0] != verb:
            continue
        chunk_obj = action[1]
        if chunk_obj == obj or _fs_equivalent(chunk_obj, [obj]) \
                or _fs_equivalent(obj, [chunk_obj]):
            aligned.append(chunk)
    # A single opaque clause is still a valid scope.  The >=2 distinctive-token
    # affinity threshold remains the precision gate.
    if aligned:
        return aligned
    # Whole-query fallback is safe only for one opaque clause. In a real
    # compound it would let affinity evidence from clause B rewrite the
    # producer assigned to clause A.
    return [query] if query and len(chunks) <= 1 else []


def _strong_affinity_candidate(query: str, catalog: Optional[list],
                               verb: str, obj: str, *,
                               current_name: str = ""):
    """Select one strictly stronger manifest-affinity producer, or ``None``.

    The candidate must have the exact requested producer verb, prove object
    compatibility, match at least two distinctive terms in the same clause and
    win uniquely.  Equal evidence is deliberately left to the planner.
    """
    try:
        import naming_grammar as _ng
        from compound_decomposer import PRODUCER_VERBS
        from prefilter import affinity_phrase_score
        if verb not in PRODUCER_VERBS:
            return None
        chunks = _affinity_chunks(query, verb, obj)
        entries = list(catalog or [])
        # Il gate provider e' un VINCOLO DI CONTESTO, non una preferenza del
        # pool: senza il marker nella query la variante provider non e' una
        # candidata legittima. Questo retroscena cercava nell'intero catalogo
        # e la reintroduceva dopo l'esclusione — «quanti file .py in /tmp»
        # finiva su find_files_github, che rispondeva sul repo remoto.
        # Stessa SoT del pool, cosi' la regola resta una sola.
        try:
            from tool_grammar import provider_gate_names
            names = [_entry_name(entry) for entry in entries]
            kept, _excluded = provider_gate_names(names, query)
            allowed = set(kept)
            entries = [entry for entry in entries
                       if _entry_name(entry) in allowed]
        except Exception as ex:  # noqa: BLE001 — §2.8: candidatura resta valida
            log.debug("strong_affinity provider gate noop: %r", ex)
        by_name = {_entry_name(entry): entry for entry in entries}

        def _score(entry) -> int:
            return max((affinity_phrase_score(chunk, entry)
                        for chunk in chunks), default=0)

        current_score = _score(by_name[current_name]) \
            if current_name in by_name else 0
        hits = []
        for entry in entries:
            name = _entry_name(entry)
            nc = _ng.parse_name(name) if name else None
            if (not nc or nc.verb != verb
                    or not _entry_can_produce_object(entry, obj)):
                continue
            score = _score(entry)
            if score >= 2:
                hits.append((score, name, entry, chunks))
        hits.sort(key=lambda item: (-item[0], item[1]))
        if not hits:
            return None
        if len(hits) > 1 and hits[1][0] == hits[0][0]:
            return None
        # The current producer may itself be the unique affinity winner.  It
        # still needs its typed selector derived before object-level coverage
        # is evaluated (e.g. a file producer gains image globs).  Returning it
        # lets the caller complete args without rewriting the tool.
        if hits[0][1] == current_name:
            return hits[0][2], hits[0][3]
        if hits[0][0] <= current_score:
            return None
        return hits[0][2], hits[0][3]
    except Exception as ex:
        log.warning("strong_affinity_candidate noop: %r", ex)
        return None


def _candidate_args(entry, old_args: dict, framework: Framework,
                    query: str, chunks: list[str], *, exclude_step=None) -> dict:
    """Conform and deterministically fill args for an affinity-selected tool."""
    schema = _entry_schema(entry)
    props = (schema.get("properties") or {}) if schema else {}
    args = {key: value for key, value in (old_args or {}).items()
            if key in props or key.startswith("_")}
    try:
        from args_extractor import regex_extract, _PATH_NAMES
        for scope in [*chunks, query]:
            for key, value in regex_extract(scope, schema).items():
                if key not in args or args[key] in (None, "", [], {}):
                    args[key] = value

        # Compound clauses often name one shared container only once.  If the
        # candidate requires a path and exactly one other read producer already
        # carries it, inherit that logical path.  Ambiguous multi-path plans are
        # untouched; placement resolves the logical alias on the chosen host.
        required = set(schema.get("required") or [])
        missing_paths = [name for name in required
                         if name in _PATH_NAMES and not args.get(name)]
        if missing_paths:
            import naming_grammar as _ng
            from compound_decomposer import PRODUCER_VERBS
            values: set[str] = set()
            for step in (getattr(framework, "steps", None) or []):
                if step is exclude_step:
                    continue
                nc = _ng.parse_name(getattr(step, "tool", "") or "")
                if not nc or nc.verb not in PRODUCER_VERBS:
                    continue
                for key, value in (getattr(step, "args", None) or {}).items():
                    if (key in _PATH_NAMES and isinstance(value, str)
                            and value.strip() and "${" not in value):
                        values.add(value.strip())
            if len(values) == 1:
                shared = next(iter(values))
                for name in missing_paths:
                    args[name] = shared
    except Exception as ex:
        log.debug("candidate args derivation noop: %r", ex)
    return args


def _drop_step(framework: Framework, target, *, pattern=None) -> None:
    """Drop one unconsumed step and remap all remaining references."""
    pattern = pattern or _STEPREF_RE
    steps = list(getattr(framework, "steps", None) or [])
    kept = [step for step in steps if step is not target]
    old_pos = {id(step): idx + 1 for idx, step in enumerate(steps)}
    new_pos = {id(step): idx + 1 for idx, step in enumerate(kept)}
    idx_map = {old_pos[id(step)]: new_pos[id(step)] for step in kept}
    for step in kept:
        step.args = _remap_step_refs(getattr(step, "args", None) or {}, idx_map, pattern=pattern)
    framework.final_message = _remap_step_refs(
        getattr(framework, "final_message", "") or "", idx_map, pattern=pattern)
    framework.steps = kept


def _enforce_provider_binding(framework: Framework, query: str,
                              catalog: Optional[list]) -> Framework:
    """§7.9: un piano non puo' usare una variante provider che la query non lega.

    Il gate provider filtra il POOL dei candidati, quindi protegge solo i piani
    nati in quel turno. Un piano che arriva da altrove — una cache L0/L1 scritta
    prima di una correzione, un piano proposto — lo scavalcava e restava
    eseguibile: «quanti file .py in /tmp» rigiocava `find_files_github` e
    rispondeva sul repository remoto invece che sul disco. Il legame provider e'
    un VINCOLO DI CONTESTO, non una preferenza: qui si applica al piano, con la
    stessa SoT del pool. Riscrive al fratello canonico solo se esiste nel
    catalogo; altrimenti lascia lo step com'e' (mai piano monco, §2.8).
    """
    try:
        import detection_lexicon as _dl
        from tool_grammar import active_provider_suffixes
        steps = [step for step in (getattr(framework, "steps", None) or [])
                 if (getattr(step, "tool", "") or "")]
        if not steps:
            return framework
        # `provider_gate_names` non e' riusabile qui: la sua rete di sicurezza
        # «mai pool vuoto» annulla il verdetto su un piano di un solo step.
        # La SoT del legame resta la stessa.
        active = set(active_provider_suffixes(query))
        suffixes = tuple(_dl.mapping("provider.markers"))
        catalog_names = {_entry_name(item) for item in (catalog or [])}
        for step in steps:
            suffix = next((s for s in suffixes if step.tool.endswith(s)), "")
            if not suffix or suffix in active:
                continue
            canonical = step.tool[: -len(suffix)].rstrip("_")
            if not canonical or canonical not in catalog_names:
                continue
            log.info("[provider_binding] %s → %s (marker assente nella query)",
                     step.tool, canonical)
            step.tool = canonical
    except Exception as ex:  # noqa: BLE001 — §2.8: il piano resta valido
        log.warning("enforce_provider_binding noop: %r", ex)
    return framework


def _align_strong_affinity_producers(framework: Framework, intent,
                                     query: str,
                                     catalog: Optional[list]) -> Framework:
    """Correct a producer only when manifest evidence is uniquely stronger.

    This is a semantic backstop for planner/cache variants: it does not know
    tool names or natural-language phrases.  Affinity, naming grammar and typed
    schemas are the only routing evidence.
    """
    try:
        from compound_decomposer import PRODUCER_VERBS
        import naming_grammar as _ng
        actions = [action for action in
                   (getattr(intent, "actions", None) or [])
                   if isinstance(action, dict)]
        if not actions:
            verb = (getattr(intent, "verb", "") or "").lower()
            obj = (getattr(intent, "object", "") or "").lower()
            if verb and obj:
                actions = [{"verb": verb, "object": obj}]
        used_steps: set[int] = set()
        changed = False
        for action in actions:
            verb = (action.get("verb") or "").lower()
            obj = (action.get("object") or "").lower()
            if verb not in PRODUCER_VERBS or not obj:
                continue
            steps = [step for step in
                     (getattr(framework, "steps", None) or [])
                     if (getattr(step, "tool", "") or "") != "final_answer"]
            exact = []
            compatible = []
            for step in steps:
                if id(step) in used_steps:
                    continue
                nc = _ng.parse_name(getattr(step, "tool", "") or "")
                if not nc or nc.verb != verb:
                    continue
                entry = next((item for item in (catalog or [])
                              if _entry_name(item) == step.tool), None)
                if nc.obj == obj:
                    exact.append(step)
                elif entry and _entry_can_produce_object(entry, obj):
                    compatible.append(step)
            current = (exact or compatible or [None])[0]
            if current is None:
                continue
            selected = _strong_affinity_candidate(
                query, catalog, verb, obj, current_name=current.tool)
            if not selected:
                used_steps.add(id(current))
                continue
            candidate, chunks = selected
            candidate_name = _entry_name(candidate)
            if candidate_name == current.tool:
                completed = _candidate_args(
                    candidate, current.args, framework, query, chunks,
                    exclude_step=current)
                if completed != (current.args or {}):
                    current.args = completed
                    changed = True
                used_steps.add(id(current))
                continue
            existing = next((step for step in steps
                             if step is not current
                             and step.tool == candidate_name), None)
            if existing is not None:
                existing.args = _candidate_args(
                    candidate, existing.args, framework, query, chunks,
                    exclude_step=existing)
                pos = (getattr(framework, "steps", None) or []).index(current) + 1
                if not _step_is_consumed(
                        framework.steps, pos, framework.final_message):
                    _drop_step(framework, current)
                    changed = True
                # Both producers have now been assigned to this action. Mark
                # them even when the current step is consumed and cannot be
                # dropped, otherwise another same-verb action may reuse it.
                used_steps.add(id(current))
                used_steps.add(id(existing))
                continue
            current.tool = candidate_name
            current.args = _candidate_args(
                candidate, current.args, framework, query, chunks,
                exclude_step=current)
            used_steps.add(id(current))
            changed = True
        if changed:
            log.info("[strong_affinity] produttori riallineati: %s",
                     [step.tool for step in framework.steps])
        return framework
    except Exception as ex:
        log.warning("align_strong_affinity_producers noop: %r", ex)
        return framework


def _is_get_inputs_misroute(framework: Framework) -> bool:
    """True se l'UNICO step-executor del framework (escluso final_answer) è
    get_inputs → non-decomposizione (il planner chiede invece di agire). Vedi
    guard §7.9 in run_turn. Deterministico, model-independent."""
    exec_steps = [s.tool for s in framework.steps
                  if s.tool and s.tool != "final_answer"]
    return exec_steps == ["get_inputs"]


def _query_verb_polarities(query: str) -> tuple[set[str], set[str]]:
    """Return asserted and prohibited canonical actions with source scope.

    Source offsets and grammar come from the same localized lexicon used by
    other safety checks. An unknown polarity cannot prove a prohibition and
    therefore cannot remove an action supplied by the intent parser.
    """
    from detection_lexicon import polarity_state_at
    from prefilter import canonical_verb_spans

    affirmed: set[str] = set()
    negated: set[str] = set()
    for verb, offset in canonical_verb_spans(query or ""):
        state = polarity_state_at(query, offset)
        if state == "asserted":
            affirmed.add(verb)
        elif state == "negated":
            negated.add(verb)
    return affirmed, negated


def _negated_only_query_verbs(query: str) -> set[str]:
    affirmed, negated = _query_verb_polarities(query)
    return negated - affirmed


def _accepted_rejection(framework: Framework, query: str) -> bool:
    """True when an accepted change rejected exactly this tool sequence for
    exactly this request (the avoid-list decided on the changes page)."""
    try:
        from turn_feedback import accepted_rejections_for_query
        rejected = accepted_rejections_for_query(query)
    except Exception as ex:  # an unreadable register must not stop every turn
        log.warning("[rejected-path] register unreadable: %r", ex)
        return False
    if not rejected:
        return False
    tools = [step.tool for step in framework.steps
             if step.tool and step.tool != "final_answer"]
    return tools in rejected


def _prohibited_plan_verbs(framework: Framework, query: str) -> set[str]:
    """Fail closed when a plan tries to run an explicitly negated action."""
    import re
    from detection_lexicon import native_ready_forms, phrase_spans, polarity_state_at
    from prefilter import canonical_verb_spans
    from engine.routing_pool import explicit_invocations

    tools = {step.tool for step in framework.steps if step.tool}
    invoked = {name for name, _, _ in explicit_invocations(query, tools)}
    direct_actors = (phrase_spans("syntax.direct_actor", query)
                     if native_ready_forms("syntax.direct_actor", require_manual=True) else [])
    forbidden: set[str] = set()
    # A negated invocation forbids the referenced operation, without turning
    # its identifier's fragments into actions in the person's request.
    from naming_grammar import parse_name
    for name, _, _ in explicit_invocations(query, tools, polarity="negated"):
        parsed = parse_name(name)
        if parsed:
            forbidden.add(parsed.verb)
    # If the same action is both requested and prohibited, verb-only evidence
    # cannot prove that a proposed step targets the allowed object. Refuse
    # that plan rather than silently widening the negative clause's scope.
    for verb, offset in canonical_verb_spans(query):
        if polarity_state_at(query, offset) != "negated":
            continue
        word = re.match(r"\w+", query[offset:])
        end = offset + len(word.group()) if word else offset
        direct_only = any(begin >= end and not query[end:begin].strip()
                          for begin, _ in direct_actors)
        for tool in tools:
            if tool.split("_", 1)[0] == verb:
                # "Run X; do not calculate yourself" delegates to the named
                # function. A blanket prohibition, another tool, or missing
                # native syntax still refuses execution.
                if not (direct_only and tool in invoked):
                    forbidden.add(verb)
    return forbidden


def _required_action_not_planned(framework: Framework, query: str, intent,
                                 missing, *, t_start: float,
                                 record_gap: bool = True) -> "DispatchResult":
    """Refuse a plan that drops a requested action, and count it as a gap.

    The refusal is the terminator's answer: it reaches the gap register like
    any other, so a capability asked again and again becomes a proposal.
    ``record_gap`` is False when the plan lost the action only because a
    usable tool was set aside after a usage error: that is not a missing
    capability.
    """
    from messages import get as _msg_get
    if record_gap and _PLANNING_MEASURE.get() is None:
        try:
            from .terminator import record_missing_actions
            planned = {tuple(parts[:2]) for parts in (
                (step.tool or "").split("_") for step in framework.steps)
                if len(parts) >= 2}
            record_missing_actions(query, intent, missing, planned=planned)
        except Exception as ex:  # noqa: BLE001 - the answer must still reach the user
            log.warning("[intent-fulfilment] gap not recorded: %r", ex)
    return DispatchResult(
        final_text=_msg_get("MSG_REQUIRED_ACTION_NOT_PLANNED"),
        final_kind="error", match_source="terminator",
        framework_hash=compute_framework_hash(framework),
        elapsed_ms=int((time.time() - t_start) * 1000),
        framework=framework, error_class="capability_missing")


def _reads_what_nothing_reads(framework: Framework, intent, catalog) -> str:
    """The verb of a request to read an object that no tool can read, or "".

    «List my calendars», when tools create and delete calendars and none
    lists them.  Producers are interchangeable (find/read/get/list), but only
    on the object that was asked: the planner answered with a neighbour — it
    listed folders and got a permission error, or read events and found none —
    so the person had a wrong answer and the gap was never counted (turns
    0ed643fd, ea97d1db, d1c6193c, 14/11/2026).  A request like this is a
    missing capability, and saying so is what lets it be built.

    Only one action, with a producer verb, on an object of the closed
    vocabulary.  It does not apply when the object can be read (by a tool on
    it or, for files and their carriers, on its filesystem sibling), when the
    object is a shape of data rather than a domain (every tool on it is a
    processor: `entries`, `numbers`), or when the plan is one of the singular
    operations whose object the vocabulary cannot name (`get_now`).
    """
    try:
        from vocab import (FILE_CARRIER_OBJECTS, OBJECTS, PROCESSOR_VERBS,
                           PRODUCER_VERBS)
        import naming_grammar as _ng
        verb = str(getattr(intent, "verb", "") or "").lower()
        obj = str(getattr(intent, "object", "") or "").lower()
        actions = [a for a in (getattr(intent, "actions", None) or []) if isinstance(a, dict)]
        if (verb not in PRODUCER_VERBS or obj not in OBJECTS or len(actions) > 1
                or obj in _FS_SIBLING_OBJECTS or obj in FILE_CARRIER_OBJECTS):
            return ""
        verbs_on_object = set()
        known = 0
        for entry in (catalog or []):
            name = _entry_name(entry)
            parsed = _ng.parse_name(name) if name else None
            if not parsed:
                continue
            known += 1
            # A tool may declare that it also serves another object.
            aliases = (entry.get("planning_object_aliases", ())
                       if isinstance(entry, dict) else
                       getattr(entry, "planning_object_aliases", ())) or ()
            if (parsed.verb in PRODUCER_VERBS
                    and (obj in aliases or _entry_can_produce_object(entry, obj))):
                return ""                  # something reads it
            if parsed.obj == obj or obj in aliases:
                verbs_on_object.add(parsed.verb)
        if not known:
            return ""
        if verbs_on_object and verbs_on_object <= set(PROCESSOR_VERBS):
            return ""                      # a shape of data, not a domain
        steps = [step.tool or "" for step in framework.steps]
        if any(tool in _SINGULAR_EXECUTORS for tool in steps):
            return ""
        return verb
    except Exception:  # noqa: BLE001 - a guard never breaks the turn
        return ""


def _dropped_required_verbs(framework: Framework, query: str, intent=None,
                            catalog=None, *, weak_evidence: bool = True,
                            require_source_links: bool = True) -> set:
    """Verbi RICHIESTI dalla query ma ASSENTI dal framework → decomposizione
    incompleta. Copre PRODUCER (find/read/get/list: senza i dati la pipeline è
    monca) + side-effecting espliciti (send/create/write/move/delete/share: «manda
    mail»/«crea evento» vanno portati a termine §4.3). Es. "cerca online ... crea
    evento ... manda mail" che collassa a create_events-only (find+send droppati)
    o a find→create senza send. Universale §7.3/§7.9, multilingue (verbi canonici),
    model-indep. Conservativo: query MULTI-azione (>=2 verbi) oppure una
    singola mutazione esplicita; i soft (describe/classify/sort/filter) NON
    sono richiesti (si fondono nel final).
    """
    try:
        from prefilter import tokenize, detect_canonical_verbs_all
        from vocab import COVERAGE_REQUIRED_VERBS, ACTIONS, PROCESSOR_VERBS, PRODUCER_VERBS
    except Exception:
        return set()
    # Detect actions clause-by-clause before falling back to the historical
    # whole-query bag.  A noun used as a predicate field can also be a verb
    # hint in another domain (for example ``email`` -> send): treating every
    # token as an action made ``find contacts and filter those with an email``
    # look like a three-action request with a missing send step.
    lexical_qverbs = set()
    lexical_writer_chunks = []
    lexical_actions: list[tuple[str, str]] = []
    try:
        from compound_decomposer import split_query_chunks, detect_chunk_action
        for _chunk in split_query_chunks(query or ""):
            _action = detect_chunk_action(_chunk)
            if _action:
                lexical_qverbs.add(_action[0])
                lexical_actions.append((_action[0], str(_action[1] or "")))
                if _action[0] in {"create", "write"}:
                    lexical_writer_chunks.append((_action[0], _chunk))
            elif weak_evidence:
                # Unknown objects (for example a conference topic) prevent
                # structured detection, but the clause's explicit verb still
                # belongs to the request.  Keep the fallback scoped to this
                # clause so nouns in a successfully parsed transform cannot
                # leak in as unrelated actions.  It is weak evidence: a verb
                # of a subordinate clause reads the same («a if who sends the
                # money is …», real turn 2ceac365, 4/11/2026), so the final
                # refusal before execution does not rest on it.
                _chunk_verbs = detect_canonical_verbs_all(tokenize(_chunk))
                lexical_qverbs.update(_chunk_verbs)
                lexical_writer_chunks.extend(
                    (verb, _chunk) for verb in _chunk_verbs
                    if verb in {"create", "write"})
    except Exception:
        lexical_qverbs = set()
        lexical_writer_chunks = []
        lexical_actions = []
    if not lexical_qverbs and weak_evidence:
        lexical_qverbs = set(detect_canonical_verbs_all(tokenize(query or "")))
    qverbs = set(lexical_qverbs)
    # Unisci i verbi della decomposizione LLM (intent.actions): il detector
    # lessicale non copre tutti i verbi NL ("salva"→write, "prendi"→get); la
    # decomposizione sì (multilingue, ZERO dizionari). Così la guard vede i
    # side-effecting reali della query (fix q13: clausola "salva" → write
    # droppata → describe usato come finale, nessun file scritto).
    intent_actions = [
        _a for _a in (getattr(intent, "actions", None) or [])
        if isinstance(_a, dict)
    ]
    source_ids = {a["source_action"] for a in intent_actions if a.get("source_action")}
    for _a in intent_actions:
        _v = _a.get("verb") if isinstance(_a, dict) else None
        if _v:
            qverbs.add(_v)
    # A single-action extraction legitimately leaves ``actions`` empty and
    # stores the canonical action in ``intent.verb``.  Ignoring that primary
    # field made an explicit install request look read-only: ``find_packages``
    # was executed and even cached as if it had completed the requested write.
    # The primary verb is model-produced canonical data, so this remains
    # language- and domain-independent.
    primary_verb = str(getattr(intent, "verb", "") or "").lower()
    if primary_verb in ACTIONS:
        qverbs.add(primary_verb)
    # Intent extraction may include negated clauses. They are constraints,
    # never obligations, even when the planner lists them in intent.actions.
    prohibited = _negated_only_query_verbs(query or "")
    qverbs.difference_update(prohibited)
    # Quoted file contents can leak into both the lexical and model actions.
    # An effect absent from the request cannot be a missing obligation.
    from request_action_contract import ACTIONS as protected_actions
    if qverbs & protected_actions:
        from request_action_authority import evidence
        request = evidence(query or "")
        if request.writes:
            qverbs.difference_update(protected_actions - {verb for verb, _ in request.actions})
    # Producer-only requests stay permissive: find/read/get/list are a
    # substitutable family.  A *single explicit mutation*, however, must not
    # disappear just because the original guard was introduced for compound
    # requests.  That gap turned "install" into a read-only package lookup.
    required_effects = set(COVERAGE_REQUIRED_VERBS) - set(PRODUCER_VERBS)
    if not source_ids and len(qverbs) < 2 and not (qverbs & required_effects):
        # Permissive on the verb, never on the object: see the helper.
        _unreadable = _reads_what_nothing_reads(framework, intent, catalog)
        return {_unreadable} if _unreadable else set()
    fw_verbs = set()
    planned_objects: dict[str, set[str]] = {}
    by_name = {_entry_name(entry): entry for entry in (catalog or [])}
    import naming_grammar as _ng
    has_admin = False
    for s in framework.steps:
        t = s.tool or ""
        if not t or t == "final_answer":
            continue
        head = t.split("_", 1)[0]
        if t == "move_files" and (s.args or {}).get("copy") is True:
            fw_verbs.add("write")  # a copy writes its destination
        if head in ACTIONS:
            fw_verbs.add(head)
            nc = _ng.parse_name(t)
            if nc:
                objects = planned_objects.setdefault(head, set())
                objects.add(nc.obj)
                entry = by_name.get(t)
                aliases = (entry.get("planning_object_aliases", ())
                           if isinstance(entry, dict) else
                           getattr(entry, "planning_object_aliases", ()))
                objects.update(aliases or ())
        # `admin` is the approved system-operation gateway.  It can implement
        # a requested mutation without exposing a verb-prefixed executor
        # (apt/systemctl/mount all share this one gate).
        if t == "admin":
            has_admin = True
            fw_verbs.update(qverbs & required_effects)
    dropped = (qverbs & set(COVERAGE_REQUIRED_VERBS)) - fw_verbs
    # A state change on an unrelated object does not fulfil the request.
    # The old verb-only check accepted set_preferences for set(processes),
    # including on cache hits and recovery. Use the existing canonical intent
    # and signed planning aliases; never infer application names or synonyms.
    requested_actions = intent_actions or [{
        "verb": primary_verb,
        "object": str(getattr(intent, "object", "") or ""),
    }]
    explicit_run_covered = False
    if "run" in qverbs:
        from engine.routing_pool import explicit_catalog_names, explicit_invocations_covered

        available = explicit_catalog_names(query, list(by_name.values()))
        run_actions = [action for action in requested_actions if action.get("verb") == "run"]
        explicit_run_covered = explicit_invocations_covered(
            query, available, [step.tool for step in framework.steps],
            required=len(run_actions))
        if explicit_run_covered:
            dropped.discard("run")
    if not has_admin:
        for action in requested_actions:
            verb, obj = action.get("verb"), action.get("object")
            if verb in prohibited:
                continue
            if verb == "run" and explicit_run_covered:
                continue
            # entries is an abstract in-memory carrier, not a concrete domain.
            if verb not in required_effects or verb not in fw_verbs or not obj or obj == "entries":
                continue
            actual = planned_objects.get(verb, set())
            if obj not in actual and not any(_fs_equivalent(o, [obj]) for o in actual):
                dropped.add(verb)
    # One clause, one action. The lexical reading of a clause and the model's
    # canonical reading name the same act on the same object: «put the
    # signature in the blacklist» reads write/signatures, the intent
    # set/signatures. When the canonical action is planned on that object the
    # lexical verb is another word for it, not a second action that went
    # missing (real turn 05ef3bba, 11/11/2026: a correct plan refused as
    # «capability missing», and a false gap recorded). An object the clause
    # names differently, or a verb the intent itself asks for, stays required.
    _planned_pairs = {(_verb, _obj) for _verb, _objects in planned_objects.items()
                      for _obj in _objects}
    _carried_objects = {
        action.get("object") for action in requested_actions
        if action.get("verb") in required_effects
        and (action.get("verb"), action.get("object")) in _planned_pairs}
    for _verb, _obj in lexical_actions:
        if (_verb in dropped and _verb in required_effects and _obj
                and _obj in _carried_objects
                and not any(action.get("verb") == _verb for action in requested_actions)):
            dropped.discard(_verb)
    # Famiglia PRODUTTORI interscambiabile (find/read/get/list): un produttore
    # qualunque nel framework copre ogni produttore richiesto (find_messages ==
    # read_messages, find_files copre «cerca i file», ...). Senza, «cerca...»
    # con read_X nel piano flaggava 'find' come droppato → enforce appendeva un
    # produttore SPURIO. §7.9 deterministico (bug live 21/6).
    _PRODUCERS = {"find", "read", "get", "list"}
    if (dropped & _PRODUCERS) and (fw_verbs & _PRODUCERS):
        dropped -= _PRODUCERS
    # Aprire un SITO e' aprire una sessione, non leggere un documento. Il
    # rilevatore lessicale porta «apri» a `read` — giusto per un file, dove
    # aprire *e'* leggere; sbagliato per il browser, dove il produttore del
    # dominio e' `open_sites` (ADR 0218: `open` resta la sessione `sites`).
    # Senza questo, un piano corretto «apri → accedi → naviga» veniva
    # dichiarato incapace PRIMA di eseguire un solo passo, con zero passi e
    # `capability_missing` (turno reale 7f6bddbd, 10/9/2026). La frase piu'
    # lunga sopravviveva solo perche' includeva anche una lettura.
    if "read" in dropped and any(
            (s.tool or "") == "open_sites" for s in framework.steps):
        _sites_objects = {(a.get("object") or "") for a in intent_actions}
        _sites_objects.add(str(getattr(intent, "object", "") or ""))
        if "sites" in _sites_objects:
            dropped.discard("read")
    # Famiglia SCRITTORI-FILE interscambiabile (create/write) — OBJECT-scoped
    # (FIX-5, turn 697d1d08 «...metti i path in uno spreadsheet»): l'intent
    # decompone (write,files) ma il proposer compone create_files_spreadsheet
    # (create,files) → `write` resta 'droppato' → enforce appende un write_files
    # SPURIO. Col guard anti-clobber quel write ora ERRA (§2.8: foglio creato ma
    # turno a errore). create_<obj> e write_<obj> dello STESSO object sono lo
    # STESSO sink: un create copre una clausola write e viceversa. NON
    # object-blind (create_events != write_files): confronto per-object dei
    # CONTEGGI. Due azioni con lo stesso verbo conservano la cardinalità; una
    # coppia create+write si fonde soltanto se il create porta già il payload
    # iniziale, cioè prova strutturalmente di aver popolato lo stesso sink.
    # §7.9 deterministico.
    # §5 mail: «cancellare mail» = move_messages(Trash) — il rewrite di
    # `_route_mail_delete_to_trash` SODDISFA la clausola delete. Senza questo,
    # al giro DOPO (hit cache, ADR 0174) enforce ri-appendeva un delete
    # spurio (che derive risolveva pure male — T4 5/7). Scoped: solo se
    # l'intent chiede delete su MESSAGES e un move_messages è nel piano.
    if "delete" in dropped and any(
            (s.tool or "") == "move_messages" for s in framework.steps):
        _del_objs = {(a.get("object") or "") for a in
                     (getattr(intent, "actions", None) or [])
                     if isinstance(a, dict) and a.get("verb") == "delete"}
        if _del_objs <= {"messages", "entries", ""}:
            dropped.discard("delete")
    _WRITERS = {"create", "write"}
    if _WRITERS & dropped:
        import naming_grammar as _ng
        from collections import Counter as _Counter
        _acts = [a for a in intent_actions
                 if isinstance(a, dict) and (a.get("verb") or "") in _WRITERS]
        # Single-action extraction can store the writer only in the primary
        # intent fields.  Include that canonical view when actions omits it;
        # otherwise ``create file`` planned as write_files is rejected as a
        # missing create even though write_files is the filesystem create sink.
        primary_object = str(getattr(intent, "object", "") or "")
        if (primary_verb in _WRITERS and primary_object
                and not any((a.get("verb"), a.get("object"))
                            == (primary_verb, primary_object) for a in _acts)):
            _acts.append({"verb": primary_verb, "object": primary_object})
        need: "_Counter" = _Counter((a.get("object") or "") for a in _acts)
        have: "_Counter" = _Counter()
        populated_creates: "_Counter" = _Counter()
        populated_writes: "_Counter" = _Counter()
        for s in framework.steps:
            nc = _ng.parse_name(s.tool or "") if (s.tool or "") != "final_answer" else None
            if nc and nc.verb in _WRITERS:
                have[nc.obj] += 1
                # Un create che riceve già il payload iniziale realizza in una
                # sola transazione entrambe le facce del lifecycle: crea E
                # popola lo stesso artefatto. L'intent LLM può descrivere
                # erroneamente la popolazione come una seconda action `write`
                # (colonne/righe/contenuto non sono un secondo artefatto).
                # Richiediamo evidenza strutturale nel piano: senza payload il
                # create vuoto NON copre write e l'enforcement resta attivo.
                # Un passo di scrittura che non e' un create non porta un
                # payload iniziale da valutare: senza questo valore di
                # partenza il ramo sotto legge una variabile non assegnata,
                # l'eccezione finisce nel `noop` della guardia e la guardia
                # smette di guardare — in silenzio, su ogni piano con un
                # writer non-create.
                payload = False
                if nc.verb == "create":
                    sa = getattr(s, "args", None) or {}
                    payload = any(
                        key in sa and sa.get(key) not in (None, "", [], {})
                        for key in ("values", "entries", "content", "text",
                                    "items", "events", "from_step")
                    )
                if payload:
                    populated_creates[nc.obj] += 1
                if nc.verb == "write":
                    sa = getattr(s, "args", None) or {}
                    if any(
                        key in sa and sa.get(key) not in (None, "", [], {})
                        for key in ("content", "text", "values", "entries",
                                    "files", "from_step")
                    ):
                        populated_writes[nc.obj] += 1

        # Canonical alias across the two intent views.  The lexical detector
        # can call a phrase ``write`` (for example, put data in a sheet) while
        # the object-aware decomposition calls the same single sink ``create``.
        # Treat it as one lifecycle action only when all of these facts hold:
        # the query did not itself contain both writer verbs, the decomposition
        # contains no separate write clause, and the matching create step is
        # structurally populated.  Thus a genuinely separate write remains
        # required, while create-and-fill is not rejected as incomplete.
        _action_writer_verbs = {
            str(a.get("verb") or "") for a in _acts
        }
        if ("write" in dropped
                and "write" in lexical_qverbs
                and "write" not in _action_writer_verbs
                and "create" in _action_writer_verbs
                and "create" not in lexical_qverbs):
            _create_need = _Counter(
                (a.get("object") or "") for a in _acts
                if (a.get("verb") or "") == "create")
            # A format names the write destination; object nouns can instead
            # be column values. Other created objects need not carry data.
            # Without one format domain retain the original population rule.
            try:
                from compound_decomposer import _format_hint_mapping
                _format_objects = {
                    obj for verb, chunk in lexical_writer_chunks if verb == "write"
                    for surface, (obj, _) in _format_hint_mapping().items()
                    if tokenize(surface) and tokenize(surface) <= tokenize(chunk)
                }
                if len(_format_objects) == 1:
                    _create_need = _Counter({
                        obj: count for obj, count in _create_need.items()
                        if obj in _format_objects
                    })
            except Exception:
                # Unavailable format evidence leaves the old rule intact.
                pass
            if _create_need and all(
                    populated_creates[obj] >= count
                    for obj, count in _create_need.items()):
                dropped.discard("write")

        # An earlier primary action can omit every canonical writer. A single
        # lexical write can share a populated create only if the native object
        # and format resources agree on one domain. Retain unresolved list
        # fragments, repeated targets and conflicting domains as obligations.
        if ("write" in dropped
                and not _action_writer_verbs
                and "create" not in lexical_qverbs
                and len(lexical_writer_chunks) == 1):
            try:
                from compound_decomposer import _format_hint_mapping, _raw_query_chunks
                from prefilter import object_hint_mapping
                _writer_verb, _writer_chunk = lexical_writer_chunks[0]
                if (_writer_verb == "write"
                        and len(_raw_query_chunks(_writer_chunk)) == 1):
                    _writer_tokens = tokenize(_writer_chunk)
                    _writer_objects = set()
                    _object_hints = object_hint_mapping()
                    for _surface, (_obj, _qualifier) in _format_hint_mapping().items():
                        _object_hints.setdefault(_obj, []).append(_surface)
                    for _obj, _hints in _object_hints.items():
                        if any(_hint_tokens and _hint_tokens <= _writer_tokens
                               for _hint_tokens in (tokenize(hint) for hint in _hints)):
                            _writer_objects.add(_obj)
                    if len(_writer_objects) == 1 and populated_creates[
                            next(iter(_writer_objects))] > 0:
                        dropped.discard("write")
            except Exception:
                # Missing native evidence never supplies coverage.
                pass

        # Mirror case for filesystem sinks: the lexical request says create,
        # while the object-aware primary intent and actual sink correctly use
        # write_files.  A populated write creates the missing target and is one
        # lifecycle action, not a missing second create step.
        if ("create" in dropped
                and "create" in lexical_qverbs
                and "write" not in lexical_qverbs
                and primary_verb == "write"
                and primary_object
                and populated_writes[primary_object] > 0):
            dropped.discard("create")

        # Pairing lifecycle sullo STESSO object: N create popolati possono
        # soddisfare fino a N clausole write omonime, senza sommare create+write
        # come artefatti distinti. Ripetizioni dello STESSO verbo conservano
        # invece la cardinalità (create+write+write richiede comunque 2 sink).
        if "write" in dropped:
            by_verb_obj = _Counter(
                ((a.get("verb") or ""), (a.get("object") or ""))
                for a in _acts)
            write_objs = {(a.get("object") or "") for a in _acts
                          if (a.get("verb") or "") == "write"}
            if write_objs and all(
                    populated_creates[obj] > 0
                    and have[obj] >= max(by_verb_obj[("create", obj)],
                                         by_verb_obj[("write", obj)])
                    for obj in write_objs):
                dropped.discard("write")
        for wv in list(_WRITERS & dropped):
            objs = {(a.get("object") or "") for a in _acts if (a.get("verb") or "") == wv}
            if objs and all(have[o] >= need[o] for o in objs):
                dropped.discard(wv)
    # Changing a sheet the request names is writing into it: «in the sheet F
    # split the rows into tabs / add the column C» reads as change(files) and
    # the plan writes tabs of F (real turn 2ceac365, 4/11/2026: refused with
    # zero steps).  Scoped to an existing sheet the request names that the
    # plan both reads or writes and writes into.
    if "change" in dropped and _plan_writes_a_named_sheet(framework, query):
        dropped.discard("change")
    # A producer of ANOTHER object does not serve a request to read an object
    # that nothing reads (see `_reads_what_nothing_reads`).
    _unreadable = _reads_what_nothing_reads(framework, intent, catalog)
    if _unreadable:
        dropped.add(_unreadable)
    for action_id, source_id, source, target in _intent_source_links(framework, intent_actions):
        verb = intent_actions[source_id - 1]["verb"]
        if verb in prohibited:
            continue
        if source is None:
            dropped.add(verb)
        elif require_source_links:
            folded_into_final = (target is None and action_id == len(intent_actions)
                                 and intent_actions[-1]["verb"] in PROCESSOR_VERBS
                                 and source < len(framework.steps)
                                 and framework.steps[-1].tool == "final_answer")
            if not folded_into_final and (target is None or source >= target or
                                          not _source_feeds(framework.steps, source, target, by_name)):
                dropped.add(verb)
    return dropped


def _plan_writes_a_named_sheet(framework: Framework, query: str) -> bool:
    """True when the plan writes a tab of an existing sheet the request names."""
    try:
        from backends.files.local import SHEET_TOOLS_QUALIFIER, named_sheet_headers
        import naming_grammar as _ng
        names = {sheet["name"].casefold() for sheet in named_sheet_headers(query)}
    except Exception:  # noqa: BLE001 - no evidence, no exemption
        return False
    if not names:
        return False
    touched, writes = set(), False
    for step in getattr(framework, "steps", None) or []:
        parts = _ng.parse_name(step.tool or "")
        if parts is None or parts.qualifier != SHEET_TOOLS_QUALIFIER:
            continue
        args = step.args if isinstance(step.args, dict) else {}
        target = args.get("path") or args.get("spreadsheet_id")
        if isinstance(target, str) and target.strip():
            touched.add(Path(target.strip()).stem.casefold()
                        if Path(target.strip()).suffix else target.strip().casefold())
        writes = writes or parts.verb == "write"
    return writes and bool(touched & names)


def _normalize_store_clauses(intent, query: str, catalog: Optional[list]) -> None:
    """D2-c (§7.9, 18/6): se la query referenzia uno STORE-SINK interno
    (detection_lexicon `object.store_sink`), ri-mappa a `entries` le clausole
    di `intent.actions` che l'LLM ha classificato con un OGGETTO NON-routabile.

    Lo store e' un contenitore `entries`: write/delete/find su uno store sono
    write_entries/delete_entries/find_entries. Sotto contesa del server
    condiviso l'LLM puo' flippare la clausola store a {write, issues}
    (derive_tool_name=None → enforce affamato, vedi `_enforce_missing_clauses`).

    Sicuro per costruzione (tool-existence guard): flippa SOLO se (verb,object)
    NON risolve un tool reale MA (verb,entries) si'. Cosi' la clausola
    {find,issues}→find_issues_github (routabile) NON viene mai toccata, e solo
    le clausole store orfane (write_issues inesistente) diventano write_entries.
    Muta `intent.actions` in place. No-op senza actions o store-sink. Gira
    PRIMA della cache: la sig compound-aware vede le actions gia' corrette."""
    try:
        actions = getattr(intent, "actions", None) or []
        if not actions:
            return
        import detection_lexicon as _dl
        if not _dl.match("object.store_sink", query or ""):
            return
        names = catalog_names(catalog)
        names.discard(None)
        from compound_decomposer import derive_tool_name
        # Verbi store-capaci: le tre operazioni dello store generico
        # (find/write/delete_entries). `read`/`get` su store → find_entries.
        _STORE_VERBS = {"write", "delete", "find", "read", "get"}
        changed = False
        for a in actions:
            if not isinstance(a, dict):
                continue
            v = (a.get("verb") or "").lower()
            o = (a.get("object") or "").lower()
            if v not in _STORE_VERBS or o == "entries":
                continue
            # Routabile ANCHE via provider-suffix (ADR 0136): find_issues
            # liscio non esiste ma find_issues_github sì — derive_tool_name
            # non compone i qualifier provider e il flip avvelenava la
            # clausola sorgente a (find, entries) → find_entries sullo store
            # locale, GitHub mai interrogato (bug live task 35, 6/7:
            # ri-avvelenava la cache a ogni fire anche dopo la purga).
            _pfx = f"{v}_{o}"
            _routable_suffixed = any(
                n == _pfx or n.startswith(_pfx + "_") for n in names)
            if not _routable_suffixed and \
                    derive_tool_name(v, o, names) is None and \
                    derive_tool_name(v, "entries", names):
                a["object"] = "entries"
                changed = True
        if changed:
            log.info("[store_clauses] ri-mappate a entries: %s",
                     [(a.get("verb"), a.get("object")) for a in actions])
    except Exception as ex:
        log.warning("normalize_store_clauses noop (best-effort): %r", ex)


def _decontaminate_clause_objects(intent, query: str, catalog: Optional[list]) -> None:
    """§7.9 v3 (de-contaminazione, 19/6): corregge l'OGGETTO di una clausola di
    `intent.actions` quando l'LLM l'ha CONTAMINATO da una clausola vicina.

    Causa-radice provata: a 7-8 clausole, una clausola «trova le FOTO» dopo «trova
    i FILE» viene ancorata a `files` invece di `images` (bias attenzione, NON gap
    vocab: foto→images funziona isolato; NON risolto da tier wise). Il principio
    di non-contaminazione nel prompt regge a ≤6 clausole, cede a 8 con un'ancora
    forte (verbo identico + oggetto-schema-simile).

    Fix deterministico via la FUNZIONE che SOSTITUISCE i sinonimi (no liste
    cablate, no LLM): `prefilter.object_hint_mapping` deriva l'oggetto dal TESTO della
    clausola. Se dà un oggetto SPECIFICO e UNIVOCO che DIVERGE dall'oggetto
    assegnato dall'intent, corregge l'intent. CONSERVATIVO (anti-falso-positivo):
    corregge SOLO quando il testo-clausola contiene un hint NON-ambiguo (un solo
    oggetto candidato dagli object hint) — mai su chunk ambigui/None. Muta
    `intent.actions` in place, PRIMA del pool. No-op su mono-azione.

    Universale: vale per ogni oggetto nel mapping (foto/immagini→images,
    mail/posta→messages, ...), non cablato a un caso."""
    try:
        actions = [a for a in (getattr(intent, "actions", None) or [])
                   if isinstance(a, dict)]
        if len(actions) < 2:
            return
        from compound_decomposer import split_query_chunks, derive_tool_name
        import naming_grammar
        names = catalog_names(catalog)
        import prefilter as _pf
        hints = _pf.object_hint_mapping()
        if not hints:
            return
        chunks = split_query_chunks(query)
        if len(chunks) != len(actions):
            return  # allineamento chunk↔action non garantito → astieniti (safe)

        def _obj_from_text(chunk: str):
            """Oggetto SPECIFICO e UNIVOCO dal testo (None se 0 o >1 candidati).
            Univoco = un solo object mapping ha un hint nel chunk."""
            cl = (chunk or "").lower()
            found = set()
            for obj, hs in hints.items():
                for h in hs:
                    # hint multi-parola: substring; singola: confine di parola.
                    if " " in h:
                        if h in cl:
                            found.add(obj); break
                    else:
                        import re as _re
                        if _re.search(r"\b" + _re.escape(h) + r"\b", cl):
                            found.add(obj); break
            return next(iter(found)) if len(found) == 1 else None

        from prefilter import (
            tokenize, detect_canonical_verbs_all, implements_intent_verb)
        changed = False
        for a, chunk in zip(actions, chunks):
            o = (a.get("object") or "").lower()
            v = (a.get("verb") or "").lower()
            # Equal counts do not make a chunk the action's own: it must name
            # the action's verb (live Fineco 38ebbe35, 4/11/2026: «data
            # valuta» opened a chunk of its own, the create action fell on it).
            if not any(implements_intent_verb(cv, v) for cv in
                       detect_canonical_verbs_all(tokenize(chunk)) or []):
                continue
            text_obj = _obj_from_text(chunk)
            # corregge SOLO se il testo dà un oggetto univoco DIVERSO (contaminazione).
            # Mai se concordano o se ambiguo/None.
            if text_obj and o and text_obj != o:
                # An object correction must stand on its own: never manufacture
                # an unroutable pair for the next pass to repair with a new verb.
                tool = derive_tool_name(v, text_obj, names)
                parsed = naming_grammar.parse_name(tool) if tool else None
                if not parsed or (parsed.obj != text_obj and text_obj != "entries"):
                    continue
                a["object"] = text_obj
                changed = True
        if changed:
            log.info("[decontaminate] oggetti-clausola corretti dal testo: %s",
                     [(a.get("verb"), a.get("object")) for a in actions])
    except Exception as ex:
        log.warning("decontaminate_clause_objects noop (best-effort): %r", ex)


def _fix_unroutable_verbs(intent, query: str, catalog: Optional[list]) -> None:
    """§7.9 v3 (verbo non-routabile, 19/6): corregge il VERBO di una clausola di
    intent.actions quando (verbo,oggetto) NON deriva alcun tool reale, MA il
    detector lessicale canonico sul testo della clausola dà un verbo che SÌ deriva
    un tool per quell'oggetto.

    Causa-radice (provata): a 7+ clausole l'LLM assegna un verbo valido-in-generale
    ma INESISTENTE per quell'oggetto (es. «apri i risultati» → (render,urls), ma
    NON c'è render_urls → la clausola si perde). Il testo «apri» → detector
    canonico = read → derive(read,urls)=get_urls (reale). Fix tool-existence-safe:
    flippa SOLO se il verbo attuale NON routa e il verbo-dal-testo SÌ. Usa le
    FUNZIONI canoniche (detect_canonical_verbs_all + derive_tool_name), zero
    sinonimi cablati. Muta l'intento PRIMA del pool, anche per una sola azione."""
    try:
        actions = [a for a in (getattr(intent, "actions", None) or [])
                   if isinstance(a, dict)]
        primary_only = not actions
        if primary_only:
            actions = [{"verb": getattr(intent, "verb", ""),
                        "object": getattr(intent, "object", "")}]
        from compound_decomposer import split_query_chunks, derive_tool_name
        from prefilter import (
            tokenize, detect_canonical_verbs_all, shared_verb_candidates)
        import naming_grammar as _ng
        names = catalog_names(catalog)
        names.discard(None)
        chunks = split_query_chunks(query)
        if len(chunks) != len(actions):
            return

        def _routes_object(verb: str, obj: str) -> bool:
            # The generic ``<verb>_entries`` carrier is not a tool for ``obj``
            # (live Fineco 38ebbe35: create urls became compute urls).
            tool = derive_tool_name(verb, obj, names)
            parsed = _ng.parse_name(tool) if tool else None
            return bool(parsed) and (parsed.obj == obj or obj == "entries")

        changed = False
        for a, chunk in zip(actions, chunks):
            v = (a.get("verb") or "").lower()
            o = (a.get("object") or "").lower()
            if not v or not o:
                continue
            # il verbo attuale routa? se sì, non toccare.
            if derive_tool_name(v, o, names):
                continue
            # quali verbi canonici dà il TESTO della clausola?
            cand = detect_canonical_verbs_all(tokenize(chunk)) or []
            for cv in cand:
                if cv != v and _routes_object(cv, o):
                    a["verb"] = cv
                    changed = True
                    break
            else:
                # «chiudi» can delete or set: the one tool that exists decides.
                shared = sorted(cv for cv in shared_verb_candidates(tokenize(chunk))
                                if _routes_object(cv, o))
                if len(shared) == 1:
                    a["verb"] = shared[0]
                    changed = True
        if changed:
            if primary_only:
                intent.verb = actions[0]["verb"]
            log.info("[fix_verbs] verbi non-routabili corretti dal testo: %s",
                     [(a.get("verb"), a.get("object")) for a in actions])
    except Exception as ex:
        log.warning("fix_unroutable_verbs noop (best-effort): %r", ex)


# ${stepN.field} ref (P2 reorder: rimappa N dopo il riordino degli step).
_STEPREF_RE = re.compile(r"(\$\{step)(\d+)")
_COLLECTION_STEPREF_RE = re.compile(
    r"(\$\{step)(\d+)(?=\.(?:entries|used|source_metadata|@count|@shown|@table|@note)(?:\.|\}))")


def _step_number(value) -> int | None:
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdecimal():
        try:
            return int(value)
        except ValueError:
            pass
    return None


def _remap_step_refs(obj, idx_map: dict, *, pattern=_STEPREF_RE):
    """Riscrive from_step(s) e ${stepN...} secondo idx_map (old→new 1-based).
    Ricorsivo su dict/list/str; ritorna NUOVE strutture (non muta l'input).
    Identita' per indici non in idx_map. §7.9 deterministico."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            number = _step_number(v) if k == "from_step" else None
            if number is not None:
                new_number = idx_map.get(number, number)
                if new_number != number:
                    v = str(new_number) if isinstance(v, str) else new_number
                out[k] = v
            elif k == "from_steps" and isinstance(v, list):
                out[k] = [idx_map.get(i, i) if type(i) is int else i for i in v]
            else:
                out[k] = _remap_step_refs(v, idx_map, pattern=pattern)
        return out
    if isinstance(obj, list):
        return [_remap_step_refs(x, idx_map, pattern=pattern) for x in obj]
    if isinstance(obj, str):
        return pattern.sub(
            lambda m: m.group(1) + str(idx_map.get(int(m.group(2)), int(m.group(2)))),
            obj)
    return obj


def insert_steps(framework: Framework, at: int, new_steps: list) -> Framework:
    """Inserisce `new_steps` in posizione `at` (0-based) RIMAPPANDO TUTTO.

    Unico modo ammesso di inserire uno step in un piano. `steps.insert()`
    diretto e' vietato (test `test_no_direct_steps_insert`): ogni guardia che
    lo faceva si costruiva la propria rimappa a mano, e ne rimappava un pezzo —
    `_route_folder_size` aggiornava `from_step` e lasciava indietro
    `${stepN.field}` e `final_message`, con la docstring che lo metteva per
    iscritto. E' la classe-bug T3 dell'audit 21/7, «il fix a piu' alto ritorno
    anti-regressione dell'intero audit».

    Rimappa, con lo STESSO `idx_map`: gli args di ogni step preesistente, il
    `final_message` e i `fillers`. Gli indici sono 1-based nei riferimenti
    (`from_step: 3`, `${step3.path}`) e 0-based nella lista: uno step che oggi
    sta in posizione `at` o dopo scala di `len(new_steps)`.

    Gli args dei nuovi step NON vengono rimappati: chi li costruisce conosce
    gia' la numerazione finale. Ritorna lo stesso framework, mutato sul posto.
    """
    steps = getattr(framework, "steps", None)
    if steps is None or not new_steps:
        return framework
    at = max(0, min(int(at), len(steps)))
    shift = len(new_steps)
    idx_map = {i: (i if i <= at else i + shift)
               for i in range(1, len(steps) + 1)}
    for s in steps:
        args = getattr(s, "args", None)
        if isinstance(args, dict):
            s.args = _remap_step_refs(args, idx_map)
    fm = getattr(framework, "final_message", None)
    if isinstance(fm, str) and fm:
        framework.final_message = _remap_step_refs(fm, idx_map)
    fillers = getattr(framework, "fillers", None)
    if isinstance(fillers, dict) and fillers:
        framework.fillers = _remap_step_refs(fillers, idx_map)
    steps[at:at] = list(new_steps)
    return framework


def _step_refs(obj, *, pattern=_STEPREF_RE) -> set[int]:
    """Positions an argument tree reads: from_step(s) and ${stepN...}."""
    if isinstance(obj, dict):
        refs: set[int] = set()
        for key, value in obj.items():
            number = _step_number(value) if key == "from_step" else None
            if number is not None:
                refs.add(number)
            elif key == "from_steps" and isinstance(value, list):
                refs.update(v for v in value if type(v) is int)
            else:
                refs |= _step_refs(value, pattern=pattern)
        return refs
    if isinstance(obj, (list, tuple)):
        return set().union(*(_step_refs(v, pattern=pattern) for v in obj)) if obj else set()
    if isinstance(obj, str):
        return {int(m.group(2)) for m in pattern.finditer(obj)}
    return set()


def _contains_stepref(obj, pos: int) -> bool:
    """True se `obj` (dict/list/str ricorsivo) contiene un ${stepN} con N==pos."""
    ref = "${step%d" % pos
    if isinstance(obj, str):
        return ref in obj
    if isinstance(obj, dict):
        return any(_contains_stepref(v, pos) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_contains_stepref(v, pos) for v in obj)
    return False


def _step_is_consumed(steps, pos: int, final_message: str = "") -> bool:
    """True se un ALTRO step consuma l'output dello step in posizione `pos`
    (1-based): via `from_step`/`from_steps` o un riferimento ${stepN.field}.
    Serve a non DROPpare un produttore-fantasma che qualcuno consuma (romperebbe
    la pipe). §7.9 deterministico."""
    if _contains_stepref(final_message or "", pos):
        return True
    for i, s in enumerate(steps, 1):
        if i == pos:
            continue
        a = getattr(s, "args", None) or {}
        if not isinstance(a, dict):
            continue
        if a.get("from_step") == pos:
            return True
        fss = a.get("from_steps")
        if isinstance(fss, (list, tuple)) and pos in fss:
            return True
        if _contains_stepref(a, pos):
            return True
    return False


def _align_foreign_producers_v3(framework, producer_objs, _PRODV, _derive,
                                names, _ng) -> bool:
    """v3 (banco caso 3, 22/6): un PRODUTTORE (read/find/get/list) e' legittimo
    solo se il suo oggetto e' un oggetto-PRODUTTORE dell'intent. Un produttore con
    oggetto preso SOLO da una clausola CONSUMER — es. `read_files` per «salvali in
    un csv» (object=files dalla clausola write) — e' un FANTASMA del proposer
    flaky. Due esiti deterministici:
      - se l'oggetto-produttore reale NON e' ancora coperto da un produttore
        legittimo → RIALLINEA (è il solo produttore col verbo giusto e oggetto
        sbagliato; bug storico read_urls_html→read_messages);
      - se TUTTI gli oggetti-produttore sono gia' coperti E lo step e' ORFANO
        (nessuno lo consuma) → DROP onesto §2.8 + rimappa from_step a valle.
    §7.9 deterministico, no LLM. Ritorna True se ha modificato il framework.

    Si considerano solo gli oggetti-produttore dell'intent."""
    steps = list(getattr(framework, "steps", None) or [])
    producer_set = set(producer_objs)
    covered = set()
    for st in steps:
        nc2 = _ng.parse_name(getattr(st, "tool", "") or "")
        if nc2 and nc2.verb in _PRODV and nc2.obj in producer_set:
            covered.add(nc2.obj)
    changed = False
    to_drop = set()
    for st in steps:
        tool = getattr(st, "tool", None)
        nc = _ng.parse_name(tool) if tool else None
        if tool in _SINGULAR_EXECUTORS or not nc or nc.verb not in _PRODV or nc.obj in producer_set \
                or _fs_equivalent(nc.obj, producer_set):
            continue  # non-produttore o oggetto-intent legittimo/equivalente
        if nc.obj == "entries":
            # `entries` e' il META-oggetto pipe in-memory (§2.2): find/read/
            # get_entries e' una lettura store/memoria LEGITTIMA che precede un
            # write/compare/filter su entries, anche quando l'intent decompone
            # solo la clausola-consumer {write,entries} (FASE 3). NON e' un
            # produttore-fantasma → mai drop/realign.
            continue
        uncovered = [o for o in producer_objs if o not in covered]
        if uncovered:
            new_tool = _derive(nc.verb, uncovered[0], names)
            if new_tool and new_tool != tool:
                st.tool = new_tool
                old_args = getattr(st, "args", None) or {}
                st.args = {k: v for k, v in old_args.items()
                           if k.startswith("_")
                           or k in ("from_step", "from", "entries")}
                covered.add(uncovered[0])
                changed = True
        else:
            pos = steps.index(st) + 1
            if not _step_is_consumed(
                    steps, pos, getattr(framework, "final_message", "") or ""):
                to_drop.add(id(st))
                changed = True
    if to_drop:
        kept = [s for s in steps if id(s) not in to_drop]
        old_pos = {id(s): i + 1 for i, s in enumerate(steps)}
        new_pos = {id(s): i + 1 for i, s in enumerate(kept)}
        idx_map = {old_pos[id(s)]: new_pos[id(s)] for s in kept}
        for s in kept:
            s.args = _remap_step_refs(getattr(s, "args", None) or {}, idx_map)
        framework.final_message = _remap_step_refs(
            getattr(framework, "final_message", "") or "", idx_map)
        framework.steps = kept
    return changed


def _conform_to_intent_order(framework: Framework, intent, query: str,
                             catalog: Optional[list]) -> Framework:
    """§7.9 v3 (GAP-C ordine, redesign): riordina gli step-executor nell'ORDINE
    di intent.actions (autoritativo, ordinato dall'extractor) e rimappa from_step
    + ${stepN.field}. Risolve l'ordine sbagliato quando proposer/enforce emette/
    appende step in sequenza diversa dalla query — es. FASE 3: enforce appende
    send_messages_github DOPO write_entries → reorder a find→send→write.

    Robusto agli helper trasformativi (filter/sort/describe/...): NON partecipano
    al match con le action (sono SOFT) e seguono il loro producer (rank = quello
    dello step HARD precedente). Riferimenti e contenitori precedono i consumer;
    fra passi indipendenti decide il rank. Un ciclo conserva il piano originale.
    No-op su mono-azione o piano gia' in ordine. final_answer resta in coda."""
    try:
        actions = [a for a in (getattr(intent, "actions", None) or [])
                   if isinstance(a, dict)]
        if len(actions) < 2:
            return framework
        steps = list(getattr(framework, "steps", None) or [])
        execs = [s for s in steps if (s.tool or "") != "final_answer"]
        finals = [s for s in steps if (s.tool or "") == "final_answer"]
        if len(execs) < 2:
            return framework
        import naming_grammar as _ng
        try:
            from compound_decomposer import (PRODUCER_VERBS as _PROD,
                                             TRANSFORM_VERBS as _SOFT)
        except Exception:
            _PROD = {"find", "read", "get", "list"}
            _SOFT = {"filter", "sort", "group", "classify", "describe",
                     "render", "compute", "compare"}
        # Rank = POSIZIONE in intent.actions (ordine autoritativo). Robusto ai
        # DUPLICATI (bug a8d3, fwd=1): il vecchio Pass-1 «ogni step pesca la prima
        # action libera» esauriva le action coi duplicati same-object (compute×2,
        # write×2) → gli step extra floatavano con rank sbagliati → sort fuori
        # posto. Nuovo design a 2 passate:
        #  Pass-A: ogni step HARD prende il rank dell'action col MEDESIMO oggetto
        #          NON ancora consumata, in ordine intent (consumo stabile). Un
        #          duplicato (oggetto gia' esaurito) NON consuma: resta senza rank.
        #  Pass-B: gli step senza rank (duplicati, SOFT, extra) EREDITANO il rank
        #          dello step HARD PRECEDENTE + epsilon crescente → restano
        #          ADIACENTI al loro gruppo, non floatano. SOFT idem.
        # match: PRODUCER step ↔ action stesso-oggetto (producer o transform);
        #        MUTATOR step ↔ action stesso-verbo. (invariato, ma per-oggetto.)
        remaining = list(enumerate(actions))
        hard_rank: dict = {}
        for st in execs:
            nc = _ng.parse_name(st.tool or "")
            sv = (nc.verb if nc else "") or ""
            so = (nc.obj if nc else "") or ""
            if sv in _SOFT:
                continue
            best_j = None
            for j, (ai, a) in enumerate(remaining):
                av = (a.get("verb") or "").lower()
                ao = (a.get("object") or "").lower()
                if sv in _PROD:
                    ok = bool(so and so == ao and (av in _PROD or av in _SOFT))
                else:
                    ok = bool(sv and sv == av)
                if ok:
                    best_j = j
                    break
            if best_j is None:
                continue  # duplicato/non-mappabile → erediterà in Pass-B
            ai, _a = remaining.pop(best_j)
            hard_rank[id(st)] = ai
        # Pass-B: rank finale. Gli step senza match ereditano il rank dell'ULTIMO
        # step HARD rankato (adiacenza) con epsilon crescente per stabilita'; gli
        # step in testa prima di ogni HARD ereditano il rank del PRIMO HARD - 1
        # (restano davanti al loro gruppo, ma il sort poi li mette in ordine).
        ranks: dict = {}
        last = None
        eps = 0.0
        for st in execs:
            if id(st) in hard_rank:
                last = float(hard_rank[id(st)])
                eps = 0.0
                ranks[id(st)] = last
            else:
                eps += 0.001
                ranks[id(st)] = (last if last is not None else -1.0) + eps
        order_pairs = sorted(enumerate(execs),
                             key=lambda kv: (ranks[id(kv[1])], kv[0]))
        def references(value):
            if isinstance(value, dict):
                return ({value["from_step"]} if type(value.get("from_step")) is int else set()) | set().union(
                    *(references(v) for v in value.values()))
            if isinstance(value, list):
                return set().union(*(references(v) for v in value))
            return {int(m.group(2)) for m in _STEPREF_RE.finditer(value)} if isinstance(value, str) else set()
        positions = {id(st): i + 1 for i, st in enumerate(steps)}
        by_pos = {positions[id(st)]: i for i, st in enumerate(execs)}
        dependencies = {i: {by_pos[r] for r in references(st.args) if r in by_pos}
                        for i, st in enumerate(execs)}
        by_name = {ex.name: ex for ex in (catalog or [])}
        for i, st in enumerate(execs):
            nc = _ng.parse_name(st.tool or "")
            props = getattr(by_name.get(st.tool), "args_schema", {}).get("properties", {})
            if (nc and nc.verb == "create" and nc.obj == "dirs"
                    and set(props) & set(st.args) & {"paths", "path_template"}):
                # A container keeps precedence over every subsequent proposer step.
                for j in range(i + 1, len(execs)):
                    dependencies[j].add(i)
        pending, sorted_execs = set(dependencies), []
        while pending:
            ready = next((i for i, _ in order_pairs
                          if i in pending and not dependencies[i] & pending), None)
            if ready is None:
                return framework  # invalid cycle: leave the existing path intact
            pending.remove(ready)
            sorted_execs.append(execs[ready])
        if sorted_execs == execs:
            return framework  # gia' in ordine
        new_list = sorted_execs + finals
        old_pos = {id(s): i + 1 for i, s in enumerate(steps)}
        new_pos = {id(s): i + 1 for i, s in enumerate(new_list)}
        idx_map = {old_pos[id(s)]: new_pos[id(s)] for s in steps}
        # Rimappa su COPIE; valida forward-ref; commit solo se valido.
        remapped = [(s, _remap_step_refs(s.args, idx_map)) for s in new_list]
        for i, (s, ra) in enumerate(remapped):
            fs = ra.get("from_step") if isinstance(ra, dict) else None
            if isinstance(fs, int) and fs > i + 1:
                return framework  # consumer prima del producer → abort
        for s, ra in remapped:
            s.args = ra
        framework.final_message = _remap_step_refs(
            getattr(framework, "final_message", "") or "", idx_map)
        framework.steps = new_list
        log.info("[conform_order] step riordinati su intent.actions: %s",
                 [s.tool for s in new_list])
        return framework
    except Exception as ex:
        log.warning("conform_to_intent_order noop (best-effort): %r", ex)
        return framework


def _enforce_missing_objects(framework: Framework, intent, query: str,
                             catalog: Optional[list]) -> Framework:
    """§7.9 v3 (drop multi-dominio): per ogni clausola PRODUCER (find/read/get/
    list, object) di intent.actions, garantisce un PRODUTTORE di quell'object nel
    piano.

    LAYERING produttore-mancante (CP3, S2 ADR 0177 — NON ridondanza):
      1. `_enforce_missing_clauses` (VERB-level): copre i verbi RICHIESTI
         scoperti; usa `_align_foreign_producers_v3` come HELPER INTERNO per
         allineare un produttore estraneo già presente prima di appendere.
      2. `_enforce_missing_objects` (OBJECT-level, QUESTO): copre i drop
         PER-OGGETTO che il verb-level non vede.
    Complementari per costruzione (test `test_two_enforce_guards_compose_
    no_double_producer`): ogni oggetto ottiene ESATTAMENTE un produttore.

    Il guard verb-level NON vede i drop per-object: con N domini che condividono
    il verbo `find`, un `find_images` droppato resta nascosto (`find` risulta
    coperto da un altro dominio) → produttore-dominio perso silenziosamente
    (causa-radice del limite #domini).

    Appende i produttori-object MANCANTI come step INDIPENDENTI (no from_step:
    sono ricerche distinte, non pipe). `_conform_to_intent_order` li riordina poi
    nella posizione di intent.actions. intent.actions e' COMPLETO anche a 6-7
    domini (verificato) → il segnale e' affidabile. No-op su mono-azione."""
    try:
        actions = [a for a in (getattr(intent, "actions", None) or [])
                   if isinstance(a, dict)]
        if len(actions) < 2:
            return framework
        from compound_decomposer import (derive_tool_name, PRODUCER_VERBS,
                                         TRANSFORM_VERBS)
        import naming_grammar as _ng
        names = catalog_names(catalog)
        names.discard(None)
        steps = list(getattr(framework, "steps", None) or [])
        produced = set()
        cat_by_name = {
            (entry.get("name") if isinstance(entry, dict)
             else getattr(entry, "name", None)): entry
            for entry in (catalog or [])
        }
        for s in steps:
            nc = _ng.parse_name(s.tool or "")
            if nc and nc.verb in PRODUCER_VERBS and nc.obj:
                produced.add(nc.obj)
            # A generic filesystem producer can expose a more specific
            # canonical object through manifest-typed file globs.  Example:
            # find_files_hash(patterns=[*.jpg, ...]) already produces images;
            # appending find_images_indices would be a second, unrelated
            # search.  The projection is entirely schema+registry driven.
            entry = cat_by_name.get(s.tool)
            schema = ((entry.get("args_schema") if isinstance(entry, dict)
                       else getattr(entry, "args_schema", None))
                      if entry else None)
            props = (schema.get("properties") or {}) \
                if isinstance(schema, dict) else {}
            for arg_name, arg_spec in props.items():
                if (not isinstance(arg_spec, dict)
                        or arg_spec.get("semantic_type") != "file_globs"):
                    continue
                raw_globs = (s.args or {}).get(arg_name)
                if isinstance(raw_globs, str):
                    raw_globs = [part.strip() for part in
                                 re.split(r"[,|]", raw_globs) if part.strip()]
                if not isinstance(raw_globs, list):
                    continue
                from file_kinds import (canonical_objects_for_kinds,
                                        kinds_for_globs)
                produced.update(canonical_objects_for_kinds(
                    kinds_for_globs(raw_globs)))
        # Oggetti che RICHIEDONO un producer: clausole PRODUCER (col loro verbo) +
        # TRANSFORM (filter/sort/group/classify su O → §2.2 «TRANSFORMER RICHIEDE
        # PRODUCER»: produci O prima). Senza, un intent come «trova le spese sopra
        # 100» → (filter,entries) lascia entries senza produttore → drop. Dedup
        # per object, ordine intent.
        need = []
        seen_need = set()
        for a in actions:
            v = (a.get("verb") or "").lower()
            o = (a.get("object") or "").lower()
            if not o or o in seen_need:
                continue
            if v in PRODUCER_VERBS:
                need.append((v, o)); seen_need.add(o)
            elif v in TRANSFORM_VERBS and o != "entries":
                # `entries` e' il carrier in-memory universale dei transformer,
                # non uno store esterno. Un extract/sort/filter su entries
                # consuma il produttore di dominio gia' presente; sintetizzare
                # `find_entries` richiederebbe uno `store` inesistente e tronca
                # la pipeline (turn live 845a773f). Gli intent che chiedono
                # davvero find/read entries restano coperti dal ramo PRODUCER.
                need.append(("find", o)); seen_need.add(o)
        new_steps: list = []
        added = set()
        for v, o in need:
            if o in produced or o in added:
                continue
            if _fs_equivalent(o, produced):
                # files↔dirs (§2.2 filesystem-siblings): list_dirs nel piano
                # COPRE l'oggetto-produttore `files` — senza, qui si appendeva
                # un find_files SPURIO dopo il piano corretto (hit id=246).
                continue
            affinity_selected = _strong_affinity_candidate(
                query, catalog, v, o)
            tool = (_entry_name(affinity_selected[0])
                    if affinity_selected else
                    derive_tool_name(v, o, names, query=query))
            if not tool:   # fallback: qualunque producer dell'object
                for pv in ("find", "read", "get", "list"):
                    if pv == v:
                        continue
                    tool = derive_tool_name(pv, o, names, query=query)
                    if tool:
                        break
            if not tool:
                continue
            args = (_candidate_args(affinity_selected[0], {}, framework,
                                    query, affinity_selected[1])
                    if affinity_selected else {})
            new_steps.append(StepSpec(tool=tool, args=args))
            added.add(o)
        if not new_steps:
            return framework
        out = [s for s in steps if (s.tool or "") != "final_answer"]
        out.extend(new_steps)
        finals = [s for s in steps if (s.tool or "") == "final_answer"]
        out.extend(finals or [])
        framework.steps = out
        log.info("[enforce_objects] aggiunti produttori-object mancanti: %s",
                 [s.tool for s in new_steps])
        return framework
    except Exception as ex:
        log.warning("enforce_missing_objects noop (best-effort): %r", ex)
        return framework


# ── Cap di conteggio allucinato dal proposer (§2.1: "cap superiore = parametro
# ESPLICITO") ────────────────────────────────────────────────────────────────
# L'LLM proposer tende a iniettare un cap piccolo ("top 10") anche quando l'utente
# NON ha indicato una quantità: «riassumi i file .md» vuole TUTTI i file, non i
# primi 10. Senza una quantità nella clausola quel cap è rumore → va tolto, così
# l'executor applica il suo default (deliberato, di norma più generoso). Generale
# su ogni executor con cap, deterministico (§7.9). Bug live turn 4648c5c3.
_COUNT_CAP_ARGS = frozenset({"top_k", "max_results", "max_total", "top", "limit"})

def _clause_requests_count(text: str) -> bool:
    """True se la clausola esprime una QUANTITÀ di risultati (numero in un frame
    di conteggio: «primi 10», «10 file», «top 5», numeri-parola inclusi). Esclude
    le finestre temporali («ultimi 7 giorni»). Deterministico, no LLM."""
    if not text:
        return False
    from detection_lexicon_seed_routing import matches
    return matches("routing.quantity.frame", text)


def _demote_overtight_caps(args: dict, schema: dict, clause: str) -> None:
    """Toglie da `args` un cap di conteggio messo dal proposer quando (a) la
    clausola NON chiede una quantità e (b) il default dell'executor è PIÙ
    inclusivo (intero maggiore, o 0=illimitato). Così senza una quantità esplicita
    dell'utente il planner non può rendere il risultato meno inclusivo del default
    deliberato dell'executor (§2.1/§2.7). Muta `args` sul posto. No-op se la
    clausola chiede una quantità o il default non è un intero dichiarato."""
    if not isinstance(args, dict) or not isinstance(schema, dict):
        return
    if _clause_requests_count(clause or ""):
        return
    props = schema.get("properties") if isinstance(
        schema.get("properties"), dict) else schema
    for name in _COUNT_CAP_ARGS:
        if name not in args:
            continue
        val = args.get(name)
        # 0/negativo = già illimitato/assente; bool non è un cap numerico.
        if not isinstance(val, int) or isinstance(val, bool) or val <= 0:
            continue
        default = (props.get(name) or {}).get("default") \
            if isinstance(props.get(name), dict) else None
        more_inclusive = default == 0 or (
            isinstance(default, int) and not isinstance(default, bool)
            and default > val)
        if more_inclusive:
            del args[name]


def _promote_count_cap(args: dict, schema: dict, clause: str) -> None:
    """Gemello di `_demote_overtight_caps` (E.2, 6/7): se la clausola CHIEDE
    una quantità N («3 foto», «primi 5») e lo step ha un arg-cap DICHIARATO
    ma il proposer NON l'ha valorizzato (assente) o l'ha messo più largo di N,
    inietta N. Così «mostrami 3 foto» produce davvero 3, non il default.
    Muta `args` sul posto. No-op se la clausola non chiede quantità, se il
    numero è una finestra temporale (escluso da _clause_requests_count), o se
    lo schema non dichiara un arg-cap. Deterministico §7.9."""
    if not isinstance(args, dict) or not isinstance(schema, dict):
        return
    if not _clause_requests_count(clause or ""):
        return
    try:
        from args_extractor import _extract_count
        n = _extract_count(clause or "")
    except Exception:
        n = None
    if not isinstance(n, int) or n <= 0:
        return
    props = schema.get("properties") if isinstance(
        schema.get("properties"), dict) else schema
    # inietta SOLO su un arg-cap DICHIARATO dallo schema (mai inventare args).
    declared = [nm for nm in _COUNT_CAP_ARGS
                if isinstance(props.get(nm), dict)]
    if not declared:
        return
    # preferenza deterministica stabile fra i dichiarati.
    for nm in ("max_results", "max_total", "top_k", "top", "limit"):
        if nm not in declared:
            continue
        cur = args.get(nm)
        if not isinstance(cur, int) or isinstance(cur, bool) or cur <= 0 or cur > n:
            args[nm] = n
        return


def _quantity_value(word: str) -> int | None:
    import detection_lexicon as dl

    word = word.casefold()
    if word.isdecimal():
        return int(word)
    for value, forms in dl.mapping("parser.time.number").items():
        if word in forms:
            return int(value)
    return None


def _separate_source_count(clause: str) -> int | None:
    """Resolve a count in a clause already matched to the ranking input."""
    import detection_lexicon as dl
    from args_extractor import _file_filter_prose
    from ordering_clause import _phrase_alt

    text = _file_filter_prose(clause)
    if not _clause_requests_count(text):
        # A registered file kind can intervene between the number and noun.
        nouns = _phrase_alt(dl.native_ready_forms(
            "args.file_noun", require_manual=True, include_reviewed_baselines=True))
        kinds = _phrase_alt(form for forms in dl.mapping("files.kind").values()
                            for form in forms)
        if not (nouns and kinds):
            return None
        text = re.sub(rf"(?<!\w)(?:{kinds})\s+(?=(?:{nouns})(?!\w))", "", text,
                      flags=re.IGNORECASE)
    match = dl.search("routing.quantity.frame", text)
    if not match:
        return None
    for token in match.group().split():
        if count := _quantity_value(token):
            return count
    return None


def _age_rank_count(clause: str) -> int | None:
    """Read the number directly attached to a registered comparative age."""
    import detection_lexicon as dl
    from args_extractor import _file_filter_prose

    text = _file_filter_prose(clause)
    for role in ("newest", "oldest"):
        for start, stop in dl.phrase_spans(f"parser.grounding.{role}", text):
            match = re.search(r"(?<![\w/.-])(\w+)\s+$", text[:start])
            if not match or not (count := _quantity_value(match[1])):
                continue
            tail = text[stop:]
            if not re.search(r"\w", tail) or _separate_source_count(f"{match[1]}{tail}") == count:
                return count
    return None


def _complete_ranked_inputs(framework: Framework, catalog: dict, step_chunk: dict,
                            query: str = "") -> None:
    """Use the declared complete input of an ordering step with a result cap."""
    from collections import Counter

    from args_extractor import _file_filter_prose
    from compound_decomposer import _raw_query_chunks
    from ordering_clause import detect as detect_order

    parts = _raw_query_chunks(_file_filter_prose(query)) if query else []
    steps = framework.steps
    inputs = [_step_refs(step.args) for step in steps]
    consumer_count = Counter(ref for refs in inputs for ref in refs)
    consumer_count.update(_step_refs(framework.final_message))
    for position, step in enumerate(steps, 1):
        schema = _entry_schema(catalog.get(step.tool))
        props = schema.get("properties") or {}
        args = step.args or {}
        if not ("by" in props and "top" in props
                and (schema.get("record_schema") or {}).get("preserves_input")
                and args.get("by")):
            continue
        top = args.get("top")
        rank_cap = top if type(top) is int and top > 0 else None
        child = position
        while type(source := (steps[child - 1].args or {}).get("from_step")) is int:
            # Widening a shared input would change the scope of its other users.
            if not (0 < source < child and inputs[child - 1] == {source}
                    and consumer_count[source] == 1):
                break
            producer = steps[source - 1]
            source_schema = _entry_schema(catalog.get(producer.tool))
            caps = {name: spec["complete_value"]
                    for name, spec in (source_schema.get("properties") or {}).items()
                    if isinstance(spec, dict)
                    and spec.get("pipeline_role") == "presentation_limit"
                    and "complete_value" in spec}
            if caps:
                clause = step_chunk.get(source - 1)
                order_clause = step_chunk.get(position - 1)
                # The normal split can merge a selection with no recognized verb.
                if len(parts) == 2 and (_age_rank_count(parts[1]) or detect_order(parts[1])):
                    clause, order_clause = parts
                count = _separate_source_count(clause) if clause and clause != order_clause else None
                if order_clause:
                    explicit_rank = _age_rank_count(order_clause) or _separate_source_count(order_clause)
                    if explicit_rank:
                        rank_cap = explicit_rank
                    elif count and (detect_order(order_clause) or {}).get("mode") == "sort":
                        # Repeating the source quantity can refer to its rows, without a new cap.
                        rank_cap = None
                        args.pop("top", None)
                elif not rank_cap and query:
                    rank_cap = _age_rank_count(query)
                if rank_cap and rank_cap != top:
                    args["top"] = rank_cap
                if count and count != rank_cap:
                    producer.args = {**(producer.args or {}), **dict.fromkeys(caps, count)}
                elif rank_cap:
                    producer.args = {**(producer.args or {}), **caps}
                break
            source_props = source_schema.get("properties") or {}
            if (not (source_schema.get("record_schema") or {}).get("preserves_input")
                    or _COUNT_CAP_ARGS.intersection(source_props)):
                break
            child = source


def _applicable_clause_args(extracted: dict, schema: dict, args: dict) -> dict:
    from from_step_projection import _context_requirement_applies
    properties = schema.get("properties") or {}
    return {name: value for name, value in extracted.items()
            if _context_requirement_applies(
                properties.get(name, {}).get("input_when", True), args, properties)}


def _fill_clause_args(framework: Framework, intent, query: str,
                      catalog: Optional[list]) -> Framework:
    """§7.9 v3 (fase ARGS): riempie gli args DEDUCIBILI di ogni step dal testo
    della SUA clausola (non dalla query intera). Una query multi-clausola ha piu'
    date/path/destinatari: l'estrazione full-query lega il valore SBAGLIATO allo
    step (es. time_window di «ieri» applicato allo step di «oggi»). Qui ogni step
    viene mappato alla sua clausola (split deterministico, ordine) e
    `args_extractor.regex_extract` estrae SOLO da quel chunk, riempiendo i campi
    DICHIARATI dallo schema e ANCORA assenti (mai sovrascrive cio' che il
    proposer ha gia' messo). Deterministico, no LLM. No-op su mono-azione.

    Lo store-name di una clausola entries si deriva dal chunk (sost. dopo
    «spese/archivio/store …»): generale, non un mapping cablato."""
    try:
        from compound_decomposer import (split_query_chunks,
                                         detect_chunk_action)
        import args_extractor as _ax
        import naming_grammar as _ng
        steps = [s for s in (getattr(framework, "steps", None) or [])
                 if (s.tool or "") != "final_answer"]
        if not steps:
            return framework
        cat_by_name = {_entry_name(e): e for e in (catalog or [])}
        # Mono-step: nessuna ambiguità di clausola → estrai dalla query INTERA
        # i campi deducibili e ANCORA assenti (il proposer LLM spesso omette il
        # `pattern` o mette '*'). Es. «quanti file python» → pattern=*.py +
        # count_only. Deterministico, riempie solo i buchi (§7.3, generale).
        if len(steps) == 1:
            st = steps[0]
            e = cat_by_name.get(st.tool)
            schema = getattr(e, "args_schema", None) if e else None
            if isinstance(schema, dict):
                try:
                    extracted = _ax.regex_extract(query, schema)
                except Exception:
                    extracted = {}
                if extracted:
                    cur = dict(st.args or {})
                    for k, v in _applicable_clause_args(extracted, schema, st.args or {}).items():
                        # riempi i buchi E corregge il glob-universale del
                        # proposer: un `pattern='*'` non porta informazione,
                        # l'estrattore conosce il tipo-file richiesto.
                        if (k not in cur or cur[k] in (None, "", [], {})
                                or (k in ("pattern", "patterns", "glob")
                                    and cur.get(k) in ("*", "*.*"))):
                            cur[k] = v
                    st.args = cur
                # Cap allucinato: la query mono-clausola è la clausola intera.
                if isinstance(st.args, dict):
                    _demote_overtight_caps(st.args, schema, query)
                    _promote_count_cap(st.args, schema, query)
            return framework
        chunks = split_query_chunks(query)
        if len(chunks) < 2:
            # Una sola clausola ma PIÙ step (es. find→read→describe da una
            # richiesta unica «riassumi i file .md»): nessun chunk da mappare,
            # ma il cap allucinato del produttore va tolto comunque — la
            # clausola è la query intera. Senza questo, il caso del bug
            # (mono-clausola, multi-step) sfuggiva a entrambi i rami.
            capped_downstream: set[int] = set()
            for position in range(len(steps), 0, -1):
                st = steps[position - 1]
                schema = _entry_schema(cat_by_name.get(st.tool))
                props = schema.get("properties") or schema
                _demote_overtight_caps(st.args, schema, query)
                if _COUNT_CAP_ARGS.intersection(props):
                    if position not in capped_downstream:
                        _promote_count_cap(st.args, schema, query)
                    capped_downstream.add(position)
                if position in capped_downstream:
                    capped_downstream.update(_step_refs(st.args))
            _complete_ranked_inputs(framework, cat_by_name, {}, query)
            return framework
        # Allinea step↔chunk per OGGETTO (il reorder + gli helper SOFT + le
        # clausole multi-chunk scompaginano l'ordine → lo zip posizionale legava
        # il chunk SBAGLIATO). L'oggetto del chunk si deduce, in ordine di
        # priorita': (1) intent.actions — la decomposizione LLM e' ORDINATA e
        # allineata ai chunk per costruzione, e mappa i termini naturali
        # (foto→images, impegni→events) che il detector lessicale non copre;
        # (2) detect_chunk_action lessicale come fallback. Cosi' ogni step trova
        # il chunk col suo oggetto, consumato una volta in ordine.
        actions = [a for a in (getattr(intent, "actions", None) or [])
                   if isinstance(a, dict)]
        chunk_obj = []
        for i, ch in enumerate(chunks):
            o = None
            if i < len(actions):
                o = (actions[i].get("object") or "").lower() or None
            if not o:
                try:
                    act = detect_chunk_action(ch)
                    o = act[1] if act else None
                except Exception:
                    o = None
            chunk_obj.append((ch, o))
        used = [False] * len(chunks)
        # PASS 1 (prioritario): ogni step→chunk per OGGETTO ESATTO. Cosi' il
        # match semantico non viene rubato dal fallback posizionale di uno step
        # precedente (bug: un helper o un duplicato consumava il chunk «foto»
        # prima che find_images lo reclamasse). PASS 2: fallback posizionale solo
        # sugli step ancora senza chunk, sui chunk ancora liberi.
        step_chunk: dict = {}
        for pos, st in enumerate(steps):
            nc = _ng.parse_name(st.tool or "")
            so = (nc.obj if nc else None)
            if not so:
                continue
            for i, (ch, co) in enumerate(chunk_obj):
                # match esatto O equivalenza filesystem files↔dirs (§2.2):
                # list_dirs (obj=dirs) reclama il chunk «elenca i file della
                # cartella C:\…» (obj=files) — senza, il chunk col PATH andava
                # allo step create (stesso obj files) che se lo prendeva come
                # OUTPUT path (turn a9ec3b06).
                if not used[i] and co and (co == so
                                           or _fs_equivalent(so, [co])):
                    used[i] = True
                    step_chunk[pos] = ch
                    break
        for pos, st in enumerate(steps):
            if pos in step_chunk:
                continue
            if pos < len(chunks) and not used[pos]:
                used[pos] = True
                step_chunk[pos] = chunks[pos]

        for pos, st in enumerate(steps):
            e = cat_by_name.get(st.tool)
            schema = getattr(e, "args_schema", None) if e else None
            if not isinstance(schema, dict):
                continue
            chunk = step_chunk.get(pos)
            if not chunk:
                continue
            # Cap allucinato per-clausola: usa il chunk dello step (non la query
            # intera: un numero di un'ALTRA clausola non deve salvare questo cap).
            if isinstance(st.args, dict):
                _demote_overtight_caps(st.args, schema, chunk)
                _promote_count_cap(st.args, schema, chunk)
            try:
                extracted = _ax.regex_extract(chunk, schema)
            except Exception:
                extracted = {}
            props = (schema.get("properties") or {})
            # store-name per clausole entries (dichiara 'store') dal chunk.
            if "store" in props and "store" not in (st.args or {}):
                from detection_lexicon_seed_routing import capture_store_target
                store_target = capture_store_target(chunk)
                if store_target is not None:
                    extracted.setdefault("store", store_target)
            if not extracted:
                continue
            # SINK (create/write): mai auto-riempire un path — sarebbe l'OUTPUT
            # path, e un path nella query è quasi sempre l'INPUT del produttore
            # (turn a9ec3b06: create.path=C:\Windows\… → file-mostro senza
            # estensione). L'output resta al default deliberato dell'executor
            # (§10.3 workspace) o alla scelta esplicita già nel piano.
            nc_w = _ng.parse_name(st.tool or "")
            if nc_w and nc_w.verb in ("create", "write"):
                for _pk in ("path", "base_path", "paths"):
                    extracted.pop(_pk, None)
            if not extracted:
                continue
            cur = dict(st.args or {})
            for k, v in _applicable_clause_args(extracted, schema, st.args or {}).items():
                if k not in cur or cur[k] in (None, "", [], {}):
                    cur[k] = v
            st.args = cur
        _complete_ranked_inputs(framework, cat_by_name, step_chunk)
        return framework
    except Exception as ex:
        log.warning("fill_clause_args noop (best-effort): %r", ex)
        return framework


# ── Store field-ref resolver (v3, 20/6/2026) ───────────────────────────────
# Tool che LEGGONO da uno store generico NOMINATO: producono entries con le
# COLONNE dello store (find/read/get_entries).
_STORE_READ_TOOLS = frozenset({"find_entries", "read_entries", "get_entries"})
# Tool che passano le entries oltre senza cambiarne lo SCHEMA-colonne: il campo
# di provenienza store resta valido a valle (filter/sort/group/...).
_STORE_PASSTHROUGH_PREFIXES = ("filter_", "sort_", "group_", "classify_",
                               "compare_", "compute_")
# Colonna «testo della risposta» per un body/commento per-entry lasciato
# LETTERALE dal proposer (semantica: il corpo di un commento per-issue È la
# risposta accettata). Priorità: la risposta ACCETTATA prima della bozza.
_REPLY_COL_PRIORITY = ("accepted_reply", "reply", "answer", "body", "message",
                       "comment", "content", "text", "draft_reply")
_BODY_TEMPLATE_KEYS = frozenset({"body_template", "message_template",
                                 "comment_template", "text_template"})
_FIELD_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def _registered_store_schema(store_name):
    """(columns dict, primary_key tuple) per uno store REGISTRATO, o (None,None).
    No-op se non registrato (nome sbagliato/assente): il resolver non tocca la
    pipeline. Universale: legge il registry, nessun nome cablato."""
    try:
        import store as _store
        if not store_name or not _store.is_registered(store_name):
            return None, None
        sch = _store.get_store(store_name).schema
        return dict(sch.columns), tuple(sch.primary_key or ())
    except Exception:  # noqa: BLE001 — best-effort
        return None, None


def _trace_source_store(steps_1based: dict, start_1based) -> Optional[str]:
    """Risale la catena from_step da `start` fino a un produttore store-read;
    ritorna il nome dello store (o None). Attraversa i pass-through che NON
    cambiano lo schema-colonne (filter/sort/group/...)."""
    cur = start_1based
    seen: set = set()
    while isinstance(cur, int) and cur not in seen and cur in steps_1based:
        seen.add(cur)
        st = steps_1based[cur]
        tool = st.tool or ""
        if tool in _STORE_READ_TOOLS:
            return (st.args or {}).get("store")
        if tool.startswith(_STORE_PASSTHROUGH_PREFIXES):
            cur = (st.args or {}).get("from_step")
            continue
        break
    return None


def _alias_field_to_col(field: str, cols_lower: dict) -> Optional[str]:
    """Mappa un riferimento di campo alla colonna REALE, o None. Match: esatto
    (case-insensitive); colonna UNICA che termina in `_<field>` (number→
    issue_number). Niente match ambiguo/assente (no falsi accoppiamenti)."""
    f = (field or "").lower()
    if not f:
        return None
    if f in cols_lower:
        return cols_lower[f]
    suf = [orig for low, orig in cols_lower.items() if low.endswith("_" + f)]
    return suf[0] if len(suf) == 1 else None


def _reply_column(cols_lower: dict) -> Optional[str]:
    for name in _REPLY_COL_PRIORITY:
        if name in cols_lower:
            return cols_lower[name]
    for low, orig in cols_lower.items():
        if "reply" in low or "answer" in low:
            return orig
    return None


def _resolve_store_field_refs(framework: Framework) -> Framework:
    """§7.9 v3 (fase ARGS, 20/6): ricuce i riferimenti-campo degli step a VALLE
    di un produttore store-read contro lo SCHEMA REALE dello store (registry).
    Il proposer NON vede lo schema dello store → indovina nomi-campo ({number}
    vs colonna issue_number), lascia corpi LETTERALI (vs {accepted_reply}) e mette
    ${FILLER:repo} su colonne che le entries GIÀ portano. Deterministico, no LLM,
    no-op se nessun produttore store-read REGISTRATO a monte. Ripara:
      - `<arg>_template`: rimappa i placeholder {P} a colonne reali via alias
        UNIVOCO; un body/commento per-entry LETTERALE → {colonna-risposta}.
      - scalari il cui NOME è una colonna e il VALORE è ${FILLER:..} (il proposer
        non sapeva il valore) → rimossi: l'executor vettoriale li riempie
        per-entry dal campo omonimo dell'entry (es. repo=brunialti/metnos).
      - `key` di write_entries verso uno store registrato → primary_key dello
        store (la chiave d'upsert È la PK; una key inventata su colonna NON
        indicizzata romperebbe ON CONFLICT).
    Universale: vale per OGNI store registrato, nessun nome cablato."""
    try:
        all_steps = list(getattr(framework, "steps", None) or [])
        steps_1based = {i + 1: s for i, s in enumerate(all_steps)}
        for st in all_steps:
            tool = st.tool or ""
            if tool == "final_answer":
                continue
            args = dict(st.args or {})
            changed = False
            # (W) write_entries verso store registrato: key = primary_key.
            if tool == "write_entries":
                cols_w, pk_w = _registered_store_schema(args.get("store"))
                if cols_w and pk_w and args.get("key") != list(pk_w):
                    args["key"] = list(pk_w)
                    changed = True
            # Riferimenti-campo verso le ENTRIES consumate (from_step → store).
            fs = args.get("from_step")
            cols = None
            if isinstance(fs, int):
                cols, _pk = _registered_store_schema(
                    _trace_source_store(steps_1based, fs))
            if cols:
                cols_lower = {c.lower(): c for c in cols}
                for k in list(args.keys()):
                    v = args[k]
                    # (T) *_template: alias dei placeholder + corpo per-entry.
                    if isinstance(k, str) and k.endswith("_template") \
                            and isinstance(v, str):
                        nv = v
                        for p in _FIELD_PLACEHOLDER_RE.findall(v):
                            if p.lower() in cols_lower:
                                continue
                            col = _alias_field_to_col(p, cols_lower)
                            if col:
                                nv = re.sub(r"\{" + re.escape(p) + r"\}",
                                            "{" + col + "}", nv)
                        # body/commento per-entry che NON pesca da ALCUNA colonna
                        # reale (corpo letterale, o placeholder fantasma come
                        # {body}) → colonna-risposta: un corpo fisso/segnaposto
                        # verrebbe postato così com'è (LLM incostante sul body).
                        if k in _BODY_TEMPLATE_KEYS and not any(
                                p.lower() in cols_lower
                                for p in _FIELD_PLACEHOLDER_RE.findall(nv)):
                            rc = _reply_column(cols_lower)
                            if rc:
                                nv = "{" + rc + "}"
                        if nv != v:
                            args[k] = nv
                            changed = True
                        continue
                    # (S) scalare = colonna con ${FILLER:..} non risolto → drop:
                    # l'executor lo riempie per-entry dal campo omonimo.
                    if isinstance(k, str) and k.lower() in cols_lower \
                            and isinstance(v, str) and "${FILLER:" in v:
                        del args[k]
                        changed = True
            if changed:
                st.args = args
        return framework
    except Exception as ex:  # noqa: BLE001 — best-effort, non blocca il turno
        log.warning("resolve_store_field_refs noop (best-effort): %r", ex)
        return framework


def _route_mail_delete_to_trash(framework: Framework,
                                catalog: Optional[list]) -> Framework:
    """§5 deterministico (bug live 7c4390f1, 23/6): in Metnos NON esiste
    `delete_messages` — cancellare mail = `move_messages(dst_folder="Trash")`.
    Il proposer, vedendo {delete,messages} e nessun `delete_messages`, ripiega
    su `delete_entries(store="messages")` (store inesistente → fallisce: «store
    messages non registrato»). Qui riscriviamo quel passo a
    `move_messages(dst_folder="Trash")`, propagando `from_step` e `account` dal
    produttore mail. Tool-existence-safe: solo se `move_messages` nel catalogo.
    §7.9 deterministico, no LLM. Idempotente: un `move_messages` non rimatcha.
    Gira DOPO `_enforce_missing_clauses` (che ha gia' visto il delete_entries
    come clausola-delete soddisfatta → non la ri-aggiunge)."""
    try:
        names = catalog_names(catalog)
        if "move_messages" not in names:
            return framework

        def _is_mail_producer(t):
            return (isinstance(t, str) and t.endswith("_messages")
                    and t not in ("move_messages", "send_messages", "set_messages"))

        steps = framework.steps
        for i, s in enumerate(steps):
            if (s.tool or "") != "delete_entries":
                continue
            store = str(s.args.get("store") or "").lower()
            fs = s.args.get("from_step")
            prod_idx = (fs - 1) if (isinstance(fs, int) and 1 <= fs <= len(steps)) else None
            consumes_mail = prod_idx is not None and _is_mail_producer(steps[prod_idx].tool)
            if not (store == "messages" or consumes_mail):
                continue
            if prod_idx is None:  # wira al produttore mail precedente
                for j in range(i - 1, -1, -1):
                    if _is_mail_producer(steps[j].tool):
                        prod_idx = j
                        break
            new_args = {"dst_folder": "Trash"}
            if prod_idx is not None:
                new_args["from_step"] = prod_idx + 1
                acct = steps[prod_idx].args.get("account")
                if acct and acct != "all":
                    new_args["account"] = acct
            s.tool = "move_messages"
            s.args = new_args
            s.if_prev_entries_nonempty = True  # mutating: mai su 0 elementi
            log.info("[mail_delete §5] delete_entries(messages) -> "
                     "move_messages(dst_folder=Trash)")
        return framework
    except Exception as ex:  # noqa: BLE001 — best-effort, non blocca il turno
        log.warning("route_mail_delete_to_trash noop (best-effort): %r", ex)
        return framework


# Marcatori di pluralità: la query chiede PIÙ file con quel nome, non un path
# univoco. «i/tutti i/ogni/gli file X» → X è un PATTERN da cercare, non UN path.
# Closed canonical action enum: these are normalized planner/tool verbs, not
# natural-language forms, so they intentionally remain in the consumer.
_READ_INTENT_VERBS = ("read", "find", "get", "list")


def _route_filename_pattern_to_find(framework: Framework, query: str,
                                    catalog: Optional[list]) -> Framework:
    """Find plural filename matches before reading, preserving backend scope.

    A single basename mentioned in the plural is a search pattern, not a known
    path. Insert the admitted find sibling and reconnect downstream references.
    Explicit paths, already linked reads and missing siblings remain unchanged.
    Both canonical and still-supported legacy families use the same rule.
    """
    try:
        names = catalog_names(catalog)
        q = (query or "").lower()
        from detection_lexicon_seed_routing import matches
        if not matches("routing.file.plural_marker", q):
            return framework
        steps = framework.steps
        for i, s in enumerate(steps):
            tool = s.tool or ""
            # read_<obj>... con object files/dirs (i soli con un FIND-per-pattern).
            if not tool.startswith("read_"):
                continue
            rest = tool[len("read_"):]
            if not (rest.startswith("files") or rest.startswith("dirs")):
                continue
            find_twin = "find_" + rest          # stesso object + provider
            if find_twin not in names:
                continue
            if isinstance(s.args.get("from_step"), int):  # già instradato
                continue
            paths = s.args.get("paths")
            if isinstance(paths, str):
                paths = [paths]
            if not (isinstance(paths, list) and len(paths) == 1):
                continue
            name = str(paths[0]).strip()
            # NOME-FILE basename: no '/', no glob universale, e citato in query.
            if (not name or "/" in name or name in ("*", "*.*")
                    or name.lower() not in q):
                continue
            # The inserted search must retain the read's provider and scope.
            find_args = {"pattern": name}
            for k in ("client", "repo", "base_path", "path_prefix", "ref"):
                if k in s.args:
                    find_args[k] = s.args[k]
            s.args = {k: v for k, v in s.args.items() if k != "paths"}
            # Prima non rimappava NULLA: ogni `from_step`/`${stepN}` a valle
            # restava appeso alla numerazione vecchia. `insert_steps` lo fa.
            framework.steps = steps
            insert_steps(framework, i,
                         [StepSpec(tool=find_twin, args=find_args)])
            steps = framework.steps
            s.args["from_step"] = i + 1          # find inserito a i → step i+1
            log.info("[filename_pattern §4.3] %s(paths=[%r]) -> %s(pattern=%r)"
                     " + read(from_step)", tool, name, find_twin, name)
            break  # un solo aggancio per turno
        return framework
    except Exception as ex:  # noqa: BLE001 — best-effort, non blocca il turno
        log.warning("route_filename_pattern_to_find noop (best-effort): %r", ex)
        return framework


_GW_CLIENT_TOOLS = frozenset({"find_files", "read_files", "get_files",
                              "list_dirs", "find_dirs"})


def _is_drive_phantom(value) -> bool:
    from detection_lexicon_seed_routing import forms
    normalized = str(value or "").strip().casefold().strip("/")
    return normalized in {
        form.strip().casefold().strip("/")
        for form in forms("routing.drive.phantom")
    }


def _drive_search_term(query: str) -> str:
    """Estrae un termine di ricerca «pulito» (nome-file) da una query Drive NL,
    togliendo verbo + frase-provider + filler documentali. Deterministico (§7.9),
    best-effort: il find Drive cerca per name-contains («il documento KAKEBO»→0,
    «KAKEBO SPESE 2026»→match)."""
    from detection_lexicon_seed_routing import regexes

    q = " " + (query or "") + " "
    for concept in (
            "routing.drive.provider_clause", "routing.drive.action",
            "routing.drive.article", "routing.drive.document_noun"):
        for pattern in regexes(concept):
            q = pattern.sub(" ", q)
    return re.sub(r"\s+", " ", q).strip()


def _clause_scoped_drive_term(query: str, phantom: Optional[str] = None) -> str:
    """Termine di ricerca Drive dalla CLAUSOLA del produttore, non dalla query
    intera (§7.9, turn bb977a14). `_drive_search_term(query)` su un compound
    trascina la clausola-sink («KAKEBO SPESE 2026 e crea con i dati data
    descrizione importo») → termine sporco. Qui si applica al CHUNK giusto: quello
    che contiene il marker-provider fantasma («google drive») o, in mancanza, la
    prima clausola-produttrice (find/read/get). Best-effort → whole-query."""
    try:
        from compound_decomposer import split_query_chunks, detect_chunk_action
        chunks = split_query_chunks(query)
        if phantom:
            for ch in chunks:
                if phantom in ch.lower():
                    t = _drive_search_term(ch)
                    if t:
                        return t
        for ch in chunks:
            act = detect_chunk_action(ch)
            if act and act[0] in ("find", "read", "get"):
                t = _drive_search_term(ch)
                if t:
                    return t
    except Exception:  # noqa: BLE001
        pass
    return _drive_search_term(query)


_UNIVERSAL_GLOBS = frozenset({"*", "*.*", "**"})

# Arg path-ish di SCOPE che il proposer/una cache possono avvelenare con un
# path dell'install root (pattern-by-example / default appreso / piano cachato).
def _dl_match(concept: str, text: str) -> bool:
    """Wrapper best-effort su detection_lexicon.match (§7.3): NL→canonico dal
    lessico seedato IT+EN, mai liste-sinonimi hardcoded. Import lazy (il modulo
    apre il DB lessico); False su qualunque errore = fail-safe (nessun rewrite)."""
    try:
        import detection_lexicon as _dl
        return bool(_dl.match(concept, text or ""))
    except Exception:  # noqa: BLE001
        return False


def _route_text_web_image_search(framework: Framework, intent, query: str,
                                 _catalog=None) -> Framework:
    """Separa deterministicamente text-search e reverse image search.

    Una richiesta image-only che nomina il web ma non una sorgente/similarita'
    e' ``testo -> web``. Un piano che la trasforma in ``corpus locale ->
    Vision`` cambia scope e puo' inviare file privati a un provider remoto.
    In tal caso collassa i produttori locali e la ricerca inversa in un solo
    ``find_images_web(queries=[query])``. Le superfici linguistiche arrivano
    esclusivamente dal detection lexicon.
    """
    if not _dl_match("images.web_search_scope", query) \
            or _dl_match("images.reverse_search_intent", query):
        return framework
    objects = {
        str(getattr(intent, "object", "") or "").lower(),
        *{
            str(action.get("object") or "").lower()
            for action in (getattr(intent, "actions", None) or [])
            if isinstance(action, dict)
        },
    }
    objects.discard("")
    if objects and objects != {"images"}:
        return framework

    steps = list(getattr(framework, "steps", []) or [])
    source_tools = {
        "find_images_indices", "find_persons_indices", "read_persons",
        "find_files",
    }
    relevant = [
        pos for pos, step in enumerate(steps, start=1)
        if (getattr(step, "tool", "") or "") in source_tools
        or (getattr(step, "tool", "") or "") == "find_images_web"
    ]
    if not relevant:
        return framework
    web_steps = [
        step for step in steps
        if (getattr(step, "tool", "") or "") == "find_images_web"
    ]
    if len(relevant) == 1 and web_steps:
        args = dict(getattr(web_steps[0], "args", {}) or {})
        if args.get("queries") and not any(
                args.get(key) for key in ("paths", "urls", "from_step")):
            return framework

    insertion = min(relevant)
    inherited_max = next((
        (getattr(step, "args", {}) or {}).get("max_results")
        for step in web_steps
        if (getattr(step, "args", {}) or {}).get("max_results") is not None
    ), None)
    idx_map: dict[int, int] = {}
    new_steps: list[StepSpec] = []
    inserted_pos = 0
    for old_pos, step in enumerate(steps, start=1):
        tool = (getattr(step, "tool", "") or "")
        if old_pos == insertion:
            prior_args = dict(getattr(step, "args", {}) or {})
            direct_args = {"queries": [query]}
            max_results = prior_args.get("max_results", inherited_max)
            if max_results is not None:
                direct_args["max_results"] = max_results
            new_steps.append(StepSpec(tool="find_images_web", args=direct_args))
            inserted_pos = len(new_steps)
        if tool in source_tools or tool == "find_images_web":
            idx_map[old_pos] = inserted_pos
            continue
        new_steps.append(StepSpec(
            tool=tool,
            args=dict(getattr(step, "args", {}) or {}),
            if_prev_entries_nonempty=step.if_prev_entries_nonempty,
        ))
        idx_map[old_pos] = len(new_steps)

    for step in new_steps:
        step.args = _remap_step_refs(step.args, idx_map)
    log.info("[image_web_mode] ricerca testuale diretta; rimossi %d step locali",
             len(relevant) - 1)
    return Framework(
        steps=new_steps,
        fillers=getattr(framework, "fillers", {}) or {},
        final_message=_remap_step_refs(
            getattr(framework, "final_message", ""), idx_map),
    )


# Campi-DIMENSIONE che un compute somma per pesare (find_files espone `size`;
# `total_bytes` è il campo per-directory di find_dirs — il proposer lo cita a
# volte anche sul ramo file). Chiuso: NON include `size_min/size_max/file_count`
# (aggregati per-dir, non «peso della cartella»).
_SIZE_SUM_KEYS = frozenset({"size", "total_bytes", "size_bytes", "bytes",
                            "filesize", "file_size"})
# Tool che enumerano un CONTENITORE-cartella (chiave del path per ciascuno).
_FS_CONTAINER_PRODUCERS = {"find_dirs": "base_path", "find_files": "base_path",
                           "list_dirs": "path"}


def _route_folder_size(framework: Framework, query: str,
                       catalog: Optional[list]) -> Framework:
    """§7.9 (follow-up size-misroute, turn 5cdf80d0): «quanto è grande la
    cartella X» = intento DIMENSIONE-cartella. Il peso di una cartella = somma
    del PESO DEI FILE ricorsivi → il piano corretto è
    `find_files(recursive)` → `compute_entries(op=sum, key=size)`. Il proposer
    sbaglia in due modi, entrambi qui riparati:

    (A) STRUTTURALE (turn 5cdf80d0, ramo PC): compone
        `find_dirs(recursive)`→`compute_entries(op=sum,key=size)`. Ma find_dirs
        enumera le SOTTOCARTELLE (entries senza campo `size`, total_bytes=0 sul
        ramo remoto) → somma null/0, risposta vuota (errore ONESTO §2.8 ma
        errore). Fix: find_dirs→find_files(recursive), key→`size`. Trigger PURO-
        STRUTTURALE (nessuna parola-query): compute SOMMA/media di un campo-
        dimensione che consuma (from_step) un find_dirs.

    (B) INTENTO (ramo locale): compone `find_dirs(recursive)` DA SOLO e la
        risposta conta le sottodir («…contengono 16 directory») — mai pesa i
        file. Trigger: la query matcha il concept `fs.size_query`
        (detection_lexicon, IT+EN, §7.3 no-hardcoding) E il piano ha UN
        produttore-contenitore TERMINALE (nessuno step lo consuma) senza compute
        a valle → riscrive quel produttore in
        `find_files(base_path=X, recursive=true)` e inserisce
        `compute_entries(from_step, op=sum, key=size)`.

    Idempotente (find_files+compute non ri-scatta). No-op se il catalogo non ha
    find_files/compute_entries. Best-effort."""
    try:
        steps = list(getattr(framework, "steps", None) or [])
        if not steps:
            return framework
        names = catalog_names(catalog)
        if "find_files" not in names:
            return framework

        def _args(s):
            a = getattr(s, "args", None)
            return a if isinstance(a, dict) else {}

        changed = False

        # ── (A) strutturale: compute(sum,size) ← find_dirs ────────────────
        for ci, consumer in enumerate(steps):
            if (getattr(consumer, "tool", "") or "") != "compute_entries":
                continue
            a = _args(consumer)
            op = str(a.get("op") or "").strip().lower()
            key = str(a.get("key") or "").strip().lower()
            if op not in ("sum", "avg", "mean") or key not in _SIZE_SUM_KEYS:
                continue
            # Produttore consumato: from_step esplicito OPPURE — quando assente —
            # lo step IMMEDIATAMENTE precedente (l'engine concatena le entries
            # implicitamente; il planner spesso omette from_step, turn 5cdf80d0).
            fs = a.get("from_step")
            if isinstance(fs, int) and 1 <= fs <= len(steps):
                prod_idx = fs
            elif ci >= 1:
                prod_idx = ci        # 1-based dello step precedente
            else:
                continue
            prod = steps[prod_idx - 1]
            if (getattr(prod, "tool", "") or "") != "find_dirs":
                continue
            prod.tool = "find_files"
            pa = _args(prod)
            prod.args = pa
            pa["recursive"] = True     # peso cartella = file RICORSIVI
            if key != "size":          # find_files espone `size`, non total_bytes
                consumer.args["key"] = "size"
            # Re-pipe LIVE dal produttore riscritto: una cache L0 può aver
            # bake-ato le entries CONCRETE del vecchio find_dirs in compute.entries
            # (30 sottodir senza `size`) → senza questo, compute somma le stantie e
            # torna null (bug turn 5cdf80d0 sul PC). Scarta le entries bake-ate e
            # rimetti il from_step al produttore.
            consumer.args["from_step"] = prod_idx
            consumer.args.pop("entries", None)
            changed = True

        # ── (B) intento: produttore-contenitore terminale senza compute ───
        if "compute_entries" in names and query \
                and _dl_match("fs.size_query", query):
            # Uno step è "consumato" se qualcuno lo referenzia via from_step.
            consumed_idx = {_args(s).get("from_step") for s in steps
                            if isinstance(_args(s).get("from_step"), int)}
            has_size_compute = any(
                (getattr(s, "tool", "") or "") == "compute_entries"
                and str(_args(s).get("key") or "").lower() in _SIZE_SUM_KEYS
                for s in steps)
            if not has_size_compute:
                for idx, prod in enumerate(steps, start=1):
                    tool = getattr(prod, "tool", "") or ""
                    pathkey = _FS_CONTAINER_PRODUCERS.get(tool)
                    if not pathkey or idx in consumed_idx:
                        continue
                    a = _args(prod)
                    base = a.get(pathkey) or a.get("base_path") or a.get("path")
                    if not (isinstance(base, str) and base.strip()):
                        continue
                    # normalizza a find_files(base_path=X, recursive)
                    prod.tool = "find_files"
                    new_pa = {"base_path": base, "recursive": True}
                    for k, v in a.items():         # preserva runtime/selettori
                        if str(k).startswith("_") or k in (
                                "client", "pattern", "patterns", "query",
                                "name", "max_results"):
                            new_pa[k] = v
                    prod.args = new_pa
                    # inserisce compute(sum,size) subito dopo il produttore
                    comp = StepSpec(tool="compute_entries",
                                    args={"from_step": idx, "op": "sum",
                                          "key": "size"})
                    # Lo slittamento e' di `insert_steps`: prima qui si
                    # rimappava solo `from_step`, lasciando indietro
                    # `${stepN.field}` e `final_message` — la classe-bug T3.
                    framework.steps = steps
                    insert_steps(framework, idx, [comp])
                    steps = framework.steps
                    changed = True
                    break   # una cartella-target per turno (caso reale)

        if changed:
            # NB: il TESTO del final_message può restare stantìo nel merito
            # («…contengono N directory») — è il finalizer a presentare
            # autoritativamente la riduzione scalare. I suoi RIFERIMENTI agli
            # step, invece, li rinumera `insert_steps`.
            log.info("[folder_size §7.9] piano→find_files(recursive)+compute("
                     "sum,size): peso cartella = file ricorsivi")
        return framework
    except Exception as ex:  # noqa: BLE001 — best-effort
        log.warning("route_folder_size noop (best-effort): %r", ex)
        return framework


def _degenerate_find_to_list(framework: Framework, intent,
                             catalog: Optional[list]) -> Framework:
    """§2.2 (turn 8b675402): con intento LIST, un `find_files(base_path=X)`
    SENZA selettore discriminante (pattern/query/name assenti o glob universale)
    è un'ENUMERAZIONE DI CONTENITORE — la semantica di `list` («list=container
    enum», §2.2) — non una ricerca: swap deterministico a `list_dirs(path=X)`.

    Perché conta: «elenca i file della cartella C:\\… sul PC» → l'intent è
    (list, files) e il proposer sceglie find_files; ma find_files NON è
    device-eligible (C7 non ancora) → esecuzione LOCALE su un path Windows →
    errore, mentre list_dirs gira sul device. Il fix è semantico, non di
    placement: find-senza-selettore = list.

    Conservativo: solo verb `list` nell'intent; solo client locale (un find
    Drive è un listing gw legittimo); mai con from_step (consuma entries),
    count_only o selettore reale; tool-existence-safe. `recursive` esplicito
    preservato (default list_dirs = non-ricorsivo, la lettura onesta di
    «elenca»); passano solo gli arg dello schema list_dirs."""
    try:
        verbs = {(a.get("verb") or "") for a in (getattr(intent, "actions", None) or [])
                 if isinstance(a, dict)}
        verbs.add(getattr(intent, "verb", "") or "")
        if "list" not in verbs:
            return framework
        names = catalog_names(catalog)
        if "list_dirs" not in names:
            return framework
        for s in framework.steps:
            if (s.tool or "") != "find_files":
                continue
            a = s.args or {}
            if a.get("client") not in (None, "", "local"):
                continue
            if isinstance(a.get("from_step"), int) or a.get("count_only"):
                continue
            base = a.get("base_path")
            if not (isinstance(base, str) and base.strip()):
                continue
            selectors = []
            for k in ("pattern", "query", "name"):
                v = a.get(k)
                if isinstance(v, str) and v.strip():
                    selectors.append(v.strip())
            pats = a.get("patterns")
            if isinstance(pats, list):
                selectors.extend(str(p).strip() for p in pats if str(p).strip())
            if any(sel not in _UNIVERSAL_GLOBS for sel in selectors):
                continue                      # selettore reale → resta find
            new_args = {"path": base}
            for k in ("recursive", "sort", "max_results", "max_depth"):
                if k in a:
                    new_args[k] = a[k]
            for k, v in a.items():            # runtime keys (_actor, _lang, …)
                if isinstance(k, str) and k.startswith("_"):
                    new_args[k] = v
            log.info("[degenerate_find §2.2] find_files(base_path=%r, no "
                     "selettore) -> list_dirs (intent list)", base)
            s.tool = "list_dirs"
            s.args = new_args
        return framework
    except Exception as ex:  # noqa: BLE001 — best-effort
        log.warning("degenerate_find_to_list noop (best-effort): %r", ex)
        return framework


_SINK_VERBS = frozenset({"create", "write", "set", "order"})

# Cap RECORD per un extract che alimenta un SINK BULK (create/write foglio/csv):
# il default extract_entries (20) è per estrazioni piccole (eventi da 1 mail) e
# TRONCAVA in silenzio un foglio da 77 righe a 20 (turn 8167889d, §2.8). Il budget
# token (8192) resta il limite reale (~80-100 record/chiamata) e flagga la
# troncatura oltre; per sorgenti enormi serve il chunking (follow-up).
_BULK_EXTRACT_CAP = 500
_SITES_COLLECTION_EXTRACT_CAP = 100


def _scope_sink_provider_to_clause(framework: Framework, query: str,
                                   catalog: Optional[list]) -> Framework:
    """§7.9 (turn bb977a14): il provider di un SINK (create/write files) e'
    CLAUSE-SCOPED, non whole-query. «cerca SU GOOGLE DRIVE X e crea un foglio»:
    il marker gw e' nella clausola-PRODUTTRICE; la clausola-create NON lo nomina
    → default LOCAL (§10.3), NON eredita gw dalla query intera (che creerebbe un
    foglio-doppione su Drive). Se il create nomina gw esplicito («salva SU DRIVE»)
    → gw. Imposta `client` esplicito sul sink risolvendo dal TESTO delle
    clausole-sink; `resolve_backend_arg` poi lo RISPETTA (non scavalca). Solo
    oggetti multi-provider. Un provider nominato esplicitamente dall'utente
    prevale anche su un valore inventato dal planner; in assenza di marker un
    valore gia' risolto dal runtime resta invariato. Multi-clausola only."""
    try:
        import backend_resolver as _br
        from compound_decomposer import split_query_chunks
        from prefilter import tokenize as _tok, detect_canonical_verbs_all as _vb
        import naming_grammar as _ng
        chunks = split_query_chunks(query)
        if len(chunks) < 2:
            return framework
        sink_text = " ".join(
            ch.lower() for ch in chunks
            if ((_vb(_tok(ch)) or [None]) or [None])[0] in _SINK_VERBS)
        if not sink_text.strip():
            return framework
        sink_counts: dict[str, int] = {}
        for candidate in framework.steps:
            parsed = _ng.parse_name(candidate.tool or "")
            if parsed and parsed.verb in _SINK_VERBS:
                sink_counts[parsed.obj] = sink_counts.get(parsed.obj, 0) + 1
        for s in framework.steps:
            nc = _ng.parse_name(s.tool or "")
            if not nc or nc.verb not in _SINK_VERBS:
                continue
            spec = _br.OBJECT_BACKENDS.get(nc.obj)
            if not spec or len(spec.get("providers", [])) < 2:
                continue
            arg = spec["arg"]
            current = s.args.get(arg)
            explicit = _br.explicit_provider(nc.obj, sink_text)
            # A leading provider adjunct ("In Google primary calendar,") can
            # be split away from the verb chunk.  It is still unambiguous when
            # the graph contains exactly one sink for that object; in that
            # case the whole-query marker belongs to that sink and may safely
            # override a planner default.
            if explicit is None and sink_counts.get(nc.obj) == 1:
                explicit = _br.explicit_provider(nc.obj, query)
            if isinstance(current, str) and current and explicit is None:
                continue  # gia' risolto e nessun override esplicito utente
            prov = explicit or _br.resolve(
                nc.obj, sink_text)              # CLAUSE-scoped (sink only)
            if prov:
                s.args[arg] = prov
                log.info("[sink_provider] %s client=%s (clause-scoped)",
                         s.tool, prov)
        return framework
    except Exception as ex:  # noqa: BLE001 — best-effort
        log.warning("scope_sink_provider noop (best-effort): %r", ex)
        return framework


def _decontaminate_reader_qualifier(framework: Framework, query: str,
                                    catalog: Optional[list]) -> Framework:
    """§7.9 (turn bb977a14): un `read_<obj>_<fmt>` il cui qualifier-FORMATO non e'
    nominato dalla SUA clausola-produttrice ma SOLO da una clausola-SINK a valle
    («cerca il FILE X ... e crea uno SPREADSHEET ...») e' CONTAMINATO: il proposer
    ha copiato il formato d'USCITA sulla lettura. Demote a `read_<obj>` generico
    → il read risolve la FONTE reale (un Doc) per nome, invece di forzare il MIME
    del formato-uscita (che escluderebbe la fonte → ambiguita'/not_found).

    Clause-scoped: il formato e' legittimo se compare in una clausola-produttrice
    (find/read/get/list) — «leggi il FOGLIO X» tiene read_files_spreadsheet. Scatta
    solo se il formato compare NELLA/E clausola-sink e in NESSUNA produttrice.
    Tool-existence-safe (demote solo se `read_<obj>` esiste). No-op su mono-clausola."""
    try:
        from compound_decomposer import split_query_chunks, _FORMAT_HINTS
        from prefilter import tokenize as _tok, detect_canonical_verbs_all as _verbs
        import naming_grammar as _ng
        chunks = split_query_chunks(query)
        if len(chunks) < 2:
            return framework
        names = catalog_names(catalog)
        names.discard(None)
        # reverse: qualifier-formato → parole-hint che lo nominano (IT+EN).
        fmt_hints: dict = {}
        for hint, (_o, qual) in _FORMAT_HINTS.items():
            fmt_hints.setdefault(qual, set()).add(hint)
        # Classifica ogni chunk per VERBO (non serve l'oggetto: detect_chunk_action
        # torna None se l'oggetto non e' riconosciuto — «crea uno spreadsheet» ha
        # verbo create ma oggetto non lessicalizzato → cadrebbe in prod). Sink =
        # chunk con verbo create/write; produttore = tutto il resto.
        prod_blob, sink_blob = [], []
        for ch in chunks:
            vs = _verbs(_tok(ch))
            v = vs[0] if vs else None
            (sink_blob if v in ("create", "write") else prod_blob).append(ch.lower())
        prod_blob = " ".join(prod_blob)
        sink_blob = " ".join(sink_blob)
        for s in framework.steps:
            nc = _ng.parse_name(s.tool or "")
            if not nc or nc.verb != "read" or not nc.qualifier:
                continue
            hints = fmt_hints.get(nc.qualifier)
            if not hints:                       # qualifier non-formato (_ocr…) → skip
                continue
            generic = f"read_{nc.obj}"
            if generic not in names:
                continue
            in_prod = any(h in prod_blob for h in hints)
            in_sink = any(h in sink_blob for h in hints)
            if (not in_prod) and in_sink:
                log.info("[reader_decontam] %s -> %s (formato %r solo nel sink)",
                         s.tool, generic, nc.qualifier)
                s.tool = generic
        return framework
    except Exception as ex:  # noqa: BLE001 — best-effort
        log.warning("decontaminate_reader_qualifier noop (best-effort): %r", ex)
        return framework


def _align_provider_client(framework: Framework, query: str,
                           catalog: Optional[list]) -> Framework:
    """§7.9 deterministico — provider Google via CLIENT-ARG (backend Drive), NON
    executor-suffisso (approccio ritirato 4/7/2026). Se la query cita Google
    Drive/Docs (marker `google_workspace`) e uno step usa un file-executor
    client-capable: imposta `client="google_workspace"`, ripulisce un path locale
    FANTASMA (`/gdrive`, che il proposer inventa da «google drive») e, se a
    `find_files` manca il termine di ricerca, lo deriva dalla query. Idempotente,
    best-effort, non blocca il turno. Bug: «cerca su google drive X» →
    find_files(local, base_path=/gdrive) → «percorso non trovato»."""
    try:
        from tool_grammar import active_provider_suffixes
        _sfx = active_provider_suffixes(query) or []
        if not any((x or "").lstrip("_") == "google_workspace" for x in _sfx):
            return framework
    except Exception:  # noqa: BLE001
        return framework
    try:
        touched = False
        for s in framework.steps:
            if (s.tool or "") not in _GW_CLIENT_TOOLS:
                continue
            if s.args.get("client") != "google_workspace":
                s.args["client"] = "google_workspace"
            for pk in ("base_path", "path", "paths"):
                v = s.args.get(pk)
                if isinstance(v, str) and _is_drive_phantom(v):
                    s.args.pop(pk, None)
                elif isinstance(v, list):
                    v2 = [x for x in v if not _is_drive_phantom(x)]
                    s.args[pk] = v2 if v2 else None
                    if not v2:
                        s.args.pop(pk, None)
            if s.tool == "find_files":
                # FIX-2: il termine di ricerca del proposer e' spesso il MARKER
                # PROVIDER stesso («google drive») invece del nome-file → find
                # torna spazzatura. OVERWRITE clause-scoped quando il valore e'
                # un fantasma-provider (o assente); i valori legittimi restano.
                _cur = None
                for _k in ("query", "pattern", "patterns", "paths"):
                    _v = s.args.get(_k)
                    if isinstance(_v, list):
                        _v = _v[0] if _v else None
                    if isinstance(_v, str) and _v.strip():
                        _cur = _v.strip()
                        break
                _phantom = _is_drive_phantom(_cur)
                if _cur is None or _phantom:
                    _ph = (_cur or "").lower() if _phantom else ""
                    _t = _clause_scoped_drive_term(query, _ph)
                    if _t and _t.lower() != (_cur or "").lower():
                        for _k in ("query", "pattern", "patterns", "paths"):
                            s.args.pop(_k, None)
                        s.args["query"] = _t
                        log.info("[provider_client] find_files term OVERWRITE "
                                 "%r → %r (clause-scoped)", _cur, _t)
            touched = True
        if touched:
            log.info("[provider_client] google_workspace → client su file-executor (Drive)")
        return framework
    except Exception as ex:  # noqa: BLE001 — best-effort
        log.warning("align_provider_client noop (best-effort): %r", ex)
        return framework


# ── CONTRATTO D'ORDINE della pipeline guard (ADR 0177 T3, CP1·M0) ──────────
# L'ORDINE è il contratto: ogni guardia dichiara nome e fn(fw,intent,query,cat).
# `test_guard_pipeline_contract.py` blocca nomi+ordine: chi inserisce/sposta un
# guard DEVE aggiornare il test consapevolmente. Il razionale di ogni guard vive
# nel SUO docstring; qui solo il vincolo di posizione quando esiste:
#   - phantom_install PRIMA di tutto (i guard a valle ri-derivano dalla clausola).
#   - decontaminate_reader PRIMA di ensure_extract (il read demolito a generico
#     è il content-reader che fa scattare il trigger strutturale, bb977a14).
#   - fill_clause_args DOPO conform (opera su step già in ordine-intent);
#     resolve_store_field_refs DOPO fill (args ormai stabili).
#   - route_mail/filename/provider DOPO i guard di struttura.
#   - scope_sink_provider DOPO align_provider_client (prima i produttori→gw,
#     poi i sink→clause-scoped local §10.3).
#   - degenerate_find ULTIMO (un find instradato a gw dal provider-guard non
#     va toccato; il fill gli ha già dato il base_path di clausola).
def _coerce_args_to_schema(framework: Framework,
                           catalog: Optional[list]) -> Framework:
    """FASE 3.1 provenienza (spec §3.1): backstop deterministico UNICO sul
    confine LLM→pipeline — conforma gli args di ogni step allo schema del suo
    tool. Gli arg che un guard a valle DICHIARA nei suoi `writes` (registro
    PROV.1) sono esenti: dominio dei guard, toccarli romperebbe l'idempotenza
    della catena. Implementazione (e razionale) in `engine/coerce_args.py`."""
    try:
        from engine.coerce_args import coerce_framework_to_schema
        owned = frozenset(
            w.split(".", 1)[1]
            for g in GUARD_PIPELINE
            for w in g.writes
            if w.startswith("args.") and not w.endswith(".*"))
        return coerce_framework_to_schema(framework, catalog,
                                          guard_owned_args=owned)
    except Exception as ex:  # noqa: BLE001 — backstop best-effort
        log.warning("coerce_args noop (best-effort): %r", ex)
        return framework


def _strip_unknown_args(framework: Framework,
                        catalog: Optional[list]) -> Framework:
    """USCITA della pipeline: il piano che parte per l'executor e' conforme ai
    manifest. Chiude il cricchetto dell'esenzione `guard_owned`, che all'ingresso
    resta una tolleranza necessaria (un arg fuori-schema puo' essere la prova
    che una guardia legge). Implementazione in `engine/coerce_args.py`."""
    try:
        from engine.coerce_args import strip_unknown_args
        return strip_unknown_args(framework, catalog)
    except Exception as ex:  # noqa: BLE001 — conformazione best-effort
        log.warning("strip_unknown_args noop (best-effort): %r", ex)
        return framework


_SITE_EXPLICIT_URL = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_IPV4_OCTET = r"(?:25[0-5]|2[0-4]\d|1?\d?\d)"
_SITE_BARE_ADDRESS = re.compile(
    r"(?<![\w.@/\\-])"
    r"(?:(?P<domain>(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})"
    rf"|{_IPV4_OCTET}(?:\.{_IPV4_OCTET}){{3}})"
    r"(?::(?P<port>\d{1,5}))?(?![\w@/\\:-]|\.[\w./\\-])",
    re.IGNORECASE)


def _site_filesystem_scope(clause: str) -> bool:
    from tool_grammar import _strip_fs_paths

    return (_dl_match("parser.grounding.folder_word", clause)
            or _strip_fs_paths(clause) != clause)


def _site_clause_bare_urls(clause: str, *, file_intent: bool = False) -> Iterator[str]:
    """A schemeless address must belong to a web clause."""
    import detection_lexicon as _dl
    from compound_decomposer import detect_chunk_action
    from detection_lexicon_seed_resolvers import ensure_registered as register_resolvers

    # Explicit URLs already have an origin. Skip addresses in their paths,
    # query strings and credentials.
    bare_text = _SITE_EXPLICIT_URL.sub(lambda match: " " * len(match[0]), clause)
    for match in _SITE_BARE_ADDRESS.finditer(bare_text):
        # The splitter can rejoin fragments without a canonical verb. Read
        # the file scope around this address without classifying the address itself.
        lead = bare_text[:match.start()].rpartition(", ")[2].rstrip(" \t\"'«“„")
        tail = bare_text[match.end():].partition(", ")[0]
        scope = f"{lead} {tail}"
        if _site_filesystem_scope(scope):
            continue
        action = detect_chunk_action(scope)
        if file_intent or (action and action[1] in _FS_SIBLING_OBJECTS):
            # A search can name documents and give the site as their source.
            if not _dl_match("sites.search_action_verb", lead):
                continue
            register_resolvers()
            anchors = _dl.mapping("resolver.target_device").get("locative_anchor", ())
            if not (_dl_match("sites.external_search_scope", lead)
                    or any(re.search(rf"(?<!\w){re.escape(anchor)}\Z", lead, re.IGNORECASE)
                           for anchor in anchors)):
                continue
        port = match["port"]
        if port is None or 0 < int(port) <= 65535:
            scheme = "https" if match["domain"] else "http"
            yield f"{scheme}://{match[0].lower()}"


def _ensure_site_goal_read(framework: Framework, intent,
                           catalog: Optional[list]) -> Framework:
    """Arrivare non e' mostrare: dopo una navigazione a obiettivo, si legge.

    `act_sites` con un obiettivo NAVIGA e riporta «azione completata»; il
    contenuto della pagina raggiunta lo legge `read_sites`, che e' anche il
    solo a redigere lo screenshot. Un piano che si ferma all'arrivo risponde
    «fatto» a chi aveva chiesto di VEDERE — misurato il 7/8/2026: il pilota
    arrivava davvero su `mytrips`, e il turno finiva senza un dato.

    E' la simmetrica di `ensure_site_session_precursor`, che ricostruisce cio'
    che serve PRIMA; qui si chiude cio' che serve DOPO. Deterministica §7.9:
    guarda la forma del piano e il verbo dell'intento, nessun lessico nuovo,
    nessun nome di sito. No-op se un `read_sites` c'e' gia', se il tool manca
    dal catalogo, o se l'intento non e' di lettura (una richiesta puramente
    operativa — «prenota», «cancella» — non deve produrre una lettura).
    """
    try:
        steps = list(getattr(framework, "steps", None) or [])
        names = catalog_names(catalog)
        if "read_sites" not in names:
            return framework
        if any((s.tool or "") == "read_sites" for s in steps):
            return framework
        verbi = {(a.get("verb") or "").lower()
                 for a in (getattr(intent, "actions", None) or [])
                 if isinstance(a, dict)}
        verbi.add((getattr(intent, "verb", "") or "").lower())
        if not (verbi & set(_READ_INTENT_VERBS)):
            return framework
        for pos, step in enumerate(steps, start=1):
            if (step.tool or "") != "act_sites":
                continue
            args = step.args if isinstance(step.args, dict) else {}
            if not (args.get("action") or args.get("goal")
                    or args.get("_goal_mode")):
                continue
            insert_steps(framework, pos,
                         [StepSpec(tool="read_sites",
                                   args={"from_step": pos})])
            log.info("[site_goal_read] act_sites(obiettivo) -> read_sites "
                     "inserito dopo lo step %d", pos)
            break
        return framework
    except Exception as ex:  # noqa: BLE001 — best-effort, il piano resta valido
        log.warning("ensure_site_goal_read noop: %r", ex)
        return framework


def _site_request_clauses(text: str) -> list[str]:
    try:
        from compound_decomposer import split_query_chunks
        return split_query_chunks(text or "") or [text or ""]
    except Exception:  # noqa: BLE001 -- preserve the original request
        return [text or ""]


def _site_request_url(query: str, intent: Intent,
                      clauses: Optional[list[str]] = None) -> Optional[str]:
    """Get an address grounded in the request, independent of the proposed plan."""
    match = _SITE_EXPLICIT_URL.search(query or "")
    if match:
        return match[0].rstrip(".,;)")
    clauses = clauses if clauses is not None else _site_request_clauses(query)
    file_intent = len(clauses) == 1 and intent.object in _FS_SIBLING_OBJECTS
    return next((url for clause in clauses
                 for url in _site_clause_bare_urls(clause, file_intent=file_intent)), None)


def _site_session_consumer(tool: str) -> bool:
    return tool in ("login_sites", "read_sites", "act_sites")


def _site_session_needs_address(framework: Framework, intent: Intent, query: str,
                                runtime_ctx, prior_steps: Optional[list[StepRun]]) -> bool:
    if not any(_site_session_consumer(step.tool) for step in framework.steps):
        return False
    if intent.object != "sites" and not any(
            action.get("object") == "sites" for action in (intent.actions or [])
            if isinstance(action, dict)):
        return False
    if (runtime_ctx or {}).get("site_invocation_url") or _site_request_url(query, intent):
        return False
    # A resumed turn may already have the broker's result in its seed state.
    return not any(
        step.ok and (step.tool == "open_sites" or _site_session_consumer(step.tool))
        and any(isinstance(row, dict) and row.get("session_id")
                for row in (step.result.get("entries") or ()))
        for step in prior_steps or ()
    )


def _site_clause_phrases(clause: str) -> list[str]:
    # Phrase boundaries as the scope binding reads them: a registered list
    # connector, or punctuation of any script followed by a space or the
    # end (a decimal point is not a boundary).
    import unicodedata
    try:
        import detection_lexicon as _dl
        forms = [form for form in _dl.native_ready_forms(
            "parser.compound.list_connector",
            include_reviewed_baselines=True) if form.strip()]
    except Exception:  # noqa: BLE001 -- punctuation still separates
        forms = []
    connector = "|".join(re.escape(form) for form in
                         sorted(forms, key=len, reverse=True))
    text = clause or ""
    if connector:
        text = re.sub(rf"(?<!\w)(?:{connector})(?!\w)", "\n", text,
                      flags=re.IGNORECASE)
    chars = list(text)
    for index, char in enumerate(chars):
        if unicodedata.category(char).startswith("P") and (
                index + 1 == len(chars) or chars[index + 1].isspace()
                or unicodedata.east_asian_width(char) in "FW"):
            chars[index] = "\n"
    return [phrase.strip() for phrase in "".join(chars).split("\n")
            if phrase.strip()]


def _site_collection_requested(text: str) -> bool:
    """Does this text ask for a SET of records rather than one thing?

    A request verb plus a scope quantifier asks for the set, and so does a
    request verb plus a plural determiner: the flat lexicon forms bind the
    verb to the article, so anything between the two breaks the form, and
    composing registered concepts covers the word order without adding a
    single surface form. Italian marks the plural on the determiner,
    English on the noun, and the concept reads each accordingly.
    A destination verb ("put ... in a sheet") asks for the set when the
    quantifier is bound to the phrase naming a tabular destination, as a
    planner goal would be: negations and quantifiers on another phrase do
    not count, and without a destination "accept all cookies" stays an
    action.
    """
    from playwright_sidecar.action_resolver import goal_scope_qualifier

    return bool(
        _dl_match("sites.structured_record_request", text)
        or _dl_match("sites.collection_search_request", text)
        or (_dl_match("sites.search_action_verb", text)
            and _dl_match("sites.goal_scope_quantifier", text))
        or (_dl_match("text.request_verb", text)
            and (_dl_match("sites.goal_scope_quantifier", text)
                 or _dl_match("text.plural_determiner", text)))
        or any(goal_scope_qualifier(clause, phrase)
               for clause in _site_request_clauses(text) for phrase in _site_clause_phrases(clause)
               if _dl_match("parser.compound.tabular_noun", phrase)))


def _site_search_clauses(clauses: list[str]) -> tuple[dict[str, list[str]], set[str]]:
    """Separate file searches from goals for the authenticated session."""
    from compound_decomposer import detect_chunk_action

    searches: dict[str, list[str]] = {}
    file_searches: set[str] = set()
    for clause in clauses:
        if not _dl_match("sites.search_action_verb", clause):
            continue
        explicit = [match[0].rstrip(".,;)") for match in _SITE_EXPLICIT_URL.finditer(clause)]
        addresses = explicit + list(_site_clause_bare_urls(clause))
        action = detect_chunk_action(clause)
        if not addresses and (_site_filesystem_scope(clause)
                              or (action and action[1] in _FS_SIBLING_OBJECTS
                                  and _SITE_BARE_ADDRESS.search(clause))):
            file_searches.add(clause)
        else:
            searches[clause.strip(" ,.;")] = addresses
    return searches, file_searches


def _ensure_site_session_precursor(framework: Framework, intent, query: str,
                                   catalog: Optional[list]) -> Framework:
    """Spec sites F1/F2: un consumer (login/read/act_sites)
    ha bisogno di una SESSIONE, prodotta da `open_sites`. Il PLANNER locale
    (Qwen) tende a emettere il solo consumer (login_sites) senza il precursore
    e senza wiring — il consumer fallisce «session_ids mancante». Guard
    DETERMINISTICO (§7.9): se il piano contiene login/read_sites SENZA sessione
    e SENZA open_sites, ricostruisce la catena canonica F1 dall'URL nella query:
    open_sites → [login_sites] → [read_sites]. Idempotente (T4): se open_sites
    è già presente, no-op.

    Sanitizza anche il `domain` URL-shaped che il planner mette per errore su
    login_sites (il broker default = origine della sessione, verificata §3.2):
    un domain=<url completo> romperebbe il match ESATTO host (CRITICO-1).
    `delete_sites` (kill-switch, ids/all) è ESCLUSO."""
    steps = list(getattr(framework, "steps", []) or [])
    if not steps:
        return framework
    tools_present = {(getattr(s, "tool", "") or "") for s in steps}
    consumers = [s for s in steps
                 if _site_session_consumer(getattr(s, "tool", ""))]
    acts = getattr(intent, "actions", None) or []
    action_objects = {
        (x.get("object") or "").lower()
        for x in acts if isinstance(x, dict)
    }
    root_object = str(getattr(intent, "object", "") or "").lower()
    has_site_context = ("open_sites" in tools_present
                        or root_object == "sites"
                        or "sites" in action_objects)
    if not consumers and not has_site_context:
        return framework
    strong_login_intent = (
        _dl_match("sites.login_intent", query)
        or _dl_match("sites.session_entry_intent", query))
    from playwright_sidecar.action_resolver import (
        goal_scope_sources, is_goal_navigation_request,
    )

    scope_clauses = _site_request_clauses(query)
    searches, file_searches = _site_search_clauses(scope_clauses)
    site_clauses = [clause for clause in scope_clauses if clause not in file_searches]
    site_query = ", ".join(site_clauses) if file_searches else query

    def _scope_for_action(args: dict) -> str:
        action = str(args.get("action") or "")
        if args.get("value_ref") or not is_goal_navigation_request(action):
            return ""
        sources = {scope for clause in site_clauses
                   for scope in goal_scope_sources(clause, action)}
        return next(iter(sources)) if len(sources) == 1 else ""

    # A destination verb can ask for a whole set too. Bind its quantifier to
    # an existing navigation goal before treating it as a collection request.
    structured_record_request = (_site_collection_requested(site_query) or any(
        _scope_for_action(dict(getattr(step, "args", {}) or {}))
        for step in consumers if getattr(step, "tool", "") == "act_sites"))
    if not consumers and not (strong_login_intent or structured_record_request):
        return framework  # nessun consumer sites → non ci riguarda

    # Prefer the bound address, then an opener or an address in the request.
    import re as _re
    site_url = _SITE_INVOCATION_URL.get()
    root_verb = str(getattr(intent, "verb", "") or "").lower()
    url = None
    original_open = None
    for s in steps:
        if (getattr(s, "tool", "") or "") == "open_sites":
            original_open = s
            u = (getattr(s, "args", {}) or {}).get("urls")
            if isinstance(u, list) and u and isinstance(u[0], str):
                url = u[0]
                break
            if isinstance(u, str) and u:
                url = u
                break
    url = site_url or url or _site_request_url(query, intent, scope_clauses)
    if not url:
        return framework

    verbs = {(x.get("verb") or "").lower() for x in acts if isinstance(x, dict)}
    want_login = (strong_login_intent or root_verb == "login"
                  or "login" in verbs or "login_sites" in tools_present)
    want_read = (root_verb in ("read", "describe")
                 or "read" in verbs or "describe" in verbs
                 or "read_sites" in tools_present
                 or structured_record_request)
    want_act = (root_verb == "act" or "act" in verbs
                or "act_sites" in tools_present)
    if not (want_login or want_read or want_act):
        return framework

    # Ricostruzione DETERMINISTICA della catena canonica F1/F2: il planner
    # locale emette spesso gli step giusti ma non li ordina/incatena. Le azioni
    # che chiedono soltanto di raggiungere il form sono assorbite da
    # login_sites: ripeterle come act_sites creerebbe un secondo consenso e
    # scavalcherebbe la sua procedura intelligente. Tutte le azioni successive
    # restano nel piano. Idempotente (T4).
    open_args = {k: v for k, v in
                 dict(getattr(original_open, "args", {}) or {}).items()
                 if k in ("urls", "allowlist", "session_label", "max_total")}
    existing_urls = open_args.get("urls")
    if site_url or not (isinstance(existing_urls, list) and existing_urls):
        open_args["urls"] = [url]
    new_steps = [StepSpec(tool="open_sites", args=open_args)]

    original_acts = [s for s in steps
                     if (getattr(s, "tool", "") or "") == "act_sites"]

    def _is_login_entry_action(step) -> bool:
        action = str((getattr(step, "args", {}) or {}).get("action") or "")
        if not action or not _dl_match("sites.login_entry_target", action):
            return False
        try:
            from playwright_sidecar.action_resolver import parse_action
            parsed = parse_action(action)
            return bool(parsed.get("ok")
                        and parsed.get("primitive") in ("click", "goto"))
        except Exception:  # noqa: BLE001 -- nessun rewrite se il resolver manca
            return False

    login_entry_acts = ([s for s in original_acts if _is_login_entry_action(s)]
                        if want_login else [])
    dropped_acts = []
    post_login_acts = []
    for step in original_acts:
        if step in login_entry_acts:
            continue
        destination = step.args.get("dst_dir")
        named = [part.casefold() for part in (
            destination.strip(), Path(destination.strip()).name) if part] \
            if isinstance(destination, str) else []
        if named and not any(part in (query or "").casefold() for part in named):
            log.info("[site-guard] act_sites with an unrequested destination dropped")
            dropped_acts.append(step)
            continue
        post_login_acts.append(step)

    # Una ricerca nominata DOPO l'accesso appartiene alla sessione autenticata,
    # non al crawler pubblico find_urls. Conserva la frase naturale come fine di
    # act_sites; l'executor la scompone internamente in navigazioni bounded.
    accepted_search_chunks: list[str] = []
    absorbed_site_search = False
    try:
        import urllib.parse as _urlparse
        session_host = (_urlparse.urlsplit(url).hostname or "").lower()
    except ValueError:
        session_host = ""

    search_hosts = {}
    for chunk, urls in searches.items():
        hosts = set()
        for address in urls:
            try:
                host = _urlparse.urlsplit(address).hostname
            except ValueError:
                continue
            if host:
                hosts.add(host.lower())
        search_hosts[chunk] = hosts

    external_site_search = any(hosts - {session_host} for hosts in search_hosts.values())
    if want_login and not _dl_match("sites.external_search_scope", query):
        existing_actions = {
            str((getattr(step, "args", {}) or {}).get("action") or "").strip().lower()
            for step in post_login_acts
        }

        # Il planner puo' esprimere il fine senza il verbo, mentre la clausola
        # ricavata dalla query lo conserva e puo' differire nella spaziatura.
        # Il solo match sul verbo aggiungeva quindi un secondo act_sites dopo
        # che lo stesso risultato era gia' visibile. Riusa il resolver canonico
        # e confronta l'obiettivo: due ricerche diverse restano due azioni.
        def _session_search_suffix(action: str) -> str | None:
            """Strip only a fully attested session preamble, never goal scope."""
            try:
                import detection_lexicon as _dl

                def _alternatives(forms) -> str:
                    return "(?:" + "|".join(
                        _re.escape(form.strip()) for form in
                        sorted(set(forms), key=len, reverse=True)
                        if isinstance(form, str) and form.strip()) + ")"

                def _forms(concept):
                    return _dl.native_ready_forms(
                        concept, include_reviewed_baselines=True)

                search_forms = _forms("sites.search_action_verb")
                if not search_forms:
                    return None
                searches = list(_re.finditer(
                    rf"(?<!\w){_alternatives(search_forms)}(?!\w)",
                    action, _re.IGNORECASE))
                if len(searches) != 1 or searches[0].start() == 0:
                    return None
                prefix = action[:searches[0].start()].strip()
                login_forms = (_forms("sites.login_intent")
                               + _forms("sites.login_direct_target")
                               + _forms("sites.session_entry_intent"))
                if not login_forms:
                    return None
                login = _alternatives(login_forms)
                if _re.fullmatch(login, prefix, _re.IGNORECASE):
                    return action[searches[0].start():]
                from detection_lexicon_seed_codegen import ensure_registered
                ensure_registered()
                opens = _dl.mapping("codegen.affinity.action").get("open", [])
                sites = _dl.mapping("codegen.affinity.object").get("sites", [])
                if not opens or not sites or not session_host:
                    return None
                # Articles/prepositions can precede the site noun, but a
                # personal or exhaustive qualifier must remain goal scope.
                qualifiers = {form.casefold() for form in
                              (_forms("sites.personal_goal_marker")
                               + _forms("sites.goal_scope_quantifier"))}
                noise_forms = [form for form in _forms("sites.goal_noise")
                               if form.casefold() not in qualifiers]
                noise = (rf"(?:{_alternatives(noise_forms)}\s+)*"
                         if noise_forms else "")
                # A bare alias is accepted only directly after the site
                # noun. Extra words, dates, filters or another goal reject
                # the suffix comparison rather than silently losing scope.
                alias = r"[^\W\d_]+(?:[-'][^\W\d_]+)*"
                address = _alternatives([session_host, url.rstrip("/")])
                site = (rf"(?:{_alternatives(sites)}\s+{noise}"
                        rf"(?:{address}|{alias})|{address})")
                preamble = (rf"{_alternatives(opens)}\s+{noise}{site}"
                            rf"(?:\s+{login})?")
                if _re.fullmatch(preamble, prefix, _re.IGNORECASE):
                    return action[searches[0].start():]
            except Exception:  # noqa: BLE001 -- ambiguity preserves the goal
                pass
            return None

        def _search_target_keys(action: str, *, session_prefix: bool = False) -> frozenset[tuple]:
            try:
                import unicodedata as _unicode
                from playwright_sidecar.action_resolver import (
                    goal_is_exhaustive, goal_is_personal, goal_tokens,
                    parse_action,
                )

                parsed = parse_action(action)
                if not (parsed.get("ok")
                        and parsed.get("primitive") == "search"):
                    return frozenset()
                target = _unicode.normalize(
                    "NFKC", str(parsed.get("target") or "")).casefold()
                compact = "".join(ch for ch in target if ch.isalnum())
                keys: set[tuple] = set()
                if compact:
                    keys.add(("compact", compact))
                semantic = tuple(goal_tokens(target))
                if semantic:
                    keys.add(("semantic", semantic,
                              goal_is_exhaustive(target),
                              goal_is_personal(target)))
                if session_prefix:
                    suffix = _session_search_suffix(action)
                    if suffix:
                        keys.update(_search_target_keys(suffix))
                return frozenset(keys)
            except Exception:  # noqa: BLE001 -- deduplica solo se attestabile
                return frozenset()

        existing_search_targets = set().union(*(
            _search_target_keys(action) for action in existing_actions))
        for chunk, hosts in search_hosts.items():
            if hosts - {session_host}:
                continue
            accepted_search_chunks.append(chunk)
            chunk_targets = _search_target_keys(chunk, session_prefix=True)
            if (chunk.lower() in existing_actions
                    or bool(chunk_targets & existing_search_targets)):
                continue
            post_login_acts.append(StepSpec(
                tool="act_sites", args={"action": chunk}))
            existing_actions.add(chunk.lower())
            existing_search_targets.update(chunk_targets)
        if accepted_search_chunks:
            want_read = True
            absorbed_site_search = True

    # Per leggere record da una sezione non basta aprire la sessione: prima
    # bisogna attestare di avere raggiunto il contenitore richiesto. Se il
    # planner non ha emesso una navigazione, recluta act_sites in modalita'
    # fine semantico. La query resta linguaggio naturale; la riduzione bounded
    # avviene dentro l'executor intelligente e il planner non vede nuovi tipi.
    # Consent is a PRECONDITION, not a step: the broker settles it before any
    # action, and an act that names it has no control of its own left to hit.
    # It must not count as the navigation the plan already has, either -
    # otherwise a request that mentions the cookie banner loses the step that
    # would reach what was actually asked for, and the reading lands on
    # whatever page the login left open. Recognition is the resolver's own, so
    # planner and broker answer the question the same way.
    def _e_una_precondizione(step) -> bool:
        azione = str((getattr(step, "args", {}) or {}).get("action") or "")
        if not azione:
            return False
        try:
            from playwright_sidecar.action_resolver import (
                names_privacy_container)
            return bool(names_privacy_container(azione))
        except Exception:  # noqa: BLE001 -- senza resolver non si deduce nulla
            return False

    navigating_acts = [step for step in post_login_acts
                       if not _e_una_precondizione(step)]
    site_tools = {"open_sites", "login_sites", "act_sites", "read_sites"}
    site_source_positions = {pos for pos, step in enumerate(steps, start=1)
                             if getattr(step, "tool", "") in site_tools}
    recovery_goal = ""
    if (want_login and want_read and not navigating_acts
            and not structured_record_request):
        # Recover the goal even if the planner omitted navigation entirely.
        # The site steps below all map to the same canonical read.
        goals = set()
        for pos, step in enumerate(steps, 1):
            if step.tool != "extract_entries":
                continue
            refs = _step_refs(step.args)
            instruction = step.args.get("instruction")
            if (len(refs) == 1 and refs <= site_source_positions
                    and next(iter(refs)) < pos
                    and isinstance(instruction, str) and instruction.strip()):
                goals.add(instruction.strip())
        if len(goals) == 1:
            from detection_lexicon import native_ready_forms

            goal = goals.pop()
            verbs = native_ready_forms("sites.search_action_verb")
            if verbs and not is_goal_navigation_request(goal):
                goal = f"{verbs[0]} {goal}"
            if is_goal_navigation_request(goal):
                recovery_goal = goal
    if (structured_record_request or recovery_goal) and not navigating_acts:
        # Se nel piano si entra con le credenziali, ci si entra per vedere la
        # PROPRIA area: e' il motivo per cui si fa un accesso. Dichiararlo
        # risparmia al pilota di dedurlo da un possessivo nella frase, che in
        # una richiesta ordinaria («mostrami le prenotazioni») non c'e'. E' un
        # fatto del piano, non un indovinello.
        # The goal is the clause that ASKS, not the whole sentence. A compound
        # request carries the site, the consent and the login in the same
        # breath, and handing all of it to the pilot buries the one thing it
        # has to find: measured on turn `b04f266f` (10/9/2026), the pilot got
        # the entire sentence as its goal and never left the landing page.
        chiedenti = [chunk.strip(" ,.;") for chunk in site_clauses
                     if _site_collection_requested(chunk)]
        post_login_acts.append(StepSpec(tool="act_sites", args={
            "action": recovery_goal or (chiedenti[-1] if chiedenti else site_query),
            **({"ambito": "personale"} if want_login else {}),
        }))

    extraction_scopes: dict[int, str] = {}

    def _append_acts(source_steps) -> None:
        from playwright_sidecar.action_resolver import preserve_goal_qualifiers

        # A download saves what a goal reached; it is not a second goal
        # (live ENI 3ad3c108, 2/11/2026: a planned download turned the only
        # navigation goal's completion condition into its own instruction).
        goal_count = sum(
            is_goal_navigation_request(str((getattr(step, "args", {}) or {}).get("action") or ""))
            and not (getattr(step, "args", {}) or {}).get("value_ref")
            and not (getattr(step, "args", {}) or {}).get("dst_dir")
            for step in source_steps)
        for original_act in source_steps:
            original_args = dict(getattr(original_act, "args", {}) or {})
            if structured_record_request:
                action = str(original_args.get("action") or "")
                if not original_args.get("value_ref") and is_goal_navigation_request(action):
                    # A planner summary must not narrow the user's set. The
                    # scope and period come from one associated object phrase;
                    # explicit click/fill operations retain their own scope.
                    scope_source = _scope_for_action(original_args)
                    restored = preserve_goal_qualifiers(
                        query, action,
                        max_words=max(len(action.split()), len(scope_source.split())) + 8,
                        scope_query=scope_source)
                    if restored:
                        original_args["action"] = restored
                    extraction_scopes[len(new_steps) + 1] = scope_source or restored or action
                    # A compound request is not a completion condition for
                    # every individual goal. Keep explicit conditions and
                    # otherwise use each restored goal's own constraints.
                    original_args.setdefault(
                        "done_when", query if goal_count == 1 else restored or action)
                    if want_login:
                        original_args.setdefault("ambito", "personale")
            # Conserva TUTTO cio' che il planner ha dichiarato, non una lista
            # chiusa di tre: ogni campo aggiunto dopo che questa riga e' stata
            # scritta veniva buttato via qui in silenzio — `done_when` e
            # `ambito` non arrivavano mai all'executor, e il fine tornava a
            # essere una stringa sola. Si sostituisce solo il modo in cui la
            # sessione arriva: `from_step` al posto di `session_ids`.
            act_args = {"from_step": len(new_steps)}
            act_args.update({
                chiave: valore for chiave, valore in original_args.items()
                if chiave not in ("from_step", "session_ids")
                and valore is not None})
            new_steps.append(StepSpec(tool="act_sites", args=act_args))

    if want_login:
        original_login = next((s for s in steps
                               if (getattr(s, "tool", "") or "") ==
                               "login_sites"), None)
        login_args = {k: v for k, v in
                      dict(getattr(original_login, "args", {}) or {}).items()
                      if k in ("domain", "form_hint")}
        domain = login_args.get("domain")
        if isinstance(domain, str) and domain.startswith(("http://", "https://")):
            try:
                import urllib.parse as _urlparse
                login_args["domain"] = _urlparse.urlsplit(domain).hostname or ""
            except ValueError:
                login_args.pop("domain", None)
        login_args["from_step"] = len(new_steps)
        new_steps.append(StepSpec(tool="login_sites", args=login_args))

    # Dopo il login esegui le azioni richieste (ricerca, navigazione, ecc.) e
    # leggi infine lo stato risultante. La stessa sequenza e' necessaria per
    # una richiesta strutturata pubblica: extract deve ricevere il testo DOPO
    # l'azione. I turni pubblici non strutturati preservano il vecchio read→act.
    if want_login or structured_record_request:
        _append_acts(post_login_acts)
    if want_read:
        original_read = next((s for s in steps
                              if (getattr(s, "tool", "") or "") ==
                              "read_sites"), None)
        read_args = {k: v for k, v in
                     dict(getattr(original_read, "args", {}) or {}).items()
                     if k in ("include_screenshot", "include_forms")}
        # Il testo + URL sono il risultato predefinito. Lo screenshot resta
        # opt-in: oltre a essere ridondante con un link navigabile, un allegato
        # immagine a monte non deve oscurare un file prodotto a valle.
        read_args.setdefault("include_screenshot", False)
        read_args["from_step"] = len(new_steps)
        new_steps.append(StepSpec(tool="read_sites", args=read_args))
    if not want_login and not structured_record_request:
        _append_acts(post_login_acts)

    # Una richiesta enumerativa sulla pagina richiede un confine strutturato:
    # read_sites produce il blob testuale, extract_entries scopre internamente
    # il piccolo schema (nessun campo/domain nel router), describe_entries lo
    # presenta. `drill_down=False` confina l'estrazione alla pagina autenticata:
    # i link osservati non diventano fetch stateless fuori sessione.
    existing_extract = next((
        step for step in steps
        if (getattr(step, "tool", "") or "") == "extract_entries"
    ), None)
    original_describes = [
        (pos, step) for pos, step in enumerate(steps, start=1)
        if (getattr(step, "tool", "") or "") == "describe_entries"
    ]
    auto_extract = bool(
        structured_record_request and want_read and existing_extract is None)
    site_output_pos = len(new_steps)
    inferred_extract_pos = 0
    canonical_describe_pos = 0
    absorbed_describe_positions: set[int] = set()
    if auto_extract:
        inferred_extract_pos = len(new_steps) + 1
        new_steps.append(StepSpec(tool="extract_entries", args={
            "from_step": site_output_pos,
            "instruction": query,
            "drill_down": False,
            # Each page is bounded; the collection's total is not: reaching
            # an unrequested total stopped reading the remaining pages.
            "max_per_text": _SITES_COLLECTION_EXTRACT_CAP,
        }))
        original_describe = original_describes[0][1] \
            if original_describes else None
        describe_args = dict(
            getattr(original_describe, "args", {}) or {})
        describe_args.pop("entries", None)
        describe_args["from_step"] = inferred_extract_pos
        # Una richiesta di collezione vuole i record, non una sintesi lossy.
        # `compact` su data_kind=entries usa il renderer deterministico di
        # describe_entries: una riga per record e tutti i campi non vuoti.
        describe_args["style"] = "compact"
        describe_args.setdefault("context", query)
        describe_args["data_kind"] = "entries"
        canonical_describe_pos = len(new_steps) + 1
        new_steps.append(StepSpec(
            tool="describe_entries", args=describe_args,
            # Deve produrre anche la risposta onesta a zero record; saltarlo
            # lascerebbe il final_message senza uno step risolvibile.
            if_prev_entries_nonempty=False,
        ))
        absorbed_describe_positions = {
            pos for pos, _step in original_describes}

    # La catena Sites e' un PRODUTTORE, non un terminale obbligatorio. Conserva
    # trasformazioni e sink successivi (extract, spreadsheet, send, ...),
    # rimappandoli sul `read_sites` canonico. Prima questa ricostruzione li
    # scartava tutti: una richiesta «leggi dal sito e crea un foglio» terminava
    # quindi con la sola sintesi della pagina.
    canonical_pos = len(new_steps)
    web_tools = {"find_urls", "read_urls_html", "read_urls_pdf", "get_urls"}
    absorbed_web_positions: set[int] = set()
    # Follow the original dependency graph once in execution order. An
    # autonomous URL/query starts a separate source and its consumers stay.
    for pos, step in enumerate(steps, start=1):
        if getattr(step, "tool", "") not in web_tools:
            continue
        args = dict(getattr(step, "args", {}) or {})
        if any(args.get(key) for key in ("seed_urls", "urls", "url")):
            continue
        own_query = args.get("search_query") or args.get("query")
        if own_query:
            # A planner can restate the same authenticated search in a
            # crawler's argument. Absorb only that exact canonical goal;
            # different categories/years and independent queries stay.
            if getattr(step, "tool", "") != "find_urls" or not absorbed_site_search:
                continue
            from playwright_sidecar.action_resolver import goal_tokens
            wanted = frozenset(goal_tokens(str(own_query)))
            if not wanted or not any(
                    wanted == frozenset(goal_tokens(chunk))
                    for chunk in accepted_search_chunks):
                continue
            absorbed_web_positions.add(pos)
            site_source_positions.add(pos)
            continue
        source = args.get("from_step")
        # A web tool with no URL, query or source has no input of its own: in
        # a site collection that does not also ask the open web, it stands
        # for the authenticated reading (live turn e00904729e2e4f26).
        if ((type(source) is int and source in site_source_positions
             and source < pos)
                or (source is None
                    and (absorbed_site_search or structured_record_request)
                    and not external_site_search
                    and not _dl_match("sites.external_search_scope", query))):
            absorbed_web_positions.add(pos)
            site_source_positions.add(pos)

    # A reader of what a dropped act saved has no input of its own: what it
    # stood for is the chain's own output (live Fineco 2392b7a6, 3/11/2026:
    # the download was dropped, read_files of the saved file kept no paths
    # and the sheet after it got no rows).
    dropped_positions = {pos for pos, step in enumerate(steps, start=1)
                         if any(step is act for act in dropped_acts)}
    orphan_readers: set[int] = set()
    if dropped_positions:
        import naming_grammar as _ng
        from compound_decomposer import PRODUCER_VERBS
        for pos, step in enumerate(steps, start=1):
            parsed = _ng.parse_name(getattr(step, "tool", "") or "")
            refs = _step_refs(getattr(step, "args", {}) or {})
            if (parsed and parsed.verb in PRODUCER_VERBS
                    and refs and refs <= dropped_positions):
                orphan_readers.add(pos)

    preserved: list[tuple[int, object]] = []
    finals: list[tuple[int, object]] = []
    idx_map: dict[int, int] = {}
    for old_pos, step in enumerate(steps, start=1):
        tool = (getattr(step, "tool", "") or "")
        if tool == "final_answer":
            finals.append((old_pos, step))
        elif old_pos in absorbed_describe_positions:
            idx_map[old_pos] = canonical_describe_pos
        elif (tool in site_tools or old_pos in absorbed_web_positions
              or old_pos in orphan_readers):
            # Nell'inserzione automatica i consumer a valle devono vedere i
            # record, non il blob di read_sites. L'extract stesso e' gia' stato
            # costruito manualmente sul producer raw e non passa da idx_map.
            idx_map[old_pos] = (inferred_extract_pos
                                if auto_extract else site_output_pos)
        else:
            preserved.append((old_pos, step))
    for offset, (old_pos, _step) in enumerate(preserved, start=1):
        idx_map[old_pos] = canonical_pos + offset
    if not auto_extract:
        # The planner's own extract holds the records an orphan reader stood
        # for; the raw page text would fill a sheet with one row of prose.
        for reader_pos in orphan_readers:
            extract_pos = next((
                old_pos for old_pos, step in preserved
                if old_pos < reader_pos
                and (getattr(step, "tool", "") or "") == "extract_entries"
                and _step_refs(getattr(step, "args", {}) or {})
                <= site_source_positions), 0)
            if extract_pos:
                idx_map[reader_pos] = idx_map[extract_pos]
    final_pos = canonical_pos + len(preserved) + 1
    for old_pos, _step in finals:
        idx_map[old_pos] = final_pos

    for _old_pos, step in preserved:
        original_args = dict(getattr(step, "args", {}) or {})
        remapped_args = _remap_step_refs(original_args, idx_map)
        if (structured_record_request and want_read
                and (getattr(step, "tool", "") or "") == "extract_entries"):
            # The planner's own extract reads the same collection as the
            # inferred one: a page holds many records, not the default 20.
            remapped_args.setdefault("max_per_text", _SITES_COLLECTION_EXTRACT_CAP)
            # A total the request does not state is not the person's limit
            # (live Fineco f04f9aa3, 3/11/2026: an invented 100 stopped the
            # reading of a longer list).
            total = remapped_args.get("max_total")
            if total is not None and not re.search(
                    rf"(?<!\d){re.escape(str(total))}(?!\d)", query or ""):
                remapped_args.pop("max_total")
        if auto_extract and original_args.get("from_step") in absorbed_describe_positions:
            # from_step consumes the row payload; describe has only text.
            # Explicit ${stepN.summary} references retain their text producer.
            remapped_args["from_step"] = inferred_extract_pos
        new_steps.append(StepSpec(
            tool=step.tool,
            args=remapped_args,
            if_prev_entries_nonempty=step.if_prev_entries_nonempty,
        ))
    if finals:
        step = finals[0][1]
        new_steps.append(StepSpec(
            tool=step.tool,
            args=_remap_step_refs(dict(getattr(step, "args", {}) or {}), idx_map),
            if_prev_entries_nonempty=step.if_prev_entries_nonempty,
        ))
    if extraction_scopes:
        for position, _, navigation, _ in _site_record_routes(new_steps):
            scope = extraction_scopes.get(navigation)
            if scope:
                new_steps[position - 1].args["instruction"] = scope
    final_message = _remap_step_refs(
        getattr(framework, "final_message", ""), idx_map)
    if auto_extract and not preserved:
        # Funziona anche con output_policy disabilitata: la risposta terminale
        # presenta i record se non c'e' un consumatore successivo. Un foglio
        # o un altro risultato a valle conserva invece il proprio riferimento.
        final_message = f"${{step{canonical_describe_pos}.summary}}"
    return Framework(
        steps=new_steps,
        fillers=getattr(framework, "fillers", {}) or {},
        final_message=final_message,
    )


def _normalize_document_report_pipeline(framework: Framework, intent,
                                        query: str,
                                        catalog: Optional[list]) -> Framework:
    """Normalizza un workflow documentale compound in una sola dataflow.

    Trigger strutturale stretto: sorgente file + estrazione + sink tabellare
    con colonne dichiarate + archivio. In questa classe i piani LLM lunghi
    tendevano a ramificare su producer indipendenti e a perdere il carrier
    ``entries``. La forma canonica mantiene una sola provenienza e applica
    create-only a ogni mutazione. Nessun delete/move e quindi nessun consenso
    preventivo e' necessario; una collisione fallisce chiusa.
    """
    try:
        from compound_decomposer import derive_extract_fields, derive_sink_fields
        observed_tools = {
            (getattr(step, "tool", "") or "")
            for step in (getattr(framework, "steps", None) or [])
        }
        # This normalizer owns document-only workflows.  Absorbing a mixed
        # source plan here would silently discard mail/calendar/contact
        # producers before the multi-source normalizer can reconcile them.
        if observed_tools & {"read_messages", "read_events", "find_contacts"}:
            return framework
        actions = [a for a in (getattr(intent, "actions", None) or [])
                   if isinstance(a, dict)]
        verbs = {(a.get("verb") or "").lower() for a in actions}
        objects = {(a.get("object") or "").lower() for a in actions}
        sink_fields = derive_sink_fields(query)
        # Chat/UI clients may preserve pasted text as a Markdown blockquote.
        # Quote markers are presentation syntax, not semantic tokens: remove
        # only line-leading markers and collapse whitespace before closed
        # clause detection.  Keep the original query for report context.
        semantic_query = re.sub(r"(?m)^\s*>\s?", "", query or "")
        semantic_query = re.sub(r"\s+", " ", semantic_query).strip()
        ql = semantic_query.casefold()
        lexicon = _reconciliation_lex.load()
        if lexicon is None:
            return framework
        logical_dedup = lexicon.matches_gate("logical_dedup", ql)
        if not ({"extract", "compress"} <= verbs
                and verbs & {"create", "write"}
                and "files" in objects
                and len(sink_fields) >= 2
                and "move" not in verbs
                and ("delete" not in verbs or logical_dedup)):
            return framework
        names = catalog_names(catalog)
        required = {
            "find_files", "filter_entries", "read_files", "sort_entries",
            "describe_entries", "create_dirs", "write_files",
            "create_files_spreadsheet", "compress_files",
        }
        if not required <= names:
            return framework
        steps = list(getattr(framework, "steps", None) or [])
        finder = next((step for step in steps
                       if (step.tool or "") == "find_files"
                       and (step.args or {}).get("base_path")), None)
        if finder is None:
            return framework

        # Sorgente: conserva solo selettori filesystem/provider reali del
        # primo finder, mai entries/materializzazioni di un ramo parallelo.
        allowed_find = {
            "base_path", "pattern", "patterns", "recursive", "max_results",
            "max_depth", "case_sensitive", "client",
        }
        find_args = {key: value for key, value in dict(finder.args or {}).items()
                     if key in allowed_find}
        find_args.setdefault("recursive", True)

        old_filter = next((step for step in steps
                           if (step.tool or "") == "filter_entries"), None)
        filter_args = dict(getattr(old_filter, "args", None) or {})
        filter_args.pop("entries", None)
        # ``find_files`` espone due tassonomie distinte: ``type`` descrive
        # l'oggetto filesystem (file/dir/symlink), mentre ``kind`` descrive il
        # contenuto (document/text/binary/...).  Un proposer puo' confonderle
        # e produrre kind="file": il filtro e' sintatticamente valido ma
        # elimina ogni PDF/DOCX/XLSX.  In questo workflow il finder ha gia'
        # ristretto le estensioni; l'unico vincolo strutturale utile e' quindi
        # type="file".
        if filter_args.get("kind") == "file":
            filter_args.pop("kind", None)
            filter_args["type"] = "file"
        # I risultati sono volutamente creati sotto la cartella sorgente. Un
        # secondo run non deve reingerire il proprio XLSX (o quelli dei run
        # precedenti), altrimenti il report cresce ricorsivamente e il dedup
        # misura anche artefatti Metnos. Il filtro temporale resta sui campi
        # dedicati mtime_*; usiamo il predicato generico solo quando era vuoto
        # o conteneva il placeholder temporale ormai sostituito dal resolver.
        temporal_aliases = frozenset(
            form.casefold() for form in lexicon.temporal["modified_time"]
        )
        where_field = str(filter_args.get("where_field") or "").casefold()
        if not where_field or where_field in temporal_aliases:
            for key in (
                    "where_value", "where_in", "where_not_in",
                    "where_starts_with", "where_contains", "where_glob"):
                filter_args.pop(key, None)
            filter_args.update({
                "where_field": "path",
                "where_regex": (
                    r"^(?!.*[\\/]Risultati_Metnos_[^\\/]+(?:[\\/]|$)).*$"
                ),
            })
        filter_args["from_step"] = 1

        old_reader = next((step for step in steps
                           if (step.tool or "") == "read_files"), None)
        read_args = {key: value for key, value in
                     dict(getattr(old_reader, "args", None) or {}).items()
                     if key in {"client", "max_files"}}
        read_args.update({"from_step": 2, "parse": "auto",
                          "deduplicate_content": logical_dedup})

        semantic_fields = derive_extract_fields(query)
        # A request to audit contradictions needs comparison dimensions that
        # may not be named in the requested output columns.  Keep them as
        # internal extraction fields (the spreadsheet sink remains strictly
        # clause-scoped below) so document variants can be compared on common
        # business facts, not only on amount/date.
        contradiction_audit_fields = []
        if lexicon.matches_gate("contradiction", ql):
            contradiction_audit_fields = [
                lexicon.audit[canonical][0]
                for canonical in ("supplier", "status")
            ]
        extract_fields: list[str] = []
        all_extract_fields = (
            list(semantic_fields) + list(sink_fields)
            + ["content_hash", "file_type", "readable"]
        )
        for field in all_extract_fields:
            if field and field not in extract_fields:
                extract_fields.append(field)
        extract_args = {
            "from_step": 3,
            "fields": extract_fields,
            "instruction": query,
            "max_per_text": 20,
            "drill_down": False,
        }
        if contradiction_audit_fields:
            extract_args["audit_fields"] = contradiction_audit_fields

        old_sort = next((step for step in steps
                         if (step.tool or "") == "sort_entries"), None)
        proposed_sort = dict(getattr(old_sort, "args", None) or {}).get("by")
        sort_by = (proposed_sort if proposed_sort in extract_fields else
                   (semantic_fields[0] if semantic_fields else sink_fields[0]))
        result_dir = "${step1.metadata.base_path}/Risultati_Metnos_${RUNTIME:turn_id}"
        canonical = [
            StepSpec(tool="find_files", args=find_args),
            StepSpec(tool="filter_entries", args=filter_args),
            StepSpec(tool="read_files", args=read_args),
            StepSpec(tool="extract_entries", args=extract_args),
            StepSpec(tool="sort_entries", args={
                "from_step": 4, "by": sort_by, "desc": False}),
            StepSpec(tool="describe_entries", args={
                "from_step": 5, "style": "by_relevance", "context": query,
                "data_kind": "entries", "format": "markdown",
                "max_tokens": 1200}),
            StepSpec(tool="create_dirs", args={
                "paths": [result_dir], "parents": True, "exist_ok": False}),
            StepSpec(tool="write_files", args={
                "path": "${step7.results.0.path}/riepilogo.md",
                "content": "${step6.summary}", "mode": "fail_if_exists",
                "client": "local"}),
            StepSpec(tool="create_files_spreadsheet", args={
                "from_step": 5, "columns": list(sink_fields),
                "path": "${step7.results.0.path}/dati_estratti.xlsx",
                "title": "dati_estratti", "client": "local"}),
            StepSpec(tool="find_files", args={
                "base_path": "${step7.results.0.path}",
                "patterns": ["riepilogo.md", "dati_estratti.xlsx"],
                "recursive": False, "client": "local"}),
            StepSpec(tool="compress_files", args={
                "from_step": 10,
                "dest": "${step7.results.0.path}/risultati.zip",
                "format": "zip"}),
            StepSpec(tool="final_answer", args={}),
        ]
        from messages import get as _msg
        normalized = Framework(
            steps=canonical, fillers=dict(getattr(framework, "fillers", {}) or {}),
            final_message=_msg(
                "MSG_DOCUMENT_REPORT_RECEIPT",
                directory="${step7.results.0.path}",
                rows="${step9.results.0.rows}",
                archive="${step11.results.0.path}",
            ),
        )
        if normalized.to_dict() != framework.to_dict():
            log.info("[document_report] pipeline canonicale applicata: %s",
                     [step.tool for step in canonical])
        return normalized
    except Exception as ex:
        log.warning("normalize_document_report_pipeline noop: %r", ex)
        return framework


def _normalize_multisource_entity_report_pipeline(
        framework: Framework, intent, query: str,
        catalog: Optional[list]) -> Framework:
    """Canonical reconciliation for three-or-more heterogeneous sources.

    Supported source families are deliberately capability-based rather than
    query-specific: local/remote files, messages, calendar events and address
    book contacts.  Every observed source is transformed independently into a
    shared record schema before merge.  All durable outputs consume the same
    sorted carrier, use a per-turn create-only directory, and the archive is
    built only from the report and spreadsheet just created.
    """
    try:
        from compound_decomposer import derive_sink_fields
        from ordering_clause import detect as detect_ordering
        from .types import StepSpec

        steps = list(getattr(framework, "steps", None) or [])
        tools = {(getattr(step, "tool", "") or "") for step in steps}
        finder = next((step for step in steps
                       if (step.tool or "") == "find_files"
                       and (step.args or {}).get("base_path")), None)
        reader = next((step for step in steps
                       if (step.tool or "") == "read_files"), None)
        mail = next((step for step in steps
                     if (step.tool or "") == "read_messages"), None)
        events = next((step for step in steps
                       if (step.tool or "") == "read_events"), None)
        contacts = next((step for step in steps
                         if (step.tool or "") == "find_contacts"), None)
        source_count = sum((
            finder is not None and reader is not None,
            mail is not None,
            events is not None,
            contacts is not None,
        ))
        if source_count < 3:
            return framework
        lexicon = _reconciliation_lex.load()
        if lexicon is None:
            return framework
        if not ("compress_files" in tools
                and ("create_files_spreadsheet" in tools
                     or lexicon.matches_gate("spreadsheet", query or ""))):
            return framework
        forbidden = {
            tool for tool in tools
            if (tool.startswith(("send_", "delete_", "move_", "update_", "set_"))
                or tool in {"create_events", "write_events", "create_contacts",
                            "write_contacts"})
        }
        if forbidden:
            return framework
        # Chat/UI clients may preserve pasted text as a Markdown blockquote.
        # Presentation markers must not split a semantic clause across lines.
        semantic_query = re.sub(r"(?m)^\s*>\s?", "", query or "")
        semantic_query = re.sub(r"\s+", " ", semantic_query).strip()
        ql = semantic_query.casefold()
        if not lexicon.matches_gate("analysis", ql):
            return framework

        names = catalog_names(catalog)
        required = {
            "extract_entries", "compare_lists", "sort_entries",
            "describe_entries", "create_dirs", "write_files",
            "create_files_spreadsheet", "find_files", "compress_files",
        }
        for producer in (reader, mail, events, contacts):
            if producer is not None:
                required.add(producer.tool)
        if not required <= names:
            return framework

        sink_fields = derive_sink_fields(query)
        default_sheet_fields = lexicon.surfaces(
            _reconciliation_lex.MULTISOURCE_DEFAULT_FIELD_IDS
        )
        sheet_fields = list(dict.fromkeys(
            field for field in (sink_fields or default_sheet_fields) if field))
        if len(sheet_fields) < 2:
            sheet_fields = default_sheet_fields
        # User-facing spreadsheet headers may legitimately be plural because
        # reconciliation preserves several source domains/origins.  Extraction
        # and merge, however, own one canonical singular field for each
        # concept.  Do not ask the LLM for parallel plural fields: they become
        # empty competitors of the populated canonical values at the sink.
        record_sink_fields = [
            lexicon.record_field(field)
            for field in sheet_fields
        ]
        conflict_field = lexicon.surface("conflict")
        entity_field = lexicon.surface("entity")
        type_field = lexicon.surface("type")
        normalized_value_field = lexicon.surface("normalized_value")
        original_value_field = lexicon.surface("original_value")
        project_field = lexicon.surface("project")
        organization_field = lexicon.surface("organization")
        role_field = lexicon.surface("role")
        email_field = lexicon.surface("email")
        phone_field = lexicon.surface("phone")
        amount_field = lexicon.surface("amount")
        deadline_field = lexicon.surface("deadline")
        decision_field = lexicon.surface("decision")
        status_field = lexicon.surface("status")
        origin_field = lexicon.surface("origin")
        responsible_field = lexicon.surface("responsible")
        domain_field = lexicon.surface("domain")
        duplicates_field = lexicon.surface("duplicates")
        common_fields = list(dict.fromkeys([
            *lexicon.surfaces(
                _reconciliation_lex.MULTISOURCE_COMMON_FIELD_IDS
            ),
            *[field for field in record_sink_fields
              if field != conflict_field],
        ]))
        extract_instruction = (
            "Per ciascuna sorgente estrai record separati per persone, "
            "organizzazioni, progetti, ruoli, recapiti, importi, scadenze, "
            "decisioni e impegni realmente citati. Normalizza nomi, email, "
            "telefoni, date, valute e stati. Il campo entità identifica il "
            "soggetto o fatto specifico, mai una label generica. Quando "
            "importo, scadenza, decisione, stato o responsabile sono "
            "associati esplicitamente a un progetto o impegno, mantienili "
            "nello stesso record del soggetto: non trasformarli in entità "
            "autonome. Usa la stessa entità e lo stesso tipo per lo stesso "
            "soggetto citato in sorgenti diverse. Non confrontare sorgenti "
            "e non creare output."
        )
        extraction_base = {
            "fields": common_fields,
            "instruction": extract_instruction,
            "max_per_text": 12,
            "max_total": 5000,
            "max_sources": 1000,
            "drill_down": False,
        }

        canonical: list[StepSpec] = []
        source_positions: list[tuple[str, int]] = []
        scope_relevance_terms: list[str] = []

        def append_step(tool: str, args: dict) -> int:
            canonical.append(StepSpec(tool=tool, args=args))
            return len(canonical)

        if finder is not None and reader is not None:
            allowed_find = {
                "base_path", "pattern", "patterns", "recursive",
                "max_results", "max_depth", "case_sensitive", "client",
            }
            find_args = {
                key: value for key, value in dict(finder.args or {}).items()
                if key in allowed_find
            }
            find_args.setdefault("recursive", True)
            scope_path = str(find_args.get("base_path") or "")
            scope_leaf = re.split(r"[/\\]+", scope_path.rstrip("/\\"))[-1]
            scope_tokens = re.findall(r"[\wÀ-ÿ@.+-]+", scope_leaf)
            generic_scope_tokens = {
                "documenti", "documents", "document", "progetto", "project",
                "cartella", "folder", "files", "file",
            }
            scope_relevance_terms = list(dict.fromkeys([
                scope_leaf,
                *[token for token in scope_tokens
                  if len(token) >= 4
                  and token.casefold() not in generic_scope_tokens],
            ]))
            file_find_pos = append_step("find_files", find_args)
            read_args = {
                key: value for key, value in dict(reader.args or {}).items()
                if key in {"client", "max_files"}
            }
            read_args.update({
                "from_step": file_find_pos,
                "parse": "auto",
                "deduplicate_content": True,
            })
            source_positions.append(("files", append_step("read_files", read_args)))

        if mail is not None:
            mail_allowed = {
                "account", "folder", "max_results", "unseen_only",
                "time_window", "since", "before", "from_contains",
                "subject_contains", "body_contains", "max_total",
                "page_size", "via_channel", "client",
            }
            mail_args = {
                key: value for key, value in dict(mail.args or {}).items()
                if key in mail_allowed
            }
            mail_args.setdefault("account", "all")
            mail_args.setdefault("max_total", 500)
            mail_args.setdefault("page_size", 100)
            source_positions.append((
                "email", append_step("read_messages", mail_args)))

        if events is not None:
            event_allowed = {
                "time_window", "start", "end", "top_k", "calendar_id",
                "client",
            }
            event_args = {
                key: value for key, value in dict(events.args or {}).items()
                if key in event_allowed
            }
            event_args.setdefault("top_k", 500)
            source_positions.append((
                "calendar", append_step("read_events", event_args)))

        if contacts is not None:
            contact_args = {
                key: value for key, value in dict(contacts.args or {}).items()
                if key in {"query", "max_results", "client"}
            }
            contact_args.setdefault("query", "")
            # In this pipeline the address book is a reference registry.  The
            # provider contract documents the empty query as "all contacts";
            # a planner-emitted universal wildcard is a literal substring for
            # find_contacts and otherwise returns only names containing '*'.
            if str(contact_args.get("query") or "").strip() in {"*", "**"}:
                contact_args["query"] = ""
            contact_args.setdefault("max_results", 1000)
            source_positions.append((
                "contacts", append_step("find_contacts", contact_args)))

        extracted_positions: list[int] = []
        file_extract_position: int | None = None
        for domain, producer_position in source_positions:
            if domain == "contacts":
                contact_fields = list(common_fields)
                args = {
                    "from_step": producer_position,
                    "fields": contact_fields,
                    "max_sources": 1000,
                    "max_total": 1000,
                    "drill_down": False,
                    "structured_map": {
                        entity_field: ["name", "id"],
                        normalized_value_field: ["name", "id"],
                        original_value_field: ["name", "id"],
                        email_field: "emails",
                        phone_field: "phones",
                    },
                    "structured_defaults": {type_field: "contatto"},
                }
            else:
                args = {**extraction_base, "from_step": producer_position}
                if domain != "files" and file_extract_position is not None:
                    # Il corpus file è la sorgente-ancora circoscritta dalla
                    # query. I producer voluminosi vengono prefiltrati sulle
                    # entità già osservate prima di spendere chiamate LLM.
                    args.update({
                        "relevance_entries": (
                            f"${{step{file_extract_position}.entries}}"),
                        "relevance_fields": [
                            entity_field, project_field, organization_field,
                            email_field, phone_field,
                        ],
                        "relevance_terms": scope_relevance_terms,
                    })
            extract_position = append_step("extract_entries", args)
            extracted_positions.append(extract_position)
            if domain == "files":
                file_extract_position = extract_position

        merge_position = append_step("compare_lists", {
            "entries_lists": [
                f"${{step{position}.entries}}"
                for position in extracted_positions
            ],
            "dedup_key": [entity_field, type_field, normalized_value_field],
            "cross_domain_key": entity_field,
            "domain_field": domain_field,
            "cross_match_fields": [
                type_field, normalized_value_field, email_field, phone_field,
                deadline_field, amount_field,
            ],
            "merge_fields": [origin_field, domain_field, duplicates_field],
            "conflict_fields": [
                organization_field, role_field, email_field, phone_field,
                amount_field, deadline_field, decision_field, status_field,
                responsible_field,
            ],
            "conflict_field": conflict_field,
            "reconcile_within_domains": ["files"],
            "drop_unmatched_domains": ["contacts"],
            # A small model may atomize source-level amount/deadline/state
            # facts even when the text associates all of them with one
            # project.  Coalesce only when that source has exactly one
            # declared subject; ambiguous multi-subject sources stay intact.
            "coalesce_source_facts": True,
            "source_field": origin_field,
            "type_field": type_field,
            "subject_types": ["progetto", "project", "impegno", "commitment"],
            "coalesce_fields": [
                organization_field, amount_field, deadline_field,
                decision_field, status_field, responsible_field,
            ],
        })
        deadline_position = append_step("sort_entries", {
            "from_step": merge_position,
            "by": deadline_field,
            "desc": False,
            "value_type": "date",
        })
        ordering = detect_ordering(semantic_query) or {}
        conflict_severity_requested = lexicon.matches_gate(
            "conflict_severity", ql,
        )
        primary = ("_conflict_count" if conflict_severity_requested else
                   str(ordering.get("key_text") or organization_field))
        primary_id = lexicon.canonical_field(primary)
        primary = (
            lexicon.surface(primary_id) if primary_id is not None else primary
        )
        if primary != "_conflict_count" and primary not in common_fields:
            primary = organization_field
        if primary == deadline_field:
            sorted_position = deadline_position
        else:
            sorted_position = append_step("sort_entries", {
                "from_step": deadline_position,
                "by": primary,
                "desc": (True if primary == "_conflict_count" else
                         bool(ordering.get("desc", False))),
                "value_type": "auto",
            })
        report_position = append_step("describe_entries", {
            "from_step": sorted_position,
            "style": "compact",
            "context": query,
            "data_kind": "entries",
            "format": "markdown",
            # Severity is a ranking criterion, not a user-visible grouping
            # dimension.  The technical key remains hidden from the report.
            "group_by": "" if primary == "_conflict_count" else primary,
        })

        old_directory = next((step for step in steps
                              if (step.tool or "") == "create_dirs"), None)
        old_paths = ((old_directory.args or {}).get("paths")
                     if old_directory is not None else None)
        base_directory = (old_paths[0] if isinstance(old_paths, list)
                          and old_paths and isinstance(old_paths[0], str)
                          else "Documenti/Verifica Metnos")
        base_directory = base_directory.rstrip("/\\")
        if "${RUNTIME:turn_id}" in base_directory:
            result_dir = base_directory
        else:
            result_dir = base_directory + "/Run_${RUNTIME:turn_id}"
        sink_client = ((old_directory.args or {}).get("client")
                       if old_directory is not None else None) or "local"
        directory_position = append_step("create_dirs", {
            "paths": [result_dir], "parents": True, "exist_ok": False,
            "client": sink_client,
        })
        # Stable technical artifact names are not inferred from the query
        # language.  The user-facing receipt is resolved by the i18n store.
        report_name = "riepilogo.md"
        sheet_name = "dati_estratti.xlsx"
        archive_name = "risultati.zip"
        coverage_lines = []
        for (domain, producer_position), extract_position in zip(
                source_positions, extracted_positions):
            if domain == "contacts":
                coverage_lines.append(
                    f'{{"source":"{domain}","used":"'
                    f'${{step{producer_position}.used}}","available":"'
                    f'${{step{producer_position}.available_total}}",'
                    f'"normalized":"${{step{extract_position}.used}}"}}'
                )
                continue
            coverage_lines.append(
                f'{{"source":"{domain}","selected":"'
                f'${{step{extract_position}.selected_source_total}}",'
                f'"input":"${{step{extract_position}.input_source_total}}",'
                f'"produced":"${{step{extract_position}.used}}"}}'
            )
        report_content = (
            "# metnos.reconciliation-evidence/1\n\n```json\n"
            + '{"sources":[' + ",".join(coverage_lines) + '],'
            + f'"conflicts":"${{step{merge_position}.conflicts}}",'
            + '"dropped_unmatched":"'
            + f'${{step{merge_position}.dropped_unmatched}}"}}\n```\n\n'
            + f"${{step{report_position}.summary}}"
        )
        append_step("write_files", {
            "path": f"${{step{directory_position}.results.0.path}}/{report_name}",
            "content": report_content,
            "mode": "fail_if_exists",
            "client": sink_client,
        })
        append_step("create_files_spreadsheet", {
            "from_step": sorted_position,
            "columns": sheet_fields,
            "path": f"${{step{directory_position}.results.0.path}}/{sheet_name}",
            "title": "reconciliation",
            "client": sink_client,
        })
        outputs_position = append_step("find_files", {
            "base_path": f"${{step{directory_position}.results.0.path}}",
            "patterns": [report_name, sheet_name],
            "recursive": False,
            "client": sink_client,
        })
        archive_position = append_step("compress_files", {
            "from_step": outputs_position,
            "dest": f"${{step{directory_position}.results.0.path}}/{archive_name}",
            "format": "zip",
        })
        append_step("final_answer", {})

        from messages import get as _msg
        final_message = _msg(
            "MSG_DOCUMENT_REPORT_RECEIPT",
            directory=f"${{step{directory_position}.results.0.path}}",
            rows=f"${{step{sorted_position}.count}}",
            archive=f"${{step{archive_position}.results.0.path}}",
        )
        normalized = Framework(
            steps=canonical,
            fillers=dict(getattr(framework, "fillers", {}) or {}),
            final_message=final_message,
            runtime_step_cap=len(canonical),
        )
        if normalized.to_dict() != framework.to_dict():
            log.info("[multisource_entity_report] canonical pipeline applied: %s",
                     [step.tool for step in canonical])
        return normalized
    except Exception as ex:
        log.warning("normalize_multisource_entity_report_pipeline noop: %r", ex)
        return framework


def _semantic_query_text(query: str) -> str:
    """Remove Markdown quote presentation without changing comparisons.

    HTTP clients can preserve a quoted multi-line prompt or flatten it before
    deterministic guards run.  Once a query is known to be a Markdown quote,
    standalone ``>`` tokens are presentation, including the flattened ones.
    An ordinary query such as ``importo > 100`` is left untouched.
    """
    raw = str(query or "")
    markdown_quote = bool(re.search(r"(?m)^\s*>", raw))
    if markdown_quote:
        raw = re.sub(r"(?<!\S)>(?=\s|$)\s*", "", raw)
    return re.sub(r"\s+", " ", raw).strip()


def _message_event_focus_terms(query: str) -> list[str]:
    """Extract an explicit bounded subject list from a reconciliation clause.

    This is intentionally narrower than generic keyword extraction.  A broad
    mail/calendar report ("all commitments in both domains") must keep full
    recall, while "commitments related to A, B or C" declares a real source
    scope that can be applied before any LLM call.  The returned phrases stay
    intact; ``extract_entries`` owns Unicode normalization and word-boundary
    matching.
    """
    semantic_query = _semantic_query_text(query)
    if not semantic_query:
        return []
    from detection_lexicon_seed_routing import forms, regexes

    match = next((match for pattern in regexes("routing.message_event.focus")
                  if (match := pattern.search(semantic_query)) is not None
                  and match.lastindex), None)
    if not match:
        return []
    clause = (match.group(1) or "").strip(" :,-")
    separators = regexes("routing.message_event.separator")
    separator_spans = sorted(
        ((match.start(), match.end())
         for pattern in separators for match in pattern.finditer(clause)),
        key=lambda span: (span[0], -(span[1] - span[0])),
    )
    parts: list[str] = []
    cursor = 0
    for start, end in separator_spans:
        if start < cursor:
            continue
        parts.append(clause[cursor:start])
        cursor = end
    parts.append(clause[cursor:])
    articles = regexes("routing.message_event.article")
    generic = {form.casefold() for form in
               forms("routing.message_event.generic")}
    terms: list[str] = []
    seen: set[str] = set()
    for part in parts:
        term = part
        for article in articles:
            term = article.sub("", term)
        term = term.strip(" :,-")
        folded = term.casefold()
        if (not term or len(term) > 100 or folded in generic
                or folded in seen):
            continue
        seen.add(folded)
        terms.append(term)
    return terms[:32]


def _normalize_message_event_report_pipeline(framework: Framework, intent,
                                              query: str,
                                              catalog: Optional[list]) -> Framework:
    """Canonical cross-domain mail/calendar analysis with durable outputs.

    This deliberately triggers from both the requested shape and the observed
    producers.  It cannot turn a single-domain request into a cross-domain one,
    and it never introduces an outbound or calendar mutation.  The common
    schema is owned here so extraction, merge, report and spreadsheet cannot
    silently drift to incompatible fields.
    """
    try:
        from compound_decomposer import derive_sink_fields
        from .types import StepSpec

        steps = list(getattr(framework, "steps", None) or [])
        tools = {(getattr(step, "tool", "") or "") for step in steps}
        if tools & {"read_files", "find_contacts"}:
            return framework
        if not {"read_messages", "read_events"} <= tools:
            return framework
        lexicon = _reconciliation_lex.load()
        if lexicon is None:
            return framework
        if not ("create_files_spreadsheet" in tools
                or lexicon.matches_gate("spreadsheet", query or "")):
            return framework
        # A report normalizer must never absorb a genuinely mutating request.
        # Negative clauses such as "non inviare" do not create such a tool, so
        # checking the executable plan is both narrower and negation-safe.
        forbidden = {
            tool for tool in tools
            if (tool.startswith(("send_", "delete_", "move_", "update_"))
                or tool in {"create_events", "write_events", "set_events"})
        }
        if forbidden:
            return framework

        semantic_query = _semantic_query_text(query)
        ql = semantic_query.casefold()
        if not lexicon.matches_gate("analysis", ql):
            return framework

        focus_terms = _message_event_focus_terms(query)
        wants_archive = lexicon.matches_gate("archive", ql)
        focused_reconciliation = bool(focus_terms) or lexicon.matches_gate(
            "focused", ql,
        )

        names = catalog_names(catalog)
        required = {
            "read_messages", "read_events", "extract_entries",
            "compare_lists", "sort_entries", "describe_entries",
            "create_dirs", "write_files", "create_files_spreadsheet",
        }
        if wants_archive:
            required.update({"find_files", "compress_files"})
        if not required <= names:
            return framework

        old_mail = next(step for step in steps
                        if (step.tool or "") == "read_messages")
        old_events = next(step for step in steps
                          if (step.tool or "") == "read_events")
        mail_allowed = {
            "account", "folder", "max_results", "unseen_only", "time_window",
            "since", "before", "from_contains", "subject_contains",
            "body_contains", "max_total", "page_size", "via_channel", "client",
        }
        event_allowed = {
            "time_window", "start", "end", "top_k", "calendar_id", "client",
        }
        mail_args = {
            key: value for key, value in dict(old_mail.args or {}).items()
            if key in mail_allowed
        }
        event_args = {
            key: value for key, value in dict(old_events.args or {}).items()
            if key in event_allowed
        }
        mail_args.setdefault("account", "all")
        mail_args.setdefault("max_total", 500)
        mail_args.setdefault("page_size", 100)
        event_args.setdefault("top_k", 500)

        default_sheet_fields = lexicon.surfaces(
            _reconciliation_lex.MESSAGE_EVENT_DEFAULT_FIELD_IDS
        )
        requested_sheet_fields = derive_sink_fields(query)
        sheet_columns = list(dict.fromkeys(
            field for field in (requested_sheet_fields or default_sheet_fields)
            if field))
        record_sheet_fields = [
            lexicon.record_field(field)
            for field in sheet_columns
        ]

        conflict_field = lexicon.surface("conflict")
        match_field = lexicon.surface("match")
        entity_field = lexicon.surface("entity")
        commitment_type_field = lexicon.surface("commitment_type")
        person_field = lexicon.surface("person")
        organization_field = lexicon.surface("organization")
        normalized_value_field = lexicon.surface("normalized_value")
        original_value_field = lexicon.surface("original_value")
        normalized_date_field = lexicon.surface("normalized_date")
        normalized_time_field = lexicon.surface("normalized_time")
        timezone_field = lexicon.surface("timezone")
        location_field = lexicon.surface("location")
        status_field = lexicon.surface("status")
        responsible_field = lexicon.surface("responsible")
        origin_field = lexicon.surface("origin")
        confidence_field = lexicon.surface("confidence")
        domain_field = lexicon.surface("domain")
        type_field = lexicon.surface("type")
        deadline_field = lexicon.surface("deadline")

        if focused_reconciliation:
            common_fields = list(dict.fromkeys([
                *lexicon.surfaces(
                    _reconciliation_lex.MESSAGE_EVENT_FOCUSED_FIELD_IDS
                ),
                *[field for field in record_sheet_fields
                  if field not in {conflict_field, match_field}],
            ]))
            focus_text = "; ".join(focus_terms)
            extract_instruction = (
                "Estrai soltanto gli impegni pertinenti al focus esplicito"
                + (f" ({focus_text}). " if focus_text else ". ")
                + "Produci un record per ogni impegno distinto, non record "
                "separati per persona o organizzazione. Usa entità come "
                "soggetto normalizzato e stabile dell'impegno e tipo impegno "
                "come categoria normalizzata della prestazione o attività, "
                "così lo stesso impegno mantiene gli stessi valori in email "
                "e calendario. Normalizza data in ISO YYYY-MM-DD, ora in "
                "HH:MM, fuso orario, nomi e stati; conserva il testo osservato "
                "in valore originale. Se ora, luogo o altro dato non sono "
                "presenti, lascia il campo vuoto: non inventare. Non fondere "
                "impegni distinti e non confrontare sorgenti."
            )
            merge_args = {
                "entries_lists": ["${step3.entries}", "${step4.entries}"],
                "dedup_key": [
                    entity_field, commitment_type_field,
                    normalized_date_field, normalized_time_field,
                ],
                "cross_domain_key": [
                    entity_field, commitment_type_field, normalized_date_field,
                ],
                "domain_field": domain_field,
                "cross_match_fields": [
                    normalized_time_field, organization_field, person_field,
                    location_field,
                ],
                "merge_fields": [origin_field, domain_field],
                "conflict_fields": [
                    normalized_time_field, location_field, status_field,
                    organization_field,
                ],
                "missing_conflict_fields": [normalized_time_field],
                "missing_value_label": lexicon.label("missing"),
                "required_fields_by_domain": {
                    "calendar": [normalized_time_field],
                },
                "unmatched_conflict_key": [entity_field, commitment_type_field],
                "unmatched_conflict_fields": [normalized_date_field],
                "conflict_field": conflict_field,
                "match_field": match_field,
                "match_labels": {
                    canonical: lexicon.label(canonical)
                    for canonical in (
                        "exact", "probable", "email_only", "calendar_only",
                        "cancelled", "unmatched",
                    )
                },
                "match_state_field": status_field,
                "cancellation_states": list(lexicon.cancellation_states),
                # Model-normalized identity can drift between a person and
                # the appointment label.  These private runtime facts allow
                # a conservative second-stage join: same date + shared
                # observed focus anchor + one unique best evidence score.
                "anchor_field": "_relevance_anchors",
                "anchor_equal_fields": [normalized_date_field],
                "anchor_match_fields": [
                    "_source_time_mentions", organization_field,
                    commitment_type_field, person_field, entity_field,
                ],
                "anchor_within_domains": ["email"],
            }
            date_field = normalized_date_field
            report_name = "riepilogo.md"
            sheet_name = "dati_estratti.xlsx"
            sheet_title = "reconciliation"
        else:
            common_fields = list(dict.fromkeys([
                *lexicon.surfaces(
                    _reconciliation_lex.MESSAGE_EVENT_COMMON_FIELD_IDS
                ),
                *[field for field in record_sheet_fields
                  if field != conflict_field],
            ]))
            extract_instruction = (
                "Per ciascuna sorgente estrai separatamente ogni persona, "
                "organizzazione, scadenza, importo e impegno citato. "
                "Normalizza nomi, indirizzi email, date, valute e stati. "
                "Il campo entità deve identificare il soggetto o fatto "
                "specifico, mai una label generica. Non confrontare sorgenti "
                "e non creare output."
            )
            merge_args = {
                "entries_lists": ["${step3.entries}", "${step4.entries}"],
                "dedup_key": [entity_field, normalized_value_field],
                "cross_domain_key": entity_field,
                "domain_field": domain_field,
                "cross_match_fields": [
                    normalized_value_field, deadline_field,
                    original_value_field,
                ],
                "merge_fields": [origin_field, domain_field],
                "conflict_fields": [
                    normalized_value_field, original_value_field,
                    deadline_field, status_field, responsible_field,
                ],
                "conflict_field": conflict_field,
            }
            date_field = deadline_field
            report_name = "riepilogo.md"
            sheet_name = "dati_estratti.xlsx"
            sheet_title = "reconciliation"

        extract_base = {
            "fields": common_fields,
            "instruction": extract_instruction,
            "max_per_text": 8,
            "max_total": 2000,
            "max_sources": 500,
            "drill_down": False,
        }
        if focus_terms:
            extract_base["relevance_terms"] = focus_terms
        if focused_reconciliation:
            extract_base["state_markers"] = {
                lexicon.label("state_cancelled"):
                    list(lexicon.cancellation_states),
            }

        result_root = "Documenti/Verifica Metnos"
        old_directory = next((
            step for step in steps if (step.tool or "") == "create_dirs"
        ), None)
        old_paths = dict(getattr(old_directory, "args", None) or {}).get("paths")
        if (isinstance(old_paths, list) and old_paths
                and isinstance(old_paths[0], str) and old_paths[0].strip()):
            result_root = old_paths[0].rstrip("/\\")
        result_dir = result_root
        if "${RUNTIME:turn_id}" not in result_dir:
            result_dir += "/Run_${RUNTIME:turn_id}"

        canonical: list[StepSpec] = []

        def append_step(tool: str, args: dict) -> int:
            canonical.append(StepSpec(tool=tool, args=args))
            return len(canonical)

        mail_pos = append_step("read_messages", mail_args)
        events_pos = append_step("read_events", event_args)
        mail_extract_pos = append_step("extract_entries", {
            **extract_base, "from_step": mail_pos})
        event_extract_pos = append_step("extract_entries", {
            **extract_base, "from_step": events_pos})
        merge_args["entries_lists"] = [
            f"${{step{mail_extract_pos}.entries}}",
            f"${{step{event_extract_pos}.entries}}",
        ]
        merge_pos = append_step("compare_lists", merge_args)
        date_sort_pos = append_step("sort_entries", {
            "from_step": merge_pos, "by": date_field, "desc": False,
            "value_type": "date",
        })
        carrier_pos = date_sort_pos
        if focused_reconciliation:
            carrier_pos = append_step("sort_entries", {
                "from_step": date_sort_pos, "by": "_conflict_count",
                "desc": True, "value_type": "auto",
            })
        describe_args = {
            "from_step": carrier_pos, "style": "compact", "context": query,
            "data_kind": "entries", "format": "markdown",
        }
        if not focused_reconciliation:
            describe_args["group_by"] = deadline_field
        describe_pos = append_step("describe_entries", describe_args)
        directory_pos = append_step("create_dirs", {
            "paths": [result_dir], "parents": True, "exist_ok": False,
            "client": "local",
        })
        append_step("write_files", {
            "path": f"${{step{directory_pos}.results.0.path}}/{report_name}",
            "content": f"${{step{describe_pos}.summary}}",
            "mode": "fail_if_exists", "client": "local",
        })
        append_step("create_files_spreadsheet", {
            "from_step": carrier_pos, "columns": sheet_columns,
            "path": f"${{step{directory_pos}.results.0.path}}/{sheet_name}",
            "title": sheet_title, "client": "local",
        })
        archive_pos = 0
        if wants_archive:
            artifacts_pos = append_step("find_files", {
                "base_path": f"${{step{directory_pos}.results.0.path}}",
                "patterns": [report_name, sheet_name], "recursive": False,
                "client": "local",
            })
            archive_pos = append_step("compress_files", {
                "from_step": artifacts_pos,
                "dest": (f"${{step{directory_pos}.results.0.path}}/"
                         "risultati.zip"),
                "format": "zip",
            })
        append_step("final_answer", {})
        from messages import get as _msg
        if archive_pos:
            final_message = _msg(
                "MSG_DOCUMENT_REPORT_RECEIPT",
                directory=f"${{step{directory_pos}.results.0.path}}",
                rows=f"${{step{carrier_pos}.count}}",
                archive=f"${{step{archive_pos}.results.0.path}}",
            )
        else:
            final_message = _msg(
                "MSG_SPREADSHEET_CREATED_RECEIPT",
                title=sheet_name,
                rows=f"${{step{carrier_pos}.count}}",
            )
        normalized = Framework(
            steps=canonical,
            fillers=dict(getattr(framework, "fillers", {}) or {}),
            final_message=final_message,
            runtime_step_cap=len(canonical),
        )
        if normalized.to_dict() != framework.to_dict():
            log.info("[message_event_report] canonical pipeline applied: %s",
                     [step.tool for step in canonical])
        return normalized
    except Exception as ex:
        log.warning("normalize_message_event_report_pipeline noop: %r", ex)
        return framework


def _filter_operation_markers() -> frozenset[str]:
    from detection_lexicon_seed_routing import mapping
    return frozenset(
        form.strip().casefold().replace("-", "_")
        for form in mapping("routing.filter.operation").get(
            "deduplicate", ())
    )


def _normalize_filter_operation_values(framework: Framework) -> Framework:
    """Keep operations out of predicate slots.

    ``filter_entries.kind`` describes an observed entry category; it is not an
    operation selector.  Small planners occasionally emit ``kind='dedup'``
    and then correctly add ``compare_lists`` as the next transform.  Applying
    that literal predicate erases the entire carrier before the real dedup.

    This is a plan-algebra rule, independent of domain/query: when the
    immediately following data transform is ``compare_lists``, remove only
    reserved operation markers from the predicate.  Legitimate categories and
    every other filter criterion remain untouched.
    """
    steps = list(getattr(framework, "steps", None) or [])
    operation_markers = _filter_operation_markers()
    changed = False
    for index, step in enumerate(steps[:-1]):
        if (step.tool or "") != "filter_entries" \
                or (steps[index + 1].tool or "") != "compare_lists":
            continue
        args = dict(step.args or {})
        step_changed = False
        raw = args.get("kind")
        values = raw if isinstance(raw, list) else [raw]
        kept = [value for value in values
                if not (isinstance(value, str)
                        and value.strip().casefold().replace("-", "_")
                        in operation_markers)]
        if len(kept) != len(values):
            if not kept:
                args.pop("kind", None)
            else:
                args["kind"] = kept if isinstance(raw, list) else kept[0]
            step_changed = True
        # The generic predicate form is another common encoding of the same
        # planner error: ``where_field='url', where_value='unique'`` does not
        # select unique URLs; it selects rows whose literal URL is "unique".
        # Immediately before compare_lists, remove that complete predicate
        # pair while preserving every unrelated where_* criterion.
        where_value = args.get("where_value")
        if (isinstance(where_value, str)
                and where_value.strip().casefold().replace("-", "_")
                in operation_markers):
            args.pop("where_value", None)
            if not any(key in args for key in (
                    "where_in", "where_not_in", "where_starts_with",
                    "where_contains", "where_glob", "where_regex")):
                args.pop("where_field", None)
            step_changed = True
        if not step_changed:
            continue
        step.args = args
        changed = True
    if changed:
        log.info("[filter-operation] removed operation marker from "
                 "filter_entries before compare_lists")
    return framework


_ARTIFACT_SINK_TOOLS = frozenset({
    "write_files", "write_files_doc", "write_files_spreadsheet",
    "create_files_doc", "create_files_spreadsheet",
})
_PATH_ARG_KEYS = frozenset({
    "path", "paths", "dest", "destination", "output_path",
    "spreadsheet_id", "path_template",
})


def _enforce_create_only_artifact_policy(
        framework: Framework, query: str, catalog: Optional[list]) -> Framework:
    """Compile a user-level no-overwrite constraint into every file sink.

    The rule is structural and domain-neutral: a framework containing a
    directory plus durable file sinks gets one per-turn directory, collision
    refusal and create-only spreadsheet semantics.  It never runs unless the
    query explicitly asks for a new folder or forbids overwrite.
    """
    from detection_lexicon_seed_routing import matches
    if not matches("routing.create_only.request", query or ""):
        return framework
    steps = list(getattr(framework, "steps", None) or [])
    directory_positions = [i for i, step in enumerate(steps)
                           if (step.tool or "") == "create_dirs"]
    if not directory_positions or not any(
            (step.tool or "") in _ARTIFACT_SINK_TOOLS for step in steps):
        return framework
    names = catalog_names(catalog)
    root_rewrites: list[tuple[str, str]] = []
    primary_directory_pos = directory_positions[0] + 1
    for index in directory_positions:
        step = steps[index]
        args = dict(step.args or {})
        paths = args.get("paths")
        if not isinstance(paths, list) or not paths:
            continue
        new_paths = []
        for value in paths:
            if (not isinstance(value, str) or not value.strip()
                    or "${RUNTIME:turn_id}" in value):
                new_paths.append(value)
                continue
            old = value.rstrip("/\\")
            new = old + "/Run_${RUNTIME:turn_id}"
            root_rewrites.append((old, new))
            new_paths.append(new)
        args["paths"] = new_paths
        args["exist_ok"] = False
        args.setdefault("parents", True)
        step.args = args

    def _rewrite_path(value):
        if not isinstance(value, str):
            return value
        for old, new in root_rewrites:
            if value == old:
                return new
            if value.startswith(old + "/") or value.startswith(old + "\\"):
                return new + value[len(old):]
        return value

    from request_grounding import _schemas, local_output_paths, output_path_is_grounded
    schemas = _schemas(catalog)
    for step in steps:
        tool = step.tool or ""
        if tool not in _ARTIFACT_SINK_TOOLS:
            continue
        args = dict(step.args or {})
        if any(args.get(key) and output_path_is_grounded(args[key], query, named_only=True)
               for key in local_output_paths(schemas.get(tool, {}), args)):
            continue
        for key in _PATH_ARG_KEYS:
            if key in args:
                if isinstance(args[key], list):
                    args[key] = [_rewrite_path(value) for value in args[key]]
                else:
                    args[key] = _rewrite_path(args[key])
        if tool in {"write_files", "write_files_doc"}:
            args["mode"] = "fail_if_exists"
        elif (tool == "write_files_spreadsheet"
              and "create_files_spreadsheet" in names):
            step.tool = "create_files_spreadsheet"
            if args.get("spreadsheet_id") and not args.get("path"):
                args["path"] = args.pop("spreadsheet_id")
            args.pop("mode", None)
            args.pop("range", None)
        if (step.tool == "create_files_spreadsheet"
                and (args.get("client") or "local") == "local"
                and not args.get("path")):
            # A local create-only sheet without an explicit filename belongs
            # to the declared output directory, not the process-wide default
            # spreadsheet folder.  The stable generic basename is safe because
            # the parent is unique per turn and collision-refusing.
            args["path"] = (
                f"${{step{primary_directory_pos}.results.0.path}}/dati.xlsx")
            args.setdefault("title", "dati")
        step.args = args
    log.info("[create-only] per-turn directory and collision policy applied")
    return framework


_ENTRY_CARRIER_TRANSFORMS = frozenset({
    "filter_entries", "sort_entries", "group_entries", "merge_entries", "compare_lists", "classify_entries",
    "compute_entries", "compare_entries",
})
def _key_spelling(key: str) -> str:
    """A record key without its separators: spaces, underscores, hyphens."""
    return " ".join(re.split(r"[\s_\-]+", key.strip()))


_TABULAR_SINKS = frozenset({
    "create_files_spreadsheet", "write_files_spreadsheet",
})


def _point_self_references_back(framework: Framework) -> Framework:
    """A step that reads itself reads the step right before it.

    ``from_step`` equal to the step's own position is a counting slip of the
    planner (offline plan of 4/11/2026: classify_entries as step 3 with
    ``from_step=3``); the step before it is the only reading of a linear
    chain.  Other references are left as planned.
    """
    for position, step in enumerate(getattr(framework, "steps", None) or [], 1):
        args = step.args if isinstance(step.args, dict) else {}
        if position > 1 and args.get("from_step") == position:
            step.args = {**args, "from_step": position - 1}
    return framework


def _feed_sheets_their_records(framework: Framework, query: str) -> Framework:
    """§4.3: a sheet is built from records, never from a detour before it.

    Two detours put something else between the records and the sheet (live
    Fineco 5f12e382, 3/11/2026; offline plans of 4/11/2026): describe_entries,
    which turns the records into prose, and a reader of a file the request
    never names that reads no earlier step («/tmp/x.csv»).  A sheet fed by a
    detour, or written right after one while reading nothing, takes the
    records the detour stood in front of, and the bypassed detours that no
    step reads any more are dropped.  A summary written to a file or sent
    («summarize the mails and save it») is the requested content and stays;
    so does a sheet given its own literal ``values``.
    """
    from backends.files.local import SHEET_TOOLS_QUALIFIER
    from naming_grammar import parse_name

    steps = list(getattr(framework, "steps", None) or [])
    text = str(query or "").casefold()

    def is_sheet(step):
        parts = parse_name(step.tool or "")
        return (parts is not None and parts.verb in {"create", "write"}
                and parts.qualifier == SHEET_TOOLS_QUALIFIER
                and not (step.args or {}).get("values"))

    def named(value):
        return isinstance(value, str) and value.strip() and (
            value.strip().casefold() in text
            or Path(value.strip()).name.casefold() in text)

    def detour_source(position):
        """The position whose records the detour at ``position`` stands for."""
        step = steps[position - 1]
        args = step.args if isinstance(step.args, dict) else {}
        if (step.tool or "") == "describe_entries" and type(args.get("from_step")) is int:
            return args["from_step"]
        parts = parse_name(step.tool or "")
        literal = [v for key in ("path", "paths") for v in
                   (args.get(key) if isinstance(args.get(key), list) else [args.get(key)])
                   if isinstance(v, str) and v.strip()]
        if (parts is not None and parts.verb == "read" and parts.obj == "files"
                and literal and not _step_refs(args)
                and not any(named(v) for v in literal) and position > 1):
            return position - 1
        return None

    bypassed = set()
    for index, sink in enumerate(steps):
        if not is_sheet(sink):
            continue
        refs = _step_refs(sink.args or {}) or ({index} if index else set())
        mapping = {}
        for ref in refs:
            origin, seen = ref, set()
            while 1 <= origin <= index and origin not in seen:
                seen.add(origin)
                source = detour_source(origin)
                if source is None:
                    break
                bypassed.add(origin)
                origin = source
            if origin != ref:
                mapping[ref] = origin
        if not mapping:
            continue
        if _step_refs(sink.args or {}):
            sink.args = _remap_step_refs(sink.args or {}, mapping)
        else:
            sink.args = {**(sink.args or {}), "from_step": mapping[index]}
    for position in sorted(bypassed, reverse=True):
        target = steps[position - 1]
        current = getattr(framework, "steps", None) or []
        if not any(position in _step_refs(s.args or {}) for s in current if s is not target):
            _drop_step(framework, target)
    return framework


def _bind_sheet_writes_to_their_source(framework: Framework, query: str = "") -> Framework:
    """Keep named tabs with the local workbook that owns their rows."""
    from naming_grammar import parse_name
    from backends.files.local import SHEET_TOOLS_QUALIFIER

    def sheet_tool(tool, verb):
        parts = parse_name(tool or "")
        return (parts is not None and parts.verb == verb
                and parts.qualifier == SHEET_TOOLS_QUALIFIER)

    steps = list(getattr(framework, "steps", None) or [])
    text = (query or "").casefold()

    def mentioned(value) -> bool:
        if not isinstance(value, str) or not value.strip():
            return False
        return re.search(rf"(?<![\w-]){re.escape(value.strip().casefold())}(?![\w-])", text) is not None

    creates = [(position, s.args or {}) for position, s in enumerate(steps, 1)
               if sheet_tool(s.tool, "create")]
    created_at, created = creates[0] if len(creates) == 1 else (0, {})
    # An automatically placed workbook has no filename until create returns.
    # Its row source distinguishes further tabs from unrelated reports.
    row_source = created.get("from_step")
    first_sheet = created.get("sheet_name")
    workbook_path = f"${{step{created_at}.path}}"
    owns_rows = (type(row_source) is int and 0 < row_source < created_at
                 and (created.get("client") or "local") == "local"
                 and not (created.get("path") or created.get("spreadsheet_id"))
                 and (not first_sheet or mentioned(first_sheet)))
    bound_detail = False
    for index, step in enumerate(steps):
        args = step.args if isinstance(step.args, dict) else {}
        if (not sheet_tool(step.tool, "write")
                or not str(args.get("sheet_name") or "").strip()
                or args.get("spreadsheet_id") or args.get("range")
                or (args.get("client") or "local") != "local"):
            continue
        path = args.get("path")
        if path and path != workbook_path:
            if not owns_rows or not isinstance(path, str) or "${" in path or PureWindowsPath(path).drive:
                continue
            destination = Path(path)
            if (destination.suffix.casefold() != ".xlsx" or mentioned(destination.stem)
                    or (destination.parent not in (Path("."), Path("/")) and mentioned(str(destination.parent)))):
                continue
        # A workbook handle identifies the destination, never the source of rows.
        row_args = {key: value for key, value in args.items() if key != "path"}
        sources, seen, pending = set(), set(), list(_step_refs(row_args))
        while pending:
            position = pending.pop()
            if position in seen or not 1 <= position <= index:
                continue
            seen.add(position)
            source = steps[position - 1]
            source_args = source.args if isinstance(source.args, dict) else {}
            if sheet_tool(source.tool, "read"):
                sheet = source_args.get("spreadsheet_id") or source_args.get("path")
                local = (source_args.get("client") or "local") == "local"
                sources.add(sheet.strip() if local and isinstance(sheet, str)
                            and sheet.strip() else None)
                continue
            pending.extend(_step_refs(source_args))
        if (owns_rows and created_at <= index and row_source in seen
                and mentioned(args["sheet_name"]) and not sources):
            # Keep from_step for the records and resolve the workbook separately.
            step.args = {**args, "path": workbook_path}
            bound_detail = True
        elif not path and len(sources) == 1 and None not in sources:
            # `path` names the workbook for the writer; its `spreadsheet_id`
            # is resolved by the runtime and never taken from a plan.
            step.args = {**args, "path": sources.pop()}
    if bound_detail and not first_sheet:
        from messages import get as message
        from tabular.compile import _sheet_name

        used = {str(s.args.get("sheet_name") or "").strip().casefold() for s in steps
                if (s.args or {}).get("path") == workbook_path}
        steps[created_at - 1].args = {
            **created, "sheet_name": _sheet_name(message("MSG_TABLE_ALL_ROWS_SHEET"), used),
        }
    return framework


def _propagate_sink_schema_to_extract(framework: Framework, query: str = "", catalog=()) -> Framework:
    """Propagate declared column sources, keeping display headers separate.

    Explicit extract fields are record keys, while legacy ``columns`` are
    presentation labels. Both can extend the schema when the writer cannot
    find an equivalent key. Calculated keys belong to the branch that adds them.
    """
    from compound_decomposer import scoped_column_owners
    from from_step_projection import has_explicit_from_step_alternative
    from tabular_projection import equivalent_column_source, scope_sheet_columns, unproduced_headers

    contracts = {executor.name: executor for executor in catalog or () if getattr(executor, "name", None)}
    steps = list(getattr(framework, "steps", None) or [])
    changed = False
    for extract_index, extract in enumerate(steps):
        schema = getattr(contracts.get(extract.tool), "args_schema", {}) or {}
        fields_arg = (schema.get("record_schema") or {}).get("fields_arg")
        if not fields_arg and extract.tool == "extract_entries":
            fields_arg = "fields"
        if not fields_arg:
            continue
        extract_args = dict(extract.args or {})
        fields = list(extract_args.get(fields_arg) or [])
        base = {name for name in fields if isinstance(name, str)}
        lineage = {extract_index + 1: set()}
        last_carrier = extract_index + 1
        sinks = []
        derived = set()
        required: list[tuple[str, bool]] = []
        for index in range(extract_index + 1, len(steps)):
            step = steps[index]
            tool = step.tool or ""
            args = dict(step.args or {})
            source = args.get("from_step")
            carrier = last_carrier if source is None else source
            if type(carrier) is not int or carrier not in lineage:
                continue
            executor = contracts.get(tool)
            schema = getattr(executor, "args_schema", {}) or {}
            policy = schema.get("record_schema") or {}
            if has_explicit_from_step_alternative(args, schema):
                continue
            branch = lineage[carrier]
            if policy.get("preserves_input") or tool in _ENTRY_CARRIER_TRANSFORMS:
                additions = set(branch) if policy.get("preserves_input") else set()
                field = args.get(policy.get("added_field_arg")) or policy.get("added_field_default")
                if isinstance(field, str) and field.strip() and "${" not in field:
                    derived.add(field)
                    possible = getattr(executor, "record_field_possible", None)
                    if possible is None or possible(args, base | branch, field):
                        additions.add(field)
                lineage[index + 1] = additions
                last_carrier = index + 1
            elif policy.get("label_arg") or tool in _TABULAR_SINKS:
                label = args.get(policy.get("label_arg"))
                sinks.append((step, label if isinstance(label, str) else "", branch))

        owners = scoped_column_owners(query, {label for _, label, _ in sinks if label}, derived)
        owners = {key: owner for key, owner in owners.items()
                  if any(label == owner and key in branch for _, label, branch in sinks)}
        bindings = []
        for step, label, branch in sinks:
            args = step.args or {}
            available = base | branch
            scope_sheet_columns(args, label, available, owners)
            specs = args.get("column_specs")
            if specs:
                if isinstance(specs, list):
                    for spec in specs:
                        source = spec.get("source") if isinstance(spec, dict) else None
                        if not isinstance(source, str) or not source.strip():
                            continue
                        source = source.strip()
                        equivalent = None
                        if source not in available and source not in derived:
                            equivalent = equivalent_column_source(source, available)
                        if equivalent is None:
                            required.append((source, True))
                        else:
                            bindings.append((spec, equivalent, branch))
            elif isinstance(args.get("columns"), list):
                columns = args["columns"]
                if fields:
                    columns = unproduced_headers(available, columns)
                required.extend((column, False) for column in columns
                                if isinstance(column, str) and column.strip())
        merged = list(fields)
        renamed = {}
        for key, exact in required:
            # A calculation belongs to its branch. Asking the shared reader to
            # extract it would make a sibling look able to supply it too.
            if key in derived:
                continue
            # Explicit source identity is case-sensitive. Strip whitespace as
            # extract_entries and compile_projection already do. Legacy
            # bootstrap preserves its historical case-insensitive spelling.
            if any(isinstance(field, str) and (
                    field.strip() == key if exact else
                    field.strip().casefold() == key.strip().casefold())
                   for field in merged):
                continue
            # The same name spelled with spaces instead of underscores is the
            # same key: the extraction takes the plan's spelling, so the sink
            # and every other step of the plan read the field it fills (live
            # Fineco c4eddda0, 4/11/2026: "data operazione" from the request
            # and "data_operazione" from the sheet were both asked, the model
            # filled one and the sheet read the other, left empty).
            same = next((index for index, field in enumerate(merged)
                         if isinstance(field, str)
                         and _key_spelling(field) == _key_spelling(key)), None)
            if exact and same is not None:
                merged[same] = key
                renamed[_key_spelling(key)] = key
            else:
                merged.append(key)
        for spec, source, branch in bindings:
            spec["source"] = source if source in branch else renamed.get(_key_spelling(source), source)
            changed = True
        if merged != fields:
            extract_args[fields_arg] = merged
            extract.args = extract_args
            changed = True
    if changed:
        log.info("[sink-schema] propagated declared tabular sources to extract_entries")
    return framework


def _enforce_complete_sink_cardinality(
        framework: Framework, catalog: Optional[list]) -> Framework:
    """Lift presentation-only caps along a complete consumer dataflow.

    The contract is entirely declarative:

    * a consumer payload property declares ``source_cardinality="complete"``;
    * an upstream producer argument declares
      ``pipeline_role="presentation_limit"`` and ``complete_value``.

    If the planner did not explicitly set that producer argument, this guard
    applies its complete value.  Explicit user/planner limits always win.  The
    lineage is followed through ordinary ``from_step``/``from_steps`` links,
    so neither executor names nor query wording are encoded here.  Running the
    guard on L0/L1 cache hits is safe and idempotent: it changes only the
    per-run framework copy, after cache selection.
    """
    steps = list(getattr(framework, "steps", None) or [])
    schema_by_name: dict[str, dict] = {}
    for item in catalog or []:
        if isinstance(item, dict):
            name = item.get("name")
            schema = item.get("args_schema") or item.get("args")
        else:
            name = getattr(item, "name", None)
            schema = getattr(item, "args_schema", None)
        if isinstance(name, str) and isinstance(schema, dict):
            schema_by_name[name] = schema

    changed: list[tuple[str, str]] = []

    def _sources(args: dict) -> list[int]:
        out: list[int] = []
        one = args.get("from_step")
        if isinstance(one, int) and not isinstance(one, bool):
            out.append(one)
        many = args.get("from_steps")
        if isinstance(many, list):
            out.extend(value for value in many
                       if isinstance(value, int) and not isinstance(value, bool))
        return list(dict.fromkeys(out))

    for sink in steps:
        sink_schema = schema_by_name.get(sink.tool or "") or {}
        sink_props = sink_schema.get("properties") or {}
        if not isinstance(sink_props, dict):
            continue
        requires_complete_source = any(
            isinstance(spec, dict)
            and spec.get("source_cardinality") == "complete"
            for spec in sink_props.values()
        )
        if not requires_complete_source:
            continue

        pending = _sources(dict(sink.args or {}))
        visited: set[int] = set()
        while pending:
            position = pending.pop()
            if position in visited or not 1 <= position <= len(steps):
                continue
            visited.add(position)
            producer = steps[position - 1]
            producer_schema = schema_by_name.get(producer.tool or "") or {}
            producer_props = producer_schema.get("properties") or {}
            if isinstance(producer_props, dict):
                args = dict(producer.args or {})
                for arg_name, spec in producer_props.items():
                    if (not isinstance(spec, dict)
                            or spec.get("pipeline_role") != "presentation_limit"
                            or "complete_value" not in spec
                            or arg_name in args):
                        continue
                    args[arg_name] = spec["complete_value"]
                    changed.append((producer.tool or "", arg_name))
                producer.args = args
            pending.extend(_sources(dict(producer.args or {})))

    if changed:
        log.info("[complete-cardinality] lifted presentation caps: %s",
                 ", ".join(f"{tool}.{arg}" for tool, arg in changed))
    return framework


def _normalize_grouped_artifact_templates(
        framework: Framework, query: str) -> Framework:
    """Resolve planner-level virtual group placeholders before execution.

    ``group_entries`` partitions records, while the presentation clause
    ``group by X`` also carries ordering metadata.  A planner may still
    emit a report sink with the virtual ``group_key`` and the compact wildcard
    ``${entries.*.field}``.  Resolve the former only when the closed ordering
    parser finds a group clause and an upstream structured schema contains an
    exact/declared alias for that field.  This is domain-neutral, idempotent,
    and refuses to guess when the schema does not prove the key.
    """
    try:
        from ordering_clause import detect, resolve_field

        clause = detect(query or "")
        if not clause or clause.get("mode") != "group":
            return framework
        steps = list(getattr(framework, "steps", None) or [])
        declared_fields: list[str] = []
        for step in steps:
            if (getattr(step, "tool", "") or "") != "extract_entries":
                continue
            fields = (getattr(step, "args", None) or {}).get("fields") or []
            for field in fields:
                if isinstance(field, str) and field not in declared_fields:
                    declared_fields.append(field)
        if not declared_fields:
            return framework
        group_field = resolve_field(
            clause.get("key_text") or "",
            [{field: None for field in declared_fields}],
        )
        if not group_field:
            return framework

        changed = False
        for step in steps:
            if (getattr(step, "tool", "") or "") != "write_files":
                continue
            args = dict(getattr(step, "args", None) or {})
            for key in ("path_template", "content_template"):
                value = args.get(key)
                if not isinstance(value, str):
                    continue
                normalized = value
                normalized = re.sub(
                    r"\$\{\s*entries\.\*\.(\w+)\s*\}",
                    r"${entry.entries.*.\1}", normalized)
                normalized = re.sub(
                    r"\$\{\s*(?:entry\.)?group_key\s*\}",
                    "${entry." + group_field + "}", normalized)
                normalized = normalized.replace(
                    "{group_key}", "{" + group_field + "}")
                if normalized != value:
                    args[key] = normalized
                    changed = True
            step.args = args
        if changed:
            log.info("[grouped-artifact] group_key risolto su %s", group_field)
        return framework
    except Exception as ex:  # noqa: BLE001 — conservative no-op
        log.warning("normalize_grouped_artifact_templates noop: %r", ex)
        return framework


@dataclass(frozen=True)
class Guard:
    """Un guard deterministico di struttura, con metadati DICHIARATI (PROV.1,
    architettura provenienza args). `fn(fw, intent, query, catalog) -> fw`
    invariata. `scope` classifica il guard (per la lettura + i test di
    non-collisione); `writes`/`reads` dichiarano cosa tocca/legge (nomi-campo
    `args.<x>`/`step.tool`/`step`), incrociabili con `arg_provenance`. Zero
    cambio di comportamento: è documentazione tipizzata + verificabile."""
    name: str
    fn: Callable
    scope: str = "structure"        # per-clause | cross-clause | structure | routing
    writes: frozenset = frozenset()
    reads: frozenset = frozenset()
    rationale: str = ""
    adr: str = ""


def _named_folder(query: str) -> str:
    """Return the last word of the request that is an existing folder."""
    from path_alias import resolve_path_with_alias

    for word in reversed(re.findall(r"[^\W\d_]{3,}", query)):
        try:
            if resolve_path_with_alias(word)[0].is_dir():
                return word
        except (OSError, ValueError, RuntimeError):
            continue
    return ""


def _resolve_named_folder(framework: Framework, intent, query: str) -> Framework:
    """A folder named in the request is the input, not a place to locate.

    Live turns 70351e11 and de44f916: «the path of the folder X» was planned as
    a place search; aligning it to find_dirs left the location step feeding it
    and no folder, so the person was asked again which folder.
    """
    if getattr(intent, "object", "") != "dirs":
        return framework
    steps = list(getattr(framework, "steps", None) or [])
    target = next((step for step in steps
                   if step.tool in ("find_dirs", "list_dirs")
                   and not (step.args or {}).get(_FS_CONTAINER_PRODUCERS[step.tool])), None)
    folder = _named_folder(query) if target is not None else ""
    if not folder:
        return framework
    # list_dirs, because its read authority follows the path argument: a
    # folder on a mounted archive is out of find_dirs' reach.
    target.args = {key: value for key, value in (target.args or {}).items()
                   if key not in ("entries", "from_step", "base_path")}
    target.tool = "list_dirs"
    target.args["path"] = folder
    kept, idx_map = [], {}
    for position, step in enumerate(steps, start=1):
        if step.tool != _GEO_CENTER_PRODUCER:
            kept.append(step)
            idx_map[position] = len(kept)
    for step in kept:
        step.args = _remap_step_refs(step.args, idx_map)
    return Framework(steps=kept, fillers=getattr(framework, "fillers", {}) or {},
                     final_message=f"${{step{kept.index(target) + 1}.metadata.path}}")


def _copy_instead_of_invented_write(framework: Framework, query: str, catalog) -> Framework:
    """A write of text the request never gave, naming another file, is a copy.

    Live turn 6978422a (30/10/2026): a copy «sovrascrivendo» an existing file
    became write_files with invented content, reported as a copy. Language
    neutral: the request holds exactly one path besides the target, the content
    is absent from it, and its words match the signed affinity of move_files.
    Declared vector inputs are already explicit writes, not scalar copies.
    The copy keeps its source and every check; nothing is invented.
    """
    from tool_grammar import _RE_FS_PATH_TOKEN, _looks_like_fs_path
    by_name = {_entry_name(entry): entry for entry in (catalog or [])}
    mover = by_name.get("move_files")
    affinity = (mover.get("affinity", ()) if isinstance(mover, dict)
                else getattr(mover, "affinity", ())) or ()
    text = query or ""
    words = set(re.findall(r"\w+", _RE_FS_PATH_TOKEN.sub(" ", text).casefold()))
    paths = {token.strip("\"'`,;:") for token in _RE_FS_PATH_TOKEN.findall(text)
             if _looks_like_fs_path(token)}
    if not paths or not words & {str(term).casefold() for term in affinity}:
        return framework

    def folded(path):
        return path.replace("\\", "/").rstrip("/").casefold()

    steps = list(framework.steps)
    for index, step in enumerate(steps):
        args = step.args or {}
        target, content = args.get("path"), args.get("content")
        if step.tool != "write_files" or not isinstance(target, str) or "from_step" in args:
            continue
        properties = _entry_schema(by_name.get(step.tool, {})).get("properties") or {}
        if any(isinstance(value, list) and value and properties.get(key, {}).get("type") == "array"
               for key, value in args.items()):
            continue
        if content is not None and (not isinstance(content, str) or "${" in content
                                    or "{{" in content or content.casefold() in text.casefold()):
            continue
        destination = folded(target)
        sources = [path for path in paths if folded(path) != destination
                   and not destination.startswith(folded(path) + "/")]
        if len(sources) != 1:
            continue
        steps[index] = StepSpec(tool="move_files", args={
            "entries": [{"path": sources[0]}], "dst_template": target, "copy": True,
            "overwrite": args.get("mode") == "overwrite",
            **({"client": args["client"]} if "client" in args else {})},
            if_prev_entries_nonempty=step.if_prev_entries_nonempty)
    framework.steps = steps
    return framework


def _site_record_routes(steps: list):
    """Follow explicit extraction, read and navigation links (1-based)."""
    from playwright_sidecar.action_resolver import is_goal_navigation_request

    def source(position: int, fields: tuple[str, ...]) -> int | None:
        args = steps[position - 1].args
        origins = set()
        invalid = False

        def add(value):
            nonlocal invalid
            if type(value) is not int or not 0 < value < position:
                invalid = True
            else:
                origins.add(value)

        def refs(value):
            if isinstance(value, str):
                for match in re.finditer(r"\$\{step(\d+)(?:\.|\})", value):
                    add(int(match.group(1)))
            elif isinstance(value, dict):
                for item in value.values():
                    refs(item)
            elif isinstance(value, list):
                for item in value:
                    refs(item)

        if "from_step" in args:
            add(args["from_step"])
        if "from_steps" in args:
            if not isinstance(args["from_steps"], list):
                invalid = True
            else:
                for item in args["from_steps"]:
                    add(item)
        for field in fields:
            refs(args.get(field))
        return next(iter(origins)) if not invalid and len(origins) == 1 else None

    for position, step in enumerate(steps, 1):
        if step.tool != "extract_entries":
            continue
        parent = source(position, ("entries", "text", "texts", "data"))
        if parent is None or steps[parent - 1].tool != "read_sites":
            continue
        read_position = parent
        parent = source(read_position, ("session_ids",))
        navigation = None
        extra_steps = 0
        while parent is not None:
            ancestor = steps[parent - 1]
            if ancestor.tool not in {"act_sites", "login_sites"}:
                break
            action = ancestor.args.get("action")
            # A download between the read and the navigation saves files; the
            # records are observed by the navigation that reached them.
            if (ancestor.tool == "act_sites" and isinstance(action, str)
                    and not ancestor.args.get("value_ref")
                    and not ancestor.args.get("dst_dir")
                    and is_goal_navigation_request(action)):
                opener = source(parent, ("session_ids",))
                has_login = opener is not None and steps[opener - 1].tool == "login_sites"
                if has_login:
                    opener = source(opener, ("session_ids",))
                navigation = parent
                if opener is not None and steps[opener - 1].tool == "open_sites":
                    extra_steps = 2 + int(has_login)
                break
            parent = source(parent, ("session_ids",))
        yield position, read_position, navigation, extra_steps


def _bind_site_record_navigation(framework: Framework) -> Framework:
    """Require content observation on the linked navigation, preserving its goal."""
    steps = framework.steps
    for step in steps:
        if step.tool == "act_sites":
            step.args.pop("_record_mode", None)
    for _, read_position, navigation, extra_steps in _site_record_routes(steps):
        steps[read_position - 1].args["include_screenshot"] = False
        if navigation is not None:
            steps[navigation - 1].args["_record_mode"] = True
        if extra_steps:
            framework.runtime_step_cap = max(
                framework.runtime_step_cap, DEFAULT_MAX_STEPS + extra_steps)
    return framework


def _literal_site_selector(text):
    if isinstance(text, str) and text.strip():
        return re.compile(r"(?<!\w)" + re.escape(text.strip()) + r"(?!\w)", re.I)
    return None


def _site_selector_field(field):
    return isinstance(field, str) and field.isidentifier() and not field.startswith("_")


def _site_person_filter(query: str, label: dict):
    name = label.get("person")
    restriction = label.get("restriction")
    field = label.get("field")
    person = _literal_site_selector(name)
    selector = _literal_site_selector(restriction)
    if ((field is not None and not _site_selector_field(field))
            or not person or not selector
            or not person.search(restriction) or not selector.search(query)):
        return None
    remaining_request = selector.sub("", query).strip()
    if not remaining_request or person.search(remaining_request):
        return None
    predicate = {"where_name": name.strip()}
    if field is not None:
        predicate["where_field"] = field
    return person, selector, predicate


def _site_direction_filter(query: str, label: dict):
    direction = label.get("direction")
    if not isinstance(direction, dict):
        return None
    restriction = direction.get("restriction")
    wording = _literal_site_selector(restriction)
    field = direction.get("field")
    if not wording or not wording.search(query) or not _site_selector_field(field):
        return None
    sign, value = direction.get("sign"), direction.get("value")
    if sign in ("positive", "negative") and value is None:
        predicate = {"sign": sign}
    elif (sign is None and (literal := _literal_site_selector(value)) and literal.search(restriction)
          and "${" not in value and "{{" not in value):
        predicate = {"value": value.strip()}
    else:
        return None
    return wording, {"where_field": field, "where_direction": predicate}


def _bind_selected_site_answer(framework: Framework, reader: StepSpec, selected: StepSpec) -> None:
    """Make a terminal summary of the linked reader consume the selected records."""
    steps = framework.steps
    positions = {id(step): pos for pos, step in enumerate(steps, 1)}
    reader_pos, selected_pos = positions[id(reader)], positions[id(selected)]
    framework.final_message = _remap_step_refs(
        framework.final_message, {reader_pos: selected_pos}, pattern=_COLLECTION_STEPREF_RE)
    for pos, summary in enumerate(steps, 1):
        summary_ref = f"${{step{pos}.summary}}"
        if (summary_ref not in framework.final_message
                or summary.args.get("from_step") != reader_pos):
            continue
        if pos > selected_pos:
            summary.args["from_step"] = selected_pos
        elif any(pos in _step_refs(step.args) or step.if_prev_entries_nonempty
                 for step in steps[pos:selected_pos]):
            # A consumer between the summary and the selection still needs its input.
            framework.final_message = framework.final_message.replace(
                summary_ref, f"${{step{selected_pos}.@table}}")
        else:
            summary.args["from_step"] = selected_pos
            steps[pos - 1:selected_pos] = [*steps[pos:selected_pos], summary]
            remap = {positions[id(step)]: new for new, step in enumerate(steps, 1)}
            for step in steps:
                step.args = _remap_step_refs(step.args, remap)
            framework.final_message = _remap_step_refs(framework.final_message, remap)
            framework.fillers = _remap_step_refs(framework.fillers, remap)
        return


def _apply_site_record_selection(framework: Framework, query: str, label: dict) -> None:
    """Apply selectors downstream of the linked site's extraction."""
    personal = _site_person_filter(query, label)
    direction = _site_direction_filter(query, label)
    if not (personal or direction):
        return
    steps = framework.steps
    routes = [(pos, reader, nav) for pos, reader, nav, _ in _site_record_routes(steps)
              if nav is not None]
    single_collection = len(routes) == 1
    answers = []
    for position, reader, navigation in reversed(routes):
        extraction = steps[position - 1]
        nav_args = steps[navigation - 1].args
        scope = str(extraction.args.get("instruction") or nav_args["action"])
        predicates = []
        if personal:
            person, selector, predicate = personal
            if single_collection or person.search(scope) or person.search(nav_args["action"]):
                instruction = selector.sub("", scope).strip()
                if not instruction or person.search(instruction):
                    instruction = selector.sub("", nav_args["action"]).strip()
                if instruction and not person.search(instruction):
                    extraction.args["instruction"] = instruction
                    for key in ("action", "done_when"):
                        value = nav_args.get(key)
                        if isinstance(value, str) and person.search(value):
                            remainder = selector.sub("", value).strip()
                            nav_args[key] = remainder if remainder and not person.search(remainder) else instruction
                    predicates.append(predicate)
        if direction:
            wording, predicate = direction
            if single_collection or wording.search(scope) or wording.search(nav_args["action"]):
                predicates.append(predicate)
        if not predicates:
            continue
        selected_fields = [predicate["where_field"] for predicate in predicates if "where_field" in predicate]
        if selected_fields:
            extraction.args["required_fields"] = list(dict.fromkeys([
                *extraction.args.get("required_fields", []), *selected_fields,
            ]))
        filtered_position = position + len(predicates)
        insert_steps(framework, position, [
            StepSpec(tool="filter_entries", args={"from_step": parent, **predicate})
            for parent, predicate in enumerate(predicates, position)
        ])
        redirect = {position: filtered_position}
        for downstream in steps[filtered_position:]:
            downstream.args = _remap_step_refs(
                downstream.args, redirect, pattern=_COLLECTION_STEPREF_RE)
        framework.final_message = _remap_step_refs(
            framework.final_message, redirect, pattern=_COLLECTION_STEPREF_RE)
        framework.runtime_step_cap = max(DEFAULT_MAX_STEPS, framework.runtime_step_cap) + len(predicates)
        answers.append((steps[reader - 1], steps[filtered_position - 1]))
    for reader, selected in answers:
        _bind_selected_site_answer(framework, reader, selected)


def _record_kind_form(framework: Framework, query: str,
                      llm_call_fast: Optional[Callable],
                      runtime_ctx: Optional[dict]) -> Optional[dict]:
    """A site collection names the kind of the items it gathers: their rows
    are classed against it by the heading they are listed under (Roberto
    21/10/2026: «la query dell'utente deve esprimere il tipo di oggetto; se
    non lo fa, Metnos chiede una precisazione con un modulo»). The local model
    labels the request; a failed call or another reply asks nothing."""
    if llm_call_fast is None or not any(
            step.tool == "act_sites" and step.args.get("_record_mode") is True
            for step in framework.steps):
        return None
    import json
    import i18n
    import prompt_loader
    request = str((runtime_ctx or {}).get("user_query_raw") or query)
    try:
        raw = llm_call_fast(prompt_loader.get("sites_record_kind", i18n.current_lang()),
                            json.dumps({"request": request}, ensure_ascii=False),
                            max_tokens=192)
        found = re.search(r"\{.*\}", str(raw or ""), re.S)
        label = json.loads(found.group()) if found else {}
    except Exception as exc:  # noqa: BLE001 -- a failed label asks nothing
        log.debug("record kind label unavailable: %r", exc)
        return None
    if not isinstance(label, dict):
        return None
    if label.get("kind") == "named":
        _apply_site_record_selection(framework, request, label)
    if label.get("kind") != "missing":
        return None
    from messages import get as _msg_get
    return {"decision": "needs_inputs", "needs_inputs": {
        "title": _msg_get("MSG_RECORD_KIND_TITLE"),
        "dialog": [{"var": "record_kind", "prompt": _msg_get("MSG_RECORD_KIND_PROMPT"),
                    "schema": {"kind": "text"}, "optional": False}],
        "fmt": "form",
        # The redacted request, whole: the answer is added to it and the
        # request is planned again.
        "on_complete": {"type": "rerun_query_with_record_kind",
                        "query": request},
        "timeout_s": 3600,
    }}


GUARD_PIPELINE: tuple = (
    Guard("coerce_args_to_schema",
          lambda fw, i, q, c: _coerce_args_to_schema(fw, c),
          scope="structure", writes=frozenset({"args.*"}),
          reads=frozenset({"catalog"}),
          rationale="FASE 3.1 provenienza: backstop unico sul confine LLM→pipeline — drop chiavi fuori-schema e leak runtime_resolved, enum case-normalize o drop (mai snap). PRIMO per costruzione: tocca solo l'output grezzo del proposer, i guard a valle scrivono dopo",
          adr="0177"),
    Guard("normalize_filter_operation_values",
          lambda fw, i, q, c: _normalize_filter_operation_values(fw),
          scope="structure", writes=frozenset({"args.kind"}),
          reads=frozenset({"step.tool", "args.kind"}),
          rationale="un valore-operazione (dedup) non è una categoria di filter_entries; prima del group dedup viene rimosso senza toccare altri predicati",
          adr="0177"),
    Guard("align_framework_objects",
          lambda fw, i, q, c: _align_framework_objects(fw, i, c),
          scope="structure", writes=frozenset({"step.tool"}),
          reads=frozenset({"intent", "catalog"}),
          rationale="allinea l'oggetto degli step all'intent (files↔dirs equivalence)",
          adr="0177"),
    Guard("route_text_web_image_search",
          _route_text_web_image_search,
          scope="routing", writes=frozenset({"step", "args.queries"}),
          reads=frozenset({"intent", "query", "step.tool"}),
          rationale="separa text→web da image→Vision: una richiesta web image-only senza sorgente/reverse non puo usare il corpus locale",
          adr="image-web-modes"),
    Guard("enforce_missing_clauses",
          lambda fw, i, q, c: _enforce_missing_clauses(fw, i, q, c),
          scope="cross-clause", writes=frozenset({"step"}),
          reads=frozenset({"intent.actions", "catalog", "query"}),
          rationale="appende il produttore per un verbo RICHIESTO scoperto (usa _align_foreign_producers_v3 come helper interno)",
          adr="0177"),
    Guard("enforce_provider_binding",
          lambda fw, i, q, c: _enforce_provider_binding(fw, q, c),
          scope="routing", writes=frozenset({"step.tool"}),
          reads=frozenset({"query", "step.tool", "catalog"}),
          rationale="il legame provider vale sul PIANO, non solo sul pool: una variante provider senza il suo marker nella query torna al fratello canonico anche quando il piano arriva da cache L0/L1 o da una proposta",
          adr="0182"),
    Guard("align_strong_affinity_producers",
          _align_strong_affinity_producers,
          scope="routing",
          writes=frozenset({"step", "step.tool", "args.*"}),
          reads=frozenset({"intent.actions", "query", "catalog"}),
          rationale="riallinea un produttore solo su affinity composta univoca, verbo compatibile e output provato da naming grammar/schema tipizzato; prima dell'enforce object-level per evitare produttori ridondanti",
          adr="0177"),
    Guard("enforce_missing_objects",
          lambda fw, i, q, c: _enforce_missing_objects(fw, i, q, c),
          scope="cross-clause", writes=frozenset({"step"}),
          reads=frozenset({"intent.actions", "catalog"}),
          rationale="appende il produttore per un OGGETTO scoperto (drop per-object che il verb-level non vede)",
          adr="0177"),
    Guard("ensure_site_session_precursor",
          lambda fw, i, q, c: _ensure_site_session_precursor(fw, i, q, c),
          scope="cross-clause", writes=frozenset({"step"}),
          reads=frozenset({"intent.actions", "query", "step.tool"}),
          rationale="spec sites F1/F2: login/read/act_sites richiedono open_sites; ricostruisce open→[login]→[read]→[act] preservando action/value_ref",
          adr="sites-F2"),
    Guard("ensure_site_goal_read",
          lambda fw, i, q, c: _ensure_site_goal_read(fw, i, c),
          scope="cross-clause", writes=frozenset({"step"}),
          reads=frozenset({"intent.verb", "step.tool", "step.args", "catalog"}),
          rationale="arrivare non e' mostrare: act_sites con obiettivo NAVIGA, il contenuto lo legge read_sites (che e' anche il solo a redigere). Simmetrica di ensure_site_session_precursor",
          adr="sites-F2"),
    Guard("decontaminate_reader_qualifier",
          lambda fw, i, q, c: _decontaminate_reader_qualifier(fw, q, c),
          scope="cross-clause", writes=frozenset({"step.tool"}),
          reads=frozenset({"query", "catalog"}),
          rationale="demote read_<obj>_<fmt>→read_<obj> quando il formato è contaminato da una clausola-sink a valle",
          adr="0174"),
    Guard("ensure_extract_clause",
          lambda fw, i, q, c: _ensure_extract_clause(fw, i, q, c),
          scope="cross-clause", writes=frozenset({"step"}),
          reads=frozenset({"intent.actions", "query"}),
          rationale="inserisce lo step extract mancante fra read e create (compound)",
          adr="0174"),
    Guard("ensure_extracted_period_scope",
          lambda fw, i, q, c: _ensure_extracted_period_scope(fw, i, q, c),
          scope="cross-clause", writes=frozenset({"step"}),
          reads=frozenset({"query", "step"}),
          rationale="dopo extract applica deterministicamente gli anni espliciti della query su un campo data/anno, ricablando i consumer",
          adr="0174"),
    Guard("conform_to_intent_order",
          lambda fw, i, q, c: _conform_to_intent_order(fw, i, q, c),
          scope="structure", writes=frozenset({"step"}),
          reads=frozenset({"intent.actions"}),
          rationale="riordina gli step nell'ordine di intent.actions",
          adr="0177"),
    Guard("scope_dirs_clause_to_contents",
          lambda fw, i, q, c: _scope_dirs_clause_to_contents(fw, i, q, c),
          scope="cross-clause", writes=frozenset({"step"}),
          reads=frozenset({"catalog"}),
          rationale="§2.9: delete_dirs sul contenitore X (clausola file fratella) → find_dirs(base=X)→delete_dirs(from_step): scopa alle sottodir, X resta (no over-deletion). Dopo conform_to_intent_order: l'ordine appeso è finale",
          adr="0177"),
    Guard("enrich_move_source_dir",
          lambda fw, i, q, c: _enrich_move_source_dir(fw, q, c),
          scope="cross-clause", writes=frozenset({"step"}),
          reads=frozenset({"query", "catalog"}),
          rationale="§7.9 move-enumeration: «sposta i file DA cartella X» (lessico fs.files_in_folder) con move_files(entries=[dir]) → find_files(base=X)→move(from_step). Solo move (mai delete); «sposta la cartella X» non matcha",
          adr="0177"),
    Guard("bind_intent_sources",
          _bind_intent_sources,
          scope="cross-clause", writes=frozenset({"args.from_step", "args.*"}),
          reads=frozenset({"intent.actions", "catalog", "step.tool", "args.*"}),
          rationale="Le azioni sorgente alimentano il consumatore dichiarato, preservando eventuali trasformazioni in mezzo (S-111)",
          adr="0177"),
    Guard("fill_clause_args",
          lambda fw, i, q, c: _fill_clause_args(fw, i, q, c),
          scope="per-clause", writes=frozenset({"args.*"}),
          reads=frozenset({"clause", "catalog"}),
          rationale="riempie gli args deducibili dal chunk della clausola (pattern/date/store); NON sovrascrive l'LLM. È LO STAGE clause-derive (esito PROV.3 6/7: già ben costruito, count-cap nidificati; non sussumere)",
          adr="0177"),
    Guard("align_framework_action_pairs",
          _align_framework_action_pairs,
          scope="routing", writes=frozenset({"step.tool", "args.*"}),
          reads=frozenset({"intent.actions", "query", "catalog"}),
          rationale="DOPO fill_clause_args, che e' quando il piano ha gli ingressi: un fratello che CONSUMA il produttore a monte e' una scelta deliberata, uno che lo ignora e' un misroute. Un'azione si copre con la COPPIA (verbo,oggetto): le due proiezioni separate possono essere entrambe soddisfatte mentre nessuno esegue la coppia chiesta (turn «dimmi la via piu' vicina»: get coperto da get_location, places da find_places, reverse-geocoding da nessuno)",
          adr="0177"),
    Guard("normalize_result_folder_exclusion",
          lambda fw, i, q, c: _normalize_result_folder_exclusion(fw, q, c),
          scope="per-clause",
          writes=frozenset({"args.name_regex", "args.where_field",
                            "args.where_regex", "args.from_step"}),
          reads=frozenset({"query", "step.tool"}),
          rationale="esclusione esplicita Risultati_Metnos_*: il predicato deve operare sul path completo, mai sul solo nome file; ripara anche alterazioni ortografiche del token",
          adr="0177"),
    Guard("resolve_store_field_refs",
          lambda fw, i, q, c: _resolve_store_field_refs(fw),
          scope="structure", writes=frozenset({"args.*"}),
          reads=frozenset({"step"}),
          rationale="risolve i riferimenti ${stepN.field} negli args (contesto-turno, resta)",
          adr="0177"),
    Guard("route_mail_delete_to_trash",
          lambda fw, i, q, c: _route_mail_delete_to_trash(fw, c),
          scope="routing", writes=frozenset({"step.tool", "args.dst_folder"}),
          reads=frozenset({"catalog"}),
          rationale="delete_messages→move_messages(dst=Trash) (mail non ha delete, §5)",
          adr="0177"),
    Guard("route_filename_pattern_to_find",
          lambda fw, i, q, c: _route_filename_pattern_to_find(fw, q, c),
          scope="routing", writes=frozenset({"step.tool", "args.pattern"}),
          reads=frozenset({"query", "catalog"}),
          rationale="instrada un pattern-nomefile allo step find",
          adr="0177"),
    Guard("align_provider_client",
          lambda fw, i, q, c: _align_provider_client(fw, q, c),
          scope="cross-clause", writes=frozenset({"args.client"}),
          reads=frozenset({"query", "catalog"}),
          rationale="allinea l'arg client/provider. NB (PROV.3): client è clause-derived sui tool multi-provider (da testo→gw), NON runtime puro — non sussumibile da runtime-resolve",
          adr="0136"),
    Guard("scope_sink_provider_to_clause",
          lambda fw, i, q, c: _scope_sink_provider_to_clause(fw, q, c),
          scope="cross-clause", writes=frozenset({"args.client"}),
          reads=frozenset({"clause", "query"}),
          rationale="imposta client esplicito sul sink clause-scoped (no bleed dalla query). NB (PROV.3): valore dal TESTO della clausola, non sussumibile da runtime-resolve",
          adr="0136"),
    Guard("ensure_health_arg",
          lambda fw, i, q, c: _ensure_health_arg(fw, q, c),
          scope="per-clause",
          writes=frozenset({"args.include_health", "args.sensor_domains",
                            "args.sensor_types"}),
          reads=frozenset({"query"}),
          rationale="§7.9 (turn b66ec6f3, 796e3cf6): completa get_processes per query hardware/status; include_health espone le sezioni e stato generale/temperatura selezionano anche il provider termico CPU. Le query su altre sezioni restano selettive",
          adr="0177"),
    Guard("ensure_proximity_center",
          lambda fw, i, q, c: _ensure_proximity_center(fw, q, c),
          scope="cross-clause", writes=frozenset({"args.near", "step"}),
          reads=frozenset({"query", "catalog", "step.tool", "args.near", "args.subject", "args.verify"}),
          rationale="§7.9: proximity searches need a real centre. Empty near or an exact server identity resolve through get_location for the requested actor/server subject. Reuse only a matching producer; preserve coordinates, named places and existing references",
          adr="0177"),
    Guard("route_folder_size",
          lambda fw, i, q, c: _route_folder_size(fw, q, c),
          scope="routing", writes=frozenset({"step.tool", "step", "args.recursive", "args.key"}),
          reads=frozenset({"query", "catalog"}),
          rationale="§7.9 size-misroute (turn 5cdf80d0): «quanto è grande la cartella X» = peso dei file ricorsivi. (A) strutturale: compute(sum,size)←find_dirs → find_files(recursive)+key→size. (B) intento (concept fs.size_query, lessico IT+EN): find_dirs terminale da solo → find_files(recursive)+compute(sum,size). Peso cartella ≠ conteggio sottodir",
          adr="0177"),
    Guard("degenerate_find_to_list",
          lambda fw, i, q, c: _degenerate_find_to_list(fw, i, c),
          scope="routing", writes=frozenset({"step.tool", "args.*"}),
          reads=frozenset({"query", "catalog"}),
          rationale="find_files(base_path) senza selettore → list_dirs (tool-choice, non args)",
          adr="0177"),
    Guard("normalize_document_report_pipeline",
          _normalize_document_report_pipeline,
          scope="cross-clause", writes=frozenset({"step"}),
          reads=frozenset({"intent.actions", "query", "catalog"}),
          rationale="workflow documentale find/extract/spreadsheet/archive -> una dataflow create-only con dedup, audit e output sul target",
          adr="0177"),
    Guard("normalize_multisource_entity_report_pipeline",
          _normalize_multisource_entity_report_pipeline,
          scope="cross-clause", writes=frozenset({"step"}),
          reads=frozenset({"intent.actions", "query", "catalog"}),
          rationale="workflow con almeno tre sorgenti fra file/mail/calendario/contatti -> estrazioni indipendenti, schema comune, riconciliazione e sink create-only alimentati dallo stesso carrier",
          adr="0177"),
    Guard("normalize_message_event_report_pipeline",
          _normalize_message_event_report_pipeline,
          scope="cross-clause", writes=frozenset({"step"}),
          reads=frozenset({"intent.actions", "query", "catalog"}),
          rationale="workflow email+calendario -> schema comune, batching bounded, dedup/conflitti e due output create-only",
          adr="0177"),
    Guard("point_self_references_back",
          lambda fw, i, q, c: _point_self_references_back(fw),
          scope="structure", writes=frozenset({"step"}),
          reads=frozenset({"args.from_step"}),
          rationale="uno step con from_step uguale alla propria posizione legge lo step precedente (errore di conteggio)",
          adr="0177"),
    Guard("feed_sheets_their_records",
          lambda fw, i, q, c: _feed_sheets_their_records(fw, q),
          scope="cross-clause", writes=frozenset({"step"}),
          reads=frozenset({"query", "step.tool", "args.from_step", "args.path", "args.paths", "args.values"}),
          rationale="§4.3: un foglio riceve i record, non un describe_entries o la lettura di un file mai nominato messi davanti",
          adr="0177"),
    Guard("bind_sheet_writes_to_their_source",
          lambda fw, i, q, c: _bind_sheet_writes_to_their_source(fw, q),
          scope="cross-clause", writes=frozenset({"args.path", "args.sheet_name"}),
          reads=frozenset({"query", "step.tool", "args.from_step", "args.sheet_name",
                           "args.spreadsheet_id", "args.path", "args.range", "args.client"}),
          rationale="le schede nominate che condividono le righe usano il file locale appena creato o il foglio sorgente",
          adr="0177"),
    Guard("propagate_sink_schema_to_extract",
          lambda fw, i, q, c: _propagate_sink_schema_to_extract(fw, q, c),
          scope="cross-clause", writes=frozenset({"args.fields", "args.columns", "args.column_specs"}),
          reads=frozenset({"query", "catalog", "step.tool", "args.from_step", "args.fields",
                           "args.columns", "args.column_specs", "args.@record_schema"}),
          rationale="le colonne comuni seguono i campi estratti e le colonne calcolate esplicite seguono la scheda che le produce",
          adr="0177"),
    Guard("enforce_complete_sink_cardinality",
          lambda fw, i, q, c: _enforce_complete_sink_cardinality(fw, c),
          scope="cross-clause",
          writes=frozenset({"args.@presentation_limit"}),
          reads=frozenset({"catalog", "step.tool", "args.from_step",
                           "args.from_steps"}),
          rationale="contratto dataflow dichiarativo: un sink completo disattiva soltanto i cap di presentazione impliciti lungo la propria lineage; i limiti espliciti restano intatti",
          adr="0177"),
    Guard("normalize_grouped_artifact_templates",
          lambda fw, i, q, c: _normalize_grouped_artifact_templates(fw, q),
          scope="cross-clause",
          writes=frozenset({"args.path_template", "args.content_template"}),
          reads=frozenset({"query", "args.fields"}),
          rationale="risolve il placeholder virtuale group_key dalla clausola group-by e dallo schema strutturato, senza inferenze di dominio",
          adr="0177"),
    Guard("enforce_create_only_artifact_policy",
          lambda fw, i, q, c: _enforce_create_only_artifact_policy(fw, q, c),
          scope="cross-clause",
          writes=frozenset({"step.tool", "args.path", "args.paths",
                            "args.mode", "args.exist_ok"}),
          reads=frozenset({"query", "catalog", "step.tool"}),
          rationale="vincolo no-overwrite uniforme: cartella per-turno, collision refusal e sink spreadsheet create-only per ogni dominio",
          adr="0177"),
    Guard("bind_site_record_navigation",
          lambda fw, i, q, c: _bind_site_record_navigation(fw),
          scope="cross-clause", writes=frozenset({"args._record_mode",
                                                 "args.include_screenshot",
                                                 "framework.runtime_step_cap"}),
          reads=frozenset({"step.tool", "step.args"}),
          rationale="lega l'osservazione dei record alla navigazione sorgente e legge il testo senza allegare screenshot intermedi",
          adr="sites-record-observation"),
    Guard("resolve_named_folder",
          lambda fw, i, q, c: _resolve_named_folder(fw, i, q),
          scope="per-clause", writes=frozenset({"step.args", "steps"}),
          reads=frozenset({"intent.object", "query", "step.tool", "step.args"}),
          rationale="una cartella nominata nella richiesta è l'ingresso del passo, non un luogo da localizzare (turni 70351e11, de44f916).",
          adr="0237"),
    Guard("copy_instead_of_invented_write",
          lambda fw, i, q, c: _copy_instead_of_invented_write(fw, q, c),
          scope="structure", writes=frozenset({"step.tool", "step.args"}),
          reads=frozenset({"query", "step.tool", "step.args", "catalog"}),
          rationale="contenuto assente dalla richiesta + un'altra sorgente nominata = copia, mai testo inventato dichiarato come copia (turno 6978422a)",
          adr="0237"),
    Guard("partition_plan_to_served_form",
          lambda fw, i, q, c: _partition_plan_to_served_form(fw, c, query=q),
          scope="structure",
          writes=frozenset({"args.*", "args.group_by", "args.dst_template", "args.path_template"}),
          reads=frozenset({"query", "catalog", "step.tool", "args.*"}),
          rationale="La ripartizione exact conserva il risultato; separate confronta prima l’intero insieme e poi raggruppa le righe, salvo restrizione esplicita dal lessico rivisto. Destinazioni dalle copie effettive, con percorsi relativi conservati (S-011)",
          adr="0244"),
    Guard("complete_partition_sheets",
          lambda fw, i, q, c: complete_partition_sheets(fw, c, query=q),
          scope="structure", writes=frozenset({"args.columns", "args.column_specs"}),
          reads=frozenset({"query", "catalog", "step.tool", "args.*"}),
          rationale="Senza colonne scelte dalla persona, conserva tutti i campi delle righe ripartite, inclusi cartella e percorsi correlati (S-011 C3)",
          adr="0244"),
    # What the sentence itself says about an argument the planner only has to
    # copy from it (`request_grounding`): declared and tested in that module.
    *_request_grounding_guards(Guard),
    Guard("strip_unknown_args",
          lambda fw, i, q, c: _strip_unknown_args(fw, c),
          scope="structure", writes=frozenset({"args.*"}),
          reads=frozenset({"catalog"}),
          rationale="ULTIMA per costruzione: l'esenzione guard_owned dell'ingresso e' per nome nudo e cresce a ogni guardia nuova (21 nomi, incluso path/mode/exist_ok/dst_folder, esenti su OGNI tool). Non si chiude all'ingresso senza accecare chi legge quegli arg come prova; si chiude qui, dove nessuno deve piu' leggerli. Ingresso tollerante, uscita conforme ai manifest",
          adr="0177"),
)


# CP5.4 (ADR 0177 T2/M4, 6/7): contatore per-guard = la METRICA dello spike
# grammar-on-args. Un guard che MUTA il framework «spara» — meno spari con la
# grammar-args = i guard diventano no-op perché l'LLM non produce più l'errore.
# Strumentazione passiva (snapshot pre/post): NON cambia il comportamento dei
# guard.
#
# ACCESA di default dal 6/8, e persistente (`engine/guard_stats.py`). Prima era
# spenta e viveva solo in memoria di processo: nessuno sapeva quali guardie
# sparassero ancora, quindi nessuna si poteva ritirare, quindi il loro numero
# poteva solo salire. Costo misurato: 0,03 ms per piano (0,369 → 0,399 ms
# sull'intera pipeline). Si spegne con METNOS_GUARD_FIRE_COUNT=0.
_GUARD_FIRE_COUNTS: dict = {}


def guard_fire_counts() -> dict:
    """Copia dei conteggi di fire per-guard (per il bench A/B)."""
    return dict(_GUARD_FIRE_COUNTS)


def reset_guard_fire_counts() -> None:
    _GUARD_FIRE_COUNTS.clear()


def _partition_plan_to_served_form(framework: Framework,
                                   catalog: Optional[list], *, query: str = "") -> Framework:
    """Normalize partition plans; a disproved destination is a terminal refusal."""
    try:
        from .partition_plans import normalize_partition_plan
        return normalize_partition_plan(
            framework, catalog, query=query, owner=_PARTITION_LOCAL_OWNER.get())
    except PartitionDestinationError as exc:
        exc.framework = framework
        raise
    except Exception as exc:  # noqa: BLE001 - a guard never breaks a turn
        log.warning("partition_plan_to_served_form skipped: %r", exc)
        return framework


def _partition_destination_boundary(run):
    """Scope request bindings and keep typed refusals outside planning retries."""
    @wraps(run)
    def guarded(*args, **kwargs):
        started_at = time.time()
        context = kwargs.get("runtime_ctx") or {}
        owner = "" if context.get("target_device") else str(context.get("owner_user_id") or "")
        token = _PARTITION_LOCAL_OWNER.set(owner)
        site_token = _SITE_INVOCATION_URL.set(context.get("site_invocation_url") or "")
        try:
            return run(*args, **kwargs)
        except PartitionDestinationError as exc:
            from messages import get as _msg_get
            framework = getattr(exc, "framework", None)
            log.warning("[partition_destination] refused step%s: %s",
                        exc.step, exc.reason)
            return DispatchResult(
                final_text=_msg_get("MSG_PARTITION_DESTINATION_UNPROVEN"),
                final_kind="error", match_source="partition_destination",
                framework_hash=(compute_framework_hash(framework)
                                if framework is not None else ""),
                elapsed_ms=int((time.time() - started_at) * 1000),
                error_class="wrong_args")
        finally:
            _SITE_INVOCATION_URL.reset(site_token)
            _PARTITION_LOCAL_OWNER.reset(token)
    return guarded


def _apply_deterministic_structure_guards(framework: Framework, intent,
                                          query: str,
                                          catalog: Optional[list]) -> Framework:
    """Guard DETERMINISTICI di struttura (no LLM, IDEMPOTENTI — proprietà
    misurata: 33/33 piani reali L0+L1+flagship, sweep S3 5/7 + test T4),
    condivisi da L0/L1 (hit cache) e L3 (proposer). L'ordine delle guardie
    è il CONTRATTO dichiarato in `GUARD_PIPELINE` (ADR 0177 T3). NON
    include il re-propose LLM dei dropped: quello resta L3-only."""
    import os as _os
    _count = (_os.environ.get("METNOS_GUARD_FIRE_COUNT", "1") == "1"
              and _PLANNING_MEASURE.get() is None)
    if _count:
        try:
            from . import guard_stats as _gs
        except Exception:  # noqa: BLE001 — la misura non blocca mai un turno
            _gs = None
    for _g in GUARD_PIPELINE:
        if _count:
            try:
                _before = framework.to_dict()
            except Exception:
                _before = None
            try:
                framework = _g.fn(framework, intent, query, catalog)
            finally:
                _measure("observe", _g.name, framework)
            try:
                _fired = (_before is not None
                          and framework.to_dict() != _before)
                if _fired:
                    _GUARD_FIRE_COUNTS[_g.name] = _GUARD_FIRE_COUNTS.get(_g.name, 0) + 1
                if _gs is not None and _before is not None:
                    _gs.record(_g.name, _fired)
            except Exception:
                pass
        else:
            try:
                framework = _g.fn(framework, intent, query, catalog)
            finally:
                _measure("observe", _g.name, framework)
    if _count and _gs is not None:
        try:
            _gs.end_plan()
        except Exception:  # noqa: BLE001
            pass
    return framework


def _finalize_framework_for_run(framework: Framework, intent, query: str,
                                catalog: Optional[list],
                                runtime_ctx, *, seeds=()) -> Framework:
    """Preparazione UNIVERSALE di un piano PRIMA dell'esecuzione (10/7, turn
    1f1eb714): guard deterministici (l'ULTIMA parola su OGNI piano fresco, ADR
    0177 T3) → output_policy → clausola ordinamento → consent gate → mass gate.

    UNICA fonte per L3 E recovery: il challenger della recovery era l'unico
    path che eseguiva un piano SENZA la pipeline guard → un fallimento remoto
    scivolava a `get_location` per una domanda sull'IP (mai riallineato
    all'intent). Un path che esegue un piano senza passare da qui reintroduce
    quella classe di regressione. I guard sono idempotenti (T4): la doppia
    passata sul path normale è un no-op."""
    _site_url = (runtime_ctx or {}).get("site_invocation_url")
    if _site_url:
        framework = _bind_site_invocation(framework, _site_url)
        _measure("observe", "_bind_site_invocation", framework)
    _mail_names = (runtime_ctx or {}).get("mail_invocations")
    framework = _apply_deterministic_structure_guards(
        framework, intent, query, catalog)
    if _site_url:
        framework = _bind_site_invocation(framework, _site_url)
        _measure("observe", "_bind_site_invocation", framework)
    if _mail_names:
        framework = _bind_mail_invocation(framework, _mail_names, catalog)
        _measure("observe", "_bind_mail_invocation", framework)
    if any(step.tool == "act_sites" for step in framework.steps):
        # Argument names only: what the site pilot will receive, for diagnosis.
        log.info("[site_plan] %s", [
            (step.tool, sorted(step.args)) for step in framework.steps
            if step.tool.endswith("_sites")])
    # Output-policy deterministica (matrice intent×data_kind → modo, §7.9):
    # il runtime — non il proposer — sceglie il TERMINALE di presentazione.
    if is_output_policy_enabled():
        try:
            from output_policy import normalize_terminal
            framework, _op_info = normalize_terminal(
                framework, intent, query, catalog=catalog)
            _measure("observe", "normalize_terminal", framework)
            if _op_info.get("action") not in ("", "noop"):
                log.info("[output_policy] mode=%s action=%s producer-kind=%s",
                         _op_info.get("mode"), _op_info.get("action"),
                         _op_info.get("data_kind"))
        except Exception as ex:
            log.warning("output_policy normalize_terminal noop: %r", ex)
    # Clausola «ordina/raggruppa per X» (§7.9): garantita a valle del
    # proposer — l'LLM non è tenuto a tradurla, la traduzione è codice.
    framework = _apply_ordering_clause(framework, query, catalog)
    _measure("observe", "_apply_ordering_clause", framework)
    from vaglio import request_action_plan
    framework.request_action_rejection = request_action_plan(framework, query, runtime_ctx, catalog, seeds=seeds)
    if framework.request_action_rejection is not None:
        return framework
    # consent-gate (20/6): turno schedulato + pipeline outbound (send_*) →
    # get_approval prima del send. Dopo l'ordinamento, prima dell'esecuzione.
    framework = _insert_consent_gate_if_scheduled(framework, query, runtime_ctx)
    _measure("observe", "_insert_consent_gate_if_scheduled", framework)
    # Data-egress gate: un capability manifest puo' dichiarare quali argomenti
    # vengono inviati a un servizio esterno. Se valorizzati, consenso JIT.
    framework = _insert_outbound_data_gate(
        framework, query, runtime_ctx, catalog)
    _measure("observe", "_insert_outbound_data_gate", framework)
    from empty_folder_removal import prepare
    framework = prepare(framework, query, catalog)
    # mass-mutation gate (6/7): delete/move di massa → conferma umana.
    framework = _insert_mass_mutation_gate(framework, query, runtime_ctx,
                                           catalog=catalog)
    _measure("observe", "_insert_mass_mutation_gate", framework)
    return framework


def _bind_site_invocation(framework: Framework, url: str) -> Framework:
    """Pin a resolved site entry without changing broker authorization."""
    from sites_origin import origin_of_url
    if not origin_of_url(url):
        return framework
    steps = []
    for step in framework.steps:
        args = dict(step.args or {})
        if step.tool == "open_sites":
            args["urls"] = [url]
        elif step.tool == "login_sites":
            # The broker derives the credential host from the real session.
            args.pop("domain", None)
        steps.append(StepSpec(
            tool=step.tool, args=args,
            if_prev_entries_nonempty=step.if_prev_entries_nonempty,
        ))
    return Framework(
        steps=steps, fillers=dict(framework.fillers),
        final_message=framework.final_message,
        runtime_step_cap=framework.runtime_step_cap,
    )


def _bind_mail_invocation(framework: Framework, mail: dict,
                          catalog: Optional[list]) -> Framework:
    """Choose the mailbox a request names, as the site entry above does.

    Only steps on messages taking an `account` change. A name the planner
    wrote as the account becomes its mailbox. A name found in the request
    becomes the account unless the planner asked for all or several
    mailboxes, or used that name as text in another argument (a subject or a
    search word, not a mailbox). Several mailboxes named stay the planner's
    choice: reading two mailboxes is a valid request.
    """
    names = mail.get("names") if isinstance(mail, dict) else None
    if not isinstance(names, dict) or not names:
        return framework
    matched = [m for m in (mail.get("matched") or []) if isinstance(m, dict)]
    targets = {m.get("target") for m in matched}
    single = next(iter(targets)) if len(targets) == 1 else ""
    matched_keys = [str(m.get("name_key") or "") for m in matched]
    # The default mail provider only: a provider-qualified tool would read
    # `account` with that provider's meaning, not as a mailbox name.
    accounts = {
        _entry_name(entry) for entry in (catalog or [])
        if _entry_name(entry).split("_")[1:] == ["messages"]
        and "account" in ((_entry_schema(entry).get("properties") or {}))
    }

    def _folded(value) -> str:
        return " ".join(str(value).casefold().split())

    def _mapped(value):
        if isinstance(value, str):
            return names.get(_folded(value), value)
        if isinstance(value, list):
            return [names.get(_folded(v), v) if isinstance(v, str) else v
                    for v in value]
        return value

    steps = []
    changed = False
    for step in framework.steps:
        args = dict(step.args or {})
        if step.tool in accounts:
            current = args.get("account")
            account = _mapped(current)
            several = (isinstance(account, list)
                       or (isinstance(account, str)
                           and account.strip().casefold() == "all"))
            as_text = any(
                key in _folded(value)
                for name, value in args.items()
                if name != "account" and isinstance(value, str)
                for key in matched_keys if key)
            if single and not several and not as_text:
                account = single
            if account != current and account is not None:
                args["account"] = account
                changed = True
        steps.append(StepSpec(
            tool=step.tool, args=args,
            if_prev_entries_nonempty=step.if_prev_entries_nonempty,
        ))
    if not changed:
        return framework
    log.info("[mail_invocation] mailbox chosen by the user's names")
    return Framework(
        steps=steps, fillers=dict(framework.fillers),
        final_message=framework.final_message,
        runtime_step_cap=framework.runtime_step_cap,
    )


def _insert_consent_gate_if_scheduled(framework, query: str, runtime_ctx):
    """§7.9 consent-gate (20/6/2026): in un turno SCHEDULATO una pipeline che
    comunica verso l'ESTERNO (`send_*`) NON parte senza consenso umano →
    inserisce un `get_approval` PRIMA della prima azione `send_*`, con riassunto
    (conteggio) dal produttore a monte. La pausa+ripresa la gestisce FIX 1
    (gate-resume): on-approve la pipeline si riesegue PULITA col gate auto-passato.

    Universale §7.9: il gate e' inserito dal RUNTIME (deterministico), non
    composto dal proposer — cosi' la pipeline compone pulita (variant A) e
    l'ordine/from_step restano corretti. Skip se: ripresa post-approvazione
    (`_gate_approved`), turno NON schedulato, o gate gia' presente. No-op se
    nessun send_*."""
    try:
        if (runtime_ctx or {}).get("_gate_approved"):
            return framework
        from treated_issues_guard import is_scheduled_turn
        if not is_scheduled_turn():
            return framework
        steps = list(getattr(framework, "steps", None) or [])
        if any((s.tool or "") == "get_approval" for s in steps):
            return framework
        first_send = next((idx for idx, s in enumerate(steps)
                           if (s.tool or "").startswith("send_")), None)
        if first_send is None:
            return framework
        # Conteggio: lo step che il SEND consuma (from_step) = gli item che
        # partiranno DAVVERO (post-filtro), non il produttore grezzo a monte.
        # Fallback: il produttore find/read/get/list piu' vicino. ${stepN.@count}
        # risolto a runtime dall'engine (ora anche negli args, vedi executor).
        count_1based = None
        fs = steps[first_send].args.get("from_step")
        if isinstance(fs, int) and 1 <= fs <= first_send:
            count_1based = fs
        else:
            for j in range(first_send - 1, -1, -1):
                if (steps[j].tool or "").split("_", 1)[0] in (
                        "find", "read", "get", "list"):
                    count_1based = j + 1
                    break
        from messages import get as _msg_get
        if count_1based:
            # Prompt con riassunto BREVE per-item (Roberto 20/6: dire COSA si
            # approva, non solo quanti) — `@brief` rende «#53 titolo…; #54 …»
            # dal produttore a monte del send. `@count` resta per il numero.
            # I due magic si risolvono a runtime (executor); il brief e' capato
            # (3 item) per stare nel limite prompt di get_approval.
            prompt = _msg_get("MSG_CONSENT_GATE_OUTBOUND_BRIEF",
                              n=f"${{step{count_1based}.@count}}",
                              brief=f"${{step{count_1based}.@brief}}")
        else:
            prompt = _msg_get("MSG_CONSENT_GATE_OUTBOUND")
        from .types import StepSpec
        # channel+actor dal runtime_ctx → get_approval rende il FORM A PULSANTI
        # nativo del canale (Telegram inline: Approva/Disapprova/Annulla) invece
        # del fallback testuale, e salva il dialog pending sotto il sender
        # CORRETTO («telegram:example») così il tap/ripresa lo ritrova. Roberto
        # 20/6: il gate DEVE usare i pulsanti, non una risposta digitata.
        rc = runtime_ctx or {}
        # timeout generoso: un'approvazione SCHEDULATA outbound si tappa con
        # comodo (Telegram, anche minuti/ore dopo) → 1h (= cap get_approval),
        # non il default. Roberto 20/6: niente quick-close in conversazione.
        gate_args = {
            "prompt": prompt,
            "on_approve": {"tool": "final_answer", "args": {}},
            "timeout_s": 3600,
            "channel": rc.get("channel") or "",
            "actor": rc.get("actor") or "",
        }
        if count_1based:
            # §2.11/§2.8: outbound VUOTO = niente da approvare. `guard_count` si
            # risolve a runtime (${stepN.@count}); se il produttore ha 0 item,
            # get_approval passa trasparente SENZA dialog (niente «approvo 0
            # elementi?», bug live 22/6). Il send a valle resta no-op onesto.
            gate_args["guard_count"] = f"${{step{count_1based}.@count}}"
        gate = StepSpec(tool="get_approval", args=gate_args)
        framework.steps = steps[:first_send] + [gate] + steps[first_send:]
        log.info("[consent_gate] get_approval inserito prima di send "
                 "(turno schedulato, outbound)")
        return framework
    except Exception as ex:  # noqa: BLE001 — best-effort
        log.warning("[consent_gate] noop: %r", ex)
        return framework


def _insert_outbound_data_gate(framework, query: str, runtime_ctx, catalog):
    """Inserisce consenso JIT per dati locali dichiarati come outbound.

    Il contratto e' nel manifest, sulla capability effettiva:
    ``outbound_args=["local_context", ...]``. Il runtime non interpreta il
    payload e non conosce executor specifici; verifica solo che almeno un
    carrier dichiarato sia valorizzato. La ripresa usa il gate-resume comune.
    Executor legacy/non annotati restano invariati.
    """
    saw_outbound_contract = False
    try:
        if (runtime_ctx or {}).get("_gate_approved"):
            return framework
        steps = list(getattr(framework, "steps", None) or [])
        cat_by_name = {getattr(item, "name", None): item
                       for item in (catalog or [])}
        target_idx = None
        target_tool = ""
        outbound_args: list[str] = []
        for idx, step in enumerate(steps):
            executor = cat_by_name.get(step.tool or "")
            if executor is None:
                continue
            schema = getattr(executor, "args_schema", None) or {}
            args = step.args if isinstance(step.args, dict) else {}
            raw_capabilities = getattr(executor, "capabilities", None) or []
            if any(isinstance(capability, dict)
                   and bool(capability.get("outbound_args"))
                   for capability in raw_capabilities):
                saw_outbound_contract = True
            try:
                from capabilities import effective_capabilities
                capabilities = effective_capabilities(
                    raw_capabilities, schema, args)
            except Exception:
                capabilities = raw_capabilities
            declared = []
            for capability in capabilities:
                if not isinstance(capability, dict):
                    continue
                for arg_name in capability.get("outbound_args") or []:
                    if (isinstance(arg_name, str) and arg_name in args
                            and bool(args.get(arg_name))
                            and arg_name not in declared):
                        declared.append(arg_name)
            if declared:
                target_idx, target_tool, outbound_args = idx, step.tool, declared
                break
        if target_idx is None:
            return framework
        # Un gate gia' posto PRIMA del trasferimento copre la stessa ripresa.
        if any((step.tool or "") == "get_approval"
               for step in steps[:target_idx]):
            return framework
        from messages import get as _msg_get
        from .types import StepSpec
        rc = runtime_ctx or {}
        gate = StepSpec(tool="get_approval", args={
            "prompt": _msg_get(
                "MSG_CONSENT_GATE_EXTERNAL_CONTEXT", tool=target_tool),
            "on_approve": {"tool": "final_answer", "args": {}},
            "timeout_s": 3600,
            "channel": rc.get("channel") or "",
            "actor": rc.get("actor") or "",
        })
        framework.steps = steps[:target_idx] + [gate] + steps[target_idx:]
        log.info(
            "[outbound_data_gate] consenso inserito prima di %s per args=%s",
            target_tool, outbound_args,
        )
        return framework
    except Exception as ex:  # noqa: BLE001 — fail-safe below
        # Un'annotazione outbound non deve degradare fail-open o diventare un
        # framework vuoto presentato come successo. Per i contratti annotati
        # fermiamo il turno PRIMA dell'invio; i legacy restano invariati.
        if saw_outbound_contract:
            raise RuntimeError(
                "outbound data gate preflight failed; external call blocked"
            ) from ex
        log.warning("[outbound_data_gate] legacy noop: %r", ex)
        return framework


# Verbi fs DISTRUTTIVI/RILOCANTI (rimuovono o spostano dati esistenti): una
# operazione di massa su questi merita conferma umana. write/create sono
# additivi → fuori (primo taglio, bug live 1ba8e2c4 6/7 era una delete).
_MASS_MUTATION_VERBS = ("delete", "move")
_MASS_ACTION_KEY = {verb: ACTION_MESSAGE_KEYS[verb] for verb in _MASS_MUTATION_VERBS}


def _mass_mutation_threshold() -> int:
    """Soglia oltre cui un'op distruttiva di massa chiede conferma. Env
    METNOS_MASS_MUTATION_THRESHOLD (default 20). ≤0 = gate DISATTIVATO."""
    try:
        return int(os.environ.get("METNOS_MASS_MUTATION_THRESHOLD", "20"))
    except (TypeError, ValueError):
        return 20


def _glob_paths_to_find_files(paths) -> Optional[dict]:
    """Se `paths` (lista inline di un delete/move) contiene GLOB con un UNICO
    parent, ritorna gli args find_files che li materializza (base_path +
    patterns, non ricorsivo = semantica `/dir/*`). None se: nessun glob (il
    conteggio è già len(paths)), parent multipli, o parent glob-ato. OS-agnostico
    (ntpath/posixpath) per i path di device Windows. §7.9 string-ops, niente stat
    (il path può essere remoto)."""
    if not isinstance(paths, list) or not paths:
        return None
    if not any(isinstance(p, str) and any(c in p for c in "*?") for p in paths):
        return None  # nessun glob → len(paths) è già il conteggio vero
    import ntpath
    import posixpath
    parents, bases = set(), []
    for p in paths:
        if not isinstance(p, str) or not p:
            return None
        mod = ntpath if ("\\" in p or (len(p) > 1 and p[1] == ":")) else posixpath
        parent, base = mod.dirname(p), mod.basename(p)
        if not parent or not base or any(c in parent for c in "*?"):
            return None
        parents.add(parent)
        bases.append(base)
    if len(parents) != 1:
        return None
    return {"base_path": next(iter(parents)),
            "patterns": sorted(set(bases)), "recursive": False}


def _rows_behind(steps, source: int) -> list[int]:
    """The step a removal reads and the steps that one read in turn (1-based),
    nearest first: where the rows it acts upon came from."""
    chain: list[int] = []
    while isinstance(source, int) and not isinstance(source, bool) \
            and 1 <= source <= len(steps) and source not in chain:
        chain.append(source)
        args = steps[source - 1].args
        source = args.get("from_step") if isinstance(args, dict) else None
    return chain


def _what_the_question_adds(steps, idx: int, source, catalog) -> str:
    """Said after the question itself: which record of each group stays, when
    a step behind chose by age, and any ceiling that cut the rows on the way
    (`${stepN.@cut}` is empty when nothing was cut)."""
    from request_grounding import kept_note

    said = [kept_note(steps, idx, catalog)]
    said += [f"${{step{position}.@cut}}" for position in _rows_behind(steps, source)]
    return "".join(" " + text for text in said if text)


_PARTITION_QUESTION_LIMIT = 600  # Kept equal to get_approval by a contract test.


def _partition_question_text(template, resolved, history, *, fixed_note="", refused_files=None):
    """Finish a partitioned question only once its counts and files exist.

    This is presentation, after resolution: it changes no gate argument other
    than prompt. The original total/criterion stay; only whole folder counts
    may give way to an explicit count of the omitted folders and copies.
    """
    import re
    from partitioned_runs import counts_text
    from messages import get as message

    reference = re.search(r"\$\{step(\d+)\.@by_partition\}", str(template or ""))
    if not isinstance(resolved, str) or not reference and not fixed_note:
        return resolved
    source = int(reference.group(1)) - 1 if reference else -1
    result = history[source].result if 0 <= source < len(history) else None
    result = result if isinstance(result, dict) else {}
    from .executor import _find_list_of_dicts

    rows = next((result[key] for key in ("entries", "results", "items")
                 if isinstance(result.get(key), list) and result[key]),
                _find_list_of_dicts(result))
    unbounded = counts_text(rows, excluded_files=result.get("excluded_files"))
    if not unbounded and not fixed_note:
        return resolved
    fixed = " ".join((resolved.replace(unbounded, "", 1) if unbounded else resolved).split())
    if fixed_note:
        fixed += " " + fixed_note

    # Exactly the successful producer TurnLog will attach. A planned filename,
    # an unsuccessful write, or a file that does not exist is not a delivery.
    from agent_runtime import _derive_file_attachments

    for step in reversed(history):
        produced = step.result if isinstance(step.result, dict) else {}
        if not produced.get("ok"):
            continue
        attachments = _derive_file_attachments(step.tool, produced)
        if not attachments:
            continue
        sheet = next((item for item in attachments if item.get("mime") in {
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.ms-excel", "application/vnd.oasis.opendocument.spreadsheet",
            "text/csv",
        }), None)
        if sheet:
            fixed += " " + message("MSG_PARTITION_QUESTION_SHEET", name=sheet["basename"])
        break
    fixed = " ".join(fixed.split())
    if len(fixed) > _PARTITION_QUESTION_LIMIT:
        raise ValueError(message("MSG_MUTATION_QUESTION_TOO_LONG"))
    try:
        bounded = counts_text(rows, max_chars=_PARTITION_QUESTION_LIMIT - len(fixed) - 2, excluded_files=result.get("excluded_files"),
                              field_roles=result.get("entry_field_roles"), refused_files=refused_files)
    except ValueError:
        raise ValueError(message("MSG_MUTATION_QUESTION_TOO_LONG")) from None
    return "\n\n".join(part for part in (fixed, bounded) if part)


def _insert_mass_mutation_gate(framework, query: str, runtime_ctx, *,
                               threshold: Optional[int] = None,
                               prompt_for: Optional[Callable] = None,
                               catalog=None):
    """§2.11/§7.9 (bug live 1ba8e2c4, 6/7: recovery ha espanso una dir in 681
    delete remote senza conferma → 195 file persi). Inserisce un `get_approval`
    PRIMA della prima azione DISTRUTTIVA di massa (delete_/move_) con
    `guard_count`+`guard_threshold`: il gate CHIEDE solo se gli item superano la
    soglia, altrimenti passa trasparente (una delete di 3 file non disturba).

    Universale §7.9: inserito dal RUNTIME (deterministico) DOPO il coerce (i suoi
    arg guard_* non sono soggetti a Guard #0). Copre sia i piani normali sia
    quelli RICOSTRUITI dalla recovery (chiamato in entrambi i path). La pausa+
    ripresa riusa il gate-resume esistente (on-approve la pipeline si riesegue
    col gate auto-passato). Skip: ripresa post-approvazione, gate già presente,
    soglia disattivata, nessuna azione di massa o conteggio sotto soglia.

    ``threshold`` is the caller's own rule in place of the configured one: 0
    asks before any removal or move, whatever the number of items and even
    when they cannot be counted (the rest of a request resumed after a long
    job, ``lre_answers``). ``prompt_for(verb, n)`` then words the question,
    with ``n`` None when the items cannot be counted."""
    try:
        if (runtime_ctx or {}).get("_gate_approved"):
            return framework
        thr = _mass_mutation_threshold() if threshold is None else int(threshold)
        if threshold is None and thr <= 0:
            return framework
        # Turni SCHEDULATI: azione INTENZIONALE pre-autorizzata da chi l'ha
        # pianificata, e nessun umano può approvare nell'istante → gate SKIP
        # (altrimenti la manutenzione notturna resta appesa). Specularmente al
        # consent-gate outbound, che invece è schedulato-ONLY. La protezione
        # mira alla delete INTERATTIVA a sorpresa (bug 1ba8e2c4).
        try:
            from treated_issues_guard import is_scheduled_turn
            if is_scheduled_turn():
                return framework
        except Exception:
            pass
        steps = list(getattr(framework, "steps", None) or [])
        asked_at = [i for i, s in enumerate(steps)
                    if (s.tool or "") == "get_approval"]
        if asked_at and threshold is None:
            return framework
        from messages import get as _msg_get
        from .types import StepSpec
        rc = runtime_ctx or {}
        target_device = rc.get("target_device")
        for idx, s in enumerate(steps):
            verb = (s.tool or "").split("_", 1)[0]
            if verb not in _MASS_MUTATION_VERBS:
                continue
            if any(position < idx for position in asked_at):
                return framework  # una domanda la precede già
            a = s.args if isinstance(s.args, dict) else {}
            fs = a.get("from_step")
            prefix = list(steps[:idx])   # step immutati prima dell'azione
            mut_step = s                 # lo step d'azione (eventualmente riscritto)
            # (1) consumer di un produttore (from_step): conteggio NOTO solo a
            #     runtime → guard_count=${stepN.@count}.
            # (2) inline paths con GLOB (`*?`): il conteggio VERO è post-espansione
            #     (backend/device), invisibile a plan-time (bug e2e 6/7:
            #     delete(["/dir/*"]) len=1 sfuggiva). Riscrivi a
            #     [find_files(dir,pattern), delete(from_step)] così @count lo
            #     materializza a runtime, locale E su device.
            # (3) lista inline SENZA glob: conteggio noto ORA → gate solo se >soglia.
            if isinstance(fs, int) and 1 <= fs <= idx:
                # The rows the step will act upon, not how many there are in
                # all: with a list cut by a ceiling the two differ.
                guard_count = f"${{step{fs}.@rows}}"
                n_display = guard_count
            else:
                paths = a.get("paths")
                ff_args = (_glob_paths_to_find_files(paths)
                           if isinstance(paths, list) and not a.get("empty_only") else None)
                if ff_args is not None:
                    # riscrittura glob → find_files precursore + delete(from_step)
                    ff_idx = len(prefix) + 1
                    consumer_args = {k: v for k, v in a.items()
                                     if k != "paths" and not k.startswith("_")}
                    consumer_args["from_step"] = ff_idx
                    prefix = prefix + [StepSpec(tool="find_files", args=ff_args)]
                    mut_step = StepSpec(tool=s.tool, args=consumer_args)
                    guard_count = f"${{step{ff_idx}.@rows}}"
                    n_display = guard_count
                else:
                    n_inline = len(paths) if isinstance(paths, list) else None
                    if n_inline is None:
                        v = a.get("entries")
                        n_inline = len(v) if isinstance(v, list) else None
                    if n_inline is None and threshold is not None:
                        guard_count = n_display = None  # non contabile: chiedi
                    elif n_inline is None or n_inline <= thr:
                        continue  # non contabile, o sotto soglia
                    else:
                        guard_count, n_display = n_inline, n_inline
            action = _msg_get(_MASS_ACTION_KEY.get(verb, "MSG_ACTION_DELETE"))
            if prompt_for is not None:
                prompt = prompt_for(verb, n_display)
            elif target_device:
                prompt = _msg_get(
                    "MSG_CONSENT_GATE_MASS_MUTATION",
                    action=action, n=n_display, where=target_device)
            else:
                # Nessuna collocazione inventata: gli elementi possono vivere
                # in una mailbox, in un servizio remoto o sul server. Il
                # template senza luogo è universale e resta interamente i18n.
                prompt = _msg_get(
                    "MSG_CONSENT_GATE_MASS_MUTATION_GENERIC",
                    action=action, n=n_display)
            if prompt_for is None:
                prompt += _what_the_question_adds(
                    prefix + [mut_step], len(prefix), mut_step.args.get("from_step")
                    if isinstance(mut_step.args, dict) else None, catalog)
                if isinstance(guard_count, str) and guard_count.endswith(".@rows}"):
                    # Count the actual rows in each destination folder; empty
                    # for a source that does not declare grouped results.
                    prompt += " " + guard_count[:-len(".@rows}")] + ".@by_partition}"
            gate = StepSpec(tool="get_approval", args={
                "prompt": prompt,
                "on_approve": {"tool": "final_answer", "args": {}},
                **({} if guard_count is None else {"guard_count": guard_count}),
                "guard_threshold": thr,
                "timeout_s": 3600,
                "channel": rc.get("channel") or "",
                "actor": rc.get("actor") or "",
            })
            # Il gate (e l'eventuale find_files precursore del glob) sposta le
            # posizioni: `insert_steps` rimappa TUTTI i riferimenti a ciò che
            # segue — from_step, ${stepN...} negli args e nel messaggio finale.
            # Prima qui si spostavano i soli from_step della coda (bug latente
            # 7/7), e un messaggio finale «tolti ${step2.ok_count}» finiva a
            # leggere il gate quando questo passava sotto soglia (classe T3
            # dell'audit 21/7; visto il 15/11/2026 riprendendo un piano dopo
            # un lavoro lungo).
            added = prefix[idx:] + [gate]     # glob: [find_files, gate]
            insert_steps(framework, idx, added)
            if mut_step is not s:
                # Il consumer riscritto legge il find_files appena inserito:
                # i suoi args sono già nella numerazione finale.
                framework.steps[idx + len(added)] = mut_step
            log.info("[mass_mutation_gate] get_approval inserito prima di %s "
                     "(soglia %d, coda rinumerata +%d)", s.tool, thr, len(added))
            return framework
        return framework
    except Exception as ex:  # noqa: BLE001 — best-effort, non blocca il turno
        log.warning("[mass_mutation_gate] noop: %r", ex)
        return framework


def _request_turn(runtime_ctx) -> str:
    """The turn of the request a paused turn belongs to.

    Its question carries it, so that what runs after the answer is undone
    together with what ran before (`undo.continue_request`), also when the
    answer comes after a restart."""
    import undo

    turn_id = str((runtime_ctx or {}).get("turn_id") or "")
    return undo.request_of(turn_id) or turn_id


def _inject_gate_resume_if_paused(run, query: str, runtime_ctx,
                                  framework: Framework | None = None, *, catalog) -> None:
    """gate-resume (20/6/2026): se un gate get_approval ha messo in PAUSA la
    pipeline (run.gate_dialog_id), sovrascrive l'on_complete del dialog
    (gate_dispatch → resume_engine_gate) col contesto di ripresa. On-approve il
    callback riesegue il turno con `pre_approved_gate` → il gate auto-passa e
    gli step a valle (send/write) girano. §7.9 deterministico. No-op se nessun
    gate in pausa. Universale: vale per ogni compound con un gate di consenso."""
    # Anche un input raccolto dentro un executor puo' sospendere una pipeline
    # stateful (per esempio un codice monouso nel browser). Se il callback
    # rilancia lo stesso executor, conserva la coda sul result osservato invece
    # di rieseguire l'intera query e perdere sessione/cursor/handle.
    from request_action_authority import REQUEST_TEXT, RESUMED_GRANT, proposed_grant, request_text

    rc = runtime_ctx or {}
    provenance = {REQUEST_TEXT: request_text(query, rc)}
    history_start = 1 + getattr(run, "skipped_step_count", 0)
    if run and framework is not None:
        paused_input = next((
            step for step in reversed(getattr(run, "steps", []) or [])
            if isinstance(getattr(step, "result", None), dict)
            and step.result.get("decision") in {"needs_inputs", "input_required"}
        ), None)
        if paused_input is not None:
            payload = paused_input.result.get("needs_inputs") or paused_input.result
            callback = payload.get("on_complete") or {}
            paused_tool = str(getattr(paused_input, "tool", "") or "")
            # Un'azione approvata torna DOVE appartiene. Il passo sospeso e'
            # girato su una macchina precisa; la ripresa passa per
            # `orchestration`, che invocava senza destinazione e quindi
            # sempre sul server. «Installa X sul mio PC» chiedeva conferma al
            # PC e poi provava a installare sul server, con il gestore di
            # pacchetti sbagliato (turno a97056e1, 17/8/2026).
            #
            # La destinazione la sa il RUNTIME, non l'executor: la scrive qui,
            # una volta, per qualunque dominio. Vale per il cancello di
            # consenso come per la ripresa con valori.
            _device = str(getattr(paused_input, "host", "") or "")
            if isinstance(callback, dict) and _device and _device != "server":
                callback.setdefault("target_device", _device)
            if (isinstance(callback, dict)
                    and callback.get("type") == "resume_executor_with_values"):
                # The resumed executor belongs to the conversation that
                # paused it, with or without a tail.
                callback.setdefault("conversation_id", str(
                    (runtime_ctx or {}).get("conversation_id") or ""))
                callback.update(provenance)
            # A consent requested by the executor itself (`gate_dispatch`
            # whose approved branch re-runs the paused executor) resumes the
            # same tail as values do, through the executor-gate contract.
            approve = (callback.get("on_approve")
                       if isinstance(callback, dict) else None)
            self_gate = (isinstance(callback, dict)
                         and callback.get("type") == "gate_dispatch"
                         and isinstance(approve, dict)
                         and (approve.get("tool") or approve.get("executor"))
                         == paused_tool)
            if isinstance(callback, dict) and (self_gate or (
                    callback.get("type") == "resume_executor_with_values"
                    and callback.get("executor") == paused_tool)):
                paused_idx = int(getattr(paused_input, "step_idx", 0) or 0)
                history_pos = next(
                    (pos for pos, item in enumerate(run.steps, start=history_start)
                     if item is paused_input), paused_idx)
                max_history_pos = (
                    history_pos + len(framework.steps) - paused_idx)
                idx_map = {old: old - history_pos + 1
                           for old in range(history_pos,
                                            max_history_pos + 1)}
                date_history = getattr(run, "record_date_history", None)
                date_resume = {}
                if self_gate and date_history is not None:
                    from frozen_plan_consent import executor_binding
                    from .record_date_request import CHOICE

                    # Preserve the numbering of earlier observations the tail
                    # still refers to, including conditionally skipped slots.
                    idx_map = {}
                    date_resume = {"record_date_resume": {
                        "prefix": [{"tool": entry.tool, "result": entry.result,
                                    "ok": entry.ok, "kind": entry.kind, "host": entry.host,
                                    "data_host": entry.data_host}
                                   for entry in date_history],
                        "data_host": paused_input.data_host,
                        "choice": paused_input.result[CHOICE],
                        "consumer_binding": executor_binding(next(
                            (item for item in catalog if item.name == paused_input.tool), None)),
                    }}
                tail_steps = [{
                    "tool": step.tool,
                    "args": _remap_step_refs(step.args or {}, idx_map),
                    **({"if_prev_entries_nonempty": True}
                       if step.if_prev_entries_nonempty else {}),
                } for step in framework.steps[paused_idx:]]
                if tail_steps:
                    tail = {
                        "tail_steps": tail_steps,
                        "tail_final_message": _remap_step_refs(
                            framework.final_message or "", idx_map),
                        "file_path_query": framework.file_path_query,
                        "original_query": (
                            (runtime_ctx or {}).get("user_query_raw") or query),
                        "conversation_id": (
                            (runtime_ctx or {}).get("conversation_id") or ""),
                        "source_request_id": (
                            (runtime_ctx or {}).get("source_request_id") or ""),
                        "request_turn_id": _request_turn(runtime_ctx),
                        **provenance,
                    }
                    if self_gate:
                        target = next((item for item in catalog if item.name == paused_tool), None)
                        grant, _ = proposed_grant(target, approve.get("args") or {}, rc, query, report=False)
                        callback = {
                            "type": "resume_executor_gate_tail",
                            "gate_approve_value": callback.get(
                                "approve_value", "approve"),
                            "gate_on_approve": approve,
                            "gate_on_reject": callback.get("on_reject"),
                            "turn_id": (runtime_ctx or {}).get("turn_id") or "",
                            RESUMED_GRANT: grant,
                            **({"target_device": callback["target_device"]}
                               if callback.get("target_device") else {}),
                            **date_resume,
                            **tail,
                        }
                    else:
                        callback.update({
                            "type": "resume_executor_values_tail", **tail})
                    payload["on_complete"] = callback
                    log.info("[input_resume] coda preservata per %s (%d step)",
                             paused_tool, len(tail_steps))

            # A planner-authored get_inputs step has no executor-specific
            # callback.  Persist the existing generic planner continuation so
            # a completed form resumes the original request instead of ending
            # with the misleading generic "values recorded" acknowledgement.
            if (paused_tool == "get_inputs"
                    and payload.get("decision") == "input_required"
                    and payload.get("dialog_id")):
                rc = runtime_ctx or {}
                meta = payload.get("metadata") or {}
                cap0 = next(iter(payload.get("expandable_caps") or []), {})
                actor = meta.get("actor") or rc.get("actor") or "host"
                channel = meta.get("channel") or rc.get("channel") or ""
                sender = (cap0.get("sender_for_state")
                          or (f"{channel}:{actor}" if channel else actor))
                try:
                    import dialog_pending as _dp
                    did_input = str(payload.get("dialog_id"))
                    owner = str(rc.get("owner_user_id") or "")
                    state = _dp.load_pending(
                        sender, did_input, owner_user_id=owner)
                    if state:
                        prior_steps = []
                        for pos, item in enumerate(run.steps or [], start=1):
                            prior_steps.append({
                                "step": int(getattr(item, "step_idx", 0) or pos),
                                "tool": str(getattr(item, "tool", "") or ""),
                                "args": dict(getattr(item, "args", None) or {}),
                                "observation": dict(
                                    getattr(item, "result", None) or {}),
                            })
                        state["on_complete"] = {
                            "type": "resume_planner_with_dialog_values",
                            "owner_user_id": owner,
                            "original_query": (
                                rc.get("user_query_raw") or query),
                            "prior_steps": prior_steps,
                            "dialog_step_num": int(
                                getattr(paused_input, "step_idx", 0)
                                or len(prior_steps)),
                            "conversation_id": rc.get("conversation_id") or "",
                            "request_turn_id": _request_turn(rc),
                            **provenance,
                        }
                        _dp.save_pending(sender, did_input, state)
                        log.info("[input_resume] dialog %s → planner continuation",
                                 did_input)
                        # get_inputs also exposes gate_dialog_id so the outer
                        # generic gate block can stop the pipeline.  Its
                        # callback is now complete: do not overwrite it with
                        # resume_engine_gate, which would discard the values.
                        return
                except Exception as ex:  # noqa: BLE001 — best effort
                    log.warning("[input_resume] planner callback failed: %r", ex)

    did = getattr(run, "gate_dialog_id", "") if run else ""
    if not did:
        return
    paused = next((s for s in reversed(getattr(run, "steps", []) or [])
                   if getattr(s, "tool", "") and
                   getattr(s, "step_idx", 0)), None)
    paused_result = getattr(paused, "result", None) or {}
    paused_meta = paused_result.get("metadata") or {}
    paused_cap = next(iter(paused_result.get("expandable_caps") or []), {})
    actor = paused_meta.get("actor") or rc.get("actor") or "host"
    channel = paused_meta.get("channel") or rc.get("channel") or ""
    sender = (paused_cap.get("sender_for_state")
              or (f"{channel}:{actor}" if channel else actor))
    try:
        import dialog_pending as _dp
        st = _dp.load_pending(
            sender, did, owner_user_id=str(rc.get("owner_user_id") or ""))
        if not st:
            return
        oc = st.get("on_complete") or {}
        paused_tool = getattr(paused, "tool", "") if paused else ""
        # Un executor auto-riprendibile mette nel branch approvato se stesso
        # con lo stato opaco necessario (token broker, cursor, handle, ecc.).
        # Riconoscilo dal contratto, non dal nome: rilanciare l'intera query
        # perderebbe lo stato osservato e potrebbe ricreare lo stesso gate.
        approve_branch = oc.get("on_approve") or {}
        approve_tool = (
            (approve_branch.get("tool") or approve_branch.get("executor"))
            if isinstance(approve_branch, dict) else ""
        )
        # A planner-authored get_approval owns an explicit declarative branch
        # (for example delete_tasks).  Execute that exact branch once after
        # approval instead of replanning the original query, which can select
        # a read sibling and silently omit the approved mutation.  Runtime-
        # inserted mass gates use final_answer here and still follow the
        # ordinary resume_engine_gate path below.
        if (paused_tool == "get_approval" and approve_tool
                and approve_tool != "final_answer"
                and oc.get("type") == "gate_dispatch"):
            st["on_complete"] = {
                "type": "resume_executor_gate_tail",
                "owner_user_id": st.get("owner_user_id"),
                "gate_approve_value": oc.get("approve_value", "approve"),
                "gate_on_approve": approve_branch,
                "gate_on_reject": oc.get("on_reject"),
                "tail_steps": [],
                "tail_final_message": framework.final_message if framework else "",
                "original_query": rc.get("user_query_raw") or query,
                "conversation_id": rc.get("conversation_id") or "",
                "turn_id": rc.get("turn_id") or "",
                "request_turn_id": _request_turn(rc),
                "source_request_id": rc.get("source_request_id") or "",
                "target_device": rc.get("target_device") or "",
                RESUMED_GRANT: getattr(run, "gate_request_action_grant", ""),
                **provenance,
            }
            _dp.save_pending(sender, did, st)
            log.info("[gate_resume] dialog %s → declared branch (%s)",
                     did, approve_tool)
            return
        if (paused_tool and approve_tool == paused_tool
                and oc.get("type") == "gate_dispatch" and framework is not None):
            paused_idx = int(getattr(paused, "step_idx", 0) or 0)
            # `paused_idx` e' relativo al framework corrente, mentre i suoi
            # from_step/${stepN} puntano alla history completa, che nelle
            # continuazioni contiene gia' il result approvato come seed. Usa la
            # posizione reale nella history: dopo il nuovo consenso quel result
            # diventera' il seed 1 e tutta la coda traslera' di conseguenza.
            history_pos = next(
                (pos for pos, item in enumerate(run.steps, start=history_start)
                 if item is paused), paused_idx)
            max_history_pos = history_pos + len(framework.steps) - paused_idx
            idx_map = {old: old - history_pos + 1
                       for old in range(history_pos, max_history_pos + 1)}
            tail_steps = []
            for step in framework.steps[paused_idx:]:
                tail_steps.append({
                    "tool": step.tool,
                    "args": _remap_step_refs(step.args or {}, idx_map),
                    **({"if_prev_entries_nonempty": True}
                       if step.if_prev_entries_nonempty else {}),
                })
            target = next((item for item in catalog if item.name == paused_tool), None)
            grant, _ = proposed_grant(target, approve_branch.get("args") or {}, rc, query, report=False)
            st["on_complete"] = {
                "type": "resume_executor_gate_tail",
                "owner_user_id": st.get("owner_user_id"),
                "gate_approve_value": oc.get("approve_value", "approve"),
                "gate_on_approve": oc.get("on_approve"),
                "gate_on_reject": oc.get("on_reject"),
                "tail_steps": tail_steps,
                "tail_final_message": _remap_step_refs(
                    framework.final_message or "", idx_map),
                "file_path_query": framework.file_path_query,
                "original_query": rc.get("user_query_raw") or query,
                "conversation_id": rc.get("conversation_id") or "",
                "turn_id": rc.get("turn_id") or "",
                "request_turn_id": _request_turn(rc),
                "source_request_id": rc.get("source_request_id") or "",
                RESUMED_GRANT: grant,
                **provenance,
            }
            _dp.save_pending(sender, did, st)
            log.info("[gate_resume] dialog %s → executor-tail (%s, %d step)",
                     did, paused_tool, len(tail_steps))
            return

        st["on_complete"] = {
            "type": "resume_engine_gate",
            "owner_user_id": st.get("owner_user_id"),
            # Query RAW dell'utente (CON la destinazione «su pc-X»): la query
            # di dispatch è già strippata dell'adjunct — rilanciarla farebbe
            # dipendere l'host di esecuzione dallo sticky target (bug live
            # 981ddc9f 6/7: fragile e potenzialmente cross-host).
            "original_query": rc.get("user_query_raw") or query,
            "conversation_id": rc.get("conversation_id") or "",
            "source_request_id": rc.get("source_request_id") or "",
            # The turn run again after the yes belongs to this request.
            "request_turn_id": _request_turn(rc),
            "gate_approve_value": oc.get("approve_value", "approve"),
            "gate_on_reject": oc.get("on_reject"),
            RESUMED_GRANT: getattr(run, "gate_request_action_grant", ""),
            **provenance,
        }
        import lre_answers
        frozen = lre_answers.freeze_row_consent(framework, run, rc, query, catalog=catalog)
        if run.final_kind == "error":
            return
        if frozen is not None:
            st["on_complete"].update(type=lre_answers.RESUME_REST, frozen_rows=frozen)
        _dp.save_pending(sender, did, st)
        log.info("[gate_resume] dialog %s → %s", did, st["on_complete"]["type"])
    except Exception as ex:  # noqa: BLE001 — best-effort, non blocca il turno
        log.warning("[gate_resume] inject failed: %r", ex)


# ── Upload-default faceless: separazione + descrizione VLM (§7.9, 1/7/2026) ──
# Lo score composito di find_images_indices (coseno BGE-M3 + 0.2·BM25) NON ha
# scala assoluta interpretabile — il BM25 può superare 1.0, quindi lo screenshot
# fuori-indice segna ~1.76 > la foto-scena Venezia self=1.0 (Roberto 1/7). La
# decisione «mostra foto simili?» usa perciò la SEPARAZIONE RELATIVA dei
# punteggi restituiti, non una soglia assoluta: spread=(max-min)/max. Sotto
# soglia = banda piatta = il vicino più prossimo è rumore (nessuna somiglianza
# genuina). Margini sui casi reali: screenshot spread≈0.0017 (piatto, ~30x sotto
# soglia); Venezia self=1.0 + coda spread≈0.7 (separato, ~14x sopra). Un cluster
# di quasi-duplicati identici (spread≈0) è dichiarato piatto per costruzione: la
# descrizione VLM resta comunque la risposta utile.
_FACELESS_FLAT_SPREAD = 0.05
_FACELESS_DESC_CAP = 600  # cap testo lead (descrizione VLM «ricca» per ricerca)


def _faceless_scores_are_flat(scores: list,
                              threshold: float = _FACELESS_FLAT_SPREAD) -> bool:
    """True se i punteggi non hanno separazione (banda piatta → nessun match
    genuino). len<2 → False: un singolo risultato non è una banda piatta."""
    xs = [float(s) for s in scores if isinstance(s, (int, float))]
    if len(xs) < 2:
        return False
    top = max(xs)
    if top <= 0:
        return True
    return (top - min(xs)) / top < threshold


def _recompose_faceless_upload(run: RunResult) -> None:
    """Post-processo DETERMINISTICO del path upload-default faceless (§7.9).

    (1) La risposta PARTE dalla descrizione VLM (sempre utile, anche a 0 match).
    (2) Le «foto simili» si mostrano SOLO se c'è separazione netta nei punteggi;
        banda piatta = rumore → entries/attachments/n_above_threshold azzerati
        (testo E gallery non mostrano foto casuali). Muta in-place lo step
        find_images_indices e `run.final_text`. No-op se manca describe_images o
        find_images_indices (il path a-volto non ha describe → non entra qui)."""
    from messages import get as _msg
    desc_step = next((s for s in run.steps
                      if getattr(s, "tool", "") == "describe_images"
                      and isinstance(s.result, dict)), None)
    find_step = next((s for s in run.steps
                      if getattr(s, "tool", "") == "find_images_indices"
                      and isinstance(s.result, dict)), None)
    if desc_step is None or find_step is None:
        return
    # Descrizione VLM (lead): query_text unito, o la prima description non vuota.
    desc = (desc_step.result.get("query_text") or "").strip()
    if not desc:
        for e in (desc_step.result.get("entries") or []):
            if isinstance(e, dict) and (e.get("description") or "").strip():
                desc = e["description"].strip()
                break
    if len(desc) > _FACELESS_DESC_CAP:
        desc = desc[:_FACELESS_DESC_CAP].rstrip() + "…"
    fres = find_step.result
    entries = fres.get("entries") or []
    scores = [e.get("score") for e in entries if isinstance(e, dict)]
    # Nessun match (ricerca vuota) O banda piatta (rumore) → «nessuna simile»:
    # in entrambi i casi testo E gallery non mostrano foto non-pertinenti.
    if not entries or _faceless_scores_are_flat(scores):
        fres["entries"] = []
        fres["attachments"] = []
        fres["n_above_threshold"] = 0
        tail = _msg("MSG_UPLOAD_NO_SIMILAR")
    else:
        tail = _msg("MSG_UPLOAD_SIMILAR_COUNT", n=len(entries))
    lead = _msg("MSG_UPLOAD_PHOTO_DESC", desc=desc) if desc else ""
    run.final_text = ((lead + "\n\n" + tail).strip() if lead else tail)


@_collect_turn
@_partition_destination_boundary
def run_turn(*, query: str, intent: Intent, catalog: list,
              invoke_executor_cb: Callable,
              submit_executor_cb: Optional[Callable] = None,
              can_parallelize_cb: Optional[Callable] = None,
              llm_call_wise: Optional[Callable] = None,
              llm_call_fast: Optional[Callable] = None,
              vaglio_guard: Optional[Callable] = None,
              remediate_args_cb: Optional[Callable] = None,
              runtime_ctx: Optional[dict] = None,
              seed_state: Optional[list] = None,
              admit_long_work_cb: Optional[
                  Callable[[Framework], Optional[dict]]
              ] = None,
              turn_id: str = "",
              lang: str = "it",
              verbose: bool = False,
              progress=None) -> DispatchResult:
    """Entry point engine v2. Orchestrazione 4 layer.

    Returns:
      DispatchResult con final_text/kind + match_source per debug/telemetry.
    """
    t_start = time.time()
    if runtime_ctx:
        runtime_ctx = {"request_instant": t_start, **runtime_ctx}
    # Difesa §2.8/§7.9: un turno foto-upload SENZA testo arriva con query=None
    # (caso reale 25/6 sonda upload_fallthrough). Coerci a "" SUBITO così i
    # pre-stadi (decontaminazione/pool) non sollevano su None e lo short-circuit
    # upload-default sotto può fidarsi che `query` sia una stringa.
    query = query or ""
    _measure("observe", "intent_extracted", intent)
    # De-contaminazione oggetti-clausola (v3, 19/6): a 7-8 clausole l'LLM ancora
    # una clausola all'oggetto di una vicina (foto→files dopo «file»). Corregge
    # via object_hint_mapping (funzione canonica) PRIMA di tutto.
    # Derive clauses from the person's words before planning enrichments.
    clause_text = str((runtime_ctx or {}).get("user_query_raw") or query)
    _decontaminate_clause_objects(intent, clause_text, catalog)
    _measure("observe", "_decontaminate_clause_objects", intent)
    _fix_unroutable_verbs(intent, clause_text, catalog)
    _measure("observe", "_fix_unroutable_verbs", intent)
    # gate-resume (20/6): sulla RIPRESA dopo approvazione (runtime_ctx
    # _gate_approved) il gate e' gia' consentito → togli la clausola
    # (get, approval) dall'intent cosi' il proposer compone la pipeline PULITA a
    # valle (find → send → write, variant A) senza il gate in mezzo, che
    # confonderebbe ordine/from_step. Universale §7.9: deterministico, no-op se
    # non e' una ripresa o non c'e' alcun gate nell'intent.
    if (runtime_ctx or {}).get("_gate_approved"):
        _acts0 = [a for a in (getattr(intent, "actions", None) or [])
                  if not (isinstance(a, dict)
                          and (a.get("verb") or "").lower() == "get"
                          and (a.get("object") or "").lower() == "approval")]
        try:
            intent.actions = _acts0
        except Exception:  # noqa: BLE001 — intent immutabile: best-effort
            pass
        _measure("observe", "gate_resume_actions", intent)
    # D2-c (18/6): normalizza le clausole store dell'intent (store-sink →
    # entries) PRIMA di pool/cache/proposer, cosi' la sig compound-aware e il
    # routing vedono le actions gia' corrette. Deterministico, no-op se non
    # compound o senza store-sink.
    _normalize_store_clauses(intent, query, catalog)
    _measure("observe", "_normalize_store_clauses", intent)
    from request_action_roles import complete_requested_actions
    complete_requested_actions(intent, query, runtime_ctx)
    # Pool reduction via prefilter (ADR 0164 fix): invece di passare TUTTO
    # il catalog (~80 tool, prompt 400+ righe) a Mētis, prefiltriamo per
    # intent semantic match. Top-K (default 12) coprono >90% intent canonici
    # con prompt 5-10× più piccolo → -30-40% latency Mētis.
    # La costruzione e' ESTRATTA in routing_pool.build_routing_pool (fix B3,
    # 9/6/2026): funzione PURA condivisa col guard anti-regressione
    # tests/benchmarks/routing_subset_bench.py, cosi' il bench esercita ESATTAMENTE il
    # pool di produzione (k da env, compound per-clausola, universal-helpers,
    # companions) e non una copia semplificata che diverge in silenzio.
    pool_names = build_routing_pool(query, intent, catalog)

    # Seed-state uploads (ADR 0177 M1): con foto allegate (seed `@uploaded`)
    # garantisci i consumer-immagine nel pool così il proposer può instradarli;
    # il loro input reale (`reference_images`) è iniettato a valle dal
    # seed-wiring di Executor.run. Deterministico §7.9, no-op senza seed.
    if seed_state:
        _cat_names = catalog_names(catalog)
        for _img_tool in ("find_images_indices", "find_persons_indices"):
            if _img_tool in _cat_names and _img_tool not in pool_names:
                pool_names.append(_img_tool)

    executor = Executor(
        invoke_executor=invoke_executor_cb,
        submit_executor=submit_executor_cb,
        can_parallelize=can_parallelize_cb,
        llm_call_fast=llm_call_fast,
        vaglio_guard=vaglio_guard,
        seed_steps=seed_state,
        catalog=catalog,
    )
    from .validator import ValidationError, Validator

    validator = Validator(catalog)

    def _column_errors(plan: Framework) -> list[ValidationError]:
        return [error for error in validator.check(plan).errors
                if error.code == "column_not_produced"]

    def _invalid_plan(plan, errors, selected):
        return DispatchResult(
            final_text="\n".join(error.detail for error in errors),
            final_kind="error", match_source="validator",
            framework_hash=compute_framework_hash(plan),
            elapsed_ms=int((time.time() - t_start) * 1000),
            framework=plan, error_class="invalid_args"), None, selected

    argument_reproposal_attempted = False

    def _repropose_refused_arguments(plan: Framework) -> Framework:
        nonlocal argument_reproposal_attempted
        context = runtime_ctx or {}
        if argument_reproposal_attempted or context.get("_gate_approved") or llm_call_wise is None:
            return plan
        refusals = executor.planned_argument_refusals(plan, context)
        if not refusals:
            return plan
        argument_reproposal_attempted = True
        from .planning_repair import repropose_refused_arguments

        _turn_measure("proposal", "executor_argument")
        candidate = repropose_refused_arguments(
            plan, refusals, catalog=catalog, query=clause_text, intent=intent, lang=lang,
            llm_call=llm_call_wise)
        _measure("observe", "executor_argument:reproposal", candidate)
        if candidate is None:
            return plan
        errors = validator.check(candidate).errors
        if errors:
            # Finalization can defer values until execution. Preserve only
            # diagnostics the same validation found on unchanged steps.
            original_errors = validator.check(plan).errors
            if any(error not in original_errors
                   or candidate.steps[error.step_idx - 1] != plan.steps[error.step_idx - 1]
                   for error in errors):
                return plan
        _turn_measure("selected", "executor_argument")
        return candidate

    proposer = None
    excluded = set()
    may_retry = True

    def _select_alternative(plan, other, authority=None):
        from request_action_authority import matches_write
        if other is None or (authority is not None and not validator.check(other).ok):
            return plan
        other = _finalize_framework_for_run(
            _apply_deterministic_structure_guards(other, intent, query, catalog),
            intent, query, catalog, runtime_ctx, seeds=seed_state or ())
        if (other.request_action_rejection or _accepted_rejection(other, query)
                or (authority and authority.writes and not matches_write(authority, other, catalog))
                or _dropped_required_verbs(other, query, intent, catalog, weak_evidence=False)):
            return plan
        _turn_measure("selected")
        return other

    def _alternative(plan):
        nonlocal may_retry
        rejected = plan.request_action_rejection
        if not may_retry or not rejected:
            return plan
        from pipeline_effects import committed_mutations
        from request_action_authority import evidence, request_text
        from .proposer import get_proposer

        if (runtime_ctx or {}).get("_gate_approved") or committed_mutations(seed_state or ()):
            return plan
        may_retry = False
        authority = evidence(request_text(query, runtime_ctx))
        # The first intent can itself contain directives quoted as data.
        # Don't suggest them again or offer a tool with no permitted mode.
        repair = copy(intent)
        prompt, omit = authority.alternative(query, repair, catalog, rejected)
        if rejected.unread:
            repair._repropose_cover = repair.actions[:1]
        pool = build_routing_pool(prompt, repair, catalog)
        error = ({"code": "source_read_required", "source": rejected.unread} if rejected.unread else
                 {"code": "effect_not_requested", "action": rejected.action, "object": rejected.object_kind})
        repair._recovery_signal = {"kind": "plan_validation", "single": True,
                                   "errors": [dict(step=rejected.position, **error)]}
        _turn_measure("proposal", "request_action")
        started = time.monotonic()
        other = (proposer or get_proposer()).propose(
            query=prompt, intent=repair, pool=pool, exclude_tools=omit,
            # A rejected suffix can follow a perfectly valid first step.
            excluded_hashes=excluded, llm_call=llm_call_wise, lang=lang,
            catalog=catalog, prior_steps=seed_state or ())
        log.info("request_action retry code=%s elapsed_ms=%d", error["code"],
                 int((time.monotonic() - started) * 1000))
        return _select_alternative(plan, other, authority)

    def _execute_with_lre_boundary(
        framework_to_run: Framework,
    ) -> tuple[Optional[DispatchResult], Optional[RunResult], Framework]:
        """Use the single durable boundary before every inline execution."""
        # Also covers direct technical/upload routes which skip finalization.
        # A typed refusal escapes to run_turn's terminal boundary, before any
        # form, durable admission, confirmation or executor can be invoked.
        nonlocal may_retry
        framework_to_run = _alternative(framework_to_run)
        may_retry = False
        selected = framework_to_run
        _measure("observe", "pre_execution", framework_to_run)
        if selected.request_action_rejection is not None:
            # No further repair, form or durable admission for this rejected plan.
            from request_action_authority import refusal
            _measure("finish", selected, intent, catalog)
            stop = refusal(selected.request_action_rejection, runtime_ctx)
            return DispatchResult(
                final_text=stop["error"], final_kind="ask" if stop["ask"] else "answer",
                match_source=stop["error_class"], framework_hash=compute_framework_hash(selected),
                elapsed_ms=int((time.time() - t_start) * 1000), framework=selected,
                error_class=stop["error_class"]), None, selected
        framework_to_run = _partition_plan_to_served_form(
            framework_to_run, catalog, query=query)
        _measure("observe", "normalize_partition_plan", framework_to_run)
        preserve_named_file_folders(framework_to_run, clause_text, catalog)
        _measure("observe", "preserve_named_file_folders", framework_to_run)

        # All routes (including cached plans and recovery) meet this boundary
        # before any executor or durable admission can leave a partial result.
        column_errors = _column_errors(framework_to_run)
        if column_errors:
            return _invalid_plan(framework_to_run, column_errors, selected)

        prohibited = _prohibited_plan_verbs(framework_to_run, query)
        if prohibited:
            from messages import get as _msg_get
            log.info("[intent-fulfilment] prohibited actions=%s",
                     ",".join(sorted(prohibited)))
            return DispatchResult(
                final_text=_msg_get("MSG_ACTION_PROHIBITED_BY_REQUEST"),
                final_kind="error", match_source="terminator",
                framework_hash=compute_framework_hash(framework_to_run),
                elapsed_ms=int((time.time() - t_start) * 1000),
                framework=framework_to_run,
                error_class="capability_missing"), None, selected

        if _accepted_rejection(framework_to_run, query):
            from messages import get as _msg_get
            log.info("[rejected-path] plan refused: accepted rejection")
            return DispatchResult(
                final_text=_msg_get("MSG_PLAN_REJECTED_BY_DECISION"),
                final_kind="error", match_source="terminator",
                framework_hash=compute_framework_hash(framework_to_run),
                elapsed_ms=int((time.time() - t_start) * 1000),
                framework=framework_to_run,
                error_class="capability_missing"), None, selected

        if (any(navigation is None for _, _, navigation, _ in
                _site_record_routes(framework_to_run.steps))
                and _site_collection_requested(clause_text)):
            from messages import get as _msg_get
            log.info("[site_collection] collection refused without goal navigation")
            return DispatchResult(
                final_text=_msg_get("MSG_SITES_COLLECTION_NOT_NAVIGATED"),
                final_kind="error", match_source="site_collection",
                framework_hash=compute_framework_hash(framework_to_run),
                elapsed_ms=int((time.time() - t_start) * 1000),
                framework=framework_to_run, error_class="navigation_missing"), None, selected

        candidate = _repropose_refused_arguments(framework_to_run)
        if candidate is not framework_to_run:
            framework_to_run = selected = candidate

        if _site_session_needs_address(framework_to_run, intent, clause_text,
                                       runtime_ctx, seed_state):
            from messages import get as _msg_get
            return DispatchResult(
                final_text=_msg_get("MSG_LOOP_BREAK_HINT_URLS"),
                final_kind="ask", match_source="site_session",
                framework_hash=compute_framework_hash(framework_to_run),
                elapsed_ms=int((time.time() - t_start) * 1000),
                framework=framework_to_run, error_class="missing_input"), None, selected

        before_selection = len(framework_to_run.steps)
        record_kind = _record_kind_form(framework_to_run, query, llm_call_fast, runtime_ctx)
        if record_kind is not None:
            return DispatchResult(
                final_text="", final_kind="needs_inputs",
                match_source="record_kind",
                framework_hash=compute_framework_hash(framework_to_run),
                elapsed_ms=int((time.time() - t_start) * 1000),
                framework=framework_to_run, error_class="missing_input",
                needs_inputs_obs=record_kind), None, selected
        if len(framework_to_run.steps) != before_selection:
            errors = validator.check(framework_to_run).errors
            if errors:
                return _invalid_plan(framework_to_run, errors, selected)

        framework_to_run.file_path_query = clause_text
        _measure("finish", framework_to_run, intent, catalog)
        durable = _admit_finalized_long_work(
            framework_to_run, admit_long_work_cb, started_at=t_start,
        )
        if durable is not None:
            return durable, None, selected
        run = executor.run(
            framework_to_run,
            query=query,
            runtime_ctx=runtime_ctx,
            remediate_args_cb=remediate_args_cb,
            progress=progress,
        )
        from request_action_authority import is_refusal

        if is_refusal({"error_class": run.aborted_reason}):
            return DispatchResult(
                final_text=run.final_text, final_kind=run.final_kind,
                match_source=run.aborted_reason, framework_hash=run.framework_hash,
                elapsed_ms=int((time.time() - t_start) * 1000), run=run,
                framework=framework_to_run, error_class=run.aborted_reason,
            ), None, selected
        _inject_gate_resume_if_paused(
            run, query, runtime_ctx, framework=framework_to_run, catalog=catalog)
        if run.aborted_reason == "executor_argument_refused":
            return DispatchResult(
                final_text=run.final_text, final_kind="error",
                match_source="executor_argument_refused", framework_hash=run.framework_hash,
                elapsed_ms=int((time.time() - t_start) * 1000), run=run,
                framework=framework_to_run, error_class=run.aborted_reason,
            ), None, selected
        if run.final_kind == "error":
            failed = next((step.result for step in run.steps
                           if is_device_failure(step.result)), None)
            if failed:
                error_class = str(failed.get("error_class") or "device_error")
                response = terminator.explain(
                    query=query, intent=intent, failed_run=run,
                    error_class=error_class)
                return DispatchResult(
                    final_text=response.final_text, final_kind="error",
                    match_source="device_failure", framework_hash=run.framework_hash,
                    elapsed_ms=int((time.time() - t_start) * 1000), run=run,
                    framework=framework_to_run, error_class=error_class,
                ), None, selected
        return None, run, selected

    # Ingresso tecnico LRE: il nome letterale non e' un indizio da affidare al
    # proposer.  Il contratto chiuso (profilo registrato + path assoluto) rende
    # la richiesta non ambigua; il gate dichiarativo conserva esattamente il
    # ramo start_lre da eseguire una volta sola dopo l'approvazione.
    _technical_lre = _explicit_start_lre_framework(
        query, catalog, runtime_ctx=runtime_ctx,
    )
    if _technical_lre is not None:
        durable, run, _technical_lre = _execute_with_lre_boundary(_technical_lre)
        if durable is not None:
            return durable
        return DispatchResult(
            final_text=run.final_text,
            final_kind=run.final_kind,
            match_source="technical_lre",
            framework_hash=run.framework_hash,
            elapsed_ms=int((time.time() - t_start) * 1000),
            run=run,
            framework=_technical_lre,
        )

    # ── Undo SAFETY-CRITICAL (§4.5, §7.9) ────────────────────────────────
    # Query che INIZIA con un prefisso UNDO («annulla …», «undo …»,
    # «ripristina …») → undo_last_turn DETERMINISTICO, bypassa il routing LLM.
    # Bug live ec922ea1: «annulla ultima azione» → Aporia, perché il bypass
    # viveva SOLO nel fast_path di agent_runtime (saltato su resume/dialog
    # pendente) e l'engine — path vivo — non lo aveva. Mai lasciare il proposer
    # scegliere delete_* su un undo (turn 742b746d: delete_events distruttivo).
    # Prima di L0/L1: un undo non deve mai pescare un piano cachato.
    try:
        from fast_path import _undo_prefix_match, _normalize
        if (_undo_prefix_match(_normalize(query))
                and "undo_last_turn" in catalog_names(catalog)):
            from .types import Framework as _Fw, StepSpec as _St
            _undo_fw = _Fw(steps=[_St(tool="undo_last_turn", args={}),
                                  _St(tool="final_answer", args={})])
            durable, run, _undo_fw = _execute_with_lre_boundary(_undo_fw)
            if durable is not None:
                return durable
            return DispatchResult(
                final_text=run.final_text, final_kind=run.final_kind,
                match_source="undo", framework_hash=run.framework_hash,
                elapsed_ms=int((time.time() - t_start) * 1000),
                run=run, framework=_undo_fw)
    except PartitionDestinationError:
        raise
    except Exception as ex:  # noqa: BLE001 — best-effort, non blocca il turno
        log.warning("undo short-circuit noop (best-effort): %r", ex)

    # ── Upload SENZA testo → default DETERMINISTICO (§7.9, ADR 0177 M1) ───
    # Foto allegate (seed `@uploaded`) con query VUOTA/None: il proposer LLM non
    # ha istruzione da pianificare → ritorna None/solleva → il caller cadeva nel
    # PLANNER legacy (sonda `upload_fallthrough`, unico ingresso 25/6 query=None).
    # Risoluzione a DUE livelli, DETERMINISTICA (nessun LLM nel routing):
    #   1) similarità VOLTO (ArcFace) — find_images_indices sul seed @uploaded
    #      (seed-wiring auto-inietta reference_images via from_step=1). Risolve le
    #      foto di persone (il caso reale di un upload).
    #   2) se il volto NON risolve (foto senza volto: l'indice locale è solo-volto)
    #      e c'è describe_images → descrivi il CONTENUTO col VLM (descrizione
    #      RICCA) e cercala come testo: describe_images → find_images_indices(
    #      query_text=${step1.query_text}, idx="scene"). Ricerca per contenuto
    #      contro l'indice VLM → foto simili (o «niente di simile», sempre answer,
    #      mai un errore §2.8). UNIVERSALE (N foto). No-op se c'è testo o no seed.
    if seed_state and not (query or "").strip():
        try:
            _cat = catalog_names(catalog)
            _seed_is_upload = any(getattr(s, "tool", "") == "@uploaded"
                                  for s in seed_state)
            _face = next((t for t in ("find_images_indices",
                                      "find_persons_indices") if t in _cat), None)
            if _seed_is_upload and _face:
                from .types import Framework as _Fw, StepSpec as _St
                _fw = _Fw(steps=[_St(tool=_face, args={}),
                                 _St(tool="final_answer", args={})])
                durable, run, _fw = _execute_with_lre_boundary(_fw)
                if durable is not None:
                    return durable
                # Volto non risolto → descrivi + cerca per contenuto.
                if (run.final_kind != "answer"
                        and "describe_images" in _cat
                        and "find_images_indices" in _cat):
                    # NB: il seed @uploaded occupa step1 (riferito da from_step=1);
                    # describe_images è quindi step2 → query_text=${step2.query_text}.
                    _fw2 = _Fw(steps=[
                        _St(tool="describe_images", args={}),
                        _St(tool="find_images_indices",
                            args={"query_text": "${step2.query_text}",
                                  "idx": "scene"}),
                        _St(tool="final_answer", args={})])
                    durable, run2, _fw2 = _execute_with_lre_boundary(_fw2)
                    if durable is not None:
                        return durable
                    if run2.final_kind == "answer":
                        # Descrizione VLM in testa + foto simili solo se
                        # separazione netta (banda piatta = rumore, §7.9).
                        _recompose_faceless_upload(run2)
                        run, _fw = run2, _fw2
                return DispatchResult(
                    final_text=run.final_text, final_kind=run.final_kind,
                    match_source="upload_default",
                    framework_hash=run.framework_hash,
                    elapsed_ms=int((time.time() - t_start) * 1000),
                    run=run, framework=_fw)
        except PartitionDestinationError:
            raise
        except Exception as ex:  # noqa: BLE001 — best-effort, non blocca il turno
            log.warning("upload-default short-circuit noop (best-effort): %r", ex)

    # ── Layer 0: Fastpath ────────────────────────────────────────────────
    # Seed-state (ADR 0177 M1): con seed (foto allegate) salta L0/L1 — un turno
    # con allegati è context-specific, deve ripianificare sul contenuto corrente
    # (parità col path legacy ADR 0092 che skippava il fast_path). Evita anche
    # di servire un piano cachato no-upload a un turno upload (e viceversa).
    response_only = intent.kind in {"conversation", "metnos_help"}
    if (is_fastpath_enabled() and not seed_state and not response_only
            and _PLANNING_MEASURE.get() is None):
        fp_hit = _fp.lookup(query)
        if fp_hit is not None:
            # VALIDITÀ DEL MONDO a hit-time (ADR 0182, sussume la morte C1):
            # il piano è servibile SOLO se le firme registrate combaciano col
            # mondo corrente — tool referenziati con lo STESSO digest (§7.10:
            # re-sign post-edit ⇒ mismatch; sparito ⇒ `!missing`) E famiglie di
            # candidati invariate per l'intent (capacità nuova ⇒ la decisione
            # va ripresa). Mismatch/sig-vuota → delete + fall-through a L1/L3;
            # il successo ri-registra col piano e la firma freschi.
            from .cache_validity import validate as _cv_validate
            _ok, _why = _cv_validate(fp_hit.tools_sig, fp_hit.pool_sig,
                                     fp_hit.framework, intent, catalog)
            if not _ok:
                _turn_measure("L0", "tool_signature")
                log.info("[L0 fastpath] fp_id=%d INVALIDATO: %s → morte + "
                         "fall-through", fp_hit.fp_id, _why)
                _fp.delete(fp_hit.fp_id)
                fp_hit = None
        # GARANZIA (Roberto 15/6): mai eseguire un piano L0 con step mutante i
        # cui valori-arg discriminanti non sono nella query corrente (re-plan).
        _fp_ungrounded = (_ungrounded_mutating_args(fp_hit.framework, query)
                          if fp_hit is not None else [])
        if fp_hit is not None and _fp_ungrounded:
            _turn_measure("L0", "excluded")
            log.info("[L0 fastpath] REJECT mis-serve: step mutante con valore "
                     "non presente nella query → fall-through/re-plan "
                     "evidence=%s", _fp_ungrounded[:5])
            fp_hit = None
        if fp_hit is not None and _dropped_required_verbs(
                fp_hit.framework, query, intent, catalog):
            _turn_measure("L0", "required_verb")
            log.info("[L0 fastpath] fp_id=%d INVALIDATO: azione richiesta "
                     "assente dal piano → morte + fall-through", fp_hit.fp_id)
            _fp.delete(fp_hit.fp_id)
            fp_hit = None
        if fp_hit is not None and _prohibited_plan_verbs(fp_hit.framework, query):
            _turn_measure("L0", "ban")
            log.info("[L0 fastpath] REJECT: prohibited action in cached plan")
            fp_hit = None
        if fp_hit is not None and _accepted_rejection(fp_hit.framework, query):
            _turn_measure("L0", "ban")
            log.info("[L0 fastpath] REJECT: cached plan rejected by an accepted change")
            fp_hit = None
        if fp_hit is not None and _column_errors(fp_hit.framework):
            _fp.delete(fp_hit.fp_id)
            fp_hit = None
        if fp_hit is not None:
            if verbose:
                log.info("[L0 fastpath] hit (%s, sim=%.2f): %s",
                          fp_hit.match_kind, fp_hit.similarity,
                          fp_hit.canonical_text)
            # L0 usa la STESSA finalizzazione di L3/recovery: guard, policy di
            # output, ordinamento e gate. La vecchia sequenza duplicata non
            # applicava output_policy, quindi un framework cached con
            # `get_now -> @count` continuava a rispondere “Totale: 0”.
            fp_hit.framework = _finalize_framework_for_run(
                fp_hit.framework, intent, query, catalog, runtime_ctx, seeds=seed_state or ())
            durable, run, fp_hit.framework = _execute_with_lre_boundary(fp_hit.framework)
            if durable is not None:
                # Long work served from this row: a ✗ on it removes the row.
                durable.fastpath_rows = (fp_hit.fp_id,)
                return durable
            # Self-healing su ERRORE (1/7/2026, §2.8): un piano cachato che ora
            # FALLISCE (drift ambiente/schema) non va ri-servito come errore
            # secco a ogni ripetizione — l'hit rinfresca last_used (l'aging non
            # lo pota mai) e L0 vince in cascata (la query non raggiunge più il
            # piano pieno). Delete (economia: si ricrea al prossimo successo) +
            # fall-through a L1/L3, che ripianificano con recovery.
            if run.final_kind == "error":
                _fp.delete(fp_hit.fp_id)
                # Anti-doppia-esecuzione (2/7/2026, §2.8/§2.9): se il leg
                # fallito ha GIÀ committato ≥1 side-effect (send ok, poi move
                # fallisce), il fall-through L3 ri-eseguirebbe TUTTO il
                # framework → mail/evento DUPLICATO. Errore onesto; la delete
                # sopra resta (al prossimo turno si ri-pianifica da zero).
                _committed = _leg_committed_mutations(run)
                if _committed:
                    log.warning("[L0 fastpath] fp_id=%d in ERRORE ma side-effect"
                                " già committati %s → NIENTE fall-through "
                                "(errore onesto, anti-doppia-esecuzione)",
                                fp_hit.fp_id, _committed)
                    return DispatchResult(
                        final_text=run.final_text, final_kind=run.final_kind,
                        match_source="fastpath",
                        framework_hash=run.framework_hash,
                        elapsed_ms=int((time.time() - t_start) * 1000),
                        run=run, framework=fp_hit.framework)
                # Osservabilità (§2.8, 10/7 turn 1f1eb714): il TurnLog registra
                # solo l'ULTIMO run — l'errore del run L0 era invisibile.
                _last = (run.steps or [])[-1] if run.steps else None
                _lerr = (getattr(_last, "result", None) or {}).get("error") \
                    if _last and isinstance(getattr(_last, "result", None), dict) else None
                log.info("[L0 fastpath] fp_id=%d esegue in ERRORE → morte + "
                         "fall-through a L1/L3 (re-plan) — aborted=%s "
                         "last_step=%s err=%.200s", fp_hit.fp_id,
                         run.aborted_reason,
                         getattr(_last, "tool", None), str(_lerr))
            else:
                # Promozione 0b→0a (classe 12/6/2026): il piano è arrivato via
                # cosine da un'ALTRA query canonica → registra l'hash di QUESTA
                # (vedi _maybe_record_fastpath). L'hit 0a NON registra: la riga
                # esiste già.
                _written = 0
                if fp_hit.match_kind == "cosine":
                    _written = _maybe_record_fastpath(
                        query, intent, fp_hit.framework, run,
                        origin="cosine", catalog=catalog)
                return DispatchResult(
                    final_text=run.final_text, final_kind=run.final_kind,
                    match_source="fastpath", framework_hash=run.framework_hash,
                    elapsed_ms=int((time.time() - t_start) * 1000),
                    run=run, framework=fp_hit.framework,
                    fastpath_rows=tuple(dict.fromkeys(
                        row for row in (fp_hit.fp_id, _written) if row)))

    # ── Layer 1: Autopath ────────────────────────────────────────────────
    # Seed-state (ADR 0177 M1): salta anche L1 con seed (vedi L0 sopra).
    if (is_autopath_enabled() and intent.is_complete() and not seed_state
            and not response_only and _PLANNING_MEASURE.get() is None):
        ap_hit = _ap.lookup(query, intent)
        if ap_hit is not None:
            # VALIDITÀ DEL MONDO a hit-time (ADR 0182, gemello di L0): firme
            # registrate alla promozione vs mondo corrente. Mismatch/sig-vuota
            # → fall-through a L3 (l'autopath NON viene cancellato qui: la
            # promozione è capitale di feedback umano — il reaper C3 pota le
            # righe la cui sig resta stantia; il primo turno L3 riuscito
            # ri-osserva e la ri-promozione segue il flusso normale).
            from .cache_validity import validate as _cv_validate
            _ok, _why = _cv_validate(ap_hit.tools_sig, ap_hit.pool_sig,
                                     ap_hit.framework, intent, catalog)
            if not _ok:
                _turn_measure("L1", "tool_signature")
                log.info("[L1 autopath] %s INVALIDATO: %s → fall-through L3",
                         ap_hit.autopath_id, _why)
                ap_hit = None
        # GARANZIA (Roberto 15/6): stessa invariante di L0 — un piano L1 con step
        # mutante i cui valori-arg non sono nella query corrente NON va eseguito
        # (un autopath con valore baked servirebbe il target sbagliato).
        _ap_ungrounded = (_ungrounded_mutating_args(ap_hit.framework, query)
                          if ap_hit is not None else [])
        if ap_hit is not None and _ap_ungrounded:
            _turn_measure("L1", "excluded")
            log.info("[L1 autopath] REJECT mis-serve: step mutante con valore "
                     "non presente nella query → fall-through a L3 (re-plan) "
                     "evidence=%s", _ap_ungrounded[:5])
            ap_hit = None
        if ap_hit is not None and _dropped_required_verbs(
                ap_hit.framework, query, intent, catalog):
            _turn_measure("L1", "required_verb")
            log.info("[L1 autopath] REJECT: azione richiesta assente dal "
                     "piano → fall-through a L3")
            ap_hit = None
        if ap_hit is not None and _prohibited_plan_verbs(ap_hit.framework, query):
            _turn_measure("L1", "ban")
            log.info("[L1 autopath] REJECT: prohibited action in cached plan")
            ap_hit = None
        if ap_hit is not None and _accepted_rejection(ap_hit.framework, query):
            _turn_measure("L1", "ban")
            log.info("[L1 autopath] REJECT: cached plan rejected by an accepted change")
            ap_hit = None
        if ap_hit is not None and _column_errors(ap_hit.framework):
            ap_hit = None
        if ap_hit is not None:
            if verbose:
                log.info("[L1 autopath] hit autopath=%s uses=%d", ap_hit.autopath_id, ap_hit.uses)
            # L1, come L0, passa dall'unica pipeline pre-esecuzione. Evita
            # drift fra piani cached e piani freschi su presentazione e gate.
            ap_hit.framework = _finalize_framework_for_run(
                ap_hit.framework, intent, query, catalog, runtime_ctx, seeds=seed_state or ())
            durable, run, ap_hit.framework = _execute_with_lre_boundary(ap_hit.framework)
            if durable is not None:
                return durable
            # Self-healing su ERRORE (1/7/2026, gemello di L0): il champion che
            # ora fallisce NON viene ritornato secco — fall-through a L3
            # (proposer+recovery). Niente delete qui: il demote del champion
            # resta governato dal feedback (anti_autopath, 3+ fail). Niente
            # observation dell'esecuzione fallita: la registra il leg L3.
            if run.final_kind == "error":
                # Anti-doppia-esecuzione (2/7/2026): stessa guardia di L0 —
                # side-effect già committati nel leg fallito → errore onesto,
                # NIENTE re-plan (L3 duplicherebbe il side-effect).
                _committed = _leg_committed_mutations(run)
                if _committed:
                    log.warning("[L1 autopath] champion %s in ERRORE ma "
                                "side-effect già committati %s → NIENTE "
                                "fall-through (errore onesto)",
                                ap_hit.autopath_id, _committed)
                    return DispatchResult(
                        final_text=run.final_text, final_kind=run.final_kind,
                        match_source="autopath",
                        framework_hash=run.framework_hash,
                        elapsed_ms=int((time.time() - t_start) * 1000),
                        run=run, framework=ap_hit.framework)
                log.info("[L1 autopath] champion %s esegue in ERRORE → "
                         "fall-through a L3 (re-plan)", ap_hit.autopath_id)
            else:
                # Served for real: only now the champion counts as in use.
                _ap.mark_served(ap_hit.autopath_id)
                # Record observation per future feedback hooks. Skip se il piano
                # non è cacheabile (single-executor / valore numerico baked dalla
                # query): L1 non deve avere valori baked (Roberto 15/6).
                # + no-cache-on-error (9/7): solo run efficaci.
                if (turn_id and intent.is_complete()
                        and _run_is_cacheworthy(run)
                        and _should_cache_plan(ap_hit.framework, query)):
                    _ap.record_observation(
                        turn_id=turn_id, intent=intent,
                        framework=ap_hit.framework, query=query,
                        latency_ms=run.elapsed_ms, catalog=catalog)
                # Copertura L0 (bug live 11/6/2026, classe 12/6/2026): un hit L1
                # è un TURNO-SUCCESSO la cui query esatta non è in cache 0a —
                # senza record la stessa query ripaga PER SEMPRE embed+scan L1
                # e il fastpath non si auto-produce mai per le query la cui
                # famiglia ha già una skill (vedi _maybe_record_fastpath).
                _written = _maybe_record_fastpath(
                    query, intent, ap_hit.framework, run,
                    origin="autopath", catalog=catalog)
                return DispatchResult(
                    final_text=run.final_text, final_kind=run.final_kind,
                    match_source="autopath", framework_hash=run.framework_hash,
                    elapsed_ms=int((time.time() - t_start) * 1000),
                    run=run, framework=ap_hit.framework,
                    fastpath_rows=(_written,) if _written else ())

    # ── Layer 3: Engine (Proposer + Executor + Recovery + Terminator) ────
    from .proposer import get_proposer
    from .recovery import get_recovery, classify_error
    from .terminator import get_terminator
    proposer = get_proposer()
    recovery = get_recovery()
    terminator = get_terminator()

    if intent.is_complete() and _PLANNING_MEASURE.get() is None:
        excluded = _ap.excluded_framework_hashes(intent)

    _turn_measure("proposal", "initial")
    framework = proposer.propose(
        query=query, intent=intent, pool=pool_names,
        excluded_hashes=excluded,
        llm_call=llm_call_wise, lang=lang, catalog=catalog,
        prior_steps=seed_state or ())
    _measure("observe", "proposer.propose", framework)
    if framework is None:
        # Proposer failed → terminator
        if _PLANNING_MEASURE.get() is None:
            resp = terminator.explain(query=query, intent=intent,
                                    failed_run=None, error_class="wrong_args")
        return DispatchResult(
            final_text=resp.final_text if _PLANNING_MEASURE.get() is None else "", final_kind="error",
            match_source="terminator", framework_hash="",
            elapsed_ms=int((time.time() - t_start) * 1000),
            error_class="propose_failed")

    # Guard misroute get_inputs (§7.9, deterministico, universale): un
    # framework il cui UNICO step-executor (escluso final_answer) è get_inputs
    # è una NON-decomposizione — il planner "chiede" invece di "fare" (sweep
    # compound P3/P6/P7: comando d'azione collassato in una sola get_inputs,
    # spesso pure con dialog malformato). Una get_inputs isolata raccoglie
    # input e poi NON agisce: mai una risposta utile a un comando. Ri-propone
    # UNA volta escludendo get_inputs dal pool, forzando la scomposizione in
    # executor reali. L'uso legittimo (get_inputs SEGUITA da azione, o
    # orchestrata via needs_inputs decision) non passa di qui. Model-indep.
    # NB 9/6/2026 (causa-radice): get_inputs NON e' piu' iniettato
    # universalmente nel pool (rimosso da tool_grammar._UNIVERSAL_HELPERS) —
    # entra solo se l'intent lo giustifica (object=inputs/affinity) o col
    # full-catalog su intent incompleto. Il guard resta come DIFESA RESIDUA
    # per quei pool: nel caso comune non scatta piu' (zero re-propose).
    if _is_get_inputs_misroute(framework):
        if verbose:
            log.info("[guard] get_inputs misroute (unico step) → "
                     "re-propose senza get_inputs")
        _failed_hash = compute_framework_hash(framework)
        # exclude_tools agisce a VALLE della costruzione del pool (prompt +
        # schema JSON), qualunque sia la fonte che ha portato get_inputs nel
        # pool (object=inputs, affinity, full-catalog): rimuoverlo solo dal
        # pool del caller non basterebbe.
        _turn_measure("proposal", "get_inputs_misroute")
        _framework_gi = proposer.propose(
            query=query, intent=intent, pool=pool_names,
            excluded_hashes=excluded | {_failed_hash},
            llm_call=llm_call_wise, lang=lang, catalog=catalog,
            exclude_tools=("get_inputs",), prior_steps=seed_state or ())
        _measure("observe", "get_inputs_misroute:reproposal", _framework_gi)
        # Solo se la ri-proposta NON è a sua volta una get_inputs-misroute
        # (difesa: re-propose potrebbe fallire o degenerare).
        if _framework_gi is not None and not _is_get_inputs_misroute(_framework_gi):
            framework = _framework_gi
            _turn_measure("selected")
        _measure("observe", "get_inputs_misroute:selection", framework)

    # Guard decomposizione incompleta (§7.3/§4.3, universale): query multi-azione
    # in cui il planner ha SALTATO un verbo RICHIESTO — producer (find/read/get/
    # list: senza dati la pipeline è monca) o side-effecting esplicito (send/
    # create/...: «manda mail»/«crea evento» dovuti). Es. "cerca ... crea ...
    # manda" → create-only (find+send droppati) o find→create senza send (niente
    # mail). Ri-propone UNA volta. Best-effort: se la ri-proposta è incompleta si
    # procede (esecuzione/terminator danno l'esito onesto).
    _dropped = _dropped_required_verbs(
        framework, query, intent, catalog, require_source_links=False)
    if _dropped:
        if verbose:
            log.info("[guard] decomposizione incompleta: verbi mancanti %s "
                     "→ re-propose", sorted(_dropped))
        _fh = compute_framework_hash(framework)
        # (1) Re-propose RINFORZATO: la skeleton diventa vincolante per le
        # clausole droppate (`intent._repropose_cover`) — l'LLM le include con
        # gli args giusti (legge la query). Attr transitorio, ripulito dopo.
        _cover = [a for a in (getattr(intent, "actions", None) or [])
                  if isinstance(a, dict) and a.get("verb") in _dropped]
        try:
            setattr(intent, "_repropose_cover", _cover)
            _turn_measure("proposal", "required_verb")
            _fw2 = proposer.propose(
                query=query, intent=intent, pool=pool_names,
                excluded_hashes=excluded | {_fh},
                llm_call=llm_call_wise, lang=lang, catalog=catalog,
                prior_steps=seed_state or ())
        finally:
            try:
                delattr(intent, "_repropose_cover")
            except Exception:
                pass
        _measure("observe", "dropped_required_verbs:reproposal", _fw2)
        # Accetta la ri-proposta solo se copre PIÙ verbi (meno droppati).
        if _fw2 is not None and len(_dropped_required_verbs(
                _fw2, query, intent, catalog, require_source_links=False)) < len(_dropped):
            framework = _fw2
            _turn_measure("selected")
        _measure("observe", "dropped_required_verbs:selection", framework)

    # Guard DETERMINISTICI di struttura (§7.9): (1) align — ri-allinea i
    # tool-fratelli con object NON richiesto (es. find_pulls_github per clausola
    # {find,issues}); (2) enforce — appende le clausole RICHIESTE scoperte dopo
    # skeleton+re-propose. Stessa sequenza condivisa dagli hit cache L0/L1 (D3-B).
    # Fotografia del piano GREZZO (6/8): le guardie mutano sul posto, quindi
    # va presa qui. Serve a sapere che cosa ciascuna guardia ripara davvero —
    # l'observation da sola registra un piano già sano.
    from .planning_repair import guard_with_partition_repair

    def _guard_repair_candidate(candidate):
        _measure("observe", "guard_with_partition_repair:candidate", candidate)
        return _apply_deterministic_structure_guards(
            candidate, intent, query, catalog)

    framework, _framework_raw = guard_with_partition_repair(
        framework,
        apply_guards=_guard_repair_candidate,
        proposal_kwargs=dict(
            query=query, pool=pool_names, excluded_hashes=excluded,
            lang=lang, catalog=catalog, prior_steps=seed_state or ()),
        intent=intent, llm_call=llm_call_wise)
    _proposed_hash = compute_framework_hash(Framework.from_dict(_framework_raw))

    # Layer 2: Validator (opt-in)
    if is_validator_enabled():
        vres = validator.check(framework)
        if not vres.ok:
            if verbose:
                log.info("[L2 validator] %d errors, requesting re-propose",
                          len(vres.errors))
            failed_hash = compute_framework_hash(framework)
            _turn_measure("proposal", "validator")
            repair_intent = copy(intent)
            repair_intent._recovery_signal = {
                "kind": "plan_validation",
                "errors": [{"step": error.step_idx, "code": error.code,
                            "detail": error.detail[:2000]} for error in vres.errors[:8]],
            }
            framework2 = proposer.propose(
                query=query, intent=repair_intent, pool=pool_names,
                excluded_hashes=excluded | {failed_hash},
                llm_call=llm_call_wise, lang=lang, catalog=catalog,
                prior_steps=seed_state or ())
            _measure("observe", "validator:reproposal", framework2)
            if framework2 is not None:
                # Le guardie DETERMINISTICHE (§7.9) devono essere l'ULTIMA parola:
                # il re-propose del validator produce un piano FRESCO che le
                # scavalcherebbe (regressione universale, non di un guard
                # specifico). Ri-applicale — sono idempotenti.
                framework2 = _apply_deterministic_structure_guards(
                    framework2, intent, query, catalog)
                # La ri-proposta si accetta solo se MIGLIORA: anche col motivo
                # concreto puo' tornare un piano diverso e peggiore, misurato il
                # 6/8 su «trova i file .md ... e leggili», dove il piano scartato
                # era corretto e il rifatto sceglieva find_files_hash (duplicati)
                # → «Nessun risultato trovato». Stesso criterio del re-propose
                # dei verbi scoperti qui sopra, che accetta solo se copre di piu'.
                _errs2 = validator.check(framework2).errors
                if (len(_errs2) < len(vres.errors)
                        and len(_dropped_required_verbs(
                            framework2, query, intent, catalog, require_source_links=False))
                        <= len(_dropped_required_verbs(
                            framework, query, intent, catalog, require_source_links=False))):
                    framework = framework2
                    _turn_measure("selected")
                else:
                    log.info("[L2 validator] ri-proposta SCARTATA: %d errori "
                             "contro %d o azioni richieste perse",
                             len(_errs2), len(vres.errors))
            _measure("observe", "validator:selection", framework)

    # Preparazione UNIVERSALE pre-esecuzione (funzione condivisa, 10/7):
    # guards (idempotenti — 2ª passata no-op sul path normale) → output_policy
    # → ordering → consent gate → mass gate. UNICA fonte con la recovery.
    framework = _finalize_framework_for_run(framework, intent, query,
                                            catalog, runtime_ctx, seeds=seed_state or ())

    if framework.request_action_rejection:
        framework = _alternative(framework)
    elif _accepted_rejection(framework, query):
        may_retry = False
        log.info("[guard] plan rejected by an accepted change → re-propose")
        _turn_measure("proposal", "accepted_rejection")
        _other = proposer.propose(
            query=query, intent=intent, pool=pool_names,
            excluded_hashes=excluded | {_proposed_hash, compute_framework_hash(framework)},
            llm_call=llm_call_wise, lang=lang, catalog=catalog,
            prior_steps=seed_state or ())
        _measure("observe", "accepted_rejection:reproposal", _other)
        framework = _select_alternative(framework, _other)
        _measure("observe", "accepted_rejection:selection", framework)

    # Last word before any executor: never replace an explicit side effect
    # with a harmless lookup.  Re-proposal and deterministic guards have
    # already had their chance above, so a residual means there is no safe
    # executable plan in the current catalog.
    _missing_actions = _dropped_required_verbs(framework, query, intent, catalog,
                                               weak_evidence=False)
    if _missing_actions and framework.request_action_rejection is None:
        log.info("[intent-fulfilment] unavailable actions=%s",
                 ",".join(sorted(_missing_actions)))
        return _required_action_not_planned(
            framework, query, intent, _missing_actions, t_start=t_start)

    # Execute
    durable, run, framework = _execute_with_lre_boundary(framework)
    if durable is not None:
        return durable
    # Record observation (per future feedback). Skip se non cacheabile
    # (single-executor / valore numerico baked): L1 non deve avere valori baked.
    # Seed-state (ADR 0177 M1): non cachare i turni con allegati (vedi L0/L1).
    # + no-cache-on-error (9/7): un run in errore/degenere NON diventa
    # observation (prima entrava e contribuiva alle promozioni cluster —
    # una delle 3 modalità di fallimento L0/L1, turn ad19e8b4).
    if (turn_id and intent.is_complete() and not seed_state
            and _run_is_cacheworthy(run)
            and _should_cache_plan(framework, query)):
        try:
            _ap.record_observation(
                turn_id=turn_id, intent=intent, framework=framework,
                query=query, latency_ms=run.elapsed_ms, catalog=catalog,
                framework_raw=_framework_raw)
            # W1 learning-loop (ADR 0185): turno engine OK e COSTOSO ripetuto
            # → autopath SHADOW (senza aspettare il ✓ umano). Deterministico,
            # soglie METNOS_SEED_STEPS/METNOS_SEED_REPEAT; no-op se un
            # autopath active esiste già per l'intent.
            _ap.seed_from_run(
                intent=intent, framework=framework,
                n_steps=len(run.steps or []), catalog=catalog)
        except Exception as ex:
            # Feedback best-effort: il fallimento non blocca il turno ma NON è
            # silenzioso (§2.8) — traccia per diagnosticare regressioni di
            # record_observation senza alterare il flusso.
            log.debug("record_observation fallita (best-effort): %r", ex)

    # On error → Recovery
    if run.final_kind == "error":
        err_class = classify_error(run)
        # ANTI-DOPPIA-ESECUZIONE al confine recovery (bug live mat-2/anom,
        # 7/7): un leg fallito-PARZIALE ha gia' COMMITTATO mutazioni (delete
        # glob §2.4: 3 file rimossi, 1 system-file refuse → ok=False) — la
        # recovery rilancerebbe una SECONDA pipeline mutante sugli stessi
        # target (leg-1 invisibile nel turn record → «cancellazioni
        # fantasma»). Con mutazioni committate: NIENTE recovery, si passa
        # dritti all'esito parziale onesto qui sotto (SoT del criterio:
        # _leg_committed_mutations / pipeline_effects, 2/7).
        _committed = _leg_committed_mutations(run)
        # A required side-effect that fails after successful producer work is
        # an honest localized partial result, not a reason to re-plan the whole
        # request.  Recovery can otherwise repeat the read and replace the
        # failed send/write with a harmless description, erasing both the
        # attempted action and its failure from the canonical turn record.
        _localized_partial = any(isinstance(s.result, dict) and s.result.get("_list_partial_notice") for s in run.steps or [])
        _saw_success = False
        for _step in run.steps or []:
            _result = _step.result if isinstance(_step.result, dict) else {}
            if _result.get("ok") is True:
                _saw_success = True
                continue
            _head = (_step.tool or "").split("_", 1)[0]
            if (_saw_success and _result.get("ok") is False
                    and _head in {"send", "write", "create", "delete",
                                  "move", "share", "set", "order"}):
                _localized_partial = True
                break
        if _committed:
            log.info("[L3 recovery] SKIP: mutazioni gia' committate nel leg "
                     "fallito %s — esito parziale, no re-run", _committed)
        if _localized_partial:
            log.info("[L3 recovery] SKIP: side-effect fallito dopo uno step "
                     "riuscito — preservo l'esito parziale localizzato")
        # Deterministic corrections remain available for concrete causes
        # (e.g. a glob reported as not_found); recovery gates model calls.
        if not _committed and not _localized_partial:
            if verbose:
                log.info("[L3 recovery] class=%s", err_class)
            framework_alt = recovery.recover(
                failed_run=run, query=query, intent=intent,
                pool=pool_names, proposer=proposer,
                llm_call=llm_call_wise, lang=lang, catalog=catalog)
            if framework_alt is not None:
                # Preparazione UNIVERSALE (10/7, turn 1f1eb714): il piano di
                # recovery riceve la STESSA pipeline del path L3 — prima aveva
                # solo ordering+mass-gate, SENZA i guard: il challenger poteva
                # eseguire un tool semanticamente estraneo all'intent
                # (get_location per «ip …» dopo 2 fallimenti remoti).
                framework_alt = _finalize_framework_for_run(
                    framework_alt, intent, query, catalog, runtime_ctx, seeds=seed_state or ())
                # Same last word as the initial path (gate above, 16/8): a
                # recovery plan must not replace an explicit side effect with
                # a harmless lookup either. The leg is MORE exposed, not less:
                # `recover` removes the failed tool from the pool, so when
                # that tool was the only one carrying the required verb the
                # proposer can only answer with a read-only sibling — and a
                # confident «here is what I found» for a request to install is
                # the §2.8 anti-pattern, not a recovery.
                _missing_alt = _dropped_required_verbs(
                    framework_alt, query, intent, catalog, weak_evidence=False)
                if _missing_alt:
                    log.info("[L3 recovery] REJECT: unavailable actions=%s",
                             ",".join(sorted(_missing_alt)))
                    # After a usage error (wrong arguments, missing input)
                    # the capability exists: its loss here is not a gap.
                    return _required_action_not_planned(
                        framework_alt, query, intent, _missing_alt, t_start=t_start,
                        record_gap=err_class == "wrong_tool")
                if (compute_execution_fingerprint(framework_alt)
                        == compute_execution_fingerprint(framework)):
                    # Re-running the same executable graph cannot recover an
                    # argument/contract failure; it only doubles latency and
                    # may repeat expensive producers. Compare *after* all
                    # deterministic rewrites and include actual argument
                    # values: a genuinely reformulated query must be allowed,
                    # while a prose-only final-message change must not.
                    log.info("[L3 recovery] SKIP: finalized plan unchanged")
                    framework_alt = None
            if framework_alt is not None:
                _turn_measure("selected", "recovery")
                durable, run2, framework_alt = _execute_with_lre_boundary(framework_alt)
                if durable is not None:
                    return durable
                # Any input pause keeps the recovered plan's tail, including
                # executor-owned forms that have no gate_dialog_id.
                if run2.final_kind == "ask" or getattr(run2, "gate_dialog_id", ""):
                    return DispatchResult(
                        final_text=run2.final_text, final_kind=run2.final_kind,
                        match_source="recovery",
                        framework_hash=run2.framework_hash,
                        elapsed_ms=int((time.time() - t_start) * 1000),
                        run=run2, framework=framework_alt,
                        error_class=err_class)
                if run2.final_kind == "answer":
                    # Il piano RECUPERATO ha funzionato: cacharlo evita di
                    # ripetere fallimento+recovery alla prossima ripetizione.
                    # Seed-state (ADR 0177 M1): turni con allegati non cacheati.
                    _written = 0
                    if not seed_state:
                        _written = _maybe_record_fastpath(
                            query, intent, framework_alt, run2, catalog=catalog)
                    return DispatchResult(
                        final_text=run2.final_text, final_kind="answer",
                        match_source="recovery",
                        framework_hash=run2.framework_hash,
                        elapsed_ms=int((time.time() - t_start) * 1000),
                        run=run2, framework=framework_alt,
                        error_class="",
                        fastpath_rows=(_written,) if _written else ())
                # §2.8 (bug live 1ba8e2c4, 6/7): il run di RECOVERY è fallito.
                # La verità più recente è run2 — che può aver TENTATO una
                # mutazione (es. delete di massa → timeout con esecuzione
                # PARZIALE sul device). Spiegare run1 la nasconderebbe: da qui
                # in poi terminator/TurnLog vedono run2.
                run = run2
                framework = framework_alt
                err_class = classify_error(run2)
        # §2.8 esito PARZIALE (bug live 8025922, 6/7): un run «error» il cui
        # step MUTANTE ha comunque effetti reali (delete 456: 455 ok, 1
        # system-file rifiutato) NON è materia da terminator («pipeline
        # malformata» = falso). final vuoto+kind answer → il finalizer
        # TurnLog compone la verità (conteggio + notice sul fallito).
        _pm = 0
        for _s in reversed(run.steps or []):
            _r = _s.result if isinstance(_s.result, dict) else {}
            if ((_s.tool or "").split("_", 1)[0] in
                    ("delete", "move", "write", "create", "send", "share",
                     "order", "change")
                    and (_r.get("ok_count") or _r.get("results"))):
                _pm = _r.get("ok_count") or len(_r.get("results") or [])
                break
        if _pm:
            from messages import get as _pmsg
            if str(run.aborted_reason or "").startswith("cap_steps"):
                # Il cap dopo una mutazione create-only non è un
                # completamento. Il vecchio ramo partial_mutation occultava
                # gli artefatti a valle mai eseguiti.
                _collected = 0
                for _s in reversed(run.steps or []):
                    _r = _s.result if isinstance(_s.result, dict) else {}
                    if isinstance(_r.get("entries"), list):
                        _collected = len(_r["entries"])
                        break
                return DispatchResult(
                    final_text=_pmsg(
                        "MSG_SEARCH_PARTIAL_OR_INTERRUPTED", n=_collected),
                    final_kind="answer",
                    match_source="partial_interrupted",
                    framework_hash=run.framework_hash,
                    elapsed_ms=int((time.time() - t_start) * 1000),
                    run=run, framework=framework, error_class=err_class)
            return DispatchResult(
                final_text=_pmsg("MSG_DEGENERATE_FINAL_MUTATIONS", n=_pm),
                final_kind="answer", match_source="partial_mutation",
                framework_hash=run.framework_hash,
                elapsed_ms=int((time.time() - t_start) * 1000),
                run=run, framework=framework, error_class=err_class)
        # Recovery failed or out_of_scope → Terminator
        resp = terminator.explain(
            query=query, intent=intent,
            failed_run=run, error_class=err_class)
        observed_error_class = ""
        for failed_step in reversed(run.steps or []):
            failed_result = (
                failed_step.result
                if isinstance(failed_step.result, dict) else {}
            )
            observed = result_error_classes(failed_result)
            if observed:
                observed_error_class = observed[0]
                break
        return DispatchResult(
            final_text=resp.final_text, final_kind="error",
            match_source="terminator",
            framework_hash=run.framework_hash,
            elapsed_ms=int((time.time() - t_start) * 1000),
            run=run, framework=framework,
            error_class=observed_error_class or err_class)

    # Seed-state (ADR 0177 M1): turni con allegati (upload) non cacheati.
    _written = 0
    if not seed_state:
        _written = _maybe_record_fastpath(
            query, intent, framework, run, catalog=catalog)
    return DispatchResult(
        final_text=run.final_text, final_kind=run.final_kind,
        match_source="engine", framework_hash=run.framework_hash,
        elapsed_ms=int((time.time() - t_start) * 1000),
        run=run, framework=framework,
        fastpath_rows=(_written,) if _written else ())
