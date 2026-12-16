"""Bounded model corrections before plan execution."""
from __future__ import annotations

from copy import deepcopy
import json
import logging
import os
import re

from .executor import compute_execution_fingerprint
from .partition_plans import PartitionDestinationError

log = logging.getLogger(__name__)
_ABSENT = object()
_STEP_REFERENCE = re.compile(r"(\$\{\s*step)\d+(?=\.)")
_MAX_VALUE = 4096
_MAX_CONTEXT = 16384
_PATCH_SCHEMA = {
    "type": "object",
    "properties": {"value": {"type": "string", "maxLength": _MAX_VALUE}},
    "required": ["value"],
    "additionalProperties": False,
}
_ARGUMENT_DECISIONS = ("requested", "added", "unclear")


def _argument_schema(count):
    schema = {
        "type": "object",
        "properties": {"decisions": {
            "type": "array", "items": {"enum": list(_ARGUMENT_DECISIONS)},
            "minItems": count, "maxItems": count,
        }},
        "required": ["decisions"],
        "additionalProperties": False,
    }
    # For one decision, llama.cpp emits these three objects without indentation.
    # Indentation alone changed a decision in S-006. Avoid 3**count combinations.
    if count == 1:
        schema["enum"] = [{"decisions": [value]} for value in _ARGUMENT_DECISIONS]
    return schema


def _local_target(raw, error, catalog):
    """Locate one unchanged argument across a possible step renumbering.

    A normalized ordinal is never used as a raw ordinal. Only the ordinal
    inside a step reference may differ; ambiguity or any other value change
    refuses repair. New arguments synthesized by guards are not editable.
    """
    diagnostic = error.diagnostic
    argument, tool = diagnostic.get("argument"), diagnostic.get("tool")
    steps = getattr(error, "repair_steps", ())
    if not argument or not tool or not 0 < error.step <= len(steps):
        return None
    current = steps[error.step - 1].args.get(argument)
    if not isinstance(current, str) or not current or len(current) > _MAX_VALUE:
        return None
    signature = _STEP_REFERENCE.sub(r"\1#", current)
    def matches(name, args):
        value = args.get(argument) if isinstance(args, dict) else None
        return (name == tool and isinstance(value, str)
                and _STEP_REFERENCE.sub(r"\1#", value) == signature)
    positions = [i for i, item in enumerate(raw["steps"])
                 if matches(item["tool"], item["args"])]
    if len(positions) != 1 or sum(matches(s.tool, s.args) for s in steps) != 1:
        return None
    declarations = {t.name: t for t in catalog or ()}
    declaration = declarations.get(tool)
    schema = getattr(declaration, "args_schema", {})
    properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
    if argument not in properties or not isinstance(properties[argument], dict):
        return None
    field_schema = properties[argument]
    if field_schema.get("type", "string") != "string":
        return None
    # Static contract metadata and plan templates only; no result rows,
    # credentials, provider settings, unrelated arguments or complete plan.
    field_schema = deepcopy(field_schema)
    declared_limit = field_schema.get("maxLength", _MAX_VALUE)
    if type(declared_limit) is not int or declared_limit < 1:
        return None
    field_schema["maxLength"] = min(declared_limit, _MAX_VALUE)
    context = {"argument": argument, "value": current,
               "schema": field_schema, "related_templates": []}
    for reference in diagnostic.get("references", ()):
        number = reference.get("step")
        if (not reference.get("declares_row_destination")
                or not isinstance(number, int) or not 0 < number <= len(steps)):
            continue
        producer = steps[number - 1]
        template = producer.args.get("path_template")
        if isinstance(template, str) and len(template) <= _MAX_VALUE:
            context["related_templates"].append({"step": number, "tool": producer.tool,
                "from_step": producer.args.get("from_step"), "value": template})
    if len(json.dumps(context, ensure_ascii=False)) > _MAX_CONTEXT:
        return None
    return positions[0], argument, context


def _response_object(response):
    """Read one bounded JSON response with unique keys."""
    from llm_provider import unique_json_object
    if not isinstance(response, str) or len(response) > _MAX_CONTEXT:
        raise ValueError("invalid patch response")
    # For unconstrained replies, reuse thinking removal and tolerate a
    # complete JSON fence, but never fish a patch out of another plan.
    from .proposer import _strip_think
    response = _strip_think(response).strip()
    fenced = re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", response)
    if fenced:
        response = fenced.group(1)

    return json.loads(response, object_pairs_hook=unique_json_object)


def _patch_value(patch, schema):
    """Check the proposed value against the local destination."""
    value = patch.get("value") if isinstance(patch, dict) else None
    if (not isinstance(patch, dict) or set(patch) != {"value"}
            or not isinstance(value, str) or not value.strip()
            or len(value) > _MAX_VALUE or "${" in value):
        raise ValueError("invalid destination patch")
    from jsonschema import Draft7Validator
    # Only local string constraints: never resolve a remote schema reference.
    Draft7Validator({key: schema[key] for key in
        ("type", "minLength", "maxLength", "pattern", "enum", "const")
        if key in schema}).validate(value)
    return value


def _request_patch(llm_call, system, query, intent, *, schema=_PATCH_SCHEMA, max_tokens=1024):
    """Each repair has exactly one attempt, including truncated replies."""
    from llm_workloads import tier_for
    if os.environ.get("METNOS_PROPOSER_GRAMMAR", "1") == "1":
        return llm_call(system, query, tier_override=tier_for("planner.grammar"),
                        schema=schema, max_tokens=max_tokens)
    fast = intent.confidence >= float(os.environ.get("METNOS_PROPOSER_FAST_CONFIDENCE", "0.70"))
    tier = tier_for("planner.routine" if fast else "planner.deliberate")
    return _response_object(llm_call(system, query, tier_override=tier, max_tokens=max_tokens))


def repropose_refused_arguments(framework, refusals, *, catalog, query, intent, lang, llm_call):
    """Ask the model which refused effects were requested and keep the plan's shape."""
    from prompt_loader import get

    try:
        # Only the rejected flags and their declared effects reach this call.
        declarations = {tool.name: tool for tool in catalog}
        facts = []
        for refusal in refusals:
            step = framework.steps[refusal["step"] - 1]
            argument = refusal["argument"]
            value = step.args[argument]
            schema = declarations[step.tool].args_schema["properties"][argument]
            description = schema.get("description")
            if not isinstance(description, str) or not description:
                return None
            fact = {**refusal, "description": description}
            if type(value) is bool:
                fact["value"] = value
            else:
                fact["value_type"] = type(value).__name__
            facts.append(fact)
        system = get("engine_argument_reproposal", lang,
                     refusals=json.dumps(facts, ensure_ascii=False))
        decision = _request_patch(llm_call, system, query, intent,
                                  schema=_argument_schema(len(refusals)), max_tokens=128)
        if not isinstance(decision, dict) or set(decision) != {"decisions"}:
            return None
        values = decision["decisions"]
        if (not isinstance(values, list) or len(values) != len(refusals)
                or not all(value in _ARGUMENT_DECISIONS for value in values)
                or "added" not in values):
            return None
        revised = deepcopy(framework)
        for refusal, value in zip(refusals, values):
            if value == "added":
                del revised.steps[refusal["step"] - 1].args[refusal["argument"]]
        return revised
    except Exception:
        # The original plan still meets the ordinary execution boundaries.
        log.info("executor argument proposal unavailable")
        return None


class _RepairCallLimit(RuntimeError):
    """A proposer fallback cannot spend another repair model call."""


def guard_with_partition_repair(framework, *, apply_guards,
                                proposal_kwargs, intent, llm_call):
    """Return the guarded plan and its accepted, pre-guard snapshot.

    Only the first L3 structure pass uses this helper. A rejected proposal
    is never executed. The caller's normal validation and consent boundaries
    still run after a successful correction. Raw snapshots stay in memory;
    diagnostics contain only outcome codes, indices, counters and digests.
    The proposer is deliberately not called again: its graph is frozen and
    the model can only replace the single refused template string.
    """
    rejected_raw = deepcopy(framework.to_dict())
    rejected_fingerprint = compute_execution_fingerprint(framework)
    try:
        return apply_guards(framework), rejected_raw
    except PartitionDestinationError as original:
        evidence = {
            "outcome": "proposal_error", "step": original.step,
            "forwarded_calls": 0, "blocked_calls": 0,
            "rejected_fingerprint": rejected_fingerprint,
            "candidate_fingerprint": "",
        }
        original.rejected_raw = rejected_raw
        original.repair_evidence = evidence

        def bounded_call(*args, **kwargs):
            if evidence["forwarded_calls"]:
                evidence["blocked_calls"] += 1
                raise _RepairCallLimit("partition repair call budget exhausted")
            # Count attempts before forwarding, including provider failures.
            evidence["forwarded_calls"] += 1
            return llm_call(*args, **kwargs)

        previous = getattr(intent, "_recovery_signal", _ABSENT)
        try:
            target = _local_target(rejected_raw, original, proposal_kwargs.get("catalog"))
            if target is None:
                evidence["outcome"] = "unmapped_target"
            else:
                from .proposer import _render_recovery_signal
                from .types import Framework
                position, argument, context = target
                intent._recovery_signal = {**deepcopy(original.diagnostic), "repair_context": context}
                system = _render_recovery_signal(intent, proposal_kwargs.get("lang", "it"))
                evidence["outcome"] = "patch_error"
                response = _request_patch(bounded_call, system, proposal_kwargs["query"], intent)
                value = _patch_value(response, context["schema"])
                candidate = Framework.from_dict(deepcopy(rejected_raw))
                candidate.steps[position].args[argument] = value
                accepted_raw = deepcopy(candidate.to_dict())
                fingerprint = compute_execution_fingerprint(candidate)
                evidence["candidate_fingerprint"] = fingerprint
                if fingerprint == rejected_fingerprint:
                    evidence["outcome"] = "unchanged_proposal"
                else:
                    evidence["outcome"] = "guard_error"
                    guarded = apply_guards(candidate)
                    evidence["outcome"] = "accepted"
                    guarded._partition_repair_rejected_raw = rejected_raw
                    guarded._partition_repair_evidence = evidence
                    return guarded, accepted_raw
        except PartitionDestinationError:
            evidence["outcome"] = "destination_rejected"
        except Exception:
            # Do not log exception text: provider/parser errors can hold data.
            pass
        finally:
            if previous is _ABSENT:
                try:
                    delattr(intent, "_recovery_signal")
                except AttributeError:
                    pass
            else:
                intent._recovery_signal = previous
            log.info("[partition_repair] %s", evidence)
        raise original from None
