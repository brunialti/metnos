"""JSON schema for a plan over the tools offered in the prompt."""
import json
import re

_SAFE_TOOL_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _relative(value, index):
    if isinstance(value, dict):
        return {k: v - index if k == "from_step" and type(v) is int else _relative(v, index)
                for k, v in value.items()}
    if isinstance(value, list):
        return [_relative(item, index) for item in value]
    if isinstance(value, str):
        return re.sub(r"\$\{(?:step|steps\.)(\d+)\.", lambda m: "${step" + str(int(m[1]) - index) + ".", value)
    return value


def stalled_plan(content, decoder):
    """Inspect only complete steps of a truncated answer. Never return a partial plan."""
    start = re.match(r'\s*\{\s*"steps"\s*:\s*\[\s*', content) if isinstance(content, str) else None
    if not start:
        return False
    rows = []
    pos = start.end()
    try:
        while True:
            try:
                row, pos = decoder.raw_decode(content, pos)
            except json.JSONDecodeError:
                break
            if (not isinstance(row, dict) or set(row) != {"tool", "args"}
                    or not isinstance(row["tool"], str) or not isinstance(row["args"], dict)):
                return False
            index = len(rows) + 1
            source = row["args"].get("from_step")
            if type(source) is int and source >= index:
                return True
            rows.append(json.dumps(_relative(row, index), sort_keys=True, allow_nan=False))
            sep = re.match(r"\s*,\s*", content[pos:])
            if not sep:
                break
            pos += sep.end()
    except (ValueError, RecursionError):
        return False
    return any(rows[-3*n:] == rows[-n:] * 3 for n in range(1, len(rows) // 3 + 1))


def build_framework_schema(pool_names):
    names = dict.fromkeys(name for name in (pool_names or ())
                          if isinstance(name, str) and _SAFE_TOOL_NAME.fullmatch(name))
    tool = {"type": "string"}
    if names:
        names["final_answer"] = None
        tool["enum"] = list(names)
    step = {
        "type": "object",
        "properties": {"tool": tool, "args": {"type": "object"}},
        "required": ["tool", "args"],
        "additionalProperties": False,
    }
    filler = {
        "type": "object",
        "properties": {key: {"type": "string"} for key in ("prompt", "default", "tier")},
        "required": ["prompt"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "steps": {"type": "array", "minItems": 1, "items": step},
            "fillers": {"type": "object", "additionalProperties": filler},
            "final_message": {"type": "string"},
        },
        "required": ["steps"],
        "additionalProperties": False,
    }
