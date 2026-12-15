"""Calendar backend local ICS — implementazione minimale (14/5/2026).

Builtin per `client="local"` dei verbi events. `read`, `create`, `delete`,
`find_empty` sono TUTTI implementati su storage
`~/.local/share/metnos/calendar.ics` (singolo file iCal): read = parser
tollerante, create = append VEVENT, delete = rewrite atomico idempotente.
"local" e' un backend a pieno titolo come google_workspace (non un default
forzato): la SELEZIONE del backend e' compito del runtime, non dell'LLM.

Calendar vuoto: file mancante o vuoto = nessun evento. `read` ritorna
entries=[] ok=true (stato legittimo, non not_implemented). `find_empty`
computa slot liberi nella finestra × time_of_day × size, escludendo
overlap con events caricati.

Storage iCal: lettura tollerante via parser minimale (VEVENT con DTSTART/
DTEND ISO). Stesura completa rimandata quando `create` sara' necessario.

Verbi esposti:
- `read(args) -> dict`: lettura eventi per finestra (entries §2.6).
- `create(args) -> dict`: append VEVENT al file iCal (results §2.6).
- `delete(args) -> dict`: rewrite atomico idempotente per uid (results §2.6).
- `find_events_empty(args) -> dict`: gap calculation (entries §2.6, ADR 0127).
  Nome 1:1 con l'executor `find_events_empty` perche' il qualifier `_empty`
  da solo (`find_empty`) violerebbe la lettura intuitiva del vocab §2.2
  («empty» non e' fra i 17 oggetti). `read`/`create`/`delete` mantengono
  l'oggetto implicito (calendar gestisce solo events).
"""
from __future__ import annotations

import errno
import os
import re
import sys
import tempfile
from collections import defaultdict, deque
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# §7.11 — risali alla runtime root per import config
_RUNTIME = os.environ.get("METNOS_RUNTIME") or next(
    str(p / "runtime") for p in Path(__file__).resolve().parents
    if (p / "runtime" / "config.py").is_file())
if _RUNTIME not in sys.path:
    sys.path.insert(0, _RUNTIME)
import config as _C  # noqa: E402
from executor_helpers import backup_file_for_undo  # noqa: E402
from messages import get as _msg  # noqa: E402  §11 i18n

ROME = ZoneInfo("Europe/Rome")
_DEFAULT_STORAGE = _C.PATH_USER_DATA / "calendar.ics"


def _storage_path() -> Path:
    env = os.environ.get("METNOS_CALENDAR_ICS")
    return Path(env) if env else _DEFAULT_STORAGE


def _err(msg=None, *, with_entries=False, with_results=False, extra=None):
    # §11 i18n: default = stub "scrittura non implementata" risolto per lingua.
    if msg is None:
        msg = _msg("ERR_CALENDAR_WRITE_NOT_IMPL")
    out = {"ok": False, "error": msg, "error_class": "not_implemented"}
    if with_entries:
        out["entries"] = []
        out["used"] = 0
    if with_results:
        out["results"] = []
        out["used"] = 0
    if extra:
        out.update(extra)
    return out


# ---------------------------------------------------------------------------
# Parser size e time_of_day
# ---------------------------------------------------------------------------

_RE_SIZE = re.compile(r"^\s*(\d+)\s*(hour|hours|h|min|mins|minutes|m)?\s*$", re.I)
_RE_HHMM_RANGE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")

# Lingua-specifica IT (locale-free, table-driven §7.9). Per altre lingue
# estendere il dict tramite vocab oppure prompt_loader; per ora IT canonico
# perche' display_template e' user-facing italiano.
_WEEKDAY_SHORT_IT = ("lun", "mar", "mer", "gio", "ven", "sab", "dom")
_MONTH_SHORT_IT = (
    "gen", "feb", "mar", "apr", "mag", "giu",
    "lug", "ago", "set", "ott", "nov", "dic",
)


def _fmt_human_dt(dt: datetime) -> str:
    """Format human-readable IT compatto: «lun 18 mag, 09:00» (no zero-pad
    per il giorno). §7.9 deterministico, no locale module (fragile)."""
    return (f"{_WEEKDAY_SHORT_IT[dt.weekday()]} {dt.day} "
            f"{_MONTH_SHORT_IT[dt.month - 1]}, "
            f"{dt.hour:02d}:{dt.minute:02d}")


def _fmt_human_slot(start: datetime, end: datetime) -> str:
    """Format compatto «lun 18 mag, 09:00–10:00» se stesso giorno; altrimenti
    «<start_human> – <end_human>». Dash unicode `–` (en dash) per range orari."""
    if start.date() == end.date():
        return (f"{_WEEKDAY_SHORT_IT[start.weekday()]} {start.day} "
                f"{_MONTH_SHORT_IT[start.month - 1]}, "
                f"{start.hour:02d}:{start.minute:02d}"
                f"–{end.hour:02d}:{end.minute:02d}")
    return f"{_fmt_human_dt(start)} – {_fmt_human_dt(end)}"

_TOD_RANGES = {
    "morning": (dtime(9, 0), dtime(12, 0)),
    "afternoon": (dtime(14, 0), dtime(18, 0)),
    "evening": (dtime(19, 0), dtime(22, 0)),
    "any": (dtime(9, 0), dtime(18, 0)),
}


def _parse_size_minutes(spec) -> int:
    if not isinstance(spec, str):
        raise ValueError(f"size must be str, got {type(spec).__name__}")
    m = _RE_SIZE.match(spec)
    if not m:
        raise ValueError(f"unrecognized size {spec!r}: use '1hour', '30min', '90'")
    n = int(m.group(1))
    if n <= 0:
        raise ValueError(f"size must be positive, got {n}")
    unit = (m.group(2) or "min").lower()
    return n * 60 if unit in ("hour", "hours", "h") else n


def _parse_time_of_day(spec):
    if not isinstance(spec, str):
        return _TOD_RANGES["any"]
    s = spec.strip().lower()
    if s in _TOD_RANGES:
        return _TOD_RANGES[s]
    m = _RE_HHMM_RANGE.match(s)
    if m:
        return (
            dtime(int(m.group(1)), int(m.group(2))),
            dtime(int(m.group(3)), int(m.group(4))),
        )
    raise ValueError(
        f"unrecognized time_of_day {spec!r}: "
        f"use 'morning'|'afternoon'|'evening'|'any'|'HH:MM-HH:MM'"
    )


# ---------------------------------------------------------------------------
# Parser iCal minimale (solo VEVENT con DTSTART/DTEND)
# ---------------------------------------------------------------------------

_RE_EVENT_BOUNDARY = re.compile(r"^(BEGIN|END):VEVENT[ \t]*(?:\r?\n|\Z)", re.M | re.I)
_RE_FOLDED_LINE = re.compile(r"\r?\n[ \t]")
_RE_CALENDAR_END = re.compile(r"^END:VCALENDAR[ \t]*(?:\r?\n|\Z)", re.M | re.I)
_RE_DTSTART = re.compile(r"^DTSTART(?:;[^:]*)?:(\S+)\s*$", re.M | re.I)
_RE_DTEND = re.compile(r"^DTEND(?:;[^:]*)?:(\S+)\s*$", re.M | re.I)
_RE_SUMMARY = re.compile(r"^SUMMARY:(.+)$", re.M | re.I)


def _event_spans(raw: str):
    start = None
    for boundary in _RE_EVENT_BOUNDARY.finditer(raw):
        if boundary[1].upper() == "BEGIN":
            start = boundary.start()
        elif start is not None:
            yield start, boundary.end()
            start = None


def _event_uid(block: str) -> str:
    depth = 0
    for line in _RE_FOLDED_LINE.sub("", block).split("\n"):
        name, _, value = line.removesuffix("\r").partition(":")
        name = name.split(";", 1)[0].upper()
        if name == "BEGIN":
            depth += 1
        elif name == "END":
            depth -= 1
        elif depth == 1 and name == "UID":
            return value
    return ""


def _parse_ical_dt(s: str) -> datetime | None:
    if not s:
        return None
    s = s.strip()
    if s.endswith("Z"):
        dt = datetime.strptime(s, "%Y%m%dT%H%M%SZ").replace(tzinfo=ZoneInfo("UTC"))
        return dt.astimezone(ROME)
    try:
        return datetime.fromisoformat(s).astimezone(ROME)
    except ValueError:
        pass
    try:
        return datetime.strptime(s, "%Y%m%dT%H%M%S").replace(tzinfo=ROME)
    except ValueError:
        return None


def _load_events(path: Path, read_bytes=None) -> list[dict]:
    """Calendar vuoto = file mancante o vuoto. Parser tollerante: skip VEVENT
    senza DTSTART/DTEND validi (§2.8: niente errori, solo skip silenti — l'unico
    impatto e' meno conflitti rilevati, e il calendar non viene MUTATO qui).
    """
    try:
        raw = read_bytes(path).decode("utf-8") if read_bytes else path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError:
        if read_bytes:
            raise
        return []
    out = []
    for first, last in _event_spans(raw):
        body = raw[first:last]
        ms = _RE_DTSTART.search(body)
        me = _RE_DTEND.search(body)
        if not (ms and me):
            continue
        s = _parse_ical_dt(ms.group(1))
        e = _parse_ical_dt(me.group(1))
        if not (s and e and s < e):
            continue
        out.append({
            "start": s,
            "end": e,
            "summary": (_RE_SUMMARY.search(body) or [None, ""])[1] if _RE_SUMMARY.search(body) else "",
            "uid": _event_uid(body),
        })
    return out


# ---------------------------------------------------------------------------
# Formattazione ISO con offset Europe/Rome
# ---------------------------------------------------------------------------

def _fmt_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ROME)
    s = dt.strftime("%Y-%m-%dT%H:%M:%S%z")
    return s[:-2] + ":" + s[-2:]


def _overlaps_any(slot_start: datetime, slot_end: datetime, events: list[dict]) -> bool:
    for ev in events:
        if slot_start < ev["end"] and ev["start"] < slot_end:
            return True
    return False


def _generate_slots(win_start, win_end, tod_start, tod_end, size_min,
                    max_results, events, now, *, one_per_day=False):
    """Genera slot liberi della finestra × time_of_day × size. Output
    record `free_slot` con campi user-facing `start_human`/`end_human`/
    `when_human` (locale IT, formattazione deterministica §7.9).

    `one_per_day=True` ritorna un solo slot per giorno (il primo libero,
    UX «3 orari su 3 giorni» quando max_results <= giorni della finestra).
    Default False: tutti gli slot consecutivi del giorno corrente prima del
    successivo. Il caller (`find_events_empty`) decide la politica.
    """
    slots = []
    day = win_start.date()
    last_day = win_end.date()
    while day <= last_day:
        day_tod_start = datetime.combine(day, tod_start, tzinfo=ROME)
        day_tod_end = datetime.combine(day, tod_end, tzinfo=ROME)
        slot_start = max(day_tod_start, win_start, now)
        if slot_start > day_tod_start:
            delta_min = int((slot_start - day_tod_start).total_seconds() // 60)
            rem = delta_min % size_min
            if rem:
                slot_start = slot_start + timedelta(minutes=size_min - rem)
        picked_today = False
        while slot_start + timedelta(minutes=size_min) <= min(day_tod_end, win_end):
            slot_end = slot_start + timedelta(minutes=size_min)
            if not _overlaps_any(slot_start, slot_end, events):
                slots.append({
                    "kind": "free_slot",
                    "start": _fmt_iso(slot_start),
                    "end": _fmt_iso(slot_end),
                    "start_human": _fmt_human_dt(slot_start),
                    "end_human": _fmt_human_dt(slot_end),
                    "when_human": _fmt_human_slot(slot_start, slot_end),
                    "duration_min": size_min,
                    "weekday": slot_start.strftime("%A").lower(),
                })
                if len(slots) >= max_results:
                    return slots
                picked_today = True
                if one_per_day:
                    break
            slot_start = slot_end
        day = day + timedelta(days=1)
        if one_per_day and picked_today:
            # se one_per_day esaurisce i giorni prima di max_results, ok:
            # continueremo coi prossimi giorni della finestra.
            pass
    return slots


# ---------------------------------------------------------------------------
# read — legge eventi per finestra temporale
# ---------------------------------------------------------------------------

def read(args: dict, *, path: Path | None = None, read_bytes=None) -> dict:
    """Legge eventi del calendario locale per la finestra data.

    Args:
        time_window: str (default 'next-7d').
        top_k:       int >= 0 (default 50; 0 = no cap §2.4).
        calendar_id: str (ignorato dal backend local).

    Output produttore §2.6: entries: list[{start, end, summary, uid}].
    Calendar vuoto = entries=[] ok=true.
    """
    if not isinstance(args, dict):
        return _err(_msg("ERR_ARGS_NOT_OBJECT"), with_entries=True,
                    extra={"error_class": "invalid_args"})

    spec = args.get("time_window") or "next-7d"
    top_k = args.get("top_k")
    if top_k is None:
        top_k = 50
    try:
        top_k = int(top_k)
    except (TypeError, ValueError):
        return _err(_msg("ERR_ARG_NOT_INT", arg="top_k"), with_entries=True,
                    extra={"error_class": "invalid_args"})
    if top_k < 0:
        return _err(_msg("ERR_ARG_NOT_NONNEGATIVE_INT", arg="top_k"),
                    with_entries=True, extra={"error_class": "invalid_args"})

    try:
        from time_window_parser import parse_time_window
        start_iso, end_iso = parse_time_window(spec)
    except (ImportError, ValueError) as e:
        return _err(_msg("ERR_TIME_WINDOW_INVALID", label=f"{spec!r}: {e}"),
                    with_entries=True, extra={"error_class": "invalid_args"})

    win_start = datetime.fromisoformat(start_iso)
    win_end = datetime.fromisoformat(end_iso)

    path = path if path is not None else _storage_path()
    events = _load_events(path, read_bytes)
    in_window = [
        ev for ev in events
        if ev["start"] < win_end and ev["end"] > win_start
    ]
    in_window.sort(key=lambda ev: ev["start"])
    cap = top_k if top_k > 0 else len(in_window)
    truncated = top_k > 0 and len(in_window) > top_k
    entries = [
        {
            "start": _fmt_iso(ev["start"]),
            "end": _fmt_iso(ev["end"]),
            "summary": ev["summary"],
            "uid": ev["uid"],
        }
        for ev in in_window[:cap]
    ]
    out = {
        "ok": True,
        "entries": entries,
        "used": len(entries),
        "calendar_source": "local_ics" if path.exists() else "empty",
    }
    if truncated:
        out["truncated"] = True
        out["truncated_what"] = "events"
        out["available_total"] = len(in_window)
        out["cap_field"] = "top_k"
        out["cap_value"] = top_k
    return out


# ---------------------------------------------------------------------------
# create / delete — writer iCal (append VEVENT / rewrite atomico idempotente)
# ---------------------------------------------------------------------------

def _ical_escape(s: str) -> str:
    """Escape minimo iCal (RFC 5545 §3.3.11): \\ , ; CRLF."""
    if not isinstance(s, str):
        return ""
    return (s.replace("\\", "\\\\")
             .replace(";", "\\;")
             .replace(",", "\\,")
             .replace("\n", "\\n")
             .replace("\r", ""))


def _ical_dt_utc(dt: datetime) -> str:
    """Format datetime iCal UTC (DTSTART/DTEND): `YYYYMMDDTHHMMSSZ`."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ROME)
    return dt.astimezone(ZoneInfo("UTC")).strftime("%Y%m%dT%H%M%SZ")


def _gen_uid(start: datetime, summary: str) -> str:
    """UID stabile: sha8(start_iso + summary) + @metnos.local. Sufficiente
    per evitare collisioni tra eventi distinti, deterministico §7.9."""
    import hashlib
    src = f"{_fmt_iso(start)}|{summary}".encode("utf-8")
    return hashlib.sha256(src).hexdigest()[:16] + "@metnos.local"


def create(args: dict) -> dict:
    """Crea UN evento nel calendar locale `~/.local/share/metnos/calendar.ics`.

    Args:
        summary: str (richiesto). Titolo evento.
        start:   ISO 8601 con offset (richiesto). `2026-05-18T09:00:00+02:00`.
        end:     ISO 8601 con offset > start (richiesto).
        location:    str (opzionale).
        description: str (opzionale).
        attendees:   list[str] o str (opzionale).
        calendar_id: str (ignorato dal backend local).

    Output trasformativo §2.6: `results: [{uid, summary, start, end, ...}]`.
    Append-only VEVENT al file iCal (crea il file se mancante con
    PRODID/VERSION minimi). `_undo: {ids: [<uid>], reverse_pattern:
    "delete_events_by_id"}` per il reverse handler §2.3.
    """
    if not isinstance(args, dict):
        return _err(_msg("ERR_ARGS_NOT_OBJECT"), with_results=True,
                    extra={"error_class": "invalid_args", "n_created": 0})

    missing = [k for k in ("summary", "start", "end") if not args.get(k)]
    if missing:
        return _err(
            _msg("ERR_EVENT_FIELDS_REQUIRED"),
            with_results=True,
            extra={"error_class": "invalid_args", "n_created": 0},
        )

    summary = str(args["summary"]).strip()
    try:
        start_dt = datetime.fromisoformat(str(args["start"]))
        end_dt = datetime.fromisoformat(str(args["end"]))
    except ValueError as ex:
        return _err(_msg("ERR_DATETIME_INVALID", reason=str(ex)),
                    with_results=True,
                    extra={"error_class": "invalid_args", "n_created": 0})
    if end_dt <= start_dt:
        return _err(_msg("ERR_END_BEFORE_START"), with_results=True,
                    extra={"error_class": "invalid_args", "n_created": 0})

    location = str(args.get("location") or "").strip()
    description = str(args.get("description") or "").strip()
    attendees = args.get("attendees") or []
    if isinstance(attendees, str):
        attendees = [attendees]
    if not isinstance(attendees, list):
        attendees = []

    uid = _gen_uid(start_dt, summary)
    now_dt = datetime.now(tz=ZoneInfo("UTC"))

    vevent_lines = [
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{_ical_dt_utc(now_dt)}",
        f"DTSTART:{_ical_dt_utc(start_dt)}",
        f"DTEND:{_ical_dt_utc(end_dt)}",
        f"SUMMARY:{_ical_escape(summary)}",
    ]
    if location:
        vevent_lines.append(f"LOCATION:{_ical_escape(location)}")
    if description:
        vevent_lines.append(f"DESCRIPTION:{_ical_escape(description)}")
    for att in attendees:
        att_s = str(att).strip()
        if att_s:
            prefix = "" if att_s.lower().startswith("mailto:") else "mailto:"
            vevent_lines.append(f"ATTENDEE:{prefix}{att_s}")
    vevent_lines.append("END:VEVENT")
    vevent_block = "\r\n".join(vevent_lines) + "\r\n"

    path = _storage_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    if not path.exists():
        header = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "PRODID:-//Metnos//local_ics//IT\r\n"
            "CALSCALE:GREGORIAN\r\n"
            "END:VCALENDAR\r\n"
        )
        path.write_text(header, encoding="utf-8")

    # Append VEVENT prima di END:VCALENDAR. Lettura tollerante: se END manca,
    # appendi e basta (riconosciamo "raw" fallback). §2.8 no silent failure
    # sull'I/O — eccezioni propagate al caller.
    try:
        existing = path.read_text(encoding="utf-8")
    except OSError as ex:
        return _err(_msg("ERR_CALENDAR_READ", reason=str(ex)), with_results=True,
                    extra={"error_class": "storage_error", "n_created": 0})

    end_marker = "END:VCALENDAR"
    if end_marker in existing:
        new_content = existing.replace(end_marker, vevent_block + end_marker, 1)
    else:
        new_content = existing.rstrip("\r\n") + "\r\n" + vevent_block + end_marker + "\r\n"

    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(new_content, encoding="utf-8")
    tmp_path.replace(path)

    return {
        "ok": True,
        "n_created": 1,
        "results": [{
            "ok": True,
            "id": uid,
            "uid": uid,
            "summary": summary,
            "start": _fmt_iso(start_dt),
            "end": _fmt_iso(end_dt),
            "location": location,
            "calendar_source": "local_ics",
            "htmlLink": "",  # local non ha URL
        }],
        "_undo": {
            "ids": [uid],
            "reverse_pattern": "delete_events_by_id",
        },
    }


def _replace_calendar(path: Path, expected: bytes | None, updated: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        candidate = Path(stream.name)
        try:
            if expected is not None:
                os.fchmod(stream.fileno(), path.stat().st_mode & 0o777)
            stream.write(updated)
            stream.flush()
            os.fsync(stream.fileno())
            try:
                current = path.read_bytes()
            except FileNotFoundError:
                current = None
            if current != expected:
                raise OSError(errno.EAGAIN, os.strerror(errno.EAGAIN), path)
            candidate.replace(path)
        finally:
            candidate.unlink(missing_ok=True)


def delete(args: dict, *, path: Path | None = None, read_bytes=None, backup=None, replace=None) -> dict:
    """Cancella 1+ eventi per uid/id dal calendar locale.

    Args:
        event_ids: list[str] (plurale §2.1).
        event_id:  str (singolare, normalizzato a list).
        entries:   list[{id|uid, ...}] (da from_step di executor produttore).
        calendar_id: str (ignorato).

    Output trasformativo §2.6: `results: list`. Idempotente (uid non
    presenti = skip silente). Storage del file e' un rewrite atomico.
    """
    if not isinstance(args, dict):
        return _err(_msg("ERR_ARGS_NOT_OBJECT"), with_results=True,
                    extra={"error_class": "invalid_args", "n_deleted": 0})

    ids: list[str] = []
    if isinstance(args.get("event_ids"), list):
        ids.extend(str(x).strip() for x in args["event_ids"] if x)
    eid = args.get("event_id")
    if isinstance(eid, str) and eid.strip():
        ids.append(eid.strip())
    entries = args.get("entries") or []
    if isinstance(entries, list):
        for e in entries:
            if isinstance(e, dict):
                v = e.get("uid") or e.get("id")
                if isinstance(v, str) and v.strip():
                    ids.append(v.strip())

    if not ids:
        return _err(_msg("ERR_ARG_MISSING_ONE_OF",
                         options="event_id, event_ids, entries"),
                    with_results=True,
                    extra={"error_class": "invalid_args", "n_deleted": 0})

    path = path if path is not None else _storage_path()
    try:
        original = read_bytes(path) if read_bytes else path.read_bytes()
        raw = original.decode("utf-8")
    except FileNotFoundError:
        return {"ok": True, "n_deleted": 0, "results": [],
                "calendar_source": "empty"}
    except (OSError, UnicodeError) as ex:
        return _err(_msg("ERR_CALENDAR_READ", reason=str(ex)), with_results=True,
                    extra={"error_class": "storage_error", "n_deleted": 0})

    requested = set(ids)
    matches = defaultdict(deque)
    for first, last in _event_spans(raw):
        uid = _event_uid(raw[first:last])
        if uid and uid in requested:
            matches[uid].append((first, last))

    results, removed, not_found = [], [], []
    for uid in ids:
        if matches[uid]:
            first, last = matches[uid].popleft()
            removed.append((first, last))
            results.append({"ok": True, "uid": uid, "id": uid,
                            "vevent": raw[first:last]})
        else:
            not_found.append(uid)
            results.append({"ok": False, "uid": uid, "id": uid,
                            "error": "uid_not_found"})

    if removed:
        try:
            if backup is not None:
                backup(original)
            else:
                with Path(backup_file_for_undo(path)).open("rb") as snapshot:
                    if snapshot.read() != original:
                        raise OSError(errno.EIO, os.strerror(errno.EIO))
                    os.fsync(snapshot.fileno())
        except OSError as ex:
            return _err(_msg("ERR_IO", detail=str(ex)), with_results=True,
                        extra={"error_class": "undo_backup_failed", "n_deleted": 0})

        remaining, cursor = [], 0
        for first, last in sorted(removed):
            remaining.append(raw[cursor:first])
            cursor = last
        remaining.append(raw[cursor:])
        try:
            (replace or _replace_calendar)(path, original, "".join(remaining).encode("utf-8"))
        except OSError as ex:
            return _err(_msg("ERR_IO", detail=str(ex)), with_results=True,
                        extra={"error_class": "storage_error", "n_deleted": 0})

    return {
        "ok": True,
        "n_deleted": len(removed),
        "not_found": not_found,
        "results": results,
        "calendar_source": "local_ics",
    }


def restore(args: dict, *, path: Path | None = None, read_bytes=None, replace=None) -> dict:
    """Undo §2.3 di `delete`: re-inserisce blocchi VEVENT (testo) nel calendar.

    Args: `vevents: list[str]` = blocchi `BEGIN:VEVENT...END:VEVENT` catturati
    dal delete. Idempotente: un uid gia' presente nel calendar viene saltato.
    Rewrite atomico, stesso storage di create/delete.
    """
    if not isinstance(args, dict):
        return _err(_msg("ERR_ARGS_NOT_OBJECT"), with_results=True,
                    extra={"error_class": "invalid_args", "n_restored": 0})
    vevents = [v for v in (args.get("vevents") or []) if isinstance(v, str) and v.strip()]
    if not vevents:
        return {"ok": True, "n_restored": 0, "results": [],
                "calendar_source": "local_ics"}

    path = path if path is not None else _storage_path()
    try:
        original = read_bytes(path) if read_bytes else path.read_bytes()
        existing = original.decode("utf-8")
    except FileNotFoundError:
        original = None
        existing = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
                    "PRODID:-//Metnos//local_ics//IT\r\nCALSCALE:GREGORIAN\r\n"
                    "END:VCALENDAR\r\n")
    except (OSError, UnicodeError) as ex:
        return _err(_msg("ERR_CALENDAR_READ", reason=str(ex)), with_results=True,
                    extra={"error_class": "storage_error", "n_restored": 0})

    blocks = []
    for receipt in vevents:
        spans = list(_event_spans(receipt))
        if not spans:
            return _err(_msg("ERR_ARG_INVALID", arg="vevents", reason="VEVENT"),
                        with_results=True,
                        extra={"error_class": "invalid_args", "n_restored": 0})
        blocks.extend(receipt[first:last] for first, last in spans)

    present_uids = {_event_uid(existing[first:last])
                    for first, last in _event_spans(existing)}
    results, to_restore = [], []
    for block in blocks:
        uid = _event_uid(block)
        if uid and uid in present_uids:
            results.append({"ok": True, "uid": uid, "restored": False,
                            "reason": "already_present"})
            continue
        to_restore.append(block if block.endswith("\n") else block + "\r\n")
        present_uids.add(uid)
        results.append({"ok": True, "uid": uid, "restored": True})

    if to_restore:
        restored = "".join(to_restore)
        end = _RE_CALENDAR_END.search(existing)
        if end:
            updated = existing[:end.start()] + restored + existing[end.start():]
        else:
            updated = existing.rstrip("\r\n") + "\r\n" + restored + "END:VCALENDAR\r\n"
        try:
            if replace is None:
                path.parent.mkdir(parents=True, exist_ok=True)
            (replace or _replace_calendar)(path, original, updated.encode("utf-8"))
        except OSError as ex:
            return _err(_msg("ERR_IO", detail=str(ex)), with_results=True,
                        extra={"error_class": "storage_error", "n_restored": 0})
    return {"ok": True, "n_restored": len(to_restore), "results": results,
            "calendar_source": "local_ics"}


# ---------------------------------------------------------------------------
# find_empty — gap calculation (ADR 0127)
# ---------------------------------------------------------------------------

def find_events_empty(args: dict) -> dict:
    """Computa finestre VUOTE del calendar nella finestra × time_of_day × size.

    Args:
        time_windows: list[str] (default ['next-week']).
        size:         str unit-aware ('1hour', '30min', '90'). Default '1hour'.
        time_of_day:  'morning'|'afternoon'|'evening'|'any'|'HH:MM-HH:MM'.
        max_results:  int >= 0 (default 10; 0 = cap 100 §2.4).
        calendar_id:  str (ignorato).

    Output: entries: list[{kind:'free_slot', start, end, duration_min, weekday}].
    Calendar vuoto = tutti gli slot della finestra×tod sono liberi.
    """
    if not isinstance(args, dict):
        return _err(_msg("ERR_ARGS_NOT_OBJECT"), with_entries=True,
                    extra={"error_class": "invalid_args"})

    tw_raw = args.get("time_windows")
    if tw_raw is None:
        time_windows = ["next-week"]
    elif isinstance(tw_raw, str):
        time_windows = [tw_raw]
    else:
        time_windows = tw_raw
    if not isinstance(time_windows, list) or not time_windows:
        return _err(_msg("ERR_ARG_EMPTY_LIST", arg="time_windows"),
                    with_entries=True, extra={"error_class": "invalid_args"})

    size = args.get("size") or "1hour"
    time_of_day = args.get("time_of_day") or "morning"

    max_results = args.get("max_results")
    if max_results is None:
        max_results = 10
    try:
        max_results = int(max_results)
    except (TypeError, ValueError):
        return _err(_msg("ERR_ARG_NOT_INT", arg="max_results"),
                    with_entries=True, extra={"error_class": "invalid_args"})
    if max_results < 0:
        return _err(_msg("ERR_ARG_NOT_NONNEGATIVE_INT", arg="max_results"),
                    with_entries=True, extra={"error_class": "invalid_args"})
    if max_results == 0:
        max_results = 100

    try:
        size_min = _parse_size_minutes(size)
    except ValueError as e:
        return _err(str(e), with_entries=True,
                    extra={"error_class": "invalid_args"})

    # calendar_id: stringa NON vuota se passata (lookup ID semantic);
    # None/missing accettato (default backend).
    cal_id = args.get("calendar_id")
    if cal_id is not None and (not isinstance(cal_id, str) or not cal_id.strip()):
        return _err(_msg("ERR_ARG_NOT_NONEMPTY_STRING", arg="calendar_id"),
                    with_entries=True, extra={"error_class": "invalid_args"})

    try:
        tod_start, tod_end = _parse_time_of_day(time_of_day)
    except ValueError as e:
        return _err(str(e), with_entries=True,
                    extra={"error_class": "invalid_args"})
    if tod_start >= tod_end:
        return _err(_msg("ERR_ARG_INVALID", arg="time_of_day",
                         reason=repr(time_of_day)),
                    with_entries=True, extra={"error_class": "invalid_args"})

    try:
        from time_window_parser import parse_time_window
        windows = [parse_time_window(w) for w in time_windows]
    except (ImportError, ValueError) as e:
        return _err(str(e), with_entries=True,
                    extra={"error_class": "invalid_args"})

    events = _load_events(_storage_path())
    now = datetime.now(tz=ROME)

    # one_per_day default: se max_results <= giorni totali delle finestre,
    # spreading 1-per-giorno produce UX «3 giorni distinti» invece di «3
    # slot consecutivi stesso giorno». Override esplicito via arg
    # `one_per_day` (bool, default heuristica). §7.9.
    _arg_one = args.get("one_per_day")
    if _arg_one is None:
        total_days = 0
        for (s_iso, e_iso) in windows:
            ws = datetime.fromisoformat(s_iso).date()
            we = datetime.fromisoformat(e_iso).date()
            total_days += (we - ws).days + 1
        one_per_day = max_results <= total_days
    else:
        one_per_day = bool(_arg_one)

    all_slots: list[dict] = []
    for (start_iso, end_iso) in windows:
        win_start = datetime.fromisoformat(start_iso)
        win_end = datetime.fromisoformat(end_iso)
        remaining = max_results - len(all_slots)
        if remaining <= 0:
            break
        slots = _generate_slots(
            win_start, win_end, tod_start, tod_end, size_min,
            remaining, events, now,
            one_per_day=one_per_day,
        )
        all_slots.extend(slots)

    cal_id_norm = cal_id if cal_id else "primary"
    for s in all_slots:
        s.setdefault("calendar_id", cal_id_norm)

    return {
        "ok": True,
        "entries": all_slots,
        "used": len(all_slots),
        "available_total": len(all_slots),
        "calendar_source": "local_ics" if _storage_path().exists() else "empty",
    }
