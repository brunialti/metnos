"""runtime/backends/events — builtin calendar/events backends.

Architettura (decisione 13/5/2026, Q1 canonical+args, sequel di
`runtime/backends/files/` e `runtime/backends/messages/` del 13/5/2026):
- Ogni file `<provider>.py` espone le funzioni dei verbi events
  (read/create/delete/find_events_empty) per UN provider builtin. Calendar NON ha
  concetto di `channel` (a differenza di messaging): c'e' solo `client`.
- Gli executor `read_events.py`/`create_events.py`/`delete_events.py`/
  `find_events_empty.py` dispatchano esplicitamente via `_HANDLERS` table
  cablato (chiave: solo `client`).
- NIENTE registry magico, NIENTE @register decorator: dispatch table
  cablato esplicitamente (the design guide §7.2 + §7.9).

Backend builtin disponibili:
- `local_ics`: implementazione minimale (14/5/2026). `read` + `find_events_empty`
  girano su storage `~/.local/share/metnos/calendar.ics` (file mancante =
  calendar vuoto, stato legittimo §2.8). `create`/`delete` restano stub
  esplicito (NOT_IMPLEMENTED, §2.8) finche' parser/writer iCal completo
  non e' giustificato. Override storage via env `METNOS_CALENDAR_ICS`.

Predisposizione plugin esterni (ADR pending):
- Quando si aggiungeranno plugin esterni in
  `~/.local/share/metnos/plugins/calendar-*/`, il dispatcher dell'executor
  arricchira' `_HANDLERS` via plugin loader (scan dei plugin manifest +
  import dinamico + trust gate). NIENTE registry magico ora; il pattern
  resta semplice e Pythonico.
- Vincoli previsti per il loader plugin:
  1. Manifest dichiara contract_version + (verb, client) tuples
  2. Trust gate: enabled=true + consent_token in cred store
  3. Precedenza: builtin > plugin (no override builtin senza force flag)

Funzioni per backend:
- `read(args: dict) -> dict`: legge eventi per finestra temporale.
- `create(args: dict) -> dict`: crea UN evento (summary/start/end/...).
- `delete(args: dict) -> dict`: elimina eventi per id (vettoriale).
- `find_events_empty(args: dict) -> dict`: computa finestre VUOTE del calendar
  (gap fra eventi, filtrabili per size e time_of_day; ADR 0127). Nome 1:1
  con l'executor — il qualifier `_empty` da solo (`find_empty`) sarebbe
  ambiguo perche' «empty» non e' fra i 17 OBJECTS §2.2. `read`/`create`/
  `delete` invece mantengono l'oggetto implicito (calendar gestisce solo
  events) coerentemente con `messaging/email_metnos.py` e `files/local.py`.

Contratto comune di ritorno: dict con `ok: bool` + campi specifici del
verbo. Read/find_events_empty (produttori §2.6) ritornano `entries: list`.
Create/delete (trasformativi §2.6) ritornano `results: list`. Errori
con `error_class` esplicito (§2.8 no silent failure).
"""


def default_event_client() -> str:
    """Client events di default: `google_workspace` se le creds OAuth sono
    presenti, altrimenti `local`. Detect deterministico §7.9 (filesystem check).
    SoT condivisa da read/create/delete/find_events_empty (erano 4 copie
    identiche di `_default_client`, fattorizzate 23/6)."""
    # The same check the server-side resolver makes (`backend_resolver`): one
    # source of truth, and no broad `except` that hides a missing name.
    from backends._google_auth_common import has_creds

    try:
        return "google_workspace" if has_creds() else "local"
    except OSError:
        return "local"


def _fail(error: str, error_class: str = "invalid_args") -> dict:
    """Esito di errore con shape trasformativa §2.6 (results vuoti)."""
    return {"ok": False, "error": error, "error_class": error_class,
            "results": [], "used": 0, "n_deleted": 0}


def _delete_by_window(read, delete, client: str, args: dict) -> dict:
    """Selezione interna §2.1: finestra -> eventi -> cancellazione.

    Riuso §7.2 (niente parsing/filtri reinventati):
    - la spec e' validata col canonico `time_window_parser.parse_time_window`
      (lo stesso di read_events/find_events_empty);
    - la risoluzione finestra -> eventi delega a `backend.read`, cioe' lo
      stesso filtro per-finestra che usa read_events (local: overlap su
      ICS; google: --start/--end API).
    """
    from messages import get as _msg
    from time_window_parser import parse_time_window

    spec = str(args.get("time_window") or "").strip()
    try:
        parse_time_window(spec)  # fail-fast: spec invalida = zero side-effect
    except ValueError:
        return _fail(_msg("ERR_TIME_WINDOW_INVALID", label=spec))

    # Cap superiore esplicito §2.1 (0 = nessun limite).
    raw_cap = args.get("max_total")
    try:
        max_total = int(raw_cap) if raw_cap is not None else 0
    except (TypeError, ValueError):
        return _fail(_msg("ERR_ARG_NOT_INT", arg="max_total"))
    if max_total < 0:
        return _fail(_msg("ERR_ARG_INVALID", arg="max_total",
                          reason="must be >= 0 (0 = no limit)"))

    # calendar_id CONCRETO (default primary) per coerenza read<->delete:
    # mai risolvere la finestra su "all" e poi cancellare su primary.
    read_args = {
        "time_window": spec,
        "calendar_id": args.get("calendar_id") or "primary",
        "client": client,
        "top_k": 0,           # backend local: nessun cap
        "max_results": 250,   # backend google: pagina massima API
    }
    rr = read(read_args)
    if not isinstance(rr, dict):
        rr = {}
    if rr.get("decision") == "needs_inputs":
        return rr  # setup OAuth: propaga as-is (il runtime sa gestirlo)
    if not rr.get("ok"):
        return _fail(rr.get("error") or _msg("ERR_GENERIC"),
                     rr.get("error_class") or "op_failed")

    found = [e for e in (rr.get("entries") or []) if isinstance(e, dict)]
    selected = found[:max_total] if max_total > 0 else found

    if not selected:
        # §2.8: finestra senza eventi = no-op ONESTO (ok, results vuoti),
        # non un errore finto.
        return {"ok": True, "results": [], "n_deleted": 0, "used": 0,
                "n_matched": 0, "time_window": spec,
                "calendar_source": rr.get("calendar_source")}

    sub = {k: v for k, v in args.items()
           if k not in ("time_window", "max_total")}
    sub["entries"] = selected  # backend.delete estrae uid|id da ogni entry
    out = delete(sub)
    if isinstance(out, dict):
        out.setdefault("time_window", spec)
        out.setdefault("n_matched", len(found))
        out.setdefault("used", len(selected))
        if len(found) > len(selected):
            # §2.7/§2.11 truncation visibility; intentional = cap richiesto
            # esplicitamente via max_total (niente proposta di allargamento).
            out["truncated"] = True
            out["truncated_what"] = _msg("MSG_OBJECT_EVENTS")
            out["available_total"] = len(found)
            out["cap_field"] = "max_total"
            out["cap_value"] = max_total
            out["truncated_intentional"] = True
    return out



def delete_selected(args, client, read, delete):
    from messages import get as _msg

    if args.get("time_window"):
        if args.get("event_ids") or args.get("event_id") or args.get("entries"):
            return _fail(_msg(
                "ERR_ARG_INVALID", arg="time_window",
                reason="mutually exclusive with event_ids/event_id/entries"))
        return _delete_by_window(read, delete, client, args)
    return delete(args)
