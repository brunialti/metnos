#!/usr/bin/env python3
"""find_files — dispatcher canonical (sequel di read_messages, 13/5/2026).

Tool UNICO per cercare file per pattern. Dispatcher sottile che instrada
al backend giusto in base a `client` (default `local`).

Architettura (refactor 13/5/2026, Q1 canonical+args):
- Dispatcher sottile: instrada al backend giusto in base a `client`.
  Default `local` (filesystem locale).
- Backend builtin in `runtime/backends/files/<provider>.py`.
- NIENTE registry magico (§7.2 + §7.9).

Contratto:
    stdin: JSON {base_path, pattern? | patterns?, recursive?, max_results?,
                 max_depth?, include_dirs?, case_sensitive?,
                 client?: 'local' (default)}
    stdout: JSON {ok, entries, matches, metadata, truncated?, ...}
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
from backends import load as _load_backend  # noqa: E402
from backends.files import local  # noqa: E402


_HANDLERS = {
    "local": local,
}


def _backend(client: str):
    """Modulo del provider richiesto, o None se qui non e' disponibile.

    Il valore di `client` lo possiede il runtime (`backend_resolver`), non
    l'LLM e non l'executor. I provider non predefiniti sono caricati per
    nome: aggiungerne uno e' un modulo sotto `backends/files/`, mai un ramo
    qui. None risale come ERR_NOT_APPLICABLE (§2.8).
    """
    backend = _HANDLERS.get(client)
    if backend is None:
        backend = _load_backend("files", client)
        if backend is not None:
            _HANDLERS[client] = backend
    return backend


def invoke(args):
    client = args.get("client") or "local"
    backend = _backend(client)
    if backend is None:
        return {"ok": False,
                "error": _msg("ERR_NOT_APPLICABLE", what=f"client '{client}'")}
    result = backend.find(args)
    for entry in result.get("entries", []):
        if isinstance(entry, dict):
            name = entry.get("name") or entry.get("path") or ""
            entry["extension"] = (Path(name).suffix[1:].lower()
                                  if entry.get("type", entry.get("kind")) not in ("dir", "symlink")
                                  else "")
    return result


def main():
    run_stdio(invoke)


if __name__ == "__main__":
    main()
