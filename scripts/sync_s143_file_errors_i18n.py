#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Update the catalog with S-143's file and device messages."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TRANSLATIONS = {
    "ERR_DEVICE_OUTPUT_UNREADABLE": (
        "Su «{device}» non è riuscita l’operazione «{action}».",
        "The action “{action}” failed on “{device}”."),
    "ERR_FILE_PATH_NOT_GROUNDED": (
        "Indica la cartella o il percorso da usare per questa operazione.",
        "Specify the folder or path to use for this action."),
    "ERR_FILE_PATH_ON_SERVER": (
        "Questa cartella si trova sul server.",
        "This folder is on the server."),
    "ERR_FILE_FOLDER_REFERENCE_NOT_FOUND": (
        "Non ho trovato la cartella da leggere.",
        "I couldn't find the folder to read."),
    "ERR_REQUIRED_REFERENCE_UNRESOLVED": (
        "Manca un dato da un passaggio precedente. Non ho potuto completare la richiesta.",
        "A required value from an earlier step is missing. I couldn't complete the request."),
    "MSG_LATE_RESULT_DONE_WITHOUT_UNDO": (
        "📬 Aggiornamento: l'operazione «{tool}» su {device}, data per incerta per timeout, "
        "si è COMPLETATA ({n} elementi).",
        "📬 Update: the «{tool}» operation on {device}, reported as uncertain due to timeout, "
        "has COMPLETED ({n} items)."),
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / "install/data/i18n_seed.sqlite")
    parser.add_argument("--key", choices=TRANSLATIONS, action="append")
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT / "runtime"))
    import i18n

    i18n.DB_PATH = args.db
    i18n._SEED_DB_PATH = args.db
    conn = i18n._open()
    for key in sorted(args.key or TRANSLATIONS):
        it, en = TRANSLATIONS[key]
        i18n.set_catalog_translations(key, {"it": it, "en": en}, source_lang="it")
    conn.commit()
    i18n._checkpoint(conn)
    conn.close()


if __name__ == "__main__":
    main()
