#!/usr/bin/env python3
"""Reduce each input group, or one flat list, preserving numeric metadata."""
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


_OPS_NUMERIC = {"max", "min", "avg", "sum"}
_OPS_COUNT = {"count", "count_distinct"}
_OPS = _OPS_NUMERIC | _OPS_COUNT


def _reduce(args):
    if not isinstance(args, dict):
        return {
            "ok": False,
            "error": _msg("ERR_ARGS_NOT_OBJECT"),
            "error_class": "invalid_input",
            "error_code": "args_not_object",
        }
    entries = args.get("entries")
    key = args.get("key")
    op = args.get("op")
    return_entry = bool(args.get("return_entry", False))

    if not isinstance(entries, list):
        return {
            "ok": False,
            "error": _msg("ERR_ARG_NOT_LIST", arg="entries"),
            "error_class": "invalid_input",
            "error_code": "entries_not_list",
        }
    if op not in _OPS:
        return {
            "ok": False,
            "error": _msg("ERR_ARG_ENUM", arg="op", allowed=", ".join(sorted(_OPS))),
            "error_class": "invalid_input",
            "error_code": "op_invalid",
        }
    # 'count' (senza key) e' permesso: count totale di entries.
    if op != "count" and (not isinstance(key, str) or not key):
        return {
            "ok": False,
            "error": _msg("ERR_ARG_MISSING", arg="key"),
            "error_class": "invalid_input",
            "error_code": "key_missing",
        }

    count_input = len(entries)
    ignored = 0

    if op == "count":
        # count: se key e' specificata, conta entries dove key e' presente
        # con valore non-None; altrimenti, conta tutte.
        # ADR truncation-aware (22/5/2026): se le entries provengono da
        # from_step e l'upstream era truncated, usa available_total invece
        # di len(entries) (caso live: find_files con max_results=1000 su
        # cartella da 33578 → utente vede 1000 invece di 33578). Il runtime
        # inietta `_from_step_total_hint` quando rileva truncation upstream.
        total_hint = args.get("_from_step_total_hint")
        truncated_hint = bool(args.get("_from_step_truncated"))
        if not key:
            value = count_input
            extra = {}
            if isinstance(total_hint, int) and total_hint > count_input:
                value = total_hint
                extra["truncated_upstream"] = True
                extra["materialized_count"] = count_input
            return {"ok": True, "value": value, "op": op,
                    "count_input": count_input, "ignored_non_numeric": 0,
                    **extra}
        v = sum(1 for e in entries
                if isinstance(e, dict) and e.get(key) is not None)
        # Con `key` non possiamo proiettare da total_hint (non sappiamo
        # quanti elementi NON materializzati hanno la key): usiamo solo
        # quelli materializzati, ma annotiamo truncated_upstream.
        extra = ({"truncated_upstream": True, "materialized_count": count_input}
                 if truncated_hint else {})
        return {"ok": True, "value": v, "op": op, "key": key,
                "count_input": count_input, "ignored_non_numeric": 0,
                **extra}

    if entries and not any(isinstance(e, dict) and key in e for e in entries):
        available = sorted({str(k) for e in entries if isinstance(e, dict) for k in e})
        return {"ok": False, "error_class": "invalid_input", "error_code": "field_missing",
                "error": _msg("ERR_UNKNOWN_FIELDS", unknown=key, supported=", ".join(available))}

    if op == "count_distinct":
        seen = set()
        for e in entries:
            if not isinstance(e, dict):
                continue
            v = e.get(key)
            if v is None:
                continue
            try:
                seen.add(v if isinstance(v, (int, float, str, bool)) else json.dumps(v, sort_keys=True))
            except Exception:
                ignored += 1
        return {"ok": True, "value": len(seen), "op": op, "key": key,
                "count_input": count_input, "ignored_non_numeric": ignored}

    # Numeric ops: max/min/avg/sum.
    # Mantengo il tipo originale (int o float) per preservare l'int output
    # quando tutti i valori sono int (sum/max/min su int → int).
    values: list[tuple[int | float, dict]] = []
    for e in entries:
        if not isinstance(e, dict):
            ignored += 1
            continue
        v = e.get(key)
        if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
            ignored += 1
            continue
        values.append((v, e))

    if not values:
        return {"ok": True, "value": None, "op": op, "key": key,
                "count_input": count_input, "ignored_non_numeric": ignored,
                "_note": "no numeric values found for key"}

    nums = [v for v, _ in values]
    if op == "sum":
        result = sum(nums); winner_entry = None
    elif op == "avg":
        result = sum(nums) / len(nums); winner_entry = None
    elif op == "max":
        result, winner_entry = max(values, key=lambda t: t[0])
    elif op == "min":
        result, winner_entry = min(values, key=lambda t: t[0])
    else:
        return {
            "ok": False,
            "error": _msg("ERR_ARG_ENUM", arg="op", allowed=", ".join(sorted(_OPS))),
            "error_class": "invalid_input",
            "error_code": "op_invalid",
        }

    out = {
        "ok": True,
        "value": result,
        "op": op,
        "key": key,
        "count_input": count_input,
        "ignored_non_numeric": ignored,
        # `count_used`: elementi REALMENTE ridotti (con valore numerico) — il
        # finalizer server-side lo usa per la presentazione i18n (§7.13). NON
        # emettiamo qui `final_message_hint`: l'executor gira in sandbox bwrap
        # SENZA il DB i18n montato → `<missing:*>`. La presentazione vive nel
        # finalizer (processo server, i18n disponibile).
        "count_used": len(values),
    }
    if return_entry and winner_entry is not None:
        out["entry"] = winner_entry
    return out


def invoke(args):
    if not isinstance(args, dict) or not isinstance(args.get("entries"), list):
        return _reduce(args)
    args = {**args, "_from_step_truncated": bool(args.get("_from_step_truncated"))
            or bool(args.get("_from_step_truncated_upstream"))}
    group_key = args.get(GROUP_KEY)
    grouped = isinstance(group_key, str) and bool(group_key)
    groups = args["entries"] if grouped else [{"entries": args["entries"]}]
    results = []
    all_rows = []
    for group in groups:
        rows = group.get("entries") if isinstance(group, dict) else None
        if not isinstance(rows, list):
            return {"ok": False, "error_class": "invalid_input",
                    "error_code": "entries_not_list",
                    "error": _msg("ERR_ARG_NOT_LIST", arg="entries")}
        reduction_args = {**args, "entries": rows}
        if grouped:
            # Upstream hints count groups, not their raw rows.
            reduction_args.pop("_from_step_total_hint", None)
        result = _reduce(reduction_args)
        if not result["ok"]:
            return result
        row = {k: v for k, v in result.items() if k != "ok"}
        row["count"] = len(rows)
        if grouped:
            row[GROUP_VALUE] = group.get(GROUP_VALUE)
        results.append(row)
        all_rows.extend(rows)
    total_args = {**args, "entries": all_rows}
    if grouped:
        total_args.pop("_from_step_total_hint", None)
    total = _reduce(total_args)
    if not total["ok"]:
        return total
    out = {"ok": True, "entries": results, "total": total["value"],
           "op": args.get("op"), "count_input": len(all_rows),
           **{k: v for k, v in total.items() if k not in {"ok", "value", "op", "count_input"}}}
    if grouped:
        out[GROUP_KEY] = group_key
    if args.get("_from_step_truncated"):
        out["truncated_upstream"] = True
        out["materialized_count"] = len(all_rows)
    return out


def main():
    run_stdio(invoke)


if __name__ == "__main__":
    main()
