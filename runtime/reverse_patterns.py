"""reverse_patterns.py — catalogo deterministico dei pattern di undo per Metnos.

Idea: il synt non scrive mai una funzione `reverse(plan, results)` libera.
Sceglie da un catalogo chiuso di pattern, dichiarandolo nel manifest:

    reverse_pattern = "swap_src_dst"
    # oppure multistage:
    reverse_pattern = ["swap_src_dst", "delete_created_dirs"]

L'`undo_last_turn` lookup priority:
    1. manifest.reverse_pattern  → esegue catalogo (deterministico).
    2. modulo.reverse(plan, results)  → fallback back-compat per executor manuali.
    3. niente  → skip (irreversible).

Aggiungere un pattern nuovo: definire la funzione + entry in `PATTERNS`.
Il vocabolario e' chiuso: synt non puo' inventare. Se un caso d'uso non
rientra → escalation a Roberto per progettare un pattern aggiuntivo.

Replica cross-language: i client remoti (Rust per Windows) replicano lo
stesso catalogo coi medesimi nomi.
"""
import hashlib
import shutil
from pathlib import Path

from logging_setup import get_logger
log = get_logger(__name__)


def file_recovery_pattern(executor, manifest, args):
    import filesystem_permissions as permissions
    operation = permissions.served_operation(manifest, args)
    pattern = {"move": "swap_src_dst", "delete": "restore_blob_backup",
               "mkdir": "delete_created_dirs"}.get(operation)
    declared = getattr(executor, "reverse_pattern", None)
    if pattern is None or pattern not in (declared if isinstance(declared, list) else [declared]):
        raise ValueError("undo type cannot recognize this interrupted effect")
    return pattern


def recognize_file(broker, pattern, item, evidence=None):
    """Recognize by undo type: None is pending, ambiguous evidence raises.
    Matching names alone never proves an effect.
    """
    import os
    import stat
    import filesystem_io as io
    import filesystem_permissions as permissions

    def identity(path, directory=False):
        broker.check(path, "write", **({"directory": True} if directory else {}))
        try:
            with io.parent(path) as (parent, name):
                if directory:
                    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                    if not stat.S_ISDIR(info.st_mode):
                        raise permissions.PermissionError("ERR_FS_SOURCE_CHANGED")
                    return [info.st_dev, info.st_ino]
                return list(broker._identity_at(parent, name))
        except FileNotFoundError:
            return None

    def digest(path):
        with io.parent(path) as (parent, name):
            fd = io.open_file(parent, name)
            try:
                return io.digest(fd, lambda: broker.check(path, "write"))
            finally:
                os.close(fd)

    if pattern not in {"swap_src_dst", "restore_blob_backup", "delete_created_dirs"}:
        raise permissions.PermissionError("ERR_FS_BROKER_UNSUPPORTED")
    moving, directory = pattern == "swap_src_dst", pattern == "delete_created_dirs"
    src = item["src"] if moving else item
    if evidence is None:
        before = identity(src, directory)
        row = {"before": before, "absent_dirs": []}
        if moving and (before is None or identity(item["dst"]) is not None):
            raise permissions.PermissionError("ERR_FS_SOURCE_CHANGED")
        parent = os.path.dirname(item["dst"]) if moving else src if directory else None
        while parent and identity(parent, True) is None:
            row["absent_dirs"].append(parent)
            parent = os.path.dirname(parent)
        if moving:
            if all(key in item for key in ("sha256", "size", "mtime")):
                fingerprint = item["sha256"]
                if (item["size"] != before[3] or item["mtime"] != before[2] / 1e9
                        or not isinstance(fingerprint, str) or len(fingerprint) != 64
                        or any(c not in "0123456789abcdef" for c in fingerprint)):
                    raise permissions.PermissionError("ERR_FS_SOURCE_CHANGED")
                row["sha256"] = fingerprint
            else:
                row["sha256"] = digest(src)
        elif not directory:
            with io.parent(src) as (parent, name):
                fd = io.open_file(parent, name)
                try:
                    row["blob_path"] = io.backup(fd, broker.turn_id, lambda: broker.check(src, "write"))
                    if list(io.identity(io.regular(fd))) != before:
                        raise permissions.PermissionError("ERR_FS_SOURCE_CHANGED")
                finally:
                    os.close(fd)
        return row
    before = evidence["before"]
    try:
        current = identity(src, directory)
    except permissions.PermissionError as exc:
        if not moving or str(exc) != "ERR_FS_LINK_REFUSED" or not broker._finish_linked_move(src, item["dst"], before):
            raise
        current = identity(src)
    if moving:
        destination = identity(item["dst"])
        if current is None and (destination == before or destination is not None
                and destination[3] == before[3] and digest(item["dst"]) == evidence["sha256"]):
            value = {"src": src, "dst": item["dst"], "moved": True, "_identity": destination,
                     "_sha256": evidence["sha256"], "_reconciled": True}
        elif current == before and destination is None:
            return None
        else:
            raise permissions.PermissionError("ERR_FS_SOURCE_CHANGED")
    elif directory:
        if current is None and before is None:
            return None
        if before is not None and current != before:
            raise permissions.PermissionError("ERR_FS_SOURCE_CHANGED")
        value = {"path": src, "created": before is None, "dirs_created": []}
    elif current is None:
        value = {"path": src, "deleted": True, "blob_path": evidence["blob_path"], "restore_mode": "create"}
    elif current == before:
        return None
    else:
        raise permissions.PermissionError("ERR_FS_SOURCE_CHANGED")
    # D2: folders absent before this request belong to it. Removal still
    # requires their exact identity and an empty folder in the ordinary undo.
    folders = [(path, identity(path, True)) for path in evidence["absent_dirs"]]
    folders = [(path, own) for path, own in folders if own is not None]
    value["_dirs_created" if moving else "dirs_created"] = [path for path, _ in folders]
    value["_dirs_created_ids"] = [own for _, own in folders]
    return value


# ---- Pattern: swap_src_dst -----------------------------------------------
# Inverso di un'operazione che ha registrato pair {src, dst} nei results.
# Es. move_files: i pair vengono ribaltati (dst -> src).

def _swap_src_dst(plan, results):
    """Inverso generico di un move che ha registrato pair {src, dst}.
    Riconosce due varianti dal payload del result:
      - FILESYSTEM: pair = {src: path, dst: path} → shutil.move(dst → src)
      - IMAP: pair = {account, src: folder, dst: folder, uid} → IMAP COPY
        + STORE \\Deleted + EXPUNGE in senso inverso.
    La distinzione e' basata sulla presenza di campi specifici:
    `account` + `uid` = IMAP; altrimenti = filesystem path.
    """
    pairs = (results or {}).get("results") or []
    if not pairs:
        return {"ok": True, "ok_count": 0, "fail_count": 0, "results": [], "failed": []}
    # Sniff: il primo pair ci dice il dominio. Schema accettati:
    #   FLAT IMAP:   {"account", "src": folder, "dst": folder, "uid", "message_id"}
    #   NESTED IMAP: {"src": {"account","folder","uid"}, "dst": {"account","folder","uid"}, "message_id"}
    #   FS:          {"src": "/path", "dst": "/path"}
    first = pairs[0] if isinstance(pairs[0], dict) else {}
    src_v = first.get("src")
    is_imap_flat = ("account" in first and "uid" in first)
    is_imap_nested = isinstance(src_v, dict) and "account" in src_v and "uid" in src_v
    if is_imap_flat or is_imap_nested:
        if is_imap_nested:
            # Normalizza nested → flat per il resto della pipeline.
            pairs = [_normalize_imap_pair(p) for p in pairs]
        return _swap_src_dst_imap(pairs)
    return _swap_src_dst_filesystem(pairs)


def _normalize_imap_pair(p):
    """Converte schema nested src/dst (dict) a flat (string + top-level account/uid).
    Schema input nested:
        {"src": {"account":a,"folder":f,"uid":u}, "dst": {"account":a,"folder":F,"uid":U}, "message_id":m}
    Schema output flat:
        {"account":a,"src":f,"dst":F,"uid":u,"message_id":m,"_dst_uid":U}
    L'`uid` flat e' quello della SORGENTE (per ricreare lo state pre-move).
    `_dst_uid` conserva il nuovo UID in destinazione (utile per debug/audit).
    """
    src, dst = p.get("src", {}), p.get("dst", {})
    if not isinstance(src, dict) or not isinstance(dst, dict):
        return p
    return {
        "account": src.get("account") or dst.get("account"),
        "src": src.get("folder"),
        "dst": dst.get("folder"),
        "uid": src.get("uid"),
        "_dst_uid": dst.get("uid"),
        "message_id": p.get("message_id"),
    }


def _swap_src_dst_filesystem(pairs):
    out, failed = [], []
    for i, p in enumerate(pairs):
        if p.get("copy"):
            # Copy never consumes its source. Overwritten targets belong to
            # restore_blob_backup; only newly created targets are removed.
            if p.get("created"):
                try:
                    Path(p["dst"]).unlink()
                    out.append({"path": p["dst"], "removed": True})
                except OSError as e:
                    failed.append({"index": i, "error": str(e)})
            continue
        src_now = Path(p["dst"])
        dst_back = Path(p["src"])
        if str(src_now) == str(dst_back):
            continue
        # The codes are those of the closed operation, so the answer says
        # why a file stayed in the same words on either path.
        if not src_now.exists():
            failed.append({"index": i, "path": str(src_now), "error_code": "ERR_FS_SOURCE_MISSING",
                           "error": f"dst no longer exists: {src_now}"})
            continue
        if dst_back.exists():
            failed.append({"index": i, "path": str(dst_back), "error_code": "ERR_FS_DEST_EXISTS",
                           "error": f"src position already occupied: {dst_back}"})
            continue
        try:
            dst_back.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src_now), str(dst_back))
            out.append({"src": str(src_now), "dst": str(dst_back)})
        except OSError as e:
            failed.append({"index": i, "error": str(e)})
    return {
        "ok": len(failed) == 0,
        "ok_count": len(out),
        "fail_count": len(failed),
        "results": out,
        "failed": failed,
    }


def _q_imap(name):
    """Quote IMAP folder names con spazi/non-ASCII (imaplib non quota auto)."""
    if name and (" " in name or any(ord(c) > 127 for c in name)):
        return f'"{name}"'
    return name


def _swap_src_dst_imap(pairs):
    """Ribalta IMAP move usando il `message_id` come ID stabile cross-folder.
    L'UID IMAP cambia fra cartelle (server-assigned al COPY): cercare per UID
    nella destinazione fallisce silenziosamente. Il Message-ID (header
    globally unique) sopravvive al COPY e permette di trovare la mail
    nella destinazione anche se il suo UID e' diverso.
    Senza message_id nel pair: skip + failed (e' un dato runtime mancante).
    """
    # runtime/ già su sys.path (reverse_patterns VIVE in runtime/).
    from mail_client import open_imap
    by_account = {}
    for p in pairs:
        by_account.setdefault(p["account"], []).append(p)
    out, failed = [], []
    for account, group in by_account.items():
        try:
            conn = open_imap(account)
        except Exception as e:
            for p in group:
                failed.append({"index": pairs.index(p), "uid": p.get("uid"),
                               "error": f"IMAP connect failed: {e}"})
            continue
        by_dst = {}
        for p in group:
            by_dst.setdefault(p["dst"], []).append(p)
        try:
            for dst_folder, dst_group in by_dst.items():
                sstatus, _ = conn.select(_q_imap(dst_folder), readonly=False)
                if sstatus != "OK":
                    for p in dst_group:
                        failed.append({"index": pairs.index(p), "uid": p.get("uid"),
                                       "error": f"select {dst_folder} failed"})
                    continue
                for p in dst_group:
                    src_back = p["src"]
                    mid = p.get("message_id")
                    if not mid:
                        # Senza message_id il reverse e' inaffidabile (UID diverso
                        # nelle folder). Dichiariamo fallito invece di tentare alla cieca.
                        failed.append({"index": pairs.index(p), "uid": p.get("uid"),
                                       "error": "missing message_id in result, cannot reliably reverse IMAP move"})
                        continue
                    # Cerca per Message-ID nella folder di destinazione (charset=None)
                    sstatus2, sdata = conn.uid("SEARCH", None, "HEADER", "Message-ID", mid)
                    if sstatus2 != "OK" or not sdata or not sdata[0]:
                        failed.append({"index": pairs.index(p), "uid": p.get("uid"),
                                       "error": f"message_id {mid} not found in {dst_folder}"})
                        continue
                    found_uids = sdata[0].split()
                    if not found_uids:
                        failed.append({"index": pairs.index(p), "uid": p.get("uid"),
                                       "error": f"message_id {mid} not found in {dst_folder}"})
                        continue
                    uid_in_dst = found_uids[0].decode() if isinstance(found_uids[0], bytes) else str(found_uids[0])
                    cstatus, _ = conn.uid("COPY", uid_in_dst, _q_imap(src_back))
                    if cstatus != "OK":
                        failed.append({"index": pairs.index(p), "uid": uid_in_dst,
                                       "error": f"COPY back to {src_back} failed: {cstatus}"})
                        continue
                    conn.uid("STORE", uid_in_dst, "+FLAGS", r"(\Deleted)")
                    out.append({"src": dst_folder, "dst": src_back,
                                "uid": uid_in_dst, "account": account,
                                "message_id": mid})
                try:
                    conn.expunge()
                except Exception as _e:  # silent swallow (auto-fixed)
                    log.warning("silent exception in %s: %s", __name__, _e)
        finally:
            try: conn.close()
            except Exception as _e:  # silent swallow (auto-fixed)
                log.warning("silent exception in %s: %s", __name__, _e)
            try: conn.logout()
            except Exception as _e:  # silent swallow (auto-fixed)
                log.warning("silent exception in %s: %s", __name__, _e)
    return {
        "ok": len(failed) == 0,
        "ok_count": len(out),
        "fail_count": len(failed),
        "results": out,
        "failed": failed,
    }


# ---- Pattern: delete_created_dirs ----------------------------------------
# Rimuove le directory tracciate in `results.dirs_created` se ancora vuote.
# Es. seconda fase di undo per move_files (rimuove dir create dal forward).
# A folder that is no longer empty stays and is reported, so the undo says it
# did not leave things as they were (17/11/2026: it was kept in silence).

def _delete_created_dirs(plan, results):
    dirs = (results or {}).get("dirs_created") or []
    sorted_dirs = sorted(dirs, key=lambda p: p.count("/"), reverse=True)
    out, failed = [], []
    for d_str in sorted_dirs:
        d = Path(d_str)
        if not d.exists() or not d.is_dir():
            continue
        try:
            if not any(d.iterdir()):
                d.rmdir()
                out.append({"path": d_str, "removed": True, "kind": "dir"})
            else:
                failed.append({"path": d_str, "kind": "dir",
                               "error_code": "ERR_FS_FOLDER_NOT_EMPTY",
                               "error": "directory not empty"})
        except OSError as e:
            failed.append({"path": d_str, "kind": "dir", "error": str(e)})
    return {
        "ok": len(failed) == 0,
        "ok_count": len(out),
        "fail_count": len(failed),
        "results": out,
        "failed": failed,
    }


# ---- Pattern: delete_created_paths ---------------------------------------
# Rimuove i path appena creati dal forward. Funziona su FILE e DIRECTORY
# (questi ultimi solo se ancora vuoti, per non perdere dati altrui).
# Sorgenti dei path da rimuovere:
#   1. `results.results[]` con `created=true` e `path` (convenzione canonica).
#   2. `results.dirs_created` (lista di str): directory parent create
#      indirettamente (es. mkdir -p dentro write_files).
# Order di rimozione: file prima, poi dir piu' profonde (per rimuovere
# i parent una volta vuoti).

def _changed_since(path, sha256) -> bool:
    """The file is no longer what the original operation left there."""
    if not isinstance(sha256, str) or not sha256:
        return False
    digest = hashlib.sha256()
    try:
        with Path(path).open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return True
    return digest.hexdigest() != sha256


def _same_folder(path: Path, identity) -> bool:
    """The folder is still the one the creation made (when it said which)."""
    if not (isinstance(identity, list) and len(identity) == 2
            and all(type(value) is int for value in identity)):
        return True
    try:
        info = path.lstat()
    except OSError:
        return False
    return [info.st_dev, info.st_ino] == identity


def _delete_created_paths(plan, results):
    entries = (results or {}).get("results") or []
    parent_dirs = (results or {}).get("dirs_created") or []
    files = []
    dirs = []
    changed = []
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("created"):
            continue
        p = Path(entry["path"])
        if p.is_file() and _changed_since(p, entry.get("sha256")):
            changed.append({"path": str(p), "error": "ERR_FS_SOURCE_CHANGED", "kind": "file"})
        elif p.is_file() or p.is_symlink():
            files.append(p)
        elif p.is_dir() and not _same_folder(p, entry.get("_identity")):
            # Another folder now has the name: it is not the request's.
            changed.append({"path": str(p), "error": "ERR_FS_SOURCE_CHANGED", "kind": "dir"})
        elif p.is_dir():
            dirs.append(p)
        elif not p.exists():
            # Path non esiste piu' (gia' rimosso): noop.
            continue
    for ds in parent_dirs:
        dirs.append(Path(ds))
    # File prima (cosi' poi le dir possono diventare vuote), poi dir
    # in ordine di profondita' decrescente.
    out, failed = [], changed
    for f in files:
        try:
            f.unlink()
            out.append({"path": str(f), "removed": True, "kind": "file"})
        except FileNotFoundError:
            continue
        except OSError as e:
            failed.append({"path": str(f), "error": str(e), "kind": "file"})
    dirs_sorted = sorted(set(dirs), key=lambda d: str(d).count("/"), reverse=True)
    for d in dirs_sorted:
        if not d.exists():
            continue
        if not d.is_dir():
            failed.append({"path": str(d), "error": "not a directory"})
            continue
        try:
            if not any(d.iterdir()):
                d.rmdir()
                out.append({"path": str(d), "removed": True, "kind": "dir"})
            else:
                failed.append({"path": str(d), "error": "directory not empty",
                               "error_code": "ERR_FS_FOLDER_NOT_EMPTY",
                               "kind": "dir"})
        except OSError as e:
            failed.append({"path": str(d), "error": str(e), "kind": "dir"})
    return {
        "ok": len(failed) == 0,
        "ok_count": len(out),
        "fail_count": len(failed),
        "results": out,
        "failed": failed,
    }


# ---- Pattern: restore_blob_backup ----------------------------------------
# Ripristina i blob salvati prima di un'operazione distruttiva (delete/write
# con overwrite). Schema results atteso:
#   FS:    {"path": str, "blob_path": str}   (blob_path = path al file blob su disco)
#   IMAP:  {"account": str, "folder": str, "blob_path": str}
#   FS write con overwrite: {"path": str, "prev_blob_path": str}
# Il blob e' i bytes letterali del file (FS) o raw RFC822 (IMAP).
# Compatibile con `blob_sha256` legacy (ricerca in METNOS_HISTORY_DIR).

def _restore_blob_backup(plan, results):
    import hashlib as _hashlib
    import os as _os
    import stat as _stat
    import tempfile as _tempfile
    from pathlib import Path as _Path
    import config as _C  # §7.11
    entries = (results or {}).get("results") or []
    out, failed = [], []
    history_root = _Path(_os.environ.get(
        "METNOS_HISTORY_DIR",
        _C.PATH_USER_DATA / "_history",
    ))
    imap_conns = {}  # account -> open IMAP connection (lazy)

    def _find_blob_path(entry):
        # Priorita': blob_path esplicito > prev_blob_path > sha256 lookup
        bp = entry.get("blob_path") or entry.get("prev_blob_path")
        if bp and _Path(bp).exists():
            return _Path(bp)
        sha = entry.get("blob_sha256") or entry.get("prev_blob_sha256")
        if sha:
            sha = sha.replace("sha256:", "")
            for cand in history_root.rglob(f"{sha}*"):
                if cand.is_file():
                    return cand
        return None

    try:
        for i, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            has_blob_reference = any(entry.get(key) for key in (
                "blob_path", "prev_blob_path", "blob_sha256",
                "prev_blob_sha256",
            ))
            # Multistage reverse patterns share the same result rows. A newly
            # created file belongs to delete_created_paths, not to this stage.
            # Skip non-applicable rows; a declared-but-missing blob below is
            # still a hard failure.
            if not has_blob_reference:
                continue
            blob_path = _find_blob_path(entry)
            if blob_path is None:
                failed.append({"index": i, "error": "blob not found",
                               "entry": entry})
                continue
            try:
                raw = blob_path.read_bytes()
            except Exception as e:
                failed.append({"index": i, "error": f"blob read failed: {e}",
                               "blob_path": str(blob_path)})
                continue
            expected_sha = (entry.get("blob_sha256")
                            or entry.get("prev_blob_sha256"))
            if isinstance(expected_sha, str):
                expected_sha = expected_sha.removeprefix("sha256:")
                if _hashlib.sha256(raw).hexdigest() != expected_sha:
                    failed.append({"index": i, "error": "blob integrity mismatch",
                                   "blob_path": str(blob_path)})
                    continue
            # Sniff: FS se ha "path", IMAP se ha "account"+"folder"
            if "path" in entry and "account" not in entry:
                target = _Path(entry["path"])
                temporary = None
                if entry.get("restore_mode") != "create" and _changed_since(
                        target, entry.get("sha256")):
                    failed.append({"index": i, "path": entry.get("path"),
                                   "error": "ERR_FS_SOURCE_CHANGED"})
                    continue
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    fd, temporary_name = _tempfile.mkstemp(
                        prefix=f".{target.name}.metnos-restore-",
                        dir=str(target.parent))
                    temporary = _Path(temporary_name)
                    with _os.fdopen(fd, "wb") as handle:
                        handle.write(raw)
                        handle.flush()
                        _os.fsync(handle.fileno())
                    mode = entry.get("mode")
                    if isinstance(mode, int) and not isinstance(mode, bool):
                        _os.chmod(temporary, _stat.S_IMODE(mode))
                    mtime_ns = entry.get("mtime_ns")
                    atime_ns = entry.get("atime_ns")
                    if (isinstance(mtime_ns, int) and not isinstance(mtime_ns, bool)
                            and isinstance(atime_ns, int)
                            and not isinstance(atime_ns, bool)):
                        _os.utime(temporary, ns=(atime_ns, mtime_ns))
                    if entry.get("restore_mode") == "create":
                        if _os.path.lexists(target):
                            raise FileExistsError(
                                "restore destination is occupied")
                        _os.link(temporary, target)
                    else:
                        _os.replace(temporary, target)
                    out.append({"path": str(target),
                                "bytes_restored": len(raw),
                                "blob_path": str(blob_path)})
                except Exception as e:
                    failed.append({"index": i, "path": entry.get("path"),
                                   "error": f"write failed: {e}"})
                finally:
                    if temporary is not None:
                        try:
                            temporary.unlink()
                        except FileNotFoundError:
                            pass
            elif "account" in entry and "folder" in entry:
                account = entry["account"]
                folder = entry["folder"]
                try:
                    if account not in imap_conns:
                        # runtime/ già su sys.path (reverse_patterns VIVE in runtime/).
                        from mail_client import open_imap
                        imap_conns[account] = open_imap(account)
                    M = imap_conns[account]
                    fname = _q_imap(folder)  # _q_imap fa già il check spazi/non-ASCII
                    typ, _ = M.append(fname, None, None, raw)
                    if typ != "OK":
                        failed.append({"index": i, "error": f"IMAP append failed: {typ}",
                                       "account": account, "folder": folder})
                        continue
                    out.append({"account": account, "folder": folder,
                                "bytes_restored": len(raw),
                                "blob_path": str(blob_path),
                                "message_id": entry.get("message_id")})
                except Exception as e:
                    failed.append({"index": i, "account": account, "folder": folder,
                                   "error": f"IMAP restore failed: {e}"})
            else:
                failed.append({"index": i, "error": "unknown entry shape (no path/account)",
                               "entry": entry})
    finally:
        for conn in imap_conns.values():
            try: conn.logout()
            except Exception as _e:  # silent swallow (auto-fixed)
                log.warning("silent exception in %s: %s", __name__, _e)
    return {
        "ok": len(failed) == 0,
        "ok_count": len(out),
        "fail_count": len(failed),
        "results": out,
        "failed": failed,
    }


# ---- Pattern: restore_trashed_files --------------------------------------
# Ripristina file Drive spostati nel cestino. Gli ID non vengono ricavati da
# locator o query: sono quelli esatti registrati dal forward in `_undo.ids`.

def _restore_trashed_files(plan, results):
    undo_meta = ((results or {}).get("_undo")
                 if isinstance(results, dict) else None)
    ids = undo_meta.get("ids") if isinstance(undo_meta, dict) else None
    scope = undo_meta.get("scope") if isinstance(undo_meta, dict) else None
    if (not isinstance(scope, dict)
            or scope.get("client") != "google_workspace"):
        return {
            "ok": False, "ok_count": 0, "fail_count": 1,
            "results": [], "failed": [{
                "error": "restore_trashed_files requires google_workspace scope",
            }],
        }
    if (not isinstance(ids, list) or not ids
            or any(not isinstance(fid, str) or not fid.strip() for fid in ids)):
        return {
            "ok": False, "ok_count": 0, "fail_count": 1,
            "results": [], "failed": [{
                "error": "restore_trashed_files requires recorded exact ids",
            }],
        }
    from backends.files import google_workspace
    return google_workspace.restore_trashed({"ids": ids})


# ---- Catalog -------------------------------------------------------------

PATTERNS = {
    "swap_src_dst":         _swap_src_dst,
    "delete_created_dirs":  _delete_created_dirs,
    "delete_created_paths": _delete_created_paths,
    "restore_blob_backup":  _restore_blob_backup,
    "restore_trashed_files": _restore_trashed_files,
}

# 5° famiglia `delete_<object>_by_id` (ADR 0123 §2.3): registrata in-place dal
# patch module per evitare di duplicare il registry per oggetto.
import sys as _sys  # noqa: E402
from reverse_patterns_patch import register_delete_by_id_pattern as _register_by_id  # noqa: E402
_register_by_id(_sys.modules[__name__])
del _sys, _register_by_id


# ---- Reverse REMOTO come chiamate-executor (C7 CP4, 5/7/2026) --------------
# Un'op eseguita su un DEVICE si ribalta sullo STESSO device (§2.9): i pattern
# fs puri-path sono espressi come chiamate agli executor mutanti già
# device-abili, accodate al device da undo_last_turn. NIENTE replica del
# catalogo in Rust: i rail (coda firmata + executor firmati) bastano.
# `restore_blob_backup` usa copie dai blob privati del dispositivo o del
# server: l'autorizzazione richiede il turno originale dello stesso utente,
# una ricevuta verificata e i permessi correnti sulla destinazione.

def build_remote_reverse_calls(names, plan: dict, results: dict, *,
                               module_executor: str | None = None) -> dict:
    """Traduce i reverse_pattern in chiamate executor eseguibili sul device.

    Ritorna {"calls": [{"executor", "args", "operation"?}...],
    "unsupported": [pattern...]}. `module.reverse` diventa l'entrypoint
    `reverse` dello STESSO bundle firmato quando il chiamante passa il nome
    dell'executor; gli altri pattern restano normali invocazioni executor.
    Deterministico, nessun side-effect. Un pattern senza traduzione finisce
    in `unsupported` (il chiamante riporta onesto §2.8, mai silenzio)."""
    if isinstance(names, str):
        names = [names]
    calls, unsupported = [], []
    res = results or {}
    for n in names or []:
        if n == "swap_src_dst":
            pairs = [p for p in (res.get("results") or [])
                     if isinstance(p, dict) and p.get("src") and p.get("dst")
                     and "account" not in p and not isinstance(p.get("src"), dict)]
            # Schema executor: entries=[{src}] + dst_template (§2.2). Reverse
            # generale: nome INVARIATO → un gruppo per cartella-sorgente con
            # {name}; RENAME → chiamata singola con template letterale (path
            # esatto). Semantica = _swap_src_dst_filesystem (parents=True,
            # overwrite=False → posizione occupata = fallito onesto).
            # Stringhe ORIGINALI preservate (mai riscrivere i separatori:
            # il device può essere Windows con '/' o '\\' misti); PurePath
            # solo per estrarre il NOME.
            from pathlib import PureWindowsPath, PurePosixPath
            def _name(x):
                return (PureWindowsPath(x) if ("\\" in x or ":" == x[1:2])
                        else PurePosixPath(x)).name
            groups, singles = {}, []
            copied = {}
            for p in pairs:
                now, back = str(p["dst"]), str(p["src"])
                if p.get("copy") or (plan or {}).get("copy"):
                    if p.get("created"):
                        copied.setdefault(p.get("destination_scope", "device"), []).append(now)
                    continue
                if now == back:
                    continue
                n_now, n_back = _name(now), _name(back)
                if n_now == n_back and len(back) > len(n_back):
                    parent = back[: -len(n_back)].rstrip("/\\")
                    groups.setdefault(parent, []).append(now)
                else:
                    singles.append((now, back))
            for scope, paths in copied.items():
                for start in range(0, len(paths), 100):
                    calls.append({"executor": "delete_files", "args": {
                        "paths": paths[start:start + 100], "client": "local", "location": scope}})
            for parent, paths in groups.items():
                for start in range(0, len(paths), 100):
                    calls.append({"executor": "move_files",
                              "args": {"entries": [{"src": x} for x in paths[start:start + 100]],
                                       "dst_template": parent + "/{name}",
                                       "parents": True, "client": "local"}})
            for now, back in singles:
                calls.append({"executor": "move_files",
                              "args": {"entries": [{"src": now}],
                                       "dst_template": back,
                                       "parents": True, "client": "local"}})
        elif n == "delete_created_paths":
            # What the operation left is what may go: a file changed since
            # then is the user's, and the device refuses to delete it.
            created = {}
            for entry in res.get("results") or []:
                if isinstance(entry, dict) and entry.get("created") and entry.get("path"):
                    created.setdefault(entry.get("destination_scope", "device"), []).append(entry)
            for scope, rows in created.items():
                for start in range(0, len(rows), 100):
                    chunk = rows[start:start + 100]
                    args = {"paths": [row["path"] for row in chunk],
                            "client": "local", "location": scope}
                    expected = {row["path"]: row["sha256"] for row in chunk if row.get("sha256")}
                    if expected:
                        args["expected_sha256"] = expected
                    calls.append({"executor": "delete_files", "args": args})
            parent_dirs = res.get("dirs_created") or []
            if parent_dirs:
                calls.append({"executor": "delete_dirs",
                              "args": {"paths": sorted(
                                  set(parent_dirs),
                                  key=lambda d: str(d).count("/"),
                                  reverse=True)}})
        elif n == "delete_created_dirs":
            dirs = res.get("dirs_created") or []
            if dirs:
                calls.append({"executor": "delete_dirs",
                              "args": {"paths": sorted(
                                  set(dirs), key=lambda d: str(d).count("/"),
                                  reverse=True)}})
        elif n == "restore_blob_backup":
            # Round-trip SENZA blob sul filo (ADR 0183 D3 chiuso 6/7): il blob
            # sta SUL DEVICE (local.delete lo scrive lì prima dell'unlink).
            # Restore = COPIA device-locale blob→path (6/7: copy, NON move —
            # un blob DEDUPLICATO per sha256 serve N path; consumarlo al primo
            # restore lasciava i duplicati senza sorgente, bug live 33/488).
            # BATCH a chunk (6/7): una chiamata per-file moriva sul
            # wall-timeout dell'executor undo con centinaia di file;
            # entries=[{src,dst}] + template "{dst}" (entry-passthrough in
            # _entry_fields). Runtime device STANTIO (shim pre-6/7): "{dst}"
            # → ERR_TEMPLATE_FAIL per-item onesto, ritentabile dopo il
            # restart del daemon. Righe senza blob_path → unsupported onesto.
            _CHUNK = 100
            batches = {}
            missing_blob = False
            for entry in (res.get("results") or []):
                if not isinstance(entry, dict):
                    continue
                bp, path = entry.get("prev_blob_path") or entry.get("blob_path"), entry.get("dst") or entry.get("path")
                if bp and path:
                    scope = entry.get("destination_scope", "device")
                    overwrite = bool(entry.get("prev_blob_path")) and entry.get("restore_mode") != "create"
                    item = {"src": str(bp), "dst": str(path)}
                    # The same rule for an overwrite: put back only over what
                    # the operation wrote, never over a later change.
                    if overwrite and entry.get("sha256"):
                        item["expected_sha256"] = entry["sha256"]
                    batches.setdefault((scope, overwrite), []).append(item)
                elif path and not entry.get("created") and not entry.get("skipped"):
                    missing_blob = True
            for (scope, overwrite), batch in batches.items():
                for i in range(0, len(batch), _CHUNK):
                    calls.append({"executor": "move_files",
                              "args": {"entries": batch[i:i + _CHUNK],
                                       "dst_template": "{dst}",
                                       "parents": True,
                                       "copy": True,
                                       "overwrite": overwrite,
                                       "source_location": scope,
                                       "destination_location": scope,
                                       "client": "local"}})
            if missing_blob:
                unsupported.append(n + ":righe-senza-blob")
        elif n == "restore_trashed_files" and not any(
                isinstance(e, dict) and "account" in e for e in res.get("results") or []):
            continue
        elif n == "module.reverse" and module_executor:
            calls.append({
                "executor": module_executor,
                "operation": "reverse",
                "args": {"plan": plan or {}, "results": results or {}},
            })
        else:
            unsupported.append(n)
    return {"calls": calls, "unsupported": unsupported}


def handles_server_reverse(name: str, results: dict) -> bool:
    """Recognize signed reverse patterns that use a server receipt."""
    if not isinstance(results, dict):
        return False
    context = results.get("_filesystem")
    if not isinstance(context, dict):
        return False
    operation = context.get("operation")
    if isinstance(operation, str):
        from filesystem_permissions import LOCAL_RECORD_OPERATIONS
        if operation in LOCAL_RECORD_OPERATIONS:
            from server_local_records import REVERSE_PATTERNS

            return REVERSE_PATTERNS[operation] == name
    if name != "module.reverse":
        return False
    manifest, args = context.get("manifest"), context.get("args")
    if not isinstance(manifest, dict) or not isinstance(args, dict):
        return False
    import filesystem_permissions as permissions
    try:
        return permissions.served_operation(manifest, args) == "rmdir"
    except permissions.PermissionError:
        return False


def apply_pattern(name: str, plan: dict, results: dict, *, catalog=None,
                  actor: str | None = None) -> dict:
    """Esegue un pattern singolo. Errore esplicito se nome non in catalog."""
    fn = PATTERNS.get(name)
    if fn is None and not handles_server_reverse(name, results):
        return {"ok": False, "error": f"unknown reverse_pattern: {name!r}; valid: {sorted(PATTERNS.keys())}"}
    if (results or {}).get("_filesystem"):
        from server_filesystem import undo_stage, undo_seconds_remaining
        return undo_stage(name, results, plan=plan, actor=actor, timeout_s=undo_seconds_remaining())
    try:
        if getattr(fn, "_metnos_catalog_required", False):
            return fn(plan or {}, results or {}, catalog=catalog)
        return fn(plan or {}, results or {})
    except Exception as e:
        return {"ok": False, "error": f"pattern {name!r} raised: {e}"}


def apply_patterns(names, plan: dict, results: dict, *, catalog=None,
                   actor: str | None = None) -> dict:
    """Esegue uno o piu' pattern in ordine (multistage). Aggrega risultati."""
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list):
        return {"ok": False, "error": f"reverse_pattern must be string or list, got {type(names).__name__}"}
    stages = []
    overall_ok = True
    total_ok = 0
    total_fail = 0
    for n in names:
        r = apply_pattern(n, plan, results, catalog=catalog, actor=actor)
        stages.append({"pattern": n, "result": r})
        if r.get("ok", True) is False:
            overall_ok = False
        total_ok += r.get("ok_count", 0)
        total_fail += r.get("fail_count", 0)
    return {
        "ok": overall_ok,
        "ok_count": total_ok,
        "fail_count": total_fail,
        "stages": stages,
    }
