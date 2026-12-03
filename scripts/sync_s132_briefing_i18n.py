#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""S-132: visible limits and read failures in the answer."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

TRANSLATIONS = {
    "MSG_ANSWER_OMITTED_ITEMS": (
        "Voci omesse dall'anteprima: {count}.",
        "Items omitted from the preview: {count}."),
    "MSG_ANSWER_GENERATION_OMITTED_ITEMS": (
        "Voci incomplete omesse: {count}.",
        "Incomplete items omitted: {count}."),
    "MSG_ANSWER_GENERATION_CUT": (
        "La risposta si è fermata al limite di lunghezza.",
        "The answer stopped at the length limit."),
    "MSG_DESCRIBE_BRIEFING_SOURCE": ("fonte", "source"),
    "MSG_DESCRIBE_BRIEFING_EMPTY": ("{count} senza testo leggibile", "{count} without readable text"),
    "MSG_DESCRIBE_BRIEFING_UNRELATED": ("{count} fuori tema", "{count} unrelated to the request"),
    "MSG_DESCRIBE_BRIEFING_EXCLUDED": ("Fonti escluse: {reasons}.", "Sources excluded: {reasons}."),
    "MSG_DESCRIBE_BRIEFING_EMPTY_SUMMARY": (
        "Non ho trovato notizie da riportare.", "I found no news to report."),
    "MSG_READ_FAILURE": (
        "Lettura non riuscita per {count} {unit}: {cause}.",
        "Could not read {count} {unit}: {cause}."),
    "MSG_READ_FAILURE_TOTAL": (
        "Lettura non riuscita per {count} {unit} su {total}: {cause}.",
        "{count} {unit} could not be read (out of {total}): {cause}."),
    "MSG_READ_FAILURE_DETAIL": ("{count}: {cause}", "{count}: {cause}"),
    "MSG_READ_FAILURE_UNIT_PAGE_ONE": ("pagina", "page"),
    "MSG_READ_FAILURE_UNIT_PAGE_MANY": ("pagine", "pages"),
    "MSG_READ_FAILURE_UNIT_FILE_ONE": ("file", "file"),
    "MSG_READ_FAILURE_UNIT_FILE_MANY": ("file", "files"),
    "MSG_READ_FAILURE_UNIT_MESSAGE_ONE": ("messaggio", "message"),
    "MSG_READ_FAILURE_UNIT_MESSAGE_MANY": ("messaggi", "messages"),
    "MSG_READ_FAILURE_UNIT_ACCOUNT_ONE": ("account di posta", "mail account"),
    "MSG_READ_FAILURE_UNIT_ACCOUNT_MANY": ("account di posta", "mail accounts"),
    "MSG_READ_FAILURE_UNIT_ITEM_ONE": ("voce", "item"),
    "MSG_READ_FAILURE_UNIT_ITEM_MANY": ("voci", "items"),
    "MSG_READ_FAILURE_CAUSE_SITE_REFUSED": (
        "il sito ha rifiutato l'accesso", "the site denied access"),
    "MSG_READ_FAILURE_CAUSE_MAIL_REFUSED": (
        "il servizio di posta ha rifiutato l'accesso", "the mail service denied access"),
    "MSG_READ_FAILURE_CAUSE_PERMISSION": (
        "manca il permesso di lettura", "read permission is missing"),
    "MSG_READ_FAILURE_CAUSE_MISSING": (
        "la risorsa non è stata trovata", "the resource was not found"),
    "MSG_READ_FAILURE_CAUSE_FOLDER": (
        "la cartella di posta non è stata trovata", "the mail folder was not found"),
    "MSG_READ_FAILURE_CAUSE_TIMEOUT": (
        "è scaduto il tempo di attesa", "the request timed out"),
    "MSG_READ_FAILURE_CAUSE_CONNECTION": (
        "il servizio non era raggiungibile", "the service could not be reached"),
    "MSG_READ_FAILURE_CAUSE_MAIL_COMMAND": (
        "il server di posta non ha completato la lettura", "the mail server could not complete the read"),
    "MSG_READ_FAILURE_CAUSE_FORMAT": (
        "il contenuto non era leggibile in quel formato", "the content could not be read in that format"),
    "MSG_READ_FAILURE_CAUSE_SITE_RATE": (
        "il sito ha limitato le richieste", "the site rate limited the requests"),
    "MSG_READ_FAILURE_CAUSE_UNKNOWN": (
        "la causa non è stata indicata", "no reason was reported"),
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
    print(f"S-132: {2 * len(TRANSLATIONS)} translations in seed {args.db}")


if __name__ == "__main__":
    main()
