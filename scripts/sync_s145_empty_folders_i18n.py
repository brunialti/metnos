#!/usr/bin/env python3
"""Update the catalog with S-145's folder removal receipts."""
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TRANSLATIONS = {
    "ERR_EMPTY_FOLDER_CHECK_UNAVAILABLE": (
        "Su Google Drive non posso garantire che una cartella sia vuota al momento di eliminarla. "
        "Non ho eliminato cartelle.",
        "On Google Drive I can't guarantee that a folder is empty at the time of removal. "
        "I didn't remove any folders."),
    "MSG_EMPTY_FOLDERS_REMOVED": (
        "Ho eliminato {n} cartelle.", "I removed {n} folders."),
    "MSG_EMPTY_FOLDERS_REMOVED_ONE": (
        "Ho eliminato 1 cartella.", "I removed 1 folder."),
    "MSG_EMPTY_FOLDERS_KEPT": (
        "Ho lasciato {n} cartelle perché non erano vuote.",
        "I kept {n} folders because they weren't empty."),
    "MSG_EMPTY_FOLDERS_KEPT_ONE": (
        "Ho lasciato 1 cartella perché non era vuota.",
        "I kept 1 folder because it wasn't empty."),
    "MSG_EMPTY_FOLDERS_UNEXPANDED": (
        "I percorsi con caratteri jolly sono rimasti senza effetto ({n}).",
        "Paths with wildcards had no effect ({n})."),
    "MSG_LRE_FOLDER_REMOVAL_NOT_DONE": (
        "Il passo per {action} le cartelle non è stato eseguito. Puoi chiederlo di nuovo.",
        "I didn't carry out the step to {action} the folders. You can ask again."),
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
