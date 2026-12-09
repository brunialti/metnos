"""Planner-visible, domain-neutral admission boundary for LRE."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
import hashlib
import json
import logging
import os
import re
import time

from durable_runtime_registry import (
    ADMISSION_NAMES, default_runtime_registry, invocation_plan_adapter,
)
from durable_workloads.admission import (
    SubmissionResult,
    submit_candidate,
    submit_registered_local_sources,
)
from durable_workloads.direct_invocation import (
    DirectInvocationUnsupported,
    build_direct_candidate,
    contract_refusal,
    is_intrinsically_long,
    row_policy,
    references_runtime,
    references_step,
)
from durable_workloads.schema import MAX_PLAN_JSON_BYTES, digest_json
from durable_workloads.source_authority import SourceAuthority
from durable_workloads.models import WorkloadState
from durable_workloads.storage import (
    DurableWorkloadStore,
    IdempotencyConflictError,
)
from lre_config import (
    feature_configuration_lock,
    read_feature_configuration,
)
from messages import get as _msg
from partitioned_runs import PartitionRefusal


log = logging.getLogger("metnos.lre_submission")
_TURN_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_MAX_PATH_BYTES = 32_768
_MAX_REQUEST_ID_BYTES = 512
_READINESS_ERROR_CODES = {
    "configuration_invalid": "ERR_LRE_CONFIG_INVALID",
    "feature_disabled": "ERR_LRE_DISABLED",
    "worker_unavailable": "ERR_LRE_WORKER_UNAVAILABLE",
}


START_LRE_TOOL = {
    "type": "function",
    "function": {
        "name": "start_lre",
        "description": (
            "Ingresso tecnico di compatibilità per avviare un piano LRE già "
            "registrato su sorgenti locali. Il normale motore affida invece "
            "automaticamente a LRE le azioni lunghe ammissibili. Non usare "
            "questo strumento per scegliere se un’attività debba usare LRE."
        ),
        "parameters": {
            "type": "object",
            "required": ["profile", "paths"],
            "properties": {
                "profile": {
                    "type": "string",
                    "enum": list(ADMISSION_NAMES),
                    "description": "Profilo LRE registrato adatto al risultato richiesto.",
                },
                "paths": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 1024,
                    "items": {"type": "string"},
                    "description": (
                        "File o cartelle locali, espressi con percorsi assoluti."
                    ),
                },
            },
        },
    },
}


def _failure(code: str, *, error_class: str) -> dict:
    return {
        "ok": False,
        "error": _msg(code),
        "error_code": code,
        "error_class": error_class,
    }


def _require_ready() -> None:
    configuration = read_feature_configuration()
    if not configuration.valid:
        raise RuntimeError("configuration_invalid")
    if not configuration.enabled:
        raise RuntimeError("feature_disabled")
    from durable_workloads.service import health_snapshot

    health = health_snapshot()
    if not (
        health.get("state") == "ready"
        and health.get("enabled") is True
        and health.get("worker_available") is True
    ):
        raise RuntimeError("worker_unavailable")


@contextmanager
def _admission_boundary():
    with feature_configuration_lock():
        _require_ready()
        yield


def _paths(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= 1024:
        raise ValueError("paths must contain 1..1024 entries")
    selected: list[str] = []
    for raw in value:
        if not isinstance(raw, str) or not raw or "\x00" in raw:
            raise ValueError("path is invalid")
        if not os.path.isabs(raw):
            raise ValueError("path must be absolute")
        path = os.path.abspath(raw)
        if len(os.fsencode(path)) > _MAX_PATH_BYTES:
            raise ValueError("path is outside the admission boundary")
        selected.append(path)
    return tuple(selected)


def _roots_digest(paths: tuple[str, ...]) -> str:
    payload = json.dumps(paths, ensure_ascii=False, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(
        b"metnos:lre-source-roots:1\x00" + payload.encode("utf-8")
    ).hexdigest()


def _request_key(source_request_id: object, turn_id: str) -> str:
    value = source_request_id or f"turn:{turn_id}"
    if (
        not isinstance(value, str)
        or not value
        or "\x00" in value
        or len(value.encode("utf-8")) > _MAX_REQUEST_ID_BYTES
    ):
        raise ValueError("source request identity is invalid")
    digest = hashlib.sha256(
        b"metnos:lre-submission:1\x00" + value.encode("utf-8")
    ).hexdigest()
    return f"lre:{digest}"


def _receipt(store: DurableWorkloadStore, result) -> dict:
    try:
        summary = store.execution_summary(
            result.workload.owner_user_id,
            result.workload.workload_id,
        )
    except Exception as exc:
        # Admission is already durable. A projection failure must never turn
        # its receipt into the false claim that nothing started.
        log.warning(
            "lre_submission_summary_unavailable type=%s",
            type(exc).__name__,
        )
        summary = None

    revision = result.revision
    workload = result.workload
    status_url = "/admin/lre"
    stages = summary["stages"] if summary is not None else []
    limits = summary["budget"] if summary is not None else {}
    response = {
        "ok": True,
        "decision": "accepted",
        "workload_id": workload.workload_id,
        "revision_id": revision.revision_id if revision is not None else None,
        "state": workload.state.value,
        "expected_sources": (
            revision.expected_source_count if revision is not None else 0
        ),
        "status_url": status_url,
        "final_message_hint": _msg(
            (
                "MSG_LRE_SUBMITTED_WITH_SUMMARY"
                if summary is not None and revision is not None
                and revision.expected_source_count > 0 else "MSG_LRE_SUBMITTED"
            ),
            workload_id=workload.workload_id,
            source_count=(
                revision.expected_source_count if revision is not None else 0
            ),
            stage_count=len(stages),
            max_concurrency=limits.get("max_concurrency", 0),
            status_url=status_url,
        ),
    }
    if summary is not None:
        response.update({
            "plan_summary": {
                "stage_count": len(stages),
                "required_stage_count": sum(
                    1 for stage in stages if stage.get("required") is True
                ),
            },
            "limits": limits,
        })
    return response


def _catalog_by_name(catalog: object) -> dict[str, object]:
    owned = getattr(catalog, "executors", None)
    if isinstance(owned, Mapping):
        values = owned.values()
    elif isinstance(catalog, Mapping):
        values = catalog.values()
    else:
        values = (
            catalog
            if isinstance(catalog, Sequence)
            and not isinstance(catalog, (str, bytes))
            else ()
        )
    return {
        str(getattr(executor, "name")): executor
        for executor in values
        if isinstance(getattr(executor, "name", None), str)
    }


def _automatic_error(code: str, *, error_class: str, **values) -> dict:
    result = _failure(code, error_class=error_class)
    if values:
        result["error"] = _msg(code, **values)
    result["decision"] = "rejected"
    result["final_message_hint"] = result["error"]
    return result


def contract_refusal_error(executor: object, reason: object = "") -> dict:
    """The long step could not be prepared: nothing is started, the words name
    the tool, and the turn record keeps which check said no.

    ``reason`` is the refusal raised by an admission check or the fixed name
    of the boundary that said no: ``refused_check`` is always one of those
    fixed sentences, never an argument, a path or other exception text.
    """
    name = str(getattr(executor, "name", "") or "")
    result = _automatic_error(
        "ERR_LRE_EXECUTOR_CONTRACT_UNSUPPORTED",
        error_class="contract_unsupported", tool=name)
    result["runner_name"] = name
    check = str(reason) if isinstance(
        reason, (DirectInvocationUnsupported, str)) else ""
    if not getattr(executor, "lre_plan", ""):
        # A direct plan: the contract itself, whatever it is asked, comes
        # before what this one call got wrong.
        check = contract_refusal(executor) or check
    if check:
        result["refused_check"] = check
    return result


def _plan_refusal(code: str = "ERR_LRE_PLAN_NOT_ADMISSIBLE", **values) -> dict:
    """The long step and the other steps cannot be carried together: nothing
    is started, and the words say which part to ask for first."""
    return _automatic_error(code, error_class="plan_not_admissible", **values)


def _only_reads(steps, executors) -> bool:
    """Every executable step declares that, with these arguments, it reads."""
    from execution_effects import resolve_execution_effect

    for step in steps:
        tool = str(getattr(step, "tool", "") or "")
        if tool == "final_answer":
            continue
        args = getattr(step, "args", None)
        if resolve_execution_effect(
                executors.get(tool), args if isinstance(args, dict) else {},
        ) != "read_only":
            return False
    return True


def _admissible_shape(steps, long_steps, executors, *, fillers: bool,
                      rest_follows: bool):
    """The one long step this plan may hand over, or the refusal to give.

    A plan is one long step and nothing else, as before. When the caller can
    run the rest when the job ends (``rest_follows``: a conversation waits for
    it), the other steps are admitted too, because the whole plan runs then,
    in order, with the long step answered by the job. That holds on two
    conditions: the long step needs nothing from another step, and running
    it first changes nothing for the steps written before it, which is true
    when it and they only read. A text the plan still has to compose
    (``fillers``) is part of the rest.
    """
    index, step, executor = long_steps[0]
    name = str(getattr(executor, "name", "") or "")
    if len(long_steps) != 1:
        return None, _plan_refusal(
            "ERR_LRE_PLAN_SEVERAL_LONG",
            tools=", ".join(dict.fromkeys(
                str(getattr(item[2], "name", "") or "") for item in long_steps)))
    args = getattr(step, "args", None)
    if not isinstance(args, dict):
        return None, _plan_refusal()
    if references_step(args):
        return None, _plan_refusal("ERR_LRE_PLAN_LONG_NEEDS_STEP", tool=name)
    if references_runtime(args):
        # A value of the conversation («this folder»), not a literal: frozen
        # as it is written it would mean nothing to the job.
        return None, _plan_refusal("ERR_LRE_PLAN_LONG_NEEDS_VALUE", tool=name)
    others = [item for item in steps
              if item is not step
              and str(getattr(item, "tool", "") or "") != "final_answer"]
    if not others and not fillers:
        if bool(getattr(step, "if_prev_entries_nonempty", False)):
            return None, _plan_refusal()
        return long_steps[0], None
    if not rest_follows or getattr(executor, "lre_plan", ""):
        return None, _plan_refusal()
    if bool(getattr(step, "if_prev_entries_nonempty", False)):
        return None, _plan_refusal("ERR_LRE_PLAN_LONG_NEEDS_STEP", tool=name)
    before = steps[:index]
    if any(str(getattr(item, "tool", "") or "") != "final_answer"
           for item in before) and not _only_reads((*before, step), executors):
        return None, _plan_refusal("ERR_LRE_PLAN_STEPS_BEFORE_LONG", tool=name)
    return long_steps[0], None


def _submit_adapted_invocation(adapter, executor, args, target_device, *,
                               owner_user_id, request_key):
    """Expand a signed operation and reuse an owner-scoped active job.

    The short cross-process lock covers only draft/admit/queue, never source
    discovery or model calls. Request delivery identity remains independent
    from the operation scope, allowing a new run after completion.
    """
    request = adapter.normalize_request(executor, args, target_device)
    if request.get("dry_run") is True:
        return None
    redacted = {
        "runner_name": executor.name,
        "plan_id": adapter.PLAN_ID,
        "arguments_digest": digest_json(
            "lre-invocation-arguments", request, max_bytes=MAX_PLAN_JSON_BYTES),
        "submission_scope": digest_json("lre-invocation-scope", {
            "owner": owner_user_id, "plan": adapter.PLAN_ID, "arguments": request,
        }, max_bytes=MAX_PLAN_JSON_BYTES),
    }
    _require_ready()
    registry = default_runtime_registry()
    from executor_scheduler import orchestration_capacity

    with DurableWorkloadStore.open() as store:
        database = store.database_path
        if database is None:
            raise RuntimeError("durable submission needs persistent storage")
        with feature_configuration_lock(
                path=database.with_name(database.name + ".submissions")):
            delivery = store.find_submission_by_request_key(
                owner_user_id, request_key, redacted_request=redacted)
            if delivery is not None and delivery.state not in {WorkloadState.DRAFT, WorkloadState.ADMITTED}:
                revision = (store.get_revision(owner_user_id, delivery.active_revision_id)
                            if delivery.active_revision_id is not None else None)
                return _receipt(store, SubmissionResult(delivery, revision))
            active = store.find_active_submission(
                owner_user_id, redacted["submission_scope"])
            if active is not None:
                if active.state not in {WorkloadState.DRAFT, WorkloadState.ADMITTED}:
                    revision = (store.get_revision(owner_user_id, active.active_revision_id)
                                if active.active_revision_id is not None else None)
                    return _receipt(store, SubmissionResult(active, revision))
                request_key = active.request_key
            draft = store.create_draft(
                owner_user_id, request_key, redacted_request=redacted)
            candidate, inventory = adapter.build_candidate(
                request, draft.workload_id, registry.runners,
                max_concurrency=min(256, max(1, orchestration_capacity())),
            )
            result = submit_candidate(
                store, registry, owner_user_id, request_key, candidate, inventory,
                redacted_request=redacted, admission_boundary=_admission_boundary,
            )
            return _receipt(store, result)


def _direct_or_partitioned(executor, args, target_device, list_children):
    """The durable plan of one long step: one unit, or one unit for each
    partition when the tool declares a partition and the step lists several.

    Returns the plan, its inventory, tool stage and observed excluded files."""
    import partitioned_runs
    from durable_workloads.partitioned_invocation import (
        build_partitioned_candidate, unit_concurrency,
    )

    policy = row_policy(executor)
    if policy is not None:
        candidate, inventory = build_direct_candidate(executor, args, target_device, policy=policy)
        return candidate, inventory, candidate["stages"][-1], {}
    policy = partitioned_runs.policy_of(executor)
    excluded_files = {}
    resolution = (
        partitioned_runs.resolve(policy, args, list_children=(
            list_children(policy, excluded_files=excluded_files) if list_children is not None else None))
        if policy is not None else None)
    if resolution is None:
        candidate, inventory = build_direct_candidate(executor, args, target_device)
        return candidate, inventory, candidate["stages"][1], {}
    candidate, inventory = build_partitioned_candidate(
        executor, policy, resolution.base_args, resolution.partitions,
        target_device,
        max_concurrency=unit_concurrency(executor, len(resolution.partitions)))
    return candidate, inventory, candidate["stages"][2], excluded_files


def row_submission_policy(executor, args):
    """Return the contract when the resolved list needs row admission."""
    from server_filesystem import MAX_ITEMS
    policy = row_policy(executor)
    if not policy or len(args.get(policy["list_arg"], [])) <= MAX_ITEMS:
        return None
    return policy


def submit_rows(executor, args, context, framework, replay, query):
    """The resolved invocation boundary, after the ordinary approval gate."""
    import lre_answers
    policy = row_submission_policy(executor, args)
    if not policy:
        return None
    if executor.execution_policy["effect"] != "read_only" and not context.get("_gate_approved"):
        return None
    args = {key: value for key, value in args.items() if not key.startswith("_")}
    try:
        _require_ready()
    except RuntimeError as exc:
        log.warning("row_service_unavailable reason=%s", exc)
        return _automatic_error("ERR_LRE_SUBMISSION_FAILED", error_class="service_unavailable")
    phase, started = "prepare", time.monotonic()
    try:
        owner = context["owner_user_id"]
        if not lre_answers.rest_can_follow(owner_user_id=owner, channel=context["channel"]):
            raise RuntimeError("origin unavailable")
        references = context.get("_row_references", [])
        candidate, inventory = build_direct_candidate(executor, args, context.get("target_device"),
            policy=policy, row_references=references, owner_user_id=owner)
        frozen_args = lre_answers.row_snapshot(args, owner, references)
        from frozen_plan_consent import executor_binding
        frozen = digest_json("approved-independent-rows", {"owner": owner, "args": frozen_args,
            "contract": executor_binding(executor), "turn": context["turn_id"]}, max_bytes=MAX_PLAN_JSON_BYTES)
        redacted = {"runner_name": executor.name, "arguments_digest": frozen}
        kept_plan = lre_answers.row_snapshot({**framework.to_dict(), "_rows_replay": replay,
            "_rows_approved": bool(context.get("_gate_approved")), "_row_references": references}, owner, references)
        key = "rows_" + frozen
        phase, started = "open_store", time.monotonic()
        with DurableWorkloadStore.open() as store:
            phase, started = "draft", time.monotonic()
            with feature_configuration_lock(path=store.database_path.with_name(store.database_path.name + ".submissions")):
                draft = store.create_draft(owner, key, redacted_request=redacted)
                # Persist the conversation and the frozen observations before queueing.
                phase, started = "remember_origin", time.monotonic()
                kept = lre_answers.remember(draft.workload_id, owner_user_id=owner,
                    channel=context["channel"], actor=context["actor"],
                    conversation_id=context.get("conversation_id", ""), turn_id=context["turn_id"],
                    query=query, tool=executor.name, args={key: value for key, value in args.items()
                        if key != policy["list_arg"]}, target_device="", plan=kept_plan)
                if not kept and lre_answers.origin(draft.workload_id, owner_user_id=owner) is None:
                    raise RuntimeError("origin unavailable")
                if executor.execution_policy["effect"] != "read_only":
                    from undo import remember_rows
                    phase, started = "undo_rows", time.monotonic()
                    remember_rows(draft.workload_id, owner, executor, context)
                phase, started = "submit_candidate", time.monotonic()
                result = submit_candidate(store, default_runtime_registry(), owner, key, candidate, inventory,
                    redacted_request=redacted, admission_boundary=_admission_boundary)
                return _receipt(store, result)
    except Exception as exc:
        log.warning("row_submission_failed phase=%s elapsed_s=%.3f type=%s sqlite_code=%s",
                    phase, time.monotonic() - started, type(exc).__name__,
                    getattr(exc, "sqlite_errorcode", None))
        return _automatic_error("ERR_ROWS_NOT_ADMISSIBLE", error_class="request_rejected")


def submit_automatic_lre(
    framework: object,
    *,
    catalog: object,
    owner_user_id: str,
    turn_id: str,
    source_request_id: str = "",
    target_device: str | None = None,
    rest_follows: bool = False,
    list_children=None,
) -> dict | None:
    """Submit one finalized long step, or return ``None`` when none exists.

    ``rest_follows``: the caller keeps the plan and runs its other steps when
    the job ends (``lre_answers``). Without it a long step is admitted alone.
    ``list_children(policy)`` gives the function that lists the partitions
    under a parent (`partitioned_runs.children_lister`); without it a step
    that asks for «every child of» a parent is refused, never guessed.
    """

    steps = tuple(getattr(framework, "steps", ()) or ())
    executors = _catalog_by_name(catalog)
    long_steps: list[tuple[int, object, object]] = []
    for index, step in enumerate(steps):
        tool = str(getattr(step, "tool", "") or "")
        if tool == "final_answer":
            continue
        executor = executors.get(tool)
        if executor is not None and row_policy(executor) and executor.execution_policy["effect"] != "read_only":
            continue  # The resolved, owner-approved boundary admits these rows.
        if executor is not None and (
                is_intrinsically_long(executor) or getattr(executor, "lre_plan", "")):
            long_steps.append((index, step, executor))
    if not long_steps:
        return None

    # A finalized approval gate is allowed to stop the interactive leg.  The
    # approved resume is finalized and classified again before its long step.
    first_long_index = long_steps[0][0]
    if any(
        str(getattr(step, "tool", "") or "") == "get_approval"
        for step in steps[:first_long_index]
    ):
        return None

    try:
        admitted, refusal = _admissible_shape(
            steps, long_steps, executors,
            fillers=bool(getattr(framework, "fillers", {}) or {}),
            rest_follows=rest_follows)
        if refusal is not None:
            return refusal
        _index, step, executor = admitted
        args = step.args
        if not isinstance(owner_user_id, str) or not owner_user_id:
            return _automatic_error(
                "ERR_LRE_SUBMISSION_FAILED",
                error_class="operation_failed",
            )
        if (
            not source_request_id
            and (
                not isinstance(turn_id, str)
                or _TURN_ID_RE.fullmatch(turn_id) is None
            )
        ):
            return _automatic_error(
                "ERR_LRE_SUBMISSION_FAILED",
                error_class="operation_failed",
            )
        from filesystem_preflight import check as check_filesystem
        denied = check_filesystem(framework, executors, owner_user_id, target_device=target_device)
        if denied is not None:
            return denied
        request_key = _request_key(source_request_id, turn_id)
        adapter = invocation_plan_adapter(executor)
        if adapter is not None:
            return _submit_adapted_invocation(
                adapter, executor, args, target_device,
                owner_user_id=owner_user_id, request_key=request_key,
            )
        candidate, inventory, tool_stage, excluded_files = _direct_or_partitioned(
            executor, args, target_device, list_children)
        args_digest = digest_json(
            "lre-direct-arguments",
            args,
            max_bytes=MAX_PLAN_JSON_BYTES,
        )
        placement = tool_stage["placement"]
        placement_digest = digest_json(
            "lre-direct-placement",
            placement,
            max_bytes=MAX_PLAN_JSON_BYTES,
        )
        redacted = {
            "runner_name": str(executor.name),
            "arguments_digest": args_digest,
            "placement_target": placement["target"],
            "device_present": placement["target"] == "device",
            "placement_digest": placement_digest,
        }
        _require_ready()
        registry = default_runtime_registry()
        with DurableWorkloadStore.open() as store:
            result = submit_candidate(
                store,
                registry,
                owner_user_id,
                request_key,
                candidate,
                inventory,
                redacted_request=redacted,
                admission_boundary=_admission_boundary,
            )
            return {**_receipt(store, result), "_partition_excluded": excluded_files}
    except DirectInvocationUnsupported as exc:
        return contract_refusal_error(long_steps[0][2], exc)
    except IdempotencyConflictError:
        return _automatic_error(
            "ERR_LRE_IDEMPOTENCY_CONFLICT",
            error_class="idempotency_conflict",
        )
    except RuntimeError as exc:
        reason = str(exc)
        code = _READINESS_ERROR_CODES.get(reason, "ERR_LRE_SUBMISSION_FAILED")
        return _automatic_error(code, error_class="dependency_unavailable")
    except PartitionRefusal as refusal:
        # The list of partitions cannot be served as written: nothing starts,
        # and the words say why (one inside another, too many, not listable).
        return _automatic_error(
            refusal.code, error_class="invalid_args", **refusal.values)
    except Exception as exc:
        # A long step was already recognized. Never fall through to inline
        # execution, even when admission itself has an unexpected failure.
        log.warning("lre_automatic_submission_failed type=%s", type(exc).__name__)
        return _automatic_error(
            "ERR_LRE_SUBMISSION_FAILED",
            error_class="operation_failed",
        )


def handle_start_lre(
    args: dict,
    *,
    owner_user_id: str = "",
    turn_id: str = "",
    source_request_id: str = "",
    **_unused,
) -> dict:
    """Admit one registered local-source request without domain branches."""

    payload = args if isinstance(args, dict) else {}
    profile = payload.get("profile")
    turn_valid = (
        isinstance(turn_id, str) and bool(_TURN_ID_RE.fullmatch(turn_id))
    )
    if (
        not isinstance(owner_user_id, str)
        or not owner_user_id
        or (not turn_valid and not source_request_id)
        or profile not in ADMISSION_NAMES
    ):
        return _failure("ERR_LRE_REQUEST_INVALID", error_class="invalid_args")
    try:
        paths = _paths(payload.get("paths"))
        request_key = _request_key(source_request_id, turn_id)
    except (TypeError, ValueError):
        log.warning("lre_submission_invalid type=%s", type(profile).__name__)
        return _failure("ERR_LRE_REQUEST_INVALID", error_class="invalid_args")

    try:
        _require_ready()
        registry = default_runtime_registry()
        if tuple(registry.admission_names) != ADMISSION_NAMES:
            raise RuntimeError("admission_registry_mismatch")
        redacted = {
            "profile": profile,
            "source_root_count": len(paths),
            "source_roots_digest": _roots_digest(paths),
        }
        with DurableWorkloadStore.open() as store:
            with SourceAuthority.open() as authority:
                result = submit_registered_local_sources(
                    store,
                    authority,
                    registry,
                    profile,
                    owner_user_id,
                    request_key,
                    paths,
                    redacted_request=redacted,
                    admission_boundary=_admission_boundary,
                )
                response = _receipt(store, result)
    except IdempotencyConflictError:
        return _failure(
            "ERR_LRE_IDEMPOTENCY_CONFLICT",
            error_class="idempotency_conflict",
        )
    except RuntimeError as exc:
        reason = str(exc)
        code = _READINESS_ERROR_CODES.get(reason)
        if code is not None:
            log.info("lre_submission_rejected reason=%s", reason)
            return _failure(code, error_class="dependency_unavailable")
        log.warning("lre_submission_failed type=%s", type(exc).__name__)
        return _failure("ERR_LRE_SUBMISSION_FAILED", error_class="operation_failed")
    except Exception as exc:
        log.warning("lre_submission_failed type=%s", type(exc).__name__)
        return _failure("ERR_LRE_SUBMISSION_FAILED", error_class="operation_failed")

    return response


BUILTIN_INPROC_SPECS = [{
    "name": "start_lre",
    "tool_spec": START_LRE_TOOL,
    "affinity": [
        "start_lre", "profilo lre registrato", "registered lre profile",
    ],
}]


__all__ = [
    "BUILTIN_INPROC_SPECS",
    "START_LRE_TOOL",
    "handle_start_lre",
    "submit_automatic_lre",
]
