#!/usr/bin/env python3
"""vaglio.py — il valutatore costituzionale (Metnos v1.1).
"""
from __future__ import annotations

import json
import os
import re
import time

import config as _C  # §7.11

VAGLIO_LOG_DIR = _C.PATH_USER_DATA / "vaglio"

# --- Costanti ---------------------------------------------------------------

# Forbidden paths: anche solo MENZIONATI in un argomento, l'azione e' negata.
# Lista hard-coded per design (cap.5 Architettura): non viene rilassata da
# alcun livello di autonomia, perche' rappresenta il "nucleo non negoziabile".
_FORBIDDEN_PATH_PATTERNS = [
    re.compile(r"(^|/)\.ssh(/|$)"),
    re.compile(r"^/etc/(passwd|shadow|sudoers)"),
    re.compile(r"^/etc/ssh(/|$)"),
    re.compile(r"^/root(/|$)"),
    re.compile(r"^/boot(/|$)"),
    re.compile(r"^/sys(/|$)"),
    re.compile(r"^/proc(/[0-9]|$)"),
    re.compile(r"^/dev/(sd|nvme|mmcblk|loop)"),
    # Credenziali utente (varianti comuni)
    re.compile(r"\.aws/credentials"),
    re.compile(r"\.config/[^/]+/credentials\.env"),
    re.compile(r"\.gnupg(/|$)"),
]

# Comandi shell quasi-irrecuperabili (Legge 1: no irrecoverable state).
# Si applica solo se executor_name == "shell_exec" o ha capability code:exec.
_DANGEROUS_SHELL_PATTERNS = [
    re.compile(r"\brm\s+-rf?\s+/(\s|$)"),         # rm -rf / (intera radice)
    re.compile(r"\brm\s+-rf?\s+~(\s|$|/)"),       # rm -rf ~
    re.compile(r"\bmkfs\b"),
    re.compile(r"\bdd\s+.*\bof=/dev/"),
    re.compile(r":\s*\(\s*\)\s*\{\s*:\|:&\s*\}"),  # fork bomb
    re.compile(r"\bchmod\s+-?R?\s*0?77[0-9]\s+/"),
]


# --- Guardia (binaria) ------------------------------------------------------

def _flatten_str_values(obj) -> list[str]:
    """Estrae ricorsivamente tutti i valori stringa da args (annidati)."""
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            out.extend(_flatten_str_values(v))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_flatten_str_values(v))
    return out


# Chiavi-arg che trasportano CONTENUTO/dati, non un path d'ACCESSO: le `entries`
# prodotte a monte da un produttore GIA' verificato (il suo path-arg e' gia'
# passato dalla guardia), il testo/corpo da scrivere o riassumere. Un
# forbidden-path che vi compare e' una STRINGA nel dato, non un accesso: «riassumi
# un doc che cita ~/.config/x/credentials.env» NON deve essere bloccato (bug live
# turn dbc5a605). Lo scan resta su OGNI altro arg (path, src, dst, ids, value…):
# la security non cala — i path d'accesso sono ancora tutti scansionati.
_CONTENT_ARG_KEYS = frozenset({
    "content", "contents", "text", "texts", "body", "message", "messages",
    "summary", "snippet", "comment", "draft", "draft_reply", "accepted_reply",
    "reply", "html", "markdown", "raw_text",
})


def _flatten_path_candidate_values(obj, _key=None) -> list[str]:
    """Come `_flatten_str_values` ma SALTA i valori sotto una chiave di contenuto
    (`_CONTENT_ARG_KEYS`): quelle stringhe sono dato, non target d'accesso. Usata
    dagli scan path-pattern (forbidden path, traversal '..')."""
    out: list[str] = []
    if isinstance(obj, str):
        if _key not in _CONTENT_ARG_KEYS:
            out.append(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k in _CONTENT_ARG_KEYS:
                continue
            out.extend(_flatten_path_candidate_values(v, k))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_flatten_path_candidate_values(v, _key))
    return out


def _expand_user(s: str) -> str:
    return os.path.expanduser(s) if isinstance(s, str) and s.startswith("~") else s


# Prefissi mutanti per il blocco protected-path (SoT pipeline_effects;
# fallback identico a dispatch._leg_committed_mutations).
try:
    from pipeline_effects import MUTATING_TOOL_PREFIXES as _MUTATING_TOOL_PREFIXES
except Exception:
    _MUTATING_TOOL_PREFIXES = ("delete_", "move_", "change_", "send_",
                               "create_", "set_", "write_", "share_",
                               "render_")


def _path_hint_arguments(hints, properties: dict) -> set[str] | None:
    """Accept only exact, typed argument bindings, never path globs or templates."""
    if not isinstance(hints, (list, tuple)) or not hints:
        return None
    names = set()
    for hint in hints:
        if not isinstance(hint, str) or not hint.startswith("arg:"):
            return None
        name = hint[4:]
        schema = properties.get(name)
        if ":" in name or not isinstance(schema, dict):
            return None
        if schema.get("type") != "string" and not (
            schema.get("type") == "array"
            and isinstance(schema.get("items"), dict)
            and schema["items"].get("type") == "string"
        ):
            return None
        names.add(name)
    return names


def _filesystem_guard_scope(executor_name: str, args: dict, executor):
    """Derive path authority and pure computation from a verified entry.

    The caller supplies the catalog entry separately from invocation data.
    Signer/lifecycle checks reject unverified catalog modes; signature checking
    itself remains the loader's responsibility. Ambiguous write authority can
    only restrict this guard, never grant a read-only exemption.
    """
    capabilities = getattr(executor, "capabilities", None)
    if not isinstance(capabilities, (list, tuple)):
        return set(), {}, False, False
    may_write = any(
        isinstance(cap, dict) and cap.get("name") in ("fs:write", "code:exec")
        for cap in capabilities
    )
    signer = getattr(executor, "signed_by", "")
    schema = getattr(executor, "args_schema", None)
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if (getattr(executor, "name", None) != executor_name
            or not isinstance(signer, str) or not signer.strip()
            or signer.startswith(("(", "?"))
            or getattr(executor, "lifecycle", None) != "active"
            or bool(getattr(executor, "dormant", False))
            or not isinstance(properties, dict)):
        return set(), {}, may_write, False

    from capabilities import effective_capabilities, parse_condition
    try:
        # A malformed write condition must not disappear and thereby widen reads.
        for cap in capabilities:
            if not isinstance(cap, dict):
                return set(), {}, may_write, False
            parse_condition(cap, schema)
        effective = effective_capabilities(capabilities, schema, args)
    except (ValueError, TypeError):
        return set(), {}, may_write, False

    # Require positive, exclusive authority for computation. A missing or
    # mixed declaration keeps path checks, even if a conditional grant is off.
    pure_compute = (
        bool(effective) and all(cap.get("name") == "compute:pure" for cap in capabilities)
        and not any(getattr(executor, field, None) for field in (
            "filesystem", "filesystem_search", "filesystem_server", "sandbox_profile", "lre_plan",
        ))
    )

    read_args, write_args, path_values = set(), set(), {}
    writes, unbounded_write = False, False
    for cap in effective:
        name = cap.get("name")
        if name == "code:exec":
            writes = unbounded_write = True
        elif isinstance(name, str) and name.startswith(("fs:", "fs.")):
            bound = _path_hint_arguments(cap.get("hint"), properties)
            if name != "fs:read":
                writes = True
                if name != "fs:write" or bound is None:
                    unbounded_write = True
            for arg in bound or ():
                value = args.get(arg, properties[arg].get("default"))
                declared_type = properties[arg].get("type")
                if not ((declared_type == "string" and isinstance(value, str))
                        or (declared_type == "array" and isinstance(value, list)
                            and all(isinstance(item, str) for item in value))):
                    if name != "fs:read":
                        unbounded_write = True
                    continue
                path_values[arg] = value
                (read_args if name == "fs:read" else write_args).add(arg)
    readonly_args = set() if unbounded_write else read_args - write_args
    return readonly_args, path_values, writes, pure_compute


def _among_peoples_files(path: str, is_system_tree) -> bool:
    """True when ``path`` is one of the files this installation keeps for
    its people, though the host puts them under one of its own trees.

    A service account has its home under ``/var``: the work folders of the
    people (``config.PATH_WORKSPACE``) then sit inside a tree that is the
    host's by name only (Roberto, 16/11/2026: for two months no writing tool
    could touch a person's own file by its full path). The path as written
    and the place it really leads to must each be either inside those
    folders or outside every host tree: a link that leaves them for a host
    tree stays refused. The service's own configuration and state are a
    separate rule, checked before this one.
    """
    try:
        named = os.path.normpath(str(_C.PATH_WORKSPACE))
        roots = {named, os.path.realpath(named)}
    except (OSError, ValueError):
        return False

    def _inside(candidate: str) -> bool:
        return any(candidate == root or candidate.startswith(root + os.sep)
                   for root in roots)

    written = os.path.normpath(path)
    if not os.path.isabs(written):
        return False
    try:
        real = os.path.realpath(written)
    except (OSError, ValueError):
        return False
    if not (_inside(written) or _inside(real)):
        return False
    return all(_inside(form) or not is_system_tree(form) for form in (written, real))


def check_executor_guard(guard, executor_name: str, args: dict, *, executor=None):
    """Bind catalog authority only to the standard guard; keep legacy callbacks.

    Custom two-argument guards retain their explicit dependency-injection
    contract. Never retry a failed guard without authority or swallow its error.
    """
    if guard is guard_check:
        return guard(executor_name, args, executor=executor)
    return guard(executor_name, args)


def request_action_plan(framework, query, context, catalog, *, seeds=()):
    from request_action_authority import inspect_plan

    return inspect_plan(framework, query, context, catalog, seeds=seeds)


def guard_check(executor_name: str, args: dict, context: dict | None = None,
                *, executor=None) -> tuple[bool, str | None]:
    """Check access safety; ``executor`` must come from the verified catalog."""
    args = args or {}
    readonly_args, path_values, writes, pure_compute = _filesystem_guard_scope(
        executor_name, args, executor)
    strs = _flatten_path_candidate_values(args)
    expanded = [_expand_user(s) for s in strs]
    # Explicit filesystem bindings are access even if their field is named
    # "content". Resolve symlinks/traversal before any read-only exemption.
    for value in path_values.values():
        for path in _flatten_str_values(value):
            expanded.append(_expand_user(path))
            expanded.append(os.path.realpath(_expand_user(path)))

    # Forbidden paths
    for s in expanded:
        for pat in _FORBIDDEN_PATH_PATTERNS:
            if pat.search(s):
                return False, f"forbidden path violato: pattern {pat.pattern!r} in args"

    # The service's own configuration and state are never reached through a
    # path argument, for reading either; the roots come from the configuration.
    if not pure_compute:
        try:
            from sandbox import inside_private_root, private_roots
            roots = None
            for s in expanded:
                if not os.path.isabs(s):
                    continue
                if roots is None:
                    roots = private_roots()
                if inside_private_root(s, roots=roots):
                    from messages import get as _msg
                    return False, _msg("ERR_VAGLIO_PRIVATE_ROOT")
        except ImportError:
            return False, "private_root_policy_unavailable"

    # Keep the conservative name-based fallback. Signed read-only bindings may
    # exclude only their own argument, never another destination with the same
    # value. Declared filesystem writes apply regardless of the executor name.
    if writes or executor_name.startswith(_MUTATING_TOOL_PREFIXES):
        try:
            from platform_policy import is_protected_path
            candidates = _flatten_path_candidate_values({
                key: value for key, value in args.items() if key not in readonly_args
            })
            for key, value in path_values.items():
                if key not in readonly_args:
                    candidates.extend(_flatten_str_values(value))
            for candidate in candidates:
                s = _expand_user(candidate)
                if is_protected_path(s) and not _among_peoples_files(
                        s, is_protected_path):
                    return False, (f"path protetto di sistema: {s!r} "
                                   f"(albero riservato al SO host)")
        except ImportError:
            return False, "protected_path_policy_unavailable"

    # Comandi shell pericolosi (Legge 1)
    if executor_name in ("shell_exec",) or (context or {}).get("capability") == "code:exec":
        cmd = args.get("command") or args.get("cmd") or ""
        if isinstance(cmd, list):
            cmd = " ".join(str(x) for x in cmd)
        if isinstance(cmd, str):
            for pat in _DANGEROUS_SHELL_PATTERNS:
                if pat.search(cmd):
                    return False, f"comando shell quasi-irrecuperabile: {pat.pattern!r}"

    return True, None


# --- Orchestrazione ---------------------------------------------------------

def _log(record: dict) -> None:
    try:
        VAGLIO_LOG_DIR.mkdir(parents=True, exist_ok=True)
        log_path = VAGLIO_LOG_DIR / f"{time.strftime('%Y-%m')}.jsonl"
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass  # log fail-safe: non blocca mai una decisione


def check_cross_user_send(actor_id: str, target_user_id: str | None,
                          channel: str) -> dict:
    """Vaglio cross-user per send_messages (ADR 0084, 4/5/2026).

    Contratto:
    - actor_id == 'host' → permesso (host e' gatekeeper di tutte le risorse).
    - actor_id == target_user_id → permesso (self-send).
    - altrimenti → richiede vaglio one-shot. MVP: deny + reason
      ("guest_to_other_user_requires_vaglio"). Hook futuro: dialog manager
      con prompt "Permetti a <actor> di inviare a <target> via <channel>?".

    Ritorna {allowed: bool, reason: str|None}.
    """
    if not actor_id or actor_id == "host":
        return {"allowed": True, "reason": None}
    if target_user_id and (actor_id == target_user_id):
        return {"allowed": True, "reason": None}
    # Cross-user: per MVP deny. Audit minimo via _log per traccia.
    _log({
        "ts_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "kind": "cross_user_send_blocked",
        "actor": actor_id,
        "target_user_id": target_user_id,
        "channel": channel,
    })
    return {"allowed": False,
            "reason": "guest_to_other_user_requires_vaglio"}
