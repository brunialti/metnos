#!/usr/bin/env python3
"""delete_events — dispatcher canonical (sequel di create_events, 13/5/2026).

Tool UNICO per eliminare eventi dal calendario. Dispatcher sottile che
instrada al backend giusto in base a `client` (default `local`).

Architettura (refactor 13/5/2026, Q1 canonical+args):
- Dispatcher sottile: instrada al backend giusto in base a `client`.
- Backend builtin in `runtime/backends/calendar/<provider>.py`.
- NIENTE registry magico, NIENTE @register decorator: dispatch table
  `_HANDLERS` cablato esplicitamente (§7.2 + §7.9).

§2.3 revertible via module.reverse(): LOCAL ICS re-inserisce i blocchi
VEVENT catturati dal delete; GOOGLE non e' ricreabile dal solo payload
del delete (undo onesto: non-ribaltabile §2.8). I results elencano
sempre gli `id`/`uid` cancellati.

Vettoriale §2.1: accetta `event_ids: list[str]`, `event_id: str`
(singolare, normalizzato a list len-1), oppure `entries: list[{id, ...}]`
(da from_step di un produttore tipo read_events).

Selezione interna per finestra (9/6/2026, §2.1): `time_window: str`
(es. "yesterday", "last-7d") risolve INTERNAMENTE finestra -> eventi ->
cancellazione, senza obbligare il piano read_events -> delete_events a
2 step. Parsing della spec = `time_window_parser` canonico (lo stesso
di read_events/find_events_empty, §7.2); risoluzione finestra -> eventi
delegata a `backend.read` (stesso filtro di read_events). `time_window`
e id espliciti sono MUTUAMENTE ESCLUSIVI: su un'azione distruttiva due
selezioni concorrenti = ambiguita' -> errore chiaro, mai guess (§2.8).
Cap superiore esplicito `max_total` (0 = nessun limite, §2.1).

Contratto:
    stdin: JSON {event_ids?|event_id?|entries?|time_window?, max_total?,
                 calendar_id?, client?: 'local' (default)}
    stdout: JSON {ok, results, n_deleted, used, n_matched?, time_window?,
                  partial?, failures?, truncated?, error?, error_class?}
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, os.environ.get("METNOS_RUNTIME") or next(
    str(p / "runtime") for p in Path(__file__).resolve().parents
    if (p / "runtime" / "config.py").is_file()))
from messages import get as _msg  # noqa: E402
from executor_helpers import run_stdio  # noqa: E402
from backends.events import local_ics, google_workspace  # noqa: E402

_HANDLERS = {
    "local": local_ics,
    "google_workspace": google_workspace,
}


from backends.events import _fail, default_event_client, delete_selected


def invoke(args):
    if not isinstance(args, dict):
        return _fail(_msg("ERR_ARGS_NOT_OBJECT"))
    client = args.get("client") or default_event_client()
    backend = _HANDLERS.get(client)
    if backend is None:
        return _fail(_msg("ERR_NOT_APPLICABLE", what=f"client '{client}'"))
    return delete_selected(args, client, backend.read, backend.delete)


def reverse(plan, results):
    """Undo §2.3 (module.reverse): ricrea gli eventi cancellati.

    LOCAL ICS: re-inserisce i blocchi VEVENT catturati dal delete (restore
    verbatim, stesso uid). GOOGLE: l'evento esterno non e' ricreabile dal solo
    payload del delete → onesti, quei record contano come non-ribaltabili
    (§2.8). Dispatch sul campo `vevent` presente nei result locali.
    """
    res = results or {}
    rows = res.get("results") or []
    vevents = [r.get("vevent") for r in rows
               if isinstance(r, dict) and r.get("ok") and r.get("vevent")]
    not_reversible = [r.get("uid") for r in rows
                      if isinstance(r, dict) and r.get("ok") and not r.get("vevent")]
    failed = [{"uid": u, "error": _msg("ERR_UNDO_EXTERNAL_EVENT")}
              for u in not_reversible]
    out, restored = [], 0
    if vevents:
        rr = local_ics.restore({"vevents": vevents})
        out = rr.get("results") or []
        restored = int(rr.get("n_restored") or 0)
        if not rr.get("ok"):
            failed.append({"error": rr.get("error") or _msg("ERR_GENERIC"),
                           "error_class": rr.get("error_class")})
    return {"ok": len(failed) == 0, "ok_count": restored,
            "fail_count": len(failed), "results": out, "failed": failed}


def main():
    run_stdio(invoke, error_extra={"error_class": "invalid_args", "results": [], "used": 0, "n_deleted": 0})


if __name__ == "__main__":
    main()
