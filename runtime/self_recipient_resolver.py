# SPDX-License-Identifier: MIT
"""self_recipient_resolver.py — risoluzione DETERMINISTICA del destinatario "self".

Problema generale: "inviami / alla mia email / mandami / a me" non è un INTENTO
che l'LLM debba esprimere come arg — è l'IDENTITÀ dell'actor, contesto già noto
al runtime. Il planner (qualunque modello) emette `send_messages` con args di
instradamento INAFFIDABILI e in forme incoerenti (osservato su Qwen):
  - senza `to`/`to_user`;            (turn f5caaf4f)
  - senza `via_channel` (None);       (turn 805ba95c)
  - `messages` come dict/stringa, non lista;
  - `to`/`to_user` = placeholder non risolto `${FILLER:email}` / `${RUNTIME:..}`.
Tutte → l'executor fallisce e la mail non parte. Model-independent.

Soluzione (gemello di `backend_resolver` ADR 0165, stessa filosofia di
`${RUNTIME:actor}` ADR 0163): il segnale robusto è la QUERY (non gli arg che il
planner emette a caso). Quando la query chiede un invio EMAIL e non nomina un
destinatario ESTERNO, il runtime CANONICALIZZA gli args del send: `messages` →
lista di dict, `via_channel` → email, e il destinatario → email dell'actor
(rimpiazzando vuoti/placeholder). Deterministico (§7.9), §2.4 (tolleranza al
confine NL→determinismo), single-point (engine/executor.py accanto a
resolve_backend_arg).

Sicurezza (§2.8 + ADR 0155, no misroute): solo intento email (parola-email in
query o via già email); solo se la query NON nomina un destinatario esterno
(`_send_has_explicit_recipient` False, bias-sicuro); solo se l'actor è noto. Un
destinatario REALE già presente (email/utente, non placeholder) è preservato.
"""
from __future__ import annotations

import re
import sqlite3

import detection_lexicon as _detlex
import detection_lexicon_seed_resolvers as _resolver_seed

_EMAIL_VIA = ("email", "mail")
_PLACEHOLDER = re.compile(r"\$\{[^}]*\}")  # ${FILLER:..}, ${RUNTIME:..}, ${stepN..}


def _real_recipient(v) -> bool:
    """True se `v` è un destinatario REALE: stringa non vuota e NON un
    placeholder non risolto (`${...}`). Una lista non vuota di tali conta."""
    if isinstance(v, list):
        return any(_real_recipient(x) for x in v)
    return isinstance(v, str) and v.strip() != "" and not _PLACEHOLDER.search(v)


def _has_recipient(args: dict) -> bool:
    if _real_recipient(args.get("to_user")) or _real_recipient(args.get("to")):
        return True
    for m in (args.get("messages") or []):
        if isinstance(m, dict) and (_real_recipient(m.get("to"))
                                    or _real_recipient(m.get("to_user"))):
            return True
    return False


def resolve_self_recipient(tool: str, args: dict, query: str) -> dict:
    """Canonicalizza gli args di un send-email self-targeted. Ritorna `args`
    (eventualmente copia). Mai solleva."""
    if tool != "send_messages" or not isinstance(args, dict):
        return args
    if _has_recipient(args):
        return args
    q = query or ""
    via = str(args.get("via_channel") or "").strip().lower()
    _resolver_seed.ensure_registered()
    if not (via in _EMAIL_VIA
            or _detlex.match("resolver.email_channel_request", q)):
        return args  # chat/auto senza parola-email → path "mandami=chat" (ea1ba7e)
    try:
        from compound_decomposer import _send_has_explicit_recipient
        if _send_has_explicit_recipient(q):
            return args  # esterno nominato → no misroute
    except Exception:
        pass
    actor_email = args.get("_actor_email")
    if not actor_email:
        return args  # identità ignota → l'executor segnali (§2.8), niente invenzioni
    out = dict(args)
    if via not in _EMAIL_VIA:
        out["via_channel"] = "email"
    # to_user placeholder a livello top → rimuovi (usa il path 'to' classico).
    if out.get("to_user") and not _real_recipient(out.get("to_user")):
        out.pop("to_user", None)
    # §2.4: coerci `messages` a lista di dict, poi inietta un destinatario REALE.
    msgs = out.get("messages")
    if isinstance(msgs, dict):
        msgs = [msgs]
    elif isinstance(msgs, str):
        msgs = [{"body": msgs}]
    elif not isinstance(msgs, list):
        msgs = []
    norm = [(m if isinstance(m, dict) else {"body": str(m)}) for m in msgs] or [{}]

    def _fix(m: dict) -> dict:
        m = dict(m)
        if not _real_recipient(m.get("to")):
            m["to"] = actor_email
        if m.get("to_user") and not _real_recipient(m.get("to_user")):
            m.pop("to_user", None)
        return m

    out["messages"] = [_fix(m) for m in norm]
    return out


class MessageRecipients:
    """Resolve approved user references on the host. Keep identity data here."""

    @classmethod
    def for_action(cls, executor, action, args, *, owner, actor):
        if not action or "to_user" not in action.get("destinations", ()):
            return None
        from capabilities import effective_capabilities

        caps = effective_capabilities(executor.capabilities, executor.args_schema, args)
        delegate = (action["action"] == "send" and action["object"] == "messages"
                    and args.get("client") in (None, "", "metnos") and not args.get("attachments")
                    and any(c.get("name") == "channel:out" and c.get("hint") == ["api.telegram.org"]
                            for c in caps))
        return cls(args, owner=owner, actor=actor, delegate=delegate)

    def __init__(self, args, *, owner, actor, delegate=False):
        self.owner = owner
        self.deliveries = {}
        self.failures = []
        self.identities = {}
        self.args = dict(args)
        default = self.args.pop("to_user", None)
        self.args.pop("actor", None)
        self.args.pop("_actor_email", None)
        messages = args.get("messages")
        if not isinstance(messages, list) or len(messages) > 50:
            return  # The dispatcher rejects malformed or oversized batches.
        self.args["messages"] = output = []
        for index, message in enumerate(messages):
            if not isinstance(message, dict):
                output.append(message)
                continue
            item = dict(message)
            for key in ("recipient_id", "recipient_name", "recipient_user_id", "target"):
                item.pop(key, None)
            targets = item.pop("to_user", None)
            if targets is None:
                targets = default
            if targets is not None and item.get("in_reply_to") is None:
                via = item.get("via_channel") or args.get("via_channel") or "auto"
                item.pop("to", None)
                item["to_user"] = []
                for target in (targets if isinstance(targets, list) else [targets]) or [""]:
                    value = target.strip() if isinstance(target, str) else ""
                    if "@" in value:
                        # Explicit addresses and chat IDs retain their channel checks.
                        item["to_user"].append(value)
                        continue
                    destination = self._resolve(index, value, via, owner, actor)
                    if (delegate and destination and destination["channel"] == "telegram"
                            and not item.get("attachments")):
                        from backends.messages.telegram_bot import message_text

                        # Only a verified ID and the final text. No paths, child
                        # output or forwarding instructions enter the delegation.
                        if all(isinstance(item.get(k) or "", str) for k in ("body", "text", "body_html", "subject")):
                            key = (str(destination["recipient_id"]), message_text(item))
                            self.deliveries.setdefault(key, index)
                            continue
                    if destination:
                        item["to_user"].append(destination)
            output.append(item)
        # Keep the original indices in mixed batches. Do not start a child
        # when every destination failed before dispatch.
        if self.failures and not self.deliveries and all(isinstance(m, dict) and m.get("to_user") == [] for m in output):
            output.clear()

    def _resolve(self, index, target, via, owner, actor):
        import users
        from messages import get
        from vaglio import check_cross_user_send

        def fail(reason, key, **details):
            self.failures.append(dict(index=index, target=target, error_class=reason,
                                      error_code=key, error=get(key), **details))

        try:
            sender = (next(iter(users.list_users(role="host")), None) if owner == "host"
                      else users.get_user(owner))
            if not sender or not target:
                return fail("user_not_found", "ERR_USER_NOT_FOUND")
            principal = "host" if sender["role"] == "host" else sender["id"]
            user_id = sender["id"] if target in (actor, "${RUNTIME:actor}", principal) else target
            channels = ("telegram", "mail") if via == "auto" else ("mail" if via == "email" else via,)
            for channel in channels:
                if channel not in ("mail", "telegram"):
                    break
                entry, = users.resolve_recipients([user_id], channel)
                user = entry["user"]
                if not user:
                    return fail("user_not_found", "ERR_USER_NOT_FOUND")
                ident = dict(recipient_user_id=user["id"], recipient_name=user["name"])
                if not check_cross_user_send(principal, user["id"], channel)["allowed"]:
                    return fail("cross_user_send_blocked", "ERR_VAGLIO_REQUIRED", **ident)
                if not entry["error"]:
                    rid = entry["recipient_id"]
                    self.identities[channel, rid] = dict(target=target, **ident)
                    return dict(channel="email" if channel == "mail" else channel, recipient_id=rid)
        except (sqlite3.Error, OSError):
            return fail("user_service_unavailable", "ERR_USER_SERVICE_UNAVAILABLE")
        return fail("channel_not_verified", "ERR_NO_VERIFIED_CHANNEL" if via == "auto" else "ERR_CHANNEL_NOT_PAIRED")

    def complete(self, result, *, turn_id=None, exited=True):
        """Restore the public receipts and the failures of individual targets."""
        from executor_helpers import vector_result

        if self.deliveries:
            from backends.messages.telegram_bot import deliver_once

            pending, self.deliveries = self.deliveries, {}
            entries, failed = result.get("results"), result.get("failed")
            # Only a completed dispatch, including an independently failed
            # mailbox, can finish a batch. A prompt or process failure cannot.
            if result.get("decision") or result.get("error"):
                return result
            if (not exited or not isinstance(entries, list) or not isinstance(failed, list)
                    or not all(isinstance(item, dict) for item in entries + failed)
                    or {k: v for k, v in result.items() if not k.startswith("_")} !=
                    vector_result(entries, failed, entry_key="results")):
                from messages import get
                code = "ERR_DURABLE_RESULT_CONTRACT_VIOLATION"
                return dict(ok=False, error_code=code, error=get(code))
            delivered, errors = deliver_once(pending, owner=self.owner, turn_id=turn_id)
            result.update(vector_result(entries + delivered, failed + errors, entry_key="results"))
        entries = result.get("results", [])
        for receipt in entries:
            if "target" not in receipt:
                receipt.update(self.identities.get((receipt.get("channel"), receipt.get("recipient_id")), {}))
        if self.failures:
            result.update(vector_result(entries, self.failures + result.get("failed", []), entry_key="results"))
            if not entries and not result.get("error"):
                result.update({k: self.failures[0][k] for k in ("error", "error_class", "error_code")})
        return result
