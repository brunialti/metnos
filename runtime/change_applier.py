"""change_applier — daemon che applica fisicamente i change_intent in
stato ACCEPTED (ADR 0158).

Trigger scheduler v2: every_10m (reattivo, no daily — gli accept utente
devono essere applicati in tempi brevi).

Per kind:
  - create_executor       → invoca synth_request pipeline (~150s)
  - extend_executor       → manifest TOML patch + rollback_blob + re-sign
  - dedupe_executors      → alias setup
  - materialize_pipeline  → la pipeline proposta gira una volta come turno reale
  - cache_pattern         → canonical_query_log.state = active
  - reject_pattern        → rejected_patterns.jsonl append

Ogni handler:
  - idempotente (re-run safe)
  - ritorna dict `effect` salvato in change_intents.applied_effect
  - errore → mark_failed con reason (loop sicuro; retry manuale via UI)

Audit JSONL ~/.local/share/metnos/audit/change_applier.jsonl
"""
from __future__ import annotations

import calendar
import contextlib
import json
import threading
import time
from pathlib import Path
from typing import Callable

import config as C
from change_intents import (
    KIND_CREATE_EXECUTOR,
    KIND_DEDUPE_EXECUTORS,
    KIND_EXTEND_EXECUTOR,
    KIND_MATERIALIZE_PIPELINE,
    KIND_REJECT_PATTERN,
    STATE_ACCEPTED,
    STATE_PROPOSED,
    ChangeIntent,
    apply_decision,
    back_in_use,
    get_intent,
    list_intents,
    mark_applied,
    mark_failed,
    update_body,
    close_until,
    waits_for_person,
)
from logging_setup import get_logger

_log = get_logger(__name__)


# --- Audit ---------------------------------------------------------------

def _audit(record: dict) -> None:
    audit_path = C.PATH_USER_DATA / "audit" / "change_applier.jsonl"
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    record = {"ts": time.time(), **record}
    try:
        with audit_path.open("a") as fp:
            fp.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


# --- Handler: create_executor --------------------------------------------

class ExternalModelConsentNeeded(Exception):
    """Every local attempt failed: only the person can allow the external
    model for this tool (ADR 0239). Carries the last refusal."""


class ClosedAfterExternalModel(Exception):
    """The external model failed too: the proposal is given up for a while."""


def external_model_available() -> bool:
    """True when the instance has an external model configured."""
    from llm_router import LLMRouter, TierConfigError
    from llm_workloads import tier_for

    try:
        LLMRouter().provider(tier_for("synt.finalize.external"))
        return True
    except TierConfigError:                # not configured: an ordinary answer
        return False
    except Exception as exc:  # noqa: BLE001 - a broken setup must be seen
        _log.warning("change_applier: external model setup unreadable: %r", exc)
        return False


class LookAlike(Exception):
    """The candidate would be mistaken for a tool already in the catalog:
    the one in use stays and the candidate is not offered (Roberto,
    15/11/2026). Carries the words the person is told."""

    def __init__(self, words: str, *, other: str) -> None:
        self.other = other
        super().__init__(words)


class NotQuiet(Exception):
    """A person is using Metnos, or a long job is at work: the build waits
    for a quiet moment. Nothing failed and nothing is counted; the next run
    asks again."""


def _busy_elsewhere(quiet_s: float) -> str | None:
    """Who needs the models now: a person, a long job, or nobody (None).

    A long job runs in the hours when no person is around, exactly when a
    build would start; without this the two would slow each other down. When
    the long jobs cannot be read (not installed, store busy) nobody is
    assumed: a build must not wait forever for an answer that never comes.
    """
    import person_activity

    if person_activity.person_is_active(quiet_s):
        return "person"
    try:
        from durable_workloads.activity import long_job_working

        if long_job_working():
            return "long_job"
    except Exception as exc:  # noqa: BLE001 - an unreadable store is "unknown"
        _log.warning("change_applier: long jobs not readable: %r", exc)
    return None


# A build uses the same model as the conversation and as the long jobs. It
# starts only after this much silence on every channel and with no long job at
# work; between its stages it steps aside for as long as either is there, up
# to a limit (it must end, too).
QUIET_BEFORE_BUILD_S = 600
_YIELD_POLL_S = 5
_YIELD_MAX_S = 1800

_automatic_work_lock = threading.Lock()
_automatic_work = 0


def automatic_work_running() -> int:
    """How many builds or activations this process is carrying out now. A
    restart or a release waits for zero: an automatic job is never cut."""
    with _automatic_work_lock:
        return _automatic_work


@contextlib.contextmanager
def _automatic_work_in_progress():
    global _automatic_work
    with _automatic_work_lock:
        _automatic_work += 1
    try:
        yield
    finally:
        with _automatic_work_lock:
            _automatic_work -= 1


class _StepAside:
    """What Synth is given as its progress listener when nobody is waiting
    for the build: before each stage it waits while a person is asking or a
    long job is at work."""

    def __init__(self, *, sleep=time.sleep, clock=time.monotonic) -> None:
        self._sleep, self._clock = sleep, clock
        self.waited_s = 0.0

    def start(self, _text: str) -> None:
        self.update(0)

    def update_free(self, _text: str) -> None:
        return None

    def update(self, _stage: int) -> None:
        began = self._clock()
        while (self.waited_s < _YIELD_MAX_S
               and _busy_elsewhere(_YIELD_POLL_S * 4) is not None):
            self._sleep(_YIELD_POLL_S)
            self.waited_s += _YIELD_POLL_S
        if self._clock() - began >= _YIELD_POLL_S:
            _audit({"event": "build_stepped_aside",
                    "seconds": round(self._clock() - began)})


class ReviewPending(Exception):
    """Synth made a candidate that waits for the independent review.

    Nothing is applied and nothing failed: the proposal stays accepted until
    the reviewed candidate is admitted (ADR 0224) or the person withdraws it.
    """

    def __init__(self, proposal_id: str) -> None:
        self.proposal_id = proposal_id
        super().__init__(proposal_id)


def _planner_can_use(name: str) -> bool:
    """True when ``name`` is an executor the planner selects from."""
    from loader import VISIBILITY_COMPOSER, filter_for_visibility, load_catalog

    return name in filter_for_visibility(
        load_catalog(verify=True), VISIBILITY_COMPOSER).executors


def look_alike_words(proposal_id: str) -> tuple[str, str] | None:
    """Why a candidate cannot be activated beside a tool already in the
    catalog, in the person's words, with the name of that tool; None when it
    resembles none.

    The catalog load applies the same measure and the older tool stays: a
    candidate activated all the same would be admitted and never usable.
    Asked before the person is asked, and again before their «yes» is carried.
    """
    if not proposal_id:
        return None
    import affinity_integrity
    import synth_activation
    from loader import load_catalog
    from messages import get as _msg
    from synt import DEFAULT_PROPOSALS_DIR

    manifest, _metadata = synth_activation._manifest(DEFAULT_PROPOSALS_DIR, proposal_id)
    name = str(manifest.get("name") or "")
    in_use = load_catalog(verify=True).executors
    alike = affinity_integrity.look_alikes(
        name, manifest.get("affinity") or [],
        {known: list(executor.affinity or []) for known, executor in in_use.items()})
    if not alike:
        return None
    other = alike[0].other
    # Only a tool Metnos built can be asked to be written again, improved.
    rewritable = getattr(in_use.get(other), "source", "") == "synthesized"
    return (_msg("MSG_CHANGE_LOOK_ALIKE_REWRITE" if rewritable else "MSG_CHANGE_LOOK_ALIKE",
                 other=other), other)


def _stop_look_alike(proposal_id: str) -> None:
    """Take a candidate that resembles a tool in use out of the way and raise
    ``LookAlike``: it will not be decided, whatever the proposal was (a new
    tool or the rewrite of one). A check that cannot be made stops nothing:
    the catalog load still decides."""
    try:
        found = look_alike_words(proposal_id)
    except Exception as exc:  # noqa: BLE001 - see above
        _log.warning("change_applier: look-alike check not made: %r", exc)
        return
    if found is None:
        return
    import synth_activation
    from synt import DEFAULT_PROPOSALS_DIR

    synth_activation.discard_candidate(DEFAULT_PROPOSALS_DIR, proposal_id)
    candidate_answered(proposal_id)
    raise LookAlike(found[0], other=found[1])


def _unrestricted(name: str) -> bool:
    """True when the lifecycle owner knows ``name`` and holds no restriction
    on it: what the catalog would show, without loading the catalog."""
    from executor_aging import lookup

    stat = lookup(name)
    return bool(stat and not stat.deprecated_at and not stat.archived_at)


def _creation_request(ci: ChangeIntent) -> tuple[str, str]:
    """The name a creation proposal asks for and the request Synth builds
    from: the one frozen when the proposal was born, never the page sentence
    (that one is rewritten at every new gap)."""
    body = ci.intent_body or {}
    target = ci.intent_target
    return (body.get("name") or target,
            body.get("intent_text") or body.get("query_sample")
            or ci.intent_summary or target)


def rewrite_reason(ci: ChangeIntent) -> str:
    """Why the version in use was withdrawn, when this proposal is its rewrite."""
    rewrite = (ci.intent_body or {}).get("rewrite")
    return str(rewrite.get("reason") or "") if isinstance(rewrite, dict) else ""


def replaces_words(ci: ChangeIntent) -> str:
    """What the person is told a rewritten version replaces, or nothing."""
    rewrite = (ci.intent_body or {}).get("rewrite")
    if not isinstance(rewrite, dict):
        return ""
    from messages import get as _msg

    words = str(rewrite.get("words") or "")
    return (_msg("UI_CHANGE_READY_REPLACES_ASKED", words=words) if words
            else _msg("UI_CHANGE_READY_REPLACES_FAULT"))


def _version_in_use_stays(ci: ChangeIntent | None, ended: str, *, tell: bool = True) -> bool:
    """A rewrite ended without a new version. When the version it was to
    replace is still usable the proposal is applied again, as it was, and the
    person is told the rewrite was not done. A version withdrawn for a fault
    is not usable: its proposal ends like any other that failed."""
    if ci is None or ci.state != STATE_ACCEPTED or not rewrite_reason(ci):
        return False
    name = _creation_request(ci)[0]
    try:
        usable = _planner_can_use(name)
    except Exception as exc:  # noqa: BLE001 - asked again of the lifecycle owner
        # A catalog read during a publication can fail; that says nothing of
        # the version in use. Until 15/11/2026 it was read as «not usable»:
        # the proposal failed or closed while its tool was still in use.
        _log.warning("change_applier: catalog check failed, asking the lifecycle owner: %r", exc)
        usable = _unrestricted(name)
    if not usable:
        return False
    back_in_use(ci.id, ended=ended)
    _audit({"event": "rewrite_not_done", "id": ci.id, "ended": ended[:300]})
    if tell:
        _push("MSG_CHANGE_REWRITE_NOT_DONE", ci,
              event_key=f"change_rewrite_ended:{ci.id}:{_iso_now()}")
    return True


def pending_review(ci: ChangeIntent) -> str | None:
    """The retained candidate of this proposal that waits for review, if any:
    under the name asked for or, when Synth chose another name, the one
    built from the same request."""
    name, intent_text = _creation_request(ci)
    try:
        from synt import DEFAULT_PROPOSALS_DIR
        from synth_proposal_store import birth_reason, pending_candidate
        return pending_candidate(DEFAULT_PROPOSALS_DIR, name=name,
                                 reason=birth_reason(intent_text))
    except Exception as exc:  # noqa: BLE001 - an unreadable store is not a candidate
        _log.warning("change_applier: pending review lookup failed: %r", exc)
        return None


def apply_create_executor(ci: ChangeIntent) -> dict:
    """Ask Synth for the executor and report only what really happened.

    «Applied» means the planner can use the executor now. A candidate that
    waits for the independent review raises ``ReviewPending``; a redirect to
    an existing executor or a candidate that is not active is a failure with
    its reason, never a silent success (§2.8).

    Latenza: ~150s wall per generazione full (stage 1-5). Daemon ok.
    """
    from messages import get as _msg

    expected_name, intent_text = _creation_request(ci)
    # The rewrite of a withdrawn version (ADR 0239, rule 4): the name being in
    # the catalog is the version to replace, not the work already done.
    withdrawn_reason = rewrite_reason(ci)

    try:
        if not withdrawn_reason and _planner_can_use(expected_name):
            return {
                "executor_name": expected_name,
                "short_circuit": "already_in_catalog",
            }
    except Exception as exc:  # noqa: BLE001 - Synth below reports the real state
        _log.warning("change_applier: catalog check failed: %r", exc)

    waiting = pending_review(ci)
    if waiting:
        _stop_look_alike(waiting)
        raise ReviewPending(waiting)

    if _busy_elsewhere(QUIET_BEFORE_BUILD_S) is not None:
        raise NotQuiet(expected_name)

    from synth_request import handle_synth_request
    external = bool((ci.intent_body or {}).get("external_model_consent"))
    body = ci.intent_body or {}
    examples: list[str] = []
    if body.get("verb") and body.get("object"):
        import learning_loop
        examples = learning_loop.gap_requests(str(body["verb"]), str(body["object"]))
    with _automatic_work_in_progress():
        result = handle_synth_request(
            {"expected_name": expected_name, "intent": intent_text, "examples": examples,
             "correction": withdrawn_reason,
             "failed_call": ((body.get("rewrite") or {}).get("call")
                             if withdrawn_reason else None)},
            user_query=intent_text,
            progress=_StepAside(),
            verbose=False,
            external_model=external,
        )
    if result.get("review_pending"):
        _stop_look_alike(str(result.get("proposal_id") or ""))
        raise ReviewPending(str(result.get("proposal_id") or ""))
    if not result.get("ok", True):
        # Synth says why in one of three places: an error before it starts,
        # a refusal at delivery, or the reason a stage refused the candidate.
        reason = (result.get("error") or result.get("install_error")
                  or result.get("reason") or "unknown")
        attempts = int(result.get("attempts") or 1)
        counted = f" after {attempts} attempts" if attempts > 1 else ""
        message = f"synth_request failed{counted}: {reason}"
        if external:
            raise ClosedAfterExternalModel(message)
        if result.get("attempts_exhausted") and external_model_available():
            raise ExternalModelConsentNeeded(message)
        raise RuntimeError(message)
    if result.get("redirected"):
        raise RuntimeError(_msg("MSG_CHANGE_REDIRECTED", name=expected_name,
                                existing=str(result.get("name") or "")))
    if not _planner_can_use(expected_name):
        raise RuntimeError(_msg("MSG_CHANGE_NOT_ACTIVE", name=expected_name))
    return {
        "executor_name": expected_name,
        "synth_proposal_id": result.get("proposal_id"),
        "stages_completed": result.get("stages_completed"),
        "final_state": result.get("final_state"),
    }


# --- One decision of the person, at the end (ADR 0240) --------------------

# Candidates that may wait for the person's answer at the same time: a longer
# list is again a page nobody reads.
BUILD_WAITING_MAX = 3
_ACTIVATION_STALE_S = 1800
# The two answers of the person on a candidate that is ready.
ACTIVATE = "activate"
DECLINE = "decline"


def is_candidate_decision(action: str) -> bool:
    return action in (ACTIVATE, DECLINE)


# The page is not always looked at: what waits for the person is also pushed
# to the administrator's channel (Roberto, 12/11/2026). The external-model
# question travels with its two answers; a ready tool is announced only, and
# decided on the page, where everything about it can be read.
PUSH_PREFIX = "chg:"
_PUSH_EXTERNAL = "ext"
_PUSH_CLOSE = "cls"
_PUSH_ACTIVATE = "act"
_PUSH_DECLINE = "dec"
_PUSH_ANSWERS = {_PUSH_EXTERNAL: "external", _PUSH_CLOSE: "close",
                 _PUSH_ACTIVATE: ACTIVATE, _PUSH_DECLINE: DECLINE}


def pushed_answer(data: str) -> tuple[str, str] | None:
    """``(answer, proposal id)`` carried by a button of a pushed question,
    or None when the text is not one of ours."""
    import re

    parts = str(data or "").split(":")
    if (len(parts) != 3 or parts[0] + ":" != PUSH_PREFIX
            or parts[1] not in _PUSH_ANSWERS
            or re.fullmatch(r"[0-9a-f-]{8,36}", parts[2]) is None):
        return None
    return _PUSH_ANSWERS[parts[1]], parts[2]


def _push(body_key: str, ci: ChangeIntent, *, event_key: str, buttons: list | None = None,
          lead: str = "", **values) -> None:
    """One notification per event, best effort: a channel that is down never
    stops the applier, and the page shows the same thing anyway.

    ``lead``: a first line said before the message (what a new version replaces).
    """
    try:
        import notify_admin
        from messages import get as _msg

        values.setdefault("name", _creation_request(ci)[0])
        notify_admin.notify(
            "\n".join(filter(None, (lead, _msg(body_key, **values)))),
            kind="changes", severity="info", event_key=event_key,
            metadata={"change_intent": ci.id}, buttons=buttons)
    except Exception as exc:  # noqa: BLE001
        _log.warning("change_applier: push failed: %r", exc)


def _external_question_key(ci: ChangeIntent) -> str:
    # One question per failure: a later failure of the same proposal asks again.
    return f"change_external:{ci.id}:{ci.failed_at or ''}"


def question_answered(ci: ChangeIntent) -> None:
    """The external-model question of this proposal was answered, on the
    page or on the pushed message: the message stops offering answers. The
    page needs nothing: it shows the proposal's own state."""
    try:
        import notify_admin
        notify_admin.clear_buttons(_external_question_key(ci))
    except Exception as exc:  # noqa: BLE001 - the answer itself is recorded
        _log.warning("change_applier: pushed question not closed: %r", exc)


def waiting_signature(waiting: list, *, signer_available: bool) -> str:
    """What an open page compares to know whether what waits has changed."""
    import hashlib

    facts = [[item.get("id"), item.get("waiting_kind"), item.get("activation_note"),
              (item.get("candidate") or {}).get("proposal_id")] for item in waiting]
    return hashlib.sha256(json.dumps(
        [facts, bool(signer_available)], sort_keys=True).encode("utf-8")).hexdigest()[:16]


def push_external_model_question(ci: ChangeIntent) -> None:
    """Ask the question where the person is, with the two answers."""
    from messages import get as _msg

    current = get_intent(ci.id) or ci
    _push("MSG_CHANGE_EXTERNAL_PUSH", current,
          event_key=_external_question_key(current),
          buttons=[[
              {"text": _msg("UI_CHANGE_BTN_EXTERNAL"),
               "data": f"{PUSH_PREFIX}{_PUSH_EXTERNAL}:{ci.id}"},
              {"text": _msg("UI_CHANGE_BTN_CLOSE"),
               "data": f"{PUSH_PREFIX}{_PUSH_CLOSE}:{ci.id}"},
          ]])


def _ready_key(proposal_id: str) -> str:
    return f"change_ready:{proposal_id}"


def push_ready_candidate(ci: ChangeIntent, proposal_id: str) -> None:
    """Ask once, where the person is, whether the tested tool is activated:
    what it does, what it asks for, and the two answers of the page (Roberto,
    12/11/2026: the activation by button on Telegram too)."""
    if not proposal_id:
        return
    from messages import get as _msg

    try:
        import config as C
        import synth_activation
        from synt import DEFAULT_PROPOSALS_DIR

        card = synth_activation.candidate_card(
            DEFAULT_PROPOSALS_DIR, proposal_id, lang=C.INSTANCE_LANG)
    except Exception as exc:  # noqa: BLE001 - an unreadable candidate is not a question
        _log.warning("change_applier: candidate card unavailable for the push: %r", exc)
        return
    permissions = ("; ".join(card.get("permissions") or [])
                   or _msg("UI_CHANGE_READY_NO_PERMISSIONS"))
    _push("MSG_CHANGE_READY_PUSH", ci, event_key=_ready_key(proposal_id),
          lead=replaces_words(ci),
          name=str(card.get("name") or _creation_request(ci)[0]),
          does=str(card.get("description") or ""), permissions=permissions,
          undo=_msg("UI_CHANGE_READY_UNDO_YES" if card.get("revertible")
                    else "UI_CHANGE_READY_UNDO_NO"),
          cases=len(card.get("cases") or []),
          buttons=[[
              {"text": _msg("UI_CHANGE_BTN_ACTIVATE"),
               "data": f"{PUSH_PREFIX}{_PUSH_ACTIVATE}:{ci.id}"},
              {"text": _msg("UI_CHANGE_BTN_DECLINE"),
               "data": f"{PUSH_PREFIX}{_PUSH_DECLINE}:{ci.id}"},
          ]])
    try:
        import lre_answers
        import users

        hosts = users.list_users(role="host")
        if len(hosts) == 1:
            lre_answers.deliver_web_notice(
                owner_user_id=hosts[0]["id"], event_key=_ready_key(proposal_id),
                text=f"{_msg('UI_CHANGE_READY_TITLE')} {card['name']}",
                notice={"kind": "change_candidate", "intent_id": ci.id,
                        "proposal_id": proposal_id})
    except Exception as exc:  # noqa: BLE001 - the page and Telegram are independent
        _log.warning("change_applier: web candidate notice failed: %r", exc)


def candidate_answered(proposal_id: str) -> None:
    """The person answered about this candidate, on the page or on the pushed
    message: the message stops offering answers."""
    try:
        import notify_admin
        notify_admin.clear_buttons(_ready_key(proposal_id))
    except Exception as exc:  # noqa: BLE001 - the answer itself is recorded
        _log.warning("change_applier: pushed candidate not closed: %r", exc)


def _iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _built_without_asking(ci: ChangeIntent) -> bool:
    """A gap seen in real requests, with a name of the closed vocabulary.

    Building it costs local compute and activates nothing: the person decides
    once, on the finished and tested candidate. Proposals of every other
    origin, and those that need a new word, still wait for a decision first.
    """
    if (ci.state != STATE_PROPOSED or ci.intent_kind != KIND_CREATE_EXECUTOR
            or ci.origin_family != "observation" or ci.origin_module != "learning_loop"):
        return False
    import vocabulary_dossier
    return not vocabulary_dossier.proposer_text(ci)


def accept_for_building(*, limit: int = 1) -> list[str]:
    """Start building the best gap proposals, at most ``limit`` per run and
    never more than ``BUILD_WAITING_MAX`` candidates waiting for the person."""
    building = [ci for ci in list_intents(state=STATE_ACCEPTED, limit=500)
                if ci.intent_kind == KIND_CREATE_EXECUTOR]
    room = min(int(limit), BUILD_WAITING_MAX - len(building))
    started: list[str] = []
    if room <= 0:
        return started
    for ci in list_intents(state=STATE_PROPOSED, intent_kind=KIND_CREATE_EXECUTOR,
                           limit=500, order_by="score_desc"):
        if len(started) >= room:
            break
        if not _built_without_asking(ci):
            continue
        try:
            exists = _planner_can_use(_creation_request(ci)[0])
        except Exception as exc:  # noqa: BLE001 - an unreadable catalog decides nothing
            _log.warning("change_applier: catalog check failed: %r", exc)
            continue
        if exists:
            # The gap was filled in the meantime: nothing to build or to ask.
            apply_decision(ci.id, action="reject", by="metnos",
                           reason="the capability exists now")
            _audit({"event": "gap_already_filled", "id": ci.id,
                    "target": ci.intent_target})
            continue
        apply_decision(ci.id, action="accept", by="metnos")
        started.append(ci.id)
        _audit({"event": "built_without_asking", "id": ci.id, "target": ci.intent_target})
    return started


# A «yes» recorded where the signer cannot be reached (a Telegram chat): the
# administration service, the only caller the signer accepts, carries it.
_REQUESTED = "requested"
_RUNNING = "running"
_EXPIRED = "expired"


def activation_running(ci: ChangeIntent) -> bool:
    """True while the signer is working on this proposal's candidate, or is
    about to. A record left by an interrupted service stops counting after a
    while."""
    state = (ci.intent_body or {}).get("activation")
    if not isinstance(state, dict) or state.get("state") not in (_RUNNING, _REQUESTED):
        return False
    try:
        started = calendar.timegm(time.strptime(str(state.get("at")), "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return False
    return time.time() - started < _ACTIVATION_STALE_S


_OUTCOME_SHOWN_S = 900


def _recent_activation_outcome(ci: ChangeIntent) -> str | None:
    """Keep the result visible on Modifiche for a few minutes."""
    body = ci.intent_body or {}
    state = body.get("candidate_outcome")
    if isinstance(state, dict) and state.get("state") == "declined":
        outcome = "declined"
    else:
        state = body.get("activation")
        if not isinstance(state, dict) or state.get("state") not in ("done", "refused"):
            return None
        outcome = "activated" if state["state"] == "done" else "activation_refused"
    try:
        asked = calendar.timegm(time.strptime(str(state.get("at")), "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None
    if time.time() - asked > _ACTIVATION_STALE_S + _OUTCOME_SHOWN_S:
        return None
    if outcome == "declined" and pending_review(ci):
        return None
    return outcome


def waiting_for_person(intents, *, lang: str) -> list[dict]:
    """What waits for an answer of the person, to show first on the page:
    the external-model question and the candidates ready to be activated."""
    from dataclasses import asdict

    waiting: list[dict] = []
    for ci in intents:
        kind = waits_for_person(ci)
        if kind:
            waiting.append(dict(asdict(ci), waiting_kind=kind))
            continue
        outcome = _recent_activation_outcome(ci)
        if outcome:
            # The answer to a click must be seen where the click was made.
            waiting.append(dict(asdict(ci), waiting_kind=outcome))
            continue
        if ci.state != STATE_ACCEPTED or ci.intent_kind != KIND_CREATE_EXECUTOR:
            continue
        proposal_id = pending_review(ci)
        if not proposal_id:
            continue
        card = candidate_waiting(ci, proposal_id, lang=lang)
        if card is not None:
            waiting.append(card)
    return waiting


def candidate_waiting(ci: ChangeIntent, proposal_id: str, *, lang: str) -> dict | None:
    from dataclasses import asdict

    try:
        import synth_activation
        from synt import DEFAULT_PROPOSALS_DIR

        card = synth_activation.candidate_card(DEFAULT_PROPOSALS_DIR, proposal_id, lang=lang)
    except Exception as exc:  # noqa: BLE001 - an unreadable candidate is not a question
        _log.warning("change_applier: candidate card unavailable: %r", exc)
        return None
    return dict(asdict(ci), candidate=card, replaces=replaces_words(ci),
                waiting_kind="activating" if activation_running(ci) else "activation",
                activation_note=((ci.intent_body or {}).get("activation") or {}).get("note"))


def decline_candidate(ci: ChangeIntent, *, by: str,
                      expected_proposal: str | None = None,
                      via_telegram: bool = False) -> ChangeIntent:
    """The person's «no»: the candidate goes, the proposal rests for a while."""
    import synth_activation
    from synt import DEFAULT_PROPOSALS_DIR

    with C.private_file_lock(Path(C.PATH_USER_STATE) / "candidate_decision.lock"):
        ci, proposal_id = _decision_candidate(ci, expected_proposal)
        if not synth_activation.discard_candidate(DEFAULT_PROPOSALS_DIR, proposal_id):
            raise LookupError("candidate changed before it could be removed")
        update_body(ci.id, candidate_outcome={"state": "declined", "at": _iso_now(),
                                              "proposal_id": proposal_id})
        if _version_in_use_stays(ci, "declined by the person", tell=False):
            result = get_intent(ci.id)
        else:
            result = close_until(ci.id, reason="declined by the person", by=by)
    candidate_answered(proposal_id)
    _audit({"event": "candidate_declined", "id": ci.id, "by": by,
            "proposal_id": proposal_id})
    if not via_telegram:
        _push("MSG_CHANGE_DECLINED_BY_PERSON", ci, event_key=f"change_declined:{proposal_id}")
    return result


def _decision_candidate(ci: ChangeIntent, expected_proposal: str | None) -> tuple[ChangeIntent, str]:
    """Re-read after taking the lock. A request may carry an older snapshot."""
    current = get_intent(ci.id)
    if current is None or current.state != STATE_ACCEPTED or current.intent_kind != KIND_CREATE_EXECUTOR:
        raise LookupError("no candidate waits for this proposal")
    if (activation_running(current)
            or (current.intent_body or {}).get("activation")
            != (ci.intent_body or {}).get("activation")):
        raise RuntimeError("activation already answered")
    proposal_id = pending_review(current)
    if not proposal_id or (expected_proposal is not None and proposal_id != expected_proposal):
        raise LookupError("no candidate waits for this proposal")
    return current, proposal_id


def start_activation(ci: ChangeIntent, *, by: str,
                     expected_proposal: str | None = None,
                     carried_later: bool = False) -> tuple[str, str]:
    """Record the person's «yes» before the signer is called: the page shows
    the work in progress and a second click cannot start it twice.

    ``carried_later``: the «yes» was given where the signer cannot be reached;
    it is recorded as requested and the service carries it within a minute
    (``carry_requested_activations``).
    """
    with C.private_file_lock(Path(C.PATH_USER_STATE) / "candidate_decision.lock"):
        ci, proposal_id = _decision_candidate(ci, expected_proposal)
        at = _iso_now()
        update_body(ci.id, activation={
            "state": _REQUESTED if carried_later else _RUNNING, "by": by, "at": at,
            "proposal_id": proposal_id})
    _audit({"event": "activation_requested", "id": ci.id, "by": by,
            "proposal_id": proposal_id, "carried_later": bool(carried_later)})
    candidate_answered(proposal_id)
    return proposal_id, at


def carry_requested_activations() -> dict:
    """Carry to the signer every «yes» recorded elsewhere and not yet carried.

    Run by the administration service every minute. Each activation works in
    a thread of its own and counts as automatic work, so a restart or a
    release waits for it like for one started from the page.
    """
    started: list[str] = []
    for ci in list_intents(state=STATE_ACCEPTED, intent_kind=KIND_CREATE_EXECUTOR, limit=200):
        state = (ci.intent_body or {}).get("activation")
        if not isinstance(state, dict) or state.get("state") != _REQUESTED:
            continue
        proposal_id, by, at = (str(state.get(key) or "") for key in ("proposal_id", "by", "at"))
        if not activation_running(ci):
            # Too late to carry: the person was told «I will write here how
            # it went» and the buttons went away. Until 15/11/2026 nothing
            # more was said; the candidate waits again on the page.
            update_body(ci.id, activation={**state, "state": _EXPIRED})
            _push("MSG_CHANGE_ACTIVATION_NOT_CARRIED_PUSH", ci,
                  event_key=f"change_activation_expired:{ci.id}:{at}")
            continue
        if not proposal_id:
            continue
        update_body(ci.id, activation={**state, "state": _RUNNING})
        threading.Thread(
            target=run_activation, args=(ci.id, proposal_id), kwargs={"by": by, "at": at},
            name=f"activation-{ci.id[:8]}", daemon=True).start()
        started.append(ci.id)
    return {"ok": True, "started": len(started), "ids": started}


def run_activation(ci_id: str, proposal_id: str, *, by: str, at: str) -> dict:
    """Carry the «yes» to the signer and settle the proposal on its answer.

    Admitted and usable: applied. Refused: the candidate goes and the proposal
    says why, so nothing keeps waiting for an answer already given. A signer
    that is missing or silent leaves the candidate where it was.
    """
    import synth_activation
    from synt import DEFAULT_PROPOSALS_DIR

    alike = None
    try:
        # The catalog may have gained a look-alike since the question was asked.
        alike = look_alike_words(proposal_id)
    except Exception as exc:  # noqa: BLE001 - the catalog load still decides
        _log.warning("change_applier: look-alike check not made: %r", exc)
    reply = dict()
    try:
        if alike is None:
            with _automatic_work_in_progress():
                reply = synth_activation.activate(
                    DEFAULT_PROPOSALS_DIR, proposal_id, by=by, at=at)
    except Exception as exc:  # noqa: BLE001 - never leave the proposal «running»
        _log.exception("change_applier: activation failed: %r", exc)
        reply = {"status": "signer_failed", "error": type(exc).__name__}
    # A look-alike is not carried to the signer: it is refused here.
    status = "look_alike" if alike is not None else str(reply.get("status") or "")
    ci = get_intent(ci_id)
    name = _creation_request(ci)[0] if ci is not None else ""

    def tell(body_key: str, **values) -> None:
        # The answer to a «yes» is told where the person is, whichever way
        # the «yes» came: on 12/11/2026 a refusal shown only on the page was
        # read as «activated».
        if ci is not None:
            _push(body_key, ci, event_key=f"change_activation:{ci_id}:{at}",
                  name=str(reply.get("name") or name), **values)

    if status in ("signer_missing", "signer_failed"):
        update_body(ci_id, activation={"state": "error", "by": by, "at": at,
                                       "note": status})
        _audit({"event": "activation_not_done", "id": ci_id, "status": status,
                "error": reply.get("error")})
        tell("MSG_CHANGE_ACTIVATION_NOT_DONE")
        return {"result": status}
    if status in ("admitted", "already_current"):
        usable = False
        try:
            usable = _planner_can_use(str(reply.get("name") or name))
        except Exception as exc:  # noqa: BLE001
            _log.warning("change_applier: catalog check failed: %r", exc)
        if usable:
            synth_activation.discard_candidate(DEFAULT_PROPOSALS_DIR, proposal_id)
            update_body(ci_id, activation={"state": "done", "by": by, "at": at},
                        candidate_outcome={"state": "activated", "at": at,
                                           "proposal_id": proposal_id})
            mark_applied(ci_id, effect={
                "executor_name": str(reply.get("name") or name), "activated_by": by,
                "review_id": reply.get("review_id")})
            _audit({"event": "activated", "id": ci_id, "by": by})
            tell("UI_CHANGE_ACTIVATED")
            return {"result": "applied"}
        from messages import get as _msg
        reason = _msg("MSG_CHANGE_NOT_ACTIVE", name=str(reply.get("name") or name))
        technical = "admitted_not_usable"
    elif alike is not None:
        reason, technical = alike[0], f"look_alike:{alike[1]}"
    else:
        # In words for the person; the closed code stays beside them.
        reason, technical = (synth_activation.refusal_words(reply),
                             synth_activation.refusal_reason(reply))
    synth_activation.discard_candidate(DEFAULT_PROPOSALS_DIR, proposal_id)
    update_body(ci_id, activation={"state": "refused", "by": by, "at": at},
                candidate_outcome={"state": "activation_refused", "at": at,
                                   "proposal_id": proposal_id})
    _audit({"event": "activation_refused", "id": ci_id, "reason": technical[:300]})
    tell("MSG_CHANGE_ACTIVATION_REFUSED_PUSH", reason=reason)
    if not _version_in_use_stays(get_intent(ci_id), f"{reason} [{technical}]", tell=False):
        mark_failed(ci_id, reason=f"{reason} [{technical}]")
    return {"result": "refused", "reason": reason}


# --- Handler: extend_executor --------------------------------------------

def apply_extend_executor(ci: ChangeIntent) -> dict:
    """Modifica manifest TOML in place + rollback_blob + re-sign.

    Implementazione in `change_applier_extend.extend_executor_manifest`
    (Fase 2.2). Se il modulo non e' ancora deployato, solleva
    NotImplementedError — il daemon marca FAILED con reason chiaro,
    l'utente vedra' Retry attivo quando 2.2 e' live.
    """
    try:
        from change_applier_extend import extend_executor_manifest
    except ImportError as exc:
        raise NotImplementedError(
            "extend_executor handler deferred to Fase 2.2: " + str(exc)
        )
    return extend_executor_manifest(ci)


# --- Handler: dedupe_executors -------------------------------------------

def apply_dedupe_executors(ci: ChangeIntent) -> dict:
    """Marca uno dei due executor come alias dell'altro.

    Strategia MVP: l'executor B (intent_target) viene marcato
    `deprecated_at=<now>` in executor_stats; alias write in
    `~/.local/share/metnos/executor_aliases.json` (executor_target_b →
    executor_a). Loader puo' leggere alias e route runtime.

    Idempotente: re-run no-op se gia' deprecated.
    """
    body = ci.intent_body or {}
    a = body.get("a")
    b = body.get("b") or ci.intent_target
    if not a or not b or a == b:
        raise ValueError(f"dedupe needs distinct a,b — got a={a} b={b}")
    # La lista e' la stessa SoT usata dall'ager: una dedupe automatica non
    # deve poter ritirare il seed minimo del sistema. Un eventuale override
    # umano futuro dovra' essere una decisione esplicita e auditabile, non un
    # booleano nascosto nel body di una proposta autogenerata.
    from executor_aging import PROTECTED_NAMES
    if b in PROTECTED_NAMES:
        raise PermissionError(f"cannot deprecate protected executor: {b}")
    if (C.PATH_EXECUTORS / b).is_dir():
        raise PermissionError(f"cannot deprecate handcrafted executor: {b}")
    # Provenienza e demote passano dal deposito che possiede la decisione:
    # le due istruzioni dirette qui sotto scrivevano un file esatto qualunque
    # cosa l'installazione avesse migrato, e saltavano la storia del deposito.
    from executor_lifecycle_state import recorded_source
    source = recorded_source(b)
    if not isinstance(source, str) or not source.startswith("synth"):
        raise PermissionError(
            f"cannot auto-deprecate executor without synth provenance: {b}")

    aliases_path = C.PATH_USER_DATA / "executor_aliases.json"
    aliases_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing = json.loads(aliases_path.read_text()) if aliases_path.exists() else {}
    except (json.JSONDecodeError, OSError):
        existing = {}
    if existing.get(b) == a:
        return {"alias_existing": True, "alias_from": b, "alias_to": a}
    existing[b] = a
    aliases_path.write_text(json.dumps(existing, indent=2))

    # Deprecate B
    from executor_lifecycle_state import Restriction, restrict_executor
    demoted = restrict_executor(b, restriction=Restriction.DEMOTED,
                                reason=f"duplicate of {a}")

    return {"alias_from": b, "alias_to": a, "deprecated": b, "demoted": demoted}


# --- Handler: materialize_pipeline ---------------------------------------

def apply_materialize_pipeline(ci: ChangeIntent) -> dict:
    """ESEGUE la pipeline proposta UNA volta come turno reale (2/7/2026).

    Regola dei livelli (Roberto 13/6): una pipeline di tool esistenti e'
    territorio della CACHE (L1 impara dai turni reali con args e feedback),
    non di un deposito parallelo. L'accept umano = «provala»: il turno gira
    in `scheduled_turn_scope` (valgono consent-gate outbound, notify-guard
    e le guardie del vaglio), l'esito onesto finisce nell'effect e
    l'observer giudica come per ogni apply. Se il turno funziona, L0/L1
    imparano DA SOLI dal turno vero — zero evidenza sintetica.

    (La vecchia semantica — attivare la riga in multi_tool_paths via
    path_shape_hash — e' morta con la famiglia multi_tool: store senza
    writer dall'11/6, adapter ritirato 2/7. Il body telos non aveva
    comunque mai avuto lo shape_hash: ogni accept falliva.)
    """
    body = ci.intent_body or {}
    query = (body.get("suggested_query") or ci.intent_summary or "").strip()
    if not query:
        raise ValueError("materialize_pipeline needs suggested_query in body")
    from treated_issues_guard import scheduled_turn_scope
    from agent_runtime import run_turn
    with scheduled_turn_scope():
        log = run_turn(query, actor="host", channel="telos_apply")
    fk = getattr(log, "final_kind", None) or ""
    effect = {
        "ran_query": query[:200],
        "final_kind": fk,
        "turn_id": getattr(log, "turn_id", None),
        "final_message": (getattr(log, "final_message", "") or "")[:400],
        "steps": [getattr(s, "chosen_tool", None)
                  for s in (getattr(log, "steps", None) or [])][:10],
        "effect_counts": dict(getattr(log, "effect_counts", None) or {}),
        "false_success_detected": bool(
            getattr(log, "false_success_detected", False)),
    }
    if fk == "error":
        raise RuntimeError(
            f"pipeline run failed: {effect['final_message'][:150]}")
    return effect


# --- Handler: reject_pattern ---------------------------------------------

def apply_reject_pattern(ci: ChangeIntent) -> dict:
    """Append in rejected_patterns.jsonl, letto da
    `turn_feedback.rejected_pipelines_for_query`: il planner esclude quella
    pipeline per la stessa richiesta, per tutti gli utenti."""
    body = ci.intent_body or {}
    canonical = body.get("canonical_query") or ci.intent_target
    tools = body.get("tools_sequence") or []
    if not tools:
        # Nothing to avoid: recording it would be an effect in name only.
        from messages import get as _msg
        raise RuntimeError(_msg("MSG_CHANGE_REJECT_EMPTY"))
    out_path = C.PATH_USER_DATA / "rejected_patterns.jsonl"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": time.time(),
        "canonical_query": canonical,
        "tools_sequence": tools,
        "n_rejections": body.get("n_rejections"),
        "applied_by": "change_applier",
        "change_intent_id": ci.id,
    }
    # Dedup: skip se identico record gia' presente
    if out_path.exists():
        try:
            with out_path.open() as fp:
                for line in fp:
                    try:
                        ex = json.loads(line)
                        if (ex.get("canonical_query") == canonical
                                and ex.get("tools_sequence") == tools):
                            return {"already_present": True,
                                    "canonical_query": canonical}
                    except json.JSONDecodeError:
                        pass
        except OSError:
            pass
    with out_path.open("a") as fp:
        fp.write(json.dumps(record, ensure_ascii=False) + "\n")
    return {"canonical_query": canonical, "tools_sequence": tools,
            "appended_to": str(out_path)}


# --- Dispatcher ----------------------------------------------------------

_HANDLERS: dict[str, Callable[[ChangeIntent], dict]] = {
    KIND_CREATE_EXECUTOR:      apply_create_executor,
    KIND_EXTEND_EXECUTOR:      apply_extend_executor,
    KIND_DEDUPE_EXECUTORS:     apply_dedupe_executors,
    KIND_MATERIALIZE_PIPELINE: apply_materialize_pipeline,
    KIND_REJECT_PATTERN:       apply_reject_pattern,
}


def task_change_applier(payload: dict | None = None) -> dict:
    """Daemon job. Legge ACCEPTED, applica, transition a APPLIED o FAILED.

    Cap interno: max 20 intent per fire (evita un fire infinito).
    Long-running handler (create_executor ~150s) bloccherebbe il
    scheduler — meglio batchare e lasciare al fire successivo.
    """
    max_per_fire = (payload or {}).get("max_per_fire", 20)
    try:
        accept_for_building()
    except Exception as exc:  # noqa: BLE001 - the decided ones are applied anyway
        _log.warning("change_applier: accept_for_building failed: %r", exc)
    accepted = list_intents(state=STATE_ACCEPTED, limit=max_per_fire,
                             order_by="discovered_desc")
    applied_count = 0
    failed_count = 0
    skipped_count = 0
    details: list[dict] = []
    for ci in accepted:
        handler = _HANDLERS.get(ci.intent_kind)
        if handler is None:
            mark_failed(ci.id, reason=f"no handler for kind={ci.intent_kind}")
            failed_count += 1
            details.append({"id": ci.id, "kind": ci.intent_kind,
                            "result": "failed_no_handler"})
            _audit({"event": "no_handler", "id": ci.id, "kind": ci.intent_kind})
            continue
        try:
            try:
                effect = handler(ci)
            except (NotQuiet, ReviewPending):
                raise
            except Exception as ended:  # noqa: BLE001 - told below, by kind
                # A rewrite that did not make it: the version in use stays.
                if _version_in_use_stays(get_intent(ci.id),
                                         f"{type(ended).__name__}: {ended}"):
                    skipped_count += 1
                    details.append({"id": ci.id, "kind": ci.intent_kind,
                                    "result": "rewrite_not_done"})
                    continue
                raise
        except NotQuiet:
            # Still accepted: built at the first quiet moment.
            skipped_count += 1
            details.append({"id": ci.id, "kind": ci.intent_kind,
                            "result": "waiting_for_a_quiet_moment"})
            _audit({"event": "build_waits_for_quiet", "id": ci.id})
            continue
        except ReviewPending as pending:
            # Still accepted: the next run checks again without asking Synth.
            push_ready_candidate(ci, pending.proposal_id)
            skipped_count += 1
            details.append({"id": ci.id, "kind": ci.intent_kind,
                            "result": "review_pending",
                            "proposal_id": pending.proposal_id})
            _audit({"event": "review_pending", "id": ci.id,
                    "kind": ci.intent_kind, "proposal_id": pending.proposal_id})
            continue
        except ExternalModelConsentNeeded as need:
            # What the person decided once (ADR 0240): always, never, or the
            # question each time, which the page shows first.
            import generated_tools_policy
            choice = generated_tools_policy.external_model()
            if choice == generated_tools_policy.ALWAYS:
                update_body(ci.id, external_model_consent={
                    "by": "preference", "ts": _iso_now()})
                skipped_count += 1
                details.append({"id": ci.id, "kind": ci.intent_kind,
                                "result": "external_model_by_preference"})
                _audit({"event": "external_model_by_preference", "id": ci.id,
                        "kind": ci.intent_kind})
                continue
            mark_failed(ci.id, reason=str(need))
            never = choice == generated_tools_policy.NEVER
            if never:
                close_until(ci.id, reason="external model not allowed by preference")
            else:
                update_body(ci.id, external_model_offer=True)
                push_external_model_question(ci)
            failed_count += 1
            result = "closed_by_preference" if never else "external_model_consent_needed"
            details.append({"id": ci.id, "kind": ci.intent_kind, "result": result})
            _audit({"event": result, "id": ci.id, "kind": ci.intent_kind})
            continue
        except LookAlike as alike:
            # The tool in use stays; the candidate is gone and the person is
            # told why, where they are and on the page.
            mark_failed(ci.id, reason=str(alike))
            close_until(ci.id, reason=str(alike)[:500])
            _push("MSG_CHANGE_ACTIVATION_REFUSED_PUSH", ci,
                  event_key=f"change_look_alike:{ci.id}:{alike.other}", reason=str(alike))
            failed_count += 1
            details.append({"id": ci.id, "kind": ci.intent_kind,
                            "result": "look_alike", "other": alike.other})
            _audit({"event": "look_alike", "id": ci.id, "kind": ci.intent_kind,
                    "other": alike.other})
            continue
        except ClosedAfterExternalModel as closed:
            mark_failed(ci.id, reason=str(closed))
            close_until(ci.id, reason=str(closed)[:500])
            failed_count += 1
            details.append({"id": ci.id, "kind": ci.intent_kind,
                            "result": "closed_after_external_model"})
            _audit({"event": "closed_after_external_model", "id": ci.id,
                    "kind": ci.intent_kind})
            continue
        except NotImplementedError as exc:
            mark_failed(ci.id, reason=f"not_yet_implemented: {exc}")
            skipped_count += 1
            details.append({"id": ci.id, "kind": ci.intent_kind,
                            "result": "skipped_not_implemented",
                            "reason": str(exc)})
            _audit({"event": "not_implemented", "id": ci.id,
                    "kind": ci.intent_kind, "reason": str(exc)})
            continue
        except Exception as exc:
            mark_failed(ci.id, reason=f"{type(exc).__name__}: {exc}")
            failed_count += 1
            details.append({"id": ci.id, "kind": ci.intent_kind,
                            "result": "failed", "error": str(exc)[:200]})
            _audit({"event": "failed", "id": ci.id, "kind": ci.intent_kind,
                    "error": str(exc)[:200]})
            continue
        mark_applied(ci.id, effect=effect)
        applied_count += 1
        details.append({"id": ci.id, "kind": ci.intent_kind,
                        "result": "applied", "effect": effect})
        _audit({"event": "applied", "id": ci.id, "kind": ci.intent_kind,
                "effect": effect})

    return {
        "ok": True,
        "n_accepted": len(accepted),
        "applied": applied_count,
        "failed": failed_count,
        "skipped": skipped_count,
        "details": details[:10],  # cap audit log
    }


if __name__ == "__main__":
    import pprint
    pprint.pprint(task_change_applier())
