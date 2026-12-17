# SPDX-License-Identifier: MIT
"""The answer of a long job goes back to who asked for it.

A request that needs a long tool is handed to LRE and its turn ends at once
with «the job is registered». The result used to stay inside the job: a search
never gave its list back and the person had to go and look for it. This module
remembers who asked (conversation, turn, words) and, when the job ends, writes
the answer as a turn linked to the request, in the same conversation, and
puts it in front of the person where they are: in the page they are using,
otherwise in their Telegram chat. Nothing points them to an answer kept
somewhere else (Roberto, 12/11/2026: a notice said «the answer is in the
conversation» and no conversation of his showed it).

The durable store keeps no request text on purpose. What is remembered here
lives beside the turn log, belongs to the same owner and has the same life.
A scheduled job has no origin entry here. Page timers persist their answer
through run_turn and reuse the push below, always including paired Telegram.

A request may ask for more than its long step («find the duplicates and put
them in a sheet»). The plan of the turn is then kept with the origin and,
when the job ends, the whole plan runs through the same engine a chat turn
uses, with the long step answered by the job's own result: the answer is the
answer of the request, not of its first step (Roberto, 15/11/2026; until then
such a request was refused). After a long job nothing is deleted or moved
without asking first, whatever the number of items: the job may end when the
person is not looking.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import time
import uuid
from collections import Counter
from pathlib import Path

from logging_setup import get_logger

log = get_logger(__name__)

# Waiting for the end; told once that it stopped and still waiting; the rest
# of the request is running; settled.
WAITING, ATTENTION, CONTINUING, DONE = "waiting", "attention", "continuing", "done"
_OPEN_STATES = (WAITING, ATTENTION, CONTINUING)
# The requests whose rest this process is running now. One left «continuing»
# by a process that is gone was interrupted: it is told, never run again.
_AT_WORK: set[str] = set()
# The answer a resumed plan carries when its consent is given.
RESUME_REST = "resume_lre_rest"
# What a settled entry is kept for: naming the job in a late notice.
_KEEP_SETTLED_S = 30 * 24 * 3600
# An answer that cannot be composed is tried again a few times, not forever.
_MAX_FAILED_TRIES = 5
# An answer pushed to a chat is bounded: a long table would arrive as dozens
# of messages. The whole answer stays in the turn log.
_MAX_PUSHED_CHAT_CHARS = 3500
# How long after their last request in the web chat a person is taken to be
# still at that page. A tab left open on a computer nobody is sitting at
# must not keep the answer to itself. Within what the service remembers of a
# closed request (`turn_events._TURN_EVENT_TTL_S`).
_AT_THE_PAGE_S = 300
_MAX_QUERY = 600
_MAX_TEMPLATE = 4000
_MAX_ARGS_JSON = 64 * 1024
_MAX_PLAN_JSON = 1024 * 1024

_SCHEMA = """
CREATE TABLE IF NOT EXISTS origins (
    workload_id     TEXT PRIMARY KEY,
    owner_user_id   TEXT NOT NULL,
    channel         TEXT NOT NULL,
    actor           TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    turn_id         TEXT NOT NULL,
    query           TEXT NOT NULL,
    tool            TEXT NOT NULL,
    args_json       TEXT NOT NULL,
    final_template  TEXT NOT NULL,
    target_device   TEXT NOT NULL,
    state           TEXT NOT NULL,
    answer_turn_id  TEXT NOT NULL DEFAULT '',
    failed_tries    INTEGER NOT NULL DEFAULT 0,
    expects_answer  INTEGER NOT NULL DEFAULT 1,
    intent_verb     TEXT NOT NULL DEFAULT '',
    created_at      REAL NOT NULL,
    settled_at      REAL,
    plan_json       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS origins_open ON origins(state, created_at);
"""


def _path() -> Path:
    import config

    return Path(config.DB_LRE_ANSWERS)


@contextlib.contextmanager
def _open():
    """One short transaction on the origin store: committed, then closed."""
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10)
    try:
        connection.row_factory = sqlite3.Row
        connection.executescript(_SCHEMA)
        # A store born before the plan was kept gains its column in place.
        if not any(column["name"] == "plan_json" for column in
                   connection.execute("PRAGMA table_info(origins)")):
            connection.execute(
                "ALTER TABLE origins ADD COLUMN plan_json TEXT NOT NULL DEFAULT ''")
        with connection:
            yield connection
    finally:
        connection.close()


def remember(workload_id: str, *, owner_user_id: str, channel: str, actor: str,
             conversation_id: str, turn_id: str, query: str, tool: str,
             args: dict, final_template: str = "", target_device: str = "",
             intent_verb: str = "", expects_answer: bool = True,
             plan: dict | None = None) -> bool:
    """Record who asked for the job. The same request submitted twice is the
    same job: the first origin stays. Never raises: a job already admitted
    must not be reported as failed because its origin was not written.

    ``expects_answer`` is false for a job with a plan of its own: it has no
    single result to give back, so it is kept only to name it in its notice.
    ``plan`` is the plan of the turn when the request asks for more than its
    long step: the rest runs when the job ends.
    """
    try:
        encoded = json.dumps(args or {}, ensure_ascii=False, default=str)
        kept = json.dumps(plan, ensure_ascii=False, default=str) if plan else ""
        if (not workload_id or not owner_user_id or not channel
                or len(encoded) > _MAX_ARGS_JSON or len(kept) > _MAX_PLAN_JSON):
            return False
        now = time.time()
        with _open() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO origins(workload_id, owner_user_id, channel, "
                "actor, conversation_id, turn_id, query, tool, args_json, "
                "final_template, target_device, state, expects_answer, created_at, "
                "settled_at, intent_verb, plan_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (workload_id, owner_user_id, channel, actor or "host",
                 conversation_id or "", turn_id or "", str(query or "")[:_MAX_QUERY],
                 tool, encoded, str(final_template or "")[:_MAX_TEMPLATE],
                 target_device or "", WAITING if expects_answer else DONE,
                 1 if expects_answer else 0, now, None if expects_answer else now,
                 str(intent_verb or "")[:40], kept))
            return cursor.rowcount == 1
    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
        log.warning("lre_answers: origin of %s not recorded: %r", workload_id[:16], exc)
        return False


def rest_can_follow(*, owner_user_id: str, channel: str) -> bool:
    """A conversation waits for this request: its answer has where to go, so
    the steps after a long one can run when the job ends."""
    return bool(owner_user_id) and channel in {"http", "telegram"}


def describe_admission_start(admitted, *, owner_user_id: str, channel: str) -> bool:
    """Use the conversational text for a durable workload receipt."""
    if (not isinstance(admitted, dict) or admitted.get("ok") is not True
            or admitted.get("decision") != "accepted" or not admitted.get("workload_id")
            or "revision_id" not in admitted
            or not rest_can_follow(owner_user_id=owner_user_id, channel=channel)):
        return False
    from messages import get as message

    admitted["final_message_hint"] = message("MSG_LRE_REGISTERED_ON_CHAT")
    return True


class _ResumePlan:
    """Keep the grounding query with the owner's continuation plan."""

    def __init__(self, framework, *, row_consent=None, request_authority=None):
        self.framework = framework
        self.row_consent = row_consent
        self.request_authority = request_authority

    def to_dict(self) -> dict:
        plan = self.framework.to_dict()
        if (query := getattr(self.framework, "file_path_query", None)) is not None:
            plan["_file_path_query"] = query
        if self.row_consent is not None:
            plan["_row_consent"] = self.row_consent
        if self.request_authority is not None:
            from request_action_authority import REQUEST_TEXT

            plan[REQUEST_TEXT] = self.request_authority
        return plan


def submit_rows_for_resume(executor, args, context, framework, replay, query):
    from lre_submission import row_submission_policy, submit_rows
    from request_action_authority import consent_fingerprint, request_text

    policy = row_submission_policy(executor, args)
    if not policy:
        return None
    consent = None
    if executor.execution_policy["effect"] != "read_only":
        from messages import get as message

        consent = context.get("_row_consent") if context.get("_gate_approved") else None
        if not consent or consent.get("operation") != consent_fingerprint(
                executor, args, owner=context["owner_user_id"], device=context.get("target_device")):
            return {"ok": False, "error_class": "approval_required",
                    "error": message("ERR_ROWS_APPROVAL_REQUIRED")}

    plan = _ResumePlan(framework, row_consent=consent, request_authority=request_text(query, context))
    return submit_rows(executor, args, context, plan, replay, query)


def _row_consent(executor, args, policy, context, query):
    from durable_workloads.direct_invocation import row_blocks
    from request_action_authority import consent_fingerprint, request_text

    owner, device, key = context["owner_user_id"], context.get("target_device"), policy["list_arg"]
    return {
        "operation": consent_fingerprint(executor, args, owner=owner, device=device),
        "request": request_text(query, context),
        "roles_checked": True,
        "blocks": {
            block["partition"]: consent_fingerprint(executor, {**args, key: block["rows"]},
                owner=owner, device=device, partition=block["partition"])
            for block in row_blocks(args[key])
        },
    }


def approved_row_request(context, executor, args, *, partition):
    """Use only the exact, owner-bound authority for this sealed block."""
    from request_action_authority import consent_fingerprint

    entry = origin(context.workload_id, owner_user_id=context.owner_user_id)
    try:
        consent = json.loads((entry or {}).get("plan_json") or "{}")["_row_consent"]
        request = consent["request"]
        if consent.get("roles_checked") and isinstance(request, str) and consent["blocks"].get(partition) == consent_fingerprint(
                executor, args, owner=context.owner_user_id, partition=partition):
            return request
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    return None


def remember_request(
        admitted, framework, *, catalog_by_name, owner_user_id: str, channel: str,
        actor: str, conversation_id: str, turn_id: str, query: str,
        target_device: str, intent_verb: str = "", request_instant: float | None = None,
        request_authority: str | None = None) -> None:
    """Tie a long job to the conversation that asked for it.

    Its notice can then name it with the person's own words, and a plain
    tool's result comes back as the answer. A request that asks for more than
    its long step keeps the plan of the turn: the rest runs when the job
    ends. A job with a plan of its own (several stages) has no single
    answer: it is remembered for its notice only, and nothing is promised. A
    scheduled job has no conversation.
    """
    if not describe_admission_start(admitted, owner_user_id=owner_user_id, channel=channel):
        return
    from durable_workloads.direct_invocation import is_intrinsically_long

    def _handed_over(step) -> bool:
        found = catalog_by_name.get(str(getattr(step, "tool", "") or ""))
        return found is not None and bool(
            is_intrinsically_long(found) or getattr(found, "lre_plan", ""))

    steps = [step for step in (getattr(framework, "steps", ()) or ())
             if str(getattr(step, "tool", "") or "") != "final_answer"]
    handed = steps if len(steps) == 1 else [
        step for step in steps if _handed_over(step)]
    if len(handed) != 1:
        return
    tool = str(getattr(handed[0], "tool", "") or "")
    executor = catalog_by_name.get(tool)
    plain_tool = executor is not None and not getattr(executor, "lre_plan", "")
    rest = len(steps) > 1 or bool(getattr(framework, "fillers", None))
    workload_id = str(admitted["workload_id"])
    plan = _ResumePlan(framework, request_authority=request_authority).to_dict() if rest and plain_tool else None
    if plan is not None and request_instant is not None:
        plan["_request_instant"] = request_instant
    recorded = remember(
        workload_id, owner_user_id=owner_user_id,
        channel=channel, actor=actor, conversation_id=conversation_id,
        turn_id=turn_id, query=query, tool=tool,
        args={**dict(getattr(handed[0], "args", None) or {}),
              "_partition_excluded": admitted.pop("_partition_excluded", {})},
        final_template=str(getattr(framework, "final_message", "") or ""),
        target_device=target_device, intent_verb=intent_verb,
        expects_answer=plain_tool,
        plan=plan)
    from messages import get as message

    said = ""
    if rest:
        # The same request delivered twice is the same job: its plan is kept.
        kept = recorded or bool(
            (origin(workload_id, owner_user_id=owner_user_id) or {}).get("plan_json"))
        if kept:
            said = message("MSG_LRE_ANSWER_WILL_FOLLOW" if channel == "telegram"
                           else "MSG_LRE_REST_WILL_FOLLOW")
        else:
            said = message("MSG_LRE_REST_NOT_KEPT")
    elif recorded and plain_tool:
        said = message("MSG_LRE_ANSWER_WILL_FOLLOW")
    if said:
        admitted["final_message_hint"] += " " + said


def origin(workload_id: str, *, owner_user_id: str) -> dict | None:
    """Who asked for this job, for the owner only; None for a scheduled one."""
    try:
        if not _path().exists():
            return None
        with _open() as connection:
            row = connection.execute(
                "SELECT * FROM origins WHERE workload_id=? AND owner_user_id=?",
                (workload_id, owner_user_id)).fetchone()
    except (sqlite3.Error, OSError) as exc:
        log.warning("lre_answers: origin not readable: %r", exc)
        return None
    return dict(row) if row is not None else None


def _open_origins(limit: int) -> list[dict]:
    if not _path().exists():
        return []
    with _open() as connection:
        return [dict(row) for row in connection.execute(
            "SELECT * FROM origins WHERE state IN (?,?,?) ORDER BY created_at LIMIT ?",
            (*_OPEN_STATES, limit))]


def _mark(workload_id: str, state: str, *, answer_turn_id: str = "") -> None:
    with _open() as connection:
        connection.execute(
            "UPDATE origins SET state=?, answer_turn_id=CASE WHEN ?='' THEN "
            "answer_turn_id ELSE ? END, settled_at=CASE WHEN ?=? THEN ? ELSE "
            "settled_at END WHERE workload_id=?",
            (state, answer_turn_id, answer_turn_id, state, DONE, time.time(),
             workload_id))


def _count_failure(entry: dict) -> bool:
    """One more failed try; True when it was the last one allowed."""
    tries = int(entry.get("failed_tries") or 0) + 1
    with _open() as connection:
        connection.execute(
            "UPDATE origins SET failed_tries=? WHERE workload_id=?",
            (tries, entry["workload_id"]))
    if tries < _MAX_FAILED_TRIES:
        return False
    log.error("lre_answers: answer of %s given up after %d tries",
              entry["workload_id"][:16], tries)
    _mark(entry["workload_id"], DONE)
    return True


def purge_owner(owner_user_id: str) -> int:
    """Forget every origin of one person (their memory is being erased)."""
    if not owner_user_id or not _path().exists():
        return 0
    with _open() as connection:
        return connection.execute(
            "DELETE FROM origins WHERE owner_user_id=?", (owner_user_id,)).rowcount


def _prune(now: float) -> None:
    with _open() as connection:
        # A job left stopped for a month is not waited for any longer.
        connection.execute(
            "UPDATE origins SET state=?, settled_at=? WHERE state IN (?,?,?) "
            "AND created_at<?", (DONE, now, *_OPEN_STATES, now - _KEEP_SETTLED_S))
        # A settled entry is kept as long as a late notice may need its name.
        connection.execute(
            "DELETE FROM origins WHERE state=? AND settled_at IS NOT NULL "
            "AND settled_at<?", (DONE, now - _KEEP_SETTLED_S))


# --- the answer -----------------------------------------------------------------

def _answer_text(entry: dict, result: dict) -> str:
    """The words the chat would have used, from the tool's own result.

    The engine composes the final message from the step it is given as
    already observed and from the template the planner wrote for this very
    request; nothing is run again."""
    from engine.executor import Executor
    from engine.types import Framework, StepRun

    def _nothing_runs(tool, args):
        raise RuntimeError(f"an answer never runs a tool again: {tool}")

    try:
        args = json.loads(entry["args_json"] or "{}")
    except ValueError:
        args = {}
    seed = StepRun(step_idx=1, tool=entry["tool"], args=args, result=result,
                   ok=True, latency_ms=0, kind="input")
    run = Executor(invoke_executor=_nothing_runs, seed_steps=[seed], catalog=[]).run(
        Framework(steps=[], final_message=entry["final_template"] or ""),
        query=entry["query"],
        runtime_ctx={
            "turn_id": "", "actor": entry["actor"], "channel": entry["channel"],
            "owner_user_id": entry["owner_user_id"],
            "user_query_raw": entry["query"],
            "conversation_id": entry["conversation_id"],
            "target_device": entry["target_device"],
        })
    return str(run.final_text or "")


def _write_turn(entry: dict, *, text: str, kind: str, result: dict | None,
                lost: str = "", run=None, turn_id: str = "", parent: str = "",
                started: float | None = None):
    """The answer as a turn of its own, linked to the request that asked.

    ``run`` is the rest of the request as the engine ran it: every step it
    observed is recorded, the long one with the job's result.

    ``lost`` says how many items the job could not handle. The turn writer
    declares them itself for the tools the chat knows how to speak about
    (its own rule, the same as in a live turn); only when it would stay
    silent is the job's count added, so the loss is said once, never twice
    and never left out."""
    from agent_runtime import StepLog, TurnLog, _apply_device_tag

    steps = []
    if result is not None:
        try:
            args = json.loads(entry["args_json"] or "{}")
        except ValueError:
            args = {}
        steps.append(StepLog(step_num=1, chosen_tool=entry["tool"],
                             resolved_args=args, result=dict(result)))
    if run is not None:
        for observed in run.steps:
            steps.append(StepLog(
                step_num=len(steps) + 1, chosen_tool=observed.tool,
                resolved_args=dict(observed.args or {}),
                result=(dict(observed.result)
                        if isinstance(observed.result, dict) else {}),
                exec_ms=observed.latency_ms,
                execution_effect=getattr(observed, "execution_effect", None)))
    now = time.time()
    last = steps[-1].result if steps and isinstance(steps[-1].result, dict) else {}
    turn = TurnLog(
        ts_start=started or now, ts_end=now,
        turn_id=turn_id or uuid.uuid4().hex[:16],
        parent_turn_id=parent or entry["turn_id"], user_query=entry["query"],
        actor=entry["actor"] or "host", channel=entry["channel"],
        owner_user_id=entry["owner_user_id"],
        conversation_id=entry["conversation_id"],
        mode="continuation", steps=steps, final_kind=kind,
        final_message=text,
        error_class=(str(last.get("error_class") or "")
                     if run is not None and kind == "error" else ""),
        # The tool's own presentation is chosen by what was asked.
        intent_verb=entry.get("intent_verb") or "",
    )
    if entry["target_device"]:
        turn.target_device = entry["target_device"]
    declared = any(s.chosen_tool == entry["tool"] and s.result.get("_list_partial_notice")
                   and s.result["_list_partial_notice"] in text for s in steps)
    if lost and not declared and not turn._collect_failure_notices():
        turn.final_message = "\n\n".join(part for part in (text, lost) if part)
    _apply_device_tag(turn)
    turn.write()
    return turn


# --- the rest of the request ---------------------------------------------------

def _fill(system, user, *, max_tokens=80, **_unused) -> str:
    """A short text the plan still has to compose, on the tier a chat turn
    uses for it; without the model the plan's own default stands."""
    try:
        from llm_router import LLMRouter
        from llm_workloads import tier_for

        reply = LLMRouter().provider(tier_for("intent.extract")).chat(
            system, user, max_tokens=max_tokens)
        return str(getattr(reply, "text", reply) or "").strip()
    except Exception as exc:  # noqa: BLE001 - the default of the plan is used
        log.warning("lre_answers: filler not composed: %r", exc)
        return ""


def _ask_before_removing(framework, entry: dict, context: dict, catalog=None):
    """After a long job nothing is deleted or moved without asking first.

    In a chat turn a few items are removed without a question, because the
    person has just asked and is looking. A job may end hours later: the
    question is asked whatever the number, with the number in it (Roberto,
    15/11/2026). The gate the chat already uses is kept; only its threshold
    and its words change."""
    from engine.dispatch import (
        _MASS_ACTION_KEY, _MASS_MUTATION_VERBS, _insert_mass_mutation_gate,
        _what_the_question_adds,
    )
    from messages import get as message

    def _words(verb, count, more=""):
        action = message(_MASS_ACTION_KEY.get(verb, "MSG_ACTION_DELETE"))
        if count is None:
            return message("MSG_CONSENT_GATE_AFTER_LONG_JOB_ANY", action=action) + more
        words = message("MSG_CONSENT_GATE_AFTER_LONG_JOB", action=action, n=count) + more
        if isinstance(count, str) and count.endswith(".@rows}"):
            # The same step, counted partition by partition: where the items
            # are, when the long step worked folder by folder. Empty otherwise.
            words += " " + count[:-len(".@rows}")] + ".@by_partition}"
        return words

    framework = _insert_mass_mutation_gate(
        framework, entry["query"], context, threshold=0, prompt_for=_words)
    steps = list(framework.steps)
    for position, step in enumerate(steps):
        args = step.args if isinstance(step.args, dict) else None
        if step.tool != "get_approval" or args is None or "guard_threshold" not in args:
            continue
        acted = next((later for later in range(position + 1, len(steps))
                      if steps[later].tool.split("_", 1)[0] in _MASS_MUTATION_VERBS), None)
        args["guard_threshold"] = 0
        if acted is not None:
            reads = steps[acted].args.get("from_step") \
                if isinstance(steps[acted].args, dict) else None
            # Which file of each group stays and any list a ceiling cut: a
            # wrong reading or a cut is seen before the yes.
            args["prompt"] = _words(
                steps[acted].tool.split("_", 1)[0], args.get("guard_count"),
                _what_the_question_adds(steps, acted, reads, catalog))
    return framework


def _removals_never_asked(framework) -> dict:
    """The steps that delete or move with no question before them in the plan.

    The gate is put in best-effort, as in a chat turn: a failure there leaves
    the plan as it was. Here the rule is «always ask», so a removal the gate
    did not come before is not run at all."""
    from engine.dispatch import _MASS_MUTATION_VERBS

    asked, unasked = False, {}
    for step in framework.steps:
        tool = str(step.tool or "")
        if tool == "get_approval":
            asked = True
        elif tool.split("_", 1)[0] in _MASS_MUTATION_VERBS:
            unasked.setdefault(tool, []).append(not asked)
            asked = False  # One question names one removal, never the rest of the plan.
    return unasked


def row_snapshot(value, owner, references, *, restore=False):
    """Replace only the exact committed list; verify its owner and digest on every reading."""
    if not references:
        return value
    with _job_store() as store:
        rows = store.read_committed_entries(owner, references)
    marker = {"_committed_entries": references}

    def replace(item):
        if item == (marker if restore else rows):
            return rows if restore else marker
        if isinstance(item, dict):
            return {key: replace(part) for key, part in item.items()}
        if isinstance(item, (list, tuple)):
            return [replace(part) for part in item]
        return item
    return replace(value)


def freeze_row_consent(framework, run, context, query, *, catalog):
    """Keep the approved plan and observations in the existing owner-bound dialog."""
    from durable_workloads.direct_invocation import build_direct_candidate, row_policy
    from frozen_plan_consent import executor_binding
    from request_action_authority import REQUEST_TEXT, request_text
    catalog = {item.name: item for item in catalog}
    bindings = {step.tool: executor_binding(catalog[step.tool])
                for step in (framework.steps if framework is not None else ())
                if step.tool in catalog and row_policy(catalog[step.tool])}
    if not bindings:
        return None
    saved = {**_ResumePlan(framework).to_dict(), "_row_bindings": bindings,
             REQUEST_TEXT: request_text(query, context),
             "_rows_replay": [[step.tool, step.result] for step in run.steps[:-1]]}
    from engine.executor import _referenced_steps, _resolve_from_step, _resolve_stepref, _resolve_runtime_placeholders
    count = max((len(step.result.get("entries", [])) for step in run.steps[:-1]), default=0)
    try:
        with _job_store() as store:
            references = store.committed_tool_results(context["owner_user_id"], context.get("workload_id", ""),
                tool=context.get("tool", ""), references=True) if context.get("workload_id") and context.get("tool") else []
        after_question = int(getattr(run.steps[-1], "step_idx", 0) or len(run.steps))
        for position, step in enumerate(saved["steps"][after_question:], start=after_question):
            if step["tool"] not in bindings:
                continue
            tool = catalog[step["tool"]]
            args = _resolve_from_step(step["args"], run.steps[:-1], consumer_schema=tool.args_schema)
            args = _resolve_runtime_placeholders(_resolve_stepref(args, run.steps[:-1], tool.args_schema), context)
            args = {key: value for key, value in args.items() if not key.startswith("_")}
            policy = row_policy(tool)
            count = len(args.get(policy["list_arg"], []))
            build_direct_candidate(tool, args, context.get("target_device") or None, policy=policy,
                                   row_references=references, owner_user_id=context["owner_user_id"])
            step["args"] = args
            if position == after_question and tool.execution_policy["effect"] != "read_only":
                from request_action_authority import bind_origin, evidence, rules_at_plan
                from request_action_roles import uncertain_roles

                request = evidence(request_text(query, context))
                with bind_origin(framework.steps[position].args, run.steps[:-1], catalog):
                    for rule in rules_at_plan(tool, args):
                        if not request.permits(rule) or any(uncertain_roles(request, rule, args, context)):
                            raise ValueError("unverified row authority")
                saved["_row_consent"] = _row_consent(tool, args, policy, context, query)
                # Freezing replaces the reference with its rows. Keep the index
                # so the resumed question can check their source again.
                sources = _referenced_steps(framework.steps[position].args, run.steps[:-1])
                if len(sources) == 1:
                    saved["_row_consent"]["source_step"] = run.steps.index(sources[0]) + 1
        saved = row_snapshot(saved, context["owner_user_id"], references)
        saved["_row_references"] = references
        encoded = json.dumps(saved, ensure_ascii=False)
        if len(encoded.encode()) > _MAX_PLAN_JSON:
            raise ValueError("approved plan is too large")
    except Exception as exc:
        from messages import get as message
        log.warning("row_consent_refused reason=%s", exc)
        _withdraw_question(context, run)
        run.final_kind, run.final_text = "error", message("MSG_ROWS_NOT_PREPARED", count=count)
        return None
    return {**{key: str(context.get(key) or "") for key in
               ("owner_user_id", "actor", "channel", "turn_id", "conversation_id", "target_device")},
            "query": query, "tool": "", "args_json": "{}", "plan_json": encoded}


def _rest_of_request(entry: dict, result: dict, *, replay=(), approved: bool = False,
                     turn_id: str, action_grant: str = ""):
    """Run the plan the request was admitted with, the long step answered by
    the job's own result. The same engine and the same checks as a chat turn.

    ``replay`` holds, in order, what the steps before a consent already
    observed: after the consent they are not run a second time."""
    import agent_runtime
    from engine.executor import Executor
    from engine.types import Framework, StepRun
    from loader import load_catalog
    from messages import get as message
    from vaglio import guard_check

    catalog = agent_runtime._engine_v2_catalog_with_builtins(
        list(load_catalog(verify=True, include_synth=True).executors.values()))
    owner, channel = entry["owner_user_id"], entry["channel"]
    context = {
        "turn_id": turn_id, "actor": entry["actor"] or "host", "channel": channel,
        "owner_user_id": owner, "user_query_raw": entry["query"],
        "conversation_id": entry["conversation_id"],
        "source_request_id": agent_runtime._opaque_source_request_id(
            f"turn:{turn_id}", owner_user_id=owner,
            conversation_id=entry["conversation_id"], channel=channel),
        "target_device": entry["target_device"] or None, "_gate_approved": approved,
        "_rows_continuation": True,
    }
    # The question is part of the plan on both runs, so the steps keep their
    # numbers: after the consent it lets the plan through instead of asking.
    saved = json.loads(entry["plan_json"])
    from request_action_authority import REFUSED, REQUEST_TEXT, RESUMED_GRANT, STALE_CONSENT
    context[REQUEST_TEXT] = saved.pop(REQUEST_TEXT, "")
    row_consent = saved.pop("_row_consent", None)
    if approved and row_consent:
        context["_row_consent"] = row_consent
    elif approved:
        context[RESUMED_GRANT] = action_grant
    path_query = saved.pop("_file_path_query", None)
    if (request_instant := saved.pop("_request_instant", None)) is not None:
        context["request_instant"] = request_instant
    if saved.pop("_row_freeze_failed", False):
        raise LookupError("the approved rows could not be frozen; no row was executed")
    from frozen_plan_consent import executor_binding
    current = {item.name: executor_binding(item) for item in catalog}
    if any(current.get(name) != binding for name, binding in saved.pop("_row_bindings", {}).items()):
        raise LookupError("approved contract changed; no row was executed")
    context["_row_references"] = saved.pop("_row_references", [])
    saved = row_snapshot(saved, owner, context["_row_references"], restore=True)
    replay = saved.pop("_rows_replay", replay)
    saved.pop("_rows_approved", None)
    from empty_folder_removal import prepare
    framework = prepare(Framework.from_dict(saved), entry["query"], catalog)
    framework = _ask_before_removing(framework, entry, {**context, "_gate_approved": False}, catalog)
    if isinstance(path_query, str):
        framework.file_path_query = path_query
    unasked = _removals_never_asked(framework)
    waiting = list(replay)
    answered = []
    observed = []
    consent_used = False

    def _not_again(tool):
        return {"ok": False, "error_class": "continuation_failed",
                "error": message("MSG_ORCH_CONTINUATION_FAILED", detail=tool)}

    def _unasked(tool):
        removals = unasked.get(tool, [])
        return removals.pop(0) if removals else False

    def _recorded(tool: str, *, peek=False) -> dict | None:
        if not waiting and tool != entry["tool"]:
            return None
        if peek:
            if tool == entry["tool"]:
                return result
            return waiting[0][1] if waiting[0][0] == tool else None
        _unasked(tool)  # Keep the gate aligned with the next removal of the same kind.
        if tool != entry["tool"]:
            name, observation = waiting.pop(0)
            if name != tool:
                waiting.clear()
                return _not_again(tool)
            observed.append((tool, dict(observation)))
            return dict(observation)
        # The job ran it, once: its result is the step's result.
        if answered:
            return _not_again(tool)
        answered.append(tool)
        # Shown as the tool declares, as when a chat turn runs it.
        shown = next((getattr(item, "presentation", None) for item in catalog
                      if getattr(item, "name", None) == tool), None)
        observed.append((tool, dict(result)))
        return {**result, "_presentation_contract": shown} if shown else dict(result)

    def _invoke(tool: str, args: dict) -> dict:
        nonlocal consent_used
        if _unasked(tool):
            # The question could not be put before this step: it does not run.
            return {"ok": False, "error_class": "continuation_failed",
                    "error_code": "unasked_removal",
                    "error": message("MSG_LRE_REMOVAL_NOT_DONE")}
        if tool == "get_approval":
            if consent_used:
                args.pop("_pre_approved", None)
            consent_used = True
        executor = next((item for item in catalog if getattr(item, "name", None) == tool), None)
        from filesystem_preflight import move_refusal, move_refusal_observation

        if refusal := move_refusal(executor, args, context):
            return move_refusal_observation(refusal)
        handed = submit_rows_for_resume(executor, args, context, framework, observed, entry["query"])
        if handed is not None:
            return handed
        value = agent_runtime.invoke_tool_by_name(
            tool, args, catalog=catalog, actor=context["actor"], channel=channel,
            owner_user_id=owner, target_device=entry["target_device"] or None,
            conversation_id=entry["conversation_id"],
            turn_id=turn_id, source_request_id=context["source_request_id"])
        observed.append((tool, value))
        return value

    run = Executor(invoke_executor=_invoke, replay_step=_recorded, llm_call_fast=_fill,
                   vaglio_guard=guard_check, catalog=catalog).run(
        framework, query=entry["query"], runtime_ctx=context)
    if run.aborted_reason in {REFUSED, STALE_CONSENT} and not run.steps:
        # A plan stopped before its first step still owes the results already
        # recorded before the stop. They are displayed without replaying a call.
        from list_outcomes import normalize

        completed = [(name, value) for name, value in replay if name != entry["tool"]]
        if result:
            completed.append((entry["tool"], normalize(result)))
        run.steps = [StepRun(step_idx=index, tool=name, args={}, result=value,
                             ok=value.get("ok") is True, latency_ms=0, kind="done")
                     for index, (name, value) in enumerate(completed, 1)]
    return run, catalog


def _consent_waits(entry: dict, run, *, turn_id: str, catalog) -> bool:
    """The rest stopped at a question: its answer resumes this very plan.

    What the steps before the question observed travels with the question,
    as a resumed chat turn carries its prior steps; the long step's result
    stays in the job, where it is read again."""
    import dialog_pending
    from engine.types import Framework

    asked = run.steps[-1].result if run.steps else {}
    proposal = next(iter(asked.get("expandable_caps") or []), {})
    sender = str(proposal.get("sender_for_state") or "")
    state = dialog_pending.load_pending(
        sender, run.gate_dialog_id, owner_user_id=entry["owner_user_id"])
    if not state:
        return False
    saved = json.loads(entry["plan_json"])
    from request_action_authority import REQUEST_TEXT, RESUMED_GRANT

    framework = Framework.from_dict(saved)
    if isinstance(path_query := saved.get("_file_path_query"), str):
        framework.file_path_query = path_query
    frozen = freeze_row_consent(framework, run, {**entry, REQUEST_TEXT: saved.get(REQUEST_TEXT, "")},
                                entry["query"], catalog=catalog)
    if run.final_kind == "error":
        return False
    before = state.get("on_complete") or {}
    state["suppress_completion_summary"] = True
    state["on_complete"] = {
        "type": RESUME_REST,
        "owner_user_id": entry["owner_user_id"],
        "workload_id": entry["workload_id"],
        "turn_id": turn_id,
        "gate_approve_value": before.get("approve_value", "approve"),
        "frozen_rows": frozen,
        RESUMED_GRANT: getattr(run, "gate_request_action_grant", ""),
        "replay": [] if frozen else [[step.tool, step.result] for step in run.steps[:-1]
                                    if step.tool != entry["tool"]],
    }
    dialog_pending.save_pending(sender, run.gate_dialog_id, state)
    return True


def _answer_with_the_rest(entry: dict, result: dict, *, lost: str = "", replay=(),
                          approved: bool = False, parent: str = "", action_grant: str = ""):
    """The answer of the whole request, as a turn linked to what asked."""
    from messages import get as message
    from request_action_authority import REFUSED, STALE_CONSENT

    import undo

    started = time.time()
    turn_id = uuid.uuid4().hex[:16]
    # Every effect of the rest, before or after a consent, is part of the
    # request: one «undo» reverses them together with the request's own.
    undo.continue_request(turn_id, undo.request_of_workload(entry.get("workload_id")) or entry["turn_id"])
    run, catalog = _rest_of_request(entry, result, replay=replay, approved=approved,
                                   turn_id=turn_id, action_grant=action_grant)
    kind, text = run.final_kind or "answer", str(run.final_text or "")
    if kind == "ask":
        # Only the runtime's consent can resume the frozen plan from here.
        consent = (run.steps and run.steps[-1].tool == "get_approval"
                   and getattr(run, "gate_dialog_id", ""))
        if not (consent and _consent_waits(entry, run, turn_id=turn_id, catalog=catalog)):
            _withdraw_question(entry, run)
            paused = run.steps[-1].result if run.steps else {}
            note = paused.get("unanswered_message") if paused.get("decision") == "needs_inputs" else None
            if run.final_kind != "error" and isinstance(note, str) and note.strip():
                kind, text = "answer", note
            else:
                kind, text = "error", run.final_text if run.final_kind == "error" else message("MSG_LRE_REST_NEEDS_YOU")
    unreplayed = None
    stopped = run.aborted_reason in {REFUSED, STALE_CONSENT}
    if kind == "error" or stopped:
        # Keep what the job found and explain what happened to the rest.
        found = next((step.result for step in run.steps
                      if step.tool == entry["tool"] and (step.ok or stopped)), None)
        if found is None and isinstance(result, dict) and result.get("ok") is True:
            # A step written before the long one failed, so the plan never
            # reached it: the job still ran, and what it found is here.
            found = result
            # The file writer needs those records as well as the message;
            # the failed continuation has no step holding them yet.
            unreplayed = result
        failed = next((step for step in reversed(run.steps) if not step.ok), None)
        unasked = stopped or (failed is not None and failed.result.get("error_code") == "unasked_removal")
        folder_removal = not stopped and unasked and failed.args.get("empty_only") is True
        if folder_removal:
            from engine.dispatch import _MASS_ACTION_KEY
            action = message(_MASS_ACTION_KEY.get(failed.tool.partition("_")[0], "MSG_ACTION_DELETE"))
            text = message("MSG_LRE_FOLDER_REMOVAL_NOT_DONE", action=action)
        elif not text and failed is not None:
            text = failed.result.get("error") or message("MSG_LRE_REST_FAILED")
        if found is not None:
            from partitioned_runs import notice, is_partitioned
            from record_dates import date_exclusion_notice
            status = "" if folder_removal else message(
                "MSG_LRE_REST_NOT_DONE" if unasked else "MSG_LRE_REST_FAILED")
            if stopped and found.get("_list_partial_notice"):
                found_text = found["_list_partial_notice"]
                status = message("MSG_LIST_STOPS_PLAN")
            elif is_partitioned(found):
                found_text = "\n\n".join(part for part in (date_exclusion_notice([found]), notice(found)) if part)
            else:
                found_text = _answer_text({**entry, "final_template": "${step1.@table}"}, found)
            text = "\n\n".join(part for part in (found_text, status, text) if part)
    from durable_workloads.direct_invocation import row_policy
    tool = next((tool for tool in catalog if tool.name == entry["tool"] and row_policy(tool)), None)
    if tool and tool.execution_policy["effect"] != "read_only" and type(result.get("ok_count")) is int:
        if result.get("ok") and kind == "error" and failed is not None and failed.result.get("error_code") == "unasked_removal":
            kind = "answer"
        receipt = message("MSG_LIST_PARTIAL", done=result["ok_count"],
                          total=result["ok_count"] + result.get("fail_count", 0))
        text = "\n\n".join((receipt, text)) if not text.startswith(receipt) else text
    return _write_turn(entry, text=text, kind=kind, result=unreplayed, lost=lost,
                       run=run, turn_id=turn_id, parent=parent, started=started)


def _withdraw_question(entry: dict, run) -> None:
    """A question that cannot be answered usefully does not stay open."""
    import dialog_pending

    asked = (run.steps[-1].result if run.steps else None) or {}
    for proposal in asked.get("expandable_caps") or ():
        try:
            dialog_pending.cancel_pending(
                str(proposal.get("sender_for_state") or ""),
                str(proposal.get("dialog_id") or ""),
                owner_user_id=entry["owner_user_id"])
        except Exception as exc:  # noqa: BLE001 - it expires by itself
            log.warning("lre_answers: question not withdrawn: %r", exc)


def _job_store():
    """The store of the long jobs, opened for one short reading."""
    from durable_workloads.storage import DurableWorkloadStore

    return DurableWorkloadStore.open()


# What the units of a job asked for several partitions may add up to when
# they are read back together; beyond it the partitions not read are named.
_MAX_JOINED_BYTES = 64 * 1024 * 1024


def _partition_policy(tool: str, payloads) -> dict:
    """The partition the tool declares now, or what its own results say."""
    import partitioned_runs
    from loader import load_catalog

    try:
        declared = partitioned_runs.policy_of(
            load_catalog(verify=True, include_synth=True).executors.get(tool))
    except Exception as exc:  # noqa: BLE001 - the results still say enough to join them
        log.info("lre_answers: no partition declared for %s: %r", tool, exc)
        declared = None
    if declared is not None:
        return declared
    said = next((item for item in payloads if isinstance(item, dict)), {})
    return {"arg": str(said.get("partition_arg") or ""), "list_arg": "",
            "kind": "directory", "sums": (),
            "union": str(said.get("partition_union") or "separate")}


def _joined_partitions(entry: dict, store) -> dict | None:
    """The one result of a job that ran its tool once per partition.

    None for any other job. The units answer in no order and each for its own
    partition: they are joined in the order the job was admitted with, and a
    partition nobody answered for is a failed one with its reason, never an
    absent one (§2.8)."""
    import partitioned_runs
    from durable_workloads.partitioned_invocation import (
        EXECUTE_STAGE, PARTITIONS_STAGE,
    )
    from messages import get as message

    owner, job = entry["owner_user_id"], entry["workload_id"]
    listed, _whole = store.committed_stage_results(
        owner, job, stage_key=PARTITIONS_STAGE, limit=1, max_bytes=_MAX_PLAN_JSON * 8)
    order = [row["partition"] for row in (listed[0].get("entries") or ())
             if isinstance(row, dict) and isinstance(row.get("partition"), str)
             ] if listed and isinstance(listed[0], dict) else []
    if not order:
        return None
    payloads, complete = store.committed_stage_results(
        owner, job, stage_key=EXECUTE_STAGE, limit=min(1024, len(order)),
        max_bytes=_MAX_JOINED_BYTES)
    code = "ERR_PARTITION_UNANSWERED" if complete else "ERR_PARTITION_RESULT_TOO_LARGE"
    # The words of the units speak of one folder each: said again of all.
    for payload in payloads:
        if isinstance(payload, dict):
            payload.pop("partial_reason", None)
    joined = partitioned_runs.combine(
        _partition_policy(entry["tool"], payloads), payloads, order=order,
        sizes={row["partition"]: len(row["rows"]) for row in listed[0]["entries"] if "rows" in row},
        unanswered={"error_class": "resource_unavailable", "error_code": code,
                    "error": message(code)})
    if any("rows" in block for block in listed[0]["entries"]):
        # Blocks are execution units. Human folders come from the frozen observations.
        saved = json.loads(entry.get("plan_json") or "{}")
        saved = row_snapshot(saved, owner, saved.get("_row_references", []), restore=True)
        folders = {row["path"]: row["partition"]
                   for _, value in saved.get("_rows_replay", [])
                   for row in value.get("entries", [])
                   if isinstance(row, dict) and row.get("path") and row.get("partition")}
        rows = joined.get("results", joined.get("entries", []))
        from server_filesystem import place
        done = Counter(place(owner, row.get("src", row.get("path"))) for row in rows
                       if row.get("ok") is not False and (row.get("src") or row.get("path")))
        operation = next((part["operation"] for part in joined["partitions"] if part.get("operation")), None)
        summaries = {}
        for block in listed[0]["entries"]:
            for row in block.get("rows", []):
                path = row.get("path") if isinstance(row, dict) else None
                if not path:
                    continue
                folder = folders.get(path) or row.get("partition") or str(Path(path).parent)
                summary = summaries.setdefault(folder, {"partition": folder, "ok": True,
                    "operation": operation, "count": 0, "fail_count": 0})
                identity = place(owner, path)
                succeeded = done[identity] > 0
                summary["count" if succeeded else "fail_count"] += 1
                done[identity] -= succeeded
        joined["partitions"] = list(summaries.values())
        for row in rows + joined.get("failed", []):
            if row.get("path") == row.get("partition"):
                row.pop("path", None)
            row.pop("partition", None)
    return partitioned_runs.with_partial_reason(joined)


def _job_results(entry: dict, store) -> list[dict]:
    """What the long step of a request gave: one result when the job has an
    answer. A tool asked for several partitions committed one result for
    each, joined here into the one the step would have given in a turn."""
    args = json.loads(entry.get("args_json") or "{}")
    joined = _joined_partitions(entry, store)
    if joined is not None:
        excluded = args.get("_partition_excluded") or next((value["excluded_files"]
            for _, value in json.loads(entry.get("plan_json") or "{}").get("_rows_replay", [])
            if value.get("excluded_files")), {})
        return [{**joined, "excluded_files": excluded}]
    return store.committed_tool_results(
        entry["owner_user_id"], entry["workload_id"], tool=entry["tool"])


def _rest_owner(entry: dict) -> str:
    from devices import NO_OWNER
    from messages import get as message
    from person_files import root

    owner = entry.get("owner_user_id")
    # The origin carries the authenticated account. A channel actor cannot
    # restore it, and normalizing a malformed ID could name another account.
    if (not isinstance(owner, str) or owner in {NO_OWNER, root(None).name}
            or root(owner).name != owner):
        raise LookupError(message("MSG_LRE_REST_OWNER_MISSING"))
    return owner


def resume_after_consent(on_complete: dict, values: dict):
    """The person answered the question asked after a long job.

    Return the written turn and any alternate delivery route after a yes.
    A no leaves the rest of the request untouched."""
    from request_action_authority import RESUMED_GRANT

    approve = on_complete.get("gate_approve_value", "approve")
    if next(iter((values or {}).values()), None) != approve:
        return None, ""
    owner = _rest_owner(on_complete)
    entry = on_complete.get("frozen_rows") or origin(
        str(on_complete.get("workload_id") or ""), owner_user_id=owner)
    if not entry or not entry.get("plan_json"):
        raise LookupError("the request of this question is no longer kept")
    if _rest_owner(entry) != owner:
        raise LookupError("approved plan owner changed")
    parent = str(on_complete.get("turn_id") or "")
    if on_complete.get("frozen_rows"):
        turn = _answer_with_the_rest(entry, {}, approved=True, parent=parent)
    else:
        with _job_store() as store:
            results = _job_results(entry, store)
        if len(results) != 1:
            raise LookupError("the result of the long job is no longer kept")
        replay = [(str(tool), dict(observation)) for tool, observation
                  in (on_complete.get("replay") or ())]
        turn = _answer_with_the_rest(entry, results[0], replay=replay, approved=True,
                                    parent=parent, action_grant=on_complete.get(RESUMED_GRANT, ""))
    if turn.final_kind == "ask" and not _page_can_answer(entry):
        return _deliver_alternate_question(entry, turn)
    return turn, ""


def _bounded_for_chat(text: str) -> str:
    """The beginning of a long answer, with the cut declared."""
    if len(text) <= _MAX_PUSHED_CHAT_CHARS:
        return text
    from markdown_limits import omitted_items_notice, prefix
    from messages import get as message

    head, omitted = prefix(text, _MAX_PUSHED_CHAT_CHARS)
    return "\n\n".join(filter(None, (head, omitted_items_notice(omitted),
        message("MSG_LRE_ANSWER_CUT", shown=len(head), total=len(text)))))


def _show_in_open_pages(entry: dict, completion, *, conversation_id: str = "",
                        on_miss=None) -> bool:
    """Show it in the person's open pages, optionally in one conversation."""
    import active_sessions

    scope = {"conversation_id": conversation_id} if conversation_id else {}
    if on_miss is not None:
        scope["on_miss"] = on_miss
    elif not active_sessions.listening_pages(entry["owner_user_id"], **scope):
        return False
    from concurrent.futures import Future

    from orchestration import _consegna_esito_tardivo
    from turn_events import TurnEventLog

    settled: Future = Future()
    settled.set_result(completion)
    _consegna_esito_tardivo(
        settled, channel="http", owner_user_id=entry["owner_user_id"],
        executor=entry["tool"], loop=TurnEventLog.get().bound_loop(), **scope)
    return True


def deliver_web_notice(*, owner_user_id: str, event_key: str, text: str,
                       notice: dict) -> None:
    """Write one turn in the person's latest browser conversation and wake it."""
    import hashlib

    import active_sessions
    import config as C
    from agent_runtime import TurnLog
    from orchestration import CompletionResult
    from turn_feedback import _load_turn

    conversation_id = next((
        session["conversation_id"]
        for session in active_sessions.list_sessions_for_user(owner_user_id)
        if session["channel"] == "http" and session.get("conversation_id")
    ), "")
    if not conversation_id:
        return  # The producer retries while the question is open.
    turn_id = hashlib.sha256(f"notice:{owner_user_id}:{event_key}".encode()).hexdigest()[:16]
    with C.private_file_lock(Path(C.PATH_USER_STATE) / "web_notice.lock"):
        if _load_turn(turn_id) is not None:
            return
        now = time.time()
        TurnLog(ts_start=now, ts_end=now, turn_id=turn_id, user_query="",
                actor="host", channel="http", owner_user_id=owner_user_id,
                conversation_id=conversation_id, mode="continuation",
                final_kind="answer", final_message=text, notice=notice).write()
    _show_in_open_pages({"owner_user_id": owner_user_id, "tool": ""},
                        CompletionResult(text=text, turn_id=turn_id,
                                         conversation_id=conversation_id))


def _at_the_page(owner_user_id: str) -> bool:
    import person_activity

    idle = person_activity.seconds_since_web_request(owner_user_id)
    return idle is not None and idle < _AT_THE_PAGE_S


def _send_to_telegram(entry: dict, text: str, *, buttons=None, question=None) -> str:
    """Defer plain notices when Telegram is unavailable. A consent needs its buttons."""
    from channels import OutboundMessage
    from channels.telegram import TelegramChannel
    from durable_workloads.events import resolve_telegram_recipient

    try:
        # Resolved now: the chat may have been unpaired while the job ran.
        recipient = resolve_telegram_recipient(entry["owner_user_id"])
        if not recipient:
            return "unpaired"
        reply = TelegramChannel().send(
            recipient, OutboundMessage(text=text, buttons=buttons))
        if question and isinstance(reply, dict):
            message_id = reply.get("inline_message_id")
            if message_id is not None:
                _remember_telegram_buttons(entry["owner_user_id"], question,
                                           str(recipient), str(message_id))
        if question:
            return "sent" if isinstance(reply, dict) and reply.get("ok") is True else "unavailable"
        if not (isinstance(reply, dict) and reply.get("ok") is False):
            return "sent"
    except Exception as exc:  # noqa: BLE001 - the answer must not be lost
        log.warning("lre_answers: telegram send failed: %r", exc)
    if question:
        return "unavailable"
    # Not lost: it opens the person's next message in that chat.
    import user_notices

    user_notices.append("telegram", entry["actor"], text,
                        owner_user_id=entry["owner_user_id"])
    return "deferred"


def _remember_telegram_buttons(owner: str, question: dict, recipient: str,
                               message_id: str) -> None:
    import dialog_pending

    try:
        kept = dialog_pending.remember_telegram_question(
            question["sender_for_state"], question["dialog_id"], owner_user_id=owner,
            recipient=recipient, message_id=message_id)
        if not kept:  # The answer can arrive before Telegram's delivery receipt.
            _remove_telegram_buttons(owner, recipient, message_id)
    except Exception:  # noqa: BLE001 - a delivered question stays usable
        log.exception("lre_answers: Telegram buttons could not be recorded")


def _remove_telegram_buttons(owner: str, recipient: str, message_id: str) -> None:
    from channels.telegram import TelegramChannel
    from durable_workloads.events import resolve_telegram_recipient

    if resolve_telegram_recipient(owner) == recipient:
        TelegramChannel().remove_inline_buttons(chat_id=recipient, message_id=message_id)


def close_telegram_question(state: dict) -> None:
    target = state.get("telegram_question") or {}
    if isinstance(target, dict) and target.get("recipient") and target.get("message_id"):
        try:
            _remove_telegram_buttons(state["owner_user_id"], target["recipient"],
                                     target["message_id"])
        except Exception:  # noqa: BLE001 - the answer has already been saved
            log.exception("lre_answers: Telegram buttons could not be removed")


def _send_files_to_telegram(entry: dict, turn, *, server_outputs_only: bool = False) -> int:
    """The files of the answer as documents, after its text: a link of the
    web chat is of no use in a Telegram chat. Best effort, each on its own."""
    from channels.telegram import TelegramChannel
    from durable_workloads.events import resolve_telegram_recipient

    allowed_paths = None
    if server_outputs_only:
        # A device result names files on that device. Upload only files
        # observed as server outputs of the replay.
        from agent_runtime import _derive_file_attachments

        allowed_paths = set()
        for step in turn.steps:
            result = step.result if isinstance(step.result, dict) else {}
            if not result.get("ok") or result.get("_remote") or result.get("_ran_on_device"):
                continue
            declared = result.get("attachments")
            local = declared if isinstance(declared, list) else []
            local = local + _derive_file_attachments(step.chosen_tool, result)
            allowed_paths.update(item["path"] for item in local
                                 if isinstance(item, dict) and isinstance(item.get("path"), str))
    sent = 0
    for item in getattr(turn, "attachments", None) or []:
        if not (isinstance(item, dict) and item.get("kind") == "file" and item.get("path")):
            continue
        if allowed_paths is not None and item["path"] not in allowed_paths:
            continue
        try:
            recipient = resolve_telegram_recipient(entry["owner_user_id"])
            reply = recipient and TelegramChannel().send_document(
                chat_id=recipient, path=item["path"], basename=item.get("basename"),
                caption=item.get("basename"))
            sent += bool(isinstance(reply, dict) and reply.get("ok"))
        except Exception as exc:  # noqa: BLE001 - the text already arrived
            log.warning("lre_answers: telegram document not sent: %r", exc)
    return sent


def _question_for_telegram(entry: dict, turn, text: str):
    """What a turn that ends with a question becomes in a Telegram chat.

    Asked there, it carries its answers as buttons. Asked in the web chat,
    its form lives in that conversation: the text says so, because a
    consent is given where everything about it can be seen."""
    import re

    asked = (turn.steps[-1].result if getattr(turn, "steps", None) else None) or {}
    proposal = next(iter(asked.get("expandable_caps") or []), None)
    if getattr(turn, "final_kind", "") != "ask" or not isinstance(proposal, dict):
        return text, None
    text = re.sub(r"\s*INLINE_FORM:\S+", "", text).strip()
    if entry["channel"] != "telegram":
        from messages import get as message

        return "\n\n".join((text, message("MSG_LRE_CONSENT_IN_PAGE"))), None
    from channels.inline_ui import keyboard_for_proposal

    buttons, _preview = keyboard_for_proposal(
        proposal, sender_candidates=[str(proposal.get("sender_for_state") or "")],
        owner_user_id=entry["owner_user_id"], turn_id=turn.turn_id)
    return text, buttons


def _page_can_answer(entry: dict) -> bool:
    import active_sessions

    if entry["channel"] != "http":
        return False
    try:
        return active_sessions.conversation_for_user(
            entry["conversation_id"], entry["owner_user_id"], "http") is not None
    except (OSError, sqlite3.Error):
        log.exception("lre_answers: could not check the question's conversation")
        return False


def _deliver_alternate_question(entry: dict, turn, *, title: str = "") -> tuple[object, str]:
    """Deliver a saved consent where it can be answered, or close it."""
    import re

    import dialog_pending
    from channels.inline_ui import keyboard_for_proposal
    from messages import get as message
    from orchestration import _completion_from_turnlog

    proposal = turn.steps[-1].result["expandable_caps"][0]
    sender, dialog_id = proposal["sender_for_state"], proposal["dialog_id"]
    owner = entry["owner_user_id"]
    state = dialog_pending.load_pending(sender, dialog_id, owner_user_id=owner)
    if (state and not state.get("form_only") and not state.get("cancelled")
            and not state.get("completed") and not dialog_pending.is_expired(state)
            and (state.get("on_complete") or {}).get("type") == RESUME_REST):
        buttons, _ = keyboard_for_proposal({**proposal, "fmt": "telegram_inline"},
                                          sender_candidates=[sender], owner_user_id=owner)
        if buttons:
            completion = _completion_from_turnlog(turn)
            text = _bounded_for_chat(re.sub(r"\s*INLINE_FORM:\S+", "", completion.text).strip())
            told = _send_to_telegram(entry, "\n\n".join(filter(None, (title, text))),
                                     buttons=buttons, question=proposal)
            if told == "sent":
                _send_files_to_telegram(entry, turn)
                return turn, "telegram"
    cancelled = dialog_pending.cancel_pending(sender, dialog_id, owner_user_id=owner,
                                               only_unanswered=True)
    latest = dialog_pending.load_pending(sender, dialog_id, owner_user_id=owner) or {}
    if not cancelled and latest.get("completed"):
        return turn, "recorded"
    close_telegram_question(latest)
    closed = _write_turn(entry, text=message("MSG_LRE_CONSENT_NO_DESTINATION"),
                         kind="error", result=None, parent=turn.turn_id)
    return closed, ""


def _push_turn_to_telegram(entry: dict, turn, completion, title: str, *,
                           server_outputs_only: bool = False) -> str:
    text, buttons = _question_for_telegram(entry, turn, _bounded_for_chat(completion.text))
    told = _send_to_telegram(entry, "\n\n".join(part for part in (title, text) if part), buttons=buttons)
    if told == "sent":
        _send_files_to_telegram(entry, turn, server_outputs_only=server_outputs_only)
    return told


def _push(entry: dict, turn, *, title: str = "", also_telegram: bool = False,
          origin_only: bool = False) -> str:
    """Put what was written in front of the person, where they are now.

    A request made in the web chat is shown in the person's open pages. It
    also goes to their Telegram chat unless they are at the page: asking
    them to come back and look is what fails (the same reason a question
    that waits for the person is pushed). A request made on Telegram is
    answered there. ``title`` heads the Telegram text when the text does not
    name the job by itself. Page timers set ``also_telegram`` even when the
    person is at the page. It may arrive long after the request, or in a
    chat where the request was never written. With ``origin_only``, Telegram
    is the fallback when the original conversation's stream receives nothing.
    """
    from orchestration import _completion_from_turnlog

    completion = _completion_from_turnlog(turn)
    asked_on_the_web = entry["channel"] == "http"
    if asked_on_the_web and getattr(turn, "final_kind", "") == "ask":
        completion.conversation_id = entry.get("conversation_id", "")
    in_page = False
    if asked_on_the_web:
        try:
            if origin_only:
                _show_in_open_pages(entry, completion, conversation_id=entry["conversation_id"],
                                    on_miss=lambda: _push_turn_to_telegram(
                                        entry, turn, completion, title, server_outputs_only=True))
                return "recorded"
            in_page = _show_in_open_pages(entry, completion)
        except Exception:  # noqa: BLE001 - then it goes the other way
            log.exception("lre_answers: open pages of %s not reached",
                          entry["workload_id"][:16])
    if in_page and not also_telegram and _at_the_page(entry["owner_user_id"]):
        return "page"
    if not asked_on_the_web and entry["channel"] != "telegram":
        return "recorded"
    told = _push_turn_to_telegram(entry, turn, completion, title, server_outputs_only=origin_only)
    if told == "sent":
        return "telegram"
    if in_page:
        return "page"
    if entry["channel"] == "telegram":
        return "telegram_" + told
    # Asked in the web chat, no page open, no Telegram chat to write to: the
    # answer waits in the conversation, where the page shows it when opened.
    return "recorded"


def deliver_returned_device_turn(turn, *, reference: str, tool: str = "") -> str:
    """Deliver a saved HTTP turn to its origin, with the usual Telegram fallback."""
    entry = {"owner_user_id": turn.owner_user_id, "actor": turn.actor,
             "channel": "http", "conversation_id": turn.conversation_id,
             "workload_id": reference, "tool": tool}
    return _push(entry, turn, origin_only=True)


def deliver_device_notice(*, owner_user_id: str, actor: str, conversation_id: str,
                          parent_turn_id: str, reference: str, tool: str, text: str) -> bool:
    """Record an ordinary late notice in the authenticated original chat."""
    from active_sessions import conversation_for_user

    if not conversation_id and parent_turn_id:
        # Older queued invocations have only the origin turn in signed data.
        from turn_feedback import _load_turn
        parent = _load_turn(parent_turn_id) or {}
        if parent.get("owner_user_id") == owner_user_id and parent.get("channel") == "http":
            conversation_id = parent.get("conversation_id") or ""
    if not conversation_id:
        return False

    def queue_telegram_notice():
        # Acknowledge the signed result without waiting for Telegram.
        import user_notices
        from users import get_user

        recipient = get_user(owner_user_id)
        if recipient:
            user_notices.append("telegram", recipient["name"], text, owner_user_id=owner_user_id)

    if not conversation_for_user(conversation_id, owner_user_id, "http"):
        queue_telegram_notice()
        return True
    entry = {"owner_user_id": owner_user_id, "actor": actor, "channel": "http",
             "conversation_id": conversation_id, "turn_id": parent_turn_id,
             "query": "", "target_device": "", "tool": tool, "workload_id": reference}
    turn = _write_turn(entry, text=text, kind="answer", result=None)
    from orchestration import _completion_from_turnlog

    _show_in_open_pages(entry, _completion_from_turnlog(turn), conversation_id=conversation_id,
                        on_miss=queue_telegram_notice)
    return True


def _tell_outcome(entry: dict, store, state) -> str:
    """Say how the job ended, when there is no answer of its own to give."""
    from durable_workloads.events import ended_notice
    from durable_workloads.models import WorkloadState

    text = ended_notice(store, entry["owner_user_id"], entry["workload_id"],
                        state=state, origin=entry)
    if entry.get("plan_json") and state is not WorkloadState.NEEDS_ATTENTION:
        # The request asked for more than the job: say that it was not done.
        from messages import get as message

        text = "\n\n".join(part for part in (
            text, message("MSG_LRE_REST_NOT_DONE")) if part)
    stopped = state in (WorkloadState.NEEDS_ATTENTION, WorkloadState.FAILED)
    import undo
    if stopped and undo.request_of_workload(entry["workload_id"]):
        from messages import get as message
        done, uncertain = undo.stopped_row_counts(entry["workload_id"])
        text += "\n\n" + message("MSG_LRE_STOPPED_ROWS", done=done, uncertain=uncertain)
    turn = _write_turn(entry, text=text, kind="error" if stopped else "answer",
                       result=None)
    # In attention the job may still be resumed and end: the answer is due.
    _mark(entry["workload_id"],
          ATTENTION if state is WorkloadState.NEEDS_ATTENTION else DONE,
          answer_turn_id=turn.turn_id)
    return _push(entry, turn)


def _deliver_one(entry: dict, store) -> str:
    from durable_workloads.events import lost_items_note, request_title
    from durable_workloads.models import WorkloadState

    if entry.get("plan_json"):
        try:
            _rest_owner(entry)
        except LookupError as exc:
            # There is no authenticated recipient for this origin.
            log.warning("lre_answers: %s (%s)", exc, entry["workload_id"][:16])
            _mark(entry["workload_id"], DONE)
            return "error:missing_owner"
    if entry["state"] == CONTINUING:
        if entry["workload_id"] in _AT_WORK:
            return "working"
        return _tell_interrupted(entry)
    try:
        state = store.get_workload(entry["owner_user_id"], entry["workload_id"]).state
    except Exception as exc:  # noqa: BLE001 - a job removed from the store has no answer
        log.info("lre_answers: job %s is gone: %r", entry["workload_id"][:16], exc)
        _mark(entry["workload_id"], DONE)
        return "gone"
    if state in (WorkloadState.COMPLETED, WorkloadState.COMPLETED_WITH_ERRORS):
        results = _job_results(entry, store)
        if len(results) != 1:
            # Not the single answer of a plain tool. Its notice was silenced
            # because an answer was due: how it ended is said all the same.
            return _tell_outcome(entry, store, state)
        # Partly done is done, with the rest declared.
        lost = (lost_items_note(store, entry["owner_user_id"], entry["workload_id"])
                if state is WorkloadState.COMPLETED_WITH_ERRORS else "")
        if entry.get("plan_json"):
            # The rest runs once: a pass that dies half way is told, not redone.
            _mark(entry["workload_id"], CONTINUING)
            _AT_WORK.add(entry["workload_id"])

            def answer_and_push():
                # Completion binds the turn to the current Monitor segment:
                # keep delivery inside the resumed turn, before restoring
                # the scheduler's surrounding context.
                turn = _answer_with_the_rest(entry, results[0], lost=lost)
                _mark(entry["workload_id"], DONE, answer_turn_id=turn.turn_id)
                title = request_title(entry)
                if turn.final_kind == "ask" and not _page_can_answer(entry):
                    closed, where = _deliver_alternate_question(entry, turn, title=title)
                    if closed is not turn:
                        _mark(entry["workload_id"], DONE, answer_turn_id=closed.turn_id)
                    return where or _push(entry, closed, title=title)
                return _push(entry, turn, title=title)

            try:
                return _as_a_turn_of(entry, answer_and_push)
            finally:
                _AT_WORK.discard(entry["workload_id"])
        else:
            turn = _write_turn(entry, text=_answer_text(entry, results[0]),
                               kind="answer", result=results[0], lost=lost)
        _mark(entry["workload_id"], DONE, answer_turn_id=turn.turn_id)
        return _push(entry, turn, title=request_title(entry))
    if state is WorkloadState.CANCELLED:
        # Stopped by the person in the page: they know.
        _mark(entry["workload_id"], DONE)
        return "cancelled"
    stopped = state in (WorkloadState.NEEDS_ATTENTION, WorkloadState.FAILED)
    if not stopped or (state is WorkloadState.NEEDS_ATTENTION
                       and entry["state"] == ATTENTION):
        return "working"
    return _tell_outcome(entry, store, state)


def _as_a_turn_of(entry: dict, work):
    """Run ``work`` under what a chat turn of this person holds: their
    lease (nothing runs for someone being erased) and their own segment in
    the Monitor."""
    from monitor_capture import segment_scope
    from user_lifecycle import owner_session

    owner = entry["owner_user_id"]
    with owner_session(owner), segment_scope(
            independent=True, owner_id=owner, channel=entry["channel"]):
        return work()


def _tell_interrupted(entry: dict) -> str:
    """The rest of the request was running when the service stopped. What it
    had done is not known here, so nothing is run a second time: it is said."""
    from messages import get as message

    turn = _write_turn(entry, text=message("MSG_LRE_REST_INTERRUPTED"),
                       kind="error", result=None)
    _mark(entry["workload_id"], DONE, answer_turn_id=turn.turn_id)
    return _push(entry, turn)


def _tell_given_up(entry: dict, store) -> str:
    """The answer could not be composed: how the job ended is said instead.

    Its notice was silenced because an answer was due; leaving it at that
    would be a job that ends and nobody is told (§2.8)."""
    try:
        state = store.get_workload(entry["owner_user_id"], entry["workload_id"]).state
        return _tell_outcome(entry, store, state)
    except Exception:  # noqa: BLE001 - nothing more can be tried for this one
        log.exception("lre_answers: outcome of %s not told", entry["workload_id"][:16])
        return "given_up"


def deliver_ready(*, limit: int = 20, open_store=None) -> dict:
    """Deliver the answers of the jobs that ended. One pass, bounded.

    Without an answer waiting nothing is opened or read."""
    entries = _open_origins(limit)
    outcome = {"ok": True, "open": len(entries), "delivered": 0, "details": []}
    if not entries:
        return outcome
    with (open_store or _job_store)() as store:
        for entry in entries:
            try:
                result = _deliver_one(entry, store)
            except Exception as exc:  # noqa: BLE001 - one answer never holds the others
                log.exception("lre_answers: answer of %s failed", entry["workload_id"][:16])
                result = f"error:{type(exc).__name__}"
                if _count_failure(entry):
                    result = _tell_given_up(entry, store)
            if result not in {"working"}:
                outcome["details"].append(
                    {"workload": entry["workload_id"][:16], "result": result})
            if result in {"page", "telegram", "recorded"}:
                outcome["delivered"] += 1
    _prune(time.time())
    return outcome
