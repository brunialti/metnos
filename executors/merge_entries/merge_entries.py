#!/usr/bin/env python3
"""Concatenate every input sublist, preserving order and duplicate rows."""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, os.environ.get("METNOS_RUNTIME") or next(
    str(p / "runtime") for p in Path(__file__).resolve().parents
    if (p / "runtime" / "config.py").is_file()))
from messages import get as _msg  # noqa: E402
from executor_helpers import GROUP_KEY, run_stdio  # noqa: E402


def invoke(args):
    entries = args.get("entries_lists", args.get("entries")) if isinstance(args, dict) else None
    if not isinstance(entries, list):
        return {"ok": False, "error_class": "invalid_input",
                "error_code": "entries_not_list",
                "error": _msg("ERR_ARG_NOT_LIST", arg="entries")}
    limit = args.get("max_results", 10000)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
        return {"ok": False, "error_class": "invalid_input",
                "error_code": "max_results_invalid",
                "error": _msg("ERR_ARG_NOT_INT", arg="max_results")}
    merged = []

    def collect(items):
        for item in items:
            if isinstance(item, list):
                collect(item)
            else:
                merged.append(item)

    if args.get(GROUP_KEY) and "entries_lists" not in args:
        for group in entries:
            rows = group.get("entries") if isinstance(group, dict) else None
            if not isinstance(rows, list):
                return {"ok": False, "error_class": "invalid_input",
                        "error_code": "entries_not_list",
                        "error": _msg("ERR_ARG_NOT_LIST", arg="entries")}
            merged.extend(rows)
    else:
        collect(entries)
    selected = merged[:limit] if limit else merged
    truncated = len(selected) < len(merged)
    upstream = bool(args.get("_from_step_truncated")) or bool(args.get("_from_step_truncated_upstream"))
    return {"ok": True, "entries": selected, "count": len(selected),
            "available_total": len(merged), "truncated": truncated or upstream,
            "truncated_upstream": upstream,
            **({"truncated_what": _msg("MSG_OBJECT_ENTRIES"), "used": len(selected),
                "cap_field": "max_results", "cap_value": limit} if truncated else {})}


if __name__ == "__main__":
    run_stdio(invoke)
