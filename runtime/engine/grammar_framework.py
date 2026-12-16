"""JSON schema for a plan over the tools offered in the prompt."""
import re

_SAFE_TOOL_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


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
