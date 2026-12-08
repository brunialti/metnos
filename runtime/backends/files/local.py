"""Files backend local — filesystem locale (default client="local").

Builtin backend per il `client="local"` dei verbi files/dirs. Riusa
primitive `pathlib`+`os`+`shutil`+`fnmatch`+`mimetypes` di stdlib.
Le letture PDF automatiche usano il parser nativo condiviso, importato lazy.

Verbi esposti:
- `read(args)`: legge contenuto di UN file (testo o binary base64).
- `write(args)`: scrive contenuto in UN file (overwrite/append/fail).
- `find(args)`: walk + glob pattern match.
- `move(args)`: sposta/rinomina entries (vettoriale, dst_template).
- `find_dirs(args)`: walk dirs con metadata aggregati.
- `create_dirs(args)`: crea directory (vettoriale).
- `delete_dirs(args)`: rimuove directory vuote; `force=true` abilita la
  rimozione ricorsiva (vettoriale).

Contratto common: tutti ritornano dict con `ok: bool` + campi
verbo-specifici. Errori per-item in `failed[]`, mai silenzio
(the design guide §2.8).

Logica portata 1:1 dagli executor `read_files.py`/`write_files.py`/
`find_files.py`/`move_files.py`/`find_dirs.py`/`create_dirs.py`/
`delete_dirs.py` esistenti (13/5/2026, Q1 canonical+args).
"""
from __future__ import annotations

import base64
import datetime
import errno
import fnmatch
import hashlib
import json
import mimetypes
import ntpath
import os
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path, PureWindowsPath

# Lazy: il modulo move() usa platform_policy per system-file safety net.
_RUNTIME = os.environ.get("METNOS_RUNTIME") or next(
    str(p / "runtime") for p in Path(__file__).resolve().parents
    if (p / "runtime" / "config.py").is_file())
if _RUNTIME not in sys.path:
    sys.path.insert(0, _RUNTIME)

from platform_policy import is_system_file  # noqa: E402
from messages import get as _msg  # noqa: E402
from record_dates import ObservedDates, observed_field  # noqa: E402
from parallel_walk import parallel_map_ordered, parallel_walk  # noqa: E402
from executor_helpers import (  # noqa: E402
    apply_skipped_branches as _apply_skipped_branches,
    backup_file_for_undo, directory_problem, format_exact_integer, restore_file_from_undo_backup,
    vector_result, walk_failure as _walk_failure,
)
from tabular_projection import (  # noqa: E402
    TabularProjectionError, project_entries,
)
from spreadsheet_cells import (  # noqa: E402
    active_cell_count, header_records, neutralized_rows,
)
import config as _C  # noqa: E402 §7.11
import pdf_extract  # noqa: E402
# path_alias modulo riusabile (D.1, D.3). Re-export degli alias come moduli
# locali per back-compat con test esistenti che mockano backends.files.local.
from path_alias import (  # noqa: E402
    check_mutating_path_ambiguity as _check_mutating_path_ambiguity,
    home_dir_suggestions as _home_dir_suggestions,
    normalize_input_path as _normalize_input_path,
    resolve_search_directory,
)


def _write_refused(exc: OSError) -> bool:
    """The system refused a write at this place: no permission, or a place
    shown read-only. In the sandbox what no bind reaches is read-only, so a
    place outside the tool's scope answers "read-only file system"."""
    return isinstance(exc, PermissionError) or exc.errno == errno.EROFS

# Alias bilingue IT↔EN per i path utente standard (XDG user-dirs). Quando
# l'utente IT scrive "Immagini" su un sistema con LANG=en_US la cartella
# vera e' "Pictures": senza questo mapping find_files fallisce e il planner
# Le funzioni di alias resolver vivono ora in `runtime/path_alias.py` (D.3
# refactor 22/5/2026, modulo riusabile da local.py + list_dirs.py + altri
# executor). Import sopra al modulo. Riferimenti `_*` mantengono back-compat
# con il codice del backend.


# --- read ------------------------------------------------------------------


def _auto_parse_file(path: str, source: dict | None = None) -> dict:
    """Open once and share the document contract with authorized byte readers."""
    import document_parse
    abs_path = str(_normalize_input_path(path))
    try:
        with Path(abs_path).open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            raw = handle.read(document_parse.MAX_BYTES + 1)
            after = os.fstat(handle.fileno()).st_size
        if size != after:
            return {"ok": False, "path": abs_path, "error_code": "ERR_FS_SOURCE_CHANGED",
                    "error": _msg("ERR_FS_SOURCE_CHANGED")}
    except FileNotFoundError:
        return {"ok": False, "path": abs_path, "error_code": "ERR_PATH_NOT_FOUND",
                "error": _msg("ERR_PATH_NOT_FOUND", path=abs_path)}
    except PermissionError:
        return {"ok": False, "path": abs_path, "error_code": "ERR_PERMISSION_DENIED",
                "error": _msg("ERR_PERMISSION_DENIED", path=abs_path)}
    except OSError as exc:
        return {"ok": False, "path": abs_path, "error_code": "ERR_OP_FAILED",
                "error": _msg("ERR_OP_FAILED", reason=str(exc))}
    entry = document_parse.merge_entry(document_parse.parse_bytes(
        raw, suffix=Path(abs_path).suffix, file_size=max(size, len(raw))), source)
    entry.update({"path": abs_path, "name": entry.get("name") or Path(abs_path).name})
    return entry


def read(args: dict) -> dict:
    """Legge il contenuto di UN file dal filesystem locale.

    Args: path (str), encoding (utf-8|latin-1|binary, default utf-8),
          max_bytes (int|None), tail_bytes (int|None), offset (int, default 0).

    `max_bytes` e `tail_bytes` sono mutuamente esclusivi. Encoding 'binary'
    ritorna content come base64. Truncation visibility (§2.7+§2.11): se la
    lettura non copre l'intero file, espone truncated/used/available_total/
    cap_field/cap_value.

    Vettoriale §2.1: con `paths=[...]` o `entries` (da from_step, proietta
    entries[*].path) legge N file e ritorna `entries=[{path, content, ...}]`
    (§2.6: read arricchisce una lista). La forma scalare `path` resta {ok,
    content, metadata} (back-compat).
    """
    # Espansione DIRECTORY → file dentro (universale: "leggi i file in una
    # cartella" in 1 call deterministica, niente find_files+read_files a 2
    # passi). `pattern` (default '*') filtra; ricorsione no. Vale per path
    # scalare-dir e per ogni elemento-dir di paths.
    import glob as _glob

    def _expand_dir(p):
        if not isinstance(p, str) or not p:
            return []
        ap = os.path.abspath(os.path.expanduser(p))
        if os.path.isdir(ap):
            pat = args.get("pattern") or "*"
            return sorted(f for f in _glob.glob(os.path.join(ap, pat))
                          if os.path.isfile(f))
        return [p]

    _vec = None
    _source_by_path: dict[str, dict] = {}
    _ps = args.get("paths")
    _es = args.get("entries")
    _scalar = args.get("path")
    if isinstance(_ps, list):
        _vec = []
        for p in _ps:
            _vec.extend(_expand_dir(p))
    elif isinstance(_es, list):
        _vec = []
        for e in _es:
            if isinstance(e, dict) and isinstance(e.get("path"), str) and e.get("path"):
                _vec.extend(_expand_dir(e["path"]))
                _source_by_path[os.path.abspath(os.path.expanduser(e["path"]))] = e
    elif isinstance(_scalar, str) and os.path.isdir(
            os.path.abspath(os.path.expanduser(_scalar))):
        _vec = _expand_dir(_scalar)  # path scalare = directory → vettoriale
    if _vec is not None:
        try:
            _maxf = int(args.get("max_files") or _DEFAULT_MAX_FILES)
        except (TypeError, ValueError):
            _maxf = _DEFAULT_MAX_FILES
        _avail = len(_vec)
        _trunc = _maxf > 0 and len(_vec) > _maxf
        if _trunc:
            _vec = _vec[:_maxf]
        _base = {k: v for k, v in args.items()
                 if k not in ("paths", "entries", "parse")}
        _parse = args.get("parse")
        out_entries = []
        ok_count = fail_count = 0
        for _p in _vec:
            if _parse == "auto":
                r = _auto_parse_file(
                    _p, _source_by_path.get(os.path.abspath(os.path.expanduser(_p))))
            else:
                r = read({**_base, "path": _p})  # delega alla logica scalare
            if r.get("ok"):
                ent = {"path": _p, "ok": True}
                # parse="json": fonde i campi del JSON nell'entry (record
                # interrogabile da filter_entries) — simmetrico al write JSON
                # dell'inbound. Default: content come stringa + metadata.
                if _parse == "auto":
                    ent = r
                elif _parse == "json":
                    try:
                        _pj = json.loads(r.get("content") or "")
                        if isinstance(_pj, dict):
                            ent.update(_pj)
                        else:
                            ent["content"] = _pj
                    except (ValueError, TypeError):
                        ent["content"] = r.get("content")
                else:
                    ent["content"] = r.get("content")
                    ent.update(r.get("metadata") or {})
                ok_count += 1
            else:
                ent = {"path": _p, "ok": False,
                       "error_code": r.get("error_code"), "error": r.get("error")}
                fail_count += 1
            out_entries.append(ent)
        duplicates: list[dict] = []
        if args.get("deduplicate_content") and out_entries:
            unique: list[dict] = []
            by_signature: dict[str, dict] = {}
            by_content: dict[str, dict] = {}
            for entry in out_entries:
                if not entry.get("ok"):
                    unique.append(entry)
                    continue
                raw_key = str(entry.get("sha256") or "")
                content_key = str(entry.get("content_sha256") or "")
                original = (by_signature.get(raw_key) if raw_key else None)
                if original is None and content_key:
                    original = by_content.get(content_key)
                if original is None:
                    unique.append(entry)
                    if raw_key:
                        by_signature[raw_key] = entry
                    if content_key:
                        by_content[content_key] = entry
                    continue
                duplicate = {
                    "path": entry.get("path"),
                    "duplicate_of": original.get("path"),
                    "signature": raw_key,
                    "content_sha256": content_key,
                }
                duplicates.append(duplicate)
                original.setdefault("duplicate_paths", []).append(entry.get("path"))
                original["duplicate_count"] = len(original["duplicate_paths"])
            out_entries = unique
        input_ok_count = ok_count
        if _parse == "auto" and args.get("deduplicate_content"):
            ok_count = sum(1 for entry in out_entries if entry.get("ok"))
        out = {"ok": fail_count == 0, "ok_count": ok_count,
               "fail_count": fail_count, "entries": out_entries}
        if _parse == "auto":
            out.update({
                "duplicates": duplicates,
                "deduped_count": len(duplicates),
                "input_ok_count": input_ok_count,
                "readable_count": sum(1 for e in out_entries
                                      if e.get("ok") and e.get("readable")),
                "unreadable_count": sum(1 for e in out_entries
                                        if e.get("ok") and not e.get("readable")),
            })
            pdf_extract.aggregate_pdf_limits(out, out_entries)
        if fail_count:
            _ff = next((e for e in out_entries if not e.get("ok")), None)
            if _ff:
                out["error_code"] = _ff.get("error_code")
                out["error"] = _ff.get("error")
        if _trunc:
            out.update({"truncated": True, "truncated_what": "files",
                        "used": len(_vec), "available_total": _avail,
                        "cap_field": "max_files", "cap_value": _maxf})
            out.setdefault("limits", []).append({"cap_field": "max_files", "cap_value": _maxf,
                                                  "used": len(_vec), "available_total": _avail})
        return out

    path = args.get("path")
    encoding = args.get("encoding", "utf-8")
    max_bytes = args.get("max_bytes")
    tail_bytes = args.get("tail_bytes")
    offset = args.get("offset", 0)

    # Robustezza §2.4: 0 come placeholder = None (no limit).
    if max_bytes == 0:
        max_bytes = None
    if tail_bytes == 0:
        tail_bytes = None

    if not path:
        return {"ok": False, "error_code": "ERR_ARG_MISSING",
                "error": _msg("ERR_ARG_MISSING", arg="path")}
    if max_bytes is not None and tail_bytes is not None:
        return {"ok": False, "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_INVALID", arg="max_bytes/tail_bytes", reason="mutuamente esclusivi")}

    # Relative reads use the same user-workspace convention as discovery.
    abs_path = str(_normalize_input_path(path))

    try:
        file_size = os.path.getsize(abs_path)

        if tail_bytes is not None:
            seek_to = max(0, file_size - tail_bytes)
            read_n = tail_bytes
            mode_str = "tail"
        else:
            seek_to = offset
            read_n = max_bytes
            mode_str = "offset" if offset > 0 else ("head" if max_bytes else "full")

        will_truncate = (read_n is not None) and (seek_to + (read_n or 0) < file_size)

        if encoding == "binary":
            with open(abs_path, "rb") as f:
                if seek_to:
                    f.seek(seek_to)
                data = f.read(read_n) if read_n else f.read()
            out = {
                "ok": True,
                "content": base64.b64encode(data).decode("ascii"),
                "metadata": {
                    "encoding": "binary-base64",
                    "bytes": len(data),
                    "path": abs_path,
                    "file_size": file_size,
                    "read_offset": seek_to,
                    "read_mode": mode_str,
                },
            }
            if will_truncate:
                out["truncated"] = True
                out["truncated_what"] = "byte"
                out["used"] = len(data)
                out["available_total"] = file_size
                out["cap_field"] = "max_bytes"
                out["cap_value"] = read_n
            return out
        else:
            with open(abs_path, "rb") as f:
                if seek_to:
                    f.seek(seek_to)
                raw = f.read(read_n) if read_n else f.read()
            try:
                text = raw.decode(encoding)
            except UnicodeDecodeError:
                text = raw.decode(encoding, errors="replace")
            out = {
                "ok": True,
                "content": text,
                "metadata": {
                    "encoding": encoding,
                    "bytes": len(raw),
                    "chars": len(text),
                    "path": abs_path,
                    "file_size": file_size,
                    "read_offset": seek_to,
                    "read_mode": mode_str,
                },
            }
            if will_truncate:
                out["truncated"] = True
                out["truncated_what"] = "byte"
                out["used"] = len(raw)
                out["available_total"] = file_size
                out["cap_field"] = "max_bytes"
                out["cap_value"] = read_n
            return out
    except FileNotFoundError:
        return {"ok": False, "error_code": "ERR_PATH_NOT_FOUND",
                "error": _msg("ERR_PATH_NOT_FOUND", path=str(abs_path))}
    except PermissionError:
        return {"ok": False, "error_code": "ERR_PERMISSION_DENIED",
                "error": _msg("ERR_PERMISSION_DENIED", path=str(abs_path)),
                "detail": f"path outside allowed scope: {abs_path}"}
    except IsADirectoryError:
        return {"ok": False, "error_code": "ERR_PATH_WRONG_TYPE",
                "error": _msg("ERR_PATH_WRONG_TYPE", expected="file", actual="directory", path=str(abs_path))}
    except OSError as e:
        return {"ok": False, "error_code": "ERR_OP_FAILED",
                "error": _msg("ERR_OP_FAILED", reason=f"os error: {e}")}


# --- write -----------------------------------------------------------------


_VALID_WRITE_MODES = ("overwrite", "append", "fail_if_exists", "skip_if_exists")
_DEFAULT_MAX_FILES = 500


def _safe_format(template: str, entry: dict):
    """`template.format(**entry)` deterministico §7.9. Ritorna (ok, valore_o_errore).
    Campo mancante o spec invalido → (False, messaggio onesto), niente raise."""
    # §2.4: l'LLM usa spesso la sintassi ${entry.campo} o ${campo} (convenzione
    # di piping) invece del {campo} di str.format → normalizza prima (bug q28
    # 5/6). Lascia intatti i ${X:Y} con due punti (es. ${RUNTIME:..} già risolti).
    if isinstance(template, str) and "${" in template:
        import re as _re
        # A planner may describe a grouped report row as
        # `${entry.entries.*.field}` even when the carrier is the canonical
        # flat list.  During the per-entry render this means the current
        # record's field; duplicate rendered paths are aggregated below.
        template = _re.sub(
            r"\$\{\s*entry\.entries\.\*\.(\w+)\s*\}", r"{\1}", template)
        # Equivalent compact dialect occasionally emitted by planners.  The
        # surrounding write loop already renders once per current record and
        # coalesces equal paths, so the omitted ``entry.`` is unambiguous.
        template = _re.sub(
            r"\$\{\s*entries\.\*\.(\w+)\s*\}", r"{\1}", template)
        template = _re.sub(r"\$\{\s*entry\.(\w+)\s*\}", r"{\1}", template)
        template = _re.sub(r"\$\{\s*(\w+)\s*\}", r"{\1}", template)
    try:
        # §2.8: un campo del template ASSENTE nell'entry → stringa vuota, NON
        # hard-fail. L'LLM sceglie i nomi-campo best-effort (es. {memory} ma
        # l'entry processo ha 'mem_pct') → rendi i campi presenti, lascia vuoti
        # i mancanti (bug q28/q34 5/6: il write falliva tutto per un nome
        # leggermente diverso). Spec malformato → errore onesto.
        class _SafeDict(dict):
            def __missing__(self, _k):
                return ""
        flat = entry if isinstance(entry, dict) else {"value": entry}
        return True, template.format_map(_SafeDict(flat))
    except (ValueError, TypeError, IndexError, AttributeError) as ex:
        return False, _msg("ERR_ARG_INVALID", arg="template",
                            reason=f"template non valido: {ex}")


def _derive_content(entry, content_field, content_template, content_format):
    """Deriva il contenuto (stringa) di un file da una `entry`. Precedenza:
    content_field > content_template > content_format(text) > JSON (default).
    Deterministico §7.9. Ritorna (ok, valore_o_errore)."""
    if content_field:
        if isinstance(entry, dict) and content_field in entry:
            v = entry[content_field]
            return True, (v if isinstance(v, str)
                          else json.dumps(v, ensure_ascii=False, indent=2))
        return False, _msg("ERR_ARG_INVALID", arg="content_field",
                            reason=f"'{content_field}' assente nell'entry")
    if content_template:
        return _safe_format(
            content_template,
            entry if isinstance(entry, dict) else {"value": entry})
    if content_format == "text":
        return True, (entry if isinstance(entry, str)
                      else json.dumps(entry, ensure_ascii=False, indent=2))
    return True, json.dumps(entry, ensure_ascii=False, indent=2)


def _collect_write_specs(args: dict):
    """Normalizza gli input in una lista di spec {path, content, encoding,
    mode}. Vettoriale §2.1: la lista ammette anche un solo elemento. Shape
    in ordine di precedenza: files[] esplicito → entries[]+path_template →
    paths[]+contents[] → path+content scalare. Ritorna (specs, errore_o_None)."""
    enc_default = args.get("encoding", "utf-8")
    mode_default = args.get("mode", "overwrite")
    specs: list[dict] = []

    files = args.get("files")
    entries = args.get("entries")
    paths = args.get("paths")
    contents = args.get("contents")

    if isinstance(files, list):
        for i, f in enumerate(files):
            if not isinstance(f, dict) or not f.get("path"):
                return None, _msg("ERR_ARG_INVALID", arg="files",
                                  reason=f"elemento {i} senza 'path'")
            if f.get("content") is None:
                return None, _msg("ERR_ARG_INVALID", arg="files",
                                  reason=f"elemento {i} senza 'content'")
            specs.append({"path": f["path"], "content": f["content"],
                          "encoding": f.get("encoding", enc_default),
                          "mode": f.get("mode", mode_default)})
        return specs, None

    if isinstance(entries, list):
        path_template = args.get("path_template")
        # §2.8: un `path_template` SENZA placeholder (`{campo}`/`${campo}`) NON è
        # un template per-entry — è un literal. Il planner ci mette per errore il
        # CONTENUTO (es. path_template="RISC-V è ...") e, avendo precedenza sul
        # `path` scalare, scriverebbe un file mal-nominato nel cwd invece che nel
        # path dato. Scartalo → si ricade sull'AGGREGATO verso `path` (bug
        # latente write path=contenuto, q4/q27). Deterministico §7.9.
        if isinstance(path_template, str) and "{" not in path_template:
            path_template = None
        content_field = args.get("content_field")
        content_template = args.get("content_template")
        grouped_content_template = bool(content_template)
        content_format = args.get("content_format")
        # set_fields: campi costanti fusi in OGNI entry prima di serializzare
        # (read-modify-write: es. set_fields={"status":"answered"} per marcare
        # le issue gestite). Universale: persisti la lista con un campo aggiornato.
        set_fields = args.get("set_fields")

        def _with_set_fields(entry):
            if not (isinstance(set_fields, dict) and isinstance(entry, dict)):
                return True, entry
            rendered = {}
            for key, value in set_fields.items():
                if (isinstance(value, str)
                        and re.search(r"\$\{\s*entry\.", value)):
                    ok, value = _safe_format(value, entry)
                    if not ok:
                        return False, value
                rendered[key] = value
            return True, {**entry, **rendered}
        # AGGREGATO (§2.10, 4/6/2026): entries + `path` SCALARE senza
        # `path_template` → UN solo file con TUTTE le entries serializzate
        # (es. extract_entries → write_files(path="/dir/out.txt", from_step=N)).
        # Senza questo, il caso "salva la lista in un unico file" falliva con
        # "path_template/content mancante" (fix q4 live-test).
        scalar_path = args.get("path")
        if not path_template and scalar_path and str(scalar_path).strip():
            parts = []
            for entry in entries:
                ok, entry = _with_set_fields(entry)
                if not ok:
                    return None, entry
                ok, c = _derive_content(entry, content_field,
                                        content_template, content_format)
                if not ok:
                    return None, c
                parts.append(c if isinstance(c, str) else str(c))
            specs.append({"path": scalar_path, "content": "\n".join(parts),
                          "encoding": enc_default, "mode": mode_default})
            return specs, None
        _explicit_content = bool(content_field or content_template
                                 or content_format)
        for entry in entries:
            ok, entry = _with_set_fields(entry)
            if not ok:
                return None, entry
            if path_template:
                ok, p = _safe_format(
                    path_template,
                    entry if isinstance(entry, dict) else {"value": entry})
                if not ok:
                    return None, p
                ok, c = _derive_content(entry, content_field,
                                        content_template, content_format)
                if not ok:
                    return None, c
            elif isinstance(entry, dict) and entry.get("path"):
                # §2.8/§2.9: `entry["path"]` localizza un file GIA' ESISTENTE
                # (output di un producer: i `results` di create_files_spreadsheet
                # portano path=<xlsx creato>). Riusarlo come OUTPUT scrivendoci il
                # DEFAULT json.dumps(entry) CORROMPE il file (bug xlsx-clobber,
                # turn 3da933e5). Consentito SOLO con una fonte di contenuto
                # esplicita, o se l'entry porta un campo `content` genuino
                # (write-spec {path,content}); altrimenti è un mis-pipe (§2.10)
                # → errore onesto, MAI clobber. §7.9 deterministico.
                if _explicit_content:
                    ok, c = _derive_content(entry, content_field,
                                            content_template, content_format)
                    if not ok:
                        return None, c
                elif "content" in entry:
                    v = entry["content"]
                    c = (v if isinstance(v, str)
                         else json.dumps(v, ensure_ascii=False, indent=2))
                else:
                    return None, _msg(
                        "ERR_ARG_INVALID", arg="entries",
                        reason="entries con 'path' verso file esistenti ma senza "
                               "contenuto: per creare NUOVI file usa "
                               "path_template, per scrivere un campo usa "
                               "content_field")
                p = entry["path"]
            else:
                return None, _msg("ERR_ARG_MISSING", arg="path_template")
            specs.append({"path": p, "content": c,
                          "encoding": enc_default, "mode": mode_default})
        if grouped_content_template:
            # An explicit record content template plus equal rendered paths
            # means several records contribute to one target (for example one
            # report per domain).  Coalesce before any I/O so fail_if_exists
            # remains collision-safe against pre-existing files without
            # treating members of this invocation as external collisions.
            grouped: dict[str, dict] = {}
            for spec in specs:
                path_key = str(spec["path"])
                if path_key not in grouped:
                    grouped[path_key] = dict(spec)
                    continue
                previous = str(grouped[path_key].get("content") or "")
                current = str(spec.get("content") or "")
                grouped[path_key]["content"] = "\n".join(
                    part for part in (previous, current) if part)
            specs = list(grouped.values())
        return specs, None

    if isinstance(paths, list) and isinstance(contents, list):
        if len(paths) != len(contents):
            return None, _msg("ERR_ARG_INVALID", arg="contents",
                              reason="paths e contents hanno lunghezza diversa")
        for p, c in zip(paths, contents):
            specs.append({"path": p, "content": c,
                          "encoding": enc_default, "mode": mode_default})
        return specs, None

    # Scalare: degenere N=1 (la "lista" ha un solo elemento).
    path = args.get("path")
    content = args.get("content")
    if path is None or not str(path).strip():
        return None, _msg("ERR_ARG_MISSING", arg="path")
    if content is None:
        return None, _msg("ERR_ARG_MISSING", arg="content")
    # content NON-stringa (§2.10, 4/6/2026): il planner spesso pipa una LISTA o
    # un record come `content` (es. content={{stepN.entries}} risolto a lista) →
    # serializza in testo leggibile invece di passare un oggetto a file.write()
    # (TypeError: write() argument must be str, not list). Fix q4 live-test.
    if not isinstance(content, (str, bytes)):
        content = _serialize_content(content)
    specs.append({"path": path, "content": content,
                  "encoding": enc_default, "mode": mode_default})
    return specs, None


def _serialize_content(c):
    """Serializza un content non-stringa (lista/record/scalare) in testo
    leggibile (§2.10). Lista di record monocampo → valori; record multi-campo
    o annidati → JSON; scalari → str."""
    import json as _json
    if isinstance(c, list):
        parts = []
        for x in c:
            if isinstance(x, str):
                parts.append(x)
            elif isinstance(x, dict):
                if len(x) == 1:
                    parts.append(str(next(iter(x.values()))))
                else:
                    parts.append(_json.dumps(x, ensure_ascii=False))
            else:
                parts.append(str(x))
        return "\n".join(parts)
    if isinstance(c, dict):
        return _json.dumps(c, ensure_ascii=False)
    return str(c)


def _write_denied(abs_path: str) -> dict:
    return {"path": abs_path, "ok": False,
            "error_code": "ERR_PERMISSION_DENIED",
            "error": _msg("ERR_PERMISSION_DENIED", path=abs_path),
            "detail": f"path outside allowed scope: {abs_path}"}


def _write_one(path, content, encoding, mode):
    """Scrive UN file. Ritorna (ok, entry_o_errordict, created_parents).
    Estratto dal write() scalare per riuso nella forma vettoriale."""
    ambig = _check_mutating_path_ambiguity(path, target_must_exist=False)
    if ambig is not None:
        return False, dict(ambig, path=path), []

    # Mutating relative paths must share the reader workspace convention.
    # Otherwise a remote executor writes into its disposable sandbox CWD.
    abs_path = str(_normalize_input_path(path))
    pre_existed = os.path.exists(abs_path)

    if mode == "fail_if_exists" and pre_existed:
        return False, {"path": abs_path, "ok": False,
                       "error_code": "ERR_DST_EXISTS",
                       "error": _msg("ERR_DST_EXISTS"),
                       "detail": str(abs_path)}, []
    if mode == "skip_if_exists" and pre_existed:
        # Idempotenza deterministica (dedup): file gia' presente → no-op
        # onesto (created=False, skipped=True), non un errore.
        return True, {"path": abs_path, "created": False, "skipped": True,
                      "bytes_written": 0, "encoding": encoding,
                      "mode": mode}, []

    prev_blob_path = None
    if pre_existed and mode in {"overwrite", "append"}:
        try:
            prev_blob_path = backup_file_for_undo(abs_path)
        except OSError as exc:
            return False, {
                "path": abs_path,
                "ok": False,
                "error_code": "ERR_UNDO_BACKUP_FAILED",
                "error": _msg("ERR_OP_FAILED", reason=str(exc)),
                "detail": "pre-write undo backup failed; file left unchanged",
            }, []

    # mkdir -p del parent + registro per undo (§2.4 robustezza NL→det).
    parent = os.path.dirname(abs_path)
    created_parents: list[str] = []
    if parent and not os.path.isdir(parent):
        chain: list[str] = []
        p = parent
        while p and not os.path.isdir(p):
            chain.append(p)
            np = os.path.dirname(p)
            if np == p:
                break
            p = np
        try:
            os.makedirs(parent, exist_ok=True)
            created_parents = list(reversed(chain))
        except OSError as e:
            if _write_refused(e):
                return False, _write_denied(abs_path), []
            return False, {"path": abs_path, "ok": False,
                           "error_code": "ERR_PARENT_MKDIR_FAIL",
                           "error": _msg("ERR_PARENT_MKDIR_FAIL",
                                         path=str(parent), reason=str(e))}, []

    try:
        if encoding == "binary":
            data = base64.b64decode(content)
            with open(abs_path, "ab" if mode == "append" else "wb") as f:
                f.write(data)
            entry = {"path": abs_path, "created": (not pre_existed),
                     "bytes_written": len(data), "encoding": "binary",
                     "mode": mode}
            if prev_blob_path:
                entry["prev_blob_path"] = prev_blob_path
            return True, entry, created_parents
        else:
            with open(abs_path, "a" if mode == "append" else "w",
                      encoding=encoding) as f:
                f.write(content)
            entry = {"path": abs_path, "created": (not pre_existed),
                     "bytes_written": len(content.encode(encoding)),
                     "encoding": encoding, "mode": mode}
            if prev_blob_path:
                entry["prev_blob_path"] = prev_blob_path
            return True, entry, created_parents
    except IsADirectoryError:
        restore_file_from_undo_backup(abs_path, prev_blob_path)
        return False, {"path": abs_path, "ok": False,
                       "error_code": "ERR_PATH_WRONG_TYPE",
                       "error": _msg("ERR_PATH_WRONG_TYPE", expected="file",
                                     actual="directory", path=str(abs_path))}, []
    except OSError as e:
        restore_file_from_undo_backup(abs_path, prev_blob_path)
        if _write_refused(e):
            return False, _write_denied(abs_path), []
        return False, {"path": abs_path, "ok": False,
                       "error_code": "ERR_OP_FAILED",
                       "error": _msg("ERR_OP_FAILED", reason=f"os error: {e}")}, []
    except Exception as e:
        restore_file_from_undo_backup(abs_path, prev_blob_path)
        return False, {"path": abs_path, "ok": False,
                       "error_code": "ERR_OP_FAILED",
                       "error": _msg("ERR_OP_FAILED",
                                     reason=f"unexpected {type(e).__name__}: {e}")}, []


def write(args: dict) -> dict:
    """Scrive contenuto in uno o piu' file. Vettoriale §2.1: la lista ammette
    anche un solo elemento (degenere N=1). Shape input (precedenza):
      - files=[{path, content, encoding?, mode?}, ...]   vettore esplicito;
      - entries=[...] + path_template (+ content_field | content_template |
        content_format)   persiste record piped via from_step come file;
      - paths=[...] + contents=[...]   array paralleli;
      - path + content   scalare (N=1).
    Output (§2.6 trasformativo → results): {ok, ok_count, fail_count,
    created_count, skipped_count, results:[...], dirs_created:[...]}.
    `mode='skip_if_exists'` rende la scrittura idempotente (dedup)."""
    mode_default = args.get("mode", "overwrite")
    if mode_default not in _VALID_WRITE_MODES:
        return {"ok": False, "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_INVALID", arg="mode",
                              reason=f"invalid value '{mode_default}'")}

    specs, err = _collect_write_specs(args)
    if err is not None:
        return {"ok": False, "error_code": "ERR_ARG_INVALID", "error": err}
    for sp in specs:
        if sp["mode"] not in _VALID_WRITE_MODES:
            return {"ok": False, "error_code": "ERR_ARG_INVALID",
                    "error": _msg("ERR_ARG_INVALID", arg="mode",
                                  reason=f"invalid value '{sp['mode']}'")}

    # Cap superiore esplicito §2.1/§2.7.
    try:
        max_files = int(args.get("max_files") or _DEFAULT_MAX_FILES)
    except (TypeError, ValueError):
        max_files = _DEFAULT_MAX_FILES
    available_total = len(specs)
    truncated = max_files > 0 and len(specs) > max_files
    if truncated:
        specs = specs[:max_files]

    results: list[dict] = []
    dirs_created: list[str] = []
    ok_count = fail_count = created_count = skipped_count = 0
    for sp in specs:
        ok, entry, parents = _write_one(
            sp["path"], sp["content"], sp["encoding"], sp["mode"])
        results.append(entry)
        if ok:
            ok_count += 1
            if entry.get("skipped"):
                skipped_count += 1
            elif entry.get("created"):
                created_count += 1
            for d in parents:
                if d not in dirs_created:
                    dirs_created.append(d)
        else:
            fail_count += 1

    out = {
        "ok": fail_count == 0,
        "ok_count": ok_count,
        "fail_count": fail_count,
        "created_count": created_count,
        "skipped_count": skipped_count,
        "results": results,
        "dirs_created": dirs_created,
    }
    # §2.8: superficie l'errore al top-level (parità con la forma scalare
    # storica: error_code/error/detail) cosi' la sintesi error-first del
    # runtime e i matcher non perdono il fallimento dentro results[].
    if fail_count:
        first_fail = next((r for r in results if isinstance(r, dict)
                           and r.get("ok") is False), None)
        if first_fail:
            out["error_code"] = first_fail.get("error_code")
            out["error"] = first_fail.get("error")
            if first_fail.get("detail"):
                out["detail"] = first_fail["detail"]
            # §2.10: su ERR_AMBIGUOUS_PATH lifta anche `candidates` a top-level
            # (parità con gli altri executor): il runtime costruisce il dialog
            # di disambiguazione dal top-level, non da results[0].
            if first_fail.get("candidates") is not None:
                out["candidates"] = first_fail["candidates"]
    # §2.7 truncation visibility.
    if truncated:
        out.update({"truncated": True, "truncated_what": "files",
                    "used": len(specs), "available_total": available_total,
                    "cap_field": "max_files", "cap_value": max_files})
    return out


# --- find ------------------------------------------------------------------

_KIND_PREFIX = {
    "image": ("image/",),
    "video": ("video/",),
    "audio": ("audio/",),
    "text": ("text/",),
    "document": ("application/pdf", "application/msword",
                  "application/vnd.openxmlformats-officedocument",
                  "application/vnd.oasis.opendocument",
                  "application/rtf"),
    "archive": ("application/zip", "application/x-tar", "application/gzip",
                 "application/x-7z-compressed", "application/x-rar"),
}


def _mime_for(name: str) -> str:
    mt, _ = mimetypes.guess_type(name.lower())
    return mt or "application/octet-stream"


def _extension_for(name: str, entry_type: str) -> str:
    return "" if entry_type in ("dir", "symlink") else Path(name).suffix[1:].lower()


def _kind_for(mime: str) -> str:
    for kind, prefixes in _KIND_PREFIX.items():
        if any(mime.startswith(pref) for pref in prefixes):
            return kind
    return "binary"


def _parse_compound_pattern(value):
    """Accetta str o list[str] e ritorna list[str] di pattern atomici.
    Una str con separatori naturali (virgola, pipe) viene splittata.
    """
    out: list[str] = []
    if value is None:
        return out
    if isinstance(value, list):
        for v in value:
            out.extend(_parse_compound_pattern(v))
        return out
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return out
        if any(sep in s for sep in (",", "|")):
            parts = re.split(r"[,|]", s)
        else:
            parts = [s]
        for p in parts:
            p = p.strip()
            if p:
                out.append(p)
    return out


def find(args: dict) -> dict:
    """Cerca file per pattern dentro base_path. Args: base_path, pattern|patterns, ..."""
    base_path = args.get("base_path")
    recursive = args.get("recursive", True)
    max_results = args.get("max_results", 1000)
    max_depth = args.get("max_depth", 10)
    include_dirs = args.get("include_dirs", False)
    case_sensitive = args.get("case_sensitive", False)

    patterns = _parse_compound_pattern(args.get("pattern")) + _parse_compound_pattern(args.get("patterns"))

    # Robustezza §2.4 (22/5/2026): se patterns non e' specificato, default
    # ["*"] (= "tutti i file"). Caso live turn 7580b454: planner chiama
    # find_files({base_path: ...}) per query "quanti file" senza patterns;
    # fallisce ERR_ARG_MISSING e ripiega su list_dirs (top-level only).
    if not patterns:
        patterns = ["*"]
    if not base_path:
        return {"ok": False, "error_code": "ERR_ARG_MISSING",
                "error": _msg("ERR_ARG_MISSING", arg="base_path")}
    if (not isinstance(max_results, int) or isinstance(max_results, bool)
            or max_results < 1):
        return {"ok": False, "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_NOT_POSITIVE_INT",
                              arg="max_results")}
    if not isinstance(max_depth, int) or max_depth < 0:
        return {"ok": False, "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_INVALID", arg="max_depth", reason="must be >= 0")}

    base, alias_note, problem = resolve_search_directory(base_path)
    if problem and problem["error_code"] == "ERR_PATH_NOT_FOUND":
        # Suggerisci cartelle home esistenti: il planner puo' chiedere
        # all'utente quale intendeva, evitando loop_break generico.
        _sugg = _home_dir_suggestions(base.name)
        problem["suggested_paths"] = _sugg
        # §2.11 errore-runtime→form: il path non esiste MA ci sono candidati
        # plausibili → emetti il segnale `disambiguation` (l'executor conosce il
        # dominio: i path home esistenti). Il dispatch lo traduce in form
        # get_inputs; alla scelta ri-esegue la query con base_path=<scelto>.
        if _sugg:
            problem["disambiguation"] = {
                "prompt": f"Il percorso «{base}» non esiste. Quale intendevi?",
                "var": "base_path",
                "options": [{"value": p, "label": p} for p in _sugg],
                "rerun": True,
            }
    if problem:
        return problem

    def name_matches(name: str) -> bool:
        if case_sensitive:
            return any(fnmatch.fnmatchcase(name, p) for p in patterns)
        nlower = name.lower()
        return any(fnmatch.fnmatchcase(nlower, p.lower()) for p in patterns)

    def _entry(path, ftype, _depth, directory_entry):
        if ftype == "other":
            ftype = "file"
        stat_result = directory_entry.stat(follow_symlinks=False)
        if ftype == "file":
            mime = _mime_for(path.name)
            kind = _kind_for(mime)
        elif ftype == "dir":
            mime = ""
            kind = "dir"
        else:
            mime = ""
            kind = "symlink"
        return {
            "path": str(path),
            "name": path.name,
            "type": ftype,
            "mime": mime,
            "kind": kind,
            "size": int(stat_result.st_size),
            "mtime": float(stat_result.st_mtime),
        }

    # `max_results` governa l'output. Il sondaggio interno e' molto piu'
    # ampio e parallelo, cosi' i conteggi ordinari sono completi senza
    # materializzare corpus arbitrariamente grandi.
    scan_cap = max(100 * max_results, max_results + 100000)
    walk = parallel_walk(
        base,
        accept=lambda path, ftype, _depth: (
            name_matches(path.name)
            and (ftype in ("file", "other") or include_dirs)
        ),
        transform=_entry,
        recursive=recursive,
        max_depth=max_depth,
        max_items=scan_cap,
    )
    all_entries = walk.items
    entries = all_entries[:max_results]
    truncated = len(entries) < len(all_entries) or walk.truncated
    failed = [_walk_failure(error.path, error.reason) for error in walk.errors]

    matches = [e["path"] for e in entries]
    out = {
        "ok": True,
        "entries": entries,
        "entry_field_roles": [observed_field("mtime", epoch_seconds=True)],
        "matches": matches,
        "ok_count": len(entries),
        "fail_count": len(failed),
        "failed": failed,
        "metadata": {
            "base_path": str(base),
            "patterns": patterns,
            "recursive": recursive,
            "case_sensitive": case_sensitive,
            "count": len(entries),
            "visited": walk.visited_entries,
            "visited_dirs": walk.visited_dirs,
            "walk_workers": walk.workers,
            "source_complete": walk.source_complete and not failed,
            "truncated": truncated,
            # Se il path originale non esisteva ma e' stato risolto via alias
            # bilingue IT/EN, lo segnaliamo nei metadata (planner + UI).
            **({"alias_resolved": alias_note} if alias_note else {}),
        },
    }
    _apply_skipped_branches(out, failed, entries, base=base)
    if truncated:
        out["truncated"] = True
        out["truncated_what"] = "file"
        out["used"] = len(entries)
        out["cap_field"] = "max_results"
        out["cap_value"] = max_results
        if walk.truncated:
            out["available_at_least"] = len(all_entries)
            out["source_scan_truncated"] = True
        else:
            out["available_total"] = len(all_entries)
    return out


# --- move ------------------------------------------------------------------


def _inside_partition(entry, src_path) -> dict:
    """Where a file sits inside the partition its row names.

    A row produced folder by folder carries `partition`, the folder it was
    found under. `{rel_path}` and `{rel_dir}` are the file and its directory
    relative to that folder, so a destination can keep the sub-folders the
    file came from: two files with the same name in different sub-folders do
    not land on each other. Computed on the real paths (a partition is often
    reached through a link). Absent when the row names no partition or the
    file is not under it: a template that needs them then fails for that
    row, said as any missing field is."""
    partition = entry.get("partition")
    if not isinstance(partition, str) or not partition.strip():
        return {}
    try:
        root = Path(os.path.expanduser(partition)).resolve()
        relative = Path(src_path).resolve().relative_to(root)
    except (OSError, ValueError):
        return {}
    directory = relative.parent.as_posix()
    return {"rel_path": relative.as_posix(),
            "rel_dir": "" if directory == "." else directory}


def _entry_fields(entry, src_path):
    name = entry.get("name") or src_path.name
    if "." in name and not name.startswith("."):
        stem, ext = name.rsplit(".", 1)
    else:
        stem, ext = name, ""
    parent = entry.get("parent") or str(src_path.parent)
    mtime_epoch = entry.get("mtime_epoch")
    if mtime_epoch is None:
        try:
            mtime_epoch = src_path.stat().st_mtime
        except OSError:
            mtime_epoch = 0
    dt = datetime.datetime.fromtimestamp(float(mtime_epoch))
    de = entry.get("date_epoch")
    if de is None:
        date_dt = dt
    else:
        try:
            date_dt = datetime.datetime.fromtimestamp(float(de))
        except (TypeError, ValueError, OSError):
            date_dt = dt
    place = entry.get("place") or "unknown"
    if not isinstance(place, str) or not place.strip():
        place = "unknown"
    # Passthrough dei campi STRINGA extra dell'entry (§2.4): il dst_template
    # può referenziarli (es. entries=[{src, dst}] + "{dst}" — batch restore
    # del reverse remoto, 6/7). I campi calcolati qui sotto NON sono
    # sovrascrivibili (vincono sempre).
    extra = {k: v for k, v in entry.items()
             if isinstance(v, str) and k not in (
                 "path", "name", "stem", "ext", "parent", "place",
                 "rel_path", "rel_dir")}
    return {
        **extra,
        **_inside_partition(entry, src_path),
        "path": str(src_path),
        "name": name,
        "stem": stem,
        "ext": ext,
        "parent": parent,
        "date_year": date_dt.strftime("%Y"),
        "date_yymmdd": date_dt.strftime("%y%m%d"),
        "date_yyyymmdd": date_dt.strftime("%Y%m%d"),
        "place": place,
    }


def _move_destination(template, fields):
    """Render once; an absolute field may start, never be embedded in a path."""
    from string import Formatter
    formatter, destination = Formatter(), ""
    for literal, field, spec, conversion in formatter.parse(template):
        destination += literal
        if field is not None:
            value, _ = formatter.get_field(field, (), fields)
            if destination and isinstance(value, str) and (
                    Path(value).is_absolute() or PureWindowsPath(value).is_absolute()):
                raise ValueError(_msg("MSG_MOVE_CAUSE_ABSOLUTE_TEMPLATE"))
            destination += formatter.format_field(formatter.convert_field(value, conversion),
                                                   formatter.vformat(spec, (), fields))
    return destination


def _move_one(src_path, dst_path, overwrite, parents, copy=False):
    """Esegue lo spostamento (o la COPIA con copy=True); ritorna
    (ok, error, dirs_created). copy=True: src resta (usato dal reverse
    remoto restore_blob_backup — un blob DEDUPLICATO serve più path,
    consumarlo al primo restore rompeva i duplicati; bug live 6/7)."""
    if not src_path.exists():
        return False, f"src not found: {src_path}", []
    if str(dst_path) == str(src_path):
        return False, "src and dst are the same path", []
    if dst_path.exists():
        if not overwrite:
            return False, f"dst already exists (use overwrite=true): {dst_path}", []
        try:
            if dst_path.is_dir() and not dst_path.is_symlink():
                shutil.rmtree(dst_path)
            else:
                dst_path.unlink()
        except OSError as e:
            return False, f"failed to remove existing dst: {e}", []
    dirs_created = []
    if parents:
        ancestors = []
        p = dst_path.parent
        while not p.exists():
            ancestors.append(p)
            p = p.parent
        ancestors.reverse()
        try:
            dst_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            if _write_refused(e):
                return False, f"permission denied creating dst parent (possibly outside allowed scope): {e}", []
            return False, f"os error creating dst parent: {e}", []
        dirs_created = ancestors
    try:
        if copy:
            shutil.copy2(str(src_path), str(dst_path))
        else:
            shutil.move(str(src_path), str(dst_path))
    except OSError as e:
        if _write_refused(e):
            return False, f"permission denied (possibly outside allowed scope): {e}", []
        return False, f"os error: {e}", []
    return True, None, dirs_created


_MOVE_ERROR_CLASSES = {
    "ERR_ARG_INVALID": "invalid_args",
    "ERR_ARG_MISSING": "invalid_args",
    "ERR_TEMPLATE_FAIL": "invalid_args",
    "ERR_AMBIGUOUS_PATH": "ambiguous_input",
    "ERR_PATH_NOT_FOUND": "not_found",
    "ERR_DST_EXISTS": "conflict",
    "ERR_REFUSE_MOVE": "unsafe_target",
    "ERR_PERMISSION_DENIED": "permission_denied",
    "ERR_OP_FAILED": "operation_failed",
}


def _move_error_code(error: str | None) -> str:
    text = str(error or "").lower()
    if text.startswith("src not found:"):
        return "ERR_PATH_NOT_FOUND"
    if text.startswith("dst already exists"):
        return "ERR_DST_EXISTS"
    if text.startswith("src and dst are the same path"):
        return "ERR_REFUSE_MOVE"
    if "permission denied" in text:
        return "ERR_PERMISSION_DENIED"
    return "ERR_OP_FAILED"


# Why one file was not moved, in the person's words and without its path
# (the row carries the paths): rows that failed for the same reason read the
# same, so they can be counted.
_MOVE_CAUSE_KEYS = {
    "ERR_DST_EXISTS": "MSG_MOVE_CAUSE_NAME_TAKEN",
    "ERR_PATH_NOT_FOUND": "MSG_MOVE_CAUSE_GONE",
    "ERR_REFUSE_MOVE": "MSG_MOVE_CAUSE_SAME_PLACE",
    "ERR_PERMISSION_DENIED": "MSG_MOVE_CAUSE_PERMISSION",
}
_MOVE_CAUSES_SHOWN = 3


def _move_cause(error_code: str, detail: str | None) -> str:
    key = _MOVE_CAUSE_KEYS.get(error_code)
    return _msg(key) if key else _msg("ERR_OP_FAILED", reason=str(detail or ""))


def _not_moved_text(done: int, failed: list, *, copied: bool) -> str:
    """How many were not moved and why, the commonest reasons first."""
    counts: dict[str, int] = {}
    for row in failed:
        text = str(row.get("error") or "").strip().rstrip(".") if isinstance(row, dict) else ""
        text = text or _msg("ERR_OP_FAILED", reason="").strip().rstrip(".: ")
        counts[text] = counts.get(text, 0) + 1
    ranked = sorted(counts.items(), key=lambda item: -item[1])
    shown, rest = ranked[:_MOVE_CAUSES_SHOWN], ranked[_MOVE_CAUSES_SHOWN:]
    if len(ranked) == 1:
        reasons = shown[0][0]
    else:
        reasons = "; ".join(f"{text} ({count})" for text, count in shown)
        if rest:
            reasons += f"; {_msg('MSG_MOVE_CAUSE_OTHERS')} ({sum(count for _text, count in rest)})"
    return _msg("MSG_MOVE_NOT_COPIED" if copied else "MSG_MOVE_NOT_MOVED",
                n=len(failed), total=done + len(failed), reasons=reasons)


def _move_failure(error_code: str, error: str) -> dict:
    return {
        "ok": False,
        "ok_count": 0,
        "fail_count": 0,
        "results": [],
        "dirs_created": [],
        "failed": [],
        "error_class": _MOVE_ERROR_CLASSES.get(error_code, "operation_failed"),
        "error_code": error_code,
        "error": error,
    }


def _move_alias_failure(payload: dict, *, prefix: str) -> dict:
    error_code = str(payload.get("error_code") or "ERR_AMBIGUOUS_PATH")
    if error_code == "ERR_PERMISSION_DENIED":
        return {**_move_failure(error_code, payload["error"]), "path": payload["path"]}
    error = f"{prefix}{payload.get('error') or ''}"
    out = _move_failure(error_code, error)
    for key in ("candidates", "input_path", "hint"):
        if key in payload:
            out[key] = payload[key]
    return out


def _move_result(results: list, failed: list, *, copied: bool = False, **extra) -> dict:
    out = vector_result(results, failed, entry_key="results")
    out.update(extra)
    if failed:
        primary = failed[0]
        error_code = primary.get("error_code") or "ERR_OP_FAILED"
        out.update({
            "error_class": _MOVE_ERROR_CLASSES.get(
                error_code, "operation_failed"),
            "error_code": error_code,
            "error": _not_moved_text(len(results), failed, copied=copied),
        })
    return out


def move(args: dict) -> dict:
    """Sposta/rinomina entries (vettoriale). Args: entries, dst_template, ..."""
    if not isinstance(args, dict):
        return _move_failure(
            "ERR_ARG_INVALID",
            _msg("ERR_ARG_INVALID", arg="args", reason="must be an object"),
        )
    entries = args.get("entries")
    dst_template = args.get("dst_template")
    overwrite = bool(args.get("overwrite", False))
    parents = bool(args.get("parents", True))
    allow_dirs = bool(args.get("allow_dirs", False))
    allow_system = bool(args.get("allow_system", False))
    copy_mode = bool(args.get("copy", False))

    if entries is None or not isinstance(entries, list):
        return _move_failure(
            "ERR_ARG_INVALID",
            _msg("ERR_ARG_INVALID", arg="entries", reason="must be a list"),
        )
    if not dst_template or not isinstance(dst_template, str):
        return _move_failure(
            "ERR_ARG_INVALID",
            _msg("ERR_ARG_INVALID", arg="dst_template", reason="must be a string"),
        )

    # D.3: pre-check ambiguita' alias bilingue su tutti src + dst_template
    # parent. Se anche solo UN path e' ambiguo, fail globale (move never
    # implicit delete: meglio non muovere nessuno che muovere quello
    # sbagliato). Skip se dst_template ha placeholder ({...}).
    if "{" not in dst_template:
        ambig_dst = _check_mutating_path_ambiguity(
            dst_template, target_must_exist=False)
        if ambig_dst is not None:
            return _move_alias_failure(
                ambig_dst, prefix="dst_template ambiguo: ")
    for i, entry in enumerate(entries[:50]):  # cap pre-check a 50
        if not isinstance(entry, dict):
            continue
        src_arg = entry.get("path") or entry.get("src")
        if not src_arg or not isinstance(src_arg, str):
            continue
        ambig_src = _check_mutating_path_ambiguity(
            src_arg, target_must_exist=True)
        if ambig_src is not None:
            return _move_alias_failure(
                ambig_src,
                prefix=f"src[{i}] '{src_arg}' ambiguo: ",
            )

    results = []
    failed = []
    all_dirs_created = set()
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            failed.append({"index": i, "error_code": "ERR_ARG_INVALID",
                           "error": _msg("ERR_ARG_INVALID", arg=f"entries[{i}]", reason="must be a dict")})
            continue
        src_arg = entry.get("path") or entry.get("src")
        if not src_arg or not isinstance(src_arg, str):
            failed.append({"index": i, "error_code": "ERR_ARG_MISSING",
                           "error": _msg("ERR_ARG_MISSING", arg=f"entries[{i}].path (o 'src')")})
            continue
        src_path = Path(os.path.expanduser(src_arg)).resolve()
        kind = entry.get("kind") or ""
        if not allow_dirs and (kind == "dir" or src_path.is_dir()):
            failed.append({"index": i, "src": str(src_path),
                           "error_code": "ERR_REFUSE_MOVE",
                           "error": _msg("ERR_REFUSE_MOVE", path=str(src_path),
                                          reason="directory (passa allow_dirs=true o filtra prima con filter_entries)")})
            continue
        if not allow_system and is_system_file(src_path.name):
            failed.append({"index": i, "src": str(src_path),
                           "error_code": "ERR_REFUSE_MOVE",
                           "error": _msg("ERR_REFUSE_MOVE", path=str(src_path),
                                          reason=f"system file '{src_path.name}' (passa allow_system=true o filtra prima)")})
            continue
        try:
            fields = _entry_fields(entry, src_path)
            dst_str = _move_destination(dst_template, fields)
        except KeyError as e:
            failed.append({"index": i, "src": str(src_path),
                           "error_code": "ERR_TEMPLATE_FAIL",
                           "error": _msg("ERR_TEMPLATE_FAIL", stage="placeholder", reason=str(e))})
            continue
        except Exception as e:
            failed.append({"index": i, "src": str(src_path),
                           "error_code": "ERR_TEMPLATE_FAIL",
                           "error": _msg("ERR_TEMPLATE_FAIL", stage="render", reason=str(e))})
            continue
        dst_path = Path(os.path.expanduser(dst_str)).resolve()
        prev_blob_path = None
        if overwrite and dst_path.exists() and dst_path != src_path:
            if dst_path.is_symlink() or not dst_path.is_file():
                failed.append({
                    "index": i,
                    "src": str(src_path),
                    "dst": str(dst_path),
                    "error_code": "ERR_UNDO_BACKUP_FAILED",
                    "error": _msg(
                        "ERR_OP_FAILED",
                        reason="overwrite of a non-regular destination is not reversible",
                    ),
                })
                continue
            try:
                prev_blob_path = backup_file_for_undo(dst_path)
            except OSError as exc:
                failed.append({
                    "index": i,
                    "src": str(src_path),
                    "dst": str(dst_path),
                    "error_code": "ERR_UNDO_BACKUP_FAILED",
                    "error": _msg("ERR_OP_FAILED", reason=str(exc)),
                })
                continue
        ok, err, dirs_created = _move_one(src_path, dst_path, overwrite,
                                          parents, copy=copy_mode)
        if ok:
            row = {"src": str(src_path), "dst": str(dst_path)}
            if prev_blob_path:
                # After swap_src_dst restores the source, this path is where
                # restore_blob_backup must put the clobbered destination.
                row["path"] = str(dst_path)
                row["prev_blob_path"] = prev_blob_path
            results.append(row)
            for d in dirs_created:
                all_dirs_created.add(str(d))
        else:
            restore_file_from_undo_backup(dst_path, prev_blob_path)
            failed.append({
                "index": i,
                "src": str(src_path),
                "dst": str(dst_path),
                "error_code": _move_error_code(err),
                "error": _move_cause(_move_error_code(err), err),
            })

    dirs_created_list = sorted(all_dirs_created, key=lambda p: p.count("/"), reverse=True)

    return _move_result(results, failed, copied=copy_mode,
                        dirs_created=dirs_created_list)


def reverse_move(plan, results):
    """Undo multistage di move(): sposta dst→src + rimuove dir create vuote."""
    if not isinstance(plan, dict) or not isinstance(results, dict):
        return _move_failure(
            "ERR_ARG_INVALID",
            _msg("ERR_ARG_INVALID", arg="plan/results", reason="must be objects"),
        )
    pairs = (results or {}).get("results") or []
    dirs_created = (results or {}).get("dirs_created") or []
    if not isinstance(pairs, list) or not isinstance(dirs_created, list):
        return _move_failure(
            "ERR_ARG_INVALID",
            _msg(
                "ERR_ARG_INVALID", arg="results",
                reason="results and dirs_created must be lists",
            ),
        )
    out_results, failed = [], []

    for i, p in enumerate(pairs):
        if (not isinstance(p, dict) or not isinstance(p.get("src"), str)
                or not isinstance(p.get("dst"), str)):
            failed.append({
                "index": i,
                "error_code": "ERR_ARG_INVALID",
                "error": _msg(
                    "ERR_ARG_INVALID", arg=f"results[{i}]",
                    reason="src and dst strings are required",
                ),
            })
            continue
        src_now = Path(p["dst"])
        dst_back = Path(p["src"])
        ok, err, _ = _move_one(src_now, dst_back, overwrite=False, parents=True)
        if ok:
            out_results.append({"src": str(src_now), "dst": str(dst_back)})
        else:
            failed.append({
                "index": i,
                "src": str(src_now),
                "dst": str(dst_back),
                "error_code": _move_error_code(err),
                "error": _move_cause(_move_error_code(err), err),
            })

    dirs_removed = []
    dirs_kept = []
    sorted_dirs = sorted(dirs_created, key=lambda p: p.count("/"), reverse=True)
    for d_str in sorted_dirs:
        d = Path(d_str)
        if not d.exists():
            continue
        if not d.is_dir():
            continue
        try:
            if not any(d.iterdir()):
                d.rmdir()
                dirs_removed.append(str(d))
            else:
                dirs_kept.append(str(d))
        except OSError:
            dirs_kept.append(str(d))

    return _move_result(
        out_results,
        failed,
        dirs_created=[],
        dirs_removed=dirs_removed,
        dirs_kept=dirs_kept,
    )


# --- find_dirs -------------------------------------------------------------


def find_dirs(args: dict) -> dict:
    """Walk ricorsivo dell'albero di directory con metadati aggregati."""
    base_path = args.get("base_path")
    recursive = args.get("recursive", True)
    max_depth = args.get("max_depth", 10)
    max_results = args.get("max_results", 1000)
    include_hidden = bool(args.get("include_hidden", False))

    if not base_path:
        return {"ok": False, "error_code": "ERR_ARG_MISSING",
                "error": _msg("ERR_ARG_MISSING", arg="base_path")}
    if (not isinstance(max_results, int) or isinstance(max_results, bool)
            or max_results < 1):
        return {"ok": False, "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_NOT_POSITIVE_INT",
                              arg="max_results")}
    if not isinstance(max_depth, int) or max_depth < 0:
        return {"ok": False, "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_INVALID", arg="max_depth", reason="must be >= 0")}

    base, alias_note, problem = resolve_search_directory(base_path)
    if problem and problem["error_code"] == "ERR_PATH_NOT_FOUND":
        # Suggerisci cartelle home esistenti: il planner puo' chiedere
        # all'utente quale intendeva, evitando loop_break generico.
        problem["suggested_paths"] = _home_dir_suggestions(base.name)
    if problem:
        return problem

    def _scan_dir(d: Path) -> tuple[dict | None, str | None]:
        try:
            file_count = 0
            total_bytes = 0
            size_min: int | None = None
            size_max: int | None = None
            for child in d.iterdir():
                if not include_hidden and child.name.startswith("."):
                    continue
                try:
                    if child.is_symlink():
                        continue
                    if child.is_file():
                        file_count += 1
                        s = child.stat().st_size
                        total_bytes += s
                        if size_min is None or s < size_min:
                            size_min = s
                        if size_max is None or s > size_max:
                            size_max = s
                except OSError:
                    continue
            try:
                mt = d.stat().st_mtime
            except OSError:
                mt = 0.0
            return ({
                "path": str(d),
                "name": d.name,
                "file_count": file_count,
                "total_bytes": total_bytes,
                "size_min": size_min if size_min is not None else 0,
                "size_max": size_max if size_max is not None else 0,
                "mtime": float(mt),
            }, None)
        except PermissionError:
            return None, "permission_denied"
        except OSError as exc:
            return None, str(exc) or type(exc).__name__

    # La base NON e' una "directory IN base" (e' il contenitore della ricerca):
    # ne misuriamo i file diretti SOLO per l'aggregato file_count_total, ma non
    # entra in `entries`. recursive=false → figli immediati (iterdir);
    # recursive=true → tutti i discendenti (rglob). Bug 31/5/2026: prima la base
    # era l'unica entry con recursive=false → "quante directory in /etc" = 1.
    scan_cap = max(100 * max_results, max_results + 100000)
    walk = parallel_walk(
        base,
        accept=lambda path, kind, _depth: (
            kind == "dir"
            and (include_hidden or not path.name.startswith("."))
        ),
        transform=lambda path, _kind, _depth, _entry: path,
        descend=lambda path, _depth: (
            include_hidden or not path.name.startswith(".")),
        recursive=recursive,
        max_depth=max_depth,
        max_items=scan_cap,
    )
    directory_paths = walk.items
    scanned = parallel_map_ordered([base, *directory_paths], _scan_dir)
    base_entry = scanned[0][0] if scanned else None
    base_file_count = int((base_entry or {}).get("file_count", 0) or 0)
    all_entries = [entry for entry, _reason in scanned[1:]
                   if entry is not None]
    entries = all_entries[:max_results]
    truncated = len(entries) < len(all_entries) or walk.truncated
    failed = [_walk_failure(error.path, error.reason) for error in walk.errors]
    for path, (_entry, reason) in zip([base, *directory_paths], scanned):
        if reason:
            failed.append(_walk_failure(path, reason))

    matches = [e["path"] for e in entries]
    # Aggregati anti-confusione (turn af6447da 22/5/2026): il LLM ha letto
    # `count` di find_dirs come "count file" e ha risposto "858 file" quando
    # erano 858 directories. Aggiungo nomi non ambigui:
    # - count_dirs = numero di directory trovate
    # - file_count_total = somma dei file diretti su tutte le dirs (= numero
    #   totale di file ricorsivo sotto base_path, senza dover lanciare anche
    #   find_files).
    count_dirs = len(entries)
    available_dirs = len(all_entries)
    file_count_total = base_file_count + sum(
        int(entry.get("file_count", 0) or 0) for entry in all_entries)
    out = {
        "ok": True,
        "entries": entries,
        "matches": matches,
        "ok_count": len(entries),
        "fail_count": len(failed),
        "failed": failed,
        "metadata": {
            "base_path": str(base),
            "recursive": recursive,
            "include_hidden": include_hidden,
            "count": count_dirs,            # legacy, ambiguo
            "count_dirs": count_dirs,        # esplicito
            "available_dirs": available_dirs,
            "file_count_total": file_count_total,
            "visited_dirs": walk.visited_dirs,
            "walk_workers": walk.workers,
            "source_complete": walk.source_complete and not failed,
            "truncated": truncated,
            **({"alias_resolved": alias_note} if alias_note else {}),
        },
    }
    _apply_skipped_branches(out, failed, entries, base=base)
    if truncated:
        out["truncated"] = True
        out["truncated_what"] = "directory"
        out["used"] = len(entries)
        out["cap_field"] = "max_results"
        out["cap_value"] = max_results
        if walk.truncated:
            out["available_at_least"] = available_dirs
            out["source_scan_truncated"] = True
        else:
            out["available_total"] = available_dirs
    return out


# --- create_dirs -----------------------------------------------------------


def _dir_vector_result(results, failed):
    out = {
        "ok": len(failed) == 0,
        "ok_count": len(results),
        "fail_count": len(failed),
        "results": results,
        "failed": failed,
    }
    if results and failed:
        out["partial"] = True
    if failed:
        primary = failed[0]
        code = primary.get("error_code") or "ERR_DIR_OP_FAILED"
        out.update({
            "error_class": (
                "invalid_input" if code == "ERR_ARG_INVALID"
                else "ambiguous_input" if code == "ERR_AMBIGUOUS_PATH"
                else "permission_denied" if code == "ERR_PERMISSION_DENIED"
                else "operation_failed"
            ),
            "error_code": code,
            "error": primary.get("error") or _msg(
                "ERR_DIR_OP_FAILED", op="directory", path=str(
                    primary.get("path") or "?"), reason="operation failed"),
        })
        if code == "ERR_PERMISSION_DENIED":
            out["path"] = primary["path"]
    return out


def _create_one(path_arg, parents, exist_ok, mode):
    target = path_arg
    try:
        target = _normalize_input_path(path_arg)
        pre_existed = target.exists()
        kwargs = {"parents": bool(parents), "exist_ok": bool(exist_ok)}
        if mode is not None:
            kwargs["mode"] = mode
        target.mkdir(**kwargs)
    except FileExistsError:
        return False, str(target), f"path already exists and is not a directory: {target}", False
    except FileNotFoundError as e:
        return False, str(target), f"missing parent (use parents=true to auto-create): {e}", False
    except PermissionError:
        return False, str(target), _walk_failure(target, "permission_denied"), False
    except OSError as e:
        if _write_refused(e):
            return False, str(target), f"permission denied (possibly outside allowed scope): {e}", False
        return False, str(target), f"os error: {e}", False
    created = (not pre_existed)
    try:
        st = target.stat()
        return True, str(target), oct(st.st_mode & 0o777), created
    except OSError:
        return True, str(target), None, created


def _paths_from_rows(entries, template):
    """The distinct paths a template takes on the rows, in first-seen order.

    Returns (paths, None) or (None, the failure to report). A row on which a
    field of the template is missing or empty is a failure, never a folder
    created at a place the plan did not mean."""
    if not isinstance(template, str) or not template.strip():
        return None, {"index": 0, "path": None, "error_code": "ERR_ARG_INVALID",
                      "error": _msg("ERR_ARG_NOT_NONEMPTY_STRING", arg="path_template")}
    if not isinstance(entries, list):
        return None, {"index": 0, "path": None, "error_code": "ERR_ARG_INVALID",
                      "error": _msg("ERR_ARG_NOT_LIST", arg="entries")}
    import string

    try:
        wanted = [name for _text, name, _spec, _conv
                  in string.Formatter().parse(template) if name]
    except ValueError:
        return None, {"index": 0, "path": None, "error_code": "ERR_TEMPLATE_FAIL",
                      "error": _msg("ERR_ROW_PATH_TEMPLATE", template=template)}
    paths: dict[str, None] = {}
    for index, entry in enumerate(entries):
        fields = {key: value for key, value in entry.items()
                  if isinstance(value, str)} if isinstance(entry, dict) else {}
        missing = [name for name in wanted if not fields.get(name)]
        if missing:
            return None, {
                "index": index, "path": None, "error_code": "ERR_TEMPLATE_FAIL",
                "error": _msg("ERR_ROW_PATH_FIELD", row=index + 1,
                              fields=", ".join(missing))}
        try:
            paths.setdefault(template.format(**fields))
        except (ValueError, IndexError, KeyError):
            return None, {
                "index": index, "path": None, "error_code": "ERR_TEMPLATE_FAIL",
                "error": _msg("ERR_ROW_PATH_TEMPLATE", template=template)}
    return list(paths), None


def create_dirs(args: dict) -> dict:
    """Crea directory (vettoriale). Args: paths, parents, exist_ok, mode."""
    paths = args.get("paths")
    parents = args.get("parents", True)
    exist_ok = args.get("exist_ok", True)
    mode = args.get("mode")

    template = args.get("path_template")
    if paths is None and template is None and args.get("entries") is not None:
        # Rows without a template name what exists, not what to create.
        return _dir_vector_result([], [{
            "index": 0, "path": None, "error_code": "ERR_ARG_MISSING",
            "error": _msg("ERR_ARG_MISSING", arg="path_template")}])
    if paths is None and template is not None:
        # One folder for each different value the template takes on the rows:
        # «a folder inside the folder of each row» without the plan having to
        # spell the folders out.
        paths, problem = _paths_from_rows(args.get("entries"), template)
        if problem is not None:
            return _dir_vector_result([], [problem])

    if paths is None or not isinstance(paths, list):
        return _dir_vector_result([], [{
            "index": 0, "path": paths, "error_code": "ERR_ARG_INVALID",
            "error": _msg("ERR_ARG_INVALID", arg="paths",
                          reason="must be a list"),
        }])
    if mode is not None:
        if not isinstance(mode, int) or not (0 <= mode <= 0o777):
            return _dir_vector_result([], [{
                "index": 0, "path": None, "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_INVALID", arg="mode",
                              reason="must be an integer in 0..0o777"),
            }])

    results = []
    failed = []
    for i, p in enumerate(paths):
        if not isinstance(p, str) or not p:
            failed.append({"index": i, "path": p, "error_code": "ERR_ARG_INVALID",
                           "error": _msg("ERR_ARG_INVALID", arg="path", reason="must be a non-empty string")})
            continue
        # D.3: ambiguita' alias bilingue su parent → ERR_AMBIGUOUS_PATH.
        ambig = _check_mutating_path_ambiguity(p, target_must_exist=False)
        if ambig is not None:
            failed.append({"index": i, "path": p, **ambig})
            continue
        ok, target, info, created = _create_one(p, parents, exist_ok, mode)
        if ok:
            entry = {"path": target, "created": created}
            if info:
                entry["mode_octal"] = info
            if created:
                # The undo removes only this very folder (kept out of the
                # person's tables by the leading `_`).
                try:
                    made = os.stat(target, follow_symlinks=False)
                    entry["_identity"] = [made.st_dev, made.st_ino]
                except OSError:
                    pass
            results.append(entry)
        else:
            failure = info if isinstance(info, dict) else {"error_code": "ERR_DIR_OP_FAILED", "error": info}
            failed.append({"index": i, "path": target, **failure})

    return _dir_vector_result(results, failed)


def reverse_create_dirs(plan, results):
    """Undo: rimuove le dir create dal forward (created=true), solo se vuote."""
    entries = (results or {}).get("results") or []
    out_results, failed = [], []
    candidates = [e for e in entries if e.get("created")]
    candidates.sort(key=lambda e: len(e["path"]), reverse=True)
    for i, entry in enumerate(candidates):
        path = Path(entry["path"])
        problem = directory_problem(path)
        if problem:
            failed.append({"index": i, "path": str(path), **problem})
            continue
        try:
            children = list(path.iterdir())
        except PermissionError:
            failed.append({"index": i, **_walk_failure(path, "permission_denied")})
            continue
        except OSError as e:
            failed.append({"index": i, "path": str(path),
                           "error_code": "ERR_DIR_OP_FAILED",
                           "error": _msg("ERR_DIR_OP_FAILED", op="list", path=str(path), reason=str(e))})
            continue
        if children:
            failed.append({"index": i, "path": str(path),
                           "error_code": "ERR_DIR_OP_FAILED",
                           "error": _msg("ERR_DIR_OP_FAILED", op="rmdir", path=str(path),
                                          reason=f"directory non vuota ({len(children)} items): no auto-remove")})
            continue
        try:
            path.rmdir()
            out_results.append({"path": str(path), "removed": True})
        except PermissionError:
            failed.append({"index": i, **_walk_failure(path, "permission_denied")})
        except OSError as e:
            failed.append({"index": i, "path": str(path),
                           "error_code": "ERR_DIR_OP_FAILED",
                           "error": _msg("ERR_DIR_OP_FAILED", op="rmdir", path=str(path), reason=str(e))})
    return _dir_vector_result(out_results, failed)


# --- delete_dirs -----------------------------------------------------------


def _remove_one(path_arg, force, *, empty_only=False):
    target = Path(os.path.expanduser(path_arg))
    try:
        target = target.resolve()
        problem = directory_problem(target)
        if problem is not None:
            return False, str(target), problem
        children = list(target.iterdir())
    except PermissionError:
        return False, str(target), _walk_failure(target, "permission_denied")
    except OSError as e:
        return False, str(target), f"cannot list: {e}"
    if children and not force:
        if empty_only:
            return False, str(target), {"skip_reason": "not_empty"}
        return False, str(target), f"directory not empty ({len(children)} items); use force=true for recursive remove"
    # An empty directory has no payload to retain.  Its application-visible
    # state is captured before rmdir so that the signed executor can recreate
    # it without guessing from the original query.  Recursive removal is
    # classified separately because this receipt cannot restore descendants.
    try:
        before = os.stat(target, follow_symlinks=False)
    except PermissionError:
        return False, str(target), _walk_failure(target, "permission_denied")
    except OSError as e:
        return False, str(target), f"cannot stat: {e}"
    receipt = None
    if not children:
        receipt = {
            "path": str(target),
            "mode": stat.S_IMODE(before.st_mode),
            "atime_ns": int(before.st_atime_ns),
            "mtime_ns": int(before.st_mtime_ns),
        }
    try:
        if force and children:
            shutil.rmtree(target)
        else:
            target.rmdir()
    except PermissionError:
        return False, str(target), _walk_failure(target, "permission_denied")
    except OSError as e:
        if empty_only and e.errno in {errno.ENOTEMPTY, errno.EEXIST}:
            return False, str(target), {"skip_reason": "not_empty"}
        if _write_refused(e):
            return False, str(target), f"permission denied (possibly outside allowed scope): {e}"
        return False, str(target), f"os error: {e}"
    return True, str(target), receipt


def _file_revision(value: os.stat_result) -> tuple[int, int, int, int, int]:
    """Identity and content-change signals used by destructive operations."""
    return (
        int(value.st_dev), int(value.st_ino), int(value.st_size),
        int(value.st_mtime_ns), int(value.st_ctime_ns),
    )


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _backup_delete_blob(path: Path, blob_dir: Path) -> tuple[Path, str, os.stat_result]:
    """Create or verify an immutable content-addressed backup before unlink."""
    initial = os.lstat(path)
    if not stat.S_ISREG(initial.st_mode):
        raise OSError("source is no longer a regular file")
    blob_dir.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with path.open("rb") as source:
            opened = os.fstat(source.fileno())
            if _file_revision(opened) != _file_revision(initial):
                raise OSError("source changed before backup")
            fd, temporary_name = tempfile.mkstemp(
                prefix=".metnos-blob-", dir=str(blob_dir))
            temporary = Path(temporary_name)
            digest = hashlib.sha256()
            with os.fdopen(fd, "wb") as destination:
                for chunk in iter(lambda: source.read(65536), b""):
                    digest.update(chunk)
                    destination.write(chunk)
                destination.flush()
                os.fsync(destination.fileno())
            after_read = os.fstat(source.fileno())
            if _file_revision(after_read) != _file_revision(opened):
                raise OSError("source changed while backup was being created")

        blob_sha256 = digest.hexdigest()
        blob_path = blob_dir / f"{blob_sha256}.bin"
        try:
            os.link(temporary, blob_path)
        except FileExistsError:
            if _sha256_path(blob_path) != blob_sha256:
                raise OSError("existing backup blob failed integrity check")
        return blob_path, blob_sha256, after_read
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


_DELETE_ERROR_CLASSES = {
    "ERR_ARG_INVALID": "invalid_args",
    "ERR_PATH_NOT_FOUND": "not_found",
    "ERR_PATH_WRONG_TYPE": "wrong_type",
    "ERR_REFUSE_MOVE": "forbidden",
    "ERR_OP_FAILED": "io_error",
}


def _delete_failure(error_code: str, error: str, *,
                    error_class: str | None = None) -> dict:
    """Return the stable terminal envelope required by the executor standard."""
    return {
        "ok": False,
        "ok_count": 0,
        "fail_count": 0,
        "results": [],
        "failed": [],
        "error_class": error_class or _DELETE_ERROR_CLASSES.get(
            error_code, "unknown"),
        "error_code": error_code,
        "error": error,
    }


def delete_files(args: dict) -> dict:
    """Rimuove file (vettoriale, NON directory). Args: paths.

    Reversibile §2.3: ogni file rimosso viene backupped come blob in
    `<METNOS_HISTORY_DIR>/<METNOS_TURN_ID>/blob/<sha256>.bin` PRIMA
    dell'unlink. Il runtime usa `restore_blob_backup` per ripristinare.

    Safety §2.9: rifiuta paths fuori dallo scope di scrittura, rifiuta
    directory (richiede `delete_dirs` esplicito), rifiuta system files
    (override via `allow_system=true` non ancora supportato qui).

    Best-effort §7.4: ogni path e' indipendente, una failure non blocca
    le altre.
    """
    if not isinstance(args, dict):
        return _delete_failure(
            "ERR_ARG_INVALID",
            _msg("ERR_ARG_INVALID", arg="args", reason="must be an object"),
            error_class="invalid_args",
        )
    paths = args.get("paths")
    if paths is None or not isinstance(paths, list):
        return _delete_failure(
            "ERR_ARG_INVALID",
            _msg("ERR_ARG_INVALID", arg="paths", reason="must be a list"),
            error_class="invalid_args",
        )

    # Storage blob: tracciamento turn per reverse pattern §2.3.
    history_dir = os.environ.get("METNOS_HISTORY_DIR") or str(
        _C.PATH_USER_DATA / "_history")
    turn_id = os.environ.get("METNOS_TURN_ID") or "no_turn"
    blob_dir = Path(history_dir) / turn_id / "blob"

    # §2.4 dominio APERTO: tolleranza wildcard (l'LLM tende ai glob, es.
    # paths=["/tmp/dir/*"]). Espansione a SOLI file regolari — mai directory
    # implicite (§2.9). 0 match → resta il path glob e fallisce a valle con
    # ERR_PATH_NOT_FOUND onesto.
    import glob as _glob
    expanded = []
    for p in paths:
        if isinstance(p, str) and any(c in p for c in "*?["):
            hits = sorted(
                m for m in _glob.glob(os.path.expanduser(p))
                if Path(m).is_file())
            expanded.extend(hits or [p])
        else:
            expanded.append(p)
    paths = expanded

    results = []
    failed = []
    for i, p in enumerate(paths):
        if not isinstance(p, str) or not p:
            item = {"index": i, "error_code": "ERR_ARG_INVALID",
                    "error": _msg("ERR_ARG_INVALID", arg="path",
                                  reason="must be a non-empty string")}
            if isinstance(p, str):
                item["path"] = p
            failed.append(item)
            continue
        # D.3: ambiguita' alias bilingue (delete = target must exist).
        ambig = _check_mutating_path_ambiguity(p, target_must_exist=True)
        if ambig is not None:
            failed.append({"index": i, "path": p, **ambig})
            continue
        try:
            abs_path = Path(os.path.abspath(os.path.expanduser(p)))
        except OSError as e:
            failed.append({"index": i, "path": p, "error_code": "ERR_OP_FAILED",
                           "error": _msg("ERR_OP_FAILED", reason=f"path resolve: {e}")})
            continue
        if abs_path.is_symlink():
            failed.append({"index": i, "path": str(abs_path),
                           "error_code": "ERR_PATH_WRONG_TYPE",
                           "expected": "regular_file", "actual": "symlink",
                           "error": _msg("ERR_PATH_WRONG_TYPE",
                                          expected="regular file", actual="symlink",
                                          path=str(abs_path))})
            continue
        if not abs_path.exists():
            failed.append({"index": i, "path": str(abs_path),
                           "error_code": "ERR_PATH_NOT_FOUND",
                           "error": _msg("ERR_PATH_NOT_FOUND", path=str(abs_path))})
            continue
        if abs_path.is_dir():
            # `expected`/`actual` STRUTTURATI oltre al testo: il recovery
            # deterministico (§7.9, mai regex su error multi-lingua) li usa
            # per riconoscere "directory passata a un consumer di file".
            failed.append({"index": i, "path": str(abs_path),
                           "error_code": "ERR_PATH_WRONG_TYPE",
                           "expected": "file", "actual": "directory",
                           "error": _msg("ERR_PATH_WRONG_TYPE",
                                          expected="file", actual="directory", path=str(abs_path))})
            continue
        if not abs_path.is_file():
            failed.append({"index": i, "path": str(abs_path),
                           "error_code": "ERR_PATH_WRONG_TYPE",
                           "expected": "file", "actual": "special",
                           "error": _msg("ERR_PATH_WRONG_TYPE",
                                          expected="file", actual="special", path=str(abs_path))})
            continue
        # Safety net: rifiuta system file (whitelisting platform_policy).
        try:
            if is_system_file(abs_path.name):
                failed.append({"index": i, "path": str(abs_path),
                               "error_code": "ERR_REFUSE_MOVE",
                               "error": _msg("ERR_REFUSE_MOVE", path=str(abs_path),
                                              reason="system file (no allow_system override)")})
                continue
        except Exception:
            pass
        # Backup atomico e verificato prima di qualunque unlink.
        try:
            blob_path, blob_sha256, backed_up_revision = _backup_delete_blob(
                abs_path, blob_dir)
        except OSError as e:
            failed.append({"index": i, "path": str(abs_path),
                           "error_code": "ERR_OP_FAILED",
                           "error": _msg("ERR_OP_FAILED", reason=f"backup blob: {e}")})
            continue
        # Unlink dopo backup confermato (§2.9 spirit).
        try:
            current = os.lstat(abs_path)
            if _file_revision(current) != _file_revision(backed_up_revision):
                raise OSError("source changed after backup; deletion refused")
            abs_path.unlink()
        except OSError as e:
            failed.append({"index": i, "path": str(abs_path),
                           "error_code": "ERR_OP_FAILED",
                           "error": _msg("ERR_OP_FAILED", reason=f"unlink: {e}")})
            continue
        results.append({
            "path": str(abs_path), "removed": True,
            "blob_path": str(blob_path), "blob_sha256": blob_sha256,
            "restore_mode": "create",
            "mode": stat.S_IMODE(backed_up_revision.st_mode),
            "mtime_ns": int(backed_up_revision.st_mtime_ns),
            "atime_ns": int(backed_up_revision.st_atime_ns),
        })

    out = vector_result(results, failed, entry_key="results")
    if results:
        # Select only the local reverse branch within the manifest ceiling.
        # Provider-backed deletion records their own JIT reverse metadata.
        out["_undo"] = {
            "reverse_pattern": "restore_blob_backup",
            "scope": {"client": "local"},
        }
    if failed and not results:
        primary = failed[0]
        error_code = primary.get("error_code") or "ERR_OP_FAILED"
        out.update({
            "error_class": primary.get("error_class") or _DELETE_ERROR_CLASSES.get(
                error_code, "unknown"),
            "error_code": error_code,
            "error": primary.get("error") or _msg(
                "ERR_OP_FAILED", reason="file deletion failed"),
        })
        if error_code == "ERR_PERMISSION_DENIED":
            out["path"] = primary["path"]
    return out


def empty_removal_feedback(out, *, already_nonempty=0):
    removed = out["ok_count"]
    not_empty = out["not_empty_count"] + already_nonempty
    unexpanded = out["unexpanded_count"]
    out["not_empty_count"] = not_empty
    if not out["fail_count"] or removed or not_empty or unexpanded:
        removed_key = "MSG_EMPTY_FOLDERS_REMOVED_ONE" if removed == 1 else "MSG_EMPTY_FOLDERS_REMOVED"
        kept_key = "MSG_EMPTY_FOLDERS_KEPT_ONE" if not_empty == 1 else "MSG_EMPTY_FOLDERS_KEPT"
        text = _msg(removed_key, n=removed) + " " + _msg(kept_key, n=not_empty)
        if unexpanded:
            text += " " + _msg("MSG_EMPTY_FOLDERS_UNEXPANDED", n=unexpanded)
        if out["fail_count"]:
            text += " " + out["error"]
        out["final_message_hint"] = text
    return out


def delete_dirs(args: dict) -> dict:
    """Rimuove directory (vettoriale). Args: paths, force."""
    paths = args.get("paths")
    empty_only = args.get("empty_only") is True
    force = bool(args.get("force", False)) and not empty_only

    if paths is None or not isinstance(paths, list):
        return _dir_vector_result([], [{
            "index": 0, "path": paths, "error_code": "ERR_ARG_INVALID",
            "error": _msg("ERR_ARG_INVALID", arg="paths",
                          reason="must be a list"),
        }])

    results = []
    failed = []
    receipts = []
    irreversible_effect = False
    not_empty = unexpanded = 0
    for i, p in enumerate(paths):
        if not isinstance(p, str) or not p:
            failed.append({"index": i, "path": p, "error_code": "ERR_ARG_INVALID",
                           "error": _msg("ERR_ARG_INVALID", arg="path", reason="must be a non-empty string")})
            continue
        if empty_only and any(mark in ntpath.splitdrive(p)[1] for mark in "*?"):
            unexpanded += 1
            continue
        # D.3: ambiguita' alias bilingue (delete_dirs = target must exist).
        # Rischio massimo: cancellare 33578 file NAS quando si voleva 116 in ~/images.
        ambig = _check_mutating_path_ambiguity(p, target_must_exist=True)
        if ambig is not None:
            failed.append({"index": i, "path": p, **ambig})
            continue
        ok, target, info = _remove_one(p, force, empty_only=empty_only)
        if ok:
            results.append({"path": target, "removed": True})
            if isinstance(info, dict):
                receipts.append(info)
            else:
                irreversible_effect = True
        elif isinstance(info, dict) and info.get("skip_reason") == "not_empty":
            not_empty += 1
        else:
            failure = info if isinstance(info, dict) else {"error_code": "ERR_DIR_OP_FAILED", "error": info}
            failed.append({"index": i, "path": target, **failure})

    out = _dir_vector_result(results, failed)
    if empty_only:
        out.update(not_empty_count=not_empty, unexpanded_count=unexpanded)
        empty_removal_feedback(out)
    if not results:
        out["_undo"] = {"outcome": "no_effect"}
    elif irreversible_effect:
        # A batch is reversible only when every successful mutation can be
        # restored.  Offering a partial inverse would misrepresent the action.
        out["_undo"] = {"outcome": "irreversible"}
    else:
        out["_undo"] = {
            "outcome": "reversible",
            "reverse_pattern": "module.reverse",
            "directories": receipts,
            "scope": {"client": "local"},
        }
    return out


def reverse_delete_dirs(_plan: dict, results: dict) -> dict:
    """Recreate directories removed while empty from their exact receipt.

    The function is deliberately narrower than ``mkdir -p``: every target
    must still be absent and every parent must already exist or belong to the
    same receipt.  This compare-and-swap boundary prevents undo from replacing
    a new occupant or manufacturing unrelated parent directories.
    """
    metadata = results.get("_undo") if isinstance(results, dict) else None
    raw = metadata.get("directories") if isinstance(metadata, dict) else None
    if (not isinstance(raw, list) or not raw
            or metadata.get("outcome") != "reversible"):
        return _dir_vector_result([], [{
            "index": 0, "path": None, "error_code": "ERR_ARG_INVALID",
            "error": _msg("ERR_ARG_INVALID", arg="_undo.directories",
                          reason="missing reversible directory receipt"),
        }])

    receipts = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            return _dir_vector_result([], [{
                "index": i, "path": None, "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_INVALID", arg="directory receipt",
                              reason="must be an object"),
            }])
        path_value = item.get("path")
        mode = item.get("mode")
        atime_ns = item.get("atime_ns")
        mtime_ns = item.get("mtime_ns")
        if (not isinstance(path_value, str) or not path_value
                or not Path(path_value).is_absolute()
                or not isinstance(mode, int) or not 0 <= mode <= 0o7777
                or not isinstance(atime_ns, int)
                or not isinstance(mtime_ns, int)):
            return _dir_vector_result([], [{
                "index": i, "path": path_value,
                "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_INVALID", arg="directory receipt",
                              reason="invalid path or metadata"),
            }])
        receipts.append({
            "path": Path(path_value), "mode": mode,
            "atime_ns": atime_ns, "mtime_ns": mtime_ns,
        })

    receipt_paths = {item["path"] for item in receipts}
    for i, item in enumerate(receipts):
        path = item["path"]
        if path.exists() or path.is_symlink():
            return _dir_vector_result([], [{
                "index": i, "path": str(path),
                "error_code": "ERR_PATH_EXISTS",
                "error": _msg("ERR_ARG_INVALID", arg="path",
                              reason="restore target is no longer absent"),
            }])
        if not path.parent.is_dir() and path.parent not in receipt_paths:
            return _dir_vector_result([], [{
                "index": i, "path": str(path),
                "error_code": "ERR_PATH_NOT_FOUND",
                "error": _msg("ERR_PATH_NOT_FOUND", path=str(path.parent)),
            }])

    created = []
    failed = []
    try:
        for item in sorted(receipts, key=lambda value: len(value["path"].parts)):
            path = item["path"]
            os.mkdir(path, item["mode"])
            created.append(item)
        # Creating a child changes its parent's timestamps.  Restore metadata
        # only after the complete hierarchy exists, deepest entries first.
        for item in sorted(created, key=lambda value: len(value["path"].parts),
                           reverse=True):
            path = item["path"]
            os.chmod(path, item["mode"], follow_symlinks=False)
            os.utime(path, ns=(item["atime_ns"], item["mtime_ns"]),
                     follow_symlinks=False)
    except OSError as exc:
        failed.append({
            "index": len(created),
            "path": str(created[-1]["path"]) if created else None,
            "error_code": "ERR_DIR_OP_FAILED",
            "error": _msg("ERR_DIR_OP_FAILED", op="restore", path=str(
                created[-1]["path"] if created else "?"), reason=str(exc)),
        })
        # Best-effort rollback of only the directories created above.  Never
        # remove a directory that acquired concurrent content.
        for item in sorted(created, key=lambda value: len(value["path"].parts),
                           reverse=True):
            try:
                item["path"].rmdir()
            except OSError:
                pass
        return _dir_vector_result([], failed)

    return _dir_vector_result(
        [{"path": str(item["path"]), "restored": True}
         for item in receipts], [])


# --- spreadsheet (LOCAL, default client) -----------------------------------
# §10.3 self-hosted default: lo spreadsheet canonico e' un file LOCALE (.xlsx
# via openpyxl, .csv via stdlib), allegabile a un'email. Google Sheets e' il
# backend provider-qualified opt-in (client="google_workspace"). Per il backend
# locale `spreadsheet_id` == il PATH del file (non un Drive id).

def _spreadsheet_out_dir() -> Path:
    """Directory di default per gli spreadsheet locali."""
    return _C.PATH_USER_DATA / "spreadsheets"


def _spreadsheet_permission_error(folder: Path) -> dict:
    return {"ok": False, **_walk_failure(folder, "permission_denied"), "used": 0}


def _sanitize_filename(title: str) -> str:
    """title → filename safe (no path separators, no reserved characters).

    Parentheses are kept: they are valid on every supported filesystem and
    name a copy as a person would, «report (2)».
    """
    name = re.sub(r"[^\w\-. ()]", "_", (title or "").strip()) or "spreadsheet"
    return name[:120]


def _resolve_spreadsheet_output_path(raw: str | Path) -> Path:
    """Resolve explicit spreadsheet paths like the other file backends.

    A bare filename keeps the convenient ``spreadsheets/`` default.  A
    relative path with directories is already an explicit workspace location
    and must use the same canonical resolver as directories and ordinary
    files.  Using ``PATH_USER_DATA`` directly is observably different on
    remote Windows shims, where the file workspace is rooted at
    ``~/.local/share/metnos``.
    """
    path = Path(str(raw)).expanduser()
    if path.is_absolute():
        return path
    if path.parent == Path("."):
        return _spreadsheet_out_dir() / path
    return _normalize_input_path(str(path))


_SHEET_SUFFIXES = (".xlsx", ".csv")


def _sheet_file(path: Path) -> Path:
    """A workbook named without its extension is the file a person sees.

    «Movimenti_2026» names ``Movimenti_2026.xlsx`` (``.csv`` when only that
    one exists), as Metnos itself names the sheets it creates; a workbook
    suffix or an existing file is kept as given.
    """
    if path.suffix.lower() in _SHEET_SUFFIXES or path.exists():
        return path
    for suffix in _SHEET_SUFFIXES:
        candidate = path.with_name(path.name + suffix)
        if candidate.is_file():
            return candidate
    return path.with_name(path.name + ".xlsx")


def _worksheet(workbook, name: str):
    """The worksheet ``name`` names, exactly or else case-insensitively; None if absent."""
    if name in workbook.sheetnames:
        return workbook[name]
    folded = [title for title in workbook.sheetnames if title.casefold() == name.casefold()]
    return workbook[folded[0]] if len(folded) == 1 else None


def _resolve_xlsx_path(args: dict, *, must_exist: bool):
    """Risolve il path del file spreadsheet locale da `spreadsheet_id`|`path`.

    Per il backend locale `spreadsheet_id` E' il path. `must_exist` distingue
    read/write (richiedono il file) da create (lo genera).
    """
    raw = args.get("spreadsheet_id") or args.get("path")
    if raw is not None and not isinstance(raw, str):
        return None, {"ok": False, "error_code": "ERR_ARG_NOT_STRING",
                      "error": _msg("ERR_ARG_NOT_STRING", arg="spreadsheet_id"),
                      "error_class": "invalid_args"}
    raw = (raw or "").strip()
    if not raw:
        return None, {"ok": False, "error_code": "ERR_ARG_MISSING",
                      "error": _msg("ERR_ARG_MISSING", arg="spreadsheet_id"),
                      "error_class": "invalid_args"}
    p = Path(raw)
    try:
        p = _resolve_spreadsheet_output_path(raw)
        p = _sheet_file(p)
        missing = must_exist and not p.is_file()
    except PermissionError:
        return None, _spreadsheet_permission_error(p.parent)
    if missing:
        return None, {"ok": False, "error_code": "ERR_PATH_NOT_FOUND",
                      "error": _msg("ERR_PATH_NOT_FOUND", path=str(p)),
                      "error_class": "not_found"}
    return p, None


def _normalize_rows(values) -> list:
    """values → matrice list[list] (tollera lista piatta = 1 colonna)."""
    if not isinstance(values, list):
        return []
    rows = []
    for r in values:
        rows.append(list(r) if isinstance(r, (list, tuple)) else [r])
    return rows


def _is_csv(path: Path) -> bool:
    return path.suffix.lower() == ".csv"


def _xlsx_text_cells(ws, row) -> list:
    """Values of one appended row; text openpyxl would parse as a formula stays text.

    Data never becomes a formula. Only the cells of this row are built and
    typed here: nothing already in the workbook is read or changed.
    """
    from openpyxl.cell.cell import Cell
    out = []
    for value in row:
        if isinstance(value, str):
            cell = Cell(ws, value=value)
            if cell.data_type == "f":
                cell.data_type = "s"
            out.append(cell)
        else:
            out.append(value)
    return out


def _entries_to_values(entries, columns, column_specs=None,
                       field_roles=None) -> list:
    """Costruisce la matrice [header + righe] da una LISTA di entries (dict) e
    una lista di colonne. Il mapping vive nel helper core semanticamente
    tipizzato: chiavi esatte, concetti di campo o ``column_specs`` espliciti.
    Non esiste fallback posizionale, perché potrebbe etichettare dati corretti
    con un significato falso."""
    return project_entries(
        entries or [], columns or [], column_specs or [], field_roles or [])


def _rows_to_values(rows_source, columns) -> list:
    """Normalizza righe dirette e materializza l'header dichiarato, se manca.

    Vale sia per ``entries=list[list]`` provenienti da read_spreadsheet, sia per
    ``values=list[list]`` prodotti direttamente dal planner.  I due carrier
    hanno la stessa semantica tabellare: se ``columns`` è presente, la larghezza
    combacia e riga 0 non è già quell'header, lo anteponiamo.  In caso di
    larghezza incompatibile preserviamo le righe as-is (dati > cosmesi).

    §2.8: evita sia la perdita silenziosa delle row-entries (turn
    3da933e5-family), sia fogli popolati ma senza intestazione quando il planner
    separa ``columns`` e ``values`` (turn 68629b56974c4701).
    """
    rows = _normalize_rows(rows_source)
    cols = [c for c in (columns or []) if isinstance(c, str) and c.strip()]
    if cols and rows and len(rows[0]) == len(cols):
        head0 = [str(c).strip().lower() for c in rows[0]]
        if head0 != [c.strip().lower() for c in cols]:
            return [list(cols)] + rows
    return rows


def _deduplicate_rows(rows: list) -> list:
    """Preserve the first occurrence of each complete row.

    This is intentionally opt-in at the spreadsheet contract.  Distinct
    source records can collapse to the same displayed row after a projection
    such as ``dirname``; comparing the final rows is therefore the only
    general way to honour ``unique_rows`` without knowing producer fields.
    """
    unique: list = []
    seen: set[str] = set()
    for row in rows:
        key = json.dumps(
            row, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), default=str,
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(row)
    return unique


def _maybe_deduplicate_rows(rows: list, args: dict) -> list:
    return _deduplicate_rows(rows) if args.get("unique_rows") is True else rows


def _drop_declared_header(rows: list, columns) -> list:
    """Non ri-appende a un foglio popolato l'header dichiarato/materializzato."""
    cols = [c for c in (columns or []) if isinstance(c, str) and c.strip()]
    if not cols or not rows or len(rows[0]) != len(cols):
        return rows
    head0 = [str(c).strip().casefold() for c in rows[0]]
    declared = [c.strip().casefold() for c in cols]
    return rows[1:] if head0 == declared else rows


def _resolve_values(args: dict):
    """Risolve la matrice di celle da `values` (diretta) o `entries`+`columns`
    (pipe §2.10/§4.1). Ritorna list[list] o None se nessuna fonte valida."""
    values = args.get("values")
    if isinstance(values, list) and values:
        if any(isinstance(value, dict) for value in values):
            return _maybe_deduplicate_rows(_entries_to_values(
                values, args.get("columns"), args.get("column_specs"),
                args.get("field_roles")), args)
        return _maybe_deduplicate_rows(
            _rows_to_values(values, args.get("columns")), args)
    entries = args.get("entries")
    if isinstance(entries, list) and entries:
        # §2.8: entries possono essere RECORD (list[dict], da extract/list_*) o
        # RIGHE (list[list], da read_spreadsheet). Le righe NON vanno scartate:
        # matrice diretta (dati preservati), i dict via mapping colonne.
        has_dict = any(isinstance(e, dict) for e in entries)
        has_rows = any(isinstance(e, (list, tuple)) for e in entries)
        if has_rows and not has_dict:
            return _maybe_deduplicate_rows(
                _rows_to_values(entries, args.get("columns")), args)
        return _maybe_deduplicate_rows(_entries_to_values(
            entries, args.get("columns"), args.get("column_specs"),
            args.get("field_roles")), args)
    if isinstance(values, list):  # lista vuota esplicita = foglio vuoto
        return []
    return None


def _split_record_actions(args: dict, *, add_context: bool = True) -> tuple[dict, list[dict]]:
    """Rows a producer rejected leave the data; merged, rejected and
    conflicting rows are described as the sheet shows them, for the Notes.

    The matrix projection drops record annotations, so they are read here,
    from the same records and through the same projection as the data rows.
    """
    # Only record lists: mixed or ambiguous carriers stay for the shared checks.
    carriers = [key for key in ("values", "entries") if isinstance(args.get(key), list) and args[key]]
    carrier = (carriers[0] if len(carriers) == 1
               and all(isinstance(row, dict) for row in args[carriers[0]]) else None)
    if carrier is None:
        return args, []
    from record_identity import partition_write_records
    from tabular.compile import _clean, _sensitive_fields

    sensitive = _sensitive_fields(args)
    kept, rejected = partition_write_records(args[carrier])
    args = {**args, carrier: kept}
    # Rows read in different partitions (contracts, accounts...) show it in
    # a first column, header localized now; never in append mode.
    from tabular_records import record_context_header
    header = record_context_header()
    specs, columns = list(args.get("column_specs") or []), list(args.get("columns") or [])
    taken = ({str(spec.get("header")) for spec in specs if isinstance(spec, dict)}
             | {str(spec.get("source")) for spec in specs if isinstance(spec, dict)} | set(columns))
    with_context = (add_context and len({row.get("_record_partition") for row in kept
                                         if row.get("_record_partition")}) > 1
                    and header not in taken and not any(header in row for row in kept))
    if with_context:
        # First in each row, so columns inferred from the records keep it first.
        kept = [{header: row.get("_record_partition_label") or "", **row} for row in kept]
        args[carrier] = kept
        if specs:
            args["column_specs"] = [{"header": header, "source": header}] + specs
        elif columns:
            args["columns"] = [header] + columns

    from tabular.compile import (ROW_ACTION_DETAIL_MAX, ROW_ACTIONS_MAX, _conflict_details,
                                 _row_actions)
    from tabular_projection import ColumnProjection, compile_projection

    # The rows are described with the sheet's own column mapping, by the same
    # builder the other writers use; a description never blocks the writing.
    basis = [row for row in (_clean(row, sensitive) for row in kept + rejected)
             if isinstance(row, dict)]
    try:
        projection = compile_projection(basis, args.get("columns") or [],
                                        args.get("column_specs") or [],
                                        args.get("field_roles") or [])
    except (TabularProjectionError, ValueError, TypeError):
        projection = []
    if not projection:
        projection = [ColumnProjection(key, key) for key in dict.fromkeys(
            key for row in basis for key in row if not str(key).startswith("_"))]
    if add_context:
        # A new sheet names a column as the site does, when its rows agree.
        from tabular_records import site_column_headers
        named = site_column_headers(kept)
        others = {p.header.casefold() for p in projection if p.source not in named}
        named = {field: header for field, header in named.items() if header.casefold() not in others}
        if any(p.source in named for p in projection):
            projection = [ColumnProjection(named.get(p.source, p.header), p.source, p.transform)
                          for p in projection]
            args["column_specs"] = [{"header": p.header, "source": p.source,
                                     **({"transform": p.transform} if p.transform != "identity" else {})}
                                    for p in projection]
            args.pop("columns", None)
    described = kept
    if with_context:
        # A witness shows the partition of the row it was merged into.
        described = [{**row, "_record_provenance": [
            {header: row[header], **witness} if isinstance(witness, dict) else witness
            for witness in row.get("_record_provenance") or ()]} for row in kept]
    notes = _row_actions(described if args.get("unique_rows") is not True else [],
                         rejected, projection, sensitive, "")
    # Rejected and contradicted rows first: they change what the data say.
    actions = ([note for note in notes if note["code"] == "MSG_TABLE_ROW_REJECTED"]
               + (_conflict_details(kept, sensitive, "") if args.get("unique_rows") is not True else [])
               + [note for note in notes if note["code"] == "MSG_TABLE_ROW_MERGED"])
    # The Notes accept bounded descriptions only; a long row is shortened,
    # never allowed to stop the writing.
    actions = [{**action, "detail": action["detail"] if len(action["detail"]) <= ROW_ACTION_DETAIL_MAX
                else action["detail"][:ROW_ACTION_DETAIL_MAX - 1] + "\u2026"}
               for action in actions if action.get("detail")]
    return args, actions[:ROW_ACTIONS_MAX]


def _data_row_count(args: dict, rows: list) -> int:
    """Conteggia i record, non l'eventuale riga d'intestazione."""
    entries = args.get("entries")
    if isinstance(entries, list):
        if args.get("unique_rows") is True:
            return max(0, len(rows) - 1)
        return len(entries)
    columns = [str(column).strip() for column in (args.get("columns") or [])
               if isinstance(column, str) and column.strip()]
    if columns and rows and len(rows[0]) == len(columns):
        head = [str(value).strip().casefold() for value in rows[0]]
        if head == [column.casefold() for column in columns]:
            return max(0, len(rows) - 1)
    return len(rows)


def _clean_create_table_args(args: dict) -> dict:
    """Apply the shared privacy boundary before legacy JSON serialization."""
    from tabular.compile import SOURCE_METADATA_FIELDS, _clean, _sensitive_fields
    from tabular.model import TableError
    from tabular_records import has_explicit_column_sources, merge_source_metadata

    sensitive = _sensitive_fields(args)
    declarations = args.get("column_specs") or []
    if not isinstance(declarations, list) or any(not isinstance(item, dict) for item in declarations):
        raise TableError("invalid_column_specs")
    if has_explicit_column_sources(args):
        carriers = [args.get(key) for key in ("values", "entries")]
        if all(isinstance(rows, list) and rows for rows in carriers):
            raise TableError("ambiguous_record_carriers")
        if any(isinstance(rows, list)
               and any(isinstance(row, dict) for row in rows)
               and not all(isinstance(row, dict) for row in rows)
               for rows in carriers):
            raise TableError("mixed_record_and_matrix_rows")
    sensitive.update(item.get("source") for item in declarations if item.get("sensitive") is True)
    if any(item.get("source") in sensitive or
           isinstance(item.get("source"), str) and item["source"].startswith("_")
           for item in declarations):
        raise TableError("sensitive_column_requested")
    sanitized = dict(args)
    for key in ("entries", "values"):
        rows = args.get(key)
        if isinstance(rows, list):
            cleaned = [_clean(row, sensitive) for row in rows]
            if any(isinstance(row, dict) and not isinstance(clean, dict)
                   for row, clean in zip(rows, cleaned)):
                raise TableError("sensitive_record_requested")
            sanitized[key] = cleaned
            if (rows and all(isinstance(row, dict) for row in rows)
                    and any(row.get("_numeric_text_fields") or row.get("_numeric_currency_fields") or row.get("_numeric_ambiguous_fields") for row in rows)):
                # Same projected data as the writer; identities survive deduplication.
                from tabular_projection import compile_projection, _cell, _transform
                projection = compile_projection(cleaned, args.get("columns"), declarations,
                                                args.get("field_roles"))
                currencies = {field: code for row in rows for field, code in row.get("_numeric_currency_fields", {}).items()}
                if currencies:
                    sanitized["column_specs"] = [
                        {"header": p.header, "source": p.source, **({"transform": p.transform} if p.transform else {}),
                         **(declarations[i] if declarations else {}),
                         **({"type": "currency", "currency": currencies[p.source]} if p.source in currencies else {})}
                        for i, p in enumerate(projection)]
                for annotation in ("text", "ambiguous"):
                    text_cells = {}
                    for row, clean in zip(rows, cleaned):
                        positions = [i for i, p in enumerate(projection)
                                     if p.source in (row.get(f"_numeric_{annotation}_fields") or [])]
                        if positions:
                            cells = [_cell(_transform(clean.get(p.source), p.transform)) for p in projection]
                            identity = json.dumps(cells, sort_keys=True, default=str)
                            text_cells[identity] = sorted(set(text_cells.get(identity, [])) | set(positions))
                    if text_cells:
                        sanitized[f"_numeric_{annotation}_cells"] = text_cells
    metadata_keys = ("provenance", *SOURCE_METADATA_FIELDS)
    metadata = _clean({key: args[key] for key in metadata_keys if key in args}, sensitive)
    for key in metadata_keys:
        sanitized.pop(key, None)
    sanitized.update(metadata)
    try:
        sanitized["source_metadata"] = merge_source_metadata(args.get("source_metadata"))
    except ValueError:
        raise TableError("invalid_source_metadata") from None
    return sanitized


def _create_table_input(args: dict, rows: list, title: str, sheet_name: str) -> tuple[dict, dict]:
    """Adapt the already projected matrix without resolving source fields twice.

    A record projection owns its materialized header. Direct matrices only
    have a header when ``columns`` explicitly declared it; an otherwise
    identical first data row never becomes header authority here.
    """
    from tabular.compile import SOURCE_METADATA_FIELDS
    from tabular.model import TableError

    columns = [column for column in (args.get("columns") or [])
               if isinstance(column, str) and column.strip()]
    values = args.get("values")
    entries = args.get("entries")
    effective_rows = values if isinstance(values, list) and values else entries
    projected_records = (isinstance(effective_rows, list) and bool(effective_rows)
                         and any(isinstance(row, dict) for row in effective_rows))
    has_header = bool(rows) and (projected_records or bool(columns))
    if columns and rows and len(rows[0]) != len(columns):
        raise TableError("invalid_row_width")
    declarations = args.get("column_specs") or []
    headers = list(rows[0]) if has_header else columns
    if not headers and not rows and declarations:
        headers = [item.get("header") for item in declarations]
    data = rows[1:] if has_header else rows
    if not headers and data:
        headers = [str(position + 1) for position in range(len(data[0]))]
    if any(len(row) != len(headers) for row in data):
        raise TableError("invalid_row_width")
    spec = {"title": title, "name": sheet_name, "columns": headers,
            "has_header": has_header}
    if declarations:
        if (not isinstance(declarations, list) or len(declarations) != len(headers)
                or any(not isinstance(item, dict) for item in declarations)):
            raise TableError("invalid_column_specs")
        # Sources/transforms were consumed by _resolve_values; only explicit
        # physical types remain relevant to these positional matrix cells.
        spec["column_specs"] = [
            {"header": header, "source": str(position),
             **{key: declaration[key] for key in ("type", "currency") if key in declaration}}
            for position, (header, declaration) in enumerate(zip(headers, declarations))
        ]
    if "locale" in args:
        spec["locale"] = args["locale"]
    # Named source fields have already been removed, including Note metadata.
    # Carrying those names onto positional sources could reinterpret "0" as
    # the first public column instead of the removed record key named "0".
    source = {"values": data, **{key: args[key] for key in
              ("provenance", "source_metadata", "_numeric_text_cells", "_numeric_ambiguous_cells", *SOURCE_METADATA_FIELDS) if key in args}}
    return source, spec


def create_spreadsheet(args: dict) -> dict:
    """Crea un nuovo spreadsheet LOCALE (.xlsx default, .csv se path .csv).

    Args:
      - `title`: str (richiesto) → nome file (se `path` assente).
      - `values`: list[list] (opzionale) → righe iniziali (es. header + dati).
      - `sheet_name`: str (opzionale, default "Sheet1").
      - `path`: str (opzionale) → path esplicito; altrimenti
        `~/.local/share/metnos/spreadsheets/<title>.xlsx`.
    Output §2.6 trasformativo: `results: [{spreadsheet_id, path, title, rows}]`.
    Reverse: `delete_created_paths`.
    """
    if not isinstance(args, dict):
        return {"ok": False, "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_INVALID", arg="args", reason="must be an object"),
                "error_class": "invalid_args", "results": [], "used": 0, "n_created": 0}
    title = (args.get("title") or "").strip()
    explicit_path = args.get("path") or args.get("spreadsheet_id")
    if explicit_path and os.name != "nt" and PureWindowsPath(str(explicit_path)).drive:
        # The writer runs on the server: a PC path would become an odd file
        # name in the server's spreadsheet folder.
        return {"ok": False, "error_code": "ERR_SPREADSHEET_DEVICE_PATH",
                "error": _msg("ERR_SPREADSHEET_DEVICE_PATH"),
                "error_class": "needs_user_action",
                "results": [], "used": 0, "n_created": 0}
    if not title and not explicit_path:
        # `title` NON è obbligatorio: auto-nome col timestamp. Rationale: create
        # richiedeva title (che il planner doveva INVENTARE) mentre write
        # richiede values (che la query fornisce) → la frizione spingeva il
        # planner verso write per "metti i valori in uno spreadsheet". Senza
        # title forzato, create ha la stessa bassa frizione di write.
        title = "spreadsheet_" + datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    path = (Path(str(explicit_path)) if explicit_path else
            _spreadsheet_out_dir() / f"{_sanitize_filename(title)}.xlsx")
    try:
        if explicit_path:
            path = _resolve_spreadsheet_output_path(explicit_path)
            # Use a suffix the reader can open, including for a bare name.
            if path.suffix.lower() not in _SHEET_SUFFIXES:
                path = path.with_name(_sanitize_filename(path.name) + ".xlsx")
        exists = path.exists()
    except PermissionError:
        return {**_spreadsheet_permission_error(path.parent), "results": [], "n_created": 0}
    if exists:
        return {"ok": False, "error_code": "ERR_DST_EXISTS",
                "error": _msg("ERR_DST_EXISTS", path=str(path)),
                "error_class": "conflict",
                "results": [], "used": 0, "n_created": 0}
    sheet_name = (args.get("sheet_name") or "Sheet1").strip() or "Sheet1"
    display_title = title or path.stem
    try:
        # Devices need the delivered table-writer package/capability. Lazy
        # import keeps unrelated local operations usable on an older package;
        # a missing writer is an honest failed create, never a verified file.
        from tabular.api import write_table
        # Before the privacy cleanup removes the record annotations.
        args, row_actions = _split_record_actions(args)
        table_args = _clean_create_table_args(args)
        rows = _resolve_values(table_args) or []
        source, spec = _create_table_input(table_args, rows, display_title, sheet_name)
        if row_actions:
            source["row_actions"] = row_actions
        out = write_table(source, spec, {"backend": "csv" if _is_csv(path) else "local_xlsx",
                                       "path": str(path)}, "create")
    except TabularProjectionError as exc:
        return {
            "ok": False,
            "error_code": "ERR_TABULAR_PROJECTION_AMBIGUOUS",
            "error": _msg(
                "ERR_TABULAR_PROJECTION_AMBIGUOUS",
                columns=", ".join(exc.unresolved),
                fields=", ".join(exc.fields),
            ),
            "error_class": "invalid_args",
            "results": [], "used": 0, "n_created": 0,
        }
    except (ImportError, ValueError, TypeError) as exc:
        reason = getattr(exc, "reason", "table_writer_unavailable" if isinstance(exc, ImportError) else "invalid_input")
        return {"ok": False, "error_code": "ERR_TABLE_WRITE",
                "error": _msg("ERR_TABLE_WRITE", reason=reason), "error_reason": reason,
                "error_class": "io_error" if isinstance(exc, ImportError) else "invalid_args",
                "results": [], "used": 0, "n_created": 0, "verified": False}
    if out.get("error_reason") == "destination_exists" and not out.get("results"):
        # Preserve the executor's bounded autonomous-name retry. A collision
        # after another artifact committed stays partial and must not retry.
        out.update(error_code="ERR_DST_EXISTS", error_class="conflict",
                   error=_msg("ERR_DST_EXISTS", path=str(path)))
    sid = str(path)
    results = out.get("results", [])
    main = next((row for row in results if row.get("path") == sid), None)
    written_rows = out.get("compiled_rows", 0) + int(spec["has_header"]) if main else 0
    out.update(title=display_title, rows=written_rows)
    if main:
        out.update(spreadsheet_id=sid, path=sid)
        main.update(title=display_title, rows=written_rows)
    for row in results:
        row.setdefault("title", display_title)
    if results:
        # Include every published CSV Note sidecar in the ordinary create undo.
        out["_undo"] = {"reverse_pattern": "delete_created_paths",
                        "paths": [row["path"] for row in results if row.get("created")],
                        "scope": {"client": "local"}}
    out.setdefault("n_created", 0)
    prefixed_cells = sum(row.get("text_prefixed_cells", 0) for row in results)
    if prefixed_cells:
        out["text_prefixed_cells"] = prefixed_cells
    return out


def write_spreadsheet(args: dict) -> dict:
    """Scrive/appende righe in uno spreadsheet LOCALE esistente.

    Args:
      - `spreadsheet_id`: str (richiesto) = PATH del file locale.
      - `values`: list[list] (richiesto).
      - `mode`: "overwrite" (default, riscrive il foglio) | "append".
      - `sheet_name`: str (opzionale, default primo foglio).
    Output §2.6: `results: [{spreadsheet_id, updated_cells, mode}]`.
    """
    if not isinstance(args, dict):
        return {"ok": False, "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_INVALID", arg="args", reason="must be an object"),
                "error_class": "invalid_args", "results": [], "used": 0, "n_written": 0}
    # Valida gli ARGS prima di toccare il filesystem (no I/O su input malformato).
    # `rows` da `values` (matrice diretta) o da `entries`+`columns` (pipe §2.10):
    # il planner non sa comporre una matrice con placeholder su una LISTA, quindi
    # accettiamo le entries (from_step) + le colonne e costruiamo la matrice qui.
    # Rows a producer rejected never enter the data; without Notes here, the
    # receipt declares them (no silent drop, §2.8).
    create_args = args  # A new sheet keeps every row annotation for its verified Notes.
    args, row_actions = _split_record_actions(args, add_context=False)
    rejected_rows = sum(1 for action in row_actions if action["code"] == "MSG_TABLE_ROW_REJECTED")
    try:
        rows = _resolve_values(args)
    except TabularProjectionError as exc:
        return {
            "ok": False,
            "error_code": "ERR_TABULAR_PROJECTION_AMBIGUOUS",
            "error": _msg(
                "ERR_TABULAR_PROJECTION_AMBIGUOUS",
                columns=", ".join(exc.unresolved),
                fields=", ".join(exc.fields),
            ),
            "error_class": "invalid_args",
            "results": [], "used": 0, "n_written": 0,
        }
    if rows is None:
        return {"ok": False, "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_INVALID", arg="values",
                                reason="provide `values` (matrix) or `entries`+`columns`"),
                "error_class": "invalid_args", "results": [], "used": 0, "n_written": 0}
    mode = (args.get("mode") or "overwrite").strip().lower()
    if mode not in ("overwrite", "append"):
        return {"ok": False, "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_INVALID", arg="mode", reason="must be 'overwrite' or 'append'"),
                "error_class": "invalid_args", "results": [], "used": 0, "n_written": 0}
    # UPSERT (§2.4 robustezza NL→determinismo): `spreadsheet_id` OPZIONALE per
    # il backend locale. "metti/salva … in uno spreadsheet" presuppone
    # linguisticamente un contenitore esistente; quando NON esiste (nessun id,
    # o un path inesistente) accomodiamo la presupposizione CREANDO il file,
    # invece di fallire o chiedere l'id. Cosi' l'ambiguita' verbale create-vs-
    # write non rompe la pipeline: qualunque verbo scelga il planner, esce un
    # .xlsx locale. Se invece l'id punta a un file esistente, lo MODIFICA.
    raw = args.get("spreadsheet_id") or args.get("path")
    if raw is not None and not isinstance(raw, str):
        return {"ok": False, "error_code": "ERR_ARG_NOT_STRING",
                "error": _msg("ERR_ARG_NOT_STRING", arg="spreadsheet_id"),
                "error_class": "invalid_args", "results": [], "used": 0, "n_written": 0}
    raw = (raw or "").strip()
    path = Path(raw) if raw else _spreadsheet_out_dir() / (
        "spreadsheet_" + datetime.datetime.now().strftime("%Y%m%d_%H%M%S") + ".xlsx")
    try:
        if raw:
            path = _resolve_spreadsheet_output_path(raw)
            path = _sheet_file(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        existed = path.is_file()
    except PermissionError:
        return {**_spreadsheet_permission_error(path.parent), "results": [], "n_written": 0}
    # Undo §2.3: se il file ESISTE gia', backup blob dei bytes previ PRIMA di
    # modificarlo (overwrite o append), cosi' `restore_blob_backup` puo'
    # ripristinare lo stato pre-write. File NUOVO → niente blob (l'undo lo
    # rimuove via `delete_created_paths`). Stessa convenzione di `delete_files`.
    prev_blob_path = None
    if existed:
        try:
            import shutil as _shutil
            import hashlib as _hashlib
            history_dir = os.environ.get("METNOS_HISTORY_DIR") or str(
                _C.PATH_USER_DATA / "_history")
            turn_id = os.environ.get("METNOS_TURN_ID") or "no_turn"
            blob_dir = Path(history_dir) / turn_id / "blob"
            h = _hashlib.sha256()
            with path.open("rb") as _f:
                for chunk in iter(lambda: _f.read(65536), b""):
                    h.update(chunk)
            blob_sha256 = h.hexdigest()
            blob_dir.mkdir(parents=True, exist_ok=True)
            _bp = blob_dir / f"{blob_sha256}.bin"
            if not _bp.exists():
                _shutil.copy2(str(path), str(_bp))
            prev_blob_path = str(_bp)
        except OSError:
            # Backup fallito → onesti (§2.8): non dichiariamo undo per questo file.
            prev_blob_path = None
    sheet_name = (args.get("sheet_name") or "").strip()
    written_rows = rows
    prefixed_cells = 0
    created_out = {}
    try:
        if _is_csv(path):
            import csv
            file_mode = "a" if (mode == "append" and existed) else "w"
            if file_mode == "a" and path.stat().st_size > 0:
                written_rows = _drop_declared_header(rows, args.get("columns"))
            prefixed_cells = active_cell_count(written_rows)
            with path.open(file_mode, newline="", encoding="utf-8") as fh:
                csv.writer(fh).writerows(neutralized_rows(written_rows))
        elif not existed:
            # Reuse the dependency-free create path, including its readback.
            created_out = create_spreadsheet({**create_args, "path": str(path),
                                               "sheet_name": sheet_name or "Sheet"})
            if not created_out.get("ok"):
                return {**created_out, "n_written": 0}
        else:
            import openpyxl
            wb = openpyxl.load_workbook(str(path))
            # A named sheet that is not there yet is added: writing it in
            # the first sheet would replace the rows the person kept there.
            ws = (wb.active if not sheet_name
                  else _worksheet(wb, sheet_name) or wb.create_sheet(sheet_name[:31]))
            if mode == "overwrite":
                ws.delete_rows(1, ws.max_row)
            else:
                first_row_has_data = any(
                    cell.value is not None
                    for cell in next(ws.iter_rows(min_row=1, max_row=1), ()))
                if first_row_has_data:
                    written_rows = _drop_declared_header(
                        rows, args.get("columns"))
            for r in written_rows:
                ws.append(_xlsx_text_cells(ws, r))
            wb.save(str(path))
    except ImportError:
        return {"ok": False, "error_code": "ERR_DEPENDENCY_MISSING",
                "error": _msg("ERR_DEPENDENCY_MISSING", what="openpyxl"),
                "error_class": "dependency_missing", "results": [], "used": 0, "n_written": 0}
    except PermissionError:
        return {**_spreadsheet_permission_error(path.parent), "results": [], "n_written": 0}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error_code": "ERR_IO",
                "error": _msg("ERR_IO", detail=str(e)),
                "error_class": "io_error", "results": [], "used": 0, "n_written": 0}
    sid = str(path)
    updated_cells = sum(len(r) for r in written_rows)
    data_rows = created_out.get("data_rows", _data_row_count(args, rows))
    created = not existed
    # Schema result §2.6 con campi-undo §2.3 letti dal catalogo:
    #   - file NUOVO → `created=true`+`path` → `delete_created_paths` lo rimuove.
    #   - file PREESISTENTE → `path`+`prev_blob_path` → `restore_blob_backup`
    #     ripristina i bytes previ (annulla overwrite/append).
    result_row = {"ok": True, "spreadsheet_id": sid, "path": sid,
                  "updated_cells": updated_cells, "updated_rows": len(written_rows),
                  "data_rows": data_rows, "mode": mode, "created": created}
    if created:
        result_row["created"] = True
    elif prev_blob_path:
        result_row["prev_blob_path"] = prev_blob_path
    if prefixed_cells:
        result_row["text_prefixed_cells"] = prefixed_cells
    out = {**created_out,
        "ok": True, "n_written": 1, "updated_cells": updated_cells,
        "updated_rows": len(written_rows), "spreadsheet_id": sid, "path": sid,
        "data_rows": data_rows, "mode": mode, "created": created,
        "results": [result_row], "used": 1, "files_source": "local",
    }
    if prefixed_cells:
        out["text_prefixed_cells"] = prefixed_cells
    out["final_message_hint"] = created_out.get("final_message_hint") or _msg(
        "MSG_SPREADSHEET_CREATED_RECEIPT" if created
        else "MSG_SPREADSHEET_UPDATED_RECEIPT",
        title=path.stem,
        rows=format_exact_integer(data_rows),
    )
    if rejected_rows:
        out["rejected_unidentified_records"] = rejected_rows
        if not created_out:
            out["final_message_hint"] += " " + _msg(
                "WARN_TABLE_UNIDENTIFIED_REJECTED_ONE_SHEET", count=format_exact_integer(rejected_rows))
    # Undo onesto (§2.8): reverse_pattern multistage nel manifest
    # (`restore_blob_backup` + `delete_created_paths`); ogni stadio agisce sul
    # campo che lo riguarda (prev_blob_path vs created), saltando gli altri.
    if created:
        out["_undo"] = {"reverse_pattern": "delete_created_paths", "paths": [sid]}
    elif prev_blob_path:
        out["_undo"] = {"reverse_pattern": "restore_blob_backup",
                        "paths": [sid], "blob_path": prev_blob_path}
    return out


def append_spreadsheet(args: dict) -> dict:
    """Append-only wrapper di `write_spreadsheet` (mode='append')."""
    a = dict(args or {})
    a["mode"] = "append"
    return write_spreadsheet(a)


# Qualifier of the tools that read and write the sheets of this folder.
SHEET_TOOLS_QUALIFIER = "spreadsheet"


def named_sheet_headers(text: str, *, limit: int = 3) -> list[dict]:
    """Tabs and header labels of the sheets in the default folder ``text`` names.

    A plan over an existing sheet filters, classifies and writes by tab and
    column names that the planner cannot guess before reading it (offline
    plan of 4/11/2026: a filter on an invented «tipo» for a sheet whose
    columns are «Entrate» and «Uscite»).  A sheet is named when its file
    name, with or without extension, occurs in the text as a whole word.
    Only labels are returned, never cell values.
    """
    folded = str(text or "").casefold()
    if not folded:
        return []
    try:
        files = sorted(p for p in _spreadsheet_out_dir().iterdir()
                       if p.suffix.lower() in _SHEET_SUFFIXES and p.is_file())
    except OSError:
        return []
    named = [p for p in files if re.search(
        rf"(?<![\w-]){re.escape(p.stem.casefold())}"
        rf"(?:{re.escape(p.suffix.casefold())})?(?![\w-])", folded)]
    sheets = []
    for path in named[:limit]:
        def labels(row):
            return [str(cell).strip() for cell in list(row or ())[:40]
                    if cell is not None and str(cell).strip()]
        try:
            if _is_csv(path):
                import csv
                with path.open("r", newline="", encoding="utf-8") as fh:
                    tabs = [{"title": path.stem, "columns": labels(next(csv.reader(fh), []))}]
            else:
                import openpyxl
                wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
                try:
                    tabs = [{"title": ws.title,
                             "columns": labels(next(ws.iter_rows(max_row=1, values_only=True), ()))}
                            for ws in wb.worksheets[:8]]
                finally:
                    wb.close()
        except Exception:  # noqa: BLE001 - an unreadable sheet is simply not described
            continue
        sheets.append({"name": path.stem, "tabs": tabs})
    return sheets


def read_spreadsheet(args: dict) -> dict:
    """Legge tutte le righe da uno spreadsheet LOCALE.

    Args:
      - `spreadsheet_id`: str (richiesto) = PATH del file locale.
      - `sheet_name`: str (opzionale, default primo foglio).
    Output: `{ok, values: [[...]], entries, spreadsheet_id, used}`.
    """
    if not isinstance(args, dict):
        return {"ok": False, "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_INVALID", arg="args", reason="must be an object"),
                "error_class": "invalid_args", "entries": [], "used": 0}
    path, err = _resolve_xlsx_path(args, must_exist=True)
    if err is not None:
        return {**err, "entries": [], "used": 0}
    sheet_name = (args.get("sheet_name") or "").strip()
    try:
        if _is_csv(path):
            import csv
            with path.open("r", newline="", encoding="utf-8") as fh:
                values = [list(r) for r in csv.reader(fh)]
        else:
            import openpyxl
            wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
            ws = _worksheet(wb, sheet_name) if sheet_name else wb.active
            if ws is None:
                # Another sheet's rows would be presented as the named one (§2.8).
                return {"ok": False, "error_code": "ERR_WORKSHEET_NOT_FOUND",
                        "error": _msg("ERR_WORKSHEET_NOT_FOUND", sheet=sheet_name),
                        "error_class": "not_found", "entries": [], "used": 0}
            values = [list(row) for row in ws.iter_rows(values_only=True)]
    except ImportError:
        return {"ok": False, "error_code": "ERR_DEPENDENCY_MISSING",
                "error": _msg("ERR_DEPENDENCY_MISSING", what="openpyxl"),
                "error_class": "dependency_missing", "entries": [], "used": 0}
    except PermissionError:
        return {**_spreadsheet_permission_error(path.parent), "entries": []}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error_code": "ERR_IO",
                "error": _msg("ERR_IO", detail=str(e)),
                "error_class": "io_error", "entries": [], "used": 0}
    sid = str(path)
    entries = header_records(values)
    entries = values if entries is None else entries
    return {"ok": True, "values": values, "spreadsheet_id": sid,
            "entries": entries, "used": len(entries),
            "available_total": len(entries), "files_source": "local"}


# --------------------------------------------------------------------------
# LIST DIRS  (enumerazione di un livello, §2.2 `list` = contenitore)
# --------------------------------------------------------------------------
# Trasferito qui dall'executor il 20/9 (RM-0011 F0). Era l'unico verbo su
# cartelle rimasto dentro il proprio executor: find/create/delete_dirs stavano
# gia' in questo modulo. Finche' la logica locale viveva la' dentro, list_dirs
# non poteva avere un provider senza diventare un'eccezione.

def _mtime_iso(value: float) -> str | None:
    """Render a filesystem timestamp without rejecting the whole entry.

    Remote and legacy filesystems can expose representable numeric mtimes
    outside ``datetime``'s year range.  The file is still readable and must be
    counted; only the human-readable timestamp is unavailable.
    """
    try:
        return datetime.datetime.fromtimestamp(
            value, datetime.timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _count_presentation(*, base: Path, recursive: bool, max_depth: int,
                        shown: int, total: int, files: int, directories: int,
                        symlinks: int, truncated: bool) -> dict:
    """Authoritative count fragment, selected centrally for count intents.

    The executor declares *what* this fragment answers.  The runtime decides
    whether that semantic scope applies to the turn; neither side matches a
    particular query, path, or language phrase.
    """
    summary = _msg(
        "MSG_LIST_DIRS_EXACT_COUNTS",
        path=str(base),
        scope=_msg(
            ("MSG_LIST_DIRS_SCOPE_RECURSIVE_UNBOUNDED"
             if recursive and max_depth == 0
             else "MSG_LIST_DIRS_SCOPE_RECURSIVE" if recursive
             else "MSG_LIST_DIRS_SCOPE_DIRECT"),
            depth=format_exact_integer(max_depth),
        ),
        files=format_exact_integer(files),
        directories=format_exact_integer(directories),
        symlinks=format_exact_integer(symlinks),
        total=format_exact_integer(total),
    )
    if truncated:
        summary += "\n\n" + _msg(
            "MSG_LIST_DIRS_DISPLAY_LIMIT_ONLY",
            shown=format_exact_integer(shown),
            total=format_exact_integer(total),
        )
    return {
        "scope": "count",
        "text": summary,
        "covers_truncation": True,
    }


def list_dirs(args: dict) -> dict:
    """Elenca il contenuto di una cartella locale: file, cartelle, link.

    Non filtra (`filter_entries` e' il posto giusto per farlo) e arricchisce
    ogni voce con tipo, categoria, dimensione e data.
    """
    if not isinstance(args, dict):
        return {
            "ok": False,
            "error_code": "ERR_ARG_INVALID",
            "error": _msg("ERR_ARG_INVALID", arg="args", reason="must be an object"),
        }
    path = args.get("path")
    recursive = args.get("recursive", False)
    sort_by = args.get("sort", "name")
    max_results = args.get("max_results", 1000)
    max_depth = args.get("max_depth", 10)

    if not path:
        return {"ok": False, "error": _msg("ERR_ARG_MISSING", arg="path")}
    if (not isinstance(max_results, int) or isinstance(max_results, bool)
            or max_results < 0):
        return {"ok": False,
                "error": _msg("ERR_ARG_NOT_NONNEGATIVE_INT",
                              arg="max_results")}
    if not isinstance(max_depth, int) or max_depth < 0:
        return {"ok": False, "error": _msg("ERR_ARG_INVALID", arg="max_depth", reason=">= 0")}
    if sort_by not in ("name", "mtime", "size"):
        return {"ok": False, "error": _msg("ERR_ARG_ENUM", arg="sort", allowed="name | mtime | size")}

    base, alias_note, problem = resolve_search_directory(path, expected="dir")
    if problem:
        return problem

    def _entry(path, ftype, _depth, directory_entry):
        if ftype == "other":
            ftype = "file"
        stat = directory_entry.stat(follow_symlinks=False)
        if ftype == "file":
            mime = _mime_for(path.name)
            kind = _kind_for(mime)
        elif ftype == "dir":
            mime = ""
            kind = "dir"
        else:
            mime = ""
            kind = "symlink"
        return {
            "path": str(path),
            "name": path.name,
            "type": ftype,
            "kind": kind,
            "mime": mime,
            "size": stat.st_size,
            "mtime": _mtime_iso(stat.st_mtime),
            "mtime_epoch": stat.st_mtime,
        }

    walk = parallel_walk(
        base,
        transform=_entry,
        recursive=recursive,
        # Shared executor convention: 0 is the caller's explicit
        # "unbounded" sentinel.  ``recursive=false`` remains the way to ask
        # for immediate children only.
        max_depth=None if max_depth == 0 else max_depth,
    )
    all_entries = walk.items
    total_entries = len(all_entries)
    date_fields = [observed_field("mtime"), observed_field("mtime_epoch", epoch_seconds=True)]
    file_count_total = sum(entry["type"] == "file" for entry in all_entries)
    dir_count_total = sum(entry["type"] == "dir" for entry in all_entries)
    symlink_count_total = sum(entry["type"] == "symlink" for entry in all_entries)
    date_exclusions = {}

    if sort_by == "name":
        all_entries.sort(key=lambda e: (e["name"].casefold(), e["path"]))
    elif sort_by == "mtime":
        observed_dates = ObservedDates({**args, "field_roles": date_fields})
        all_entries = [entry for entry in all_entries
                       if observed_dates.check("mtime_epoch", entry) is not None]
        date_exclusions = observed_dates.exclusions()
        all_entries.sort(
            key=lambda e: (e["mtime_epoch"], e["path"]), reverse=True)
    elif sort_by == "size":
        all_entries.sort(key=lambda e: (e["size"], e["path"]), reverse=True)

    available_total = len(all_entries)
    entries = (all_entries if max_results == 0
               else all_entries[:max_results])
    truncated = len(entries) < available_total
    failed = [_walk_failure(error.path, error.reason)
              for error in walk.errors]

    out = {
        "ok": True,
        "entries": entries,
        "entry_field_roles": date_fields,
        **({"date_exclusions": date_exclusions} if date_exclusions else {}),
        "ok_count": len(entries),
        "fail_count": len(failed),
        "failed": failed,
        "metadata": {
            "path": str(base),
            "recursive": recursive,
            "count": len(entries),
            "available_total": available_total,
            "file_count_total": file_count_total,
            "dir_count_total": dir_count_total,
            "symlink_count_total": symlink_count_total,
            "truncated": truncated,
            "sort": sort_by,
            "visited_dirs": walk.visited_dirs,
            "walk_workers": walk.workers,
            "source_complete": walk.source_complete and not failed,
            **({"alias_resolved": alias_note} if alias_note else {}),
        },
    }
    if out["metadata"]["source_complete"]:
        out["authoritative_presentation"] = _count_presentation(
            base=base,
            recursive=recursive,
            max_depth=max_depth,
            shown=len(entries),
            total=total_entries,
            files=file_count_total,
            directories=dir_count_total,
            symlinks=symlink_count_total,
            truncated=truncated,
        )
    _apply_skipped_branches(out, failed, entries, base=base)
    if truncated:
        out.update({
            "truncated": True,
            "truncated_what": "entries",
            "used": len(entries),
            "available_total": available_total,
            "cap_field": "max_results",
            "cap_value": max_results,
        })
    return out
