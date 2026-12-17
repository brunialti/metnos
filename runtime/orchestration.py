"""orchestration — auto-orchestrazione di get_inputs per `decision='needs_inputs'`
(ADR 0091, 5/5/2026).

Il pattern Strato 2 di ADR 0089 (admin emette stringa testuale «mi servono
credenziali») viene rimpiazzato da una orchestrazione lato runtime: quando
admin (o un altro tool) ritorna `decision="needs_inputs"`, il runtime invoca
sinteticamente `get_inputs(fmt="auto")` con il payload dichiarato e salva un
callback `on_complete` insieme allo stato del dialogo. Quando il dialogo si
completa (HTTP form submit oppure conversazione sequenziale Telegram), il
runtime applica il callback: salva le credenziali cifrate e ri-invoca admin
con gli args originali (resume_call).

Architettura:

  +----------------+         +-------------------+         +---------------+
  | admin (PLANNER)| -- needs_inputs ----------> | agent_runtime |
  +----------------+         +-------------------+         +-------+-------+
                                                                   |
                                                                   v
                                                  invoke_get_inputs_internal()
                                                                   |
                                                                   v
                                                         +-------------------+
                                                         | dialog_pending    |
                                                         | (state + on_complete)
                                                         +---------+---------+
                                                                   |
                       <-------- final_answer carta UI -------------+
                                                                   |
        (utente compila form HTTP o sequenza dialog Telegram)      |
                                                                   v
                                                       process_completion_callback()
                                                                   |
                              +------------------------------------+
                              v                                    v
                   credentials.store(domain, ...)        invoke_verb_unique("admin", ...)
                                                                   |
                                                                   v
                                                         risposta utente nel canale

the design guide §7.9 (deterministico > LLM): tutta la pipeline di orchestrazione
e' codice deterministico. L'unico LLM nella catena e' il PLANNER iniziale
che chiama admin la prima volta; il resume e' una chiamata diretta al verb.
"""
from __future__ import annotations

import os
import json
import hmac
import sys
import time
import uuid
from contextvars import ContextVar, copy_context
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).parent))

import dialog_pending
import executor_progress
from logging_setup import get_logger
from messages import get as _msg

log = get_logger(__name__)

# Only the dialog producer may attest controls emitted during a callback.
_callback_dialog_ids = ContextVar("callback_dialog_ids", default=None)


# A process can exist before the capability it exposes is ready. Keep one
# short, package-agnostic settle window before the already bounded retry.
_MANAGED_DEPENDENCY_SETTLE_S = 2.0


def _shape_result_for_chat(res) -> str:
    """Backstop universale no-raw-leak (§output formatter): MAI `json.dumps`
    grezzo in chat (l'utente vedrebbe «{...}», bypassando l'i18n). Testo pulito
    da final_message_hint/summary → `✗ <err>` → entries (reader §2.6) →
    MSG_ACTION_DONE. Single source per tutti i result-shaper di orchestration."""
    if isinstance(res, dict):
        msg = res.get("final_message_hint") or res.get("summary")
        if msg:
            return msg
        if res.get("ok") is False:
            err = res.get("error") or res.get("error_class") or ""
            return f"✗ {err}" if err else _msg("ERR_GENERIC")
        # READER (§2.6: `entries` = dati letti, `results` = mutazione): i dati
        # SONO la risposta — un resume che legge un foglio e risponde solo
        # «✓ Operazione completata» butta il contenuto (turn 1e895534→«1»).
        # Render compatto deterministico; i mutanti (results) restano al ✓.
        entries = res.get("entries")
        if isinstance(entries, list) and entries:
            return _fmt_reader_entries(entries)
        return _msg("MSG_ACTION_DONE")
    return str(res)


_READER_PREVIEW_CAP = 20


def _fmt_reader_entries(entries: list) -> str:
    """Render compatto delle entries di un reader per la chat (§7.9, no LLM).
    RIGHE di foglio (list[list], read_spreadsheet §2.6) → tabella markdown
    (riga-0 = header se tutte etichette non-numeriche, come
    `extract_entries._looks_like_header_row`); altrimenti lista compatta via
    `_fmt_entries_block`. Cap §2.7 con nota MSG_TOP_OF."""
    rows = [e for e in entries if isinstance(e, (list, tuple))]
    if rows and len(rows) == len(entries):
        from extract_entries import _looks_like_header_row
        from output_format import format_table
        out: list[str] = []
        body = [list(map(lambda c: "" if c is None else str(c), r))
                for r in rows]
        headers = None
        if _looks_like_header_row(body[0]):
            headers, body = body[0], body[1:]
        if len(body) > _READER_PREVIEW_CAP:
            out.append(_msg("MSG_TOP_OF", top=_READER_PREVIEW_CAP,
                            total=len(body)))
            body = body[:_READER_PREVIEW_CAP]
        if not headers:
            width = max((len(r) for r in body), default=0)
            headers = [f"c{i+1}" for i in range(width)]
        width = len(headers)
        body = [(r + [""] * (width - len(r)))[:width] for r in body]
        out.append(format_table(headers=headers, rows=body))
        return "\n".join(out)
    return _fmt_entries_block(entries, _READER_PREVIEW_CAP)


# ── Helper: sender_id stabile per lo storage ──────────────────────────

def _safe_sender(actor: str, channel: Optional[str]) -> str:
    """Deriva un sender_id stabile per lo storage del dialogo. Coerente con
    `executors/get_inputs/get_inputs.py:_safe_sender` (single source of
    truth: stessa shape `{channel}:{actor}` o `actor`)."""
    if not actor:
        actor = "host"
    if channel:
        return f"{channel}:{actor}"
    return actor


from timefmt import now_iso_offset as _utc_now_iso


# ── invoke_get_inputs_internal ────────────────────────────────────────

def invoke_get_inputs_internal(*,
                                sender_id: str,
                                title: str,
                                description: Optional[str],
                                dialog: list[dict],
                                fmt: str = "auto",
                                on_complete: Optional[dict] = None,
                                actor: str = "host",
                                owner_user_id: str,
                                channel: Optional[str] = None,
                                timeout_s: Optional[int] = None,
                                origin_turn_id: str = "",
                                form_only: bool = False) -> dict:
    """Orchestrazione runtime-side di `get_inputs` (ADR 0091).

    Replica il comportamento dell'executor `get_inputs.invoke()` ma vive nel
    runtime cosi' puo' iniettare il campo `on_complete` (non visibile al
    PLANNER) nello stato persisto. Il runtime intercetta il completamento
    via `process_completion_callback` ed esegue il callback dichiarativo.

    Args:
      sender_id: chiave di storage (`{channel}:{actor}` oppure `actor`).
      title: titolo della carta UX (max 80 char).
      description: secondo stringa opzionale.
      dialog: lista di step `{var, prompt, schema, ...}` (validata dall'
              executor get_inputs lato esecuzione, qui assumiamo OK; viene
              comunque ri-validata dalla forma JSON sul disco).
      fmt: 'auto' | 'dialogue' | 'form' | 'voice'.
      on_complete: dict callback dichiarativo (vedi process_completion_callback).
      actor: identita' user (multi-user, ADR 0035).
      channel: 'http' | 'telegram' | None (auto-detect lato fmt='auto').
      timeout_s: TTL del dialogo. Se None, default per forma via
                 `dialog_pending.default_timeout_for` (60s semplici, 600s form/credenziali).

    Returns:
      dict con la stessa shape di get_inputs.invoke():
      {ok, decision="input_required", dialog_id, step_total, fmt,
       final_message_hint, expandable_caps: [{kind: "get_inputs_response", ...,
       sender_for_state: sender_id}]}
    """
    if (_dispatch := sys.modules.get("engine.dispatch")) is not None:
        _dispatch._require_execution()
    if not isinstance(title, str) or not title.strip():
        return {"ok": False, "error": _msg("MSG_ORCH_TITLE_MISSING")}
    if not isinstance(dialog, list) or not dialog:
        return {"ok": False, "error": _msg("MSG_ORCH_DIALOG_EMPTY")}
    owner_user_id = str(owner_user_id or "").strip()
    if not owner_user_id:
        return {"ok": False, "error": _msg(
            "MSG_ORCH_SAVE_PENDING_FAILED", detail="owner unavailable")}
    # A site or mailbox credential form also asks the names the user will call
    # it by; the step is the runtime's, its value never reaches the executor.
    from invocation_form import augment_dialog
    dialog, on_complete = augment_dialog(dialog, on_complete, owner_user_id)

    n_steps = len(dialog)
    # Risolvi fmt='auto' lato runtime. Su HTTP:
    # - se almeno uno step ha kind=choice_with_preview → form (radio +
    #   thumbnail face crops + foto intera via context_image_path: il
    #   testo non puo' rendere immagini, sarebbe inutilizzabile)
    # - se n_steps >= 2 → form (allineato con get_inputs.py:_decide_fmt
    #   8/5/2026, soglia abbassata 3→2)
    # Su Telegram (10/6/2026, parita' con get_inputs.py:_decide_fmt):
    # - tutti gli step yes_no/choice/choice_with_preview → telegram_inline
    #   (inline keyboard: un bottone per alternativa; vale per TUTTI i
    #   flussi di autorizzazione orchestrati — strato3/frontier, cap-expand,
    #   approva/edita/rifiuta — non solo per i dialog aperti dal PLANNER).
    # - altrimenti dialogue (sequenza testuale, degrado onesto §2.8 per
    #   kind non rappresentabili a bottoni: text/credentials/number/...).
    has_preview_step = any(
        (s.get("schema") or {}).get("kind") == "choice_with_preview"
        for s in dialog
    )
    if form_only:
        resolved_fmt = "form"
    elif fmt == "auto":
        if channel == "http":
            # form anche a 1 SOLO step se tutto e' cliccabile (choice/yes_no):
            # una scelta si clicca, non si trascrive — parita' con la regola
            # Telegram (inline keyboard), turn 1e895534. Kind testuali
            # (text/credentials/...) mono-step restano dialogue.
            from channels.inline_ui import all_choice_like
            resolved_fmt = ("form"
                            if (has_preview_step or n_steps >= 2
                                or all_choice_like(dialog))
                            else "dialogue")
        elif channel == "telegram":
            from channels.inline_ui import all_inline_compatible
            resolved_fmt = ("telegram_inline"
                            if all_inline_compatible(dialog) else "dialogue")
        else:
            resolved_fmt = "dialogue"
    elif fmt == "voice":
        resolved_fmt = "dialogue"  # stub: voice degrada a dialogue
    else:
        resolved_fmt = fmt
    # `form` e' un concetto della chat HTTP (iframe inline / pagina standalone).
    # Su canali non-HTTP (Telegram, voce) non c'e' modo di renderizzare un form
    # con campi editabili → degrada a dialogue (sequenza testuale). Regola
    # generale, channel-aware: un executor puo' chiedere fmt='form' senza dover
    # conoscere il canale; il runtime fa il downgrade dove serve.
    if (not form_only and resolved_fmt == "form"
            and channel and channel != "http"):
        resolved_fmt = "dialogue"

    if timeout_s is None:
        timeout_s = dialog_pending.default_timeout_for(dialog, on_complete)

    dialog_id = uuid.uuid4().hex[:16]
    callback = dict(on_complete) if isinstance(on_complete, dict) else on_complete
    if isinstance(callback, dict):
        callback["owner_user_id"] = owner_user_id
        # Every callback that resumes an executor remains part of the turn
        # which opened the dialog.  Store the correlation in the callback
        # itself because completion dispatch consumes `on_complete`, while
        # `origin_turn_id` in state is UI metadata.  An explicit callback
        # value wins for deliberate cross-turn orchestration.
        if origin_turn_id:
            callback.setdefault("turn_id", origin_turn_id)
        # The request the resuming turn continues, if any, as the runtime
        # knows it (never as a tool's payload says): kept with the question so
        # that a resume after a restart still joins the request's undo.
        import undo
        _request = undo.request_of(str(callback.get("turn_id") or ""))
        if _request:
            callback["request_turn_id"] = _request
        else:
            callback.pop("request_turn_id", None)
    state = {
        "dialog_id": dialog_id,
        "title": title,
        "description": description,
        "dialog": dialog,
        "fmt": resolved_fmt,
        "fmt_arg": fmt,
        "values_collected": {},
        "step_index": 0,
        "started_at": _utc_now_iso(),
        "actor": actor,
        "owner_user_id": owner_user_id,
        "channel": channel or "",
        "timeout_s": int(timeout_s),
        "completed": False,
        "cancelled": False,
        # Form-only questions use the authenticated HTTP form. Telegram
        # presents that same form as an HTTPS URL.
        "form_only": bool(form_only),
        # ADR 0091: callback dichiarativo. Persiste insieme allo stato
        # cosi' il completamento (sequenziale o form) puo' processarlo
        # senza rebuild lato runtime.
        "on_complete": callback,
        # Comodita' per l'orchestratore: tieni traccia del sender per il
        # cap-pending registry, cosi' il daemon trova lo state al posto
        # giusto senza dover ricalcolarlo.
        "sender_id": sender_id,
        # turn_id del turno che ha EMESSO il dialog (es. "crea calendario" →
        # needs_inputs): persisterlo permette al completamento-form di
        # agganciare i badge feedback ✓/✗ alla bolla risultato (chat.html) su
        # un turn REALE gia' nel JSONL. Senza, il form-completion non e' un
        # turn → niente badge (regressione 3/6 passaggio dialogue→form).
        "origin_turn_id": origin_turn_id,
    }
    try:
        dialog_pending.save_pending(sender_id, dialog_id, state)
    except (OSError, ValueError, TypeError) as ex:
        return {"ok": False, "error": _msg("MSG_ORCH_SAVE_PENDING_FAILED", detail=str(ex))}

    emitted = _callback_dialog_ids.get()
    if emitted is not None and resolved_fmt == "form":
        emitted.append(dialog_id)
    final_message_hint = _build_final_message_hint(state, resolved_fmt)
    return {
        "ok": True,
        "decision": "input_required",
        "dialog_id": dialog_id,
        "step_index": 0,
        "step_total": n_steps,
        "values": {},
        "fmt": resolved_fmt,
        "final_message_hint": final_message_hint,
        "expandable_caps": [{
            "kind": "get_inputs_response",
            "dialog_id": dialog_id,
            "step_total": n_steps,
            "fmt": resolved_fmt,
            "sender_for_state": sender_id,
        }],
        "metadata": {
            "title": title,
            "n_steps": n_steps,
            "fmt": resolved_fmt,
            "actor": actor,
            "channel": channel or "",
            "orchestrated": True,  # flag: emesso dall'orchestratore, non dal PLANNER
        },
    }


def _build_final_message_hint(state: dict, fmt: str) -> str:
    """Genera il testo da mostrare all'utente per il primo step.

    Coerente con `executors/get_inputs/get_inputs.py:_build_final_message_hint`:
    duplichiamo la logica qui per evitare un import del modulo executor (che
    vive in `executors/`, non in PYTHONPATH del runtime).
    """
    _resolve_msg = dialog_pending.words
    title = _resolve_msg(state.get("title") or _msg("MSG_ORCH_DEFAULT_QUESTION_TITLE"))
    dialog = state.get("dialog") or []
    n = len(dialog)
    dialog_id = state.get("dialog_id") or ""
    descr = _resolve_msg(state.get("description") or "")
    if fmt == "form":
        # URL relativo: il browser usa lo stesso host della chat. Risolve
        # multi-LAN/multi-device senza dover indovinare l'IP server.
        # `inline_form_path` e' il segnale per chat.html: se presente,
        # renderizza un iframe inline invece di un link cliccabile.
        url = f"/agent/dialog/{dialog_id}/form"
        lines = [title]
        if descr:
            lines.append(descr)
        lines.append("")
        lines.append(f"INLINE_FORM:{url}")
        # Un modulo di soli BOTTONI non ha campi da compilare, e dirlo
        # contraddice cio' che la persona ha davanti: «1 campi da compilare;
        # rispondi annulla» sotto due pulsanti Si'/No manda a cercare una
        # casella che non c'e' (turno 989c8826, 17/8/2026). Il criterio e'
        # strutturale — che cosa dichiara lo schema — non un elenco di casi.
        _tutto_a_scelte = bool(dialog) and all(
            (step.get("schema") or {}).get("kind") in ("choice", "yes_no")
            for step in dialog)
        if any((step.get("schema") or {}).get("kind") == "browser_session"
               for step in dialog):
            lines.append(_msg("MSG_BROWSER_USER_PROMPT"))
            return "\n".join(lines)
        lines.append(_msg("MSG_ORCH_FORM_CHOICE_HINT") if _tutto_a_scelte
                     else _msg("MSG_ORCH_FORM_FIELDS_HINT", n=n))
        return "\n".join(lines)
    # dialogue (default)
    first = dialog[0]
    prompt = _resolve_msg(first.get("prompt") or "?")
    lines = [title]
    if descr:
        lines.append(descr)
    lines.append("")
    lines.append(_msg("MSG_ORCH_STEP_PROMPT", n=n, prompt=prompt))
    schema = first.get("schema") or {}
    if schema.get("kind") == "credentials":
        lines.append(_msg("MSG_DIALOG_MASKED_HINT").removeprefix("\n"))
    elif schema.get("kind") == "choice":
        choices = schema.get("choices") or []
        if choices:
            lines.append("")
            for i, ch in enumerate(choices, 1):
                _lbl = (ch.get("label", ch.get("value", ch))
                        if isinstance(ch, dict) else ch)
                lines.append(f"  {i}. {_lbl}")
    lines.append("")
    lines.append(_msg("MSG_ORCH_REPLY_NEXT_HINT"))
    return "\n".join(lines)


# ── process_completion_callback ───────────────────────────────────────

from dataclasses import dataclass as _dc, field as _dcfield


@_dc
class CompletionResult:
    """Esito STRUTTURATO di un dialog completato (5/7/2026, bug zip-line).

    Prima i consumer ritornavano solo str: un resume che ri-eseguiva un TURNO
    INTERO (disambiguazione foto) buttava attachments/gallery e la meta del
    turno — 74 foto rese come testo, senza badge né dati. `text` resta il
    contratto minimo (i canali senza media lo usano tal quale); attachments
    e meta viaggiano quando il dispatch li ha."""
    text: str = ""
    attachments: list = _dcfield(default_factory=list)
    turn_id: str = ""
    total_ms: int = 0
    target_device: str = ""
    # Stessa forma del payload `final` dei turni normali (SoT shape:
    # http_routes_agent._build_final_event_payload) — la bolla del resume
    # deve avere gallery-link e breadcrumb executor come ogni turno.
    gallery_url: str = ""
    n_total_matches: int = 0
    path: list = _dcfield(default_factory=list)
    inline_dialog_ids: list[str] = _dcfield(default_factory=list)
    conversation_id: str = ""


def _completion_receipt(result: CompletionResult) -> dict:
    """JSON-safe terminal outbox payload for a one-shot handoff."""

    return {
        "text": str(result.text or ""),
        "attachments": list(result.attachments or []),
        "turn_id": str(result.turn_id or ""),
        "total_ms": int(result.total_ms or 0),
        "target_device": str(result.target_device or ""),
        "gallery_url": str(result.gallery_url or ""),
        "n_total_matches": int(result.n_total_matches or 0),
        "path": list(result.path or []),
        "inline_dialog_ids": list(dict.fromkeys(
            list(result.inline_dialog_ids or []) + (_callback_dialog_ids.get() or []))),
    }


def _completion_from_receipt(receipt: dict) -> CompletionResult:
    """Rehydrate the exact result previously committed to the dialog outbox."""

    return CompletionResult(
        text=str(receipt.get("text") or ""),
        attachments=list(receipt.get("attachments") or []),
        turn_id=str(receipt.get("turn_id") or ""),
        total_ms=max(0, int(receipt.get("total_ms") or 0)),
        target_device=str(receipt.get("target_device") or ""),
        gallery_url=str(receipt.get("gallery_url") or ""),
        n_total_matches=max(0, int(receipt.get("n_total_matches") or 0)),
        path=list(receipt.get("path") or []),
        inline_dialog_ids=list(receipt.get("inline_dialog_ids") or []),
    )


def _completion_from_turnlog(new_log) -> CompletionResult:
    """CompletionResult da un TurnLog di run_turn (resume full-turn)."""
    from monitor_capture import finish_turn
    finish_turn(new_log)
    try:
        total_ms = int((getattr(new_log, "ts_end", 0)
                        - getattr(new_log, "ts_start", 0)) * 1000)
    except Exception:
        total_ms = 0
    atts = list(getattr(new_log, "attachments", None) or [])
    turn_id = getattr(new_log, "turn_id", "") or ""
    n_total = sum(1 for a in atts
                  if isinstance(a, dict) and a.get("kind") != "file")
    path_summary = []
    for st in getattr(new_log, "steps", None) or []:
        tool = getattr(st, "chosen_tool", "") or ""
        if not tool or getattr(st, "error", None) == "auto_final_on_duplicate":
            continue
        res = st.result if isinstance(getattr(st, "result", None), dict) else {}
        # Same badge contract as a live turn's final event: a resumed turn
        # must still mark the steps that sent requests to a cloud model.
        path_summary.append({"tool": tool, "ok": bool(res.get("ok", True)),
                             "cloud": bool(res.get("cloud_llm_calls"))})
    return CompletionResult(
        text=getattr(new_log, "final_message", "") or "",
        attachments=atts,
        turn_id=turn_id,
        total_ms=max(0, total_ms),
        target_device=getattr(new_log, "target_device", None) or "",
        gallery_url=(f"/agent/gallery/{turn_id}" if (n_total and turn_id) else ""),
        n_total_matches=n_total,
        path=path_summary,
        inline_dialog_ids=dialog_ids_from_turn(new_log),
        conversation_id=getattr(new_log, "conversation_id", "") or "",
    )


def dialog_ids_from_turn(record) -> list[str]:
    """Select runtime dialog proposals; generic executor fields are not authority."""
    def field(value, key, default=None):
        return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)

    def ids(caps):
        return {cap["dialog_id"] for cap in caps or []
                if isinstance(cap, dict) and cap.get("kind") == "get_inputs_response"
                and isinstance(cap.get("dialog_id"), str)}

    candidates, copied = set(), set()
    for step in field(record, "steps", []) or []:
        result = field(step, "result", {}) or {}
        if not isinstance(result, dict):
            continue
        proposed = ids(result.get("expandable_caps"))
        if field(step, "chosen_tool") in {"get_inputs", "get_approval"}:
            candidates.update(proposed)
            if isinstance(result.get("dialog_id"), str):
                candidates.add(result["dialog_id"])
        else:
            copied.update(proposed)
    # Turn-level proposals absent from generic results are emitted by runtime
    # orchestration (needs-inputs, consent, cap expansion, device deferral).
    candidates.update(ids(field(record, "expandable_caps", [])) - copied)
    return sorted(candidates)


def _attest_dialog_result(executor: str, result):
    """Record only the actual canonical producer invoked by this callback."""
    emitted = _callback_dialog_ids.get()
    if emitted is not None and executor in {"get_inputs", "get_approval"}:
        emitted.extend(dialog_ids_from_turn({"steps": [
            {"chosen_tool": executor, "result": result}]}))
    return result


def process_completion_callback(sender_id: str, dialog_id: str, *, actor: str = "host",
                                owner_user_id: str, channel: Optional[str] = None,
                                host_override: Optional[str] = None,
                                progress=None) -> "CompletionResult":
    emitted = []
    token = _callback_dialog_ids.set(emitted)
    try:
        with executor_progress.bind(progress):
            result = _process_completion_callback(
                sender_id, dialog_id, actor=actor, owner_user_id=owner_user_id,
                channel=channel, host_override=host_override)
        result.inline_dialog_ids = list(dict.fromkeys(result.inline_dialog_ids + emitted))
        return result
    finally:
        _callback_dialog_ids.reset(token)


def _process_completion_callback(sender_id: str, dialog_id: str,
                                  *, actor: str = "host",
                                  owner_user_id: str,
                                  channel: Optional[str] = None,
                                  host_override: Optional[str] = None
                                  ) -> "CompletionResult":
    """Wrapper pubblico: normalizza l'esito dei dispatch a CompletionResult
    (i dispatch legacy ritornano str; quelli full-turn CompletionResult)."""
    state = dialog_pending.load_pending(
        sender_id, dialog_id, owner_user_id=owner_user_id) or {}
    callback = state.get("on_complete")
    callback = callback if isinstance(callback, dict) else {}
    gated = callback.get("type") in {
        "gate_dispatch", "managed_dependency_resume", "resume_engine_gate",
        "resume_executor_gate_tail", "resume_lre_rest", "resume_action_roles",
    }
    nonce = str(callback.get("nonce") or dialog_id)
    if gated:
        # Stored values alone are not evidence of a submission. In particular
        # never replay old completed gates whose accepting boundary is absent.
        submitted = state.get("submissions") or {}
        steps = state.get("dialog") or []
        if not steps or any(
                not isinstance(submitted.get(step.get("var")), dict)
                or submitted[step.get("var")].get("source") not in {
                    "http_chat", "http_form_owner", "http_form_capability",
                    "telegram_chat", "telegram_button"}
                for step in steps):
            return CompletionResult(text=_msg(
                "MSG_ORCH_CONTINUATION_FAILED", detail="consent_submission_unverified"))
        claim = dialog_pending.begin_callback_once(
            sender_id, dialog_id, nonce, owner_user_id=owner_user_id)
        if claim.get("status") == "completed":
            return _completion_from_receipt(claim["receipt"])
        if claim.get("status") != "claimed":
            return CompletionResult(text=_msg(
                "MSG_ORCH_CONTINUATION_FAILED",
                detail="callback_" + str(claim.get("status") or "invalid")))
    try:
        if gated:
            from program_start_consent import remember_verified_dialog
            remember_verified_dialog(state, actor=actor, owner=owner_user_id)
        from user_lifecycle import owner_session
        from monitor_capture import segment_scope
        from llm_telemetry import count_model_calls
        from turn_origins import origin_scope, resolve_origin
        origin_turn = str(state.get("origin_turn_id") or callback.get("turn_id") or "")
        origin = resolve_origin(parent_turn_id=origin_turn) if origin_turn else "unknown"
        # A callback may inherit the finished HTTP request's context. Its
        # dispatch owns the resumed work, including executor-tail continuations.
        with owner_session(owner_user_id), segment_scope(
                independent=True, owner_id=owner_user_id,
                channel=channel), count_model_calls(), origin_scope(origin):
            out = _dispatch_completion(
                sender_id, dialog_id, actor=actor, channel=channel,
                owner_user_id=owner_user_id,
                host_override=host_override)
        result = (out if isinstance(out, CompletionResult) else
                  CompletionResult(text=str(out) if out is not None else ""))
        from invocation_form import save_from_values
        names_notice = ""
        if (state.get("completed") and not state.get("cancelled")
                and not dialog_pending.is_expired(state)
                and str(state.get("owner_user_id") or "").strip()
                == str(owner_user_id or "").strip()):
            names_notice = save_from_values(
                callback, state.get("values_collected"), owner_user_id)
        if names_notice:
            result.text = "\n\n".join(
                part for part in (result.text, names_notice) if part)
    except Exception:
        if not gated:
            raise
        log.exception("Consent continuation failed dialog=%s", dialog_id)
        result = CompletionResult(text=_msg(
            "MSG_ORCH_CONTINUATION_FAILED", detail="callback_failed"))
    if gated:
        result.turn_id = result.turn_id or str(state.get("origin_turn_id") or "")
        if not dialog_pending.complete_callback_once(
                sender_id, dialog_id, nonce, _completion_receipt(result),
                owner_user_id=owner_user_id):
            log.error("Consent result outbox commit failed dialog=%s", dialog_id)
        elif callback.get("type") == "resume_lre_rest":
            from lre_answers import close_telegram_question
            close_telegram_question(state)
    return result


def _dispatch_completion(sender_id: str, dialog_id: str,
                                  *, actor: str = "host",
                                  owner_user_id: str,
                                  channel: Optional[str] = None,
                                  host_override: Optional[str] = None):
    """Esegue il callback dichiarativo `on_complete` di un dialogo completato.

    Chiamato:
      - dal Telegram daemon quando l'ultimo step e' stato consumato in
        sequenza dialogue;
      - dal POST /agent/dialog/<id>/submit quando il form HTTP e' stato
        inviato con tutti i campi validi.

    Pre-condizione: il dialogo `<sender_id>/<dialog_id>` deve essere in
    stato `completed=True` (i values sono stati raccolti). Se non lo e',
    ritorna messaggio diagnostico.

    Comportamento per type:
      - `save_credentials_and_resume`:
         1. credentials.store(credentials_domain, {username, password, context})
         2. invoke_verb_unique(resume_call, **resume_args) → ottieni il
            risultato dal verb.
         3. Ritorna la summary per il canale (carta vaglio approvazione,
            esito esecuzione, eccetera).

    Per type non riconosciuti: ritorna messaggio di errore.

    Returns:
      CompletionResult: `.text` = messaggio user-facing (mai vuoto per i
      canali testuali); attachments/turn-meta presenti quando il dispatch
      ri-esegue un turno completo (resume/disambiguazione). I dispatch
      legacy che ritornano str vengono normalizzati qui.
    """
    state = dialog_pending.load_pending(
        sender_id, dialog_id, owner_user_id=owner_user_id)
    if state is None:
        return _msg("MSG_ORCH_DIALOG_NOT_FOUND", dialog_id=dialog_id)
    state_owner = str(state.get("owner_user_id") or "").strip()
    requested_owner = str(owner_user_id or "").strip()
    if (not state_owner or not requested_owner
            or not hmac.compare_digest(state_owner, requested_owner)):
        return _msg("MSG_ORCH_DIALOG_NOT_FOUND", dialog_id=dialog_id)
    if not state.get("completed"):
        return _msg("MSG_ORCH_DIALOG_INCOMPLETE")
    on_complete = state.get("on_complete")
    if not isinstance(on_complete, dict):
        # Niente callback dichiarato: solo conferma generica.
        return _msg("MSG_ORCH_DIALOG_DONE")
    callback_type = on_complete.get("type")
    # A frozen-plan recovery may outlive the form TTL after authority and the
    # durable execution record have been committed.  Its dedicated handler
    # validates that evidence and still rejects a fresh expired approval.
    if (state.get("cancelled")
            or (dialog_pending.is_expired(state)
                and callback_type != "resume_frozen_plan")):
        return _msg("MSG_DIALOG_EXPIRED")
    callback_owner = str(on_complete.get("owner_user_id") or "").strip()
    if (not callback_owner
            or not hmac.compare_digest(state_owner, callback_owner)):
        return _msg("MSG_ORCH_DIALOG_NOT_FOUND", dialog_id=dialog_id)
    if callback_type in {
            "resume_executor_values_tail", "resume_executor_gate_tail"}:
        on_complete = dict(on_complete)
        on_complete["turn_id"] = (on_complete.get("turn_id")
                                  or state.get("origin_turn_id") or "")
    # A callback that runs under the turn that asked keeps that turn in the
    # request it continues, also after a restart emptied the process's own
    # memory of it: what the answer runs is undone with the whole request.
    if on_complete.get("turn_id") and on_complete.get("request_turn_id"):
        import undo
        undo.continue_request(str(on_complete["turn_id"]),
                              str(on_complete["request_turn_id"]))

    values = state.get("values_collected") or {}

    if callback_type == "resume_action_roles":
        return _resume_action_roles(on_complete, values, state, actor=actor, channel=channel)

    if callback_type == "resume_frozen_plan":
        return _process_frozen_plan_resume(
            on_complete, values, state=state, sender_id=sender_id,
            dialog_id=dialog_id, actor=actor, channel=channel,
        )

    if callback_type == "tutor_handoff":
        return _process_tutor_handoff(
            on_complete, values, state=state, sender_id=sender_id,
            dialog_id=dialog_id,
        )

    if callback_type == "save_credentials_and_resume":
        return _process_save_credentials_and_resume(
            on_complete, values, actor=actor,
        )

    if callback_type == "set_credential_mandates_and_resume":
        return _process_set_credential_mandates_and_resume(
            on_complete, values, actor=actor, channel=channel,
        )

    if callback_type == "expand_cap_and_resume":
        return _process_expand_cap_and_resume(
            on_complete, values, actor=actor, channel=channel,
        )

    if callback_type == "resume_executor_with_values":
        return _process_resume_executor_with_values(
            on_complete, values, sender_id=sender_id,
            owner_user_id=owner_user_id,
            origin_turn_id=str(state.get("origin_turn_id") or ""),
            actor=actor, channel=channel,
        )

    if callback_type == "resume_executor_values_tail":
        # A browser form polls its own callback receipt until completion.
        # Keep a further challenge in that receipt instead of ending it early.
        browser_form = bool(host_override) and any(
            (step.get("schema") or {}).get("kind") == "browser_session"
            for step in state.get("dialog") or ())
        return _process_resume_executor_values_tail(
            on_complete, values, actor=actor, channel=channel,
            wait_for_result=browser_form,
        )

    if callback_type == "start_oauth_redirect_flow":
        return _process_start_oauth_redirect_flow(
            on_complete, values, sender_id=sender_id,
            dialog_id=dialog_id, channel=channel, actor=actor,
            owner_user_id=owner_user_id,
            host_override=host_override,
        )

    if callback_type == "resume_planner_with_dialog_values":
        return _process_resume_planner_with_dialog_values(
            on_complete, values, actor=actor, channel=channel,
        )

    if callback_type == "rerun_query_disambiguated":
        return _process_rerun_query_disambiguated(
            on_complete, values, actor=actor, channel=channel)
    if callback_type == "restart_turn_with_chosen_query":
        return _process_restart_turn_with_chosen_query(
            on_complete, values, actor=actor, channel=channel,
        )
    if callback_type == "rerun_query_with_record_kind":
        return _process_rerun_query_with_record_kind(
            on_complete, values, actor=actor, channel=channel)

    if callback_type == "strato3_choice_dispatch":
        return _process_strato3_choice_dispatch(
            on_complete, values, actor=actor, channel=channel,
        )

    if callback_type == "managed_dependency_resume":
        return _process_managed_dependency_resume(
            on_complete, values, actor=actor, channel=channel,
        )

    if callback_type == "gate_dispatch":
        return _process_gate_dispatch(
            on_complete, values, actor=actor, channel=channel,
        )

    if callback_type == "resume_engine_gate":
        return _process_resume_engine_gate(
            on_complete, values, actor=actor, channel=channel,
        )

    if callback_type == "resume_executor_gate_tail":
        return _process_resume_executor_gate_tail(
            on_complete, values, actor=actor, channel=channel,
        )

    if callback_type == "resume_lre_rest":
        return _process_resume_lre_rest(on_complete, values)

    if callback_type == "defer_turn":
        # Fase 7 A.1: consenso al DIFFERIMENTO di un turno su device offline.
        # Sì → accoda (deferred_turns) e chiudi; il re-run parte al primo
        # poll del device (agent_server) e l'esito arriva via user_notices.
        decision = next(iter((values or {}).values()), None) if values else None
        if decision != "approve":
            return _msg("MSG_GATE_NO_ACTION")
        owner_user_id = str(state.get("owner_user_id") or "").strip()
        if not owner_user_id:
            return _msg("MSG_ORCH_DIALOG_NOT_FOUND", dialog_id=dialog_id)
        import deferred_turns as _dt
        rid = _dt.add(
            device_id=on_complete.get("device_id") or "",
            device_name=on_complete.get("device_name") or "?",
            query=on_complete.get("original_query") or "",
            actor=actor or "host", channel=channel or "",
            owner_user_id=owner_user_id,
            conversation_id=on_complete.get("conversation_id") or "")
        log.info("A.1 defer_turn accodato %s per device %s", rid,
                 (on_complete.get("device_name") or "?"))
        return _msg("MSG_DEFER_QUEUED",
                    device=on_complete.get("device_name") or "?",
                    hours=f"{_dt.ttl_s() / 3600:g}")

    # github_analyze / github_send_reply: RITIRATI (flusso watcher legacy →
    # executor write/read/find_issues + comandi schedulati).

    log.warning("on_complete type sconosciuto: %s", callback_type)
    return _msg("MSG_ORCH_CALLBACK_UNKNOWN", callback_type=callback_type)


def _process_tutor_handoff(on_complete: dict, values: dict, *, state: dict,
                           sender_id: str, dialog_id: str):
    """Pass the exact user-authored action clause to the normal engine once."""

    import hashlib
    import hmac

    if values.get("decision") != "execute":
        return _msg("MSG_TUTOR_HANDOFF_CANCELLED")
    literal = str(on_complete.get("literal_query") or "")
    expected_hash = str(on_complete.get("query_hash") or "")
    actual_hash = hashlib.sha256(literal.encode("utf-8")).hexdigest()
    owner_matches = (
        str(state.get("owner_user_id") or "")
        == str(on_complete.get("owner_user_id") or ""))
    conversation_matches = (
        str(state.get("conversation_id") or "")
        == str(on_complete.get("conversation_id") or ""))
    if (not literal or not expected_hash
            or not hmac.compare_digest(actual_hash, expected_hash)
            or not owner_matches or not conversation_matches):
        return _msg("MSG_TUTOR_HANDOFF_INVALID")

    try:
        from tutor.catalog import admitted_catalog_version
        current_catalog = admitted_catalog_version()
    except Exception:
        log.warning("Tutor handoff catalog validation unavailable",
                    exc_info=True)
        return _msg("MSG_TUTOR_HANDOFF_STALE")
    if not hmac.compare_digest(
            str(current_catalog), str(on_complete.get("catalog_version") or "")):
        return _msg("MSG_TUTOR_HANDOFF_STALE")

    # Re-read autonomy at consent time.  The pending may outlive a role
    # change, and callback dispatch occurs outside the ordinary inbound-turn
    # gate on button-driven channels.  Restricted/supervised users retain the
    # normal engine path; read-only users must not gain execution authority
    # merely by accepting a Tutor handoff.
    account_autonomy = ""
    owner_user_id = str(state.get("owner_user_id") or "")
    try:
        import users
        owner = users.get_user(owner_user_id) if owner_user_id else None
        account_autonomy = str(
            (owner or {}).get("autonomy_level") or "").lower()
    except Exception:
        owner = None
    # A deleted/unknown principal has no residual authority.  In particular,
    # an old consent file must never outlive the user record that granted its
    # actor and autonomy scope.
    if owner is None:
        return _msg("MSG_TUTOR_HANDOFF_INVALID")
    if account_autonomy in {"read_only", "readonly"}:
        return _msg("MSG_LEVEL_BLOCKED", level=account_autonomy)
    if str(state.get("channel") or "") == "telegram":
        try:
            import pairing
            import users
            binding = users.get_channel(owner_user_id, "telegram")
            recipient = str((binding or {}).get("recipient_id") or "")
            bound_owner = users.find_user_by_recipient(
                "telegram", sender_id)
            channel_pairing = pairing.get_pairing("telegram", sender_id)
            paired_level = str(
                getattr(channel_pairing, "autonomy_level", "") or "")
            if (not binding or not binding.get("verified_at")
                    or recipient != sender_id
                    or bound_owner is None
                    or str(bound_owner.get("id") or "") != owner_user_id
                    or channel_pairing is None or not paired_level):
                return _msg("MSG_TUTOR_HANDOFF_INVALID")
        except Exception:
            return _msg("MSG_TUTOR_HANDOFF_INVALID")
        if paired_level.lower() in {"read_only", "readonly"}:
            return _msg("MSG_LEVEL_BLOCKED", level=paired_level)

    nonce = str(on_complete.get("nonce") or "")
    claim = dialog_pending.begin_callback_once(
        sender_id, dialog_id, nonce, owner_user_id=owner_user_id)
    if claim.get("status") == "completed":
        return _completion_from_receipt(claim.get("receipt") or {})
    if claim.get("status") != "claimed":
        return _msg("MSG_TUTOR_HANDOFF_REPLAYED")

    try:
        import agent_runtime
        new_log = agent_runtime.run_turn(
            literal,
            actor=str(owner.get("name") or "host"),
            channel=str(state.get("channel") or ""),
            conversation_id=str(state.get("conversation_id") or ""),
            owner_user_id=owner_user_id,
        )
    except Exception as exc:  # the operation stays in the ordinary fail path
        log.exception("Tutor handoff run failed")
        result = CompletionResult(text=_msg(
            "MSG_TUTOR_HANDOFF_FAILED", error=f"{type(exc).__name__}: {exc}",
        ))
        dialog_pending.complete_callback_once(
            sender_id, dialog_id, nonce, _completion_receipt(result),
            owner_user_id=owner_user_id)
        return result
    if new_log is None:
        result = CompletionResult(text=_msg(
            "MSG_TUTOR_HANDOFF_FAILED", error="empty_result",
        ))
        dialog_pending.complete_callback_once(
            sender_id, dialog_id, nonce, _completion_receipt(result),
            owner_user_id=owner_user_id)
        return result
    result = _completion_from_turnlog(new_log)
    if not dialog_pending.complete_callback_once(
            sender_id, dialog_id, nonce, _completion_receipt(result),
            owner_user_id=owner_user_id):
        log.error("Tutor handoff result outbox commit failed dialog=%s",
                  dialog_id)
    return result


def _frozen_plan_principal(state: dict) -> tuple[dict | None, str]:
    """Re-read current account and Telegram authorities at consent time."""
    owner_user_id = str(state.get("owner_user_id") or "")
    try:
        import users
        owner = users.get_user(owner_user_id) if owner_user_id else None
    except Exception:
        return None, "principal_unavailable"
    if owner is None:
        return None, "principal_missing"
    level = str(owner.get("autonomy_level") or "").casefold()
    if level in {"read_only", "readonly"}:
        return None, "principal_read_only"
    if str(state.get("channel") or "") != "telegram":
        return owner, ""
    expected_recipient = str(
        ((state.get("on_complete") or {}).get("conversation_id") or "")
    )
    if not expected_recipient:
        return None, "telegram_origin_missing"
    try:
        import pairing
        binding = users.get_channel(owner_user_id, "telegram")
        recipient = str((binding or {}).get("recipient_id") or "")
        bound_owner = users.find_user_by_recipient("telegram", recipient)
        channel_pairing = pairing.get_pairing("telegram", recipient)
        paired_level = str(
            getattr(channel_pairing, "autonomy_level", "") or ""
        ).casefold()
        if (not binding or not binding.get("verified_at") or not recipient
                or not hmac.compare_digest(recipient, expected_recipient)
                or bound_owner is None
                or str(bound_owner.get("id") or "") != owner_user_id
                or channel_pairing is None or not paired_level):
            return None, "telegram_binding_changed"
        if paired_level in {"read_only", "readonly"}:
            return None, "telegram_read_only"
    except Exception:
        return None, "telegram_binding_unavailable"
    return owner, ""


def _deliver_frozen_receipt(sender_id: str, dialog_id: str, nonce: str, *,
                            owner_user_id: str) -> None:
    """Deliver a committed receipt to the currently verified Telegram chat."""
    claim = dialog_pending.begin_callback_delivery(
        sender_id, dialog_id, nonce, owner_user_id=owner_user_id)
    if claim.get("status") != "claimed":
        return
    ack: dict
    try:
        from channels import OutboundMessage
        from channels.telegram import TelegramChannel
        from durable_workloads.events import resolve_telegram_recipient
        recipient = resolve_telegram_recipient(owner_user_id)
        expected_recipient = str(claim.get("origin_recipient") or "")
        if (not recipient or not expected_recipient
                or not hmac.compare_digest(recipient, expected_recipient)):
            # A frozen result belongs to the chat which created the plan.
            # Rebinding the account must neither disclose the result to the
            # new chat nor make the durable outbox retry it later.
            ack = {"ok": False, "terminal": True,
                   "error": "telegram_origin_changed"}
        else:
            channel = TelegramChannel(state_path=False)
            sent = channel.send(
                recipient=recipient,
                message=OutboundMessage(
                    text=str((claim.get("receipt") or {}).get("text") or "")),
            )
            ack = dict(sent) if isinstance(sent, dict) else {
                "ok": False, "error": "invalid_channel_ack"}
    except Exception as exc:
        log.warning("Frozen-plan Telegram delivery failed dialog=%s: %s",
                    dialog_id, exc)
        # The provider may have accepted the send before the exception.  With
        # no Telegram idempotency key this state is terminally ambiguous;
        # retry only explicit provider acknowledgements with ok=false.
        ack = {"ok": False, "delivery_ambiguous": True,
               "error": f"{type(exc).__name__}: {exc}"}
    dialog_pending.complete_callback_delivery(
        sender_id, dialog_id, nonce, owner_user_id=owner_user_id,
        ack=ack, delivered=ack.get("ok") is True)


def retry_pending_callback_deliveries(*, limit: int = 100) -> dict:
    """Scheduler entry point for the durable frozen-plan Telegram outbox."""
    attempted = 0
    for item in dialog_pending.pending_callback_deliveries(limit=limit):
        attempted += 1
        _deliver_frozen_receipt(
            item["sender_id"], item["dialog_id"], item["nonce"],
            owner_user_id=item["owner_user_id"])
    return {"attempted": attempted}


def retry_pending_frozen_callbacks(*, limit: int = 100) -> dict:
    """Scheduler entry point for incomplete same-token frozen callbacks."""

    attempted = 0
    completed = 0
    for item in dialog_pending.pending_frozen_callbacks(limit=limit):
        attempted += 1
        try:
            result = process_completion_callback(
                item["sender_id"], item["dialog_id"],
                actor=item["actor"], channel=item["channel"],
                owner_user_id=item["owner_user_id"],
            )
            state = dialog_pending.load_pending(
                item["sender_id"], item["dialog_id"],
                owner_user_id=item["owner_user_id"],
            ) or {}
            completed += int(isinstance(state.get("callback_receipt"), dict))
            log.info("Frozen-plan callback recovery dialog=%s result=%s",
                     item["dialog_id"], bool(result.text))
        except Exception:
            # One corrupt item must not stop the bounded scheduler batch.
            log.exception("Frozen-plan callback recovery failed dialog=%s",
                          item["dialog_id"])
    return {"attempted": attempted, "completed": completed}


def _process_frozen_plan_resume(on_complete: dict, values: dict, *,
                                state: dict, sender_id: str,
                                dialog_id: str, actor: str,
                                channel: str | None) -> CompletionResult:
    """Consume one runtime-owned form grant and invoke only its frozen call."""
    owner_user_id = str(state.get("owner_user_id") or "")
    state_actor = str(state.get("actor") or "")
    state_channel = str(state.get("channel") or "")
    if (not state.get("form_only")
            or str(on_complete.get("owner_user_id") or "") != owner_user_id
            or not state_actor or not state_channel
            or (actor and not hmac.compare_digest(str(actor), state_actor))
            or (channel and not hmac.compare_digest(str(channel), state_channel))):
        return CompletionResult(text=_msg("MSG_TUTOR_HANDOFF_REPLAYED"))
    submissions = state.get("submissions") or {}
    if (not isinstance(submissions, dict) or not submissions
            or any(
                (entry.get("source") if isinstance(entry, dict) else entry)
                not in {"http_form_owner", "http_form_capability"}
                for entry in submissions.values()
            )):
        return CompletionResult(text=_msg("MSG_TUTOR_HANDOFF_REPLAYED"))

    nonce = str(on_complete.get("nonce") or "")
    _record_for_recovery = on_complete.get("record")
    try:
        from frozen_plan_consent import recovery_evidence
        _recovery_attested = (
            isinstance(_record_for_recovery, dict)
            and recovery_evidence(
                _record_for_recovery,
                turn_id=str(on_complete.get("turn_id") or "")))
    except Exception:
        _recovery_attested = False
    claim = dialog_pending.begin_callback_once(
        sender_id, dialog_id, nonce, owner_user_id=owner_user_id,
        durable_recovery_attested=_recovery_attested)
    if claim.get("status") == "completed":
        result = _completion_from_receipt(claim.get("receipt") or {})
        if state_channel == "telegram":
            _deliver_frozen_receipt(
                sender_id, dialog_id, nonce, owner_user_id=owner_user_id)
        return result
    if claim.get("status") != "claimed":
        return CompletionResult(text=_msg("MSG_TUTOR_HANDOFF_REPLAYED"))
    recovered_authorized = claim.get("recovered_authorized") is True

    def _commit(result: CompletionResult) -> CompletionResult:
        try:
            committed = dialog_pending.complete_callback_once(
                    sender_id, dialog_id, nonce, _completion_receipt(result),
                    owner_user_id=owner_user_id)
        except Exception:
            committed = False
            log.exception("Frozen-plan outbox commit raised dialog=%s",
                          dialog_id)
        if not committed:
            log.error("Frozen-plan outbox commit failed dialog=%s", dialog_id)
            try:
                dialog_pending.defer_callback_receipt_commit(
                    sender_id, dialog_id, nonce,
                    owner_user_id=owner_user_id)
            except Exception:
                log.exception(
                    "Frozen-plan receipt recovery persistence failed dialog=%s",
                    dialog_id)
            return CompletionResult(text=_msg("MSG_GATE_IN_CORSO"))
        elif state_channel == "telegram":
            _deliver_frozen_receipt(
                sender_id, dialog_id, nonce, owner_user_id=owner_user_id)
        return result

    if values.get("decision") != "apply":
        return _commit(CompletionResult(text=_msg("MSG_ACTION_CANCELLED")))
    record = on_complete.get("record")
    turn_id = str(on_complete.get("turn_id") or "")
    if (not isinstance(record, dict) or not turn_id
            or (not recovered_authorized
                and int(record.get("expires_at") or 0) < int(time.time()))):
        return _commit(CompletionResult(text=_msg("MSG_TUTOR_HANDOFF_STALE")))
    try:
        from frozen_plan_consent import consent_preview_binding
        preview_bound = consent_preview_binding(record)
    except Exception:
        preview_bound = None
    if not preview_bound:
        return _commit(CompletionResult(text=_msg("MSG_TUTOR_HANDOFF_STALE")))
    executor = str(record.get("executor") or "")
    args = record.get("args")
    binding = str(record.get("executor_binding") or "")
    if not executor or not isinstance(args, dict) or not binding:
        return _commit(CompletionResult(text=_msg("MSG_TUTOR_HANDOFF_STALE")))
    if recovered_authorized:
        if not hmac.compare_digest(
                str(claim.get("authorization_binding") or ""), preview_bound):
            return _commit(CompletionResult(
                text=_msg("MSG_TUTOR_HANDOFF_STALE")))
    else:
        owner, reason = _frozen_plan_principal(state)
        if owner is None:
            log.warning("Frozen-plan principal rejected dialog=%s reason=%s",
                        dialog_id, reason)
            return _commit(CompletionResult(
                text=_msg("MSG_TUTOR_HANDOFF_STALE")))
        # Il marker viene scritto solo dopo aver validato integralmente il
        # record e immediatamente prima di avviare il child mutante.
        if not dialog_pending.authorize_callback_recovery(
                sender_id, dialog_id, nonce, preview_bound,
                owner_user_id=owner_user_id):
            return _commit(CompletionResult(
                text=_msg("MSG_TUTOR_HANDOFF_STALE")))
    try:
        result = _esegui_ramo(
            executor, dict(args), actor=state_actor,
            channel=state_channel, owner_user_id=owner_user_id,
            conversation_id=str(state.get("conversation_id") or ""),
            turn_id=turn_id, contesto="frozen_plan",
            expected_executor_binding=binding, frozen_record=record)
    except Exception as exc:  # the durable executor journal owns recovery
        log.exception("Frozen-plan invocation failed dialog=%s", dialog_id)
        dialog_pending.defer_callback_recovery(
            sender_id, dialog_id, nonce, owner_user_id=owner_user_id,
            reason=f"{type(exc).__name__}: {exc}")
        return CompletionResult(text=_msg("MSG_GATE_IN_CORSO"))
    if (isinstance(result, dict)
            and result.get("error_class") in {
                "non_json", "timeout", "remote_timeout",
                "execution_interrupted"}):
        dialog_pending.defer_callback_recovery(
            sender_id, dialog_id, nonce, owner_user_id=owner_user_id,
            reason=str(result.get("error_class") or "interrupted"))
        return CompletionResult(text=_msg("MSG_GATE_IN_CORSO"))
    return _commit(CompletionResult(text=_shape_result_for_chat(result)))


def _process_save_credentials_and_resume(on_complete: dict, values: dict,
                                          *, actor: str = "host") -> str:
    """Salva credenziali cifrate e ri-invoca il verb dichiarato (admin).

    Pattern callback `save_credentials_and_resume`:
      payload = {
        "type": "save_credentials_and_resume",
        "credentials_domain": "cifs_192.0.2.20",
        "credentials_context": {binding, host, share, ...},
        "resume_call": "admin",
        "resume_args": {intent, command_proposed, credentials_domain},
      }
    """
    domain = on_complete.get("credentials_domain") or ""
    ctx = on_complete.get("credentials_context") or {}
    resume_call = on_complete.get("resume_call") or ""
    resume_args = dict(on_complete.get("resume_args") or {})

    username = values.get("username") or values.get("user")
    password = values.get("password") or values.get("pwd")

    if not username or not password:
        return _msg("MSG_ORCH_CREDS_MISSING_USERPASS")

    if not domain:
        return _msg("MSG_ORCH_CREDS_MISSING_DOMAIN")

    # 1) save_credentials
    try:
        import credentials as _cred
        payload = {
            "username": username,
            "password": password,
            "context": dict(ctx),
        }
        _cred.store(domain, payload)
        log.info("orchestration: credentials saved per dominio %s "
                  "(user=%s)", domain, username)
    except (ImportError, OSError, RuntimeError) as ex:
        log.exception("orchestration: credentials.store fallito")
        return _msg("MSG_ORCH_CREDS_SAVE_FAILED", detail=f"{type(ex).__name__}: {ex}")

    # 2) resume_call
    if not resume_call:
        # Nessun resume previsto: solo conferma del save.
        return _msg("MSG_ORCH_CREDS_SAVED", domain=domain)

    try:
        from loader import invoke_verb_unique
        # Caller "agent_runtime" cosi' admin riconosce un'invocazione legittima
        # dal runtime (ADR 0088 AUTHORISED_CALLERS).
        res = invoke_verb_unique(
            resume_call, caller="agent_runtime",
            actor=actor, **resume_args,
        )
    except (PermissionError, KeyError, RuntimeError, TypeError) as ex:
        log.exception("orchestration: resume_call fallito")
        return _msg("MSG_ORCH_CREDS_SAVED_RESUME_FAILED", resume_call=resume_call, detail=f"{type(ex).__name__}: {ex}")

    return _shape_result_for_chat(res)


def _process_set_credential_mandates_and_resume(
        on_complete: dict, values: dict, *, actor: str = "host",
        channel: str | None = None):
    """Apply a secret-free credential policy, then optionally resume a turn."""
    bindings = [str(item) for item in (on_complete.get("bindings") or [])
                if isinstance(item, str) and item]
    profile = str(values.get("credential_mandate") or "")
    if not bindings or not profile:
        return _msg("MSG_ORCH_DIALOG_INCOMPLETE")
    try:
        import credential_mandates
        import credentials
        for binding in bindings:
            payload = credentials.load(binding)
            if not isinstance(payload, dict):
                return _msg("MSG_ORCH_CREDS_MISSING_DOMAIN")
            payload["scopes"] = credential_mandates.apply_profile(
                payload.get("scopes"), profile)
            credentials.store(binding, payload)
    except (OSError, RuntimeError, TypeError, ValueError) as ex:
        log.exception("orchestration: credential mandate update failed")
        return _msg("MSG_ORCH_CREDS_SAVE_FAILED",
                    detail=f"{type(ex).__name__}: {ex}")

    resume_query = str(on_complete.get("resume_query") or "").strip()
    if not resume_query:
        return _msg("MSG_CREDENTIAL_MANDATE_SAVED",
                    binding=", ".join(bindings))
    try:
        import agent_runtime
        new_log = agent_runtime.run_turn(
            resume_query, actor=actor or "host", channel=channel or "",
            conversation_id=str(on_complete.get("conversation_id") or ""),
            owner_user_id=str(on_complete.get("owner_user_id") or ""),
            allow_disambig_synth=False,
        )
    except (ImportError, RuntimeError, TypeError) as ex:
        log.exception("orchestration: credential mandate resume failed")
        return _msg("MSG_ORCH_RELAUNCH_FAILED",
                    detail=f"{type(ex).__name__}: {ex}")
    if new_log is None:
        return _msg("MSG_ORCH_CONTINUATION_EMPTY")
    out = _completion_from_turnlog(new_log)
    if not out.text:
        out.text = _msg("MSG_CREDENTIAL_MANDATE_SAVED",
                        binding=", ".join(bindings))
    return out


def _process_expand_cap_and_resume(on_complete: dict, values: dict,
                                     *, actor: str = "host",
                                     channel: str | None = None) -> str:
    """Allarga il cap di un executor e lo ri-invoca direttamente (no PLANNER).

    Pattern callback `expand_cap_and_resume`:
      payload = {
        "type": "expand_cap_and_resume",
        "executor": "get_processes",
        "cap_field": "top",
        "cap_suggested": 1000,
        "args_suggested": {...},     # args completi gia' patchati col cap nuovo
        "preview_label": "processi", # 'processi', 'foto', 'risultati', ...
      }

    Contratto get_inputs (1 step yes_no): `values["confirm"]` = True/False.
    True → invoke_executor(executor, args_suggested) e formatta summary.
    False → no-op con messaggio neutro.

    Direct invoke senza PLANNER (the design guide §2.11 fase 2 + commento storico
    in http_routes_agent.py: il PLANNER medium interpretava il rewrite
    "(forza X=Y)" come saluto). Coerente con la logica di
    `_apply_cap_pending` HTTP (kind=cap_expand) pre-migrazione.
    """
    confirm = values.get("confirm")
    # Tolerant: yes_no parser ritorna bool; difensivamente, accetta
    # stringhe ("si"/"no") nel caso il caller bypassi parse_step_value.
    # Language forms come from the lexicon, as for `parse_step_value` and
    # `_classify_yes_no`: this was the third copy of the list, and it was
    # missing «okay», which the other two accepted.
    if isinstance(confirm, str):
        from channels.daemon import _dialog_forms
        low = confirm.strip().lower()
        confirm = low in ("true", "1") or low in _dialog_forms("confirm.yes")
    if not confirm:
        return _msg("MSG_CAP_EXPAND_DECLINED")

    executor = on_complete.get("executor") or ""
    args = dict(on_complete.get("args_suggested") or {})
    cap_field = on_complete.get("cap_field") or ""
    cap_suggested = on_complete.get("cap_suggested")
    label = on_complete.get("preview_label") or "risultati"

    if not executor:
        return _msg("MSG_ORCH_CAPEXPAND_MALFORMED")

    res = _esegui_ramo(
        executor, args, actor=actor, channel=channel,
        owner_user_id=str(on_complete.get("owner_user_id") or ""),
        conversation_id=str(on_complete.get("conversation_id") or ""),
        turn_id=str(on_complete.get("turn_id") or ""),
        source_request_id=str(on_complete.get("source_request_id") or ""),
        contesto="expand_cap")
    if res.get("orchestration_error"):
        return str(res.get("error") or "")
    # Ancora in corso: si dice quello e basta. Proseguire produrrebbe
    # «Rilancio con X=Y -> 0 risultati» — una fine dichiarata, con un conteggio,
    # per un lavoro che non e' finito (§2.8). Che poi il testo seguente
    # ammettesse il contrario non lo rimedia: la prima riga sarebbe falsa nel
    # momento in cui viene letta.
    if res.get("pending"):
        return str(res.get("final_message_hint") or "")

    if not isinstance(res, dict) or not res.get("ok"):
        err = (res or {}).get("error", _msg("MSG_ERR_UNKNOWN")) if isinstance(res, dict) else _msg("MSG_ORCH_NO_RESULT")
        return _msg("MSG_CAP_EXPAND_FAILED",
                    field=cap_field, value=cap_suggested, err=err)

    entries = res.get("entries") or []
    n_entries = res.get("n_entries") or len(entries)
    head = _msg("MSG_CAP_EXPAND_RESULT",
                field=cap_field, value=cap_suggested,
                n=n_entries, label=label)

    # Render schema-aware: scegliamo il formatter in base ai campi top-level
    # del result. Tre famiglie distinte:
    #   1. health presente → rendering "stato server" (load + memoria + dischi
    #      + servizi + top processi compatti).
    #   2. discovered_documents non vuoto → rendering "documenti trovati"
    #      (lista doc con anchor_text + ext, poi entries non-doc compatte).
    #   3. fallback: lista entries compatta (basename + score).

    body_blocks: list[str] = []

    health = res.get("health") if isinstance(res.get("health"), dict) else None
    if health:
        body_blocks.append(_fmt_health_block(
            health, host=str(res.get("_ran_on_device") or "")))

    docs = res.get("discovered_documents") or []
    if isinstance(docs, list) and docs:
        body_blocks.append(_fmt_documents_block(docs))

    if entries:
        # Compatta: 1 linea per entry, max 20. Se health era reso, riduci a 8
        # (la sezione health gia' occupa righe).
        cap_preview = 8 if health else 20
        body_blocks.append(_fmt_entries_block(entries, cap_preview))

    if not body_blocks:
        # Output non-list-shaped (es. summary stringa). No raw-leak: shaper unico.
        return head + "\n\n" + _shape_result_for_chat(res)

    return head + "\n\n" + "\n\n".join(body_blocks)


# Quanto si aspetta un ramo prima di rispondere «sta ancora lavorando».
# Sta sotto il tetto dei proxy che possono stare in mezzo (100 s e' il valore
# diffuso): oltre, una risposta non arriverebbe comunque a destinazione.
_ATTESA_MASSIMA_RAMO_S = 25


def _consegna_esito_tardivo(futuro, *, channel: str | None,
                            owner_user_id: str, executor: str,
                            loop=None, conversation_id: str = "", on_miss=None) -> None:
    """Racconta l'esito di un ramo che ha finito dopo il tetto d'attesa.

    Chi ha premuto il bottone ha gia' ricevuto «sta lavorando»: senza questo,
    non saprebbe MAI com'e' finita, e l'unico modo di scoprirlo sarebbe
    chiedere. Un'operazione che produce un effetto sulla macchina e poi tace
    e' peggio di una che fallisce dicendolo.

    Va al PROPRIETARIO, non al collegamento che aveva chiesto: se
    l'operazione e' durata tanto, la pagina potrebbe essere stata chiusa e
    riaperta con un altro token. Nessuna eccezione esce di qui: una consegna
    mancata non deve trasformarsi in un guasto del lavoro, che a quel punto
    e' gia' avvenuto.

    Solo canale HTTP, per ora: e' li' che l'utente vede la chat, ed e' li'
    che si prova per primo cio' che e' delicato. Telegram dopo.
    """
    def _altrimenti():
        if on_miss is not None:
            try:
                on_miss()
            except Exception:
                log.exception("orchestration: recapito alternativo di %s fallito", executor)

    try:
        if channel != "http" or not owner_user_id:
            return
        try:
            res = futuro.result()
        except Exception as exc:  # noqa: BLE001 — l'errore va raccontato, non perso
            res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        import active_sessions as _as
        payload = {"message": _messaggio_da_result(res),
                   "ok": bool(isinstance(res, dict) and res.get("ok")),
                   "executor": executor}
        if isinstance(res, CompletionResult):
            # A resumed turn ending late keeps what an on-time one shows: its
            # files and its turn badge (live turn 597237b3, 3/11/2026: the
            # sheet was written, only the text reached the chat).
            payload.update(turn_id=res.turn_id, total_ms=res.total_ms,
                           target_device=res.target_device,
                           path=list(res.path or []),
                           attachments=list(res.attachments or []),
                           gallery_url=res.gallery_url,
                           n_total_matches=res.n_total_matches,
                           # A late turn that ends with a question keeps its
                           # form: the page layer attests it for the owner.
                           inline_dialog_ids=list(res.inline_dialog_ids or []))
            if res.conversation_id:
                payload["conversation_id"] = res.conversation_id
        # Qui siamo nel filo del lavoro, non in quello che gira l'attesa. Le
        # code su cui poggia lo stream verso la chat appartengono a
        # quest'ultimo e non si toccano da fuori: metterci dentro qualcosa
        # direttamente puo' non svegliare chi ascolta — l'esito resterebbe
        # in coda fino al battito successivo, fino a un minuto dopo — e
        # sotto contesa puo' confondere la coda interna del ciclo. Si chiede
        # al ciclo di farlo lui, che e' il modo che il resto del runtime usa
        # gia' in quattro punti.
        def _pubblica():
            # Quante orecchie ha raggiunto, DETTO. «Affidato al ciclo» non e'
            # una consegna: se in quel momento nessuno ascolta — pagina
            # chiusa, riconnessione in corso, versione vecchia della pagina —
            # l'esito sparisce e chi si era sentito promettere «ti dico com'e'
            # andata» non lo sapra' mai. Zero e' il numero che va visto, ed e'
            # esattamente quello che il 19/8/2026 non si e' potuto vedere.
            scope = {"conversation_id": conversation_id} if conversation_id else {}
            try:
                raggiunte = _as.publish_to_user(owner_user_id, "operation_done", payload, **scope)
            except Exception:
                log.exception("orchestration: consegna dell'esito tardivo fallita")
                raggiunte = 0
            if raggiunte:
                log.info("orchestration: esito tardivo di %s consegnato a %d "
                         "collegamenti", executor, raggiunte)
            elif on_miss is not None:
                if loop is None:
                    _altrimenti()
                else:
                    loop.run_in_executor(None, copy_context().run, _altrimenti)
            else:
                log.warning("orchestration: esito tardivo di %s PERSO: nessuno "
                            "in ascolto", executor)

        if loop is not None:
            try:
                loop.call_soon_threadsafe(_pubblica)
                return
            except RuntimeError:
                # Ciclo gia' chiuso: non c'e' piu' nessuno in ascolto, e
                # provarci direttamente non cambierebbe niente.
                log.info("orchestration: esito tardivo di %s non consegnato "
                         "(ciclo chiuso)", executor)
                _altrimenti()
                return
        _pubblica()
    except Exception:  # noqa: BLE001
        log.exception("orchestration: consegna dell'esito tardivo fallita")
        _altrimenti()


def _entro_il_tetto(lavoro, *, executor: str, channel: str | None,
                    owner_user_id: str):
    """`lavoro()` within the wait cap, or «in corso» and its outcome later.

    The work goes on in its own thread past the cap; its outcome is told to
    the owner when it ends (see `_consegna_esito_tardivo`).
    """
    import concurrent.futures as _cf
    # Il ciclo che sta girando adesso, se c'e': servira' al filo del
    # lavoro per consegnare l'esito senza toccare da fuori cose che non
    # gli appartengono.
    try:
        import asyncio as _asyncio
        ciclo = _asyncio.get_running_loop()
    except RuntimeError:
        ciclo = None

    # Carry the callback's dialog record, progress and audit origin into the
    # worker. The remaining request context stays outside this thread.
    emessi = _callback_dialog_ids.get()
    progress = executor_progress.current()
    from turn_origins import origin_scope, resolve_origin
    origin = resolve_origin(channel=channel)

    def nel_filo():
        token = _callback_dialog_ids.set(emessi)
        try:
            with origin_scope(origin), executor_progress.bind(progress):
                return lavoro()
        finally:
            _callback_dialog_ids.reset(token)

    pool = _cf.ThreadPoolExecutor(max_workers=1)
    try:
        futuro = pool.submit(nel_filo)
        try:
            return futuro.result(timeout=_ATTESA_MASSIMA_RAMO_S)
        except _cf.TimeoutError:
            log.info("orchestration: ramo %s ancora in corso dopo %ss, "
                     "rispondo senza aspettarlo", executor,
                     _ATTESA_MASSIMA_RAMO_S)
            # L'esito arrivera' dopo, e deve arrivare comunque: si
            # consegna da solo quando il lavoro finisce.
            futuro.add_done_callback(
                lambda f: _consegna_esito_tardivo(
                    f, channel=channel, owner_user_id=owner_user_id,
                    executor=executor, loop=ciclo))
            return {"ok": True, "pending": True,
                    "final_message_hint": _msg("MSG_GATE_IN_CORSO")}
    finally:
        # Non si aspetta la chiusura: il filo deve poter finire da solo.
        pool.shutdown(wait=False)


def _esegui_ramo(executor: str, args: dict, *, actor: str,
                 channel: str | None, owner_user_id: str = "",
                 conversation_id: str = "",
                 target_device: str | None = None,
                 turn_id: str = "", source_request_id: str = "",
                 contesto: str = "gate",
                 expected_executor_binding: str = "",
                 frozen_record: dict | None = None,
                 request_text: str | None = None,
                 request_action_grant: str | None = None,
                 role_answer: tuple[dict, dict] | None = None,
                 wait: bool = True) -> dict:
    """Esegue UN executor per conto di un dialogo. Ritorna sempre un result.

    Punto unico. Prima questo blocco — carica il catalogo, cerca l'executor,
    invoca, gestisce le stesse quattro eccezioni — viveva in quattro funzioni
    diverse: una correzione applicata a una sola era una correzione a meta',
    e nessuno se ne accorgeva finche' non capitava proprio sull'altra.

    **L'attesa ha un tetto.** Un ramo approvato puo' durare minuti quando di
    mezzo c'e' una persona: «installa per tutti gli utenti» apre una finestra
    di conferma di Windows e resta li' finche' qualcuno non risponde.
    Bloccare la risposta per tutto quel tempo la fa scadere a un proxy
    intermedio, e chi ha premuto il bottone riceve una pagina d'errore grezza
    invece di un messaggio — mentre l'operazione, dietro, riesce (turno
    a243532766b14676, 19/8/2026: sette minuti, esito «done», utente senza
    alcuna notizia).
    Percio' si aspetta un tempo ragionevole e poi si dice cosa sta
    succedendo. Il lavoro prosegue: gira in un filo suo, l'effetto sulla
    macchina avviene lo stesso e l'esito resta nel registro delle
    invocazioni. Cio' che si perde e' solo la possibilita' di raccontarlo
    subito — ed e' meglio di una pagina d'errore.
    """
    if not executor:
        return {"ok": False, "orchestration_error": True,
                "error": _msg("MSG_ORCH_RESUME_EXEC_MISSING")}
    try:
        from loader import load_catalog
        cat = load_catalog(verify=True, include_synth=True)
        ex = cat.executors.get(executor)
        if ex is None:
            return {"ok": False, "orchestration_error": True, "error": _msg(
                "MSG_ORCH_EXECUTOR_NOT_IN_CATALOG", executor=executor)}
        if expected_executor_binding:
            from frozen_plan_consent import executor_binding
            current_binding = executor_binding(ex)
            if not hmac.compare_digest(
                    current_binding, expected_executor_binding):
                return {"ok": False, "orchestration_error": True,
                        "error": _msg("MSG_TUTOR_HANDOFF_STALE"),
                        "error_class": "stale_contract"}
        if role_answer is not None:
            bound = _bind_role_answer(ex, *role_answer)
            if not bound:
                return {"ok": False, "final_message_hint": _msg("MSG_ACTION_ROLE_MISSING")}
            args, request_action_grant = bound
        import agent_runtime
        from request_action_authority import REQUEST_TEXT, RESUMED_GRANT, bind_request

        context = {"owner_user_id": owner_user_id, "turn_id": turn_id,
                   "channel": channel, "actor": actor, REQUEST_TEXT: request_text or ""}
        if request_action_grant is not None:
            context[RESUMED_GRANT] = request_action_grant

        def _invoca():
            # Use the canonical by-name dispatcher: catalog entries for
            # builtins (delete_tasks, set_tasks, ...) are virtual contracts,
            # not subprocess programs.  Calling invoke_executor directly on
            # one of them yields an empty/non-JSON process instead of invoking
            # its in-process handler.
            with bind_request(context[REQUEST_TEXT], context):
                result = agent_runtime.invoke_tool_by_name(
                    executor, args, catalog=list(cat.executors.values()),
                    actor=actor, channel=channel,
                    target_device=target_device,
                    owner_user_id=owner_user_id,
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    source_request_id=source_request_id)
                if request_action_grant and isinstance(result, dict):
                    from request_action_authority import active_request
                    from request_action_roles import address_source, recipient_line

                    source = address_source(active_request.get().request)
                    if receipt := recipient_line(source, ex, args, result):
                        return {**result, "final_message_hint": receipt}
                return result

        # ContextVar authority must remain in this exact callback context.
        # Running frozen-plan apply in a fresh pool would silently discard the
        # grant; copying it to an unbounded background job would outlive the
        # authenticated form request.  The executor itself owns durable crash
        # recovery and has a bounded signed timeout.
        if contesto == "frozen_plan":
            if not isinstance(frozen_record, dict):
                return {"ok": False, "orchestration_error": True,
                        "error": "missing frozen-plan record"}
            # Construct the exact payload which invoke_executor will send to
            # the child, including runtime-owned values and path resolution,
            # before minting authority.  The subsequent choke-point sees the
            # same bytes and rejects any drift.
            final_args = dict(args)
            final_args["_actor"] = actor or "host"
            final_args["_channel"] = channel or ""
            final_args["_turn_id"] = turn_id
            final_args = agent_runtime.finalize_local_executor_args(
                ex, final_args)
            args.clear()
            args.update(final_args)
            grant_record = dict(frozen_record)
            grant_record["args"] = dict(final_args)
            from frozen_plan_consent import grant
            with grant(grant_record, owner_user_id=owner_user_id,
                       actor=actor, channel=channel or "", turn_id=turn_id):
                result = _attest_dialog_result(executor, _invoca())
                if isinstance(result, dict):
                    from frozen_plan_consent import redact_result
                    return redact_result(ex, result)
                return result

        if not wait:
            # The caller already runs under the cap (a resumed pipeline):
            # what follows needs this result, not a promise of it.
            return _attest_dialog_result(executor, _invoca())
        return _entro_il_tetto(
            lambda: _attest_dialog_result(executor, _invoca()),
            executor=executor, channel=channel, owner_user_id=owner_user_id)
    except (PermissionError, KeyError, RuntimeError, TypeError) as exc:
        log.exception("orchestration: ramo %s fallito (%s)", executor, contesto)
        return {"ok": False, "orchestration_error": True, "error": _msg(
            "MSG_ORCH_RELAUNCH_FAILED", detail=f"{type(exc).__name__}: {exc}")}


def _messaggio_da_result(res) -> str:
    """Il risultato di un ramo, detto a chi ha premuto il bottone.

    Un posto solo: lo stesso esito deve leggersi allo stesso modo che arrivi
    subito o che arrivi dopo, quando il lavoro era troppo lento per stare
    dentro una risposta. Due formattatori diversi vorrebbero dire che la
    stessa cosa si racconta in due modi a seconda di quanto ci ha messo.
    """
    if isinstance(res, dict):
        msg = res.get("final_message_hint") or res.get("summary")
        if msg:
            return str(msg)
        if res.get("ok") is False:
            err = res.get("error") or res.get("error_class") or ""
            return f"✗ {err}" if err else _msg("ERR_GENERIC")
        return _msg("MSG_ACTION_DONE")
    if isinstance(res, CompletionResult):
        return res.text or _msg("MSG_ACTION_DONE")
    return str(res)


def _bind_role_answer(tool, callback, values):
    from request_action_authority import REQUEST_TEXT, proposed_grant
    from request_action_roles import answered_arguments

    # Re-resolve the operation exactly as at question time. The only permitted
    # difference in the second binding is a leaf the owner has just supplied.
    args, text = callback["args"], callback[REQUEST_TEXT]
    original, _ = proposed_grant(tool, args, callback, text, answered=True)
    if not original or original != callback["grant"]:
        return None
    try:
        actual = answered_arguments(args, callback["slots"], values)
    except (KeyError, TypeError, IndexError, ValueError):
        return None
    if not actual:
        return None
    grant, _ = proposed_grant(tool, actual, callback, text, answered=True)
    if not grant:
        return None
    return actual, grant


def _resume_action_roles(callback, values, state, *, actor, channel):
    from approval_request import role_approved
    from request_action_authority import REQUEST_TEXT

    if not role_approved(values):
        return _msg("MSG_GATE_NO_ACTION")
    failed = _msg("MSG_ACTION_ROLE_MISSING")
    if (callback.get("actor") != actor or not callback.get("turn_id")
            or callback["turn_id"] != state.get("origin_turn_id")):
        return failed
    result = _esegui_ramo(
        callback["tool"], callback["args"], actor=actor, channel=channel,
        owner_user_id=callback["owner_user_id"],
        target_device=callback.get("target_device"), turn_id=callback["turn_id"],
        conversation_id=callback.get("conversation_id") or "",
        source_request_id=callback.get("source_request_id") or "",
        request_text=callback[REQUEST_TEXT], role_answer=(callback, values))
    return _messaggio_da_result(result)


def _process_gate_dispatch(on_complete: dict, values: dict,
                           *, actor: str = "host",
                           channel: str | None = None) -> str:
    """Gate di consenso (executor `get_approval`): esegue il branch scelto.

    `values` = {'<var>': '<scelta>'} (es. {'decision': 'approve'}). Se la
    scelta == `approve_value` esegue `on_approve`, altrimenti `on_reject` (se
    dichiarato). Annulla NON arriva qui (dialog cancelled → nessun on_complete).
    Ogni branch = {tool: <executor>, args: <dict>}. Deterministico §7.9: nessun
    LLM, solo dispatch dell'executor indicato dall'autore della gate.
    """
    approve_value = on_complete.get("approve_value", "approve")
    decision = next(iter(values.values()), None) if values else None

    # Un consenso puo' avere piu' di due esiti. «Installo per tutti gli utenti
    # o solo per te?» e' una domanda sola con tre risposte, e farla scegliere
    # a BOTTONI e' piu' sicuro che farla scrivere: una scelta premuta non si
    # puo' fraintendere, una frase si' (Roberto, 17/8/2026).
    #
    # `branches` mappa il valore della scelta al ramo da eseguire. Il vecchio
    # contratto binario resta valido e non cambia comportamento: un gate che
    # dichiara solo `on_approve`/`on_reject` si comporta come prima.
    branches = on_complete.get("branches")
    if isinstance(branches, dict) and decision in branches:
        branch = branches.get(decision)
    else:
        branch = on_complete.get("on_approve") if decision == approve_value \
            else on_complete.get("on_reject")
    if not isinstance(branch, dict):
        # Rifiuto (o scelta non mappata) senza azione dichiarata: onesto, no-op.
        return _msg("MSG_GATE_NO_ACTION")

    from request_action_authority import REQUEST_TEXT, RESUMED_GRANT

    res = _esegui_ramo(
        branch.get("tool") or branch.get("executor") or "",
        dict(branch.get("args") or {}),
        actor=actor, channel=channel,
        target_device=str(on_complete.get("target_device") or "") or None,
        owner_user_id=str(on_complete.get("owner_user_id") or ""),
        conversation_id=str(on_complete.get("conversation_id") or ""),
        turn_id=str(on_complete.get("turn_id") or ""),
        source_request_id=str(on_complete.get("source_request_id") or ""),
        contesto="gate_dispatch", request_text=on_complete.get(REQUEST_TEXT),
        request_action_grant=on_complete.get(RESUMED_GRANT, "") if decision == approve_value else None)
    # Un guasto dell'orchestrazione si racconta com'e', senza la crocetta che
    # segnala «l'operazione richiesta e' fallita»: non e' nemmeno partita.
    if res.get("orchestration_error"):
        return str(res.get("error") or "")

    return _messaggio_da_result(res)


def _process_managed_dependency_resume(
        on_complete: dict, values: dict, *, actor: str = "host",
        channel: str | None = None) -> str:
    """Start one signed package, then retry its consumer exactly once."""

    decision = next(iter(values.values()), None) if values else None
    branches = on_complete.get("branches")
    branch = branches.get(decision) if isinstance(branches, dict) else None
    if decision not in {"once", "until_restart", "always"} or not isinstance(branch, dict):
        return _msg("MSG_GATE_NO_ACTION")
    owner = str(on_complete.get("owner_user_id") or "")
    target = str(on_complete.get("target_device") or "") or None
    started = _esegui_ramo(
        branch.get("tool") or "",
        dict(branch.get("args") or {}),
        actor=actor,
        channel=channel,
        owner_user_id=owner,
        target_device=target,
        conversation_id=str(on_complete.get("conversation_id") or ""),
        turn_id=str(on_complete.get("turn_id") or ""),
        source_request_id=str(on_complete.get("source_request_id") or ""),
        contesto="managed dependency start",
    )
    if not isinstance(started, dict) or not started.get("ok") or started.get("pending"):
        return _shape_result_for_chat(started)

    resume = on_complete.get("resume")
    if not isinstance(resume, dict):
        return _msg("MSG_ORCH_CONTINUATION_FAILED", detail="resume missing")
    time.sleep(_MANAGED_DEPENDENCY_SETTLE_S)
    result = _esegui_ramo(
        str(resume.get("tool") or ""),
        dict(resume.get("args") or {}),
        actor=actor,
        channel=channel,
        owner_user_id=owner,
        target_device=target,
        conversation_id=str(on_complete.get("conversation_id") or ""),
        turn_id=str(on_complete.get("turn_id") or ""),
        source_request_id=str(on_complete.get("source_request_id") or ""),
        contesto="managed dependency retry",
    )
    if isinstance(result, dict) and isinstance(result.get("health"), dict):
        return _fmt_health_block(
            result["health"], host=str(result.get("_ran_on_device") or target or ""))
    return _shape_result_for_chat(result)


def _invoke_gate_branch_result(branch: dict | None, *, actor: str,
                               channel: str | None,
                               owner_user_id: str,
                               conversation_id: str = "",
                               turn_id: str = "",
                               source_request_id: str = "",
                               target_device: str | None = None,
                               wait: bool = True, expected_executor_binding: str = "",
                               request_text: str | None = None,
                               request_action_grant: str | None = None):
    """Esegue un branch dichiarativo e conserva il result strutturato."""
    if not isinstance(branch, dict):
        return {"ok": False, "orchestration_error": True,
                "error": _msg("MSG_GATE_NO_ACTION")}
    binding = {"expected_executor_binding": expected_executor_binding} if expected_executor_binding else {}
    return _esegui_ramo(
        branch.get("tool") or branch.get("executor") or "",
        dict(branch.get("args") or {}),
        actor=actor, channel=channel, owner_user_id=owner_user_id,
        conversation_id=conversation_id,
        turn_id=turn_id, source_request_id=source_request_id,
        target_device=target_device, contesto="executor gate branch", wait=wait,
        request_text=request_text, request_action_grant=request_action_grant, **binding)


def _gate_tail_callback(gate: dict, parent_callback: dict,
                        **overrides) -> dict | None:
    """`gate_dispatch` → `resume_executor_gate_tail` keeping the parent tail.

    Only a gate whose approved branch names an executor can resume a tail.
    """
    from request_action_authority import REQUEST_TEXT

    approve_branch = gate.get("on_approve")
    if not isinstance(approve_branch, dict) or not (
            approve_branch.get("tool") or approve_branch.get("executor")):
        return None
    callback = {
        "type": "resume_executor_gate_tail",
        "gate_approve_value": gate.get("approve_value", "approve"),
        "gate_on_approve": approve_branch,
        "gate_on_reject": gate.get("on_reject"),
        "file_path_query": parent_callback.get("file_path_query"),
    }
    for key in ("tail_steps", "tail_final_message", "original_query",
                "conversation_id", "turn_id", "request_turn_id",
                "source_request_id", "target_device", REQUEST_TEXT):
        callback[key] = parent_callback.get(key) or (
            [] if key == "tail_steps" else "")
    callback.update(overrides)
    return callback


def _carry_executor_tail_to_nested_gate(
        branch_result: dict, parent_callback: dict, *,
        actor: str, channel: str | None) -> bool:
    """Trasferisce una coda residua a un gate emesso dal branch approvato.

    Un executor auto-riprendibile puo' incontrare piu' transizioni protette in
    sequenza. Ogni branch va quindi completato prima di usare il suo risultato
    come seed: se ritorna ancora ``input_required``, il nuovo dialogo eredita la
    stessa coda e il runtime si ferma nuovamente. Il criterio e' interamente
    strutturale (gate_dispatch + dialog_id), senza nomi di dominio/executor.
    """
    dialog_id = branch_result.get("dialog_id")
    if (branch_result.get("decision") != "input_required"
            or not isinstance(dialog_id, str) or not dialog_id):
        return False
    raw_tail = parent_callback.get("tail_steps")
    if not isinstance(raw_tail, list) or not raw_tail:
        return False
    sender = f"{channel}:{actor}" if channel else actor
    state = dialog_pending.load_pending(
        sender, dialog_id,
        owner_user_id=str(parent_callback.get("owner_user_id") or ""))
    if not isinstance(state, dict):
        return False
    nested = state.get("on_complete") or {}
    if not isinstance(nested, dict) or nested.get("type") != "gate_dispatch":
        return False
    callback = _gate_tail_callback(
        nested, parent_callback, owner_user_id=state.get("owner_user_id"))
    if callback is None:
        return False
    state["on_complete"] = callback
    dialog_pending.save_pending(sender, dialog_id, state)
    log.info("orchestration: coda executor trasferita al gate annidato %s "
             "(%d step)", dialog_id, len(raw_tail))
    return True


def _process_resume_executor_gate_tail(on_complete: dict, values: dict, *,
                                       actor: str = "host",
                                       channel: str | None = None):
    """A paused pipeline resumed: its remaining steps need the branch's own
    result, so branch and steps together run under the wait cap (live
    Fineco b1f7bb1a, 2/11/2026: a collection resumed past 25 s handed «in
    corso» to the next step, which then read no session)."""
    if not on_complete.get("tail_steps"):
        return _resume_executor_gate_tail(on_complete, values, actor=actor,
                                          channel=channel)
    branch = on_complete.get("gate_on_approve") or {}
    outcome = _entro_il_tetto(
        lambda: _resume_executor_gate_tail(on_complete, values, actor=actor,
                                           channel=channel, wait=False),
        executor=str(branch.get("tool") or branch.get("executor") or ""),
        channel=channel, owner_user_id=str(on_complete.get("owner_user_id") or ""))
    if isinstance(outcome, dict) and outcome.get("pending"):
        return _messaggio_da_result(outcome)
    return outcome


def _resume_executor_gate_tail(on_complete: dict, values: dict, *,
                               actor: str = "host",
                               channel: str | None = None,
                               wait: bool = True):
    """Riprende una pipeline dopo un gate creato dentro un executor.

    Prima ripresenta al broker il token opaco del branch approvato, poi esegue
    soltanto gli step residui usando quel result come seed. In questo modo la
    risorsa osservata resta quella mostrata all'utente e nessuna azione
    pre-gate viene ripetuta. Se il branch incontra un altro gate, trasferisce la
    coda a quel dialogo e si sospende ancora, per un numero arbitrario di gate.
    """
    from request_action_authority import REQUEST_TEXT, RESUMED_GRANT

    started = time.time()
    authored = str(on_complete.get(REQUEST_TEXT) or "")
    approve = on_complete.get("gate_approve_value", "approve")
    # Every step of the resumed pipeline runs where the paused step belonged.
    device = str(on_complete.get("target_device") or "") or None
    date_resume = on_complete.get("record_date_resume")
    decision = next(iter((values or {}).values()), None) if values else None
    if decision != approve:
        if date_resume:
            return _msg("MSG_RECORD_DATE_DECLINED")
        rejected = _invoke_gate_branch_result(
            on_complete.get("gate_on_reject"), actor=actor, channel=channel,
            owner_user_id=str(on_complete.get("owner_user_id") or ""),
            conversation_id=str(on_complete.get("conversation_id") or ""),
            turn_id=str(on_complete.get("turn_id") or ""),
            source_request_id=str(on_complete.get("source_request_id") or ""),
            target_device=device)
        return _shape_result_for_chat(rejected)

    import uuid
    import undo
    continuation_id = uuid.uuid4().hex[:16]
    # What the approved branch and the tail change belongs to the request
    # that asked: one «undo» reverses it together with what ran before the
    # question. A nested question carries the same request on.
    request_turn_id = undo.continue_request(
        continuation_id, str(on_complete.get("request_turn_id")
                             or on_complete.get("turn_id") or ""))
    binding = {"expected_executor_binding": date_resume["consumer_binding"]} if date_resume else {}
    branch_result = _invoke_gate_branch_result(
        on_complete.get("gate_on_approve"), actor=actor, channel=channel,
        owner_user_id=str(on_complete.get("owner_user_id") or ""),
        conversation_id=str(on_complete.get("conversation_id") or ""),
        turn_id=continuation_id,
        source_request_id=str(on_complete.get("source_request_id") or ""),
        target_device=device, wait=wait, request_text=authored,
        request_action_grant=on_complete.get(RESUMED_GRANT, ""), **binding)

    # The resumed branch, already recorded as step 1 of this continuation.
    seeds = []

    def complete(text, *, run=None, failure=None, expandable_caps=None):
        # The HTTP photo resolver and history both read TurnLog. A result
        # returned only to the dialog iframe has no durable attachment target
        # and loses every observation made after the pause (turn 7e430871).
        # Reuse the normal turn writer, including redaction and outcome rules.
        from agent_runtime import StepLog, TurnLog, _apply_device_tag

        branch = on_complete.get("gate_on_approve") or {}
        branch_observation = (dict(branch_result) if isinstance(
            branch_result, dict) else {"ok": False})
        observed = [StepLog(
            step_num=1,
            chosen_tool=str(branch.get("tool") or branch.get("executor") or ""),
            result=branch_observation,
        )]
        for step in (run.steps if run is not None else ()):
            if any(step is seed for seed in seeds):
                continue
            result = dict(step.result) if isinstance(step.result, dict) else {}
            observed.append(StepLog(
                step_num=len(observed) + 1, chosen_tool=step.tool,
                resolved_args=dict(step.args), result=result,
                exec_ms=step.latency_ms,
                execution_effect=getattr(step, "execution_effect", None),
            ))
        if failure is not None:
            observed.append(StepLog(
                step_num=len(observed) + 1, chosen_tool="final_answer",
                result=failure,
            ))
        last = observed[-1].result or {}
        kind = ("error" if failure is not None else
                getattr(run, "final_kind", "") or
                ("ask" if last.get("decision") in {
                    "needs_inputs", "input_required", "approval_required"}
                 else "error" if last.get("ok") is False else "answer"))
        turn = TurnLog(
            ts_start=started, ts_end=time.time(), turn_id=continuation_id,
            parent_turn_id=str(on_complete.get("turn_id") or ""),
            user_query=str(on_complete.get("original_query") or ""),
            actor=actor or "host", channel=channel or "",
            owner_user_id=str(on_complete.get("owner_user_id") or ""),
            conversation_id=str(on_complete.get("conversation_id") or ""),
            mode="continuation", steps=observed,
            final_kind=kind, final_message=str(text or ""),
            error_class=str(last.get("error_class") or ""),
            expandable_caps=expandable_caps or [],
        )
        _apply_device_tag(turn)
        turn.write()
        return _completion_from_turnlog(turn)

    if not isinstance(branch_result, dict) or not branch_result.get("ok"):
        return complete(_shape_result_for_chat(branch_result))

    if date_resume:
        from engine.record_date_request import CHOICE

        branch_result = {**branch_result, CHOICE: date_resume["choice"]}

    raw_tail = on_complete.get("tail_steps") or []
    if branch_result.get("decision") == "needs_inputs":
        payload = branch_result.get("needs_inputs") or {}
        nested_callback = payload.get("on_complete") or {}
        if (raw_tail and isinstance(nested_callback, dict)
                and nested_callback.get("type") ==
                    "resume_executor_with_values"):
            nested_callback.update({
                "type": "resume_executor_values_tail",
                REQUEST_TEXT: authored,
                "owner_user_id": on_complete.get("owner_user_id"),
                "tail_steps": raw_tail,
                "tail_final_message": (
                    on_complete.get("tail_final_message") or ""),
                "file_path_query": on_complete.get("file_path_query"),
                "original_query": on_complete.get("original_query") or "",
                "conversation_id": on_complete.get("conversation_id") or "",
                "turn_id": continuation_id,
                "request_turn_id": request_turn_id,
                "source_request_id": on_complete.get("source_request_id") or "",
                "target_device": device or "",
            })
            payload["on_complete"] = nested_callback
        elif (raw_tail and isinstance(nested_callback, dict)
                and nested_callback.get("type") == "gate_dispatch"):
            # A second consent requested by the resumed executor inherits the
            # same tail; the runtime still creates and verifies its form.
            carried = _gate_tail_callback(
                nested_callback, on_complete, turn_id=continuation_id,
                request_turn_id=request_turn_id,
                target_device=device or "")
            if carried is not None:
                payload["on_complete"] = carried
        conversation_id = str(on_complete.get("conversation_id") or "")
        sender = f"{channel or 'http'}:{actor or 'host'}"
        if conversation_id:
            sender = f"{sender}:{conversation_id}"
        dialog = orchestrate_needs_inputs(
            branch_result, sender_id=sender,
            actor=actor or "host", channel=channel or "http",
            origin_turn_id=continuation_id,
            owner_user_id=str(on_complete.get("owner_user_id") or ""))
        if not isinstance(dialog, dict) or not dialog.get("ok"):
            return complete(_shape_result_for_chat(dialog),
                            failure=dialog or {"ok": False})
        return complete(dialog.get("final_message_hint")
                        or branch_result.get("final_message_hint")
                        or _msg("MSG_ORCH_DIALOG_DONE"),
                        expandable_caps=dialog.get("expandable_caps"))
    if (branch_result.get("decision") == "input_required"
            and branch_result.get("dialog_id")):
        if not raw_tail:
            return complete(_shape_result_for_chat(branch_result))
        if not _carry_executor_tail_to_nested_gate(
                branch_result, dict(on_complete, turn_id=continuation_id,
                                    request_turn_id=request_turn_id),
                actor=actor, channel=channel):
            return complete(_msg(
                "MSG_ORCH_CONTINUATION_FAILED",
                detail="nested approval gate could not inherit executor tail",
            ), failure={"ok": False, "error_class": "continuation_gate_failed"})
        return complete(_shape_result_for_chat(branch_result))
    if not isinstance(raw_tail, list) or not raw_tail:
        return complete(_shape_result_for_chat(branch_result))
    try:
        from engine.executor import Executor
        from engine.types import Framework, StepRun, StepSpec
        from loader import load_catalog
        import agent_runtime
        cat = load_catalog(verify=True, include_synth=True)
        # Il catalog della coda deve conoscere anche i builtin in-process
        # (describe_entries/classify_entries/...): un tail post-gate li usa come
        # nel loop principale. Riuso l'augmenter universale, cosi' il Validator
        # dell'engine non li scarta come `tool_unknown`.
        catalog = agent_runtime._engine_v2_catalog_with_builtins(
            list(cat.executors.values()))
        steps = [StepSpec(
            tool=str(item.get("tool") or ""),
            args=dict(item.get("args") or {}),
            if_prev_entries_nonempty=bool(item.get("if_prev_entries_nonempty")),
        ) for item in raw_tail if isinstance(item, dict) and item.get("tool")]
        if not steps:
            return complete(_shape_result_for_chat(branch_result))
        framework = Framework(
            steps=steps,
            final_message=str(on_complete.get("tail_final_message") or ""))
        if isinstance(path_query := on_complete.get("file_path_query"), str):
            framework.file_path_query = path_query

        def _invoke(tool_name: str, args: dict) -> dict:
            # Dispatch canonico: builtin-first, poi executor firmato. Stesso
            # percorso del loop principale, cosi' un helper universale nella
            # coda non e' mai un falso `tool_unknown` (§7.3).
            return agent_runtime.invoke_tool_by_name(
                tool_name, args, catalog=catalog, actor=actor, channel=channel,
                owner_user_id=str(on_complete.get("owner_user_id") or ""),
                conversation_id=str(on_complete.get("conversation_id") or ""),
                turn_id=continuation_id,
                source_request_id=str(
                    on_complete.get("source_request_id") or ""),
                target_device=device)

        # The paused executor with its own arguments: the tail reads what it
        # asked for (live Fineco 1e749961, 2/11/2026: a resumed collection
        # left the period filter without its date field).
        approved = on_complete.get("gate_on_approve") or {}
        guard = None
        if date_resume:
            from vaglio import guard_check

            guard = guard_check
            seeds.extend(StepRun(step_idx=pos, args={}, latency_ms=0, **entry)
                         for pos, entry in enumerate(date_resume["prefix"], 1))
        seed = StepRun(
            step_idx=len(seeds) + 1,
            tool=str(approved.get("tool") or approved.get("executor") or ""),
            args=dict(approved.get("args") or {}),
            result=branch_result, ok=True, latency_ms=0, kind="input",
            data_host=date_resume["data_host"] if date_resume else None)
        seeds.append(seed)
        run = Executor(
            invoke_executor=_invoke, seed_steps=seeds, catalog=catalog, vaglio_guard=guard).run(
                framework, query=on_complete.get("original_query") or "",
                progress=executor_progress.current(),
                runtime_ctx={
                    "turn_id": continuation_id,
                    "actor": actor or "host", "channel": channel or "",
                    "owner_user_id": on_complete.get("owner_user_id") or "",
                    "user_query_raw": on_complete.get("original_query") or "",
                    REQUEST_TEXT: authored,
                    "conversation_id": on_complete.get("conversation_id") or "",
                    "source_request_id": (
                        on_complete.get("source_request_id") or ""),
                    "target_device": device or "",
                })
        if run.final_kind == "ask" or getattr(run, "gate_dialog_id", ""):
            from engine.dispatch import _inject_gate_resume_if_paused
            _inject_gate_resume_if_paused(
                run, on_complete.get("original_query") or "",
                {"turn_id": continuation_id,
                 "actor": actor or "host", "channel": channel or "",
                 "owner_user_id": on_complete.get("owner_user_id") or "",
                 "user_query_raw": on_complete.get("original_query") or "",
                 REQUEST_TEXT: authored,
                 "conversation_id": on_complete.get("conversation_id") or "",
                 "source_request_id": (
                     on_complete.get("source_request_id") or ""),
                 "target_device": device or ""},
                framework=framework, catalog=catalog)

        text = run.final_text
        last_result = (run.steps[-1].result
                       if run.steps and isinstance(run.steps[-1].result, dict)
                       else {})
        if last_result.get("decision") == "needs_inputs":
            sender = f"{channel or 'http'}:{actor or 'host'}"
            if on_complete.get("conversation_id"):
                sender += f":{on_complete['conversation_id']}"
            dialog = orchestrate_needs_inputs(
                last_result, sender_id=sender, actor=actor or "host",
                channel=channel or "http", origin_turn_id=continuation_id,
                owner_user_id=str(on_complete.get("owner_user_id") or ""))
            if not isinstance(dialog, dict) or not dialog.get("ok"):
                return complete(_shape_result_for_chat(dialog), run=run,
                                failure=dialog or {"ok": False})
            return complete(dialog.get("final_message_hint")
                            or _msg("MSG_ORCH_DIALOG_DONE"), run=run,
                            expandable_caps=dialog.get("expandable_caps"))
        # La presentazione dichiarata dall'executor e' piu' informativa del
        # bullet generico di una entry tecnica sites (solo session_id/stato).
        if last_result.get("final_message_hint") and not (date_resume and text):
            text = last_result["final_message_hint"]
        elif not text and run.steps:
            text = _shape_result_for_chat(last_result)
        return complete(text or _msg("MSG_ORCH_CONTINUATION_DONE"), run=run)
    except (ImportError, KeyError, RuntimeError, TypeError, ValueError) as ex:
        log.exception("orchestration: resume executor gate tail fallito")
        return complete(_msg("MSG_ORCH_CONTINUATION_FAILED",
                             detail=f"{type(ex).__name__}: {ex}"),
                        failure={"ok": False,
                                 "error_class": "continuation_failed",
                                 "error_type": type(ex).__name__})


def _process_resume_lre_rest(on_complete: dict, values: dict):
    """The consent asked after a long job: on a yes the steps after the
    question run on the result the job produced, with what the earlier steps
    observed; on a no nothing else happens (``lre_answers``)."""
    try:
        import lre_answers
        turn, delivered = lre_answers.resume_after_consent(on_complete, values)
    except (ImportError, LookupError, RuntimeError, TypeError, ValueError) as ex:
        log.exception("orchestration: resume_lre_rest fallito")
        return _msg("MSG_ORCH_CONTINUATION_FAILED",
                    detail=f"{type(ex).__name__}: {ex}")
    if turn is None:
        return _msg("MSG_GATE_NO_ACTION")
    if delivered:
        return CompletionResult(turn_id=turn.turn_id, conversation_id=turn.conversation_id)
    out = _completion_from_turnlog(turn)
    if not out.text:
        out.text = _msg("MSG_ORCH_CONTINUATION_DONE")
    return out


def _process_resume_engine_gate(on_complete: dict, values: dict, *,
                                actor: str = "host",
                                channel: str | None = None) -> str:
    """gate-resume engine (20/6/2026): un gate get_approval ha messo in PAUSA
    una pipeline compound (find → get_approval → send → write). All'APPROVAZIONE
    riesegue il turno con `pre_approved_gate=True`: il gate auto-passa e gli step
    a valle (send/write) girano con lo stato corrente dello store (re-query
    idempotente; i pre-gate sono read-only per convenzione). Al RIFIUTO: stop
    onesto (§2.8), nessuna azione a valle.

    Universale §7.9: nessun LLM nella decisione; `pre_approved_gate` rende il
    gate trasparente, la ricomposizione resta deterministica (v3, seed fisso).
    """
    approve = on_complete.get("gate_approve_value", "approve")
    decision = next(iter((values or {}).values()), None) if values else None
    if decision != approve:
        # Rifiuto (o scelta non mappata): niente pubblicazione. Onesto, no-op.
        return _msg("MSG_GATE_NO_ACTION")
    query = on_complete.get("original_query") or ""
    conversation_id = on_complete.get("conversation_id") or ""
    if not query:
        return _msg("MSG_ORCH_RESUME_PLANNER_NO_QUERY")
    try:
        import agent_runtime
        from request_action_authority import REQUEST_TEXT, RESUMED_GRANT

        new_log = agent_runtime.run_turn(
            query,
            actor=actor or "host",
            channel=channel or "",
            conversation_id=conversation_id,
            owner_user_id=str(on_complete.get("owner_user_id") or ""),
            source_request_id=str(
                on_complete.get("source_request_id") or ""),
            pre_approved_gate=True,
            request_turn_id=str(on_complete.get("request_turn_id") or ""),
            _request_action_text=str(on_complete.get(REQUEST_TEXT) or ""),
            _request_action_grant=str(on_complete.get(RESUMED_GRANT) or ""),
        )
    except (RuntimeError, TypeError, ImportError) as ex:
        log.exception("orchestration: resume_engine_gate fallito")
        return _msg("MSG_ORCH_CONTINUATION_FAILED",
                    detail=f"{type(ex).__name__}: {ex}")
    if new_log is None:
        return _msg("MSG_ORCH_CONTINUATION_EMPTY")
    # CompletionResult PIENO (6/7, Roberto: «si perdono le info sul turno»):
    # il resume post-approvazione e' un TURNO INTERO — turn_id/tempo/device/
    # breadcrumb devono arrivare alla chat come per ogni turno (stessa via
    # del resume full-turn foto, bug zip-line 5/7).
    out = _completion_from_turnlog(new_log)
    if not out.text:
        out.text = _msg("MSG_ORCH_CONTINUATION_DONE")
    return out


def _process_resume_executor_with_values(on_complete: dict, values: dict,
                                          *, sender_id: str,
                                          owner_user_id: str,
                                          origin_turn_id: str = "",
                                          actor: str = "host",
                                          channel: str | None = None) -> str:
    """Ri-invoca un executor con args originali patchati con i values raccolti.

    Pattern callback `resume_executor_with_values` (PR2 persons registry,
    ADR 0090): usato per disambiguazione face/name multi-candidate.

      payload = {
        "type": "resume_executor_with_values",
        "executor": "set_persons",
        "args_base": {...},     # args originali della prima invocazione
        "merge_into": "face_choices",   # opzionale: chiave dict in cui i
                                        # values vanno annidati. Se omesso,
                                        # values e' fuso a top-level di args.
      }

    Il merge e' deterministico (§7.9): values del dialogo override
    args_base (lo scopo della disambiguation e' aggiungere campi).
    """
    executor = on_complete.get("executor") or ""
    if not executor:
        return _msg("MSG_ORCH_RESUME_EXEC_MISSING")

    args_base = _apply_dialog_values(on_complete, values)
    from request_action_authority import REQUEST_TEXT

    res = _esegui_ramo(
        executor, args_base, actor=actor, channel=channel,
        target_device=str(on_complete.get("target_device") or "") or None,
        owner_user_id=str(on_complete.get("owner_user_id") or ""),
        conversation_id=str(on_complete.get("conversation_id") or ""),
        turn_id=str(on_complete.get("turn_id") or ""),
        source_request_id=str(on_complete.get("source_request_id") or ""),
        contesto="resume_executor_with_values", request_text=on_complete.get(REQUEST_TEXT))
    if res.get("orchestration_error"):
        return str(res.get("error") or "")
    # In corso non e' riuscito: cio' che segue memorizza i valori del dialogo
    # come default per le volte successive, e memorizzarli da un'operazione
    # che potrebbe ancora fallire vorrebbe dire imparare da un esito che non
    # c'e' stato.
    if res.get("pending"):
        return str(res.get("final_message_hint") or "")

    # Un executor può richiedere un secondo modulo dopo il primo invio
    # (per esempio la scelta del mandato di una credenziale). Il testo del
    # risultato, da solo, non crea il dialogo: conservarne proprietario,
    # mittente e turno evita che la ripresa si perda o cambi autorità.
    if res.get("decision") == "needs_inputs":
        return _shape_result_for_chat(orchestrate_needs_inputs(
            res, sender_id=sender_id, actor=actor,
            owner_user_id=owner_user_id, channel=channel,
            origin_turn_id=origin_turn_id,
        ))

    # Cattura scope-arg dal form: il valore confermato/inserito diventa default
    # per il giro dopo (§7.9). Resume bypassa Executor.run → cattura esplicita qui.
    if isinstance(res, dict) and res.get("ok"):
        try:
            from args_resolver import remember_scope_args
            remember_scope_args(
                executor, args_base,
                actor=args_base.get("_actor") or actor or "host")
        except Exception:
            pass

    return _shape_result_for_chat(res)


def _apply_dialog_values(on_complete: dict, values: dict | None) -> dict:
    """`args_base` completed with the dialog values.

    `list_args` rebuilds an array argument in its original order: literal
    slots stay, `{"var": name}` slots take the collected value.  Remaining
    values merge as before (nested under `merge_into`, or top level).
    """
    args = dict(on_complete.get("args_base") or {})
    remaining = dict(values or {})
    # Steps the runtime added for itself (e.g. the names of a credential).
    for name in (on_complete.get("runtime_vars") or ()):
        remaining.pop(name, None)
    list_args = on_complete.get("list_args")
    for name, slots in (list_args.items() if isinstance(list_args, dict) else ()):
        args[name] = [
            remaining.pop(slot["var"], None)
            if isinstance(slot, dict) and "var" in slot else slot
            for slot in (slots if isinstance(slots, list) else ())
        ]
    merge_into = on_complete.get("merge_into")
    if merge_into:
        nested = dict(args.get(merge_into) or {})
        nested.update(remaining)
        args[merge_into] = nested
    else:
        args.update(remaining)
    return args


def _process_resume_executor_values_tail(on_complete: dict, values: dict, *,
                                         actor: str = "host",
                                         channel: str | None = None,
                                         wait_for_result: bool = False):
    """Rilancia un executor con input raccolti e continua la coda stateful.

    Riusa lo stesso motore delle approvazioni executor: cambia soltanto il modo
    in cui viene costruito il branch iniziale (merge dei valori del dialogo).
    I valori restano in memoria e non entrano nella query del planner.
    """
    executor = str(on_complete.get("executor") or "")
    if not executor:
        return _msg("MSG_ORCH_RESUME_EXEC_MISSING")
    args = _apply_dialog_values(on_complete, values)
    from request_action_authority import REQUEST_TEXT

    callback = {
        "owner_user_id": on_complete.get("owner_user_id"),
        "target_device": on_complete.get("target_device") or "",
        "gate_approve_value": "approve",
        "gate_on_approve": {"tool": executor, "args": args},
        "gate_on_reject": None,
        "tail_steps": list(on_complete.get("tail_steps") or ()),
        "tail_final_message": on_complete.get("tail_final_message") or "",
        "file_path_query": on_complete.get("file_path_query"),
        "original_query": on_complete.get("original_query") or "",
        "conversation_id": on_complete.get("conversation_id") or "",
        "turn_id": on_complete.get("turn_id") or "",
        "request_turn_id": on_complete.get("request_turn_id") or "",
        "source_request_id": on_complete.get("source_request_id") or "",
        REQUEST_TEXT: on_complete.get(REQUEST_TEXT) or "",
    }
    if wait_for_result:
        return _resume_executor_gate_tail(
            callback, {"decision": "approve"}, actor=actor, channel=channel, wait=False)
    return _process_resume_executor_gate_tail(
        callback, {"decision": "approve"},
        actor=actor, channel=channel)


def _process_strato3_choice_dispatch(
    on_complete: dict, values: dict, *,
    actor: str = "host", channel: str | None = None,
) -> str:
    """Dispatcher strato 3 (task #30, 24/5/2026): la scelta utente fra 4
    azioni viene mappata in una nuova query e si rilancia il turno.

    `values["chosen_action"]` e' normalmente uno dei cinque identificatori
    semantici stabili. Indici e vecchie label IT/EN restano accettati soltanto
    per completare dialoghi persistiti prima della migrazione i18n.
    """
    raw = (values or {}).get("chosen_action") or ""
    original_query = on_complete.get("original_query") or ""
    lang = on_complete.get("lang") or "it"
    conversation_id = on_complete.get("conversation_id") or ""
    # Normalizza scelta. Accetta:
    #  - 1-indexed integer "1".."5" (user-facing label)
    #  - 0-indexed integer "0".."4" (programmatic)
    #  - identificatore ("retry"/"synth"/"frontier"/"reformulate"/"abandon")
    #  - vecchia label IT/EN, per dialoghi gia' persistiti
    txt = str(raw).strip().lower().rstrip(".")
    # Map ordinato: index 0-based corrisponde a action_key
    ACTIONS_ORDER = ["retry", "synth", "frontier", "reformulate", "abandon"]
    PREFIX_MAP = {
        "retry": "retry", "ritent": "retry",
        "synth": "synth", "sintetiz": "synth",
        "frontier": "frontier",
        "reformul": "reformulate", "riformul": "reformulate",
        "abandon": "abandon", "abbandon": "abandon",
    }
    action_key = "abandon"
    # Try numeric (1-indexed primary, 0-indexed fallback)
    if txt.isdigit():
        n = int(txt)
        if 1 <= n <= len(ACTIONS_ORDER):
            action_key = ACTIONS_ORDER[n - 1]  # user-facing 1-indexed
        elif 0 <= n < len(ACTIONS_ORDER):
            action_key = ACTIONS_ORDER[n]
    elif txt in ACTIONS_ORDER:
        action_key = txt
    else:
        # Compatibilita' con label persistite dal formato precedente.
        for prefix, key in PREFIX_MAP.items():
            if txt.startswith(prefix):
                action_key = key
                break

    if action_key == "abandon":
        return _msg("MSG_ORCH_STOPPING")
    if action_key == "reformulate":
        return _msg("MSG_ORCH_REFORMULATE_NEXT")
    if action_key == "retry":
        # Ritenta query originale bypassando anti_skill demote del
        # turn_feedback. Universal §7.9: se il motore o lo stato sono
        # cambiati (training, manifest update, ecc.), la pipeline che
        # prima falliva può ora funzionare. Bypass viene segnalato via
        # env temporanea + flag su run_turn.
        try:
            import agent_runtime
            new_log = agent_runtime.run_turn(
                original_query,
                actor=actor or "host",
                channel=channel or "",
                conversation_id=conversation_id,
                owner_user_id=str(on_complete.get("owner_user_id") or ""),
                allow_disambig_synth=False,
                bypass_rejected_pipelines=True,
            )
            final = getattr(new_log, "final_message", "") or ""
            # Se ritenta SUCCESS (no error, no escalation), reset anti_skill
            # per questa query (compensa il demote precedente).
            try:
                if new_log and getattr(new_log, "final_kind", "") == "answer":
                    from turn_feedback import reset_rejected_for_query
                    reset_rejected_for_query(original_query)
            except Exception as _ex:
                log.warning("reset_rejected_for_query failed: %s", _ex)
            return final
        except (RuntimeError, TypeError, ImportError) as ex:
            log.exception("strato3 retry failed")
            return _msg("MSG_ORCH_RETRY_FAILED", detail=f"{type(ex).__name__}: {ex}")
    if action_key == "synth":
        new_query = _msg(
            "PROMPT_STRATO3_SYNTH_QUERY", query=original_query)
    elif action_key == "frontier":
        new_query = _msg(
            "PROMPT_STRATO3_FRONTIER_QUERY", query=original_query)
    else:
        return _msg("MSG_ORCH_CHOICE_UNKNOWN")
    try:
        import agent_runtime
        new_log = agent_runtime.run_turn(
            new_query,
            actor=actor or "host",
            channel=channel or "",
            conversation_id=conversation_id,
            owner_user_id=str(on_complete.get("owner_user_id") or ""),
            allow_disambig_synth=False,
        )
    except (RuntimeError, TypeError, ImportError) as ex:
        log.exception("strato3 dispatch failed")
        return _msg("MSG_ORCH_CONTINUATION_FAILED", detail=f"{type(ex).__name__}: {ex}")
    return getattr(new_log, "final_message", "") or ""


def _process_restart_turn_with_chosen_query(
    on_complete: dict, values: dict, *,
    actor: str = "host", channel: str | None = None,
) -> str:
    """Riprende un turno disambiguato: la scelta dell'utente diventa
    direttamente la nuova `user_query` (Test 6 fix sistemico, 16/5/2026).

    Pattern callback `restart_turn_with_chosen_query`:
      payload = {
        "type": "restart_turn_with_chosen_query",
        "original_query": str,        # query originale (per audit/log)
        "options": list[str],         # le opzioni proposte (audit)
        "conversation_id": str,       # opzionale
      }

    `values["chosen_query"]` viene riusato come nuova user_query del
    turno successivo. PLANNER vede una query gia' disambiguata e procede
    senza ambiguita'. Niente scratchpad (la disambiguazione cambia
    interpretazione, non e' un resume di pipeline).

    Determinismo §7.9, language-agnostic.
    """
    chosen = (values or {}).get("chosen_query") or ""
    if not isinstance(chosen, str) or not chosen.strip():
        return (_msg("MSG_ORCH_DISAMB_EMPTY_CHOICE"))
    conversation_id = on_complete.get("conversation_id") or ""
    try:
        import agent_runtime
        # Anti-loop: il PLANNER al restart NON deve ri-disambiguare la
        # query gia' disambiguata dall'utente (anche se semanticamente
        # potrebbe sembrare ancora ambigua per il PLANNER). Pattern
        # §7.3 generale: passare allow_disambig_synth=False sul restart.
        new_log = agent_runtime.run_turn(
            chosen.strip(),
            actor=actor or "host",
            channel=channel or "",
            conversation_id=conversation_id,
            owner_user_id=str(on_complete.get("owner_user_id") or ""),
            allow_disambig_synth=False,
        )
    except (RuntimeError, TypeError, ImportError) as ex:
        log.exception("orchestration: restart_turn_with_chosen_query fallito")
        return _msg("MSG_ORCH_CONTINUATION_FAILED", detail=f"{type(ex).__name__}: {ex}")
    if new_log is None:
        return _msg("MSG_ORCH_CONTINUATION_EMPTY")
    # Bug zip-line (5/7): il resume È un turno completo — porta su
    # attachments/gallery e meta, non solo il testo.
    return _completion_from_turnlog(new_log)


def _process_rerun_query_with_record_kind(
    on_complete: dict, values: dict, *,
    actor: str = "host", channel: str | None = None,
) -> str:
    """The request named no kind of items to collect from a site: the
    answer is added to it in one localized sentence and the request is
    planned again (see engine.dispatch._record_kind_form)."""
    query = (on_complete or {}).get("query") or ""
    kind = " ".join(str((values or {}).get("record_kind") or "").split())[:200]
    if not isinstance(query, str) or not query.strip() or not kind:
        return _msg("MSG_ORCH_DISAMB_EMPTY_CHOICE")
    try:
        import agent_runtime
        new_log = agent_runtime.run_turn(
            _msg("MSG_RECORD_KIND_REQUEST", query=query.strip().rstrip("."), kind=kind),
            actor=actor or "host", channel=channel or "",
            conversation_id=on_complete.get("conversation_id") or "",
            owner_user_id=str(on_complete.get("owner_user_id") or ""))
    except (RuntimeError, TypeError, ImportError) as ex:
        log.exception("orchestration: rerun_query_with_record_kind fallito")
        return _msg("MSG_ORCH_CONTINUATION_FAILED",
                    detail=f"{type(ex).__name__}: {ex}")
    if new_log is None:
        return _msg("MSG_ORCH_CONTINUATION_EMPTY")
    return _completion_from_turnlog(new_log)


def _process_rerun_query_disambiguated(
    on_complete: dict, values: dict, *,
    actor: str = "host", channel: str | None = None,
) -> str:
    """Riprende dopo la scelta nel form di DISAMBIGUAZIONE ROUTING (§2.11): la
    query ORIGINALE viene ri-eseguita con l'OGGETTO fissato (forced_object), cosi'
    il routing punta deterministicamente all'oggetto scelto, senza ri-chiedere.

    Pattern callback `rerun_query_disambiguated`:
      payload = {"type": "rerun_query_disambiguated", "query": str,
                 "conversation_id": str?}
    `values["object"]` = l'oggetto scelto (value dell'opzione choice).

    §2.11 errore-runtime→form (25/6): se on_complete porta `inject_arg`, la scelta
    NON è un oggetto-routing ma un ARG concreto (es. base_path) che l'executor
    aveva chiesto. Si ri-esegue iniettando `forced_args={inject_arg: scelta}` —
    generale per qualsiasi arg, no hardcoding del caso path."""
    query = (on_complete or {}).get("query") or ""
    inject_arg = (on_complete or {}).get("inject_arg")
    conversation_id = on_complete.get("conversation_id") or ""
    if inject_arg:
        chosen = (values or {}).get(inject_arg) or (values or {}).get("choice") or ""
        if not isinstance(query, str) or not query.strip() or not chosen:
            return _msg("MSG_ORCH_DISAMB_EMPTY_CHOICE")
        try:
            import agent_runtime
            new_log = agent_runtime.run_turn(
                query.strip(), actor=actor or "host", channel=channel or "",
                conversation_id=conversation_id,
                owner_user_id=str(on_complete.get("owner_user_id") or ""),
                forced_args={inject_arg: str(chosen)})
        except (RuntimeError, TypeError, ImportError) as ex:
            log.exception("orchestration: rerun inject_arg fallito")
            return _msg("MSG_ORCH_CONTINUATION_FAILED",
                        detail=f"{type(ex).__name__}: {ex}")
        if new_log is None:
            return _msg("MSG_ORCH_CONTINUATION_EMPTY")
        return _completion_from_turnlog(new_log)
    chosen_obj = (values or {}).get("object") or ""
    if not isinstance(query, str) or not query.strip() or not chosen_obj:
        return _msg("MSG_ORCH_DISAMB_EMPTY_CHOICE")
    try:
        import agent_runtime
        new_log = agent_runtime.run_turn(
            query.strip(), actor=actor or "host", channel=channel or "",
            conversation_id=conversation_id,
            owner_user_id=str(on_complete.get("owner_user_id") or ""),
            forced_object=str(chosen_obj))
    except (RuntimeError, TypeError, ImportError) as ex:
        log.exception("orchestration: rerun_query_disambiguated fallito")
        return _msg("MSG_ORCH_CONTINUATION_FAILED",
                    detail=f"{type(ex).__name__}: {ex}")
    if new_log is None:
        return _msg("MSG_ORCH_CONTINUATION_EMPTY")
    return _completion_from_turnlog(new_log)


def _process_resume_planner_with_dialog_values(
    on_complete: dict, values: dict, *,
    actor: str = "host", channel: str | None = None,
) -> str:
    """Riprende un turno PLANNER multi-pipeline dopo che get_inputs ha
    raccolto le scelte dell'utente (bug residuo 12/5/2026 pipeline
    propose+notify ferma al "Dialogo completato").

    Pattern callback `resume_planner_with_dialog_values`:
      payload = {
        "type": "resume_planner_with_dialog_values",
        "original_query": str,           # query utente del turno originale
        "prior_steps": [                  # scratchpad pre-dialog snapshot
          {"step": 1, "tool": "find_events_empty",
           "args": {...}, "observation": {...}},
          ...
        ],
        "dialog_step_num": int,           # step in cui get_inputs e' stato emesso
        "dialog_var_name": str,           # var raccolta nel dialog (opzionale)
        "conversation_id": str,           # opzionale, fallback ""
      }

    Comportamento:
      1. Ricostruisce lo scratchpad: prior_steps + 1 step extra "get_inputs"
         (decision="completed" + values raccolti) cosi' il PLANNER al primo
         loop iter vede il dialogo completato + le scelte utente.
      2. Re-invoca `agent_runtime.run_turn(..., resume_with_scratchpad=...)`.
      3. Il PLANNER al secondo turno prosegue dal punto in cui era (es. emette
         send_messages con i valori scelti).

    Determinismo §7.9: nessun LLM nella ricostruzione; il PLANNER decide
    autonomamente i prossimi step vedendo scratchpad + values.

    Returns:
      str: final_message del nuovo turno (continuation completata) oppure
      messaggio diagnostico se ricostruzione fallita.
    """
    original_query = on_complete.get("original_query") or ""
    prior_steps = list(on_complete.get("prior_steps") or [])
    dialog_step_num = (on_complete.get("dialog_step_num")
                        or (len(prior_steps) + 1))
    dialog_var = on_complete.get("dialog_var_name") or "values"
    conversation_id = on_complete.get("conversation_id") or ""
    # Tool che ha emesso la pausa: get_inputs (default) o get_approval
    # (gate-resume, 20/6/2026). Generalizza il match nello scratchpad sotto.
    _dialog_tool = on_complete.get("dialog_tool") or "get_inputs"

    # Gate di consenso (get_approval): se il resume e' un GATE, riprendi il
    # piano SOLO all'approvazione; il rifiuto e' uno stop onesto (§2.8), senza
    # eseguire le azioni a valle (niente pubblicazione). gate_approve_value
    # assente = path get_inputs normale (sempre resume, nessun gate).
    _gate_approve = on_complete.get("gate_approve_value")
    if _gate_approve is not None:
        _decision = next(iter((values or {}).values()), None) if values else None
        if _decision != _gate_approve:
            return _msg("MSG_GATE_NO_ACTION")

    if not original_query:
        return _msg("MSG_ORCH_RESUME_PLANNER_NO_QUERY")

    # Costruisci uno step "get_inputs" completed e PROIETTALO nello scratchpad.
    # Caso normale: lo snapshot del turno originale gia' contiene lo step
    # get_inputs(decision="input_required") (cf. agent_runtime ~r.4881 — lo
    # snapshot e' preso DOPO che get_inputs ha emesso il dialogo). Se appendessimo
    # un secondo step con stesso step_num+tool, il PLANNER continuation vedrebbe
    # due step identici e auto_final_on_duplicate scatterebbe sul tentativo
    # successivo (bug live turn ef7e19cc6c8e435f, 14/5/2026). Sostituiamo
    # l'observation dell'ultimo get_inputs presente; fallback: append solo se
    # non esiste alcun get_inputs (snapshot pre-dialog).
    dialog_obs = {
        "ok": True,
        "decision": "completed",
        "values": dict(values or {}),
        "_resumed": True,
        "_dialog_var": dialog_var,
    }
    _replaced = False
    for entry in reversed(prior_steps):
        if isinstance(entry, dict) and entry.get("tool") == _dialog_tool:
            entry["observation"] = dialog_obs
            _replaced = True
            break
    if not _replaced:
        prior_steps.append({
            "step": int(dialog_step_num),
            "tool": _dialog_tool,
            "args": {"dialog": "<elided>"},
            "observation": dialog_obs,
        })

    # Continuazione → ENGINE v3 (ADR 0177 M1, «semina di turno»). Lo shortcut
    # deterministico `_orchestrate_implicit_actions` (ADR 0129) è stato RITIRATO:
    # copriva solo `(create, events)` (tabella `_ACTION_TEMPLATES`) e cadeva nel
    # PLANNER legacy per ogni altra azione. L'engine ora gestisce il caso
    # GENERALE — gli `prior_steps` (produttori già eseguiti) diventano seed
    # kind="done": il proposer (consapevole via «FATTO FINORA») pianifica solo il
    # resto, la guardia dedup salta le ri-emissioni. e2e: create_events + notify
    # compound (il caso ADR 0129) e send_messages (che lo shortcut NON copriva).
    # run_turn always routes resume_with_scratchpad to the engine and reports
    # a failure when the engine produces no result.
    try:
        import agent_runtime
        from i18n import current_lang
        from prompt_loader import get as get_prompt
        from request_action_authority import REQUEST_TEXT

        # `get_inputs` is intentionally removed from executable seed steps so
        # it cannot shift `${stepN}` references.  Preserve its authoritative
        # values in the continuation request instead: otherwise the proposer
        # sees the original "ask me for the missing value" instruction and
        # opens the same dialog forever.  JSON is bounded by the dialog schema
        # and keeps names/values exact without inventing natural-language
        # paraphrases.
        import json as _json
        values_note = _json.dumps(
            dict(values or {}), ensure_ascii=False, sort_keys=True)
        resumed_query = (
            original_query + "\n\n"
            + get_prompt("planner_resume_dialog_values", current_lang(), values_note=values_note).strip()
        )
        new_log = agent_runtime.run_turn(
            resumed_query,
            actor=actor or "host",
            channel=channel or "",
            conversation_id=conversation_id,
            owner_user_id=str(on_complete.get("owner_user_id") or ""),
            resume_with_scratchpad=prior_steps,
            progress=executor_progress.current(),
            request_turn_id=str(on_complete.get("request_turn_id") or ""),
            _request_action_text=str(on_complete.get(REQUEST_TEXT) or ""),
        )
    except (RuntimeError, TypeError, ImportError) as ex:
        log.exception("orchestration: resume_planner_with_dialog_values fallito")
        return _msg("MSG_ORCH_CONTINUATION_FAILED", detail=f"{type(ex).__name__}: {ex}")

    if new_log is None:
        return _msg("MSG_ORCH_CONTINUATION_EMPTY")
    msg_out = getattr(new_log, "final_message", "") or ""
    if not msg_out:
        return _msg("MSG_ORCH_CONTINUATION_DONE")
    return msg_out


def _thermal_absence_message(thermal: dict, health: dict) -> str:
    """Explain a missing Windows sensor without naming one implementation.

    The signed manifest and remote client own provider acquisition. Rendering
    remains generic so another provider can satisfy the same typed interface
    without adding a product-specific branch here.
    """
    reason = str((thermal or {}).get("reason_code") or "")
    sistema = ((health or {}).get("system") or {})
    so = str(sistema.get("os") or "").strip().lower()
    if reason == "no_supported_sensor" and so.startswith("windows"):
        return _msg("MSG_HEALTH_THERMAL_NO_BACKEND_WINDOWS")
    return _msg("MSG_HEALTH_THERMAL_UNAVAILABLE")


def _fmt_health_block(h: dict, host: str = "", sections: set | None = None) -> str:
    """Rende la sezione health in 4-6 righe leggibili.

    `sections` (9/7, Roberto): focus per DOMANDA SPECIFICA («qual è l'ip», «che
    gpu ha») — rende SOLO le sezioni richieste, in forma DETTAGLIATA (rete con
    MAC, gpu con VRAM used/total, cpu con core+freq+uso, periferiche usb/block).
    None = blocco-status completo (comportamento storico, riga Sistema sintetica).

    Stile per ADR 0095 (output deterministico): KV con label espliciti,
    no slash ambigui per gruppi correlati (load 1m/5m/15m), unita' inline.
    `host`: nome del DEVICE quando i dati vengono da lì (5/7: il titolo
    diceva «Stato server» anche per i processi del PC — disonesto §2.8).
    """
    out = [_msg("MSG_HEALTH_TITLE_HOST", host=host) if host
           else _msg("MSG_HEALTH_TITLE")]
    if sections:
        # ── FOCUS: solo le sezioni richieste, dettagliate ─────────────────
        if "system" in sections:
            sd = h.get("system") or {}
            bits = [str(sd[k]) for k in ("hostname", "distro", "os_release", "arch")
                    if sd.get(k)]
            if bits:
                out.append(_msg("MSG_HEALTH_SYSTEM", body=" · ".join(bits)))
        if "cpu" in sections:
            cd = h.get("cpu") or {}
            bits = []
            if cd.get("model"):
                bits.append(str(cd["model"]))
            if cd.get("physical_cores"):
                bits.append(f"{cd['physical_cores']}c/"
                            f"{cd.get('logical_cores') or '?'}t")
            elif cd.get("logical_cores"):
                bits.append(f"{cd['logical_cores']} thread")
            if cd.get("freq_mhz"):
                fm = f"{cd['freq_mhz']}MHz"
                if cd.get("freq_max_mhz"):
                    fm += f" (max {cd['freq_max_mhz']}MHz)"
                bits.append(fm)
            if cd.get("usage_pct") is not None:
                bits.append(f"{cd['usage_pct']}% in uso")
            if bits:
                out.append(_msg("MSG_HEALTH_CPU", body=" · ".join(bits)))
        if "gpu" in sections:
            for g in (h.get("gpu") or []):
                bits = [str(g.get("vendor") or g.get("device_id") or "?")]
                if g.get("vram_total_mb"):
                    used = g.get("vram_used_mb")
                    bits.append(f"VRAM {used if used is not None else '?'}/"
                                f"{g['vram_total_mb']} MB")
                if g.get("busy_pct") is not None:
                    bits.append(f"busy {g['busy_pct']}%")
                out.append(_msg("MSG_HEALTH_GPU", body=" · ".join(bits)))
        if "network" in sections:
            bits = []
            for n in (h.get("network") or []):
                addrs = (n.get("ipv4") or []) + [a for a in (n.get("ipv6") or [])
                                                  if not a.startswith("fe80")]
                if not addrs:
                    continue
                s = f"{n.get('iface','?')}{'' if n.get('up') else ' ✗'} " \
                    f"{', '.join(addrs)}"
                if n.get("mac"):
                    s += f" (MAC {n['mac']})"
                bits.append(s)
            if bits:
                out.append(_msg("MSG_HEALTH_NETWORK", body=" · ".join(bits)))
        if "peripherals" in sections:
            per = h.get("peripherals") or {}
            usb = [f"{u.get('manufacturer','')} {u.get('product','')}".strip()
                   for u in per.get("usb", []) if u.get("product")]
            blk = [f"{b['name']} {b.get('size_gb','?')}GB"
                   + (f" ({b['model']})" if b.get("model") else "")
                   for b in per.get("block", []) if b.get("name")]
            if usb or blk:
                out.append(_msg("MSG_HEALTH_PERIPHERALS",
                                body=" · ".join(blk + usb)))
        # §2.8 (10/7, turn 6dce715f: «ip del pc-example» col client senza
        # psutil → health.network=[] → blocco = SOLO titolo): se il focus non
        # ha prodotto NULLA e nessuna sezione dinamica seguirà, dillo.
        _dynamic = sections & {"load", "memory", "disk", "thermal", "power",
                               "services"}
        if len(out) == 1 and not _dynamic:
            out.append(_msg("MSG_HEALTH_SECTION_EMPTY",
                            sections=", ".join(sorted(sections))))
        # sezioni dinamiche riusano il render standard sotto (load/memory/
        # disk/thermal/power/services filtrate dal set).
        _keep = sections
    else:
        _keep = None
    # Riga descrittiva SISTEMA (9/7, Roberto): hostname · distro/os · CPU · GPU.
    # Sintetica nel blocco-status; le sezioni COMPLETE (health.cpu/gpu/system/
    # peripherals) restano nei dati per le domande specifiche (ramo focus sopra).
    sysd = (h.get("system") or {}) if _keep is None else {}
    cpud = (h.get("cpu") or {}) if _keep is None else {}
    gpus = (h.get("gpu") or []) if _keep is None else []
    sys_bits = []
    if sysd.get("hostname"):
        sys_bits.append(str(sysd["hostname"]))
    if sysd.get("distro") or sysd.get("os"):
        osname = sysd.get("distro") or sysd.get("os")
        rel = sysd.get("os_release") or ""
        sys_bits.append(f"{osname}" + (f" ({rel})" if rel and not sysd.get("distro") else ""))
    if cpud.get("model"):
        cores = cpud.get("physical_cores") or cpud.get("logical_cores")
        sys_bits.append(str(cpud["model"])
                        + (f" {cores}c" if cores else "")
                        + (f" @{cpud['freq_mhz']}MHz" if cpud.get("freq_mhz") else ""))
    for g in gpus[:2]:
        gb = f"GPU {g.get('vendor') or g.get('device_id') or '?'}"
        if g.get("vram_total_mb"):
            gb += f" {g['vram_total_mb']//1024}GB VRAM"
        if g.get("busy_pct") is not None:
            gb += f" ({g['busy_pct']}%)"
        sys_bits.append(gb)
    if sys_bits:
        out.append(_msg("MSG_HEALTH_SYSTEM", body=" · ".join(sys_bits)))
    load = h.get("load") or {}
    if (_keep is None or "load" in _keep) and load.get("available"):
        up_h = (load.get("uptime_s") or 0) // 3600
        if load.get("1m") is None:
            # Windows: niente load avg → uptime + uso CPU (10/7).
            _cpu = load.get("cpu_pct")
            out.append(_msg("MSG_HEALTH_LOAD_WIN", uph=up_h,
                            cpu_pct=(f"{_cpu}" if _cpu is not None else "?")))
        else:
            out.append(_msg(
                "MSG_HEALTH_LOAD",
                l1=load.get("1m", "?"), l5=load.get("5m", "?"),
                l15=load.get("15m", "?"), uph=up_h,
            ))
    mem = h.get("memory") or {}
    if (_keep is None or "memory" in _keep) and mem.get("available"):
        used_gb = (mem.get("used_mb", 0)) // 1024
        tot_gb = (mem.get("total_mb", 0)) // 1024
        swap_pct = mem.get("swap_pct", 0) or 0
        swap_str = (_msg("MSG_HEALTH_RAM_SWAP", swap_pct=f"{swap_pct:.0f}")
                    if swap_pct > 0 else "")
        out.append(_msg(
            "MSG_HEALTH_RAM",
            pct=mem.get("pct", "?"), used_gb=used_gb,
            tot_gb=tot_gb, swap=swap_str,
        ))
    disks = h.get("disk") or []
    if (_keep is None or "disk" in _keep) and (disks or h.get("disk_status")):
        status = h.get("disk_status", "partial" if disks else "unavailable")
        if status == "complete":
            out.append(_msg("MSG_HEALTH_DISKS_TOTAL",
                            free_gb=round(sum(d["free_bytes"] for d in disks) / 1024**3, 1),
                            total_gb=round(sum(d["total_bytes"] for d in disks) / 1024**3, 1)))
        else:
            out.append(_msg("MSG_HEALTH_DISKS_PARTIAL" if status == "partial"
                            else "MSG_HEALTH_DISKS_UNAVAILABLE"))
        for d in disks[:5]:
            out.append(_msg("MSG_HEALTH_DISK_ENTRY", mount=d.get("mount", "?"),
                            pct=d.get("pct", "?"), free_gb=d.get("free_gb", "?"),
                            total_gb=d.get("total_gb", "?")))
    thermal = h.get("thermal") or {}
    if (_keep is None or "thermal" in _keep) and thermal.get("available"):
        therm_strs = []
        for label_key, kind in (("cpu_c", "CPU"), ("gpu_c", "GPU"), ("nvme_c", "NVMe")):
            v = thermal.get(label_key)
            if v is not None:
                therm_strs.append(f"{kind} {v}°C")
        # Le zone ACPI Windows non attestano il componente fisico. Mostrale
        # come ACPI (sigla internazionale), senza trasformarle in una falsa
        # temperatura CPU. Limite compatto e valori unici, deterministici.
        if not therm_strs and thermal.get("source") == "windows_acpi":
            values = sorted({
                row.get("value_c")
                for row in (thermal.get("sensors") or [])
                if isinstance(row, dict) and row.get("value_c") is not None
            })
            if values:
                therm_strs.append(
                    "ACPI " + "/".join(f"{value}°C" for value in values[:4]))
        if therm_strs:
            out.append(_msg("MSG_HEALTH_THERMAL", body=" · ".join(therm_strs)))
        else:
            out.append(_thermal_absence_message(thermal, h))
    elif (_keep is None or "thermal" in _keep):
        # Il device può essere raggiungibile ma non esporre sensori termici
        # (caso comune su Windows senza API/driver HW disponibili). Non
        # lasciare una risposta apparentemente vuota.
        out.append(_thermal_absence_message(thermal, h))
    power = h.get("power") or {}
    if (_keep is None or "power" in _keep) and (
            power.get("available_cpu") or power.get("available_gpu")):
        pwr_strs = []
        cw = power.get("cpu_watts")
        if cw is not None:
            pwr_strs.append(f"CPU {cw} W")
        gw = power.get("gpu_watts")
        if gw is not None:
            vendor = (power.get("vendor") or "").upper()
            label = f"GPU{f' [{vendor}]' if vendor else ''}"
            pwr_strs.append(f"{label} {gw} W")
        if pwr_strs:
            out.append(_msg("MSG_HEALTH_POWER", body=" · ".join(pwr_strs)))
    network = h.get("network") or []
    if _keep is None and network:  # nel focus la riga rete (con MAC) è sopra
        net_strs = []
        for n in network:
            if not isinstance(n, dict):
                continue
            iface = n.get("iface", "?")
            ipv4 = n.get("ipv4") or []
            ipv6 = n.get("ipv6") or []
            addrs = ipv4 + [a for a in ipv6 if not a.startswith("fe80")]  # skip link-local
            if not addrs:
                continue
            up_mark = "" if n.get("up") else " ✗"
            net_strs.append(f"{iface}{up_mark} {', '.join(addrs)}")
        if net_strs:
            out.append(_msg("MSG_HEALTH_NETWORK", body=" · ".join(net_strs)))
    services = h.get("services") or []
    if (_keep is None or "services" in _keep) and services:
        svc_strs = []
        for s in services:
            # Strip prefisso `metnos-` E suffisso `.timer` per leggibilita':
            # "metnos-i18n-translator.timer" → "i18n-translator".
            name = (s.get("name") or "").replace("metnos-", "")
            if name.endswith(".timer"):
                name = name[: -len(".timer")]
            mark = "✓" if s.get("status") == "active" else "✗"
            svc_strs.append(f"{name} {mark}")
        out.append(_msg("MSG_HEALTH_SERVICES", body=" · ".join(svc_strs)))
    # Separator \n: a single block of consecutive lines → un solo <p>
    # con <br> interni su HTTP (GFM soft line break, vedi html_sanitizer
    # `_flush_para`); su Telegram restano newline naturali. Niente
    # paragrafi separati: evita la riga vuota visiva fra Carico/RAM/...
    return "\n".join(out)


def _fmt_documents_block(docs: list) -> str:
    """Lista compatta dei documenti scoperti."""
    out = [_msg("MSG_SEARCH_DOCS_HEADER", n=len(docs))]
    for d in docs[:15]:
        if not isinstance(d, dict):
            continue
        anchor = (d.get("anchor_text") or "").strip() or d.get("url", "")
        ext = (d.get("ext") or "").lstrip(".")
        score = d.get("score", 0)
        out.append(f"  [{ext}] {anchor[:60]}  ({score:.1f})")
    if len(docs) > 15:
        out.append(_msg("MSG_OMITTED_OTHERS", n=len(docs) - 15))
    return "\n".join(out)


def _fmt_entries_block(entries: list, cap: int) -> str:
    """Lista compatta delle entries (process names, file paths, ...).

    Per get_processes (records con cpu_pct + mem_pct) usa una tabella
    markdown (ADR 0095): formato strutturato leggibile su HTTP/Telegram.
    """
    out: list[str] = []
    if cap < len(entries):
        out.append(_msg("MSG_TOP_OF", top=cap, total=len(entries)))
    # Special case: get_processes records → tabella markdown.
    # Il campo nome è `comm` (ps/tasklist) o `name`: il match solo-`name`
    # rendeva la tabella MORTA da sempre (dict grezzi in chat, visto 5/7).
    proc_records = [
        e for e in entries[:cap]
        if isinstance(e, dict) and "cpu_pct" in e
        and ("name" in e or "comm" in e)
    ]
    if proc_records and len(proc_records) == len([
        e for e in entries[:cap] if isinstance(e, dict)
    ]):
        from output_format import format_table
        # Windows (tasklist) non ha mem_pct: usa mem_kb→MB come colonna RAM.
        use_pct = any(e.get("mem_pct") for e in proc_records)
        rows = [
            [
                str(e.get("name") or e.get("comm") or "?")[:24],
                f"{e.get('cpu_pct', 0):.1f}",
                (f"{e.get('mem_pct', 0):.1f}" if use_pct
                 else f"{(e.get('mem_kb') or 0) / 1024:.0f}"),
            ]
            for e in proc_records
        ]
        out.append(format_table(
            headers=[_msg("MSG_PROCESS_HEADER_NAME"), "CPU%",
                     "MEM%" if use_pct else "RAM MB"],
            rows=rows,
            align=["left", "right", "right"],
        ))
        return "\n".join(out)
    for e in entries[:cap]:
        if not isinstance(e, dict):
            out.append(f"  {str(e)[:80]}")
            continue
        # Per get_processes mostra anche cpu/mem.
        if "cpu_pct" in e and "name" in e:
            out.append(
                f"  {e.get('name','?')[:24]:24s} cpu={e.get('cpu_pct',0):4.1f}%  "
                f"mem={e.get('mem_pct',0):4.1f}%"
            )
            continue
        # Fallback: primo campo testuale.
        label_e = ""
        for k in ("path", "name", "title", "query", "url"):
            v = e.get(k)
            if isinstance(v, str) and v:
                label_e = v.rsplit("/", 1)[-1] if k == "path" else v
                break
        if not label_e:
            label_e = json.dumps(e, ensure_ascii=False)[:80]
        score = e.get("score")
        if isinstance(score, (int, float)):
            out.append(f"  {score:+.3f}  {label_e}")
        else:
            out.append(f"  {label_e}")
    if len(entries) > cap:
        out.append(_msg("MSG_OMITTED_OTHERS_F", n=len(entries) - cap))
    return "\n".join(out)


def _process_start_oauth_redirect_flow(on_complete: dict, values: dict, *,
                                        sender_id: str = "",
                                        dialog_id: str = "",
                                        channel: Optional[str] = None,
                                        actor: str = "host",
                                        owner_user_id: str,
                                        host_override: Optional[str] = None) -> str:
    """Avvia un flow OAuth 2.0 (Authorization Code) generico con redirect
    HTTP callback. Niente conoscenza di provider specifici: tutti i
    parametri provider-dependent arrivano dal caller via `on_complete`.

    Pattern callback:
      payload = {
        "type": "start_oauth_redirect_flow",
        "binding": str,                      # chiave credentials (es. 'google-workspace')
        "executor": str,                     # nome executor da ri-invocare
        "args_base": dict,                   # args originali
        "scopes_options": [                  # opzioni esposte all'utente
          {"label": "calendar", "scopes": [URL_1, URL_2, ...]},
          ...
        ],
        "mirror_paths": [str, ...]           # opt: path plain per legacy compat
        "client_secret_install_path": str    # opt: path dove copiare client_secret
      }

    Mapping `values["services"]` (scelta utente) -> `scopes`:
    si cerca la entry con `label == services` in `scopes_options`.
    """
    client_secret_path = values.get("client_secret_path") or ""
    services = values.get("services") or ""
    executor = on_complete.get("executor") or ""
    args_base = dict(on_complete.get("args_base") or {})
    binding = on_complete.get("binding") or ""
    scopes_options = on_complete.get("scopes_options") or []
    mirror_paths = list(on_complete.get("mirror_paths") or [])
    client_secret_install_path = on_complete.get("client_secret_install_path")

    if not client_secret_path:
        return _msg("MSG_ORCH_OAUTH_NO_SECRET_PATH")
    if not executor:
        return _msg("MSG_ORCH_OAUTH_NO_EXECUTOR")
    if not binding:
        return _msg("MSG_ORCH_OAUTH_NO_BINDING")

    scopes = _resolve_scopes_from_options(scopes_options, services)
    if not scopes:
        return _msg("MSG_ORCH_OAUTH_NO_SCOPE")

    redirect_uri = _resolve_oauth_redirect_uri(host_override=host_override)

    try:
        import oauth_flow
        import oauth_pending
        auth_url, flow_state = oauth_flow.start_flow(
            client_secret_path=client_secret_path,
            scopes=scopes,
            redirect_uri=redirect_uri,
            state="",
            client_secret_install_path=client_secret_install_path,
        )
    except FileNotFoundError as ex:
        return _msg("MSG_ORCH_OAUTH_SECRET_NOT_FOUND", detail=str(ex))
    except (ImportError, OSError, RuntimeError, ValueError) as ex:
        return _msg("MSG_ORCH_OAUTH_START_FAILED", detail=f"{type(ex).__name__}: {ex}")

    state_token = oauth_pending.put({
        "owner_user_id": owner_user_id,
        "actor": actor,
        "flow_state": flow_state,
        "executor": executor,
        "args_base": args_base,
        "binding": binding,
        "mirror_paths": mirror_paths,
        "sender_id": sender_id,
        "channel": channel or "",
        "dialog_id": dialog_id,
        "services": services,
    })
    auth_url_with_state = _inject_state_param(auth_url, state_token)
    flow_state["state"] = state_token

    # Marker strutturato __REDIRECT__: il caller HTTP (dialog_submit)
    # riconosce il prefix e invece di mostrare il messaggio fa navigation
    # diretta del browser al URL OAuth. Niente intermediate "clicca qui"
    # — il consent screen di Google si apre subito. La parte testuale dopo
    # il newline e' fallback per canali che non possono fare redirect
    # (es. Telegram: l'utente apre il link manualmente).
    msg = _msg("MSG_ORCH_OAUTH_LINK_PROMPT", url=auth_url_with_state)
    return f"__REDIRECT__:{auth_url_with_state}\n{msg}"


def _resolve_scopes_from_options(scopes_options: list, selection: str) -> list:
    """`scopes_options` = [{label, scopes}, ...]. Ritorna gli scope della
    entry con `label == selection`. Se selection vuota o non trovata,
    ritorna gli scope della prima entry (fallback)."""
    if not scopes_options:
        return []
    for opt in scopes_options:
        if isinstance(opt, dict) and opt.get("label") == selection:
            return list(opt.get("scopes") or [])
    first = scopes_options[0]
    if isinstance(first, dict):
        return list(first.get("scopes") or [])
    return []


def _resolve_oauth_redirect_uri(host_override: Optional[str] = None) -> str:
    """URL di callback OAuth lato Metnos.

    Ordine: env METNOS_OAUTH_REDIRECT_URI > host_override (origin completo
    `scheme://host` o solo `host`) > config DEFAULT_OAUTH_REDIRECT_URI >
    derivato da http_port localhost.

    `host_override` puo' essere:
      - URL prefix completo (`https://metnos.example`) → usato as-is.
      - Solo host (`192.0.2.10:8770`) → prefisso `http://` (LAN).

    Necessario per reverse proxy HTTPS:
    Metnos riceve HTTP plain ma il client originale ha usato HTTPS. Il
    chiamante (`dialog_submit`) legge `X-Forwarded-Proto` per costruire
    l'origin corretto."""
    import os as _os
    env_url = _os.environ.get("METNOS_OAUTH_REDIRECT_URI")
    if env_url:
        return env_url
    if host_override:
        if host_override.startswith("http://") or host_override.startswith("https://"):
            return f"{host_override.rstrip('/')}/oauth/callback"
        return f"http://{host_override}/oauth/callback"
    try:
        from config import DEFAULT_OAUTH_REDIRECT_URI as _u
        if _u:
            return _u
    except Exception:
        pass
    try:
        from config import HTTP_PORT as _port
    except Exception:
        _port = 8770
    return f"http://localhost:{_port}/oauth/callback"


def _inject_state_param(url: str, state: str) -> str:
    """Sostituisce/aggiunge `state=<state>` in un URL OAuth.

    `google_auth_oauthlib` mette state="" nell'URL quando passiamo state=""
    a `authorization_url`. Qui sostituiamo col token vero (non possiamo
    passarlo a start_flow perche' il token e' generato DA oauth_pending.put,
    che vuole il flow_state per memorizzarlo)."""
    import urllib.parse as _up
    parts = list(_up.urlparse(url))
    q = dict(_up.parse_qsl(parts[4], keep_blank_values=True))
    q["state"] = state
    parts[4] = _up.urlencode(q)
    return _up.urlunparse(parts)


# ── Esposizione del mapping needs_inputs → orchestrazione ────────────

def orchestrate_frozen_plan(record: dict, *, sender_id: str,
                            actor: str, owner_user_id: str,
                            channel: str, origin_turn_id: str,
                            conversation_id: str = "") -> dict:
    """Create the runtime-owned, form-only consent for one frozen plan.

    The callback contains the exact verified executor binding and final args;
    it never asks the planner to reconstruct a truncated preview.
    """
    if (not isinstance(record, dict) or not owner_user_id or not actor
            or not channel or not origin_turn_id):
        return {"ok": False, "error": "invalid_frozen_plan_record"}
    required = {"executor", "executor_binding", "args", "token",
                "artifact_suffix", "journal_suffix", "expires_at", "recovery",
                "consent_preview", "consent_preview_binding"}
    if (not required <= set(record) or not isinstance(record.get("args"), dict)
            or record.get("recovery") != "same_token_write_ahead_v1"
            or not all(str(record.get(key) or "")
                       for key in ("executor", "executor_binding", "token"))):
        return {"ok": False, "error": "invalid_frozen_plan_record"}
    try:
        remaining = int(record["expires_at"]) - int(time.time())
    except (TypeError, ValueError):
        return {"ok": False, "error": "invalid_frozen_plan_expiry"}
    if remaining <= 0:
        return {"ok": False, "error": "frozen_plan_expired"}
    try:
        from frozen_plan_consent import consent_preview_binding
        projection_bound = consent_preview_binding(record)
    except Exception:
        projection_bound = None
    if not projection_bound:
        return {"ok": False, "error": "invalid_frozen_plan_preview"}
    preview = record["consent_preview"]
    counts = preview.get("counts") if isinstance(preview.get("counts"), dict) else {}
    count_line = ", ".join(
        f"{key}={value}" for key, value in sorted(counts.items())
        if isinstance(value, int)
    )
    action_lines = [
        json.dumps(item, ensure_ascii=False, sort_keys=True,
                   separators=(",", ":"))
        for item in preview.get("items", [])
    ]
    summary_lines = [
        f"plan_sha256={preview.get('plan_sha256', '')}",
        (f"actions_shown={preview.get('shown_count', 0)} "
         f"actions_total={preview.get('total_count', 0)} "
         f"truncated={'true' if preview.get('truncated') else 'false'}"),
    ]
    if count_line:
        summary_lines.append(count_line)
    summary_lines.extend(action_lines)
    summary = "\n".join(summary_lines)
    frozen_record = {
        key: record[key] for key in required
    }
    callback = {
        "type": "resume_frozen_plan",
        "nonce": uuid.uuid4().hex,
        "record": frozen_record,
        "turn_id": origin_turn_id,
        "channel": channel,
        "conversation_id": conversation_id,
    }
    return invoke_get_inputs_internal(
        sender_id=sender_id,
        title=_msg("MSG_FROZEN_PLAN_CONSENT_TITLE"),
        description=_msg(
            "MSG_FROZEN_PLAN_CONSENT_DESCRIPTION",
            summary=summary or _msg("MSG_FROZEN_PLAN_NO_COUNTS")),
        dialog=[{
            "var": "decision",
            "prompt": _msg("MSG_FROZEN_PLAN_CONSENT_PROMPT"),
            "schema": {"kind": "choice", "choices": [
                {"label": _msg("MSG_BTN_APPROVE"), "value": "apply"},
                {"label": _msg("MSG_BTN_CANCEL"), "value": "cancel"},
            ]},
            "optional": False,
        }],
        fmt="form", on_complete=callback, actor=actor,
        owner_user_id=owner_user_id, channel=channel,
        timeout_s=min(remaining, 15 * 60),
        origin_turn_id=origin_turn_id, form_only=True,
    )


def orchestrate_needs_inputs(obs: dict, *,
                              sender_id: str,
                              actor: str = "host",
                              owner_user_id: str,
                              channel: Optional[str] = None,
                              origin_turn_id: str = "",
                              conversation_id: str = "") -> dict:
    """Helper di alto livello: dato l'observation di un tool che ha emesso
    `decision="needs_inputs"`, costruisce il payload e chiama
    `invoke_get_inputs_internal`. Ritorna il dict di get_inputs.

    Idempotente: se l'observation e' malformato (manca needs_inputs payload),
    ritorna `{ok: False, error: ...}`.
    """
    if not isinstance(obs, dict):
        return {"ok": False, "error": _msg("MSG_ORCH_OBS_NOT_DICT")}
    if obs.get("decision") != "needs_inputs":
        return {"ok": False,
                "error": _msg("MSG_ORCH_DECISION_NOT_NEEDS_INPUTS", decision=repr(obs.get('decision')))}
    payload = obs.get("needs_inputs") or {}
    if not isinstance(payload, dict):
        return {"ok": False, "error": _msg("MSG_ORCH_PAYLOAD_NOT_DICT")}

    title = payload.get("title") or _msg("MSG_ORCH_DEFAULT_INPUTS_TITLE")
    description = payload.get("description")
    dialog = payload.get("dialog") or []
    fmt = payload.get("fmt") or "auto"
    on_complete = payload.get("on_complete")
    # Runtime-owned callback types are capabilities, not executor output.
    if isinstance(on_complete, dict):
        if on_complete.get("type") in {"resume_frozen_plan", "resume_action_roles"}:
            return {"ok": False, "error": "reserved_callback_type"}
        if on_complete.get("type") == "rerun_query_with_record_kind":
            on_complete = dict(on_complete, conversation_id=conversation_id)
    from approval_request import RoleQuestion
    if isinstance(payload, RoleQuestion):
        on_complete = dict(payload.frozen)
        if (not origin_turn_id or on_complete.get("turn_id") not in (origin_turn_id, None, "")
                or on_complete.get("owner_user_id") not in (owner_user_id, None, "")
                or on_complete.get("actor") not in (actor, None, "")):
            return {"ok": False, "error": _msg("MSG_ACTION_ROLE_MISSING")}
        on_complete.update(turn_id=origin_turn_id, actor=actor, conversation_id=conversation_id)
    timeout_s = int(payload.get("timeout_s") or 3600)

    return invoke_get_inputs_internal(
        sender_id=sender_id,
        title=title,
        description=description,
        dialog=dialog,
        fmt=fmt,
        on_complete=on_complete,
        actor=actor,
        owner_user_id=owner_user_id,
        channel=channel,
        timeout_s=timeout_s,
        origin_turn_id=origin_turn_id,
        form_only=(not dialog_pending.routes_chat_text(payload)
                   or any((s.get("schema") or {}).get("kind") == "browser_session"
                          for s in dialog if isinstance(s, dict))),
    )
