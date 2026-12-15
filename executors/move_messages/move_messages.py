#!/usr/bin/env python3
"""move_messages — dispatcher canonical (24/5/2026).

Tool UNICO per spostare 1+ messaggi fra cartelle (mail folders, Gmail
labels). Dispatcher sottile che instrada al backend (channel, client).

Architettura coerente con send_messages/read_messages:
- (email, metnos)           -> email_metnos.move (UID MOVE atomico quando
                               disponibile; fallback mirato solo se sicuro)
- (email, google_workspace) -> gmail_google_workspace.modify (labels)
- (telegram, *)             -> non supportato (chat senza folder)

CLAUDE.md §5: "Cancellazione = `move_messages(dst_folder='Trash')`".
Reversibile §2.3: swap_src_dst (folder ↔ folder).

Contratto:
    stdin: JSON {
        message_ids? | message_id?,        # gmail (id stringa) o uids IMAP
        uids?: list[str],                  # IMAP only (alias message_ids)
        dst_folder: str,                   # 'Trash'/'Junk'/'Posta indesiderata'/user-label
        src_folder?: str,                  # IMAP only, default 'INBOX'
        account?: str,                     # IMAP backend
        via_channel?: 'email' (default),
        client?: 'metnos' (default) | 'google_workspace'
    }
    stdout: JSON {ok, ok_count, fail_count, results, failed}
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, os.environ.get("METNOS_RUNTIME") or next(
    str(p / "runtime") for p in Path(__file__).resolve().parents
    if (p / "runtime" / "config.py").is_file()))
from messages import get as _msg  # noqa: E402
from executor_helpers import normalize_vector_result, run_stdio  # noqa: E402
from backends.messages import email_metnos  # noqa: E402
from backends.messages import gmail_google_workspace  # noqa: E402
from request_action_contract import FOLDER_CHECK  # noqa: E402

_VIA_CHANNEL_ALIAS = {"mail": "email"}

# Dispatch table (channel, client) → (module, method_name).
# Gmail "move" → modify labels; email IMAP → spostamento mirato sicuro.
_HANDLERS = {
    ("email", "metnos"):           (email_metnos, "move"),
    ("email", "google_workspace"): (gmail_google_workspace, "modify"),
}

_DEFAULT_CLIENT = "metnos"


def invoke(args):
    args = dict(args or {})
    folder_check = args.pop(FOLDER_CHECK, None)
    via_raw = args.get("via_channel") or "email"
    via_channel = _VIA_CHANNEL_ALIAS.get(via_raw, via_raw)
    client = args.get("client") or _DEFAULT_CLIENT
    entry = _HANDLERS.get((via_channel, client))
    if entry is None:
        return {"ok": False,
                "error": _msg("ERR_NOT_APPLICABLE", what=f"{via_channel}/{client}")}
    backend, method = entry
    # The public schema accepts one id or a vector. Normalize once before the
    # backend split so both IMAP and Gmail receive the same canonical vector.
    if not args.get("message_ids") and args.get("message_id") is not None:
        args["message_ids"] = [str(args["message_id"])]
    # Preserve Gmail message_ids; IMAP consumes the same values as UIDs.
    if client == "metnos" and args.get("message_ids") and "uids" not in args:
        args["uids"] = list(args["message_ids"])
    handler = getattr(backend, method)
    if folder_check is None:
        result = handler(args)
    else:
        result = handler(args, folder_check=folder_check)
        if folder_check is True or result.get("error_class") == "unresolved_request_action":
            return result
    return normalize_vector_result(result, entry_key="results")


def main():
    run_stdio(invoke)


if __name__ == "__main__":
    main()
