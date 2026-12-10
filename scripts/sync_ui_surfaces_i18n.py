#!/usr/bin/env python3
"""Scrive nel seme i testi delle superfici a partire da coppie IT/EN in JSON su stdin."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
LANGUAGES = {"it", "en"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="copia del seme da aggiornare")
    path = parser.parse_args().db.resolve()
    if not path.is_file():
        parser.error(f"copia del seme non trovata: {path}")

    sys.path.insert(0, str(ROOT / "runtime"))
    import i18n
    from ui_surfaces import localization_keys

    catalog = json.load(sys.stdin)
    if not isinstance(catalog, dict) or not catalog:
        parser.error("atteso un oggetto JSON indicizzato per chiave")
    unknown = catalog.keys() - set(localization_keys())
    if unknown:
        parser.error(f"chiavi assenti dal registro: {', '.join(sorted(unknown))}")
    for key, translations in catalog.items():
        if (
            not isinstance(translations, dict)
            or translations.keys() != LANGUAGES
            or not all(isinstance(text, str) and text.strip() for text in translations.values())
        ):
            parser.error(f"{key}: servono entrambi i testi IT e EN")

    i18n.DB_PATH = path
    i18n._SEED_DB_PATH = path
    with closing(i18n._open()) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS i18n_seed_history ("
            "key TEXT NOT NULL, lang TEXT NOT NULL, version_hash TEXT NOT NULL, "
            "PRIMARY KEY (key, lang, version_hash))"
        )
        for key, translations in sorted(catalog.items()):
            previous = conn.execute(
                "SELECT lang,text FROM i18n WHERE key=? AND text IS NOT NULL", (key,),
            ).fetchall()
            conn.executemany(
                "INSERT OR IGNORE INTO i18n_seed_history (key,lang,version_hash) VALUES (?,?,?)",
                (
                    (key, lang, i18n._sha256_full(text))
                    for lang, text in previous if translations.get(lang) != text
                ),
            )
            i18n.set_catalog_translations(key, translations, source_lang="it")
        i18n._checkpoint(conn)

    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
        for key, translations in catalog.items():
            ready = dict(conn.execute(
                "SELECT lang,CAST(text AS BLOB) FROM i18n "
                "WHERE key=? AND lang IN ('it','en') AND needs_translation=0", (key,),
            ))
            if ready != {lang: text.encode("utf-8") for lang, text in translations.items()}:
                raise RuntimeError(f"rilettura del seme diversa per {key}")
    print(f"Superfici: verificate {len(catalog) * len(LANGUAGES)} righe in {path}")


if __name__ == "__main__":
    main()
