"""The two fixed local record stores served by the filesystem broker."""

import hashlib
import json
import os
import re
import sqlite3
import stat
from functools import partial
from pathlib import Path

import config
import devices
import filesystem_io as io
import filesystem_permissions as permissions


REVERSE_PATTERNS = {"remove_calendar_events": "restore_event",
                    "remove_person_records": "restore_person"}


def _owner(owner):
    if not owner or owner != devices.host_user_id():
        raise permissions.PermissionError("ERR_FS_PERMISSION_REQUIRED")


def binding(owner, turn, op, operation):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", turn or "") or not op:
        raise permissions.PermissionError("ERR_FS_INVOCATION_INVALID")
    return {"owner": owner, "turn": turn, "op": op, "operation": operation}


def _check_path(path, *, folder=False):
    if not path.is_absolute() or ".." in path.parts:
        raise permissions.PermissionError("ERR_FS_PATH_INVALID")
    try:
        with io.parent(os.fspath(path), internal=True) as (parent, name):
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            valid = stat.S_ISDIR(info.st_mode) if folder else (
                stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
            if not valid:
                raise permissions.PermissionError("ERR_FS_LINK_REFUSED")
            return True
    except FileNotFoundError:
        return False
    except NotADirectoryError as exc:
        raise permissions.PermissionError("ERR_FS_LINK_REFUSED") from exc


def _history(context, leaf):
    root = Path(os.environ.get("METNOS_HISTORY_DIR") or config.PATH_USER_DATA / "_history")
    result = root / context["turn"] / leaf
    _check_path(result, folder=True)
    return result


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _digest_text(digest):
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise permissions.PermissionError("ERR_FS_AUTHORITY_INVALID")
    return digest


def _read_file(path):
    with io.parent(os.fspath(path), internal=True) as (parent, name):
        with os.fdopen(io.open_file(parent, name), "rb") as source:
            return source.read()


def _verified(path, digest):
    read = _read_file(path)
    if _hash(read) != _digest_text(digest):
        raise permissions.PermissionError("ERR_FS_HASH_MISMATCH")
    return read


def _calendar_path():
    from backends.events.local_ics import _storage_path

    path = _storage_path()
    _check_path(path)
    return path


def _replace_calendar(path, expected, updated):
    with io.parent(os.fspath(path), internal=True) as (parent, name):
        old = io.existing(parent, name)
        if old is None:
            previous, mode = None, 0o600
        else:
            with os.fdopen(old, "rb") as source:
                previous = source.read()
                mode = stat.S_IMODE(os.fstat(source.fileno()).st_mode)
        if previous != expected:
            raise permissions.PermissionError("ERR_FS_SOURCE_CHANGED")
        temp, fd = io.stage(parent)
        try:
            os.fchmod(fd, mode)
            io.write_all(fd, updated)
            os.fsync(fd)
            io.commit(parent, temp, name, overwrite=old is not None)
        finally:
            os.close(fd)
            try:
                os.unlink(temp, dir_fd=parent)
            except FileNotFoundError:
                pass


def _calendar_delete(args, context):
    from backends.events import delete_selected, local_ics

    path = _calendar_path()
    root = _history(context, "blob")
    digest = None

    def backup(original):
        nonlocal digest
        digest = _hash(original)
        blob = root / (digest + ".bin")
        if not _check_path(blob):
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            with io.parent(os.fspath(blob), internal=True) as (parent, name):
                try:
                    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600, dir_fd=parent)
                except FileExistsError:
                    pass  # The exact content of an existing copy is checked below.
                else:
                    try:
                        io.write_all(fd, original)
                        os.fsync(fd)
                        _verified(blob, digest)
                        os.fsync(parent)
                    except (OSError, ValueError):
                        os.unlink(name, dir_fd=parent)
                        raise
                    finally:
                        os.close(fd)
                    return
        _verified(blob, digest)

    out = delete_selected(args, "local", partial(local_ics.read, path=path, read_bytes=_read_file),
                          partial(local_ics.delete, path=path, read_bytes=_read_file,
                                  backup=backup, replace=_replace_calendar))
    removed = [row.pop("vevent") for row in out.get("results", []) if "vevent" in row]
    return out, ({"calendar": _hash(os.fsencode(path)), "backup": digest,
                  "events": [_hash(event.encode("utf-8")) for event in removed]} if removed else None)


def _calendar_restore(receipt, context):
    from backends.events import local_ics

    path = _calendar_path()
    if receipt["calendar"] != _hash(os.fsencode(path)):
        raise permissions.PermissionError("ERR_FS_AUTHORITY_INVALID")
    digest = _digest_text(receipt["backup"])
    raw = _verified(_history(context, "blob") / (digest + ".bin"), digest).decode("utf-8")
    blocks = [raw[start:end] for start, end in local_ics._event_spans(raw)]
    by_hash = {_hash(block.encode("utf-8")): block for block in blocks}
    vevents = [by_hash[_digest_text(item)] for item in receipt["events"]]
    restored = local_ics.restore({"vevents": vevents}, path=path, read_bytes=_read_file,
                                 replace=_replace_calendar)
    return {"ok": restored["ok"], "ok_count": restored.get("n_restored", 0),
            "fail_count": int(not restored["ok"]), "results": restored["results"],
            **({"error": restored["error"], "error_class": restored["error_class"]}
               if not restored["ok"] else {})}


def _persons_connection(*, read_only):
    from persons_registry import PersonsRegistry

    path = config.PATH_USER_DATA / "persons.sqlite"
    exists = _check_path(path)
    for suffix in ("-wal", "-shm"):
        _check_path(path.with_name(path.name + suffix))
    return PersonsRegistry(path, read_only=read_only, existing_wal=exists or not read_only)


def _persons_delete(args, context):
    from backends import person_deletion

    dry_run = args.get("dry_run") is True
    _check_path(config.PATH_USER_DATA / "persons_examples", folder=True)
    root = None if dry_run else _history(context, "persons_backup")
    out = person_deletion.invoke(args, open_reader=partial(_persons_connection, read_only=True),
                                 open_writer=partial(_persons_connection, read_only=False), backup_root=root)
    index = []
    for row in out.get("results", []):
        row.pop("backup_path", None)
        index.append(row.pop("_backup_index"))
    return out, index or None


def _persons_restore(receipt, context):
    from backends.person_deletion import restore_snapshot
    from persons_registry import slugify

    root = _history(context, "persons_backup")
    crops = config.PATH_USER_DATA / "persons_examples"
    _check_path(crops, folder=True)
    verified = []
    for item in receipt:
        slug, directory = item["slug"], item["directory"]
        if slugify(slug) != slug or re.fullmatch(r"person-[a-z0-9_]{8}", directory) is None:
            raise permissions.PermissionError("ERR_FS_AUTHORITY_INVALID")
        saved = root / directory
        dump = json.loads(_verified(saved / (slug + ".json"), item["db"]))
        if dump["person"]["slug"] != slug or len(dump["examples"]) != dump["person"]["n_examples"]:
            raise permissions.PermissionError("ERR_FS_AUTHORITY_INVALID")
        crop_backup = saved / (slug + "_crops")
        names = {path.name for path in crop_backup.iterdir()} if _check_path(crop_backup, folder=True) else set()
        if names != set(item["crops"]):
            raise permissions.PermissionError("ERR_FS_HASH_MISMATCH")
        _check_path(crops / slug, folder=True)
        for name, digest in item["crops"].items():
            path = crops / slug / name
            data = _verified(crop_backup / name, digest)
            if _check_path(path) and _read_file(path) != data:
                raise permissions.PermissionError("ERR_FS_DEST_EXISTS")
        verified.append((dump, crop_backup))

    restored, failed = [], []
    registry = _persons_connection(read_only=False)
    try:
        for dump, _ in verified:
            current = registry.export_person(dump["person"]["slug"])
            if current is not None and current != dump:
                raise permissions.PermissionError("ERR_FS_DEST_EXISTS")
        for dump, crop_backup in verified:
            try:
                restored.append(restore_snapshot(registry, dump, crop_backup, strict_crops=True))
            except (OSError, sqlite3.Error) as exc:
                from messages import get
                failed.append({"slug": dump["person"]["slug"], "error": get("ERR_IO", detail=str(exc))})
    finally:
        registry.close()
    return {"ok": not failed, "ok_count": len(restored), "fail_count": len(failed),
            "results": restored, "failed": failed}


def execute(operation, owner, args, turn, op):
    _owner(owner)
    dry_run = operation == "remove_person_records" and args.get("dry_run") is True
    expected = {} if dry_run else binding(owner, turn, op, operation)
    handler = _calendar_delete if operation == "remove_calendar_events" else _persons_delete
    out, receipt = handler(args, expected)
    out["_undo"] = {"outcome": "reversible" if receipt else "no_effect"}
    if receipt:
        out["_filesystem"] = {"operation": operation, "binding": expected, "receipt": receipt}
    return out


def restore(pattern, context, plan, *, actor):
    from undo import UndoLog

    owner = actor or devices.owner_id_for_actor(os.environ.get("METNOS_ACTOR") or "host")
    _owner(owner)
    expected = (plan or {}).get("local_records") or {}
    operation = context.get("operation")
    if (REVERSE_PATTERNS.get(operation) != pattern or expected.get("owner") != owner
            or context.get("binding") != expected or operation != expected.get("operation")):
        raise permissions.PermissionError("ERR_FS_AUTHORITY_INVALID")
    record = UndoLog()._aggregate_ops().get(expected["op"], {})
    pending = record.get("pending", {})
    if ("undone" in record or "closed" in record or pending.get("turn_id") != expected["turn"]
            or devices.owner_id_for_actor(pending.get("actor")) != owner
            or pending.get("plan", {}).get("local_records") != expected
            or record.get("done", {}).get("results", {}).get("_filesystem") != context):
        raise permissions.PermissionError("ERR_FS_AUTHORITY_INVALID")
    handler = _calendar_restore if operation == "remove_calendar_events" else _persons_restore
    return handler(context["receipt"], expected)
