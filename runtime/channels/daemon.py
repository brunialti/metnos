"""runtime.channels.daemon — main loop che lega un Channel al runtime.

Modello semplice (v1.1 MVP): un solo processo, un solo canale per istanza,
nessun threading. Long-poll del canale (Telegram = ~25s di attesa naturale)
+ chiamata sincrona a run_turn + risposta.

Uso dalla radice del repository:
    python3 -m runtime.channels.daemon              # default: TelegramChannel
    python3 -m runtime.channels.daemon --dry-run    # esegue ma non invia la risposta

Sicurezza:
- I sender devono essere riconosciuti dal modulo `pairing`. Il primo
  messaggio del `default_chat_id` (da credentials.env) viene auto-pairato
  come Full (bootstrap dev).
- Comando `/pair PAIR.<...>.<...>`: consuma il codice firmato e registra
  il pairing per quel channel+sender_id. Niente run_turn.
- Su exception di run_turn: log + risposta di errore al sender, daemon
  prosegue. Niente crash sul singolo turno.
"""
from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import re
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Annotated

sys.path.insert(0, str(Path(__file__).parent.parent))

import agent_server  # noqa: E402
import approval_registry  # noqa: E402
import pairing  # noqa: E402
from progress import NullProgress, TelegramProgress  # noqa: E402
from . import Channel, ChannelNotConfigured, InboundMessage, OutboundMessage  # noqa: E402
from .telegram import TelegramChannel  # noqa: E402
import config as _C  # noqa: E402  §7.11
import detection_lexicon as _dl  # noqa: E402  lessici NL traducibili
from detection_lexicon import question_ending  # noqa: E402
import detection_lexicon_seed_dialog as _dialog_cancel_lex  # noqa: E402
from messages import get as _msg  # noqa: E402  §11 i18n (fonte unica)
from credential_intake import scrub_sensitive_text  # noqa: E402
from tutor_boundary import (  # noqa: E402
    answer as _tutor_boundary_answer,
    telegram_principal as _tutor_telegram_principal,
    unavailable_answer as _tutor_unavailable_answer,
)

log = logging.getLogger("metnos.daemon")

DAEMON_LOCKFILE = Path(os.environ.get(
    "METNOS_DAEMON_LOCKFILE",
    str(_C.PATH_USER_STATE / "daemon.lock"),
))

# Burst aggregation per media_group_id (ADR 0092, 5/5/2026): Telegram invia
# album come messaggi separati con stesso `media_group_id` in arrivo a
# stretto giro (≤ 1-2 s). Accumuliamo i path delle foto fino al timeout o
# al primo update non-photo dello stesso sender, poi processiamo l'ultimo
# messaggio del gruppo come "carrier" della query (caption).
MEDIA_GROUP_BUFFER_DIR = Path("/tmp/metnos_uploads/_pending_burst")
MEDIA_GROUP_TTL_S = 1.5  # finestra di accumulo per gruppi multi-foto

# Cap-expand pending state (the design guide 2.11): file per sender_id che memorizza
# la proposta di rilancio con cap esteso emessa nel turno precedente.
# Quando l'utente risponde "sì" il daemon rilancia con cap nuovo; "no" pulisce.
CAP_PENDING_DIR = _C.PATH_USER_STATE / "cap_pending"
CAP_PENDING_TTL_S = 600  # 10 min: oltre, la proposta scade.
# Pattern conferma sì/no migrati a detection_lexicon (concept regex
# `confirm.yes` / `confirm.no`); vedi detection_lexicon_seed.


def _cap_pending_path(sender_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(sender_id))
    return CAP_PENDING_DIR / f"{safe}.json"


def _cap_pending_save(sender_id, original_query, proposal, turn_id, *,
                      owner_user_id: str):
    """Persist one approval/dialog proposal in its logical-owner scope.

    ``sender_id`` is only a delivery address and may later be rebound to a
    different Metnos user.  The durable owner is therefore mandatory and is
    checked again by every reader before any clear-text query or proposal is
    returned.
    """
    owner_user_id = str(owner_user_id or "").strip()
    if not owner_user_id:
        raise ValueError("cap-pending owner_user_id is required")
    CAP_PENDING_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(CAP_PENDING_DIR, 0o700)
    except OSError:
        pass
    p = _cap_pending_path(sender_id)
    payload = json.dumps({
        "ts": time.time(),
        "owner_user_id": owner_user_id,
        "turn_id": turn_id,
        "original_query": original_query,
        "proposal": proposal,
    }, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{p.name}.", suffix=".tmp", dir=str(CAP_PENDING_DIR))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(payload)
            fp.flush()
            os.fsync(fp.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, p)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


def _cap_pending_load(sender_id, *, owner_user_id: str):
    """Load a proposal only for its authenticated logical owner.

    Pre-owner records and rows left behind after a channel is rebound are
    deliberately unusable and removed.  This is a fail-closed migration: a
    pending approval must never cross user boundaries merely because the two
    users shared the same Telegram chat/device address at different times.
    """
    owner_user_id = str(owner_user_id or "").strip()
    if not owner_user_id:
        return None
    p = _cap_pending_path(sender_id)
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if str(d.get("owner_user_id") or "") != owner_user_id:
        try:
            p.unlink()
        except OSError:
            pass
        return None
    if time.time() - float(d.get("ts", 0)) > CAP_PENDING_TTL_S:
        try: p.unlink()
        except OSError: pass
        return None
    return d


def _cap_pending_actionable(sender_id, *, owner_user_id: str) -> bool:
    """A completed form cannot make a new request look like a pending reply."""
    pending = _cap_pending_load(sender_id, owner_user_id=owner_user_id)
    if not pending:
        return False
    proposal = pending.get("proposal") or {}
    if not isinstance(proposal, dict):
        return False
    if proposal.get("kind") != "get_inputs_response":
        return True
    import dialog_pending

    dialog_id = proposal.get("dialog_id") or ""
    state = dialog_pending.load_pending(
        proposal.get("sender_for_state") or sender_id,
        dialog_id, owner_user_id=owner_user_id,
    )
    if not state or state.get("completed") or state.get("cancelled"):
        return False
    if dialog_pending.is_expired(state):
        return False
    dialog = state.get("dialog") or []
    try:
        return 0 <= int(state.get("step_index") or 0) < len(dialog)
    except (TypeError, ValueError):
        return False


def _cap_pending_clear(sender_id):
    p = _cap_pending_path(sender_id)
    try: p.unlink()
    except FileNotFoundError: pass


def purge_cap_pending_owner(owner_user_id: str) -> int:
    """Remove every cap-pending row owned by ``owner_user_id``.

    Legacy rows without an owner are unusable by definition and are swept as
    well.  Corrupt rows are also removed because they cannot be attributed or
    consumed safely.
    """
    expected = str(owner_user_id or "").strip()
    if not expected or not CAP_PENDING_DIR.is_dir():
        return 0
    removed = 0
    for path in CAP_PENDING_DIR.glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            stored = str(payload.get("owner_user_id") or "")
        except (OSError, json.JSONDecodeError, TypeError):
            stored = ""
        if stored not in ("", expected):
            continue
        try:
            path.unlink()
            removed += 1
        except FileNotFoundError:
            pass
    return removed


def _media_group_path(sender_id: str, group_id: str) -> Path:
    safe_s = re.sub(r"[^A-Za-z0-9_.-]", "_", str(sender_id))
    safe_g = re.sub(r"[^A-Za-z0-9_.-]", "_", str(group_id))
    return MEDIA_GROUP_BUFFER_DIR / safe_s / f"{safe_g}.json"


def _media_group_load(sender_id: str, group_id: str) -> dict | None:
    p = _media_group_path(sender_id, group_id)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _media_group_save(sender_id: str, group_id: str, data: dict) -> None:
    p = _media_group_path(sender_id, group_id)
    try:
        _C.write_private_text(
            p, json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _media_group_sweep_expired(now: float | None = None) -> list[tuple[str, str, dict]]:
    """Sweep buffer scaduti: ritorna [(sender_id, group_id, data)] dei gruppi
    pronti da processare (last_seen + TTL < now). Side-effect: rimuove i
    file processati."""
    if now is None:
        now = time.time()
    out: list[tuple[str, str, dict]] = []
    if not MEDIA_GROUP_BUFFER_DIR.exists():
        return out
    for sender_dir in MEDIA_GROUP_BUFFER_DIR.iterdir():
        if not sender_dir.is_dir():
            continue
        for f in sender_dir.glob("*.json"):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                try: f.unlink()
                except OSError: pass
                continue
            last = float(data.get("last_seen") or 0)
            if now - last >= MEDIA_GROUP_TTL_S:
                out.append((sender_dir.name, f.stem, data))
                try: f.unlink()
                except OSError: pass
    return out


# Punctuation a reply may carry around the word without changing it.
_REPLY_PUNCTUATION = " \t\r\n.,;:!…\"'«»()[]{}*>-_"


def _fold_reply(text: str) -> str:
    """NFKC + lowercase + trim: one canonical form for every reply.

    NFKC first, so the Turkish dotted capital, the fullwidth characters and
    the decomposed accents collapse onto the same forms the lexicon lists:
    without it «Sİ» and «sìstema» were a yes.
    """
    import unicodedata
    return unicodedata.normalize("NFKC", text or "").strip().lower()


def _normalize_reply(text: str) -> str:
    """Strip punctuation and spacing so a reply can be compared as a word."""
    return _fold_reply(text).strip(_REPLY_PUNCTUATION)


def _classify_yes_no(text: str, *, allow_technical: bool = False) -> str:
    """Classify a reply as 'yes', 'no' or 'other'.

    The whole reply, stripped of punctuation, must BE a confirmation form.
    Not containment, not "starts with": consent is not something one reads
    between the lines of a sentence.

    Two weaker rules were tried and measured before this one. Containment
    made «come si fa?» a yes, because Italian writes the impersonal «si»
    everywhere. Anchoring to the first word fixed that family and left three
    more open — «ok mostrami i file» (starts the pending privileged command
    instead of the request), «si può fare?», «ok aspetta» — and the attempt
    to patch them with a list of negators was a blacklist over an open
    domain: objection and deferral in natural language have no end, and every
    gap in the list is a consent that was never given.

    The strict rule costs nothing, and this is measured rather than assumed:
    over the 1473 short replies of the real turn history it differs from the
    anchored rule on three unique strings, and on all three the anchored rule
    was the one that was wrong — «annulla ultima azione» is an undo request,
    read as a refusal to something else. Zero real confirmations lost.

    It is also the rule `parse_step_value` already applies to a dialog step:
    one door, one criterion.
    """
    if not text or len(text) > 30 or question_ending(text) is not False:
        return "other"
    norm = _normalize_reply(text)
    if not norm:
        return "other"
    if allow_technical:
        if norm in ("true", "1"):
            return "yes"
        if norm in ("false", "0"):
            return "no"
    yes = norm in _dialog_forms("confirm.yes")
    no = norm in _dialog_forms("confirm.no")
    if yes and no:
        # A form claimed by both lists carries no decision. The lists are
        # translated per language, so the overlap is a localization defect,
        # and the safe reading of a defect is "ask again", never "consent
        # granted".
        return "other"
    if yes:
        return "yes"
    if no:
        return "no"
    return "other"


PAIR_COMMAND: Annotated[str, "metnos.input_protocol"] = "/pair "
# Multi-user pairing token (ADR 0083, 4/5/2026).
START_COMMAND: Annotated[str, "metnos.input_protocol"] = "/start "
LEVEL_BLOCKS_RUN = {"ReadOnly"}  # questi non ottengono run_turn (per ora)


def _format_dialog_completion(dialog, new_state, title: str) -> str:
    """Summary di completamento dialogo (§11 i18n, fonte unica #102): header
    MSG_DIALOG_COMPLETED + righe var→valore con mascheratura credentials."""
    from messages import get as _msg
    lines = [_msg("MSG_DIALOG_COMPLETED", title=title)]
    for s in dialog:
        v = s.get("var")
        k = (s.get("schema") or {}).get("kind")
        val = (new_state.get("values_collected") or {}).get(v)
        if k == "credentials" or (s.get("schema") or {}).get("secret"):
            lines.append(f"  {v}: ********")
        else:
            lines.append(f"  {v}: {val}")
    return "\n".join(lines)


def _format_turn_result(result) -> str:
    """Riduce un TurnLog a una risposta testuale per il canale."""
    if hasattr(result, "final_message") and result.final_message:
        msg = result.final_message
        # Marcatore device per i canali SOLO-TESTO (Telegram): il web ha la
        # meta line strutturata (`target_device`), qui invece serve nel testo.
        # Separazione dei livelli (2026-07-04): `_apply_device_tag` non antepone
        # più il 📍; lo aggiunge il formattatore di canale.
        _dev = getattr(result, "target_device", None)
        if _dev and not msg.startswith("📍"):
            msg = f"📍 {_dev}\n\n{msg}"
        return msg
    from request_action_authority import REFUSED

    if getattr(result, "error_class", "") == REFUSED:
        return ""
    if hasattr(result, "final_kind"):
        return _msg("MSG_TURN_NO_TEXT", kind=result.final_kind)
    return str(result)


def _dialog_forms(concept: str) -> frozenset:
    """Lowercase surface forms of a lexicon concept, for exact comparison.

    Reads the same concept `_classify_yes_no` matches on, so the two never
    drift apart. The lexicon caches per (concept, language) and invalidates
    itself on write, so this stays a dictionary lookup after the first call.

    Consent is fail-closed: a missing, pending, stale or unreviewed resource
    returns no forms.  Reintroducing a private fallback here would let a broken
    localization bypass the same gate that is meant to protect confirmation.
    """
    try:
        return frozenset(
            f.lower() for f in _dl.native_ready_forms(
                concept,
                require_manual=True,
                include_reviewed_baselines=True,
            )
        )
    except Exception:  # noqa: BLE001 — unavailable consent stays unavailable
        log.warning("lessico di conferma non disponibile per %r", concept)
        return frozenset()


def parse_step_value(raw: str, schema: dict) -> tuple[bool, object, str]:
    """Parser deterministico di una risposta utente secondo `schema.kind`
    (ADR 0090). Ritorna `(ok, value, error)`. Niente LLM.

    Kinds supportati MVP:
      - text / file_path / location: pass-through (location come stringa
        "lat,lon" oppure "indirizzo"; resolution lasciata a step esterni).
      - credentials: pass-through (la mascheratura e' UI, non parsing).
      - yes_no: tollerante (si/sì/yes/y/ok/true ↔ no/n/false/0).
      - choice: deve coincidere (case-insensitive) con uno dei choices,
        oppure essere l'indice 1-based del choice.
      - multi_choice: CSV o newline-separated; ogni token deve matchare.
      - number: int/float secondo il valore.
      - date: ISO YYYY-MM-DD oppure variante DD/MM/YYYY (best-effort).
    """
    from messages import get as _msg  # §11 i18n: niente stringhe hardcoded
    kind = (schema or {}).get("kind")
    s = (raw or "").strip()
    if not s:
        return False, None, _msg("ERR_DIALOG_PARSE_EMPTY")
    if kind in ("text", "credentials", "file_path", "location"):
        return True, s, ""
    if kind == "browser_session":
        return ((True, True, "") if s == "true" else
                (False, None, _msg("MSG_BROWSER_USER_PROMPT")))
    if kind == "yes_no":
        decision = _classify_yes_no(s, allow_technical=True)
        if decision == "yes":
            return True, True, ""
        if decision == "no":
            return True, False, ""
        return False, None, _msg("ERR_DIALOG_PARSE_YESNO")
    if kind == "number":
        separators = _dl.native_ready_forms(
            "parser.writing.decimal_separator", require_manual=True,
        )
        separator = next((form for form in separators if form in s), None)
        try:
            if separator:
                whole, _, fraction = s.partition(separator)
                if "." not in whole and "." not in fraction:
                    return True, float(f"{whole}.{fraction}"), ""
            elif re.fullmatch(r"[+-]?\d(?:_?\d)*[eE][+-]?\d(?:_?\d)*", s):
                return True, float(s), ""
            else:
                return True, int(s), ""
        except ValueError:
            pass
        return False, None, _msg("ERR_DIALOG_PARSE_NUMBER")
    if kind == "date":
        m_iso = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", s)
        if m_iso:
            return True, s, ""
        m_eu = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", s)
        if m_eu:
            d, m, y = m_eu.groups()
            return True, f"{int(y):04d}-{int(m):02d}-{int(d):02d}", ""
        return False, None, _msg("ERR_DIALOG_PARSE_DATE")
    if kind == "choice":
        choices = (schema or {}).get("choices") or []
        # Choices possono essere stringhe (esplicite) o dict {label, value}
        # (derivati da entries via display_template, ADR 0127).
        for c in choices:
            if isinstance(c, dict):
                if str(c.get("value", "")).lower() == s.lower():
                    return True, c.get("value"), ""
                if str(c.get("label", "")).lower() == s.lower():
                    return True, c.get("value"), ""
            else:
                if str(c).lower() == s.lower():
                    return True, c, ""
        try:
            idx = int(s)
            if 1 <= idx <= len(choices):
                pick = choices[idx - 1]
                if isinstance(pick, dict):
                    return True, pick.get("value"), ""
                return True, pick, ""
        except ValueError:
            pass
        # Messaggio: usa label se dict, altrimenti str.
        def _label(c):
            return c.get("label", c.get("value", "?")) if isinstance(c, dict) else str(c)
        return False, None, _msg("ERR_DIALOG_PARSE_CHOICE",
                                 choices=", ".join(_label(c) for c in choices))
    if kind == "choice_with_preview":
        # Schema PR5: options=[{value,label,preview_image_path}]. In
        # modalita' dialogue (fallback >10 opzioni) l'utente risponde
        # col `value` letterale, col `label` esatto, oppure con l'indice
        # 1-based. Ritorniamo sempre il `value` (consumato dal callback).
        options = (schema or {}).get("options") or []
        for opt in options:
            if str(opt.get("value", "")).lower() == s.lower():
                return True, opt.get("value"), ""
            if str(opt.get("label", "")).lower() == s.lower():
                return True, opt.get("value"), ""
        try:
            idx = int(s)
            if 1 <= idx <= len(options):
                return True, options[idx - 1].get("value"), ""
        except ValueError:
            pass
        return False, None, _msg("ERR_DIALOG_PARSE_CHOICE",
            choices=", ".join(str(opt.get("label", opt.get("value", "?")))
                              for opt in options))
    if kind == "multi_choice":
        choices = (schema or {}).get("choices") or []
        tokens = [t.strip() for t in s.replace("\n", ",").split(",") if t.strip()]
        picked = []
        for tok in tokens:
            match = None
            for c in choices:
                if str(c).lower() == tok.lower():
                    match = c; break
            if match is None:
                try:
                    idx = int(tok)
                    if 1 <= idx <= len(choices):
                        match = choices[idx - 1]
                except ValueError:
                    pass
            if match is None:
                return False, None, _msg("ERR_DIALOG_PARSE_TOKEN",
                    token=tok, choices=", ".join(str(c) for c in choices))
            picked.append(match)
        return True, picked, ""
    return False, None, _msg("ERR_DIALOG_PARSE_KIND", kind=kind)


class ChannelDaemon:
    """Loop poll → run_turn → send su un Channel."""

    def __init__(
        self,
        channel: Channel,
        *,
        run_turn=None,
        dry_run: bool = False,
        bootstrap_default_sender: bool = True,
    ):
        self.channel = channel
        self.run_turn = run_turn  # iniettabile per test; default = lazy import
        self.dry_run = dry_run
        self.bootstrap_default_sender = bootstrap_default_sender
        self._stop = False
        # Sync pairings.db → users.user_channels al boot: riconcilia bootstrap
        # Telegram (default_chat_id) + /pair PAIR.<token> coi binding identita'
        # multi-user (ADR 0083). Senza questo /admin/users mostra channels=[]
        # per host bootstrappato. Idempotente, deterministico (§7.9).
        try:
            # runtime/ già su sys.path (channels VIVE in runtime/).
            import users_pairings_sync as _ups
            _stats = _ups.sync_pairings_to_user_channels()
            log.info("users_pairings_sync at daemon start (%s): %s",
                      channel.name, _stats)
        except Exception as ex:
            log.warning("users_pairings_sync at daemon start failed: %s", ex)

        # Sync users.email → user_channels(channel="mail"): popola pairing
        # email implicito dai dati anagrafici (14/5/2026). Senza, send_messages
        # fallisce con channel_not_paired per utenti con email in users ma
        # mancante in user_channels. Idempotente §7.9.
        try:
            import users_email_sync as _ues
            _e_stats = _ues.sync_users_email_to_user_channels()
            log.info("users_email_sync at daemon start (%s): %s",
                      channel.name, _e_stats)
        except Exception as ex:
            log.warning("users_email_sync at daemon start failed: %s", ex)

    def _resolve_run_turn(self):
        if self.run_turn is not None:
            return self.run_turn
        # Lazy import per evitare ciclo
        from agent_runtime import run_turn as _rt
        return _rt

    def stop(self):
        self._stop = True

    def _send_text(self, recipient: str, text: str, reply_to: str | None = None) -> dict:
        if self.dry_run:
            log.info("dry-run: avrei inviato a %s: %r", recipient, text[:120])
            return {"ok": True, "dry_run": True}
        return self.channel.send(
            recipient=recipient,
            message=OutboundMessage(text=text, reply_to=reply_to),
        )

    def _consume_tutor_handoff_reply(
            self, msg: InboundMessage, principal: dict | None, *,
            admit_only_valid: bool = False) -> dict | None:
        """Consume a typed fallback for the declarative Tutor consent gate.

        Inline buttons use the universal ``dlg:`` callback path.  This twin
        path preserves the channel-independent contract advertised in the
        answer (the user may also type an index or localized label).  It
        recognizes the callback type from persisted state; no wording or
        intent phrase is matched here.
        """

        if not isinstance(principal, dict):
            return None
        principal_owner = str(principal.get("user_id") or "")
        try:
            import dialog_pending as _dp
            pending = _dp.list_pending(
                msg.sender_id, owner_user_id=principal_owner)
        except Exception:
            return None
        state = next((item for item in reversed(pending)
                      if (item.get("on_complete") or {}).get("type")
                      == "tutor_handoff"), None)
        if state is None:
            return None
        owner = str(state.get("owner_user_id") or "")
        if not owner or owner != str(principal.get("user_id") or ""):
            return {"ok": False, "reason": "dialog_owner_mismatch"}
        dialog = state.get("dialog") or []
        index = int(state.get("step_index") or 0)
        if index >= len(dialog):
            return {"ok": False, "reason": "dialog_inconsistent"}
        step = dialog[index]
        valid, parsed_value, parse_error = parse_step_value(
            msg.text, step.get("schema") or {})
        if not valid and admit_only_valid:
            return None
        if not valid:
            self._send_text(
                msg.sender_id,
                _msg(
                    "MSG_DIALOG_STEP_REPROMPT",
                    err=parse_error or "invalid_value",
                    n=index + 1,
                    total=len(dialog),
                    prompt=_dp.step_prompt(step, ""),
                ),
                reply_to=msg.message_id,
            )
            return {"ok": False, "reason": "dialog_invalid_choice"}
        result = _dp.consume_pending_step(
            msg.sender_id,
            str(state.get("dialog_id") or ""),
            str(step.get("var") or ""),
            parsed_value,
            owner_user_id=principal_owner,
            source="telegram_chat",
        )
        if not result.get("ok"):
            self._send_text(
                msg.sender_id,
                _msg(
                    "MSG_DIALOG_STEP_REPROMPT",
                    err=result.get("error") or "invalid_value",
                    n=index + 1,
                    total=len(dialog),
                    prompt=_dp.step_prompt(step, ""),
                ),
                reply_to=msg.message_id,
            )
            return {"ok": False, "reason": "dialog_invalid_choice"}
        if not result.get("completed"):
            return {"ok": True, "tutor_handoff_pending": True}
        completed = result.get("state") or state
        callback_text = self._on_get_inputs_completed(
            completed,
            actor=str(principal.get("actor") or "host"),
        )
        if callback_text:
            self._send_text(
                msg.sender_id, callback_text, reply_to=msg.message_id)
        return {"ok": True, "tutor_handoff_completed": True}

    def _consume_closed_cap_reply(
            self, msg: InboundMessage, principal: dict,
            *, actor: str) -> dict | None:
        """Consume only an unambiguous closed pending reply.

        This path is safe while Tutor is technically unavailable: arbitrary
        prose never reaches a location/text/credentials consumer and never
        clears its state.
        """

        owner_user_id = str(principal.get("user_id") or "").strip()
        pending = _cap_pending_load(
            msg.sender_id, owner_user_id=owner_user_id)
        if not pending:
            return None
        proposal = pending.get("proposal") or {}
        kind = proposal.get("kind")
        if kind in {"admin_approval", "approval_required"}:
            answer = _classify_yes_no(msg.text)
            # `_classify_yes_no` returns "yes" | "no" | "other", never None:
            # the `is None` guard never fired, so "other" — that is, ANY
            # sentence that was not a no — fell into the executing branch.
            # With an `admin_approval` card open, answering «boh» started the
            # privileged command with the consent already signed. An approval
            # is granted by saying yes, not by failing to say no.
            if answer not in ("yes", "no"):
                return None
            _cap_pending_clear(msg.sender_id)
            if answer == "no":
                sent = self._send_text(
                    msg.sender_id, _msg("MSG_CAP_PROPOSAL_DECLINED"),
                    reply_to=msg.message_id,
                )
                return {"ok": bool(sent.get("ok")),
                        f"{kind}_no": True}
            response = (
                self._consume_admin_approval(
                    proposal, actor=actor,
                    owner_user_id=owner_user_id)
                if kind == "admin_approval"
                else self._consume_approval_required(
                    proposal, actor=actor,
                    owner_user_id=owner_user_id)
            )
            if response:
                self._send_text(
                    msg.sender_id, response, reply_to=msg.message_id)
            return {"ok": True, f"{kind}_yes": True}
        if kind != "get_inputs_response":
            return None
        try:
            from dialog_pending import routes_chat_text
            from .inline_ui import sender_state_candidates, load_pending_state
            candidates = sender_state_candidates(
                self.channel.name, msg.sender_id, actor=actor,
                sender_for_state=proposal.get("sender_for_state"),
            )
            state, _ = load_pending_state(
                str(proposal.get("dialog_id") or ""), candidates,
                owner_user_id=owner_user_id)
            if (state is None
                    or str(state.get("owner_user_id") or "") != owner_user_id
                    or not routes_chat_text(state)):
                return None
            dialog = state.get("dialog") or []
            index = int(state.get("step_index") or 0)
            if index >= len(dialog):
                return None
            schema = dialog[index].get("schema") or {}
            schema_kind = str(schema.get("kind") or "text")
            cancel_decision = _dialog_cancel_lex.exact_match(msg.text or "")
            cancel = cancel_decision is True
            cancel_unavailable = cancel_decision is None
            if schema_kind in {
                    "text", "credentials", "file_path", "location"} \
                    and not (cancel or cancel_unavailable):
                return None
            valid, _, _ = parse_step_value(msg.text, schema)
            if not valid and not (cancel or cancel_unavailable):
                return None
        except Exception:
            log.warning("closed cap validation failed", exc_info=True)
            return None
        reply, completed, summary = self._consume_get_inputs_response(
            proposal, msg.text, actor=actor, sender_id=msg.sender_id,
            owner_user_id=owner_user_id)
        if reply is not None:
            self._send_text(msg.sender_id, reply, reply_to=msg.message_id)
        if cancel or cancel_unavailable:
            _cap_pending_clear(msg.sender_id)
            return {
                "ok": True,
                "get_inputs_cancelled": True,
                "dialog_cancel_unavailable": cancel_unavailable,
            }
        if completed:
            try:
                import dialog_pending as _dp
                completed_state = _dp.load_pending(
                    proposal.get("sender_for_state") or msg.sender_id,
                    proposal.get("dialog_id") or "",
                    owner_user_id=owner_user_id,
                ) or state
            except Exception:
                completed_state = state
            callback_msg = self._on_get_inputs_completed(
                completed_state, actor=actor)
            if summary:
                self._send_text(msg.sender_id, summary, reply_to=msg.message_id)
            if callback_msg:
                self._send_text(
                    msg.sender_id, callback_msg, reply_to=msg.message_id)
            _cap_pending_clear(msg.sender_id)
            return {"ok": True, "get_inputs_completed": True}
        return {"ok": True, "get_inputs_pending": True, "completed": False}

    def _push_pending_notices(self) -> int:
        """A.2 push (fase 7): consegna SUBITO gli avvisi «prossima-visita» ai
        destinatari di questo canale, senza aspettare che scrivano.

        `user_notices` è la coda per (channel, actor) usata dal risultato
        tardivo/differito (A.0/A.1/B.4). Su http resta prossima-visita
        (TurnLog.write la antepone al final); su telegram il daemon polla ogni
        ~25s → può PUSHARE. Itero i pairing del canale, risolvo l'actor
        canonico (stesso nome usato in append) e dreno una sola volta per
        actor (drain atomico: rimuove → nessuna doppia consegna col
        prossimo turno). Best-effort: un errore non ferma il loop. Ritorna il
        numero di avvisi inviati."""
        sent = 0
        try:
            import pairing
            import user_notices
            import users
            from user_lifecycle import OwnerUnavailable, owner_session
            seen: set[str] = set()
            for p in pairing.list_pairings():
                if p.channel != self.channel.name or not p.sender_id:
                    continue
                owner = users.find_user_by_recipient(p.channel, p.sender_id)
                owner_user_id = str((owner or {}).get("id") or "")
                if not owner_user_id or owner_user_id in seen:
                    continue
                seen.add(owner_user_id)
                try:
                    with owner_session(owner_user_id):
                        live = users.find_user_by_recipient(
                            p.channel, p.sender_id)
                        if (live is None or str(live.get("id") or "")
                                != owner_user_id):
                            continue
                        actor = str(live.get("name") or "")
                        notices = user_notices.drain(
                            p.channel, actor,
                            owner_user_id=owner_user_id)
                        for text in notices:
                            self._send_text(p.sender_id, text)
                            sent += 1
                except OwnerUnavailable:
                    continue
                except Exception:
                    log.exception("push notice ad %s fallito", p.sender_id)
        except Exception:
            log.exception("_push_pending_notices fallita (non blocca il loop)")
        return sent

    def _push_durable_workload_notices(self) -> int:
        """Deliver a bounded F10 outbox batch through this Telegram daemon.

        The durable feature gate keeps the established chat daemon completely
        inert until the long-running engine is explicitly enabled.  The
        adapter owns the lease protocol; this loop never drains or deletes a
        notification before the provider confirms it.
        """
        if self.channel.name != "telegram":
            return 0
        try:
            from durable_workloads.events import TelegramOutboxAdapter
            from durable_workloads.service import feature_enabled
            from durable_workloads.storage import DurableWorkloadStore

            if not feature_enabled():
                return 0
            with DurableWorkloadStore.open() as store:
                return TelegramOutboxAdapter(store, self.channel).deliver_once().sent
        except Exception:
            log.warning("durable_outbox_telegram_cycle_failed")
            return 0

    def _consume_admin_approval(self, proposal: dict, *,
                                 actor: str = "host",
                                 owner_user_id: str = "") -> str:
        """Esegui un admin pending dopo conferma utente (ADR 0088).

        Riprende argomenti originali + actor_consent_token dalla proposal,
        invoca direttamente admin via verb-unique registry. Niente PLANNER
        round-trip. Ritorna il testo da mandare all'utente come esito.
        """
        from loader import invoke_verb_unique
        args = dict(proposal.get("args_suggested") or {})
        try:
            res = invoke_verb_unique(
                "admin", caller="agent_runtime",
                intent=args.get("intent", ""),
                command_proposed=args.get("command_proposed", ""),
                credentials_domain=args.get("credentials_domain"),
                actor_consent_token=args.get("actor_consent_token"),
                actor=actor,
                owner_user_id=owner_user_id,
            )
        except (PermissionError, KeyError, RuntimeError) as e:
            log.exception("admin approval consume failed")
            return _msg("ERR_OP_FAILED", reason=f"{type(e).__name__}: {e}")
        if isinstance(res, dict):
            return res.get("summary") or json.dumps(res, ensure_ascii=False)[:600]
        return str(res)

    def _consume_approval_required(self, proposal: dict, *,
                                     actor: str = "host",
                                     owner_user_id: str = "") -> str:
        """Esegui un approval pending (find_images_indices build) dopo
        conferma utente. Direct invoke senza PLANNER (mirror del path HTTP
        in `http_routes_agent._apply_cap_pending`)."""
        executor_name = proposal.get("executor") or ""
        args = dict(proposal.get("args_suggested") or {})
        try:
            from loader import load_catalog
            cat = load_catalog(verify=True, include_synth=True)
            ex = cat.executors.get(executor_name)
            if ex is None:
                return _msg(
                    "ERR_CHAT_EXECUTOR_NOT_IN_CATALOG",
                    executor=executor_name,
                )
            import agent_runtime as _ar
            res = _ar.invoke_executor(
                ex, args, timeout_s=getattr(ex, "timeout_s", 30),
                actor=actor, channel="telegram",
                owner_user_id=owner_user_id,
            )
        except (PermissionError, KeyError, RuntimeError, TypeError) as e:
            log.exception("approval_required consume failed")
            return _msg("ERR_OP_FAILED", reason=f"{type(e).__name__}: {e}")
        if not isinstance(res, dict) or not res.get("ok"):
            err = ((res or {}).get("error") or _msg("MSG_ERR_UNKNOWN")
                   if isinstance(res, dict) else _msg("MSG_ORCH_NO_RESULT"))
            return _msg("MSG_ORCH_RELAUNCH_FAILED", detail=err)
        return res.get("summary") or json.dumps(res, ensure_ascii=False)[:600]

    def _parse_step_value(self, raw: str, schema: dict) -> tuple[bool, object, str]:
        """Wrapper di compatibilita': delega a `parse_step_value` modulo-level."""
        return parse_step_value(raw, schema)

    def _consume_get_inputs_response(self, proposal: dict, msg_text: str,
                                      *, actor: str = "host",
                                      sender_id: str = "",
                                      owner_user_id: str) -> tuple[str | None, bool, str | None]:
        """Consuma una risposta utente per un dialogo `get_inputs` pendente
        (ADR 0090). Ritorna `(reply_text, retry_original, completion_summary)`:

          - reply_text: testo da inviare subito (prossima domanda, errore di
            parsing, conferma di cancel). None = niente reply diretto.
          - retry_original: True se il dialogo e' COMPLETATO e il daemon deve
            ri-eseguire la query originale per chiudere il flow del PLANNER.
          - completion_summary: testo riassuntivo da inviare quando il
            dialogo si completa (mostra le var raccolte; mai i valori
            credentials in chiaro).
        """
        try:
            # runtime/ già su sys.path (channels VIVE in runtime/).
            import dialog_pending as _dp
        except ImportError as ex:
            log.warning("dialog_pending non disponibile: %s", ex)
            return None, False, None
        from messages import get as _msg  # §11 i18n: niente stringhe hardcoded

        dialog_id = proposal.get("dialog_id") or ""
        # Lookup multi-candidato (stesse chiavi di _handle_dialog_callback):
        # lo stato puo' essere salvato per actor logico (`telegram:host`,
        # orchestratore/executor via METNOS_ACTOR), per chat_id, o con la
        # chiave esplicita `sender_for_state` della proposta. Cosi' la
        # risposta TESTUALE risolve anche i dialoghi aperti da query
        # SCHEDULATE (cap_pending salvato per chat_id da recurring_tasks).
        from .inline_ui import sender_state_candidates, load_pending_state
        channel_name = getattr(self.channel, "name", "") or ""
        candidates = sender_state_candidates(
            channel_name, sender_id, actor=actor,
            sender_for_state=proposal.get("sender_for_state"),
        )
        state, hit_key = load_pending_state(
            dialog_id, candidates, owner_user_id=owner_user_id)

        if state is not None and not _dp.routes_chat_text(state):
            return None, False, None
        if state is not None and state.get("form_only"):
            return (_msg("MSG_FROZEN_PLAN_FORM_ONLY"), False, None)

        cancel_decision = _dialog_cancel_lex.exact_match(msg_text or "")
        if cancel_decision is not False:
            if state is not None:
                _dp.cancel_pending(state.get("sender_id") or hit_key,
                                   dialog_id,
                                   owner_user_id=owner_user_id,
                                   source="telegram_chat")
            if cancel_decision is None:
                return (_msg("ERR_EXT_SVC_UNAVAILABLE"), False, None)
            if state is not None:
                return (_msg("MSG_DIALOG_CANCELLED"), False, None)
            return (_msg("MSG_DIALOG_EXPIRED"), False, None)

        if state is None:
            return (_msg("MSG_DIALOG_EXPIRED"), False, None)
        sender_for_state = state.get("sender_id") or hit_key
        dialog = state.get("dialog") or []
        idx = int(state.get("step_index") or 0)
        if idx >= len(dialog):
            # Stato inconsistente: marca completed, segnala
            return None, True, None
        cur_step = dialog[idx]
        var = cur_step.get("var")
        schema = cur_step.get("schema") or {}
        schema_kind = (schema or {}).get("kind")
        ok, value, err = self._parse_step_value(msg_text, schema)
        if not ok:
            # Per dialog yes_no (cap-expand tipico): se l'utente scrive
            # un testo lungo (>10 char) invece di sì/no, e' una query
            # nuova — non un re-prompt. Cancel del dialogo (equivalente
            # a "no") e segnala al daemon di processare il messaggio
            # come turno nuovo. Senza questo l'utente resta bloccato.
            text_len = len((msg_text or "").strip())
            if schema_kind == "yes_no" and text_len > 10:
                _dp.cancel_pending(
                    sender_for_state, dialog_id,
                    owner_user_id=owner_user_id)
                # Marker speciale (None, None, None): il caller deve
                # leggere come "passthrough" e processare il messaggio
                # come query nuova.
                return None, False, None
            # Ri-prompt dello stesso step
            return (_msg("MSG_DIALOG_STEP_REPROMPT", err=err, n=idx+1,
                         total=len(dialog), prompt=_dp.step_prompt(cur_step)),
                    False, None)
        # Avanza lo stato
        cres = _dp.consume_pending_step(
            sender_for_state, dialog_id, var, value,
            owner_user_id=owner_user_id, source="telegram_chat")
        if not cres.get("ok"):
            return (_msg("MSG_DIALOG_STEP_ERROR", error=cres.get('error')),
                    False, None)
        if cres.get("completed"):
            new_state = cres["state"]
            # Summary all'utente (fonte unica #102: maschera credentials).
            summary = _format_dialog_completion(dialog, new_state,
                                                state.get("title", "?"))
            return None, True, summary
        # Prossimo step
        next_step = dialog[idx + 1]
        next_prompt = _dp.step_prompt(next_step)
        next_kind = (next_step.get("schema") or {}).get("kind")
        masked_hint = ""
        if next_kind == "credentials":
            masked_hint = "\n" + _msg("MSG_DIALOG_MASKED_HINT").removeprefix("\n")
        return (_msg("MSG_DIALOG_STEP_PROMPT", n=idx + 2, total=len(dialog),
                     prompt=next_prompt, hint=masked_hint),
                False, None)

    def _send_resume_media(self, sender_id: str, cr) -> None:
        """Media del resume dialog su Telegram (CompletionResult.attachments).

        Stessa forma dei turni normali: chunk da 10 (limite album Telegram),
        caption «Foto i-j di N». Solo immagini con path locale; i file restano
        elencati nel testo. Best-effort: un errore qui non blocca il testo."""
        try:
            atts = [a for a in (getattr(cr, "attachments", None) or [])
                    if isinstance(a, dict) and a.get("path")
                    and a.get("kind") != "file"]
            if not atts or getattr(self.channel, "name", "") != "telegram":
                return
            CHUNK = 10
            n_total = len(atts)
            for i in range(0, n_total, CHUNK):
                chunk = atts[i:i + CHUNK]
                caption = _msg(
                    "MSG_TELEGRAM_PHOTO_BATCH_CAPTION",
                    start=i + 1, end=i + len(chunk), total=n_total,
                )
                try:
                    mg = self.channel.send_media_group(
                        chat_id=sender_id, attachments=chunk,
                        turn_id=getattr(cr, "turn_id", "") or "",
                        caption_first=caption)
                    if not mg.get("ok"):
                        log.warning("resume media chunk %d failed: %s",
                                    i // CHUNK, mg.get("error"))
                except Exception as ex:  # noqa: BLE001
                    log.warning("resume media chunk %d raised: %s",
                                i // CHUNK, ex)
        except Exception as ex:  # noqa: BLE001
            log.warning("_send_resume_media noop: %r", ex)

    def _on_get_inputs_completed(self, state: dict, *,
                                  actor: str = "host") -> str | None:
        """Hook on-completion: applica callback dichiarativo `on_complete`
        (ADR 0091) o, per dialoghi legacy senza callback, il vecchio
        side-effect ad-hoc (salvataggio credenziali da `credentials_domain`).

        Ritorna il messaggio user-facing prodotto dal callback (es. esito
        del resume_call admin), oppure None se non c'e' nulla da inviare.
        Il caller (handle del messaggio) decide se inviarlo come testo
        separato dopo il summary del dialogo.
        """
        # Path nuovo (ADR 0091): on_complete callback persisto nel state.
        on_complete = state.get("on_complete")
        if isinstance(on_complete, dict):
            sender_id = state.get("sender_id") or ""
            dialog_id = state.get("dialog_id") or ""
            if not sender_id or not dialog_id:
                log.warning("on_complete callback ma sender_id/dialog_id "
                             "mancanti nello state")
                return None
            try:
                # runtime/ già su sys.path (channels VIVE in runtime/).
                from orchestration import process_completion_callback
                cr = process_completion_callback(
                    sender_id, dialog_id,
                    actor=actor or state.get("actor") or "host",
                    owner_user_id=str(state.get("owner_user_id") or ""),
                    channel=state.get("channel") or None,
                )
                # Resume full-turn con FOTO (follow-up zip-line, 5/7):
                # sendMediaGroup come i turni normali — best-effort, il testo
                # arriva comunque.
                self._send_resume_media(sender_id, cr)
                return cr.text
            except (ImportError, RuntimeError) as ex:
                log.exception("process_completion_callback fallito")
                return _msg(
                    "ERR_CHAT_DIALOG_CALLBACK_FAILED",
                    error=f"{type(ex).__name__}: {ex}",
                )
        # Path legacy (state senza on_complete; i dialog state vecchi non
        # hanno il campo, finche' la migrazione non e' su tutti i nodi).
        values = state.get("values_collected") or {}
        cred_domain = state.get("credentials_domain")
        if not cred_domain:
            return None
        username = values.get("username") or values.get("user")
        password = values.get("password") or values.get("pwd")
        if not username or not password:
            return None
        try:
            # runtime/ già su sys.path (channels VIVE in runtime/).
            import credentials as _cred  # noqa: WPS433
            _cred.store(cred_domain, {
                "username": username,
                "password": password,
            })
            log.info("get_inputs (legacy): credentials saved per dominio %s",
                     cred_domain)
        except Exception as ex:
            log.warning("get_inputs: store credenziali fallito: %s", ex)
        return None

    # _consume_credentials_required RIMOSSO 5/5/2026 (ADR 0091).
    # Il pattern Strato 2 ad-hoc e' stato sostituito da get_inputs +
    # on_complete callback. Il branch `kind="credentials_required"` nel
    # cap-pending registry e' obsoleto e rimosso (vedi _handle_message).

    def _try_bootstrap(self, msg: InboundMessage) -> pairing.Pairing | None:
        """Auto-pair come Full il default_chat_id, se non esistono pairing."""
        if not self.bootstrap_default_sender:
            return None
        default = getattr(self.channel, "default_chat_id", None)
        if not default or str(default) != msg.sender_id:
            return None
        try:
            p = pairing.bootstrap_default_chat_id(self.channel.name, msg.sender_id)
            log.info("bootstrap: pairato %s/%s come Full", self.channel.name, msg.sender_id)
            return p
        except pairing.PairingError as e:
            log.debug("bootstrap rifiutato: %s", e)
            return None

    def _handle_pair_command(self, msg: InboundMessage) -> dict:
        code = msg.text[len(PAIR_COMMAND):].strip()
        try:
            p = pairing.consume_code(code, self.channel.name, msg.sender_id)
        except pairing.PairingError as e:
            self._send_text(msg.sender_id,
                            _msg("MSG_PAIR_FAILED", error=e),
                            reply_to=msg.message_id)
            return {"ok": False, "reason": "pairing_failed", "error": str(e)}
        self._send_text(msg.sender_id,
                        _msg("MSG_PAIR_OK", level=p.autonomy_level),
                        reply_to=msg.message_id)
        return {"ok": True, "paired": p.autonomy_level}

    def _handle_start_command(self, msg: InboundMessage) -> dict:
        """Gestisce `/start <pairing_token>` (multi-user, ADR 0083, 4/5/2026).

        Distinto da `/pair` (codice firmato Ed25519, autonomy_level): il
        token di `/start` viene emesso dall'admin UI per legare un
        Telegram chat_id a uno user logico (host o guest) preesistente.
        Niente firma: il token e' un secret one-shot a TTL breve.
        """
        token = msg.text[len(START_COMMAND):].strip()
        if not token:
            self._send_text(msg.sender_id,
                            _msg("ERR_START_MISSING_TOKEN"),
                            reply_to=msg.message_id)
            return {"ok": False, "reason": "missing_token"}
        try:
            # runtime/ già su sys.path (channels VIVE in runtime/).
            import users as _users
        except ImportError as e:
            log.warning("users module unavailable: %s", e)
            self._send_text(msg.sender_id,
                            _msg("ERR_USER_SERVICE_UNAVAILABLE"),
                            reply_to=msg.message_id)
            return {"ok": False, "reason": "users_unavailable"}
        try:
            user = _users.consume_pairing_token(
                "telegram", msg.sender_id, token,
            )
        except ValueError as e:
            log.info("start token rifiutato: %s", e)
            self._send_text(msg.sender_id,
                            _msg("ERR_TOKEN_INVALID"),
                            reply_to=msg.message_id)
            return {"ok": False, "reason": "invalid_token", "error": str(e)}
        name = user.get("name", "?")
        role = user.get("role", "?")
        self._send_text(
            msg.sender_id,
            _msg("MSG_START_PAIRED_OK", name=name, role=role),
            reply_to=msg.message_id,
        )
        return {"ok": True, "user_id": user.get("id"), "name": name, "role": role}

    def _build_dialog_keyboard(self, dialog_id: str, step_idx: int,
                                 step: dict) -> list[list[dict]]:
        """Inline keyboard per uno step yes_no/choice/choice_with_preview.

        Delega a `channels.inline_ui.build_dialog_keyboard` (fonte unica,
        condivisa con recurring_tasks per i dialoghi da query schedulate).
        Formato e callback_data invariati: `dlg:<dialog_id>:<step_idx>:<value>`
        + `dlg:<dialog_id>:cancel`; per choice il value e' l'indice `c<idx>`
        (callback_data max 64 byte), risolto al click via stato persistito.
        """
        from .inline_ui import build_dialog_keyboard
        return build_dialog_keyboard(dialog_id, step_idx, step)

    # PR5: limite Telegram per sendMediaGroup album = 10 media.
    # Sopra il limite degradiamo a kind="choice" plain (senza preview)
    # per non perdere visibilita' del label e mantenere la scelta possibile.
    _PREVIEW_MAX_OPTIONS = 10

    def _send_choice_preview_album(self, *, chat_id: str, step: dict,
                                    reply_to: str | None = None) -> dict:
        """Invia le miniature di uno step `choice_with_preview` come album
        Telegram (sendMediaGroup). Crop bbox al volo via dialog_preview.

        Caption sotto ogni foto = `label`. Best-effort: se una thumb
        fallisce, viene saltata; almeno 1 foto -> manda l'album, 0 ->
        ritorna {ok:false} cosi' il caller puo' degradare a kind=choice.
        """
        import os as _os
        import tempfile
        # runtime/ già su sys.path (channels VIVE in runtime/).
        import dialog_preview as _dpv

        options = (step.get("schema") or {}).get("options") or []
        if not options:
            return {"ok": False, "error": "no_options"}
        if len(options) > self._PREVIEW_MAX_OPTIONS:
            return {"ok": False, "error": "too_many_options",
                    "n_options": len(options)}

        attachments: list[dict] = []
        tmp_files: list[str] = []
        try:
            for i, opt in enumerate(options):
                spec = opt.get("preview_image_path") or ""
                try:
                    path, bbox = _dpv.validate_preview_spec(
                        spec, require_exists=True,
                    )
                    body = _dpv.crop_image_bytes(path, bbox)
                except (ValueError, OSError) as ex:
                    log.warning("preview thumb failed for option %d: %s", i, ex)
                    continue
                # Scrivi su tmp file: il TelegramChannel.send_media_group
                # legge da photo_endpoint (che cerca turn_id) — quindi
                # qui passiamo bytes via un attachment-shape dedicato:
                # `tmp_path` in attachment dict + caption `label`.
                f = tempfile.NamedTemporaryFile(
                    prefix=f"metnos_dlg_thumb_{i}_", suffix=".jpg",
                    delete=False,
                )
                f.write(body); f.close()
                tmp_files.append(f.name)
                attachments.append({
                    "kind": "image",
                    "tmp_path": f.name,
                    "basename": _os.path.basename(f.name),
                    "caption": str(opt.get("label") or "")[:1000],
                })
            if not attachments:
                return {"ok": False, "error": "no_thumbs_built"}
            # Send via channel.send_dialog_preview_album (helper sul
            # TelegramChannel). Cap a 10 garantito a monte.
            send = getattr(self.channel, "send_dialog_preview_album", None)
            if send is None:
                return {"ok": False, "error": "channel_unsupported"}
            res = send(chat_id=chat_id, attachments=attachments,
                       reply_to=reply_to)
            return res
        finally:
            for tf in tmp_files:
                try: _os.unlink(tf)
                except OSError: pass

    def _handle_dialog_callback(self, msg: InboundMessage,
                                  data: str) -> dict:
        """Gestisce callback_data prefissato `dlg:`. Decodifica + consume
        dello step corrente + invio prompt prossimo step (o completion).

        Stesso pipeline di `_consume_get_inputs_response` (single source
        of truth: validation + advance state + on_complete callback).
        Differenza: il valore arriva da callback_data invece che da
        msg.text utente, e il prompt successivo include la keyboard.
        """
        from messages import get as _msg
        try:
            # runtime/ già su sys.path (channels VIVE in runtime/).
            import dialog_pending as _dp
        except ImportError as ex:
            log.warning("dialog_pending non disponibile: %s", ex)
            return {"ok": False, "reason": "dialog_pending_unavailable"}

        # Parse: dlg:<dialog_id>:<step_idx>:<value>  OR  dlg:<dialog_id>:cancel
        parts = data.split(":", 3)
        if len(parts) < 3 or parts[0] != "dlg":
            return {"ok": False, "reason": "bad_callback_data"}
        dialog_id = parts[1]

        # Lo stato puo' essere salvato con chiavi diverse a seconda
        # dell'origine: `<channel>:<actor>` (orchestratore runtime +
        # executor get_inputs via METNOS_ACTOR, es. "telegram:host"),
        # `<channel>:<chat_id>` o `<chat_id>` (legacy/test). Proviamo i
        # candidati in ordine (stessa convenzione di http_routes_agent).
        try:
            from actor_resolver import resolve_actor as _ra_dlg
            _actor_dlg = _ra_dlg(self.channel.name, msg.sender_id)
        except Exception:
            _actor_dlg = None
        # sender_for_state dal cap_pending salvato (per chat_id) al push: il
        # dialog puo' essere salvato sotto un sender LOGICO (es. "telegram:
        # <actor>" da una query SCHEDULATA) che il resolver del tap non ricava
        # dal chat_id (<chat_id>→host). Il bridge e' nel cap → primo candidato.
        _sfs_dlg = None
        try:
            principal = (msg.extra or {}).get("_principal") or {}
            _cp = _cap_pending_load(
                msg.sender_id,
                owner_user_id=str(principal.get("user_id") or ""),
            )
            if isinstance(_cp, dict):
                _sfs_dlg = (_cp.get("proposal") or {}).get("sender_for_state")
        except Exception:
            _sfs_dlg = None
        from .inline_ui import sender_state_candidates, load_pending_state
        candidates = sender_state_candidates(
            self.channel.name, msg.sender_id, actor=_actor_dlg,
            sender_for_state=_sfs_dlg)
        principal = (msg.extra or {}).get("_principal") or {}
        principal_user_id = str(principal.get("user_id") or "")
        state, hit_key = load_pending_state(
            dialog_id, candidates, owner_user_id=principal_user_id)
        if state is None:
            terminal, terminal_key = _dp.find_by_dialog_id(
                dialog_id, owner_user_id=principal_user_id, include_terminal=True)
            callback = (terminal or {}).get("on_complete")
            if isinstance(callback, dict) and callback.get("type") == "resume_lre_rest":
                state, hit_key = terminal, terminal_key
        if state is None:
            self._send_text(msg.sender_id,
                             _msg("MSG_DIALOG_EXPIRED"),
                             reply_to=msg.message_id)
            return {"ok": False, "reason": "dialog_expired"}
        owner_user_id = str(state.get("owner_user_id") or "")
        if (not owner_user_id or not principal_user_id
                or not hmac.compare_digest(owner_user_id, principal_user_id)):
            self._send_text(msg.sender_id, _msg("MSG_DIALOG_EXPIRED"),
                            reply_to=msg.message_id)
            return {"ok": False, "reason": "dialog_owner_mismatch"}
        # Risolvi sender_for_state effettivo dal load (per consume coerente):
        # priorita' al campo persistito, poi alla chiave che ha risolto.
        sender_eff = state.get("sender_id") or hit_key
        on_complete = state.get("on_complete")
        lre_question = isinstance(on_complete, dict) and on_complete.get("type") == "resume_lre_rest"
        if lre_question and state.get("answer_retained"):
            self._send_text(msg.sender_id, _msg("MSG_LRE_CONSENT_ALREADY_ANSWERED"),
                            reply_to=msg.message_id)
            return {"ok": False, "reason": "dialog_already_completed"}
        if parts[2] == "cancel":
            if state.get("form_only"):
                self._send_text(msg.sender_id,
                                _msg("MSG_FROZEN_PLAN_FORM_ONLY"),
                                reply_to=msg.message_id)
                return {"ok": False, "reason": "form_only"}
            if lre_question and not state.get("completed") and _dp.is_expired(state):
                self._send_text(msg.sender_id, _msg("MSG_DIALOG_EXPIRED"),
                                reply_to=msg.message_id)
                return {"ok": False, "reason": "dialog_expired"}
            if lre_question and state.get("cancelled"):
                self._send_text(msg.sender_id, _msg("MSG_DIALOG_CANCELLED"),
                                reply_to=msg.message_id)
                return {"ok": False, "reason": "dialog_cancelled"}
            cancelled = _dp.cancel_pending(sender_eff, dialog_id, owner_user_id=principal_user_id,
                                           only_unanswered=lre_question)
            if lre_question:
                if not cancelled:
                    self._send_text(msg.sender_id, _msg("MSG_LRE_CONSENT_ALREADY_ANSWERED"),
                                    reply_to=msg.message_id)
                    return {"ok": False, "reason": "dialog_already_completed"}
                from lre_answers import close_telegram_question
                close_telegram_question(state)
            _cap_pending_clear(msg.sender_id)
            self._send_text(msg.sender_id,
                             _msg("MSG_DIALOG_CANCELLED"),
                             reply_to=msg.message_id)
            return {"ok": True, "callback": "dlg_cancel"}

        try:
            step_idx = int(parts[2])
        except ValueError:
            return {"ok": False, "reason": "bad_step_idx"}
        raw_value = parts[3] if len(parts) > 3 else ""
        dialog = state.get("dialog") or []
        if step_idx >= len(dialog):
            return {"ok": False, "reason": "step_out_of_range"}
        cur_step = dialog[step_idx]
        kind = (cur_step.get("schema") or {}).get("kind")
        # Decodifica il value reale dalla callback_data.
        if kind == "yes_no":
            value = True if raw_value == "yes" else False
        elif kind == "choice":
            choices = (cur_step.get("schema") or {}).get("choices") or []
            if raw_value.startswith("c"):
                try:
                    ci = int(raw_value[1:])
                except ValueError:
                    return {"ok": False, "reason": "bad_choice_idx"}
                if ci < 0 or ci >= len(choices):
                    return {"ok": False, "reason": "choice_out_of_range"}
                picked = choices[ci]
                # Choices derivate da entries (ADR 0127) sono dict
                # {label, value}: salva il `value`, coerente col parser
                # testuale `parse_step_value` (stessa semantica tap/typed).
                value = (picked.get("value")
                         if isinstance(picked, dict) else picked)
            else:
                return {"ok": False, "reason": "bad_choice_format"}
        elif kind == "choice_with_preview":
            # PR5: stesso formato `c<idx>` di choice; risolve sull'option
            # corrispondente e ritorna il `value` (non il label).
            options = (cur_step.get("schema") or {}).get("options") or []
            if raw_value.startswith("c"):
                try:
                    ci = int(raw_value[1:])
                except ValueError:
                    return {"ok": False, "reason": "bad_choice_idx"}
                if ci < 0 or ci >= len(options):
                    return {"ok": False, "reason": "choice_out_of_range"}
                value = options[ci].get("value")
            else:
                return {"ok": False, "reason": "bad_choice_format"}
        else:
            return {"ok": False, "reason": f"unsupported_kind:{kind}"}

        cres = _dp.consume_pending_step(sender_eff, dialog_id,
                                        cur_step.get("var"), value,
                                        owner_user_id=principal_user_id,
                                        source="telegram_button")
        if not cres.get("ok"):
            reason = cres.get("error")
            if lre_question:
                terminal_key = {
                    "dialog_expired": "MSG_DIALOG_EXPIRED",
                    "dialog_cancelled": "MSG_DIALOG_CANCELLED",
                    "dialog_already_completed": "MSG_LRE_CONSENT_ALREADY_ANSWERED",
                }.get(reason)
                if terminal_key:
                    self._send_text(msg.sender_id, _msg(terminal_key), reply_to=msg.message_id)
                    return {"ok": False, "reason": reason}
            self._send_text(msg.sender_id,
                             _msg("MSG_DIALOG_STEP_ERROR", error=cres.get('error')),
                             reply_to=msg.message_id)
            return {"ok": False, "reason": "consume_failed"}
        if cres.get("completed"):
            new_state = cres["state"]
            if not state.get("suppress_completion_summary"):
                summary = _format_dialog_completion(
                    dialog, new_state, state.get("title", "?"))
                self._send_text(msg.sender_id, summary,
                                reply_to=msg.message_id)
            from actor_resolver import resolve_actor as _ra
            actor_for = _ra(self.channel.name, msg.sender_id)
            callback_msg = self._on_get_inputs_completed(
                new_state, actor=actor_for,
            )
            if callback_msg:
                self._send_text(msg.sender_id, callback_msg,
                                 reply_to=msg.message_id)
            _cap_pending_clear(msg.sender_id)
            return {"ok": True, "callback": "dlg_completed"}
        # Prossimo step: prompt + keyboard.
        next_idx = step_idx + 1
        next_step = dialog[next_idx]
        next_prompt = _msg(
            "MSG_DIALOG_STEP_PROMPT",
            n=next_idx + 1,
            total=len(dialog),
            prompt=_dp.step_prompt(next_step),
            hint="",
        )
        # PR5: choice_with_preview → manda album thumb prima della
        # keyboard. Se >10 opzioni o invio thumb fallisce, degrada
        # silenziosamente a keyboard sola con i label.
        next_kind = (next_step.get("schema") or {}).get("kind")
        if (next_kind == "choice_with_preview"
                and self.channel.name == "telegram"):
            try:
                self._send_choice_preview_album(
                    chat_id=msg.sender_id, step=next_step,
                    reply_to=msg.message_id,
                )
            except Exception as ex:
                log.warning("preview album send failed: %s", ex)
        keyboard = self._build_dialog_keyboard(dialog_id, next_idx, next_step)
        self.channel.send(
            recipient=msg.sender_id,
            message=OutboundMessage(text=next_prompt,
                                      reply_to=msg.message_id,
                                      buttons=keyboard),
        )
        return {"ok": True, "callback": "dlg_advance",
                "step_idx": next_idx}

    def _handle_cap_callback(self, msg: InboundMessage, data: str) -> dict:
        """Bottoni Approva/Rifiuta delle proposte cap-pending di
        autorizzazione (`admin_approval`, `approval_required`). Formato
        `cap:<turn_id>:yes|no`.

        Il turn_id lega il bottone alla proposta correntemente pendente
        per il sender: tap su un messaggio VECCHIO (proposta sostituita,
        scaduta o gia' consumata) → refusal onesto (§2.8), mai esecuzione
        su stato sbagliato. Stessa semantica del percorso testuale sì/no
        (_classify_yes_no): il testo resta valido in parallelo.
        Determinismo §7.9: parsing strict, niente LLM.
        """
        from messages import get as _msg
        from .inline_ui import ensure_i18n_keys
        ensure_i18n_keys()
        parts = data.split(":", 2)
        if len(parts) != 3 or parts[2] not in ("yes", "no"):
            return {"ok": False, "reason": "bad_callback_data", "data": data}
        _, cb_turn_id, action = parts
        principal = (msg.extra or {}).get("_principal") or {}
        pending = _cap_pending_load(
            msg.sender_id,
            owner_user_id=str(principal.get("user_id") or ""),
        )
        if not pending or str(pending.get("turn_id") or "") != cb_turn_id:
            self._send_text(msg.sender_id,
                            _msg("MSG_CAP_PROPOSAL_EXPIRED"),
                            reply_to=msg.message_id)
            return {"ok": False, "reason": "cap_pending_expired"}
        p = pending.get("proposal") or {}
        kind = p.get("kind")
        if kind not in ("admin_approval", "approval_required"):
            # get_inputs_response usa `dlg:`; altro kind qui = stato
            # incoerente → non consumare, refusal onesto.
            self._send_text(msg.sender_id,
                            _msg("MSG_CAP_PROPOSAL_EXPIRED"),
                            reply_to=msg.message_id)
            return {"ok": False, "reason": f"unsupported_kind:{kind}"}
        # Clear PRIMA del consume (idempotenza anti doppio-tap, stesso
        # ordine del percorso testuale in handle_message).
        _cap_pending_clear(msg.sender_id)
        if action == "no":
            self._send_text(msg.sender_id,
                            _msg("MSG_CAP_PROPOSAL_DECLINED"),
                            reply_to=msg.message_id)
            return {"ok": True, "callback": "cap_no", "kind": kind}
        try:
            from actor_resolver import resolve_actor as _ra_cap
            actor_for = _ra_cap(self.channel.name, msg.sender_id)
        except Exception:
            actor_for = "host"
        if kind == "admin_approval":
            answer = self._consume_admin_approval(
                p, actor=actor_for,
                owner_user_id=str(principal.get("user_id") or ""))
        else:
            answer = self._consume_approval_required(
                p, actor=actor_for,
                owner_user_id=str(principal.get("user_id") or ""))
        if answer:
            self._send_text(msg.sender_id, answer, reply_to=msg.message_id)
        return {"ok": True, "callback": "cap_yes", "kind": kind}

    def _handle_scheduler_callback(self, msg: InboundMessage,
                                    data: str) -> dict:
        """Gestisce i bottoni dell'avviso di pausa fra tentativi dello scheduler
        (scheduler_v2.retry_notice.notify_retry_cooldown). Formato
        `sched:<azione>:<task_id>` con azione cont|susp|canc.

        - cont  → resume_job: azzera streak + ricalcola next_fire.
        - susp  → disabilita (toggle off idempotente). Ripristinabile.
        - canc  → cancella la schedulazione (scheduler entry + record utente).

        task_id e' il riferimento numerico breve della registry utente; il
        nome scheduler non attraversa Telegram. Determinismo §7.9: niente
        LLM, parsing strict, errori esposti come reply (mai stacktrace). Testo
        user-facing via i18n DB (§11): chiavi MSG_SCHED_*."""
        from messages import get as _msg
        parts = data.split(":", 2)
        if len(parts) != 3 or not parts[2]:
            return {"ok": False, "reason": "bad_callback_data", "data": data}
        _, action, task_id = parts
        try:
            task_id_int = int(task_id)
        except (TypeError, ValueError):
            return {"ok": False, "reason": "bad_callback_data", "data": data}
        if task_id_int < 1:
            return {"ok": False, "reason": "bad_callback_data", "data": data}
        try:
            from scheduler_v2 import client as sched_client
        except Exception as ex:  # noqa: BLE001
            self._send_text(msg.sender_id,
                            _msg("MSG_SCHED_UNREACHABLE", error=ex),
                            reply_to=msg.message_id)
            return {"ok": False, "reason": "scheduler_unreachable", "error": str(ex)}

        principal = (msg.extra or {}).get("_principal") or {}
        owner_user_id = str(principal.get("user_id") or "").strip()
        try:
            from recurring_tasks import get_user_task_by_id
            owned = get_user_task_by_id(owner_user_id, task_id_int)
            entry_name = str((owned or {}).get("scheduler_name") or "")
            scheduled_rows = sched_client.list_jobs_readonly(
                (entry_name,) if entry_name else ())
            scheduled = scheduled_rows[0] if len(scheduled_rows) == 1 else None
            scheduled_payload = ((scheduled or {}).get("payload") or {})
            authorized = bool(
                owner_user_id
                and owned is not None
                and scheduled is not None
                and scheduled.get("origin") == "user"
                and str(scheduled_payload.get("owner_user_id") or "")
                == owner_user_id
                and str(scheduled_payload.get("scheduler_name") or "")
                == entry_name
            )
        except Exception as ex:  # noqa: BLE001
            log.warning("scheduler callback ownership check failed: %s", ex)
            authorized = False
        if not authorized:
            self._send_text(
                msg.sender_id, _msg("MSG_SCHED_NOT_FOUND"),
                reply_to=msg.message_id,
            )
            return {"ok": False, "reason": "scheduler_not_owned"}

        if action == "cont":
            from recurring_tasks import set_user_scheduler_enabled
            ok = set_user_scheduler_enabled(
                entry_name, True, owner_user_id=owner_user_id,
                resume=True)
            reply = _msg("MSG_SCHED_RESUMED" if ok else "MSG_SCHED_NOT_FOUND")
            return self._sched_cb_reply(msg, ok, reply, "resume", entry_name)
        if action == "susp":
            from recurring_tasks import set_user_scheduler_enabled
            ok = set_user_scheduler_enabled(
                entry_name, False, owner_user_id=owner_user_id)
            reply = _msg("MSG_SCHED_SUSPENDED" if ok else "MSG_SCHED_NOT_FOUND")
            return self._sched_cb_reply(msg, ok, reply, "suspend", entry_name)
        if action == "canc":
            try:
                from recurring_tasks import cancel_user_task
                registry_removed = cancel_user_task(
                    task_id_int,
                    owner_user_id=owner_user_id,
                )
            except Exception as ex:  # noqa: BLE001
                log.warning("cancel_user_task('%s') fallita: %s",
                            entry_name, ex)
                registry_removed = False
            purged = (sched_client.purge_jobs((entry_name,))
                      if registry_removed else {"entries": 0})
            ok = bool(registry_removed and purged.get("entries"))
            reply = _msg("MSG_SCHED_CANCELLED" if ok else "MSG_SCHED_NOT_FOUND")
            return self._sched_cb_reply(msg, ok, reply, "cancel", entry_name)
        return {"ok": False, "reason": "unknown_action", "action": action}

    def _handle_change_callback(self, msg: InboundMessage, data: str) -> dict:
        """The answer to a question Metnos pushed about a generated tool
        (ADR 0240): allow the external model for that one tool, or close the
        proposal. Only the administrator answers; the proposal itself decides
        whether the question is still open, so a tap on an old message, or
        after an answer given on the page, changes nothing and says so."""
        from messages import get as _msg
        import change_applier
        import change_intents
        import users

        parsed = change_applier.pushed_answer(data)
        if parsed is None:
            return {"ok": False, "reason": "bad_callback_data", "data": data}
        answer, intent_id = parsed
        principal = (msg.extra or {}).get("_principal") or {}
        if not users.is_instance_host(principal):
            self._send_text(msg.sender_id, _msg("MSG_CHANGE_ADMIN_ONLY"),
                            reply_to=msg.message_id)
            return {"ok": False, "reason": "not_administrator"}
        by = str(principal.get("user_id") or principal.get("actor") or self.channel.name)
        if change_applier.is_candidate_decision(answer):
            return self._handle_candidate_callback(msg, answer, intent_id, by)
        try:
            updated = change_intents.person_answer(
                intent_id, answer, by=by, reason=None, via=self.channel.name)
        except change_intents.TransitionError:
            self._send_text(msg.sender_id, _msg("MSG_CHANGE_ALREADY_ANSWERED"),
                            reply_to=msg.message_id)
            return {"ok": False, "reason": "not_waiting", "id": intent_id}
        change_applier.question_answered(updated)
        allowed = updated.state == change_intents.STATE_ACCEPTED
        self._send_text(
            msg.sender_id,
            _msg("MSG_CHANGE_EXTERNAL_ALLOWED" if allowed else "MSG_CHANGE_CLOSED_BY_PERSON",
                 name=updated.intent_target),
            reply_to=msg.message_id)
        return {"ok": True, "callback": f"change_{answer}", "id": intent_id}

    def _handle_candidate_callback(self, msg: InboundMessage, answer: str,
                                   intent_id: str, by: str) -> dict:
        """«Attiva» or «No» on the pushed message of a ready tool (Roberto,
        12/11/2026). Nothing is signed here and the signer is not called: it
        accepts the administration service only. The «yes» is recorded and
        that service carries it within a minute; the outcome comes back to
        this chat. A «no» removes the candidate, as on the page."""
        from messages import get as _msg
        import change_applier
        import change_intents
        import synth_activation

        def say(key: str, **values) -> None:
            self._send_text(msg.sender_id, _msg(key, **values), reply_to=msg.message_id)

        current = change_intents.get_intent(intent_id)
        waits = (current is not None
                 and current.state == change_intents.STATE_ACCEPTED
                 and current.intent_kind == change_intents.KIND_CREATE_EXECUTOR
                 and not change_applier.activation_running(current)
                 and change_applier.pending_review(current))
        if not waits:
            say("MSG_CHANGE_ALREADY_ANSWERED")
            return {"ok": False, "reason": "not_waiting", "id": intent_id}
        name = change_applier._creation_request(current)[0]
        if answer == change_applier.DECLINE:
            try:
                change_applier.decline_candidate(current, by=by, expected_proposal=waits,
                                                via_telegram=True)
            except (LookupError, RuntimeError):
                say("MSG_CHANGE_ALREADY_ANSWERED")
                return {"ok": False, "reason": "not_waiting", "id": intent_id}
            say("MSG_CHANGE_DECLINED_BY_PERSON", name=name)
            return {"ok": True, "callback": "change_decline", "id": intent_id}
        if not synth_activation.signer_available():
            say("UI_CHANGE_SIGNER_MISSING")
            return {"ok": False, "reason": "signer_missing", "id": intent_id}
        try:
            change_applier.start_activation(current, by=by, expected_proposal=waits,
                                            carried_later=True)
        except (LookupError, RuntimeError):
            say("MSG_CHANGE_ALREADY_ANSWERED")
            return {"ok": False, "reason": "not_waiting", "id": intent_id}
        say("MSG_CHANGE_ACTIVATION_REQUESTED", name=name)
        return {"ok": True, "callback": "change_activate", "id": intent_id}

    def _sched_cb_reply(self, msg: InboundMessage, ok: bool, reply: str,
                         action: str, entry_name: str) -> dict:
        self._send_text(msg.sender_id, reply, reply_to=msg.message_id)
        return {"ok": bool(ok), "callback": f"sched_{action}",
                "entry_name": entry_name}

    def _callback_principal(self, msg: InboundMessage) -> dict | None:
        """Risoluzione JIT del principal prima di qualunque callback mutante."""
        existing = pairing.get_pairing(self.channel.name, msg.sender_id)
        user = None
        registered_channel = False
        try:
            import users as _users
            registered_channel = self.channel.name in _users.CHANNELS
            user = _users.find_user_by_recipient(
                self.channel.name, msg.sender_id)
            if (not registered_channel and user is None
                    and existing is not None and existing.actor):
                user = _users.get_user(existing.actor)
                if user is None and existing.actor == "host":
                    hosts = _users.list_users(role="host")
                    user = hosts[0] if len(hosts) == 1 else None
        except Exception as ex:
            log.debug("callback principal users lookup failed: %s", ex)
            if registered_channel:
                return None
        # On a registered channel the logical user binding is the revocation
        # authority.  A historical pairings.db row cannot stand in for it.
        if registered_channel and user is None:
            return None
        if existing is None and user is None:
            return None
        actor = ((user or {}).get("name")
                 or getattr(existing, "actor", None) or "")
        role = ((user or {}).get("role")
                or ("host" if actor == "host" else "guest"))
        return {
            "channel": self.channel.name,
            "sender_id": msg.sender_id,
            "user_id": (user or {}).get("id"),
            "actor": actor,
            "role": role,
            "autonomy": getattr(existing, "autonomy_level", None),
        }

    def _handle_callback(self, msg: InboundMessage) -> dict:
        """Risolve un callback_query 'approve:<token>' / 'reject:<token>' /
        'loc_cancel' / 'dlg:...' (dialog inline keyboard, ADR 0090) /
        'cap:<turn_id>:yes|no' (approvazioni cap-pending admin_approval /
        approval_required) / 'sched:<azione>:<entry>' (circuit-breaker
        scheduler)."""
        data = (msg.text or "").strip()
        if data.startswith("dlg:"):
            return self._handle_dialog_callback(msg, data)
        if data.startswith("cap:"):
            return self._handle_cap_callback(msg, data)
        if data.startswith("sched:"):
            return self._handle_scheduler_callback(msg, data)
        import change_applier
        if data.startswith(change_applier.PUSH_PREFIX):
            return self._handle_change_callback(msg, data)
        if data == "loc_cancel":
            try:
                # runtime/ già su sys.path (channels VIVE in runtime/).
                import location_request as _locreq
                from messages import get as _msg
                principal = ((msg.extra or {}).get("_principal")
                             or self._callback_principal(msg))
                owner_user_id = str(
                    (principal or {}).get("user_id") or "")
                if not owner_user_id:
                    return {"ok": False,
                            "reason": "logical_user_unavailable"}
                pending = _locreq.get_pending_for(
                    owner_user_id, self.channel.name)
                if pending:
                    _locreq.cancel(
                        pending["pending_id"],
                        owner_user_id=owner_user_id)
                self._send_text(msg.sender_id, _msg("MSG_LOCATION_REFUSED"),
                                 reply_to=msg.message_id)
            except Exception as ex:
                log.warning("loc_cancel handling failed: %s", ex)
            return {"ok": True, "callback": "loc_cancel"}
        if data.startswith("approve:"):
            decision = "approved"
            token = data[len("approve:"):]
            result_key = "MSG_APPROVAL_ACCEPTED"
        elif data.startswith("reject:"):
            decision = "rejected"
            token = data[len("reject:"):]
            result_key = "MSG_APPROVAL_REJECTED"
        else:
            log.warning("callback_data non riconosciuto: %r", data)
            return {"ok": False, "reason": "unknown_callback", "data": data}
        if not token:
            return {"ok": False, "reason": "missing_token"}
        try:
            rec = approval_registry.resolve(
                token, decision,
                by_channel=self.channel.name, by_sender=msg.sender_id,
            )
        except approval_registry.ApprovalError as e:
            self._send_text(msg.sender_id,
                            _msg("ERR_APPROVAL_UNRESOLVED", error=e),
                            reply_to=msg.message_id)
            return {"ok": False, "reason": "approval_failed", "error": str(e)}
        log.info("approval risolto: token=%s decision=%s sender=%s",
                 token, decision, msg.sender_id)
        self._send_text(
            msg.sender_id,
            _msg(result_key, action=rec.action_verb,
                 target=rec.target_summary),
            reply_to=msg.message_id,
        )
        return {"ok": True, "decision": decision, "token": token,
                "capability_class": rec.capability_class}

    def handle_message(self, msg: InboundMessage) -> dict:
        """Gestisce un messaggio nella lingua autorevole dell'istanza."""
        principal = ((msg.extra or {}).get("_principal")
                     or self._callback_principal(msg))
        import i18n as _i18n

        def _dispatch():
            if principal is not None:
                if msg.extra is None:
                    msg.extra = {}
                msg.extra["_principal"] = principal
            from monitor_capture import segment_scope, set_outcome
            with _i18n.instance_language_context(), segment_scope(
                    owner_id=(principal or {}).get("user_id"), channel=self.channel.name):
                result = self._handle_message_scoped(msg)
                if isinstance(result, dict) and result.get("ok") is False:
                    set_outcome("error")
                return result

        owner_user_id = str((principal or {}).get("user_id") or "")
        if not owner_user_id:
            return _dispatch()
        try:
            from user_lifecycle import OwnerUnavailable, owner_session
            with owner_session(owner_user_id):
                return _dispatch()
        except OwnerUnavailable:
            self._send_text(
                msg.sender_id, _msg("MSG_UNPAIRED"),
                reply_to=msg.message_id,
            )
            return {"ok": False, "reason": "logical_user_unavailable"}

    def _handle_message_scoped(self, msg: InboundMessage) -> dict:
        """Implementazione del turno; chiamare tramite ``handle_message``."""
        # Callback: risolvi PRIMA il principal. Il possesso di callback_data
        # non sostituisce pairing/ownership (un ID Telegram inoltrato o
        # indovinato non deve poter mutare scheduler/dialoghi).
        if (msg.extra or {}).get("kind") == "callback":
            principal = ((msg.extra or {}).get("_principal")
                         or self._callback_principal(msg))
            if principal is None:
                self._send_text(msg.sender_id, _msg("MSG_UNPAIRED"),
                                reply_to=msg.message_id)
                return {"ok": False, "reason": "sender_not_paired",
                        "sender": msg.sender_id}
            msg.extra["_principal"] = principal
            pairing.touch_last_seen(self.channel.name, msg.sender_id)
            return self._handle_callback(msg)

        # Comandi di pairing accettati anche da non-pairati: sono la loro ragione d'essere.
        if msg.text.startswith(PAIR_COMMAND):
            return self._handle_pair_command(msg)
        if msg.text.startswith(START_COMMAND):
            # /start <token>: pairing multi-user (ADR 0083). Si arriva qui anche
            # da chat_id non noti: e' il punto d'ingresso del flusso.
            res = self._handle_start_command(msg)
            # Dopo /start ok, sincronizza pairings.db cosi' i turni successivi
            # del nuovo user passano i check classici (autonomy + actor).
            if res.get("ok"):
                try:
                    role = res.get("role", "guest")
                    autonomy = "Full" if role == "host" else "Supervised"
                    actor = res.get("name") or "guest"
                    conn = pairing._open_db()
                    try:
                        with conn:
                            now = pairing._now_iso()
                            conn.execute(
                                "INSERT INTO pairings (channel, sender_id, autonomy_level, "
                                "paired_at, paired_by, actor, display_name) "
                                "VALUES (?,?,?,?,?,?,?) "
                                "ON CONFLICT(channel, sender_id) DO UPDATE SET "
                                "autonomy_level=excluded.autonomy_level, "
                                "paired_at=excluded.paired_at, "
                                "paired_by=excluded.paired_by, "
                                "actor=excluded.actor, "
                                "display_name=COALESCE(excluded.display_name, display_name), "
                                "revoked_at=NULL",
                                (self.channel.name, msg.sender_id, autonomy,
                                 now, "users_pair", actor, actor),
                            )
                    finally:
                        conn.close()
                except Exception as ex:
                    log.warning("post-start sync to pairings.db failed: %s", ex)
            return res

        # Riconoscimento sender
        existing = pairing.get_pairing(self.channel.name, msg.sender_id)
        if existing is None:
            existing = self._try_bootstrap(msg)
        if existing is None:
            # Multi-user fallback (ADR 0083): se il chat_id e' gia' bindato a
            # uno user verificato in users.db (paired via /start), accettalo
            # senza richiedere il bootstrap classico.
            try:
                # runtime/ già su sys.path (channels VIVE in runtime/).
                import users as _users
                u = _users.find_user_by_recipient(
                    self.channel.name, msg.sender_id,
                )
            except Exception as ex:
                log.debug("users.find_user_by_recipient failed: %s", ex)
                u = None
            if u is not None:
                # Crea on-the-fly un pairing in pairings.db con autonomy
                # mappato da role: host=Full, guest=Supervised.
                try:
                    autonomy = "Full" if u.get("role") == "host" else "Supervised"
                    actor = u.get("name") or "guest"
                    conn = pairing._open_db()
                    try:
                        with conn:
                            now = pairing._now_iso()
                            conn.execute(
                                "INSERT INTO pairings (channel, sender_id, autonomy_level, "
                                "paired_at, paired_by, actor, display_name) "
                                "VALUES (?,?,?,?,?,?,?) "
                                "ON CONFLICT(channel, sender_id) DO UPDATE SET "
                                "autonomy_level=excluded.autonomy_level, "
                                "actor=excluded.actor, "
                                "revoked_at=NULL",
                                (self.channel.name, msg.sender_id, autonomy,
                                 now, "users_db", actor, actor),
                            )
                    finally:
                        conn.close()
                    existing = pairing.get_pairing(self.channel.name, msg.sender_id)
                except Exception as ex:
                    log.warning("on-the-fly pair from users.db failed: %s", ex)
        if existing is None:
            log.warning("sender non pairato: %s/%s", self.channel.name, msg.sender_id)
            self._send_text(msg.sender_id, _msg("MSG_UNPAIRED"),
                            reply_to=msg.message_id)
            return {"ok": False, "reason": "sender_not_paired", "sender": msg.sender_id}

        # pairings.db stores channel admission, not a self-sufficient user.
        # A deleted logical owner must invalidate an old pairing immediately;
        # otherwise its historical autonomy would survive user deletion.
        try:
            import users as _live_users
            if self.channel.name in _live_users.CHANNELS:
                live_owner = _live_users.find_user_by_recipient(
                    self.channel.name, msg.sender_id)
                if live_owner is None:
                    pairing.revoke(self.channel.name, msg.sender_id)
                    self._send_text(
                        msg.sender_id, _msg("MSG_UNPAIRED"),
                        reply_to=msg.message_id,
                    )
                    return {
                        "ok": False,
                        "reason": "logical_user_unavailable",
                        "sender": msg.sender_id,
                    }
        except Exception:
            log.warning("logical user verification unavailable", exc_info=True)
            self._send_text(
                msg.sender_id, _msg("MSG_TUTOR_UNAVAILABLE"),
                reply_to=msg.message_id,
            )
            return {"ok": False, "reason": "identity_store_unavailable"}

        # Touch last_seen per audit/observability
        pairing.touch_last_seen(self.channel.name, msg.sender_id)

        # Allegati Telegram: materializza file e aggrega album solo dopo che
        # pairing, binding utente e revoca sono stati verificati. Il transport
        # passa un file_id opaco e non effettua I/O di rete o disco pre-auth.
        extra = msg.extra or {}
        photo_file_id = extra.pop("photo_file_id", None)
        if photo_file_id:
            downloader = getattr(self.channel, "_download_photo", None)
            local_path = None
            if callable(downloader):
                local_path = downloader(
                    str(photo_file_id), chat_id=msg.sender_id,
                    msg_id=msg.message_id,
                    idx=int(extra.pop("photo_index", 0) or 0),
                )
            extra["attached_images"] = [local_path] if local_path else []
            extra["attached_failed"] = not bool(local_path)

        # Telegram invia gli album come messaggi separati con lo stesso
        # media_group_id. Anche il buffer è quindi successivo all'ammissione.
        group_id = extra.get("media_group_id")
        if group_id and extra.get("attached_images"):
            buf = _media_group_load(msg.sender_id, group_id) or {
                "paths": [], "caption": "", "first_msg_id": None,
                "last_seen": 0.0,
            }
            for path in extra.get("attached_images") or []:
                if path and path not in buf["paths"]:
                    buf["paths"].append(path)
            if msg.text and not buf.get("caption"):
                buf["caption"] = msg.text
                if isinstance(extra.get("request_action_text"), str):
                    buf["request_action_text"] = scrub_sensitive_text(extra["request_action_text"])[0]
            if buf.get("first_msg_id") is None:
                buf["first_msg_id"] = msg.message_id
            buf["last_seen"] = time.time()
            buf["sender_id"] = msg.sender_id
            _media_group_save(msg.sender_id, group_id, buf)
            log.debug("media_group %s/%s: %d foto buffered",
                      msg.sender_id, group_id, len(buf["paths"]))
            return {"ok": True, "media_group_buffered": group_id,
                    "n_paths": len(buf["paths"])}

        # Tutor F2: dopo autenticazione/pairing ma prima di qualunque consumer
        # location/dialog/cap. Allegati e callback hanno gia' preso il loro
        # percorso. Un pure-help non consuma lo stato pending; sì/no e input
        # operativi non superano il gate ad alta precisione del detector.
        trusted_principal = ((msg.extra or {}).get("_principal")
                             or self._callback_principal(msg))
        safe_incoming_text, sensitive_fields = scrub_sensitive_text(msg.text)
        # A valid answer to the closed Tutor consent schema is deterministic
        # and must work independently of mode-provider health.
        closed_handoff = self._consume_tutor_handoff_reply(
            msg, trusted_principal, admit_only_valid=True)
        if closed_handoff is not None:
            return closed_handoff
        _has_pending = False
        _tutor_result = None
        _pending_tutor_error = None
        try:
            if trusted_principal is None:
                raise RuntimeError("authenticated Tutor principal unavailable")
            if not sensitive_fields:
                _has_pending = _cap_pending_actionable(
                    msg.sender_id,
                    owner_user_id=str(
                        trusted_principal.get("user_id") or ""),
                )
                try:
                    import dialog_pending as _tutor_dp
                    _has_pending = _has_pending or bool(
                        _tutor_dp.list_pending(
                            msg.sender_id,
                            owner_user_id=str(
                                trusted_principal.get("user_id") or "")))
                except Exception:
                    pass
                try:
                    import location_request as _tutor_loc
                    _has_pending = _has_pending or bool(
                        _tutor_loc.get_pending_for(
                            str(trusted_principal.get("user_id") or ""),
                            self.channel.name)
                    )
                except Exception:
                    pass
                _tutor_principal_value = _tutor_telegram_principal(
                    trusted_principal,
                    conversation_id=msg.sender_id,
                )
                _tutor_result = _tutor_boundary_answer(
                    msg.text,
                    _tutor_principal_value,
                    has_pending=_has_pending,
                    # Read-only principals may receive grounded help, but a
                    # mixed request must not persist an executable consent
                    # handoff before the autonomy gate below.
                    pending_sender_id=(
                        "" if existing.autonomy_level in LEVEL_BLOCKS_RUN
                        else msg.sender_id),
                )
                if (_tutor_result is not None
                        and _tutor_result.esito == "tutor_error"
                        and _has_pending):
                    log.warning(
                        "Tutor unavailable; deterministic pending keeps precedence")
                    _pending_tutor_error = _tutor_result
                    _tutor_result = None
                if _tutor_result is not None:
                    buttons = None
                    if _tutor_result.pending_dialog_id:
                        try:
                            import dialog_pending as _tutor_dp
                            _state = _tutor_dp.load_pending(
                                msg.sender_id,
                                _tutor_result.pending_dialog_id,
                                owner_user_id=str(
                                    trusted_principal.get("user_id") or ""),
                            ) or {}
                            _steps = _state.get("dialog") or []
                            if (_steps and
                                    (_state.get("on_complete") or {}).get(
                                        "type") == "tutor_handoff"):
                                buttons = self._build_dialog_keyboard(
                                    _tutor_result.pending_dialog_id, 0,
                                    _steps[0],
                                )
                        except Exception:
                            log.warning(
                                "Tutor handoff keyboard unavailable",
                                exc_info=True,
                            )
                    if buttons:
                        sent = self.channel.send(
                            recipient=msg.sender_id,
                            message=OutboundMessage(
                                text=_tutor_result.answer_md,
                                reply_to=msg.message_id,
                                buttons=buttons,
                            ),
                        )
                    else:
                        sent = self._send_text(
                            msg.sender_id, _tutor_result.answer_md,
                            reply_to=msg.message_id,
                        )
                    return {
                        "ok": bool(sent.get("ok")),
                        "tutor": _tutor_result.esito,
                        "card_ids": list(_tutor_result.card_ids),
                    }
        except Exception:
            log.warning("Telegram tutor boundary failed", exc_info=True)
            if not _has_pending:
                _tutor_result = _tutor_unavailable_answer(
                    has_pending=False)
                sent = self._send_text(
                    msg.sender_id, _tutor_result.answer_md,
                    reply_to=msg.message_id,
                )
                return {
                    "ok": bool(sent.get("ok")),
                    "tutor": _tutor_result.esito,
                    "card_ids": [],
                }
            _pending_tutor_error = _tutor_unavailable_answer(
                has_pending=True)

        if _pending_tutor_error is not None:
            closed_pending = self._consume_closed_cap_reply(
                msg, trusted_principal,
                actor=str(trusted_principal.get("actor") or "host"),
            )
            if closed_pending is not None:
                return closed_pending
            sent = self._send_text(
                msg.sender_id, _pending_tutor_error.answer_md,
                reply_to=msg.message_id,
            )
            return {
                "ok": bool(sent.get("ok")),
                "tutor": _pending_tutor_error.esito,
                "card_ids": [],
            }

        # A mixed Tutor answer creates an ordinary declarative dialog.  Help
        # questions have already had a chance to pass through Tutor above;
        # any remaining typed response is now consumed by that exact schema.
        handoff_reply = self._consume_tutor_handoff_reply(
            msg, trusted_principal)
        if handoff_reply is not None:
            return handoff_reply

        # Livello ReadOnly: nessuna azione, risposta cortese
        if existing.autonomy_level in LEVEL_BLOCKS_RUN:
            self._send_text(msg.sender_id,
                            _msg("MSG_LEVEL_BLOCKED", level=existing.autonomy_level),
                            reply_to=msg.message_id)
            return {"ok": False, "reason": "autonomy_too_low",
                    "level": existing.autonomy_level}

        log.info("turno: sender=%s level=%s text=%r",
                 msg.sender_id, existing.autonomy_level,
                 safe_incoming_text[:80])
        # Costruisci progress channel-specifico per UX su operazioni lunghe
        # (synt multistage, ~150 s). Su Telegram: bar Unicode con editMessageText
        # + sendChatAction("typing") in loop. Altri canali: NullProgress finche'
        # non hanno adapter dedicato.
        progress = NullProgress()
        if self.channel.name == "telegram":
            try:
                progress = TelegramProgress(self.channel, msg.sender_id)
            except Exception as ex:
                log.warning("TelegramProgress init fallita: %s", ex)
        # LOCATION REQUEST fase 2 (regola PLANNER §2-quater): se nel turno
        # precedente abbiamo emesso request_location_from_user, c'e' un
        # pending state in attesa della risposta utente. Quattro path:
        #   (a) location share (📎)         → resolve + ricostruisci query originale + rilancia
        #   (b) testo "annulla" / "cancel"  → cancel + reply MSG_LOCATION_REFUSED + skip
        #   (c) testo libero (indirizzo/CAP/citta') → forward_geocode → resolve + rilancia
        #       se geocode fallisce → reply MSG_LOCATION_GEOCODE_FAIL + lascia pending
        #   (d) altro testo                 → forward_geocode best-effort (path c)
        # Multilingue: keyword cancel da messages.py (IT+EN). Forward geocode
        # via nominatim_client (gia' usato da find_places).
        text_for_run = msg.text
        authority_text = (msg.extra or {}).get("request_action_text")
        # L'actor è una sola etichetta; l'UUID del principal autenticato è la
        # chiave di isolamento per ogni pending o posizione persistente.
        actor_for_pending = str(
            trusted_principal.get("actor") or "host")
        location_owner_user_id = str(
            trusted_principal.get("user_id") or "")
        # Channel key: stesso formato che l'handler di request_location_from_user
        # usa quando salva il pending (channel=run_turn.channel param, oggi
        # passato come self.channel.name dal daemon). NON includere sender_id:
        # multi-utente discriminato da actor, non da channel sub-key.
        loc_channel_key = self.channel.name
        try:
            # runtime/ già su sys.path (channels VIVE in runtime/).
            import location_request as _locreq
            _loc_pending = _locreq.get_pending_for(
                location_owner_user_id, loc_channel_key)
        except Exception as ex:
            log.warning("location_request lookup failed: %s", ex)
            _loc_pending = None
        if _loc_pending:
            extra = msg.extra or {}
            if extra.get("kind") == "location_share":
                # (a) Share via 📎 → resolve, rilancia query originale
                resolved = _locreq.resolve(
                    _loc_pending["pending_id"],
                    lat=extra["lat"], lon=extra["lon"],
                    owner_user_id=location_owner_user_id,
                    source="telegram_share", accuracy=extra.get("accuracy"),
                )
                if resolved.get("status") == "resolved":
                    if self.channel.name == "telegram":
                        try:
                            self.channel.clear_keyboard(
                                chat_id=msg.sender_id,
                                text=_msg("MSG_LOCATION_RESOLVED"),
                            )
                        except Exception as ex:
                            log.warning("clear_keyboard failed: %s", ex)
                    text_for_run = _loc_pending["original_query"]
                    authority_text = ""
                    log.info("location_pending: share resolved -> rilancio %r", text_for_run[:80])
            else:
                # (b)/(c)/(d) testo: classifica annulla vs free-text-geocode
                txt = (msg.text or "").strip()
                cancel_kws = set(_msg("MSG_LOCATION_CANCEL_KEYWORDS").split("|"))
                if txt.lower() in cancel_kws:
                    _locreq.cancel(
                        _loc_pending["pending_id"],
                        owner_user_id=location_owner_user_id)
                    if self.channel.name == "telegram":
                        try:
                            self.channel.clear_keyboard(
                                chat_id=msg.sender_id,
                                text=_msg("MSG_LOCATION_REFUSED"),
                            )
                        except Exception as ex:
                            log.warning("clear_keyboard failed: %s", ex)
                    return {"ok": True, "location_pending": "cancelled"}
                # Tentativo forward geocode
                geo = _locreq.try_geocode_text(txt)
                if geo:
                    resolved = _locreq.resolve(
                        _loc_pending["pending_id"],
                        lat=geo["lat"], lon=geo["lon"],
                        owner_user_id=location_owner_user_id,
                        source=geo["source"],
                    )
                    if resolved.get("status") == "resolved":
                        if self.channel.name == "telegram":
                            try:
                                self.channel.clear_keyboard(
                                    chat_id=msg.sender_id,
                                    text=_msg("MSG_LOCATION_RESOLVED"),
                                )
                            except Exception as ex:
                                log.warning("clear_keyboard failed: %s", ex)
                        text_for_run = _loc_pending["original_query"]
                        authority_text = ""
                        log.info("location_pending: geocode '%s' resolved -> rilancio %r",
                                  txt[:40], text_for_run[:80])
                else:
                    # geocode fail: lascia pending, chiedi di riprovare
                    self._send_text(msg.sender_id,
                                     _msg("MSG_LOCATION_GEOCODE_FAIL", text=txt[:80]),
                                     reply_to=msg.message_id)
                    return {"ok": False, "reason": "geocode_failed", "text": txt[:80]}
        elif (msg.extra or {}).get("kind") == "location_share":
            # Location spontanea: persistenza soltanto qui, dopo autenticazione
            # e sotto owner_session. Il transport non associa mai un sender
            # non pairato all'host.
            try:
                from location_store import record_location
                extra = msg.extra or {}
                record_location(
                    owner_user_id=location_owner_user_id,
                    actor=actor_for_pending,
                    channel=self.channel.name,
                    lat=extra["lat"], lon=extra["lon"],
                    accuracy=extra.get("accuracy"),
                    source="telegram_share")
            except Exception:
                log.warning("authenticated location persistence failed",
                            exc_info=True)
                return {"ok": False,
                        "reason": "location_persistence_failed"}
            return {"ok": True, "location_share": "background_update"}

        # CAP EXPAND fase 2 (the design guide 2.11): se nel turno precedente abbiamo
        # registrato una proposta di cap expand per questo sender, e l'utente
        # risponde "sì"/"yes" → ricostruisci la query originale forzando il
        # nuovo cap e rilancia. "No" / qualunque altro → cancella stato e
        # procedi normale con la nuova query.
        pending = _cap_pending_load(
            msg.sender_id,
            owner_user_id=str(trusted_principal.get("user_id") or ""),
        )
        if pending:
            p = pending["proposal"]
            # Caso speciale get_inputs (ADR 0090): dialogo strutturato
            # multi-step. Il messaggio utente e' una risposta allo step
            # corrente. Parsing+validation+advance state. Se completato,
            # eventuali side-effect (es. salvare credenziali) e ri-esecuzione
            # della query originale; altrimenti, prossima domanda.
            if p.get("kind") == "get_inputs_response":
                reply, retry_original, summary = self._consume_get_inputs_response(
                    p, msg.text, actor=actor_for_pending,
                    sender_id=msg.sender_id,
                    owner_user_id=str(
                        trusted_principal.get("user_id") or ""),
                )
                if reply is not None:
                    self._send_text(msg.sender_id, reply,
                                     reply_to=getattr(msg, "message_id", None))
                if retry_original:
                    # Dialogo completato. Carica state per applicare il
                    # callback `on_complete` (ADR 0091): tipicamente
                    # save_credentials_and_resume → ri-invoca admin con
                    # i suoi args originali. NON rilanciamo piu' la query
                    # originale dell'utente: il callback FA gia' la chiamata
                    # diretta al verb e ci ritorna il summary.
                    try:
                        # runtime/ già su sys.path (channels VIVE in runtime/).
                        import dialog_pending as _dp
                        _state = _dp.load_pending(
                            p.get("sender_for_state") or msg.sender_id,
                            p.get("dialog_id") or "",
                            owner_user_id=str(
                                trusted_principal.get("user_id") or ""),
                        ) or {}
                    except Exception as ex:
                        log.warning("dialog_pending lookup failed: %s", ex)
                        _state = {}
                    callback_msg = self._on_get_inputs_completed(
                        _state, actor=actor_for_pending,
                    )
                    if summary:
                        self._send_text(msg.sender_id, summary,
                                         reply_to=getattr(msg, "message_id", None))
                    if callback_msg:
                        # Output del callback (es. carta vaglio admin con
                        # signature mount.cifs, esito execute, ecc.)
                        self._send_text(msg.sender_id, callback_msg,
                                         reply_to=getattr(msg, "message_id", None))
                    _cap_pending_clear(msg.sender_id)
                    log.info("get_inputs: dialogo completato, callback applicato")
                    return {"ok": True, "get_inputs_completed": True}
                else:
                    # Caso passthrough (6/5/2026): consumer ha tornato
                    # (None, False, None) → l'utente ha scritto una query nuova.
                    # Cancella cap_pending e LASCIA PROSEGUIRE il
                    # flow normale (run_turn sotto) anziche' return early.
                    if reply is None and summary is None:
                        _cap_pending_clear(msg.sender_id)
                        log.info("get_inputs: procedo come query nuova")
                        # FALL THROUGH al run_turn standard
                    else:
                        if reply is None:
                            # cancel/error path: stato gia' pulito da consume
                            _cap_pending_clear(msg.sender_id)
                        return {"ok": True, "get_inputs_pending": True,
                                "completed": False}
            # ADR 0091 (5/5/2026): rimosso il branch `kind="credentials_required"`.
            # 6/5/2026: rimosso il branch generico cap_expand (rewrite
            # "(forza X=Y su Z)" che il PLANNER medium leggeva come saluto).
            elif p.get("kind") == "admin_approval":
                ans = _classify_yes_no(msg.text)
                if ans == "yes":
                    # ADR 0088: NON rilanciare via PLANNER. Invoca direttamente
                    # admin con il consent_token firmato, sudoer esegue,
                    # restituisci summary all'utente.
                    _cap_pending_clear(msg.sender_id)
                    answer = self._consume_admin_approval(
                        p, actor=actor_for_pending,
                        owner_user_id=str(
                            trusted_principal.get("user_id") or ""))
                    self._send_text(msg.sender_id, answer,
                                     reply_to=getattr(msg, "message_id", None))
                    return {"ok": True, "admin_approval_yes": True}
                if ans == "no":
                    _cap_pending_clear(msg.sender_id)
                    log.info("cap_pending: admin_approval no -> stato pulito")
                    sent = self._send_text(
                        msg.sender_id, _msg("MSG_CAP_PROPOSAL_DECLINED"),
                        reply_to=getattr(msg, "message_id", None),
                    )
                    return {"ok": bool(sent.get("ok")),
                            "admin_approval_no": True}
            elif p.get("kind") == "approval_required":
                # find_images_indices build approval: pattern bespoke
                # superstite (non migrato a get_inputs in questo sprint).
                # Direct invoke con args_suggested al "sì" (replica HTTP).
                ans = _classify_yes_no(msg.text)
                if ans == "yes":
                    _cap_pending_clear(msg.sender_id)
                    answer = self._consume_approval_required(
                        p, actor=actor_for_pending,
                        owner_user_id=str(
                            trusted_principal.get("user_id") or ""))
                    if answer:
                        self._send_text(msg.sender_id, answer,
                                         reply_to=getattr(msg, "message_id", None))
                    return {"ok": True, "approval_required_yes": True}
                if ans == "no":
                    _cap_pending_clear(msg.sender_id)
                    log.info("cap_pending: approval_required no -> stato pulito")
                    sent = self._send_text(
                        msg.sender_id, _msg("MSG_CAP_PROPOSAL_DECLINED"),
                        reply_to=getattr(msg, "message_id", None),
                    )
                    return {"ok": bool(sent.get("ok")),
                            "approval_required_no": True}
            else:
                # Kind sconosciuto: scarta lo stato e procedi normalmente.
                log.warning("cap_pending: kind sconosciuto %r -> scarto",
                             p.get("kind"))
                _cap_pending_clear(msg.sender_id)
        try:
            run_turn = self._resolve_run_turn()
            # All trusted pending consumers have run. From this line onward,
            # neither planner nor logs receive a raw credential value.
            import agent_runtime as _credential_runtime
            text_for_run, credential_meta, prepared_fields = (
                _credential_runtime.prepare_credentials_for_routing(
                    text_for_run)
            )
            # Reference images ADR 0092: foto allegate al turno (caption +
            # photo Telegram). Passa al run_turn per inietto step 0 virtuale.
            ref_imgs = list((msg.extra or {}).get("attached_images") or [])
            ref_imgs = [p for p in ref_imgs if p]
            # Notice §2.8 se download Telegram fallito: niente silent failure.
            if (msg.extra or {}).get("attached_failed"):
                self._send_text(msg.sender_id,
                                 _msg("MSG_PHOTO_DOWNLOAD_FAILED"),
                                 reply_to=msg.message_id)
            delivery_id = (
                (msg.extra or {}).get("update_id") or msg.message_id or ""
            )
            source_request_id = (
                f"{self.channel.name}:{delivery_id}" if delivery_id else ""
            )
            # Propaga actor (multi-user 1/5/2026) e channel a run_turn cosi' che
            # tool atomici (get_location, undo_last_turn, request_location_from_user,
            # ecc.) operino sull'actor giusto invece di hardcodare "host".
            turn = run_turn(text_for_run, progress=progress,
                             actor=actor_for_pending,
                             channel=self.channel.name,
                             owner_user_id=str(
                                 trusted_principal.get("user_id") or
                                 actor_for_pending),
                             conversation_id=msg.sender_id,
                             source_request_id=source_request_id,
                             credential_meta=credential_meta,
                             credentials_prepared=True,
                             redacted_fields=prepared_fields,
                             **({"_request_action_text": scrub_sensitive_text(authority_text)[0]}
                                if isinstance(authority_text, str) else {}),
                             reference_images=ref_imgs or None)
            answer = _format_turn_result(turn)
            # Salva pending se il turno ha proposto cap expand.
            if getattr(turn, "expandable_caps", None):
                _cap_pending_save(msg.sender_id, text_for_run,
                                  turn.expandable_caps[0],
                                  turn.turn_id,
                                  owner_user_id=str(
                                      trusted_principal.get("user_id") or
                                      actor_for_pending))
        except Exception as e:
            log.exception("run_turn fallito")
            answer = _msg("ERR_TURN_INTERNAL", detail=f"{type(e).__name__}: {e}")
            turn = None
        # LOCATION REQUEST fase 1 (regola PLANNER §2-quater): se il turno ha
        # emesso request_location_from_user, NON mandiamo answer (e' vuoto);
        # invece renderizziamo il prompt UI coi bottoni via channel adapter.
        if turn is not None and getattr(turn, "pending_location", None):
            pl = turn.pending_location
            chat_id_for = pl.get("chat_id") or msg.sender_id
            try:
                if self.channel.name == "telegram":
                    self.channel.prompt_location_share(
                        chat_id=chat_id_for,
                        goal=pl.get("goal") or _msg("MSG_DEFAULT_GOAL"),
                    )
            except Exception as ex:
                log.warning("prompt_location_share failed: %s", ex)
            return {"ok": True, "pending_location": pl.get("pending_id"),
                    "level": existing.autonomy_level}
        if self.dry_run:
            log.info("dry-run: avrei risposto %r", answer[:120])
            return {"ok": True, "dry_run": True, "answer_preview": answer[:200],
                    "level": existing.autonomy_level}
        if not answer:
            if isinstance(progress, TelegramProgress):
                progress.discard()
            return {"ok": True, "level": existing.autonomy_level}
        # Telegram media group (Opzione 1, 5/5/2026): se il turno ha
        # prodotto attachments (es. find_images_indices), manda album(s)
        # sendMediaGroup coi thumb (Telegram max 10 per album → split in
        # chunks). Best-effort: se uno fallisce, log e si continua.
        atts = list(getattr(turn, "attachments", []) or []) if turn is not None else []
        # Split immagini (album sendMediaGroup) vs file deliverable
        # (sendDocument: xlsx/doc/zip/pdf). Bug 5303699e. Best-effort.
        if atts and self.channel.name == "telegram":
            file_atts = [a for a in atts if isinstance(a, dict) and a.get("kind") == "file"]
            for fa in file_atts:
                p = fa.get("path")
                if not p:
                    continue
                try:
                    dr = self.channel.send_document(
                        chat_id=msg.sender_id, path=p,
                        basename=fa.get("basename"),
                        caption=fa.get("caption") or fa.get("basename"))
                    if not dr.get("ok"):
                        log.warning("send_document failed: %s", dr.get("error"))
                except Exception as ex:
                    log.warning("send_document raised: %s", ex)
            atts = [a for a in atts if not (isinstance(a, dict) and a.get("kind") == "file")]
        if atts and self.channel.name == "telegram":
            CHUNK = 10
            n_total = len(atts)
            for i in range(0, n_total, CHUNK):
                chunk = atts[i:i+CHUNK]
                start, end = i + 1, i + len(chunk)
                caption = _msg(
                    "MSG_TELEGRAM_PHOTO_BATCH_CAPTION",
                    start=start, end=end, total=n_total,
                )
                try:
                    mg = self.channel.send_media_group(
                        chat_id=msg.sender_id,
                        attachments=chunk,
                        turn_id=turn.turn_id,
                        caption_first=caption,
                    )
                    if not mg.get("ok"):
                        log.warning("send_media_group chunk %d failed: %s",
                                    i // CHUNK, mg.get("error"))
                except Exception as ex:
                    log.warning("send_media_group chunk %d raised: %s",
                                i // CHUNK, ex)
            # Link gallery HTTP per browse completo (top_k full + score badge).
            # LAN-only (192.0.2.10:8770), accessibile via VPN/Tailscale.
            try:
                import os as _os
                host = _os.environ.get("METNOS_PUBLIC_HOST", "192.0.2.10")
                port = _os.environ.get("METNOS_HTTP_PORT", "8770")
                gallery_url = f"http://{host}:{port}/agent/gallery/{turn.turn_id}"
                # Append link in coda al final answer testuale
                answer = (answer or "").rstrip()
                answer += "\n\n" + _msg(
                    "MSG_TELEGRAM_GALLERY_LINK", url=gallery_url)
            except Exception as ex:
                log.debug("gallery url append failed: %s", ex)
        # Catena di consegna del final answer all'utente, ROBUSTA per costruzione:
        # 1) progress.finish (edita il progress message col final).
        # 2) channel.send (manda un nuovo messaggio formattato).
        # 3) last-ditch: manda raw plain text via canale (no formattazione).
        # Lo step 3 e' la garanzia anti-silent-failure (the design guide 2.8): l'utente
        # deve SEMPRE ricevere qualcosa o vedere un log ERROR esplicito,
        # mai trovare il bot che si ammutolisce a meta' turno.
        progress_msg_id = getattr(progress, "message_id", None)
        # Inline keyboard se il turno lascia una proposta interattiva
        # (Telegram): dialog get_inputs fmt='telegram_inline' (un bottone
        # per alternativa, callback `dlg:`) oppure approvazione
        # admin_approval/approval_required (Approva/Rifiuta, callback
        # `cap:<turn_id>:yes|no`). Calcolata PRIMA della consegna perche'
        # vale per ENTRAMBI i percorsi: progress.finish (edit del progress
        # message — percorso normale dei turni planner) e channel.send.
        # Per fmt dialogue/form la keyboard resta None (degrado onesto
        # §2.8: lista numerata + risposta testuale).
        first_step_buttons = None
        if (self.channel.name == "telegram"
                and turn is not None
                and getattr(turn, "expandable_caps", None)):
            try:
                from .inline_ui import (
                    keyboard_for_proposal, sender_state_candidates,
                )
                p0 = turn.expandable_caps[0] or {}
                candidates = sender_state_candidates(
                    self.channel.name, msg.sender_id,
                    actor=actor_for_pending,
                    sender_for_state=p0.get("sender_for_state"),
                )
                first_step_buttons, preview_step = keyboard_for_proposal(
                    p0, sender_candidates=candidates,
                    owner_user_id=str(
                        trusted_principal.get("user_id") or ""),
                    turn_id=getattr(turn, "turn_id", None),
                )
                # PR5: choice_with_preview → manda album thumb prima del
                # messaggio con keyboard. Best-effort: se >10 opzioni o
                # thumb fail, degrada a keyboard sola con label.
                if preview_step is not None:
                    try:
                        self._send_choice_preview_album(
                            chat_id=msg.sender_id,
                            step=preview_step,
                            reply_to=msg.message_id,
                        )
                    except Exception as ex:
                        log.warning("preview album send failed: %s", ex)
            except Exception as ex:
                log.warning("inline keyboard build failed: %s", ex)
        send_result: dict = {"ok": False, "error": "no send attempted"}
        if isinstance(progress, TelegramProgress) and progress_msg_id is not None:
            try:
                progress.finish(answer, buttons=first_step_buttons)
                send_result = {"ok": True, "via": "progress.finish"}
            except Exception as ex:
                log.warning("progress.finish failed, falling back to channel.send: %s", ex)
        if not send_result.get("ok"):
            try:
                send_result = self.channel.send(
                    recipient=msg.sender_id,
                    message=OutboundMessage(
                        text=answer, reply_to=msg.message_id,
                        buttons=first_step_buttons,
                    ),
                )
            except Exception as ex:
                log.warning("channel.send failed, last-ditch plain send: %s", ex)
                send_result = {"ok": False, "error": f"channel.send raised: {ex}"}
        if not send_result.get("ok"):
            # Ultimo tentativo: testo plain, niente reply_to, niente parse_mode.
            # Anche se il messaggio e' brutto graficamente, almeno arriva.
            try:
                from html_sanitizer import to_plain_text
                plain = to_plain_text(answer)[:4000]
                last = self._send_text(msg.sender_id, plain)
                if last.get("ok"):
                    send_result = {"ok": True, "via": "last_ditch_plain"}
                else:
                    log.error("LAST-DITCH SEND FAILED: %s | answer-preview=%r",
                              last, (answer or "")[:200])
                    send_result = {"ok": False, "error": "all send paths failed",
                                   "last": last}
            except Exception as ex:
                log.error("LAST-DITCH SEND EXCEPTION: %s | answer-preview=%r",
                          ex, (answer or "")[:200])
                send_result = {"ok": False, "error": f"last-ditch raised: {ex}"}
        return {"ok": send_result.get("ok", False), "answer": answer,
                "send": send_result, "level": existing.autonomy_level}

    def run_forever(self, *, max_iterations: int | None = None) -> int:
        """Loop principale. `max_iterations` per i test; None = davvero infinito."""
        log.info("daemon avviato: channel=%s dry_run=%s bootstrap=%s",
                 self.channel.name, self.dry_run, self.bootstrap_default_sender)
        i = 0
        while not self._stop:
            if max_iterations is not None and i >= max_iterations:
                break
            i += 1
            try:
                messages = self.channel.poll()
            except Exception:
                log.exception("poll fallito (riprovo fra 5s)")
                time.sleep(5)
                continue
            for m in messages:
                # Alcuni update Telegram non hanno contenuto azionabile, ma
                # devono comunque avanzare l'offset senza entrare nel planner.
                transport_noop = (m.extra or {}).get("kind") == "transport_noop"
                try:
                    if not transport_noop:
                        self.handle_message(m)
                except Exception:
                    # Non confermare questo update né quelli successivi del
                    # batch: il prossimo poll riparte dall'ultimo ack durabile.
                    log.exception("handle_message fallito; update non confermato")
                    time.sleep(1)
                    break
                ack = getattr(self.channel, "ack", None)
                if callable(ack):
                    try:
                        acknowledged = bool(ack(m))
                    except Exception:
                        acknowledged = False
                        log.exception("ack canale fallito")
                    if not acknowledged:
                        log.error("ack canale rifiutato; fermo il batch")
                        break
            # Sweep media_group buffer: gruppi con last_seen + TTL < now sono
            # pronti per il run_turn. Il "carrier" della query e' il primo
            # messaggio (caption / first_msg_id), gli attached_images
            # aggregano tutti i path del gruppo (ADR 0092).
            try:
                ready = _media_group_sweep_expired()
            except Exception:
                log.exception("media_group sweep fallita")
                ready = []
            for sender_id, group_id, data in ready:
                paths = data.get("paths") or []
                if not paths:
                    continue
                synthetic = InboundMessage(
                    channel=self.channel.name,
                    sender_id=sender_id,
                    text=data.get("caption") or "",
                    message_id=data.get("first_msg_id") or "",
                    received_at=float(data.get("last_seen") or time.time()),
                    extra={
                        "attached_images": paths,
                        "media_group_id": None,  # gia' aggregato
                        "kind": "media_group_aggregated",
                        "request_action_text": data.get("request_action_text"),
                    },
                )
                try:
                    self.handle_message(synthetic)
                except Exception:
                    log.exception("media_group flush handle_message failed")
            # A.2 push (fase 7): consegna immediata degli avvisi tardivi/
            # differiti in coda per questo canale (risultato remoto completato
            # DOPO il timeout del turno, o turno differito eseguito al ritorno
            # del device). Ogni giro di poll (~25s) → latenza max ~25s invece
            # della prossima-visita. Best-effort dentro il proprio try.
            try:
                pushed = self._push_pending_notices()
                if pushed:
                    log.info("A.2: %d avviso/i tardivo/i pushato/i su %s",
                             pushed, self.channel.name)
            except Exception:
                log.debug("push notices skipped", exc_info=True)
            try:
                pushed_durable = self._push_durable_workload_notices()
                if pushed_durable:
                    log.info(
                        "durable_outbox_telegram_delivered count=%d",
                        pushed_durable,
                    )
            except Exception:
                log.debug("durable outbox push skipped", exc_info=True)
            # Cleanup tmp uploads vecchi (TTL 1h) ogni N=15 iterazioni.
            if i % 15 == 0:
                try:
                    # runtime/ già su sys.path (channels VIVE in runtime/).
                    from upload_cleanup import sweep_old_uploads
                    sweep_old_uploads()
                except Exception:
                    log.debug("upload_cleanup sweep skipped", exc_info=True)
        log.info("daemon terminato dopo %d iterazioni", i)
        return i


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Metnos channel daemon")
    ap.add_argument("--channel", default="telegram", choices=["telegram"])
    ap.add_argument("--dry-run", action="store_true", help="logga ma non risponde")
    ap.add_argument("--no-bootstrap", action="store_true",
                    help="disabilita auto-pair del default_chat_id alla prima interazione")
    ap.add_argument("--no-agent-server", action="store_true",
                    help="disabilita il server HTTP per executor remoti")
    ap.add_argument("--agent-host", default=agent_server.DEFAULT_HOST,
                    help="host bind del server HTTP (default 127.0.0.1)")
    ap.add_argument("--agent-port", type=int, default=agent_server.DEFAULT_PORT,
                    help="porta del server HTTP (default 8765)")
    ap.add_argument("--verbose", "-v", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.channel == "telegram":
        try:
            ch = TelegramChannel()
        except ChannelNotConfigured:
            ch = None
            log.info("channel %s is not configured; device service remains available", args.channel)
    else:
        raise SystemExit(f"channel non supportato: {args.channel}")

    # Single-instance gate per il processo combinato Telegram+HTTP.
    lock = agent_server.ProcessLock(DAEMON_LOCKFILE, owner="metnos-daemon")
    lock.acquire()
    from monitor_capture import start_collector
    start_collector()

    # Server HTTP per executor remoti, in thread daemon, auto-resume su crash.
    if not args.no_agent_server:
        # This process is sandboxed: server files for devices are written by
        # the main service, reached on this host.
        import os as _os
        srv = agent_server.AgentServerThread(
            host=args.agent_host, port=args.agent_port,
            filesystem_delegate=_os.environ.get(
                "METNOS_HTTP_BASE_URL", "http://127.0.0.1:8770"),
        )
        srv.start()
        log.info("agent_server thread avviato su %s:%d", args.agent_host, args.agent_port)
    else:
        srv = None

    d = (ChannelDaemon(ch, dry_run=args.dry_run,
                       bootstrap_default_sender=not args.no_bootstrap)
         if ch is not None else None)
    stopped = threading.Event()

    # SIGTERM da systemd -> stop pulito; SIGINT da terminale -> idem.
    def _handle_signal(signum, _frame):
        log.info("ricevuto segnale %s, fermo il daemon", signum)
        stopped.set()
        if d is not None:
            d.stop()
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    try:
        if d is not None:
            d.run_forever()
        elif srv is not None:
            stopped.wait()
    except KeyboardInterrupt:
        log.info("interrotto da tastiera")
    finally:
        if srv is not None:
            try:
                srv.stop()
            except Exception:
                log.exception("errore nello stop del agent_server")
        try:
            lock.release()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
