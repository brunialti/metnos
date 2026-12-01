"""Execute a saved plan through the ordinary engine, observing reads only."""
from __future__ import annotations

import time
import uuid

from engine.executor import (
    Executor, _detect_unresolved_placeholders, _resolve_from_step,
)
from engine.fastpath import _absolute_temporal_literals
from execution_effects import resolve_execution_effect
from durable_workloads.direct_invocation import (
    asks_the_person, is_intrinsically_long, row_policy,
)


def _capabilities(executor):
    return {row.get("name") for row in getattr(executor, "capabilities", [])
            if isinstance(row, dict)}


def _approval(executor, args):
    branch = args.get("on_approve")
    if ("dialog.user_input" in _capabilities(executor)
            and isinstance(branch, dict) and isinstance(branch.get("args"), dict)):
        tool = branch.get("tool") or branch.get("executor")
        if isinstance(tool, str) and tool:
            return tool, dict(branch["args"])
    return None


def _uses_previous(value):
    if isinstance(value, dict):
        return "from_step" in value or any(_uses_previous(v) for v in value.values())
    if isinstance(value, list):
        return any(_uses_previous(v) for v in value)
    return isinstance(value, str) and ("${step" in value or "{{step" in value)


def run_read_only_plan(framework, *, owner_user_id: str, query: str = "",
                       actor: str = "host", target_device: str | None = None):
    """Return observations and the first prepared action; never create a turn.

    This is the single catalog reader for unattended reads. The policy only
    restricts the engine: ordinary Vaglio and owner-scoped invocation still run.
    No approval, durable continuation or privileged transport is simulated.
    """
    import agent_runtime
    from loader import load_catalog
    from llm_invocation import local_models_only, ExternalModelDenied
    from llm_telemetry import count_model_calls
    from monitor_capture import segment_scope
    from pipeline_effects import terminal_collection_output
    from turn_origins import origin_scope
    from vaglio import guard_check

    if not isinstance(owner_user_id, str) or not owner_user_id.strip():
        raise ValueError("owner_user_id required")
    started = time.monotonic()
    reasons, network_steps = [], []
    prepared = None
    reads = 0
    network_pending = False
    run = None
    context = {"owner_user_id": owner_user_id, "actor": actor,
               "channel": "internal", "target_device": target_device,
               "turn_id": uuid.uuid4().hex, "user_query_raw": query}

    with (local_models_only(), count_model_calls() as counter,
          origin_scope("internal"), segment_scope(
              independent=True, owner_id=owner_user_id, channel="internal",
              origin="internal")):
        catalog = agent_runtime._engine_v2_catalog_with_builtins(
            list(load_catalog(verify=True, include_synth=True).executors.values()))
        by_name = {item.name: item for item in catalog}
        for step in framework.steps:
            if step.tool == "final_answer":
                continue
            executor = by_name.get(step.tool)
            if executor is None:
                reasons.append({"code": "unknown_tool", "tool": step.tool})
                continue
            if is_intrinsically_long(executor):
                reasons.append({"code": "long_tool", "tool": step.tool})
            capabilities = _capabilities(executor)
            if ((asks_the_person(executor) or "dialog.user_input" in capabilities)
                    and not _approval(executor, step.args or {})):
                reasons.append({"code": "person_required", "tool": step.tool})
            if "llm:online" in capabilities and "llm:local" not in capabilities:
                reasons.append({"code": "external_model", "tool": step.tool})
        reasons.extend({"code": "fixed_date", "tool": tool,
                        "argument": argument, "date": date}
                       for tool, argument, date in _absolute_temporal_literals(framework))

        def restriction(tool, args):
            if reasons:
                return "run_refused"
            if _detect_unresolved_placeholders(args) or "from_step" in args:
                return "unresolved_argument"
            try:
                executor = by_name.get(tool)
                if executor is None:
                    return "unknown_tool"
                if is_intrinsically_long(executor):
                    return "long_tool"
                if asks_the_person(executor):
                    return "person_required"
                if resolve_execution_effect(executor, args) != "read_only":
                    return "not_read_only"
                policy = row_policy(executor)
                if policy:
                    from server_filesystem import MAX_ITEMS
                    if len(args.get(policy["list_arg"], [])) > MAX_ITEMS:
                        return "long_rows"
            except Exception:
                return "invalid_contract"
            return ""

        def policy(tool, args, history):
            nonlocal prepared, network_pending
            network_pending = False
            executor = by_name.get(tool)
            approval = _approval(executor, args)
            action_tool, action_args = approval or (tool, args)
            if approval:
                action_args = _resolve_from_step(
                    action_args, history,
                    consumer_schema=getattr(by_name.get(action_tool), "args_schema", None))
            why = restriction(action_tool, action_args)
            if why:
                action = by_name.get(action_tool)
                properties = (getattr(action, "args_schema", None) or {}).get("properties", {})
                inputs = [key for key, schema in properties.items()
                          if schema.get("type") == "array" and schema.get("runtime_resolved")
                          and not schema.get("from_result_key")
                          and isinstance(action_args.get(key), list)]
                count = len(action_args[inputs[0]]) if len(inputs) == 1 else None
                found = any((row := terminal_collection_output([item]))
                            and row[2] > 0 for item in history)
                prepared = {"tool": action_tool, "args": action_args,
                            "count": count, "unbound": count == 0 and found}
                reasons.append({"code": why, "tool": action_tool})
                if prepared["unbound"]:
                    reasons.append({"code": "unbound_action", "tool": action_tool})
                return False, why
            if ({"network:http", "network:sites"} & _capabilities(executor)
                    and _uses_previous(framework.steps[len(history)].args)):
                network_pending = True
            return True, ""

        def invoke(tool, args):
            nonlocal reads
            if _approval(by_name.get(tool), args):
                return {"ok": True, "_read_only_consent_skipped": True}
            why = restriction(tool, args)
            if why:
                reasons.append({"code": why, "tool": tool})
                return {"ok": False, "error_class": why}
            if network_pending:
                network_steps.append({"tool": tool, "args": dict(args)})
            reads += 1
            return agent_runtime.invoke_tool_by_name(
                tool, args, catalog=catalog, actor=actor, channel="internal",
                owner_user_id=owner_user_id, target_device=target_device,
                turn_id=context["turn_id"], request_text=query)

        def fill(system, user, *, max_tokens=80, **unused):
            from llm_router import LLMRouter
            from llm_workloads import tier_for
            try:
                reply = LLMRouter().provider(tier_for("intent.extract")).chat(
                    system, user, max_tokens=max_tokens)
                return str(getattr(reply, "text", reply) or "").strip()
            except ExternalModelDenied as exc:
                reasons.append({"code": "external_model", "detail": str(exc)})
                raise

        if not reasons:
            run = Executor(invoke_executor=invoke, llm_call_fast=fill,
                           vaglio_guard=guard_check, invocation_policy=policy,
                           catalog=catalog).run(framework, query=query, runtime_ctx=context)
            if run.aborted_reason and not reasons:
                failed = run.steps[-1].result if run.steps else {}
                reasons.append({"code": run.aborted_reason,
                                "error_class": failed.get("error_class"),
                                "detail": failed.get("error")})
            if run.final_kind == "ask":
                reasons.append({"code": "person_required"})
        model_calls = counter.snapshot()

    observed = [item for item in (run.steps if run else [])
                if item.result.get("error_class") != "invocation_policy"
                and not item.result.get("_read_only_consent_skipped")]
    collection = terminal_collection_output(observed)
    return {"collection": ({"tool": collection[0], "result": collection[1],
                            "count": collection[2]} if collection else None),
            "prepared_action": prepared, "reasons": reasons,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "final_text": run.final_text if run and not reasons else "",
            "network_steps": network_steps, "read_calls": reads,
            "model_calls": model_calls}
