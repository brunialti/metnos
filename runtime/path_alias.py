# SPDX-License-Identifier: MIT
"""path_alias.py — Resolution alias bilingue IT↔EN per path utente.

Modulo riusabile: usato da `backends/files/local.py` (find, find_dirs,
write, move, create_dirs, delete_*) e da executor standalone come
`list_dirs.py`. ADR D.1 (alias bilingue) + D.3 (sicurezza mutating).

API pubblica:
    resolve_path_with_alias(base_path) -> (Path, note | None)
        Per LETTURA: auto-resolve scegliendo il candidato piu' grande
        se ce ne sono multipli.

    list_alias_candidates(name) -> list[dict]
        Lista TUTTI i candidati esistenti per un name, no auto-pick.

    check_mutating_path_ambiguity(input_path, target_must_exist) -> dict | None
        Per MUTATING: ritorna error ERR_AMBIGUOUS_PATH se >0 candidati,
        None se path OK o nessun candidato.

    home_dir_suggestions(missing_name, limit) -> list[str]
        Cartelle home esistenti per arricchire ERR_PATH_NOT_FOUND.

    candidate_roots() -> list[Path]
        Root da scansionare: HOME + NAS mount + /mnt + /media.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional

# Path assoluto CROSS-PLATFORM: Unix "/…", Windows "C:\…"/"C:/…", UNC "\\srv\…".
# `os.path.isabs` usa le regole dell'OS NATIVO dove gira l'executor (sul device
# Windows riconosce "C:\…"); i pattern espliciti coprono anche il caso in cui il
# modulo venga valutato sotto un os.path non nativo. §7.3 generale, §7.9 det.
_WIN_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]|^\\\\")


def _is_absolute_path(s: str) -> bool:
    return bool(s) and (s.startswith("/") or bool(_WIN_ABS_RE.match(s))
                        or os.path.isabs(s))


def _home() -> Path:
    """Home robusta: `Path.home()` solleva RuntimeError nel sandbox del device
    (env HOME/USERPROFILE strippato). Fallback ONESTO (§2.8) agli env nativi poi
    al drive di sistema, per non far crashare la risoluzione di un path assoluto."""
    try:
        return Path.home()
    except (RuntimeError, KeyError):
        for var in ("HOME", "USERPROFILE"):
            v = os.environ.get(var)
            if v and v.strip():
                return Path(v)
        updrive = (os.environ.get("HOMEDRIVE", "")
                   + os.environ.get("HOMEPATH", "")).strip()
        if updrive:
            return Path(updrive)
        drive = os.environ.get("SystemDrive") or ""
        return Path(drive + os.sep) if drive else Path(os.sep)


def _user_dir_aliases() -> dict[str, list[str]] | None:
    """Lessico nativo revisionato; ``None`` mantiene fail-closed i mutanti."""
    try:
        from detection_lexicon_seed_residual_nz import path_user_dir_aliases
        return path_user_dir_aliases()
    except Exception:  # noqa: BLE001 - indisponibilita' del gate, non crash
        return None


# Workspace utente Metnos (convention 22/5/2026): default per path relativi
# quando il planner non specifica un path esplicito. Convention utente:
# "se non specifico un path esplicitamente, /home/user/.local/share/metnos".
# Lazy (function) per supportare mocking di Path.home() nei test.
def legacy_workspace() -> Path:
    """Where relative paths went until 13/11/2026: the service's data
    directory. Still searched, after the person's folder, for the folders
    reached by name."""
    return _home() / ".local" / "share" / "metnos"


def workspace_default() -> Path:
    """The working folder of the person a tool is working for
    (`person_files`); the old place when the service did not name one."""
    chosen = (os.environ.get("METNOS_PERSON_FILES") or "").strip()
    return Path(chosen) if chosen else legacy_workspace()


def _safe_is_dir(p: Path) -> bool:
    """`p.is_dir()` che non ALZA: un accesso fs puo' fallire per permessi/IO —
    es. una root NON granted sotto AppContainer su Windows solleva
    PermissionError (WinError 5). In quel caso la dir e' inutilizzabile → False,
    mai crash (§2.8: errore onesto, non eccezione non gestita)."""
    try:
        return p.is_dir()
    except OSError:
        return False


def _safe_exists(p: Path, *, report_denied: bool = False) -> bool:
    """`p.exists()` che non ALZA (stessa ragione di `_safe_is_dir`)."""
    try:
        return p.exists()
    except PermissionError:
        if report_denied:
            raise
        return False
    except OSError:
        return False


def candidate_roots() -> list[Path]:
    """Root da cui cercare alias di user-dirs. Ordine = priorita':
    1. workspace Metnos (~/.local/share/metnos) — default utente 22/5/2026
    2. HOME (XDG canonico)
    3. NAS mount path (/tmp/nas_public/media — convention .33 ADR 0087)
    4. /mnt e /media (mount tradizionali Linux)
    Filtra root inesistenti per evitare lookup futili.
    """
    cands = [
        workspace_default(),
        legacy_workspace(),
        _home(),
        Path("/tmp/nas_public/media"),
        Path("/mnt"),
        Path("/media"),
    ]
    return list(dict.fromkeys(p for p in cands if _safe_is_dir(p)))


def normalize_input_path(input_path: str) -> Path:
    """Normalizza un input path tollerando varianti del planner.

    Regola utente 22/5/2026: se il path non e' specificato esplicitamente
    (assoluto o ~), e' relativo al workspace Metnos `~/.local/share/metnos`,
    NON al CWD del servizio metnos-http (`/opt/metnos`).

    Es. `find_files("Immagini")` resolve a `~/.local/share/metnos/Immagini`
    invece di `/opt/metnos/Immagini` (CWD). Se non esiste lì, l'alias
    resolver continua a cercare in HOME, NAS, /mnt, /media.

    Caso live (turn 8ee09ca0): planner passa `base_path="Immagini"` →
    senza questo fix risolve a CWD `/opt/metnos/Immagini` → ERR_NOT_FOUND.
    Con questo fix → workspace → alias bilingue → trova archive reale.
    """
    if not input_path:
        return Path()
    s = str(input_path).strip()
    # Assoluto CROSS-PLATFORM: Unix "/…" E Windows "C:\…"/UNC. Il bug: un path
    # Windows assoluto ("C:\Windows\…") NON inizia con "/" → veniva creduto
    # relativo e anteposto a workspace_default() (che chiama Path.home() → crash
    # nel sandbox del device). §7.3: riconoscere l'assoluto per ogni OS.
    if _is_absolute_path(s):
        # Forma ESTRANEA all'host → NIENTE resolve(): su POSIX un assoluto
        # Windows ("C:\…") è sintatticamente RELATIVO → resolve() lo FONDE col
        # CWD (`/opt/metnos/C:\Windows\…`, turn 8b675402). Torna as-is: i
        # caller (`exists()`/glob) falliscono ONESTAMENTE sul path REALE
        # dell'utente, mai su un mostro fuso. §2.4/§7.3 host-aware, simmetrico
        # (assoluto POSIX "/x" su host Windows idem).
        _is_win_form = bool(_WIN_ABS_RE.match(s))
        _host_is_win = os.name == "nt"
        if _is_win_form != _host_is_win:
            return Path(s)
        return Path(s).resolve()
    if s.startswith("~"):
        # Usa _home() (non os.path.expanduser) per mocking test + coerenza con
        # candidate_roots/workspace_default e fallback sandbox.
        rest = s[1:].lstrip("/\\")
        if not rest:
            return _home().resolve()
        return (_home() / rest).resolve()
    # Path relativo: workspace Metnos di default.
    return (workspace_default() / s).resolve()


def count_files_recursive(path: Path, cap: int = 10000) -> int:
    """Conta file ricorsivi (cap per evitare scan di TB). Per ranking match."""
    try:
        n = 0
        for entry in path.rglob("*"):
            try:
                if entry.is_file():
                    n += 1
                    if n >= cap:
                        return n
            except OSError:
                continue
        return n
    except (OSError, PermissionError):
        return 0


def resolve_path_with_alias(base_path: str, *, report_denied: bool = False) -> tuple[Path, Optional[str]]:
    """Risolve `base_path` provando alias bilingue e root multipli.

    Strategia (verbi LETTURA, auto-pick OK):
    1. Se base_path esiste cosi' com'e' → usa quello.
    2. Altrimenti, per ogni root in `candidate_roots()` e ogni alias
       bilingue, cerca match esistenti.
    3. Se 1 candidate: usa quello.
    4. Se >1 candidate: sceglie quello con piu' file (probabile "vero"
       archivio), annota nel note "trovati N candidati".

    Ritorna (resolved_path, alias_note | None).
    """
    expanded = normalize_input_path(base_path)
    if _safe_exists(expanded, report_denied=report_denied):
        return expanded, None
    alias_map = _user_dir_aliases()
    name_key = expanded.name.casefold()
    aliases = (alias_map or {}).get(name_key, [])
    if not aliases:
        return expanded, None
    candidates: list[Path] = []
    for root in candidate_roots():
        for alias in aliases:
            cand = root / alias
            try:
                if cand.is_dir():
                    candidates.append(cand)
            except (OSError, PermissionError):
                continue
    if not candidates:
        return expanded, None
    if len(candidates) == 1:
        chosen = candidates[0]
        note = (f"path '{base_path}' non esiste; risolto a '{chosen}' "
                f"(alias bilingue IT/EN per xdg user-dirs)")
        return chosen, note
    ranked = sorted(
        ((c, count_files_recursive(c)) for c in candidates),
        key=lambda kv: -kv[1],
    )
    chosen = ranked[0][0]
    others = ", ".join(f"'{p}' ({n} files)" for p, n in ranked[1:])
    note = (
        f"path '{base_path}' non esiste; trovati {len(candidates)} candidati: "
        f"scelto '{chosen}' ({ranked[0][1]} files, piu' grande). "
        f"Altri: {others}"
    )
    return chosen, note


def resolve_search_directory(base_path: str, *, expected: str = "directory") -> tuple[Path, str | None, dict | None]:
    """Resolve a named directory and report its filesystem status to the tool."""
    from executor_helpers import directory_problem, walk_failure

    try:
        base, note = resolve_path_with_alias(base_path, report_denied=True)
    except PermissionError:
        base = Path(base_path)
        return base, None, {"ok": False, **walk_failure(base, "permission_denied")}
    return base, note, directory_problem(base, expected=expected)


def list_alias_candidates(name: str) -> list[dict]:
    """Lista path esistenti per `name` via alias bilingue, ordinati per
    plausibilita' (n_files desc). Per verbi MUTATING (no auto-pick).

    Differisce da `resolve_path_with_alias`: NON sceglie, restituisce
    tutti i candidati per disambiguazione utente via `get_inputs`.
    """
    alias_map = _user_dir_aliases()
    name_key = name.casefold()
    aliases = (alias_map or {}).get(name_key, [])
    if not aliases:
        return []
    candidates: list[dict] = []
    seen: set = set()
    for root in candidate_roots():
        for alias in aliases:
            cand = root / alias
            try:
                if cand.is_dir():
                    cand_str = str(cand)
                    if cand_str in seen:
                        continue
                    seen.add(cand_str)
                    candidates.append({
                        "path": cand_str,
                        "n_files": count_files_recursive(cand),
                    })
            except (OSError, PermissionError):
                continue
    candidates.sort(key=lambda c: -c["n_files"])
    return candidates


def check_mutating_path_ambiguity(
    input_path: str, *, target_must_exist: bool,
) -> Optional[dict]:
    """Verifica ambiguita' alias per verbi MUTATING.

    Sicurezza §2.9 (move never implicit delete) estesa al name-resolution:
    non scegliamo silenziosamente un path quando ce ne sono multipli che
    matchano l'alias bilingue.

    Args:
      input_path: path passato dall'utente/planner.
      target_must_exist: True per verbi che richiedono path gia' esistente
        (move src, delete_*). False per verbi che creano il path (write,
        create_dirs): in quel caso si controlla l'esistenza del PARENT.

    Ritorna il rifiuto del filesystem o `ERR_AMBIGUOUS_PATH` se il percorso
    manca e ci sono alias. Negli altri casi il chiamante prosegue.
    """
    from executor_helpers import walk_failure

    try:
        p = normalize_input_path(input_path)
    except PermissionError:
        return {"ok": False, **walk_failure(input_path, "permission_denied")}
    check_path = p if target_must_exist else p.parent
    try:
        if _safe_exists(check_path, report_denied=True):
            return None
    except PermissionError:
        return {"ok": False, **walk_failure(p, "permission_denied")}
    if _user_dir_aliases() is None:
        from messages import get as _msg  # §11 i18n
        return {
            "ok": False,
            "error_code": "ERR_ARG_INVALID",
            "error": _msg(
                "ERR_ARG_INVALID", arg="path", reason="lexicon_unavailable",
            ),
            "candidates": [],
            "input_path": input_path,
        }
    candidates = list_alias_candidates(check_path.name)
    if not candidates:
        return None
    from messages import get as _msg  # §11 i18n
    return {
        "ok": False,
        "error_code": "ERR_AMBIGUOUS_PATH",
        "error": _msg("ERR_AMBIGUOUS_PATH", path=input_path, n=len(candidates)),
        "candidates": candidates,
        "input_path": input_path,
        "hint": _msg("ERR_AMBIGUOUS_PATH_HINT"),
    }


def home_dir_suggestions(missing_name: str, limit: int = 6) -> list[str]:
    """Quando un path utente non esiste, suggerisce cartelle in HOME che
    potrebbero essere ragionevoli alternative. Output sorted per pertinenza:
    1. Cartelle XDG user-dirs esistenti.
    2. Altre cartelle non-hidden in home.
    """
    try:
        home = Path.home()
    except (OSError, RuntimeError):
        return []
    if not _safe_is_dir(home):
        return []
    xdg_set = {"Pictures", "Documents", "Music", "Videos", "Downloads",
               "Desktop", "Templates", "Public",
               "Immagini", "Documenti", "Musica", "Video", "Scaricati",
               "Scrivania", "Modelli", "Pubblici", "Foto"}
    out_xdg: list[str] = []
    out_other: list[str] = []
    try:
        for entry in sorted(home.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            if entry.name in xdg_set:
                out_xdg.append(str(entry))
            else:
                out_other.append(str(entry))
    except (PermissionError, OSError):
        return []
    return (out_xdg + out_other)[:limit]
