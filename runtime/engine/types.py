"""engine/types.py — dataclass canonici condivisi fra tutti i layer.

Tipo single-source-of-truth per:
  - Intent: output di intent_extractor (verb/object/keywords)
  - Framework: output di Proposer (steps, fillers, final_message)
  - StepResult / RunResult: output di Executor (per step + aggregato)
  - Error / ErrorClass: classificazione errori (4 classi strutturali)

§7.3 universalità: nessun campo domain-specific. Aggiungere nuovo
executor non richiede modifiche qui.
"""
from __future__ import annotations

from dataclasses import dataclass, field


# ── Intent (output intent_extractor) ──────────────────────────────────────

@dataclass
class Intent:
    # Classe language-neutral prodotta dal classificatore chiuso.  ``unknown``
    # conserva il fallback prudente storico; ``conversation`` e
    # ``metnos_help`` impediscono invece al planner di inventare un'azione.
    # Il Tutor intercetta normalmente ``metnos_help`` prima del runtime.
    kind: str = "unknown"
    verb: str = ""
    object: str = ""
    keywords: list[str] = field(default_factory=list)
    confidence: float = 1.0
    lang: str = "it"
    # Decomposizione compound (4/6): per una query multi-azione l'intent LLM
    # ritorna la LISTA ordinata dei sotto-intenti {verb,object}, uno per
    # clausola. `verb`/`object` restano il PRIMARIO (actions[0]) per back-compat;
    # `actions` abilita il ranking pool per-clausola in dispatch (fix routing
    # compound SENZA dizionari di sinonimi — multilingue via LLM).
    actions: list[dict] = field(default_factory=list)

    def is_complete(self) -> bool:
        return bool(self.verb and self.object)


# ── Framework (output Proposer, input Executor) ───────────────────────────

@dataclass
class StepSpec:
    """Singolo step del framework. Args può contenere placeholder
    ${FILLER:name}, ${stepN.field}, ${RUNTIME:key}, from_step:int.
    """
    tool: str
    args: dict = field(default_factory=dict)
    if_prev_entries_nonempty: bool = False  # guard mutating step


@dataclass
class FillerSpec:
    """Specifica per ${FILLER:name} risolto via LLM fast tier."""
    prompt: str = ""
    default: str = ""
    tier: str = "fast"


@dataclass
class Framework:
    steps: list[StepSpec] = field(default_factory=list)
    fillers: dict[str, FillerSpec] = field(default_factory=dict)
    final_message: str = ""  # template con placeholder ${stepN.field}
    # Budget elevato esclusivamente da normalizzatori deterministici interni.
    # Non viene deserializzato dall'output LLM né serializzato nelle cache: un
    # piano proposto resta quindi soggetto al cap ordinario dell'Executor,
    # mentre una pipeline canonica può dichiarare il proprio numero finito di
    # passi dopo essere stata ricostruita e validata dal runtime.
    runtime_step_cap: int = field(default=0, repr=False, compare=False)
    # Set at the request boundary, never by the proposer or a cached plan.
    file_path_query: str | None = field(default=None, repr=False, compare=False)
    request_action_rejection: object = field(default=None, repr=False, compare=False)

    @classmethod
    def from_dict(cls, d: dict) -> "Framework":
        """Costruisce Framework da dict (output Proposer JSON parse)."""
        if not isinstance(d, dict):
            return cls()
        # Tollera output LLM malformato (§2.8/§7.3): uno step o un filler
        # emesso come stringa invece che come oggetto NON deve far crashare il
        # parse dei candidati (prima: `s.get`/`v.get` su str → AttributeError →
        # planner a mani vuote). Gli elementi non-dict vengono ignorati.
        steps = [
            StepSpec(
                tool=s.get("tool", ""),
                args=s.get("args") or {},
                if_prev_entries_nonempty=bool(s.get("if_prev_entries_nonempty")),
            )
            for s in (d.get("steps") or [])
            if isinstance(s, dict)
        ]
        fillers = {
            k: FillerSpec(
                prompt=v.get("prompt", ""),
                default=v.get("default", ""),
                tier=v.get("tier", "fast"),
            )
            for k, v in (d.get("fillers") or {}).items()
            if isinstance(v, dict)
        }
        return cls(
            steps=steps,
            fillers=fillers,
            final_message=d.get("final_message", ""),
        )

    def to_dict(self) -> dict:
        return {
            "steps": [
                {"tool": s.tool, "args": s.args,
                 **({"if_prev_entries_nonempty": True}
                    if s.if_prev_entries_nonempty else {})}
                for s in self.steps
            ],
            "fillers": {
                k: {"prompt": v.prompt, "default": v.default, "tier": v.tier}
                for k, v in self.fillers.items()
            },
            "final_message": self.final_message,
        }


# ── Run result (output Executor) ──────────────────────────────────────────

@dataclass
class StepRun:
    step_idx: int
    tool: str
    args: dict
    result: dict
    ok: bool
    latency_ms: int
    # «Semina di turno» (ADR 0177 M1): natura dello step quando entra come
    # SEED (stato-pregresso iniettato prima del piano, vs step eseguito ORA).
    #   "live" — eseguito in questo turno (default, ogni step reale).
    #   "input" — seed CONSUMABILE: un input pronto che il primo step reale
    #             usa via from_step=1 (es. foto @uploaded). NON è "fatto".
    #   "done" — seed GIÀ ESEGUITO in un turno precedente (continuazione di un
    #            dialogo/gate): il proposer NON deve ri-emetterlo, gli step a
    #            valle lo referenziano via from_step. Guardia dedup deterministica.
    kind: str = "live"
    # Host di ESECUZIONE reale dello step (data-locality per la co-location
    # consumer↔producer, 7/7/2026): "server" (locale su .33) o un device_id
    # (girato in remoto). Un consumer from_step di un producer "server" deve
    # restare sul server (i suoi entries/path sono dati locali). Derivato da
    # `result["_ran_on_device"]` (settato al choke-point invoke_executor).
    host: str = "server"
    # Autorita' dei DATI prodotti. Di norma coincide con `host`, ma un
    # trasformatore puro eseguito sul server (es. filter_entries) conserva i
    # path del producer Windows: quei path devono continuare a essere letti
    # sul device. Separare i due concetti evita di interpretare C:\\... come un
    # path locale solo perche' il filtro e' computato su .33.
    data_host: str | None = None
    # Runtime-owned, signed classification for the final invocation args.
    execution_effect: str | None = None
    # Private continuation derived from a signed frozen-plan declaration.
    frozen_plan_resume: dict | None = None
    # Source position and argument names populated by an executed row binding.
    row_input: tuple[int, tuple[str, ...]] | None = None


@dataclass
class RunResult:
    steps: list[StepRun] = field(default_factory=list)
    final_text: str = ""
    final_kind: str = ""        # answer | error | ask
    framework_hash: str = ""
    ok_count: int = 0
    elapsed_ms: int = 0
    aborted_reason: str = ""
    # gate-resume (20/6/2026): dialog_id del gate get_approval che ha messo in
    # PAUSA la pipeline (decision=input_required). Il bridge lo usa per
    # persistere il contesto di ripresa nel dialog (on_complete
    # resume_engine_gate); "" se nessun gate in pausa.
    gate_dialog_id: str = ""
    gate_request_action_grant: str = ""
    # Skipped plan slots before a pause, excluded from reported observations.
    skipped_step_count: int = 0
    # Original reference slots for a paused date choice, including skipped slots.
    record_date_history: list[StepRun] | None = None


# ── Structural error vocabulary and replanning policy (§7.3) ─────────────

ErrorClass = str  # structural classes or the failed executor's concrete class

def is_device_failure(result: dict | None) -> bool:
    return isinstance(result, dict) and result.get("ok") is False and (
        result.get("error_class") in ("device_error", "placement", "remote_timeout")
        or result.get("error_code") == "ERR_DEVICE_OUTPUT_UNREADABLE"
    )


ERROR_CLASSES = ("wrong_tool", "wrong_args", "missing_input", "out_of_scope")
RECOVERABLE = frozenset({
    "wrong_tool", "wrong_args", "missing_input", "invalid_args", "invalid_input",
    "wrong_type", "search_no_results", "session_lost", "session_expired",
})

# Errori operativi dichiarati dagli executor: cambiare piano o strumento non
# ripara rete/servizio. Restano fuori dalle quattro classi strutturali del
# recovery, ma impediscono di degradare a ``wrong_args`` e false lacune synt.
OPERATIONAL_ERROR_CLASSES = frozenset({
    "network", "timeout", "server_error", "rate_limited", "sidecar_down",
    "provider_unavailable", "service_unavailable", "exception", "device_error",
    "browser_unavailable", "side_browser_unavailable", "navigation_failed",
    "index_missing", "schema_too_old",
    # Il sidecar Playwright porta un'impronta del proprio codice: un processo
    # avviato prima di una modifica ai moduli di confine diventa incompatibile
    # per costruzione (`playwright_sidecar/contract.py`). E' lo stesso guasto di
    # `sidecar_down` — un processo da riavviare — e stava fuori da questo
    # insieme: il terminatore lo trattava come piano sbagliato e rispondeva
    # «aggiungi dettagli concreti (percorso, nome, periodo)», cioe' chiedeva
    # all'utente di riparare un guasto del servizio. Turno reale 71d4ac52,
    # 6/8/2026, con il sidecar fermo dal 2/8.
    "sidecar_contract_mismatch",
    # Capacita' del servizio, non forma della richiesta: le sessioni browser
    # hanno un tetto per utente (2) e uno globale (4), e scadono per inattivita'
    # dopo 15 minuti. Chi chiede mentre il tetto e' pieno non ha scritto male
    # la domanda — deve solo ritentare. Turno reale f50762f6, 6/8/2026: la
    # sessione occupata era di un TEST, e l'utente ha letto «aggiungi dettagli
    # concreti (percorso, nome, periodo)».
    "quota_exceeded", "capacity",
    # Un comando eseguito e fallito non e' un errore di argomenti e non va
    # ripianificato automaticamente: conserva il motivo osservato.
    "operation_failed",
    # Guasti della catena di ricerca: cambiare parole non ripara il motore o il
    # valutatore di pertinenza. ``search_no_results`` resta fuori: quello ammette
    # un solo tentativo alternativo governato dal recovery.
    "search_backend_unavailable", "search_backend_invalid",
    "search_relevance_unavailable", "local_model_unavailable",
})


def result_error_classes(result: dict | None) -> tuple[str, ...]:
    """Classi strutturate top-level e per-item, deduplicate in ordine."""
    if not isinstance(result, dict):
        return ()
    values = [result.get("error_class")]
    failed = result.get("failed")
    if isinstance(failed, list):
        values.extend(item.get("error_class") for item in failed
                      if isinstance(item, dict))
    seen = set()
    out = []
    for value in values:
        value = str(value or "").strip().lower()
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return tuple(out)


def result_error_detail(result: dict | None, *, max_items: int = 3) -> str:
    """Dettagli espliciti, errori per-item, poi summary fallito e oscurato."""
    if not isinstance(result, dict):
        return ""
    direct = (result.get("final_message_hint") or result.get("error")
              or result.get("message"))
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    failed = result.get("failed")
    if not isinstance(failed, list):
        failed = []
    parts = []
    for item in failed:
        if not isinstance(item, dict):
            continue
        detail = item.get("error") or item.get("message")
        if isinstance(detail, str) and detail.strip():
            clean = detail.strip()
            if clean not in parts:
                parts.append(clean)
        if len(parts) >= max(1, max_items):
            break
    if parts:
        return "; ".join(parts)
    summary = result.get("summary")
    if (result.get("ok") is not False or not isinstance(summary, str)
            or not summary.strip()):
        return ""
    # Stesse protezioni del fallback TurnLog, solo per questo ultimo ramo:
    # importare i tipi non deve caricare lessico, sqlite e i18n.
    try:
        from credential_intake import scrub_sensitive_text
        import detection_lexicon_seed_runtime_safety as safety

        clean, _ = scrub_sensitive_text(summary.strip())
        if safety.matches(safety.RUNTIME_INTERNAL_LEAK, clean, fail_closed=True):
            return ""
        clean = clean.strip()
    except Exception:
        return ""  # mai ripiegare sul testo grezzo se il controllo fallisce
    # Tagliare prima dell'oscuramento potrebbe lasciare un frammento segreto.
    return clean[:1200].rstrip() + "…" if len(clean) > 1200 else clean
