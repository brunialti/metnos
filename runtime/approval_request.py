# SPDX-License-Identifier: MIT
"""Consent requested from inside an executor, created by the runtime.

An executor runs in the OS sandbox, which mounts its own code and the runtime
but no sibling executor. It therefore does not build the consent form itself:
it returns this `needs_inputs` descriptor and the runtime creates the bound
form, verifies the human submission and dispatches the chosen branch once
(`gate_dispatch`), exactly as for a `get_approval` step.
"""
from __future__ import annotations

from messages import get as _msg

MAX_PROMPT_LEN = 200  # one sentence about one site; get_approval has its own bound
APPROVE = "approve"


def approval_request(*, prompt: str, title: str, on_approve: dict,
                     on_reject: dict | None = None,
                     timeout_s: int = 3600) -> dict:
    """Return the closed consent descriptor for the runtime to present."""
    if len(prompt) > MAX_PROMPT_LEN:
        prompt = prompt[:MAX_PROMPT_LEN - 1].rstrip() + "…"
    callback = {"type": "gate_dispatch", "approve_value": APPROVE,
                "on_approve": on_approve}
    if on_reject is not None:
        callback["on_reject"] = on_reject
    return {
        "ok": True,
        "decision": "needs_inputs",
        "needs_inputs": {
            "title": title,
            "fmt": "auto",
            "timeout_s": timeout_s,
            "dialog": [{
                "var": "decision",
                "prompt": prompt,
                "schema": {"kind": "choice", "choices": [
                    {"label": _msg("MSG_BTN_APPROVE"), "value": APPROVE},
                    {"label": _msg("MSG_BTN_REJECT"), "value": "reject"},
                ]},
            }],
            "on_complete": callback,
        },
        "final_message_hint": prompt,
    }


def role_approved(values):
    """Only explicit approval of the role question permits a replacement."""
    return values.get("decision") == APPROVE


class RoleQuestion(dict):
    """The operation travels only to the owner's pending state, never to the form."""


def role_question(*, prompt, slots, count, frozen):
    fields = {"target": "MSG_ACTION_ROLE_TARGET", "recipient": "MSG_ACTION_ROLE_RECIPIENT",
              "folder": "MSG_ACTION_ROLE_FOLDER", "audience": "MSG_ACTION_ROLE_AUDIENCE"}
    def label(path, role):
        if "cc" in path:
            return _msg("MSG_ACTION_ROLE_CC")
        if "bcc" in path:
            return _msg("MSG_ACTION_ROLE_BCC")
        return _msg(fields[role])

    title = prompt.format(role=label(*slots[0]))
    decision = {"var": "decision", "prompt": title,
                "schema": {"kind": "choice", "choices": [
                    {"label": _msg("MSG_ACTION_ROLE_DECLINE"), "value": "reject"},
                    {"label": _msg("MSG_ACTION_ROLE_APPROVE"), "value": APPROVE}]}}
    dialog = [decision]
    for i, (path, role) in enumerate(slots):
        dialog.append({"var": f"role{i}", "optional": True, "schema": {"kind": "text"},
                       "prompt": _msg("MSG_ACTION_ROLE_ENTRY", number=i+1, role=label(path, role))})
    description = _msg("MSG_ACTION_ROLE_SINGLE") if count == 1 else _msg("MSG_ACTION_ROLE_COUNT", count=count)
    question = RoleQuestion(title=title, description=description, fmt="auto", dialog=dialog)
    question.frozen = frozen
    return {"ok": True, "decision": "needs_inputs", "needs_inputs": question,
            "final_message_hint": title, "unanswered_message": title}
