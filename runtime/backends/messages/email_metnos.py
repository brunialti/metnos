"""Email backend Metnos (IMAP+SMTP locale).

Builtin backend per il `client="metnos"` dei verbi messaging quando
`via_channel="email"`. Riusa primitive `runtime/mail_client.py`
(`open_imap`/`open_smtp`/`parse_envelope`/`list_known_accounts`/
`resolve_account`/`_account_creds`). Niente reti esterne fuori da
IMAP4_SSL/SMTP_SSL standard.

Verbi esposti:
- `send(args)`: SMTP send con allegati, vettoriale.
- `read(args)`: IMAP fetch con window temporale + criteri testuali.
- `find(args)`: alias di read (criteri obbligatori).
- `delete(args)`: IMAP STORE \\Deleted + UID EXPUNGE mirato.
- `move(args)`: UID MOVE atomico; fallback COPY/STORE/UID EXPUNGE solo quando
  il server dichiara il supporto necessario.

Contratto common: tutti ritornano dict con `ok: bool` + campi verbo-specifici.
Errori per-item in `failed[]`, mai silenzio (the design guide §2.8).
"""
from __future__ import annotations

import datetime
import imaplib
import mimetypes
import os
import re
import sys
from email.message import EmailMessage
from pathlib import Path

# Lazy imports (mail_client legge env file al boot del modulo)
_RUNTIME = os.environ.get("METNOS_RUNTIME") or next(
    str(p / "runtime") for p in Path(__file__).resolve().parents
    if (p / "runtime" / "config.py").is_file())
if _RUNTIME not in sys.path:
    sys.path.insert(0, _RUNTIME)

from messages import get as _msg  # noqa: E402
import detection_lexicon_seed_residual_am as _residual_lexicon  # noqa: E402


# --- helpers ---------------------------------------------------------------

_MAX_ATTACH_BYTES_PER_MSG = 25 * 1024 * 1024

# Limiti di lettura — FONTE UNICA del default operativo (§7.2/§2.5). Il runtime
# NON inietta il default del manifest: read_messages passa gli args grezzi a
# backend.read, quindi il default vero nasce qui. Il manifest di read_messages li
# DOCUMENTA e DEVE combaciare (guard: tests/runtime/backends/test_mail_read_caps.py).
_DEFAULT_MAX_RESULTS = 500
_MAX_RESULTS_CAP = 1000
_DEFAULT_MAX_TOTAL = 1000
_MAX_TOTAL_CAP = 1000
# Budget wall-clock interno (§2.7/§2.8): account="all" su molte mailbox con cap
# alto può eccedere il timeout del subprocess esecutore → il runtime ucciderebbe
# il processo (TimeoutExpired criptico). Invece ci auto-fermiamo PRIMA, sotto il
# timeout del manifest (=120s), ritornando il PARZIALE letto + truncated. Così
# l'operazione COMPLETA sempre (anche se inefficiente, richiesta Roberto 21/6).
_READ_DEADLINE_S = float(os.environ.get("METNOS_MAIL_READ_DEADLINE_S", "90"))
_MONTHS_IMAP = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

# MX validation (§7.9 deterministic): pre-flight check destinatari per evitare
# bounce silenziosi. 4 bounce reali 1-19/5/2026 verso destinatari mai
# raggiungibili (`example.com` nullMX RFC 7505, `roberto@example.com`,
# `roberto@example.com`). Soft-fail per-recipient: se rimangono validi,
# il send procede; rejected vanno in `failed[]` con error_code ERR_INVALID_RECIPIENT_MX.
_MX_KEY_REGISTERED = False
_ADDR_RE = re.compile(r"^[^@\s]+@([A-Za-z0-9.\-]+)$")


def _ensure_mx_i18n_key() -> None:
    global _MX_KEY_REGISTERED
    if _MX_KEY_REGISTERED:
        return
    try:
        from i18n import register_key_if_missing
        register_key_if_missing(
            "ERR_INVALID_RECIPIENT_MX",
            text_it="Destinatario {addr} rifiutato: dominio senza MX validi ({reason}).",
            text_en="Recipient {addr} rejected: domain has no valid MX ({reason}).",
        )
    except Exception:
        pass
    _MX_KEY_REGISTERED = True


def _parse_addr(addr: str) -> str | None:
    """Estrae dominio da `local@domain`. Tollerante a `Name <addr>` formato RFC 5322."""
    if not addr or not isinstance(addr, str):
        return None
    s = addr.strip()
    if "<" in s and ">" in s:
        i, j = s.rfind("<"), s.rfind(">")
        if i < j:
            s = s[i + 1:j].strip()
    m = _ADDR_RE.match(s)
    return m.group(1).lower() if m else None


def _query_mx(domain: str, *, timeout_s: int = 3) -> tuple[bool, bool, bool]:
    """Ritorna (has_valid_mx, is_null_mx, ok). `ok=False` = lookup NON
    determinato (timeout/SERVFAIL/`host` assente): non è "nessun MX", è "non
    lo so" → il chiamante deve fail-OPEN (§2.8: mai rigettare un dominio valido
    per un transiente DNS). NullMX RFC 7505: record `0 .`.

    Determinismo §7.9: subprocess `host -t MX -W <s> <domain>`.
    """
    import subprocess
    try:
        out = subprocess.run(
            ["host", "-t", "MX", "-W", str(timeout_s), domain],
            capture_output=True, text=True, timeout=timeout_s + 1,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False, False, False
    if out.returncode != 0:
        # NXDOMAIN e SERVFAIL/timeout condividono returncode≠0 → indeterminato.
        return False, False, False
    has_mx, is_null = False, False
    for line in out.stdout.splitlines():
        m = re.search(r"mail is handled by\s+(\d+)\s+(\S+)", line)
        if not m:
            continue
        pref, target = int(m.group(1)), m.group(2).rstrip(".")
        if pref == 0 and target == "":
            is_null = True
        else:
            has_mx = True
    return has_mx, is_null, True


def _query_a(domain: str, *, timeout_s: int = 3):
    """Fallback A-record (RFC 5321 implicit MX). Ritorna True (risolve) /
    False (NXDOMAIN definitivo) / None (errore transiente → fail-OPEN)."""
    import socket
    try:
        socket.setdefaulttimeout(timeout_s)
        socket.getaddrinfo(domain, 25)
        return True
    except socket.gaierror as e:
        # EAI_NONAME = non risolve (definitivo); EAI_AGAIN/altri = transiente.
        return False if getattr(e, "errno", None) == socket.EAI_NONAME else None
    except (socket.timeout, OSError):
        return None
    finally:
        socket.setdefaulttimeout(None)


def _domain_deliverable(domain: str, cache: dict) -> tuple[bool, str]:
    """Ritorna (ok, reason). Fail-OPEN sui transienti (§2.8): rigetta SOLO su
    negativo DEFINITIVO (null MX, oppure MX e A entrambi risolti e vuoti). Un
    lookup non determinato → accetta (SMTP è l'autorità finale), così un hiccup
    DNS non fa fallire un invio verso un dominio valido (bug q24 4/6)."""
    if domain in cache:
        return cache[domain]
    has_mx, is_null, mx_ok = _query_mx(domain)
    if is_null:
        res = (False, "null_mx")
    elif has_mx:
        res = (True, "")
    else:
        a = _query_a(domain)
        if a is True:
            res = (True, "")  # implicit MX via A record
        elif mx_ok and a is False:
            res = (False, "no_dns_record")  # entrambi definitivi e negativi
        else:
            res = (True, "mx_check_unavailable")  # indeterminato → fail-OPEN
    cache[domain] = res
    return res


def _validate_recipients(addrs: list[str], cache: dict) -> tuple[list[str], list[dict]]:
    """Split `addrs` in (valid, rejected). Rejected = [{addr, reason}, ...]."""
    valid, rejected = [], []
    for a in addrs:
        dom = _parse_addr(a)
        if not dom:
            rejected.append({"addr": a, "reason": "malformed"})
            continue
        ok, reason = _domain_deliverable(dom, cache)
        if ok:
            valid.append(a)
        else:
            rejected.append({"addr": a, "reason": reason})
    return valid, rejected


def _to_list(x):
    if x is None:
        return []
    if isinstance(x, str):
        return [x]
    if isinstance(x, list):
        return [str(v) for v in x if v]
    return []


def _imap_date(d):
    return f"{d.day:02d}-{_MONTHS_IMAP[d.month - 1]}-{d.year}"


def _window_now() -> datetime.datetime:
    """One clock source for both the coarse IMAP query and exact filtering."""
    from time_window_parser import temporal_now
    return temporal_now()


def _resolve_attachments(raw, *, max_total_bytes=_MAX_ATTACH_BYTES_PER_MSG):
    """Normalizza/valida la lista attachments (stringhe o dict).
    Ritorna (list[dict_normalized], errors_list).
    """
    if raw is None:
        return [], []
    if not isinstance(raw, list):
        return [], [f"attachments deve essere una lista, ricevuto {type(raw).__name__}"]
    out, errs, total = [], [], 0
    for i, item in enumerate(raw):
        if isinstance(item, str):
            path, fname, ctype = item, None, None
        elif isinstance(item, dict):
            path = item.get("path")
            fname = item.get("filename")
            ctype = item.get("content_type")
        else:
            errs.append(f"attachments[{i}]: type {type(item).__name__} non supportato (string o dict)")
            continue
        if not path or not isinstance(path, str):
            errs.append(f"attachments[{i}]: 'path' mancante o non stringa")
            continue
        p = Path(os.path.expanduser(path))
        if not p.is_file():
            errs.append(f"attachments[{i}]: file non trovato: {path}")
            continue
        try:
            size = p.stat().st_size
        except OSError as e:
            errs.append(f"attachments[{i}]: stat fallita per {path}: {e}")
            continue
        total += size
        if total > max_total_bytes:
            errs.append(
                f"attachments: dimensione totale supera {max_total_bytes} byte "
                f"(cap anti-abuso SMTP). Ridurre il numero/peso degli allegati."
            )
            return [], errs
        if not ctype:
            ctype, _ = mimetypes.guess_type(p.name)
            if not ctype:
                ctype = "application/octet-stream"
        if "/" not in ctype:
            ctype = "application/octet-stream"
        maintype, subtype = ctype.split("/", 1)
        out.append({"path": str(p), "filename": fname or p.name,
                    "maintype": maintype, "subtype": subtype, "size": size})
    return out, errs


# --- send ------------------------------------------------------------------

def send(args: dict) -> dict:
    """Invia 1+ messaggi via SMTP locale (account: metnos_system|...|dyn).

    Args attesi:
        messages: list[{to|recipient_id, subject, body, body_html?, cc?, bcc?, attachments?}]
        account: str (default 'metnos_system')
        attachments_top: list (shortcut applicato a tutti i messages senza attachments)

    Ritorna {ok, ok_count, fail_count, results[], failed[]}.
    """
    from mail_client import open_smtp, _account_creds

    messages = args.get("messages") or []
    account = args.get("account") or "metnos_system"
    top_attach = args.get("attachments_top")

    if not isinstance(messages, list):
        return {"ok": False, "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_INVALID", arg="messages", reason="must be a list")}
    if not messages:
        return {"ok": True, "ok_count": 0, "fail_count": 0, "results": [], "failed": []}

    # Retry su SMTP transient (SSL handshake timeout / connection reset).
    # Pattern analogo a backends/calendar/google_workspace.py: 1 + 2 tentativi.
    # Determinismo §7.9, bug live 14/5/2026 SMTP _ssl.c:983 timeout.
    import time as _time
    creds = None
    sender = None
    smtp = None
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            creds = _account_creds(account)
            sender = creds["user"]
            smtp = open_smtp(account)
            last_exc = None
            break
        except Exception as e:
            last_exc = e
            if attempt < 2:
                _time.sleep(0.5 * (attempt + 1))
    if last_exc is not None or smtp is None:
        return {"ok": False, "error_code": "ERR_EXT_SVC_UNAVAILABLE",
                "error": _msg("ERR_EXT_SVC_UNAVAILABLE"),
                "detail": f"SMTP connect failed: {last_exc}"}

    results, failed = [], []
    _ensure_mx_i18n_key()
    mx_cache: dict[str, tuple[bool, str]] = {}
    try:
        for i, m in enumerate(messages):
            if not isinstance(m, dict):
                failed.append({"index": i, "error_code": "ERR_ARG_INVALID",
                               "error": _msg("ERR_ARG_INVALID", arg=f"messages[{i}]", reason="must be a dict")})
                continue
            # `recipient_id` (multi-user resolved) takes precedence; fallback `to`.
            rid = m.get("recipient_id")
            to_list = [rid] if rid else _to_list(m.get("to"))
            cc_list = _to_list(m.get("cc"))
            bcc_list = _to_list(m.get("bcc"))
            subject = m.get("subject") or "(no subject)"
            body = m.get("body")
            body_html = m.get("body_html")
            if not to_list:
                failed.append({"index": i, "error_code": "ERR_ARG_MISSING",
                               "error": _msg("ERR_ARG_MISSING", arg="to/recipient_id")})
                continue
            if not body and not body_html:
                failed.append({"index": i, "error_code": "ERR_ARG_MISSING",
                               "error": _msg("ERR_ARG_MISSING", arg="body/body_html")})
                continue
            # MX validation §7.9: soft-fail per-recipient.
            to_list, rej_to = _validate_recipients(to_list, mx_cache)
            cc_list, rej_cc = _validate_recipients(cc_list, mx_cache)
            bcc_list, rej_bcc = _validate_recipients(bcc_list, mx_cache)
            rejected_addrs = rej_to + rej_cc + rej_bcc
            for r in rejected_addrs:
                failed.append({
                    "index": i, "to": r["addr"], "subject": subject,
                    "error_code": "ERR_INVALID_RECIPIENT_MX",
                    "error": _msg("ERR_INVALID_RECIPIENT_MX", addr=r["addr"], reason=r["reason"]),
                })
            if not to_list:
                # tutti i destinatari primari rifiutati: skip messaggio
                continue
            per_msg_attach = m.get("attachments")
            if per_msg_attach is None and top_attach is not None:
                per_msg_attach = top_attach
            attach_list, attach_errs = _resolve_attachments(per_msg_attach)
            if attach_errs:
                failed.append({"index": i, "to": to_list, "subject": subject,
                               "error_code": "ERR_ATTACHMENT",
                               "error": "; ".join(attach_errs)})
                continue
            email_msg = EmailMessage()
            email_msg["From"] = sender
            email_msg["To"] = ", ".join(to_list)
            if cc_list:
                email_msg["Cc"] = ", ".join(cc_list)
            email_msg["Subject"] = subject
            email_msg["Date"] = datetime.datetime.now(datetime.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S %z")
            if body:
                email_msg.set_content(body)
            if body_html:
                email_msg.add_alternative(body_html, subtype="html")
            attach_failed = False
            for a in attach_list:
                try:
                    with open(a["path"], "rb") as fh:
                        data = fh.read()
                    email_msg.add_attachment(data, maintype=a["maintype"],
                                              subtype=a["subtype"],
                                              filename=a["filename"])
                except Exception as e:
                    failed.append({"index": i, "to": to_list, "subject": subject,
                                   "error_code": "ERR_ATTACHMENT",
                               "error": _msg("ERR_ATTACHMENT", path=str(a['path']), reason=f"read failed: {e}")})
                    attach_failed = True
                    break
            if attach_failed:
                continue
            try:
                rcpts = to_list + cc_list + bcc_list
                smtp.send_message(email_msg, from_addr=sender, to_addrs=rcpts)
                rec = {
                    "channel": "mail",
                    "to": to_list,
                    "subject": subject,
                    "message_id": email_msg.get("Message-ID", ""),
                    "sent_at_iso": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                    "account": account,
                    "attachments_count": len(attach_list),
                    "attachments_names": [a["filename"] for a in attach_list] if attach_list else [],
                    "ok": True,
                }
                # Propaga campi multi-user se presenti (target/recipient_user_id/name)
                for k in ("recipient_user_id", "recipient_name", "recipient_id", "target"):
                    if k in m:
                        rec[k] = m[k]
                if rejected_addrs:
                    rec["rejected_recipients"] = rejected_addrs  # §2.7 visibility
                results.append(rec)
            except Exception as e:
                failed.append({"index": i, "to": to_list, "subject": subject, "error": str(e)})
    finally:
        try:
            smtp.quit()
        except Exception:
            pass

    return {
        "ok": len(failed) == 0,
        "ok_count": len(results),
        "fail_count": len(failed),
        "results": results,
        "failed": failed,
    }


# --- read / find -----------------------------------------------------------

def _rolling_window_delta(tw):
    """Compatibility probe; all interpretation/arithmetic lives in one parser."""
    from time_window_parser import _normalize_llm_spec, resolve_time_bounds
    if not isinstance(tw, str):
        return None
    try:
        spec = _normalize_llm_spec(tw)
        if not spec.startswith("last-"):
            return None
        start, end = resolve_time_bounds(spec, now=_window_now())
        if spec in {"last-week", "last-month", "last-year"}:
            end += datetime.timedelta(microseconds=1)
        return end - start
    except (ValueError, TypeError):
        return None


def _entry_datetime(entry: dict):
    """Prefer IMAP receipt time; preserve the legacy Date-header fallback."""
    from email.utils import parsedate_to_datetime
    try:
        value = (datetime.datetime.fromisoformat(entry["received_at"])
                 if entry.get("received_at") else
                 parsedate_to_datetime(entry.get("date") or ""))
    except Exception:
        return None
    # A Date header without a zone cannot be compared reliably.
    if value is None or value.tzinfo is None:
        return None
    return value


def _resolve_window(tw, *, now=None):
    """Compatibility IMAP adapter; never pass an unvalidated date to IMAP."""
    if not tw:
        return None, None, None
    try:
        lower, upper, _exclusive = _read_time_bounds(
            tw, None, None, now=now or _window_now())
        return (_imap_date(lower.date()) if lower else None,
                _imap_date(upper.date() + datetime.timedelta(days=1)) if upper else None,
                str(tw))
    except (ValueError, TypeError, OverflowError):
        return None, None, f"invalid:{tw}"


def _read_time_bounds(window, since, before, *, now):
    """Shared timestamps plus the protocol's explicit exclusive BEFORE bound."""
    from time_window_parser import resolve_time_bounds
    lower = upper = None
    if isinstance(window, dict):
        since = since or window.get("since")
        before = before or window.get("before")
    elif window:
        lower, upper = resolve_time_bounds(window, now=now)
    if since:
        lower = resolve_time_bounds(since, now=now)[0]
    if before:
        upper = resolve_time_bounds(before, now=now)[0]
    if lower is not None and upper is not None:
        if lower.timestamp() > upper.timestamp():
            raise ValueError("reversed_time_window")
    return lower, upper, bool(before)


def _outside_time_bounds(entry, bounds, observed_dates=None):
    """Compare timestamps, independent of IMAP's server-local date buckets."""
    lower, upper, exclusive = bounds
    received = _entry_datetime(entry)
    stamp = received.timestamp() if received is not None else None
    if observed_dates is not None:
        stamp = observed_dates.check("received_at", {"received_at": stamp})
        if stamp is None:
            return True
    elif stamp is None:
        return False
    return ((lower is not None and stamp < lower.timestamp())
            or (upper is not None and (stamp >= upper.timestamp() if exclusive
                                        else stamp > upper.timestamp())))


def read(args: dict) -> dict:
    """Legge messaggi IMAP per window/criteri (multi-account supportato).

    Args: stessi di executor read_messages (account, folder, max_results,
    unseen_only, time_window, since, before, from_contains, subject_contains,
    body_contains, max_total, page_size).
    """
    from mail_client import open_imap, parse_envelope, list_known_accounts, resolve_account

    account_arg = args.get("account") or "metnos_system"
    folder = args.get("folder") or "INBOX"
    max_results = int(args.get("max_results", _DEFAULT_MAX_RESULTS))
    unseen_only = bool(args.get("unseen_only", False))
    time_window = args.get("time_window")
    max_total = int(args.get("max_total", _DEFAULT_MAX_TOTAL))
    page_size = int(args.get("page_size", 50))
    from_contains = args.get("from_contains")
    subject_contains = args.get("subject_contains")
    body_contains = args.get("body_contains")
    since_explicit = args.get("since")
    before_explicit = args.get("before")

    # Normalize account
    from_all_keyword = False
    if isinstance(account_arg, list):
        accounts = [a for a in account_arg if isinstance(a, str) and a.strip()]
        if not accounts:
            return {"ok": False, "error_code": "ERR_ACCOUNT",
                    "error": _msg("ERR_ACCOUNT", account="(list)", reason="must contain at least one non-empty string")}
    elif isinstance(account_arg, str):
        s = account_arg.strip()
        if not s:
            return {"ok": False, "error_code": "ERR_ARG_INVALID",
                    "error": _msg("ERR_ARG_INVALID", arg="account", reason="must be a non-empty string")}
        if s.lower() == "all":
            accounts = list_known_accounts()
            if not accounts:
                return {"ok": False, "error_code": "ERR_ACCOUNT",
                        "error": _msg("ERR_ACCOUNT", account="all", reason="no configured accounts found")}
            from_all_keyword = True
        else:
            accounts = [s]
    else:
        return {"ok": False, "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_INVALID", arg="account", reason="must be a string, list of strings, or 'all'")}

    if not from_all_keyword:
        known = set(list_known_accounts())
        resolved: list[str] = []
        unknown: list[str] = []
        for a in accounts:
            if a in known:
                resolved.append(a)
                continue
            r = resolve_account(a)
            if r:
                resolved.append(r)
            else:
                unknown.append(a)
        if unknown:
            hint = ", ".join(sorted(known)) if known else "(nessuno configurato)"
            return {"ok": False, "error_code": "ERR_ACCOUNT",
                    "error": _msg("ERR_ACCOUNT", account=str(unknown[0]),
                                   reason=f"unknown; configurati: {hint}")}
        accounts = resolved

    # §2.4 robustezza NL→determinismo: l'LLM sceglie spesso max_results/max_total
    # grandi ("ultime mail", "tutte le mail") → CLAMP al cap invece di fallire
    # (cap superiore = parametro §2.1, non errore; 0-as-placeholder → default).
    # Bug q34 5/6: max_results=1000 faceva ok=False prima della lettura.
    if not isinstance(max_results, int) or max_results <= 0:
        max_results = _DEFAULT_MAX_RESULTS
    max_results = min(max_results, _MAX_RESULTS_CAP)
    if not isinstance(max_total, int) or max_total <= 0:
        max_total = _DEFAULT_MAX_TOTAL
    max_total = min(max_total, _MAX_TOTAL_CAP)

    window_now = _window_now()
    from record_dates import ObservedDates, merge_date_exclusions, observed_field

    window_label = str(time_window) if time_window else None
    try:
        lower, upper, upper_exclusive = _read_time_bounds(
            time_window, since_explicit, before_explicit, now=window_now)
    except (ValueError, TypeError, OverflowError):
        return {"ok": False, "error_code": "ERR_TIME_WINDOW_INVALID",
                "error": _msg("ERR_TIME_WINDOW_INVALID",
                              label=str(time_window or since_explicit or before_explicit))}
    # IMAP SEARCH has date precision only. Never send raw model arguments;
    # round outward, then apply exact timestamps after fetching.
    # INTERNALDATE's offset is not necessarily the user's configured zone.
    # Widen in UTC to cover every server-local date, then filter exact receipt
    # instants before applying the result limit (including explicit BEFORE).
    since = _imap_date(lower.astimezone(datetime.timezone.utc).date()
                       - datetime.timedelta(days=1)) if lower else None
    before = _imap_date(upper.astimezone(datetime.timezone.utc).date()
                        + datetime.timedelta(days=2)) if upper else None

    entries, failed = [], []
    available_total = 0
    deadline_hit = False
    accounts_read = 0
    read_accounts = []
    date_reports = []
    time_bounds = (lower, upper, upper_exclusive)
    check_dates = lower is not None or upper is not None or len(accounts) > 1

    def _read_isolated(account):
        # Ogni worker possiede connessione e accumulatori propri: nessuna lista
        # condivisa e nessuna dipendenza dall'ordine di completamento.
        account_entries: list[dict] = []
        account_failed: list[dict] = []
        observed_dates = ObservedDates({
            "field_roles": [observed_field("received_at", epoch_seconds=True)],
            "request_instant": args.get("request_instant", window_now.timestamp()),
        }) if check_dates else None
        try:
            available = _read_one_account(
                account, folder, max_results, unseen_only,
                since, before, max_total, page_size,
                account_entries, account_failed, time_window,
                from_contains, subject_contains, body_contains,
                open_imap, parse_envelope,
                time_bounds=time_bounds, observed_dates=observed_dates,
            )
        except Exception as exc:
            available = 0
            account_failed.append({
                "account": account,
                "error_code": "ERR_OP_FAILED",
                "error": _msg(
                    "ERR_OP_FAILED",
                    reason=f"{type(exc).__name__}: {exc}",
                ),
            })
        if check_dates:
            exact = [entry for entry in account_entries
                     if not _outside_time_bounds(entry, time_bounds, observed_dates)]
            available = max(len(exact), (available or 0) - (len(account_entries) - len(exact)))
            account_entries = exact
        return (account_entries, account_failed, available or 0,
                observed_dates.exclusions() if observed_dates else {})

    # Fan-out solo quando il runtime ha assegnato >1 worker dalla policy
    # firmata. map_ordered ricompone sempre nell'ordine degli account e non
    # avvia nuovi account oltre la deadline interna.
    from executor_workers import map_ordered
    account_results, skipped_indexes = map_ordered(
        _read_isolated, accounts, deadline_s=_READ_DEADLINE_S)
    for _index, (account_entries, account_failed, available, date_report) in account_results:
        entries.extend(account_entries)
        failed.extend(account_failed)
        available_total += available
        date_reports.append(date_report)
        accounts_read += 1
        if not account_failed:
            read_accounts.append(accounts[_index])
    deadline_hit = bool(skipped_indexes)

    # §2.1 «le piu' recenti PRIMA» GLOBALE su multi-account: senza, l'aggregazione
    # e' per-account (account1 tutto, poi account2...) → le mail recenti di un
    # account iterato per ultimo finiscono in fondo, oltre i cap a valle (es.
    # extract_entries _MAX_INPUTS=50) → un ago recente in 426 mail viene perso.
    # Riordina l'intera lista per data desc (mail non parsabili → in coda).
    if len(accounts) > 1 and len(entries) > 1:
        def _entry_ts(e):
            try:
                d = _entry_datetime(e)
                return d.timestamp() if d else 0.0
            except Exception:
                return 0.0
        entries.sort(key=_entry_ts, reverse=True)
    # Per ogni account sono stati raccolti fino a max_total candidati: applicare
    # il cap dopo il sort globale restituisce davvero le N mail più recenti,
    # indipendentemente dall'ordine degli account.
    if len(entries) > max_total:
        entries = entries[:max_total]
    out = {
        "ok": True,
        "ok_count": len(entries),
        "fail_count": len(failed),
        "entries": entries,
        "failed": failed,
        "accounts": accounts,
        "group_values": {"account": read_accounts},
    }
    if entries:
        out["entry_field_roles"] = [observed_field("date"), observed_field("received_at")]
    date_report = merge_date_exclusions(date_reports)
    if date_report:
        out["date_exclusions"] = date_report
    if deadline_hit:
        # §2.7 truncation visibility: parziale onesto, non silenzioso.
        skipped = [accounts[index] for index in skipped_indexes]
        out["truncated"] = True
        out["truncated_what"] = "accounts_unread"
        out["used"] = len(entries)
        out["available_total"] = max(available_total, len(entries))
        out["cap_field"] = "max_results"
        out["cap_value"] = max_results
        out["notice"] = _msg("WARN_MAIL_READ_DEADLINE",
                             read=accounts_read, total=len(accounts),
                             skipped=", ".join(skipped) or "-")
    if window_label:
        out["window"] = window_label
    if lower is not None or upper is not None:
        out["time_bounds"] = {
            "start": lower.isoformat() if lower else None,
            "end": upper.isoformat() if upper else None,
            "end_exclusive": upper_exclusive,
            "timezone": str(window_now.tzinfo),
        }
    if available_total > len(entries):
        out["truncated"] = True
        out["available_total"] = available_total
        out["used"] = len(entries)
        out["truncated_what"] = "email"
    return out


def find(args: dict) -> dict:
    """Alias di read: i criteri (from/subject/body/...) sono comunque
    accettati da read(). Mantenuto per simmetria col vocabolario §2.2
    (find = pattern/discovery)."""
    return read(args)


def _read_one_account(account, folder, max_results, unseen_only, since, before,
                      per_account_cap, page_size, entries, failed, time_window,
                      from_contains, subject_contains, body_contains,
                      open_imap, parse_envelope, *, time_bounds=(None, None, False),
                      observed_dates=None):
    try:
        conn = open_imap(account)
    except imaplib.IMAP4.error as e:
        # Authentication rejection is not a transient network outage.  Keep
        # the two contracts distinct so the user gets an actionable account
        # repair/reconnect instruction instead of an ineffective blind retry.
        failed.append({
            "account": account,
            "error_code": "ERR_MAIL_AUTH_REJECTED",
            "error": _msg(
                "ERR_ACCOUNT", account=account,
                reason=_msg("MSG_ORCH_CREDS_NEEDED")),
            "detail": f"IMAP authentication rejected: {e}",
        })
        return 0
    except Exception as e:
        failed.append({"account": account, "error_code": "ERR_EXT_SVC_UNAVAILABLE",
                       "error": _msg("ERR_EXT_SVC_UNAVAILABLE"), "detail": f"IMAP connect failed: {e}"})
        return 0
    try:
        status, _ = conn.select(folder, readonly=True)
        if status != "OK":
            failed.append({"account": account,
                           "error_code": "ERR_FOLDER_NOT_FOUND",
                           "error": _msg("ERR_FOLDER_NOT_FOUND", folder=str(folder))})
            return 0
        criteria = []
        if unseen_only:
            criteria.append("UNSEEN")
        if since:
            criteria.append(f"SINCE {since}")
        if before:
            criteria.append(f"BEFORE {before}")
        textual_args = []
        if from_contains:
            textual_args.append(("FROM", from_contains))
        if subject_contains:
            textual_args.append(("SUBJECT", subject_contains))
        if body_contains:
            textual_args.append(("BODY", body_contains))
        if not criteria and not textual_args:
            criteria = ["ALL"]
        search_args = []
        for c in criteria:
            search_args.extend(c.split())

        # Robustezza NL→determinismo §2.4: `from_contains` e' dominio APERTO.
        # Il planner a volte include una parola-tema ("bollette eniplenitude")
        # che NON e' nel mittente ("noreply@vendor.example.com") → IMAP FROM su
        # tutta la frase = 0 risultati (fallimento silenzioso). Tolleranza:
        # multi-token → OR (match se UNO qualsiasi dei token e' nel From).
        # Solo FROM (subject/body restano frasi). Turn 1671283e.
        def _or_search(key, val):
            toks = [t for t in str(val).split() if len(t) >= 2]
            if len(toks) <= 1:
                return [key, f'"{val}"']
            grp = [key, f'"{toks[-1]}"']
            for t in reversed(toks[:-1]):
                grp = ["OR", key, f'"{t}"'] + grp
            return grp

        for key, val in textual_args:
            if key == "FROM":
                search_args.extend(_or_search(key, val))
            else:
                search_args.append(key)
                search_args.append(f'"{val}"')
        status, data = conn.uid("SEARCH", *search_args)
        if status != "OK":
            failed.append({"account": account,
                           "error_code": "ERR_IMAP_CMD",
                           "error": _msg("ERR_IMAP_CMD", cmd="search", reason=str(status))})
            return 0
        ids = (data[0].split() if data and data[0] else [])
        available = len(ids)
        has_time_bounds = time_bounds[0] is not None or time_bounds[1] is not None
        if time_window or has_time_bounds or observed_dates is not None:
            # The result limit must not become the coarse candidate limit:
            # newer messages outside BEFORE could otherwise hide every match.
            # Keep scanning bounded by the existing global read safety cap.
            ids = ids[-_MAX_RESULTS_CAP:]
            ids.reverse()
            cap_total = len(ids)
        else:
            ids = ids[-min(max_results, per_account_cap):]
            ids.reverse()
            cap_total = min(max_results, per_account_cap)
        idx = excluded = 0
        initial_count = len(entries)
        matched_limit = per_account_cap if time_window else min(max_results, per_account_cap)
        while idx < cap_total and idx < len(ids) and len(entries) - initial_count < matched_limit:
            page = ids[idx:idx + page_size]
            for uid in page:
                if len(entries) - initial_count >= matched_limit:
                    break
                # Retry+reconnect sul transiente: SSLError 'BAD_RECORD_MAC' =
                # corruzione TLS a livello-rete (.33, path WiFi MTU/GRO) che a
                # metà lettura faceva perdere i messaggi rimanenti dell'account
                # (read partial → '"N non controllati"'). SSLError è sottoclasse
                # di OSError, ma dopo la corruzione imaplib può alzare IMAP4.abort
                # → cattura larga + riconnessione (la conn SSL è inutilizzabile).
                # §7.3 robustezza, gemello del retry SMTP 3×.
                status = raw = None
                for _att in range(3):
                    try:
                        status, raw = conn.uid("FETCH", uid, "(INTERNALDATE RFC822.SIZE BODY.PEEK[])")
                        break
                    except Exception as _fe:
                        if _att >= 2:
                            failed.append({"account": account,
                                           "uid": uid.decode() if isinstance(uid, bytes) else str(uid),
                                           "error_code": "ERR_IMAP_CMD",
                                           "error": _msg("ERR_IMAP_CMD", cmd="fetch",
                                                          reason=f"transient: {type(_fe).__name__}")})
                            break
                        try:
                            conn.close()
                        except Exception:
                            pass
                        try:
                            conn.logout()
                        except Exception:
                            pass
                        try:
                            conn = open_imap(account)
                            conn.select(folder, readonly=True)
                        except Exception:
                            break
                if status is None or status != "OK" or not raw or not raw[0]:
                    if status not in (None,) and status != "OK":
                        failed.append({"account": account,
                                       "uid": uid.decode() if isinstance(uid, bytes) else str(uid),
                                       "error_code": "ERR_IMAP_CMD",
                                       "error": _msg("ERR_IMAP_CMD", cmd="fetch", reason="failed")})
                    continue
                try:
                    if isinstance(raw[0], tuple) and len(raw[0]) >= 2:
                        header_part, body_bytes = raw[0][0], raw[0][1]
                    else:
                        header_part, body_bytes = b"", raw[0]
                    env = parse_envelope(body_bytes)
                    received = re.search(rb'INTERNALDATE\s+"([^"]+)"', header_part)
                    if received:
                        from email.utils import parsedate_to_datetime
                        try:
                            stamp = parsedate_to_datetime(received.group(1).decode("ascii"))
                            if stamp is not None and stamp.tzinfo is not None:
                                env["received_at"] = stamp.isoformat()
                        except (ValueError, TypeError, UnicodeError):
                            pass
                except Exception as e:
                    failed.append({"account": account, "uid": str(uid),
                                   "error_code": "ERR_PARSE_FAIL",
                                   "error": _msg("ERR_PARSE_FAIL", what="envelope", reason=str(e))})
                    continue
                size = None
                m = re.search(rb"RFC822\.SIZE\s+(\d+)", header_part) if header_part else None
                if m:
                    try:
                        size = int(m.group(1))
                    except Exception:
                        size = None
                if size is None and isinstance(body_bytes, (bytes, bytearray)):
                    size = len(body_bytes)
                env.update({"uid": uid.decode() if isinstance(uid, bytes) else str(uid),
                            "account": account, "folder": folder,
                            "size": size if size is not None else 0})
                if _outside_time_bounds(env, time_bounds, observed_dates):
                    excluded += 1
                    continue
                entries.append(env)
            idx += page_size
        return max(len(entries) - initial_count, available - excluded)
    finally:
        try:
            conn.close()
        except Exception:
            pass
        try:
            conn.logout()
        except Exception:
            pass


# --- delete / move ---------------------------------------------------------

def _imap_capabilities(conn) -> set[str]:
    return {
        (value.decode("ascii", "ignore")
         if isinstance(value, bytes) else str(value)).upper()
        for value in (getattr(conn, "capabilities", ()) or ())
    }


def _supports_uid_expunge(conn) -> bool:
    # UID EXPUNGE is an extension for IMAP4rev1 (RFC 4315), but part of the
    # base IMAP4rev2 protocol (RFC 9051).  Rev2 servers therefore need not
    # advertise UIDPLUS separately.
    caps = _imap_capabilities(conn)
    return "UIDPLUS" in caps or "IMAP4REV2" in caps


def _supports_atomic_move(conn) -> bool:
    # MOVE is likewise in the IMAP4rev2 base set and an advertised extension
    # on IMAP4rev1 servers.
    caps = _imap_capabilities(conn)
    return "MOVE" in caps or "IMAP4REV2" in caps


def _unselect_without_expunge(conn) -> None:
    """Leave selected state without the destructive semantics of CLOSE.

    ``imaplib.close()`` permanently removes *every* message already carrying
    ``\\Deleted`` in the mailbox, including flags set by another client.  The
    safe release is UNSELECT; LOGOUT remains the final fallback and, by the
    IMAP specification, implicitly closes without expunging.
    """
    unselect = getattr(conn, "unselect", None)
    if callable(unselect):
        try:
            unselect()
        except Exception:
            pass

def _uid_expunge(conn, uids: list[str]) -> str | None:
    """Espunge soltanto gli UID appena marcati, mai l'intera cartella.

    RFC 4315 UIDPLUS è necessario per evitare di cancellare messaggi che un
    altro client aveva già marcato ``\\Deleted``. Senza capability lasciamo i
    flag in place e riportiamo un errore onesto; nessun fallback folder-wide.
    """
    if not uids:
        return None
    if not _supports_uid_expunge(conn):
        return "UIDPLUS or IMAP4rev2 required for safe targeted expunge"
    try:
        status, _ = conn.uid("EXPUNGE", ",".join(str(uid) for uid in uids))
    except Exception as ex:
        return str(ex)
    if status != "OK":
        return str(status)
    return None

def delete(args: dict) -> dict:
    """Cancella mail per UID (IMAP STORE \\Deleted + EXPUNGE).

    Args: account, folder, uids (list of str). Backup blob non gestito qui
    (lasciato all'executor delete_messages se mai esistera').
    """
    from mail_client import open_imap

    account = args.get("account") or "metnos_system"
    folder = args.get("folder") or "INBOX"
    uids = args.get("uids") or []
    if not isinstance(uids, list) or not uids:
        return {"ok": False, "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_INVALID", arg="uids", reason="must be a non-empty list")}
    try:
        conn = open_imap(account)
    except Exception as e:
        return {"ok": False, "error_code": "ERR_EXT_SVC_UNAVAILABLE",
                "error": _msg("ERR_EXT_SVC_UNAVAILABLE"), "detail": f"IMAP connect failed: {e}"}
    results, failed = [], []
    try:
        status, _ = conn.select(folder)
        if status != "OK":
            return {"ok": False, "error_code": "ERR_FOLDER_NOT_FOUND",
                    "error": _msg("ERR_FOLDER_NOT_FOUND", folder=str(folder))}
        if not _supports_uid_expunge(conn):
            return {
                "ok": False,
                "ok_count": 0,
                "fail_count": len(uids),
                "results": [],
                "failed": [{"uid": str(uid),
                            "error_code": "ERR_IMAP_SAFE_DELETE_UNSUPPORTED",
                            "error": _msg("ERR_IMAP_SAFE_DELETE_UNSUPPORTED")}
                           for uid in uids],
                "error_code": "ERR_IMAP_SAFE_DELETE_UNSUPPORTED",
                "error": _msg("ERR_IMAP_SAFE_DELETE_UNSUPPORTED"),
            }
        for uid in uids:
            try:
                u = str(uid)
                st, _ = conn.uid("STORE", u, "+FLAGS", "(\\Deleted)")
                if st != "OK":
                    failed.append({"uid": u, "error_code": "ERR_IMAP_CMD",
                                    "error": _msg("ERR_IMAP_CMD", cmd="STORE", reason=str(st))})
                    continue
                results.append({"uid": u, "account": account, "folder": folder, "ok": True})
            except Exception as e:
                failed.append({"uid": str(uid), "error": str(e)})
        expunge_error = _uid_expunge(
            conn, [r["uid"] for r in results if r.get("ok")])
        if expunge_error:
            pending = [{**item, "ok": False,
                        "completion_state": "marked_deleted"}
                       for item in results]
            failed.extend({
                "uid": item["uid"],
                "error_code": "ERR_IMAP_DELETE_INCOMPLETE",
                "error": _msg("ERR_IMAP_DELETE_INCOMPLETE"),
            } for item in results)
            results = []
        else:
            pending = []
    finally:
        _unselect_without_expunge(conn)
        try:
            conn.logout()
        except Exception:
            pass
    out = {"ok": len(failed) == 0,
            "ok_count": len(results), "fail_count": len(failed),
            "results": results, "failed": failed}
    if pending:
        out.update({
            "pending": pending,
            "completion_state": "marked_deleted",
            "error_code": "ERR_IMAP_DELETE_INCOMPLETE",
            "error": _msg("ERR_IMAP_DELETE_INCOMPLETE"),
        })
    return out


# Identificatori canonici -> special-use IMAP flag. I flag sono invarianti del
# protocollo; gli alias user-facing arrivano dal lessico native-ready.
_FOLDER_SPECIAL_FLAGS = {
    "junk": "\\Junk",
    "trash": "\\Trash",
    "sent": "\\Sent",
    "drafts": "\\Drafts",
}


def resolve_destination(conn, dst_folder: str) -> tuple[str, str | None]:
    """Risolve un nome cartella user-facing ('Spam'/'Trash'/'Junk'/'Posta
    indesiderata') al nome IMAP REALE del server via LIST (§5, no hardcoding).
    Match in ordine: special-use flag (\\Junk/\\Trash/...), nome esatto,
    suffisso-foglia dopo il separatore di gerarchia ('INBOX.Spam' ~ 'Spam').
    Ritorna anche il ruolo del folder trovato. Senza riscontro da LIST il
    ruolo e' indeterminato e la destinazione originale resta invariata."""
    import re as _re
    target = (dst_folder or "").strip()
    if not target:
        return dst_folder, None
    try:
        st, data = conn.list()
    except Exception:
        return dst_folder, None
    if st != "OK" or not data:
        return dst_folder, None
    folders = []  # (name, flags, role)
    for raw in data:
        line = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        m = _re.match(r'\((?P<flags>[^)]*)\)\s+(?:"[^"]*"|\S+)\s+(?P<name>"[^"]+"|\S+)\s*$', line)
        if not m:
            continue
        flags = m.group("flags").lower()
        flag_tokens = flags.split()
        # A mailbox with the Trash flag remains Trash under any name or alias.
        role = "trash" if _FOLDER_SPECIAL_FLAGS["trash"].lower() in flag_tokens else "ordinary"
        folders.append((m.group("name").strip().strip('"'), flags, role))
    tl = target.lower()
    aliases = _residual_lexicon.ready_mapping(_residual_lexicon.MAIL_FOLDER_SPECIAL)
    canonical = next(
        (category for category in _FOLDER_SPECIAL_FLAGS
         if any(str(form).casefold() in tl for form in aliases.get(category, ()))),
        None,
    )
    want = _FOLDER_SPECIAL_FLAGS.get(canonical)
    if want:                                   # 1) special-use flag
        for name, flags, role in folders:
            if want.lower() in flags:
                return name, role
    for name, _, role in folders:              # 2) nome esatto
        if name.lower() == tl:
            return name, role
    for name, _, role in folders:              # 3) suffisso-foglia
        if _re.split(r"[./]", name)[-1].lower() == tl:
            return name, role
    return dst_folder, None


def _resolve_dst_folder(conn, dst_folder: str) -> str:
    return resolve_destination(conn, dst_folder)[0]


def _fetch_message_id(conn, uid) -> str | None:
    """Header `Message-ID` di una mail (ID stabile cross-folder per l'undo:
    l'UID IMAP cambia al COPY, il Message-ID no). La folder sorgente deve
    essere gia' selezionata. None se assente/illeggibile (best-effort)."""
    try:
        st, data = conn.uid("FETCH", str(uid),
                            "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
        if st != "OK" or not data:
            return None
        for part in data:
            if isinstance(part, tuple) and len(part) > 1 and part[1]:
                raw = (part[1].decode("utf-8", "replace")
                       if isinstance(part[1], (bytes, bytearray)) else str(part[1]))
                m = re.search(r"(?i)message-id:\s*(<[^>]+>)", raw)
                if m:
                    return m.group(1).strip()
        return None
    except Exception:
        return None


def move(args: dict, *, folder_check=None) -> dict:
    """Sposta mail fra folder IMAP senza espungere messaggi estranei.

    Args: account, src_folder, dst_folder, uids (list of str).
    """
    from mail_client import open_imap

    account = args.get("account") or "metnos_system"
    src_folder = args.get("src_folder") or args.get("folder") or "INBOX"
    dst_folder = args.get("dst_folder")
    uids = args.get("uids") or []
    if not dst_folder:
        return {"ok": False, "error_code": "ERR_ARG_MISSING",
                "error": _msg("ERR_ARG_MISSING", arg="dst_folder")}
    if not isinstance(uids, list) or not uids:
        return {"ok": False, "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_INVALID", arg="uids", reason="must be a non-empty list")}
    try:
        conn = open_imap(account)
    except Exception as e:
        return {"ok": False, "error_code": "ERR_EXT_SVC_UNAVAILABLE",
                "error": _msg("ERR_EXT_SVC_UNAVAILABLE"), "detail": f"IMAP connect failed: {e}"}
    results, failed = [], []
    try:
        # §5: risolvi il nome user-facing ('Spam') al folder IMAP reale del
        # server ('INBOX.Spam', \\Junk) via LIST — senza, la COPY a 'Spam'
        # fallisce con NO (bug live 32b69247).
        if folder_check is None:
            dst_folder = _resolve_dst_folder(conn, dst_folder)
        else:
            from request_action_contract import folder_check_result

            dst_folder, role = resolve_destination(conn, dst_folder)
            resolution = folder_check_result(folder_check, role=role, effective={
                "account": account, "src_folder": src_folder, "dst_folder": dst_folder,
                "message_ids": [str(uid) for uid in uids], "message_id": None,
            })
            if resolution is not None:
                return resolution
        dst_imap = ('"%s"' % dst_folder) if " " in dst_folder else dst_folder
        status, _ = conn.select(src_folder)
        if status != "OK":
            return {"ok": False, "error_code": "ERR_FOLDER_NOT_FOUND",
                    "error": _msg("ERR_FOLDER_NOT_FOUND", folder=str(src_folder))}
        atomic_move = _supports_atomic_move(conn)
        if not atomic_move and not _supports_uid_expunge(conn):
            return {
                "ok": False,
                "ok_count": 0,
                "fail_count": len(uids),
                "results": [],
                "failed": [{"uid": str(uid),
                            "error_code": "ERR_IMAP_SAFE_MOVE_UNSUPPORTED",
                            "error": _msg("ERR_IMAP_SAFE_MOVE_UNSUPPORTED")}
                           for uid in uids],
                "error_code": "ERR_IMAP_SAFE_MOVE_UNSUPPORTED",
                "error": _msg("ERR_IMAP_SAFE_MOVE_UNSUPPORTED"),
            }
        # §2.8: valida gli uid contro la cartella sorgente REALE. Un UID COPY di
        # un uid INESISTENTE nel folder selezionato ritorna OK ma NON copia
        # nulla (no-op) → il move dichiarerebbe successo senza spostare (bug
        # live 1f3dcc7e: account=None → mailbox sbagliata → uid assenti → 99/99
        # falso successo, 0 spostate). Spostiamo SOLO gli uid realmente
        # presenti; gli altri sono failed onesti, MAI contati come spostati.
        present = None
        try:
            sst, sdata = conn.uid("SEARCH", None, "ALL")
            if sst == "OK" and sdata and sdata[0] is not None:
                present = {x.decode() if isinstance(x, (bytes, bytearray)) else str(x)
                           for x in sdata[0].split()}
        except Exception:
            present = None  # SEARCH fallita: non blocco (conservativo)
        for uid in uids:
            u = str(uid)
            if present is not None and u not in present:
                failed.append({"uid": u, "error_code": "ERR_MSG_NOT_FOUND",
                                "error": "uid %s assente in %s (account %s)"
                                % (u, src_folder, account)})
                continue
            # Message-ID per un UNDO AFFIDABILE: l'UID IMAP cambia al COPY
            # (server-assigned in dst), quindi swap_src_dst NON puo' cercare per
            # uid; cerca la mail in dst PER Message-ID (header globally-unique,
            # sopravvive al COPY — reverse_patterns._swap_src_dst_imap). Lo leggo
            # ORA, mentre la mail e' ancora in src e la folder e' selezionata.
            mid = _fetch_message_id(conn, u)
            try:
                if atomic_move:
                    st, _ = conn.uid("MOVE", u, dst_imap)
                    if st != "OK":
                        failed.append({
                            "uid": u, "error_code": "ERR_IMAP_CMD",
                            "error": _msg("ERR_IMAP_CMD", cmd="UID MOVE",
                                          reason=str(st)),
                        })
                        continue
                    results.append({
                        "uid": u, "account": account,
                        "src": src_folder, "dst": dst_folder,
                        "src_folder": src_folder,
                        "dst_folder": dst_folder,
                        "message_id": mid, "ok": True,
                        "completion_state": "moved",
                    })
                    continue
                # COPY first (so we never DELETE before confirming, §2.9)
                st, _ = conn.uid("COPY", u, dst_imap)
                if st != "OK":
                    failed.append({"uid": u, "error_code": "ERR_IMAP_CMD",
                                    "error": _msg("ERR_IMAP_CMD", cmd="COPY", reason=str(st))})
                    continue
                st2, _ = conn.uid(
                    "STORE", u, "+FLAGS.SILENT", "(\\Deleted)")
                if st2 != "OK":
                    failed.append({"uid": u, "error_code": "ERR_IMAP_CMD",
                                    "error": _msg("ERR_IMAP_CMD", cmd="STORE-post-COPY", reason=str(st2))})
                    continue
                # `src`/`dst` + `message_id` = schema atteso da swap_src_dst
                # (reverse_patterns._swap_src_dst). src_folder/dst_folder tenuti
                # per i consumer leggibili (final message).
                results.append({"uid": u, "account": account,
                                "src": src_folder, "dst": dst_folder,
                                "src_folder": src_folder, "dst_folder": dst_folder,
                                "message_id": mid, "ok": True})
            except Exception as e:
                failed.append({"uid": u, "error": str(e)})
        pending = []
        if not atomic_move:
            expunge_error = _uid_expunge(
                conn, [r["uid"] for r in results if r.get("ok")])
            if expunge_error:
                pending = [{**item, "ok": False,
                            "completion_state": "copied_and_marked_deleted"}
                           for item in results]
                failed.extend({
                    "uid": item["uid"],
                    "error_code": "ERR_IMAP_MOVE_INCOMPLETE",
                    "error": _msg("ERR_IMAP_MOVE_INCOMPLETE"),
                } for item in results)
                results = []
            else:
                for item in results:
                    item["completion_state"] = "moved"
    finally:
        if folder_check is None or getattr(conn, "state", None) == "SELECTED":
            _unselect_without_expunge(conn)
        try:
            conn.logout()
        except Exception:
            pass
    out = {"ok": len(failed) == 0,
            "ok_count": len(results), "fail_count": len(failed),
            "results": results, "failed": failed}
    if pending:
        out.update({
            "pending": pending,
            "completion_state": "copied_and_marked_deleted",
            "error_code": "ERR_IMAP_MOVE_INCOMPLETE",
            "error": _msg("ERR_IMAP_MOVE_INCOMPLETE"),
        })
    return out
