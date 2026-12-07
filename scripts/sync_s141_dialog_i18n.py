#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Update the catalog with S-141's closed-question and unrecorded-answer messages."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

TRANSLATIONS = {
    "MSG_DIALOG_QUESTION_CLOSED": (
        "La domanda non è più aperta.", "This question is no longer open."),
    "MSG_DIALOG_ANSWER_NOT_RECORDED": (
        "Non ho registrato la risposta.", "Your answer wasn't recorded."),
    "MSG_DIALOG_ANSWER_RECORDING_UNCERTAIN": (
        "Non posso ancora verificare se la risposta è stata registrata.",
        "I can't yet verify whether your answer was recorded."),
    "MSG_DIALOG_ASK_AGAIN": ("Rifai la domanda", "Ask again"),
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / "install/data/i18n_seed.sqlite")
    args = parser.parse_args()

    sys.path.insert(0, str(ROOT / "runtime"))
    import i18n

    i18n.DB_PATH = args.db
    i18n._SEED_DB_PATH = args.db
    conn = i18n._open()
    for key, (it, en) in sorted(TRANSLATIONS.items()):
        i18n.set_catalog_translations(key, {"it": it, "en": en}, source_lang="it")
    conn.commit()
    i18n._checkpoint(conn)
    conn.close()


if __name__ == "__main__":
    main()
