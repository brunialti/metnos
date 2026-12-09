#!/usr/bin/env python3
"""Add the texts for arguments refused by the closed file move."""
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TRANSLATIONS = {
    "MSG_EFFECTS_BEFORE_REFUSAL": (
        "Ho già completato i passi qui sotto. Puoi usare «annulla» per ripristinarli.\n{details}",
        "I already completed the steps below. You can use ‘undo’ to reverse them.\n{details}",
    ),
    "MSG_EFFECTS_BEFORE_REFUSAL_PATH": (
        "Elementi modificati o creati in «{path}».",
        "Items changed or created at ‘{path}’.",
    ),
    "MSG_EFFECTS_BEFORE_REFUSAL_COUNT": (
        "Elementi modificati o creati da un passo precedente ({count}).",
        "Items changed or created by an earlier step ({count}).",
    ),
    "MSG_FS_MOVE_WITHOUT_OVERWRITE": (
        "Qui posso spostare i file solo senza sostituire quelli esistenti.",
        "I can move files here only without replacing existing files.",
    ),
    "MSG_FS_MOVE_FILES_ONLY": (
        "Qui posso spostare i file. Lo spostamento delle cartelle non è disponibile.",
        "I can move files here. Moving folders is unavailable.",
    ),
    "MSG_FS_MOVE_PARENTS_BOOLEAN": (
        "Prima di spostare i file serve un sì o un no per la creazione delle cartelle di destinazione.",
        "I need a yes or no value for creating the destination folders before I can move the files.",
    ),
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
