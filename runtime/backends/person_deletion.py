"""delete_persons — rimuove persone dal registro nominale.

Pattern §2.1 (vettoriale per costruzione): accetta sia singolare (`name`)
che plurale (`names`/`entries` da from_step) che `all=true` per purge.
Output sempre `results: list`.

§2.3 reversibile (module.reverse): prima di cancellare, ogni persona viene
esportata in un blob (riga + esempi + embedding); `reverse()` la reinserisce
verbatim. Undo onesto solo per i record con backup riuscito.

Disambiguation pattern (ADR 0090): se almeno un nome matcha piu' slug,
ritorna `decision="needs_inputs"` con un dialogo `choice_with_preview`
per slug ambiguo. I non-ambigui vengono cancellati subito; gli ambigui
attendono la scelta.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
from pathlib import Path

from messages import get as _msg
from persons_registry import PersonsRegistry, slugify


def _persons_db_path() -> Path | None:
    v = os.environ.get("METNOS_USER_DATA")
    return (Path(v) / "persons.sqlite") if v else None


def _is_dry_run() -> bool:
    return os.environ.get("METNOS_DRY_RUN", "0") == "1"


def _backup_dir() -> Path:
    """Dir blob di backup-persona del turno (§2.3, come delete_files)."""
    history = os.environ.get("METNOS_HISTORY_DIR")
    if not history:
        import config as _C  # §7.11
        history = str(_C.PATH_USER_DATA / "_history")
    turn_id = os.environ.get("METNOS_TURN_ID") or "no_turn"
    return Path(history) / turn_id / "persons_backup"


def _copy_crop_dir(src_dir: Path, dst_dir: Path) -> set[str]:
    """Copy the complete crop directory and verify each destination."""
    try:
        if src_dir.is_symlink() or dst_dir.is_symlink():
            raise OSError(errno.EINVAL, os.strerror(errno.EINVAL), src_dir)
        files = list(src_dir.iterdir())
    except FileNotFoundError:
        return set()
    if files:
        dst_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    for source in files:
        target = dst_dir / source.name
        info = source.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or target.is_symlink():
            raise OSError(errno.EINVAL, os.strerror(errno.EINVAL), source)
        shutil.copy2(source, target)
        with target.open("rb") as copy:
            if copy.read() != source.read_bytes():
                raise OSError(errno.EIO, os.strerror(errno.EIO), target)
            os.fsync(copy.fileno())
    return {f.name for f in files}


def _prepare_backup(reg, slug, root, *, strict_crops):
    if slugify(slug) != slug:
        raise OSError(errno.EINVAL, os.strerror(errno.EINVAL))
    dump = reg.export_person(slug)
    if dump is None or dump["person"]["n_examples"] != len(dump["examples"]):
        raise OSError(errno.EIO, os.strerror(errno.EIO))
    crop_dir = reg.examples_dir(slug)
    if strict_crops and any(Path(example["image_path"]).parent != crop_dir
                            for example in dump["examples"]):
        raise OSError(errno.EINVAL, os.strerror(errno.EINVAL))

    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    stage = Path(tempfile.mkdtemp(prefix="person-", dir=root))
    try:
        backup_path = stage / f"{slug}.json"
        snapshot = json.dumps(dump, ensure_ascii=False).encode("utf-8")
        with backup_path.open("xb+") as copy:
            copy.write(snapshot)
            copy.flush()
            os.fsync(copy.fileno())
            copy.seek(0)
            if copy.read() != snapshot:
                raise OSError(errno.EIO, os.strerror(errno.EIO), backup_path)
        copied = _copy_crop_dir(crop_dir, stage / f"{slug}_crops")
        for example in dump["examples"]:
            crop = Path(example["image_path"])
            if crop.is_relative_to(crop_dir) and str(crop.relative_to(crop_dir)) not in copied:
                raise OSError(errno.ENOENT, os.strerror(errno.ENOENT), crop)
        return backup_path, dump, copied
    except (OSError, sqlite3.Error, ValueError):
        shutil.rmtree(stage, ignore_errors=True)
        raise


def _delete_with_backups(reg, selected, root, open_writer):
    if not selected:
        return []
    staged = []
    stage_error = "undo_backup_failed"
    writer = reg
    try:
        for slug, display in dict(selected).items():
            path, dump, copied = _prepare_backup(reg, slug, root, strict_crops=open_writer is not None)
            entry = [slug, display, path, dump, copied, None]
            staged.append(entry)
            if open_writer:
                entry[-1] = {"slug": slug, "directory": path.parent.name,
                             "db": _file_digest(path),
                             "crops": {name: _file_digest(path.parent / f"{slug}_crops" / name)
                                       for name in sorted(copied)}}
        stage_error = "storage_error"
        writer = open_writer() if open_writer else reg
        writer.delete_snapshots([row[3] for row in staged])
    except (OSError, sqlite3.Error, ValueError) as ex:
        for _, _, path, _, _, _ in staged:
            shutil.rmtree(path.parent, ignore_errors=True)
        if writer is not reg:
            writer.close()
        return [{"slug": slug, "error": _msg("ERR_IO", detail=str(ex)),
                 "error_class": stage_error}]

    results = []
    try:
        for slug, display, path, dump, copied, index in staged:
            row = {"slug": slug, "name": display, "backup_path": str(path),
                   "removed_examples": len(dump["examples"]), "removed_example_files": 0}
            if index is not None:
                row["_backup_index"] = index
            crop_dir = path.parent / f"{slug}_crops"
            try:
                row["removed_example_files"] = writer.purge_example_files(slug, backup_dir=crop_dir)
                if row["removed_example_files"] != len(copied):
                    raise OSError(errno.EIO, os.strerror(errno.EIO), writer.examples_dir(slug))
            except OSError as ex:
                row.update(error=_msg("ERR_IO", detail=str(ex)), error_class="crop_cleanup_failed")
            results.append(row)
    finally:
        if writer is not reg:
            writer.close()
    return results


def _file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _delete_result(attempted: list[dict]) -> dict:
    results = [row for row in attempted if row.get("backup_path")]
    failed = [{"slug": row["slug"], "error": row["error"], "error_class": row["error_class"]}
              for row in attempted if "error" in row]
    out = {"ok": not failed, "results": results, "n_removed": len(results),
           "removed_examples_total": sum(row["removed_examples"] for row in results)}
    if failed:
        out.update(error=failed[0]["error"], error_class=failed[0]["error_class"],
                   failed=failed, partial=bool(results))
    return out


def restore_snapshot(reg, dump, crop_backup, *, strict_crops=False):
    slug = dump["person"]["slug"]
    if strict_crops or reg.get(slug) is None:
        _copy_crop_dir(crop_backup, reg.examples_dir(slug))
    return reg.restore_person(dump)


def reverse(plan, results):
    """Undo §2.3 (module.reverse): ripristina le persone cancellate dai blob di
    backup. Reversibile solo per i result con `backup_path` (export riuscito);
    senza backup → quella persona non e' ribaltabile (conta come fail onesto).
    """
    res = results or {}
    rows = res.get("results") or []
    reg = PersonsRegistry(db_path=_persons_db_path())
    out, failed = [], []
    try:
        for r in rows:
            if not isinstance(r, dict):
                continue
            bp = r.get("backup_path")
            if not bp:
                failed.append({"slug": r.get("slug"),
                               "error": "no backup_path: non ripristinabile"})
                continue
            try:
                dump = json.loads(Path(bp).read_text(encoding="utf-8"))
                slug = dump["person"]["slug"]
                rr = restore_snapshot(reg, dump, Path(bp).parent / f"{slug}_crops")
                if rr.get("restored"):
                    out.append({"slug": rr["slug"],
                                "restored_examples": rr.get("restored_examples", 0)})
                else:
                    # slug gia' presente = gia' ripristinato/mai cancellato: noop ok
                    out.append({"slug": rr["slug"], "restored_examples": 0,
                                "note": rr.get("reason")})
            except (OSError, sqlite3.Error, KeyError, TypeError, ValueError) as ex:
                failed.append({"slug": r.get("slug"), "error": _msg("ERR_IO", detail=str(ex))})
    finally:
        reg.close()
    return {"ok": len(failed) == 0, "ok_count": len(out),
            "fail_count": len(failed), "results": out, "failed": failed}


def _coalesce_targets(args) -> tuple[list[str], str | None]:
    """Estrae la lista di nomi target da args.

    Sorgenti accettate (priorita' in ordine):
      1. `all=true` → sentinel ["__ALL__"], caller espande via list_all.
      2. `names: list[str]` (plurale canonico §2.1).
      3. `name: str` (singolare, len-1 list, §2.4 compound). Ha priorita'
         su `entries` perche' il PLANNER spesso passa entrambi quando
         pipeline da find_files (errato) → delete_persons; il `name`
         esplicito e' l'intent reale (10/5/2026 fix).
      4. `entries: list[dict]` (da from_step di get_persons): estrae
         `.name` (o `.slug` come fallback). Solo se nessuno dei
         precedenti e' presente.
    """
    # §2.9 (mai delete più ampio del richiesto) + §2.4 (tolleranza al
    # confine): `all=true` è PURGE totale, ma se c'è un target ESPLICITO
    # (names/name/entries) il target VINCE e `all` è ignorato come spurio.
    # Bug live 6/7: il proposer LLM emetteva `{names:["Mario"], all:true}`
    # → «cancella Mario» purgava TUTTO il registro. Lettura sicura: la
    # richiesta era mirata, si esegue il mirato. `all` da solo (nessun
    # target) resta il purge legittimo di «cancella tutti». Difesa
    # deterministica al confine: protegge da OGNI sorgente (proposer, cache
    # stantia, chiamata diretta) — §7.9.
    _has_target = bool(args.get("names") or args.get("name")
                       or args.get("chosen_slugs") or args.get("entries"))
    if bool(args.get("all")) and not _has_target:
        return ["__ALL__"], None

    names = args.get("names")
    if names is not None:
        if not isinstance(names, list):
            return [], "names must be a list of strings"
        out: list[str] = []
        for v in names:
            if not isinstance(v, str) or not v.strip():
                return [], "each name must be a non-empty string"
            out.append(v.strip())
        if not out:
            return [], "names must be non-empty"
        return out, None

    name = args.get("name")
    if isinstance(name, str) and name.strip():
        return [name.strip()], None

    entries = args.get("entries")
    if entries is not None:
        if not isinstance(entries, list):
            return [], "entries must be a list of dicts"
        out2: list[str] = []
        for e in entries:
            if not isinstance(e, dict):
                continue
            v = e.get("name") or e.get("slug")
            if isinstance(v, str) and v.strip():
                out2.append(v.strip())
        if not out2:
            return [], "no usable name/slug in entries (use `name` for a single person)"
        return out2, None

    if name is None:
        return [], "must provide one of: names, entries, name, all=true"
    if not isinstance(name, str):
        return [], "name must be a string"
    return [], "name must be non-empty"


def _build_preview_options(reg: PersonsRegistry, slugs: list[str]) -> list[dict]:
    options_pv: list[dict] = []
    for s in slugs:
        entry = reg.get(s)
        if not entry:
            continue
        display = entry.get("name") or s
        n = int(entry.get("n_examples") or 0)
        examples = entry.get("examples") or []
        if not examples:
            continue
        ex0 = examples[0]
        img_path = ex0.get("image_path")
        face_box = ex0.get("face_box")
        if not isinstance(img_path, str) or not img_path:
            continue
        if isinstance(face_box, (list, tuple)) and len(face_box) == 4:
            fb_str = ",".join(str(int(v)) for v in face_box)
            preview = f"{img_path}#bbox={fb_str}"
        else:
            preview = img_path
        options_pv.append({
            "value": s,
            "label": f"{display} ({n} esempi)",
            "preview_image_path": preview,
        })
    return options_pv


def invoke(args, *, open_reader=None, open_writer=None, backup_root=None):
    chosen_slug = args.get("chosen_slug")
    chosen_slugs = args.get("chosen_slugs")
    multistep_keys = [
        k for k in args.keys()
        if isinstance(k, str) and k.startswith("chosen_slug__")
    ]
    has_post_disambig = bool(
        chosen_slug or chosen_slugs or multistep_keys
    )

    if has_post_disambig:
        targets, err = [], None
    else:
        targets, err = _coalesce_targets(args)
        if err is not None:
            return {"ok": False, "error": err}

    dry_run = args.get("dry_run") is True or _is_dry_run()
    try:
        reg = open_reader() if open_reader else PersonsRegistry(db_path=_persons_db_path(), read_only=dry_run)
    except (OSError, sqlite3.Error) as ex:
        return {"ok": False, "error": _msg("ERR_IO", detail=str(ex)),
                "error_class": "storage_error", "results": [],
                "n_removed": 0, "removed_examples_total": 0}

    if dry_run:
        try:
            if targets == ["__ALL__"]:
                all_entries = reg.list_all()
                would_remove = [
                    {"slug": e["slug"], "name": e.get("name", e["slug"]),
                     "n_examples": int(e.get("n_examples") or 0)}
                    for e in all_entries
                ]
            else:
                would_remove = []
                for nm in targets:
                    for s in reg.resolve_name(nm):
                        e = reg.get(s)
                        if e is None:
                            continue
                        would_remove.append({
                            "slug": s, "name": e.get("name", s),
                            "n_examples": int(e.get("n_examples") or 0),
                        })
        finally:
            reg.close()
        return {
            "ok": True, "dry_run": True,
            "would_remove": would_remove,
            "n_candidates": len(would_remove),
        }

    try:
        results: list[dict] = []
        selected: list[tuple[str, str]] = []
        root = backup_root if backup_root is not None else _backup_dir()
        unknown_names: list[str] = []
        ambiguous_dialogs: list[dict] = []

        # Resume callback post-disambig: cancella SOLO gli slug scelti.
        post_disambig: list[str] = []
        if isinstance(chosen_slugs, list):
            post_disambig.extend(
                str(s) for s in chosen_slugs if isinstance(s, str) and s
            )
        if isinstance(chosen_slug, str) and chosen_slug:
            post_disambig.append(chosen_slug)
        # Slugs scelti via dialog multi-step (var name: chosen_slug__<nm>).
        for k, v in args.items():
            if (isinstance(k, str) and k.startswith("chosen_slug__")
                    and isinstance(v, str) and v):
                post_disambig.append(v)
        if post_disambig:
            for cs in post_disambig:
                entry = reg.get(cs)
                if entry is None or entry["slug"] != cs:
                    results.append({"slug": cs, "error": _msg("ERR_SLUG_NOT_FOUND", slug=cs),
                                    "error_class": "not_found"})
                    continue
                selected.append((entry["slug"], entry["name"]))
            return _delete_result(results + _delete_with_backups(reg, selected, root, open_writer))

        if targets == ["__ALL__"]:
            all_entries = reg.list_all()
            if not all_entries:
                return {
                    "ok": True, "results": [],
                    "n_removed": 0, "removed_examples_total": 0,
                    "final_message_hint": _msg("MSG_PERSONS_LIST_EMPTY"),
                }
            for e in all_entries:
                slug = e["slug"]
                display = e.get("name") or slug
                selected.append((slug, display))
            return _delete_result(_delete_with_backups(reg, selected, root, open_writer))

        for nm in targets:
            slugs = reg.resolve_name(nm)
            if not slugs:
                unknown_names.append(nm)
                continue
            if len(slugs) == 1:
                entry = reg.get(slugs[0])
                display = entry["name"] if entry else slugs[0]
                selected.append((slugs[0], display))
                continue
            options_pv = _build_preview_options(reg, slugs)
            ambiguous_dialogs.append({
                "var": f"chosen_slug__{nm}",
                "prompt": _msg("MSG_PERSONS_PICK_VISUAL", name=nm),
                "schema": {"kind": "choice_with_preview",
                            "options": options_pv},
            })

        results = _delete_with_backups(reg, selected, root, open_writer)
        outcome = {**_delete_result(results), "unknown_names": unknown_names}
        if not outcome["ok"]:
            return outcome

        if ambiguous_dialogs:
            ambiguous_names = [d["var"].split("__", 1)[1] for d in ambiguous_dialogs]
            payload = {
                "title": _msg(
                    "MSG_PERSONS_AMBIGUOUS_NAME",
                    name=", ".join(ambiguous_names),
                ),
                "dialog": ambiguous_dialogs,
                "fmt": "auto",
                "on_complete": {
                    "type": "resume_executor_with_values",
                    "executor": "delete_persons",
                    "args_base": {},
                },
            }
            return {
                **outcome,
                "decision": "needs_inputs",
                "needs_inputs": payload,
                "ambiguous": True,
                "final_message_hint": payload["title"],
            }

        if unknown_names and not results:
            return {
                "ok": False, "results": [],
                "error": "unknown_name",
                "unknown_names": unknown_names,
                "final_message_hint": _msg(
                    "MSG_PERSONS_UNKNOWN_NAME",
                    name=", ".join(unknown_names),
                ),
            }

        return outcome
    finally:
        reg.close()
