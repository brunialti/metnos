"""Honor an empty-folder restriction at planning and after row resolution."""
from dataclasses import replace
import ntpath
import posixpath
import re

import detection_lexicon_seed_parsers as lexicons
from filesystem_preflight import _row_roots
from request_grounding import _marked, _schemas


_CONCEPT = "parser.empty_folder_removal.clause"
_ROLE = "empty_directory_removal"


def _clauses(query):
    family = lexicons.load_family("empty_folder_removal") or {}
    return [match.groupdict() for form in family.get(_CONCEPT, ())
            for match in re.finditer(form, query or "", re.IGNORECASE)]


def requested(query):
    return bool(_clauses(query))


def _literal(value):
    return (isinstance(value, str) and value
            and not any(c in ntpath.splitdrive(value)[1] for c in "{}*?"))


def _path_style(value):
    return ntpath if ntpath.splitdrive(value)[0] or "\\" in value else posixpath


def _parent(value):
    return _path_style(value).dirname(value)


def _key(value):
    style = _path_style(value)
    return style.normcase(style.normpath(value))


def _declared_folders(steps, catalog):
    from filesystem_permissions import served_operation
    from request_grounding import _file_capabilities
    from server_filesystem import manifest_for

    folders = []
    for number, step in enumerate(steps, 1):
        args = step.args or {}
        tool = catalog.get(step.tool)
        if tool is None:
            continue
        folders.extend(_row_roots(steps, catalog, number))
        schema = getattr(tool, "args_schema", None) or {}
        result = getattr(step, "result", None) or {}
        if "base_path" in schema.get("properties", {}) and "fs:read" in _file_capabilities(tool, args):
            folders.extend((args.get("base_path"), (result.get("metadata") or {}).get("base_path")))
        operation = served_operation(manifest_for(tool), args)
        if operation in {"copy", "move", "write"}:
            if isinstance(args.get("dst_template"), str):
                folders.append(_parent(args["dst_template"]))
            for row in result.get("results") or ():
                if not isinstance(row, dict) or row.get("error") or row.get("refused"):
                    continue
                dst = row.get("dst") or (row.get("path") if operation == "write" else None)
                if _literal(dst):
                    folders.append(_parent(dst))
    return folders


def _names(clauses, role):
    return [clause[role].strip().rstrip(".").strip("\"'«»")
            for clause in clauses if clause.get(role)]


def _filter(args, clauses, steps, catalog, *, owner=""):
    paths = args.get("paths")
    if not isinstance(paths, list) or not paths:
        return args

    def keys(path):
        if not _literal(path):
            return set()
        names = {_key(path)}
        if owner and _path_style(path) is posixpath:
            from server_filesystem import place
            try:
                names.add(_key(place(owner, path)))
            except (OSError, RuntimeError, ValueError):
                pass  # The executor still validates any path it receives.
        return names

    blocked = set().union(*(keys(p) for p in
                           [*_names(clauses, "container"), *_declared_folders(steps, catalog)]))
    allowed = set().union(*(keys(p) for p in _names(clauses, "explicit")))
    selected = []
    for path in paths:
        candidate = keys(path)
        if not candidate & blocked or candidate & allowed:
            selected.append(path)
    if selected == paths:
        return args
    # A nonempty literal target already took precedence over any from_step.
    # Filtering it to zero must not make an unrelated reference take over.
    return {**{k: v for k, v in args.items() if k != "from_step"}, "paths": selected}


def prepare(framework, query, catalog):
    schemas = _schemas(catalog)
    if not any(_marked(schemas.get(step.tool), _ROLE) for step in framework.steps):
        return framework
    clauses = _clauses(query)
    if not clauses:
        return framework
    tools = {getattr(tool, "name", None): tool for tool in catalog}
    steps = []
    for step in framework.steps:
        if _marked(schemas.get(step.tool), _ROLE):
            args = _filter(step.args, clauses, steps, tools)
            step = replace(step, args={**args, "force": False, "empty_only": True})
        steps.append(step)
    return replace(framework, steps=steps)


def resolved_targets(args, query, history, catalog, context):
    owner = ""
    if not context.get("target_device") and args.get("client", "local") == "local":
        owner = context.get("owner_user_id") or ""
    return _filter(args, _clauses(query), history, catalog, owner=owner)


def known_nonempty(args, query, history, catalog, context):
    """Count folders a pure zero-file filter already left out of the removal."""
    source = args.get("from_step")
    if isinstance(source, str) and source.isdigit():
        source = int(source)
    if args.get("paths") or type(source) is not int or not 1 <= source <= len(history):
        return 0
    filtered = history[source - 1]
    props = (getattr(catalog.get(filtered.tool), "args_schema", None) or {}).get("properties", {})
    if not filtered.ok or not isinstance(filtered.result.get("entries"), list):
        return 0
    predicate = {key: value for key, value in filtered.args.items()
                 if key in props and key != "entries" and not props[key].get("runtime_resolved")
                 and props[key].get("semantic_type") != "request_instant"}
    if predicate not in ({"where_field": "file_count", "where_value": "0"},
                         {"where_field": "file_count", "where_in": ["0"]},
                         {"where_field": "file_count", "where_max": 0}):
        return 0
    kept = {row["path"] for row in filtered.result["entries"]
            if isinstance(row, dict) and _literal(row.get("path"))}
    paths = dict.fromkeys(row["path"] for row in filtered.args.get("entries") or ()
                         if isinstance(row, dict) and _literal(row.get("path"))
                         and type(row.get("file_count")) is int and row["file_count"] > 0
                         and row["path"] not in kept)
    return len(resolved_targets({**args, "paths": list(paths)}, query, history, catalog, context)["paths"])
