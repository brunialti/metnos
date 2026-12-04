#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Update the catalog with S-134's explanations for excluded dates."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

TRANSLATIONS = {
    "MSG_OBSERVED_DATES_UNREADABLE": (
        "Ho escluso le voci con date illeggibili ({count}, es. {example}).",
        "I left out items with unreadable dates ({count}, e.g. {example})."),
    "MSG_OBSERVED_DATES_FUTURE": (
        "Ho escluso le voci con date nel futuro, probabilmente errate ({count}, es. {example}).",
        "I left out items with likely incorrect dates in the future ({count}, e.g. {example})."),
    "MSG_OBSERVED_DATES_EXCLUDED": (
        "Ho escluso le voci con date nel futuro o illeggibili ({count}, es. {example}).",
        "I left out items with dates in the future or unreadable dates ({count}, e.g. {example})."),
    "MSG_OBSERVED_DATES_INVALID_EXAMPLE": ("formato data non valido", "invalid date format"),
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
    print(f"S-134: {2 * len(TRANSLATIONS)} translations in seed {args.db}")


if __name__ == "__main__":
    main()
