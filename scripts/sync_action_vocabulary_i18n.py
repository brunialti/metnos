#!/usr/bin/env python3
"""Sincronizza i confini action e object nel seed i18n distribuito.

I confini delle azioni hanno come sorgente il seme SQLite distribuito.
Questo script li verifica nel seme o li copia in un altro database con --db.
Le definizioni degli oggetti si aggiornano qui. Lo storico degli hash conserva
le revisioni note agli upgrade.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))
SEED_DB = ROOT / "install" / "data" / "i18n_seed.sqlite"

import i18n  # noqa: E402
from vocab import (  # noqa: E402
    ACTIONS,
    ACTION_BOUNDARY_KEY_PREFIX,
    action_boundary_key,
)


OBJECT_DEFINITIONS = {
    "credentials": {
        "it": "Account configurati, comprese caselle di posta e mailbox. Elencare quali account o caselle esistono riguarda credentials; il tipo di account e' un filtro. Nessun messaggio viene letto.",
        "en": "Configured accounts, including email accounts and mailboxes. Listing which accounts or mailboxes exist concerns credentials; the account kind is a filter. No messages are read.",
    },
    "messages": {
        "it": "Messaggi dentro una casella: leggerli, contarli, cercarli o spostarli. Leggere una casella significa leggerne i messaggi: verbo read, oggetto messages. La casella nominata come luogo e' l'argomento account, non l'oggetto. Elencare le caselle configurate riguarda credentials.",
        "en": "Messages inside a mailbox: reading, counting, searching or moving them. Reading a mailbox means reading its messages: verb read, object messages. A mailbox named as their location is the account argument, not the object. Listing configured mailboxes concerns credentials.",
    },
    "persons": {
        "it": "Identita' e profilo delle persone, compreso chi sono io. L'elenco degli account configurati riguarda credentials, non il profilo.",
        "en": "People's identity and profile, including who I am. The list of configured accounts concerns credentials, not the profile.",
    },
}


def _action_translations(keys: set[str]) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    with closing(sqlite3.connect(SEED_DB.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        rows = conn.execute(
            "SELECT key, lang, text, source_lang FROM i18n "
            "WHERE key LIKE ? AND needs_translation=0 AND trim(text)<>''",
            (f"{ACTION_BOUNDARY_KEY_PREFIX}%_BOUNDARY",),
        ).fetchall()
    translations: dict[str, dict[str, str]] = {key: {} for key in keys}
    source_languages: dict[str, str] = {}
    for key, lang, text, source_lang in rows:
        if key in keys:
            translations[key][lang] = text
            if source_lang is None:
                source_languages[key] = lang
    languages = {lang for entries in translations.values() for lang in entries}
    for key in sorted(keys):
        if key not in source_languages or translations[key].keys() != languages:
            raise RuntimeError(f"incomplete action boundary in {SEED_DB}: {key}")
    return translations, source_languages


def sync(path: Path) -> tuple[int, int]:
    path = path.resolve()
    keys = [action_boundary_key(action) for action in ACTIONS]
    expected = set(keys)
    action_translations, source_languages = _action_translations(expected)
    i18n.DB_PATH = path
    i18n._SEED_DB_PATH = path
    i18n._conn = None
    conn = i18n._open()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS i18n_seed_history ("
        "key TEXT NOT NULL, lang TEXT NOT NULL, version_hash TEXT NOT NULL, "
        "PRIMARY KEY (key, lang, version_hash))"
    )
    existing = {
        row[0] for row in conn.execute(
            "SELECT DISTINCT key FROM i18n WHERE key LIKE ?",
            (f"{ACTION_BOUNDARY_KEY_PREFIX}%_BOUNDARY",),
        )
    }
    stale = sorted(existing - expected)
    if stale:
        placeholders = ",".join("?" for _ in stale)
        conn.execute(f"DELETE FROM i18n WHERE key IN ({placeholders})", stale)
        conn.execute(
            f"DELETE FROM i18n_seed_history WHERE key IN ({placeholders})",
            stale,
        )

    written = 0
    if path != SEED_DB:
        for key in keys:
            for lang, old_text in conn.execute(
                "SELECT lang, text FROM i18n WHERE key=? AND text IS NOT NULL",
                (key,),
            ).fetchall():
                conn.execute(
                    "INSERT OR IGNORE INTO i18n_seed_history"
                    "(key,lang,version_hash) VALUES (?,?,?)",
                    (key, lang, i18n._sha256_full(old_text)),
                )
            translations = action_translations[key]
            i18n.set_catalog_translations(key, translations, source_lang=source_languages[key])
            written += len(translations)
    for obj, translations in OBJECT_DEFINITIONS.items():
        i18n.set_catalog_translations(
            f"VOCAB_OBJECT_{obj.upper()}_BOUNDARY", translations,
            source_lang=next(iter(translations)),
        )
        written += len(translations)
    conn.commit()
    i18n._checkpoint(conn)
    return written, len(stale)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--db", type=Path,
        default=SEED_DB,
    )
    args = parser.parse_args()
    written, removed = sync(args.db.resolve())
    print(f"vocabulary boundary rows synchronized={written}; stale action keys removed={removed}")


if __name__ == "__main__":
    main()
