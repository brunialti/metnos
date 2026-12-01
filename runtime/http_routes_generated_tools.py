# SPDX-License-Identifier: MIT
"""The person's answers about generated tools, from the administration page (ADR 0240).

Two things only: the preference on the external model, set once, and the one
decision on a tested candidate. Nothing is signed here: a «yes» is recorded
and carried to the administrative signer in the background.
"""
from __future__ import annotations

import asyncio
import functools

from aiohttp import web

from http_render import render_template, wants_html


def waiting_context() -> dict:
    """What waits for the person, with the signature an open page compares."""
    import change_applier
    import change_intents
    import i18n
    import synth_activation

    waiting = change_applier.waiting_for_person(
        change_intents.list_intents(limit=5000), lang=i18n.current_lang())
    signer = synth_activation.signer_available()
    return {"waiting": waiting, "signer_available": signer,
            "waiting_signature": change_applier.waiting_signature(
                waiting, signer_available=signer)}


async def admin_changes_waiting(request: web.Request) -> web.Response:
    """GET /admin/changes/waiting: the fragment an open page keeps current.

    The page sends the signature it shows. While nothing changed the answer
    is empty and the page leaves what the person is reading as it is.
    """
    context = await asyncio.to_thread(waiting_context)
    if request.query.get("sig") == context["waiting_signature"]:
        return web.Response(status=204)
    return web.Response(text=render_template("changes_waiting.html", **context),
                        content_type="text/html")


def _chat_candidate_context(id_: str, proposal_id: str) -> dict:
    import change_applier
    import change_intents
    import i18n
    import synth_activation

    ci = change_intents.get_intent(id_)
    if ci is None or ci.intent_kind != change_intents.KIND_CREATE_EXECUTOR:
        return {"w": None}
    outcome = (ci.intent_body or {}).get("candidate_outcome")
    if isinstance(outcome, dict) and outcome.get("proposal_id") == proposal_id:
        return {"w": {"waiting_kind": outcome.get("state"), "intent_target": ci.intent_target,
                      "failed_reason": ci.failed_reason}}
    if ci.state != change_intents.STATE_ACCEPTED or change_applier.pending_review(ci) != proposal_id:
        return {"w": None}
    w = change_applier.candidate_waiting(ci, proposal_id, lang=i18n.current_lang())
    signer = synth_activation.signer_available()
    return {"w": w, "signer_available": signer,
            "signature": change_applier.waiting_signature([w], signer_available=signer) if w else ""}


async def admin_chat_candidate(request: web.Request) -> web.Response:
    """The chat reads the live card, including a decision made in another channel."""
    proposal_id = request.query.get("proposal") or ""
    if not proposal_id:
        raise web.HTTPNotFound()
    context = await asyncio.to_thread(_chat_candidate_context, request.match_info["id"], proposal_id)
    if context.get("signature") and context["signature"] == request.query.get("sig"):
        return web.Response(status=204, headers={"Cache-Control": "no-store"})
    return web.Response(text=render_template("chat_candidate.html", **context),
                        content_type="text/html", headers={"Cache-Control": "no-store"})


async def admin_changes_preferences(request: web.Request) -> web.Response:
    """POST /admin/changes/preferences: what the person decides once (ADR 0240)."""
    import generated_tools_policy
    from http_routes_admin import _error
    from messages import get as _msg

    # The page posts a form; API clients send JSON. Either way one field.
    field = "external_model"
    try:
        body = dict(await request.post())
        if field not in body:
            body = await request.json()
    except Exception:
        body = None
    choice = body.get(field) if isinstance(body, dict) else None
    if choice not in generated_tools_policy.EXTERNAL_MODEL_CHOICES:
        return _error(400, "INVALID_PREFERENCE", _msg("ERR_CHANGE_INVALID_BODY"))
    by = str(request.get("authenticated_user_id")
             or request.get("lan_principal") or "admin")
    await asyncio.to_thread(generated_tools_policy.set_external_model, choice, by=by)
    if wants_html(request):
        raise web.HTTPSeeOther("/admin/changes")
    return web.json_response({"ok": True, field: choice})


async def candidate_decision(request: web.Request, id_: str, action: str,
                              by: str) -> web.Response:
    """The one decision on a tested candidate: «activate» or «decline».

    Nothing is signed here. A «yes» is recorded and carried to the
    administrative signer in the background; the page shows the work and then
    its outcome. A «no» removes the candidate and rests the proposal.
    """
    import change_applier
    import change_intents as ci_mod
    import synth_activation
    from http_routes_admin import _change_error
    from messages import get as _msg

    current = ci_mod.get_intent(id_)
    if current is None:
        return _change_error(request, id_, 404, "NOT_FOUND",
                             _msg("ERR_CHANGE_NOT_FOUND", id=id_))
    waits = (current.state == ci_mod.STATE_ACCEPTED
             and current.intent_kind == ci_mod.KIND_CREATE_EXECUTOR
             and await asyncio.to_thread(change_applier.pending_review, current))
    if not waits or request.query.get("proposal", waits) != waits:
        return _change_error(request, id_, 400, "NO_CANDIDATE",
                             _msg("ERR_CHANGE_NO_CANDIDATE"))
    if change_applier.activation_running(current):
        return _change_error(request, id_, 409, "ACTIVATION_RUNNING",
                             _msg("ERR_CHANGE_ACTIVATION_RUNNING"))
    if action != change_applier.DECLINE and not synth_activation.signer_available():
        return _change_error(request, id_, 409, "SIGNER_MISSING",
                             _msg("UI_CHANGE_SIGNER_MISSING"))
    decide = (change_applier.decline_candidate if action == change_applier.DECLINE
              else change_applier.start_activation)
    try:
        decision = await asyncio.to_thread(decide, current, by=by, expected_proposal=waits)
    except LookupError:
        return _change_error(request, id_, 409, "NO_CANDIDATE",
                             _msg("ERR_CHANGE_NO_CANDIDATE"))
    except RuntimeError:
        return _change_error(request, id_, 409, "ACTIVATION_RUNNING",
                             _msg("ERR_CHANGE_ACTIVATION_RUNNING"))
    if action != change_applier.DECLINE:
        proposal_id, at = decision
        # Minutes of work: the answer arrives on the page, not on this request.
        asyncio.get_running_loop().run_in_executor(
            None, functools.partial(change_applier.run_activation, id_, proposal_id,
                                    by=by, at=at))
    # The page reloads and shows the new state on top; other clients read it.
    return web.json_response({"ok": True, "id": id_, "action": action},
                             headers={"HX-Refresh": "true"})
