#!/usr/bin/env python3
"""Partition records by the actual field, without losing missing values."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.environ.get("METNOS_RUNTIME") or next(
    str(p / "runtime") for p in Path(__file__).resolve().parents
    if (p / "runtime" / "config.py").is_file()))
from messages import get as _msg  # noqa: E402
from executor_helpers import GROUP_KEY, GROUP_VALUE, run_stdio  # noqa: E402


def invoke(args):
    entries = args.get("entries") if isinstance(args, dict) else None
    if not isinstance(entries, list):
        return {"ok": False, "error_class": "invalid_input",
                "error_code": "entries_not_list",
                "error": _msg("ERR_ARG_NOT_LIST", arg="entries")}
    key = args.get("key")
    if not isinstance(key, str) or not key.strip():
        return {"ok": False, "error_class": "invalid_input",
                "error_code": "key_missing", "error": _msg("ERR_ARG_MISSING", arg="key")}
    limit = args.get("max_groups", 1000)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
        return {"ok": False, "error_class": "invalid_input",
                "error_code": "max_groups_invalid",
                "error": _msg("ERR_ARG_NOT_INT", arg="max_groups")}
    groups = {}
    declared = args.get("_from_step_group_values")
    values = declared.get(key) if isinstance(declared, dict) else None
    if isinstance(values, list):
        for value in values:
            identity = json.dumps(value, sort_keys=True, ensure_ascii=False)
            groups.setdefault(identity, {GROUP_VALUE: value, "count": 0, "entries": []})
    found = False
    missing = 0
    for row in entries:
        present = isinstance(row, dict) and key in row
        found |= present
        missing += not present
        value = row.get(key) if present else None
        identity = json.dumps(value, sort_keys=True, ensure_ascii=False)
        group = groups.setdefault(identity, {GROUP_VALUE: value, "count": 0, "entries": []})
        group["count"] += 1
        group["entries"].append(row)
    ordered = sorted(groups.values(), key=lambda group: -group["count"])
    selected = ordered[:limit] if limit else ordered
    truncated = len(selected) < len(ordered)
    return {"ok": True, "entries": selected, GROUP_KEY: key,
            "key_found": found, "missing_key_count": missing,
            "total_input": len(entries), "count": len(selected),
            "available_total": len(ordered), "truncated": truncated,
            "truncated_upstream": bool(args.get("_from_step_truncated"))
                or bool(args.get("_from_step_truncated_upstream")),
            **({"truncated_what": _msg("MSG_OBJECT_ENTRIES"), "used": len(selected),
                "cap_field": "max_groups", "cap_value": limit} if truncated else {})}


if __name__ == "__main__":
    run_stdio(invoke)
