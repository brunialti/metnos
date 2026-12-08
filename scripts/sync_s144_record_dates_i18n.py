#!/usr/bin/env python3
"""Update the catalog with S-144's date roles and typed choice."""
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TRANSLATIONS = {
    "MSG_RECORD_DATE_CREATED": ("data di creazione", "creation date"),
    "MSG_RECORD_DATE_MODIFIED": ("data di modifica", "modification date"),
    "MSG_RECORD_DATE_OTHER": ("data riportata nelle righe", "date recorded in the rows"),
    "MSG_RECORD_DATE_USED": ("Data usata: {used}.", "Date used: {used}."),
    "MSG_RECORD_DATE_FALLBACK": (
        "La {wanted} non è disponibile per queste righe. Ho usato la {used}.",
        "The {wanted} is unavailable for these rows. I used the {used}."),
    "MSG_RECORD_DATE_UNAVAILABLE": (
        "La {wanted} non è disponibile per queste righe. Non c'è un'altra data da usare.",
        "The {wanted} is unavailable for these rows. There is no other date to use."),
    "MSG_RECORD_DATE_CHOICE_TITLE": ("Data da usare", "Date to use"),
    "MSG_RECORD_DATE_CHOICE_PROMPT": (
        "La {wanted} non è disponibile per queste righe. Vuoi usare la {used} per proseguire?",
        "The {wanted} is unavailable for these rows. Use the {used} to continue?"),
    "MSG_RECORD_DATE_CHOICE_YES": ("Usa la {used}", "Use the {used}"),
    "MSG_RECORD_DATE_CHOICE_NO": ("Lascia il passo da fare", "Leave the step undone"),
    "MSG_RECORD_DATE_DECLINED": (
        "Ho lasciato da fare il passo che usa la data e i passi successivi.",
        "I left the step that uses the date and the later steps undone."),
}


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT / "runtime"))
    import i18n

    i18n.DB_PATH = i18n._SEED_DB_PATH = ROOT / "install/data/i18n_seed.sqlite"
    conn = i18n._open()
    for key, (it, en) in TRANSLATIONS.items():
        i18n.set_catalog_translations(key, {"it": it, "en": en}, source_lang="it")
    conn.commit()
    i18n._checkpoint(conn)
    conn.close()
