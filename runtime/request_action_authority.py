"""Authority for a signed effect comes from the owner's request."""
from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import cached_property, wraps
from uuid import uuid4

from detection_lexicon import native_ready_mapping, phrase_spans, polarity_state_at
from frozen_plan_consent import executor_binding, fingerprint as imprint
from prefilter import _ACTION_VALUES_RE, _action_text, canonical_verb_spans
from request_action_contract import (
    ACTIONS, ACTION_MESSAGE_KEYS, FOLDER_CHECK, UnresolvedAction, folder_probe_arguments, rule_for,
)
from vocab import PRODUCER_VERBS, canonical_object, detect_implicit_actions


REQUEST_TEXT = "request_action_text"
RESUMED_GRANT = "request_action_grant"
REFUSED = "request_action_refused"
UNRESOLVED = "unresolved_request_action"
STALE_CONSENT = "request_action_consent_required"
_WORDS = re.compile(r"[^\W_]+")
_QUOTED_LINES = re.compile(r"(?m)^[^\S\n]*>[^\n]*")
_FENCED_BLOCKS = re.compile(r"(?ms)^[^\S\n]*(`{3,}|~{3,})[^\n]*\n.*?(?:^[^\S\n]*\1[^\S\n]*(?=\n|\Z)|\Z)")
_BOUNDARY = re.compile(r"[,;.!?\n]")
_LEADS = ("request_lead", "clause_break")
_GROUP = ("group_link", "each_word", "group_word", "record_word", "article")
active_request = ContextVar("request_action_request", default=None)
_sources = ContextVar("request_action_inputs", default=((), {}, {}))
_read_origin = ContextVar("request_action_source", default=((), "", ""))


def pasted_authority(text, mask):
    """Only subtract from the submitted text. Browser positions use UTF-16."""
    if not isinstance(mask, str) or not re.fullmatch("[01]+", mask) or "1" not in mask:
        return ""
    offset = 0
    kept = []
    for char in text:
        width = 2 if ord(char) > 0xffff else 1
        bit = mask[offset:offset+width]
        if bit not in ("0"*width, "1"*width):
            return ""
        # A clipboard block cannot join two parts into a new instruction.
        kept.append("\n" if bit[0] == "1" else char)
        offset += width
    if offset != len(mask):
        return ""
    marked = "".join(kept)
    for match in re.finditer(r"\S+", text):
        part = marked[match.start():match.end()]
        if part.strip() and part != match[0]:
            return ""
    if not evidence(marked).actions <= evidence(text).actions:
        return ""
    return marked


def request_text(query, context):
    context = context or {}
    return context.get(REQUEST_TEXT, context.get("user_query_raw", query)) or ""


@contextmanager
def bind_request(text, context=None):
    current = active_request.set(Invocation(text, context or {}))
    try:
        yield
    finally:
        active_request.reset(current)


def with_request_authority(run):
    @wraps(run)
    def wrapped(executor, framework, *, query="", runtime_ctx=None, **options):
        with bind_request(request_text(query, runtime_ctx), runtime_ctx):
            return run(executor, framework, query=query, runtime_ctx=runtime_ctx, **options)

    return wrapped


def invocation_refusal(rules):
    if not rules:
        return None
    current = active_request.get()
    request, context = (current.request, current.context) if current else (Request(frozenset()), {})
    rejection = decision(request, rules)
    if rejection:
        producers, source, target = _read_origin.get()
        return refusal(replace(rejection, producers=producers, source=source, target=target), context)
    return None


def unresolved():
    from messages import get

    return {"ok": False, "error_class": UNRESOLVED,
            "error": get("MSG_REQUEST_ACTION_UNRESOLVED")}


def stale_consent():
    from messages import get

    return {"ok": False, "error_class": STALE_CONSENT,
            "error": get("MSG_REQUEST_ACTION_CONSENT_REQUIRED"), "ask": True}


def is_refusal(observation):
    return observation.get("error_class") in {REFUSED, UNRESOLVED, STALE_CONSENT}


def _phrases(concept, text):
    return phrase_spans(f"parser.grounding.{concept}", text)


def _mask(text):
    def blank(match):
        return re.sub(r"[^\n]", " ", match[0])

    return _action_text(_QUOTED_LINES.sub(blank, _FENCED_BLOCKS.sub(blank, text)))


def _tokens(text):
    return {match.span() for match in _WORDS.finditer(text)}


def _qualifier_only(prefix, *, negated=False):
    tokens = _tokens(prefix)
    kinds = (*_LEADS, "negation") if negated else _LEADS
    leads = {span for kind in kinds for start, end in _phrases(kind, prefix)
             for span in tokens if start <= span[0] and span[1] <= end}
    left = tokens - leads
    if not left:
        return True
    if not _phrases("each_word", prefix):
        return False
    return all(any(start <= lo and hi <= end for kind in _GROUP
                   for start, end in _phrases(kind, prefix)) for lo, hi in left)


def _distributive_folder_scope(prefix):
    # A read can introduce the object from a folder group, e.g. a search
    # across each first-level folder. This cannot authorize a mutating verb.
    for start, end in _phrases("each_word", prefix):
        lead = prefix[:start]
        link = next((lo for lo, hi in _phrases("group_link", lead) if not _WORDS.search(lead[hi:])), start)
        if _qualifier_only(lead[:link]) and _phrases("folder_word", prefix[end:]):
            return True
    return False


def _object_matches(text):
    aliases = native_ready_mapping("parser.grounding.action_object")
    specific = [(match.start(), match.end(), kind) for kind, forms in aliases.items() for form in forms
                for match in re.finditer(r"\b" + re.escape(form) + r"\b", text, re.IGNORECASE)]
    matches = [(match.start(), -len(match[0]), kind) for match in _WORDS.finditer(text)
               if not any(start <= match.start() < end for start, end, _ in specific)
               and (kind := canonical_object(match[0]))]
    matches.extend((start, start - end, kind) for start, end, kind in specific)
    matches.extend((start, start - end, "dirs") for start, end in _phrases("folder_word", text))
    return [(start, kind) for start, _, kind in sorted(set(matches))]


def _clause_object(tail, original, prior, *, action=None):
    place = _phrases("place_link", tail)
    concept = {"send": "reply_word", "share": "share_document"}.get(action)
    objects = _phrases(concept, tail) if concept else ()
    if objects:
        # A bilingual article immediately before the object can also be a
        # destination marker in another language.
        start = objects[0][0]
        articles = {span for span in _phrases("article", tail[:start])
                    if not tail[span[1]:start].strip()}
        place = [span for span in place if span not in articles]
    named = _phrases("output_name_link", tail)
    limit = min((lo for lo, _ in (*place, *named)), default=len(tail))
    head = tail[:limit]
    matches = _object_matches(head)
    if objects and start < limit and (not matches or start < matches[0][0]):
        return "messages" if action == "send" else "files"
    if matches:
        return matches[0][1]
    from tool_grammar import _looks_like_fs_path

    named_path = any(_looks_like_fs_path(match[0])
                     for match in _ACTION_VALUES_RE.finditer(original[:limit]))
    if named_path and (not (_tokens(head) - set(_phrases("article", head)))
                       or (not prior and _phrases("copy_word", head))):
        return "files"
    if not _WORDS.search(head) and place:
        # A leading destination modifier does not supply the object to move.
        matches = _object_matches(tail[place[0][1]:])
        if matches and matches[0][1] == "dirs":
            matches = matches[1:]
        if matches:
            return matches[0][1]
    head = head.strip()
    if (not _WORDS.search(head) or (0, len(head)) in _phrases("object_pronoun", head)
            or any(_phrases(kind, head) for kind in
            ("copy_word", "record_word", "group_word", "newest", "oldest"))):
        return prior
    return None


def _sent_file_role(tail, offset):
    # Decide from the words before the first file. A name is masked, so
    # even a filename made from a content noun stays a direct object.
    head = tail[:offset]
    if _phrases("copy_word", head) or _phrases("original_word", head):
        return "files"
    content = _phrases("file_content", tail)
    links = _phrases("content_link", head) + _phrases("source_link", head)
    if not content and not links:
        return "files"
    for start, end in links:
        if any(hi <= start and not _WORDS.search(head[hi:start]) for _, hi in content):
            qualifier = head[end:]
            if not (_tokens(qualifier) - set(_phrases("article", qualifier))):
                return "messages"
    return None


def _quoted(original):
    return [m for m in _ACTION_VALUES_RE.finditer(original) if m[0][0] in ('"', "'", '`', '“', '‘', '«')]


def _file_values(original):
    from args_extractor import _KNOWN_EXTENSIONS
    from prefilter import _FS_EXTENSIONS
    from tool_grammar import _looks_like_fs_path

    quoted = {m.start(): m for m in _quoted(original)}
    end = 0
    for token in re.finditer(r"\S+", original):
        start = token.start()
        if start < end:
            continue
        if start in quoted:
            value = quoted[start][0][1:-1]
            end = quoted[start].end()
        else:
            value = token[0].rstrip(",;:.!?)")
        if "@" in value or "://" in value:
            continue
        suffix = re.search(r"\.(\w+)$", value)
        ext = suffix[1].casefold() if suffix else ""
        known = _looks_like_fs_path(value) or ext in _FS_EXTENSIONS or ext in _KNOWN_EXTENSIONS
        if known or suffix:
            yield start, value, known, ext


def _send_object(verb, tail, original, kind):
    from prefilter import _detect_domain_in_query

    if _phrases("attachment_word", tail):
        return "files"
    first = next((pos for pos, obj in _object_matches(tail) if obj in {"files", "dirs"}), len(tail))
    # Names are blanked in the action view. Read only their structure here.
    for start, value, known, ext in _file_values(original):
        if known:
            first = min(first, start)
            break
        # A domain or number can qualify content already named. A bare
        # unknown name, even after a recipient, needs clarification.
        head = verb + tail[:start]
        lead = next((end for start, end in phrase_spans("notify.request", head)
                     if start == 0), len(verb))
        content = head[lead:]
        content = content[:min((lo for lo, _ in _phrases("place_link", content)), default=len(content))]
        if (not (_tokens(content) - set(_phrases("article", content)))
                or not (ext.isdecimal() or _detect_domain_in_query(value))):
            return None
    return _sent_file_role(tail, first) if first < len(tail) else kind


@dataclass(frozen=True)
class Request:
    actions: frozenset[tuple[str, str]]
    clarification: frozenset[tuple[str, str]] = frozenset()
    maintenance: bool = False
    missing_object: frozenset[str] = frozenset()
    file_source: str = ""
    writes: tuple[tuple[str, str], ...] = ()
    clauses: tuple = field(default=(), compare=False)
    text: str = field(default="", compare=False, repr=False)

    def permits(self, rule):
        return (rule["action"], rule["object"]) in self.actions

    def alternative(self, query, intent, catalog, rejection):
        omit = tuple(ex.name for ex in catalog
                     if (rules := (getattr(ex, "execution_policy", None) or {}).get("request_actions"))
                     and all(rule["action"] != "none" and not self.permits(rule) for rule in rules))
        actions = [item for item in intent.actions or () if isinstance(item, dict) and
                   (item.get("verb") not in ACTIONS or (item["verb"], item.get("object")) in self.actions)]
        if len(self.writes) == 1 and not self.actions:
            # Just the failed, write-only proposal. Keep the actual bytes
            # outside generation and bind them to the same target at execution.
            target, literal = self.writes[0]
            matches = [m for m in _quoted(query) if m[0][1:-1] == literal]
            if len(matches) == 1:
                m = matches[0]
                query = query[:m.start()] + '"…"' + query[m.end():]
                intent.keywords = [target]
        if rejection.unread:
            read = {"verb": "read", "object": "files"}
            send = {"verb": rejection.action, "object": rejection.object_kind}
            actions = [read] + [item for item in actions if item != read]
            if send not in actions:
                actions.append(send)
        intent.actions = actions
        return query, omit


@dataclass
class Invocation:
    text: str
    context: dict

    @cached_property
    def request(self):
        return evidence(self.text)


@dataclass(frozen=True)
class Rejection:
    position: int
    action: str
    object_kind: str
    ask: bool = False
    producers: tuple[str, ...] = ()
    source: str = ""
    target: str = ""
    unread: str = ""


def evidence(text):
    masked = _mask(text)
    if not masked.strip():
        return Request(frozenset())
    spans = canonical_verb_spans(masked)
    breaks = [(match.start(), match.end()) for match in _BOUNDARY.finditer(masked)]
    breaks.extend(_phrases("clause_break", masked))
    contrasts = set(phrase_spans("syntax.contrast", masked))
    breaks.extend(contrasts)
    breaks.sort()
    actions = set()
    missing_object = set()
    prior_file = source = ""
    writes = []
    clauses = []
    prior = None
    for action, start in spans:
        left = max((end for _, end in breaks if end <= start), default=0)
        prefix = masked[left:start]
        right = next((lo for lo, _ in breaks if lo > start), len(masked))
        verb = _WORDS.match(masked, start)
        if verb is None:
            continue
        tail, original = masked[verb.end():right], text[verb.end():right]
        polarity = polarity_state_at(masked, start)
        if polarity != "asserted":
            # A contrast can pick up the object of the denied clause, never
            # its verb. The next clause still needs its own asserted action.
            if polarity == "negated" and _qualifier_only(prefix, negated=True) and any(
                    lo >= right and not _WORDS.search(masked[right:lo]) for lo, _ in contrasts):
                prior = _clause_object(tail, original, None) or prior
            continue
        if action in {"read", "describe", "write"} and _qualifier_only(prefix):
            names = [(pos, name) for pos, name, known, _ in _file_values(original) if known]
            if action != "write":
                prior_file = names[0][1] if len(names) == 1 else ""
            else:
                # Match a single payload to its own target, never to another write.
                quoted = _quoted(original)
                labels = _phrases("file_content", tail)
                payloads = [m for m in quoted if any(end <= m.start() for _, end in labels)
                            or (not labels and all(pos != m.start() for pos, _ in names))]
                if len(payloads) == 1:
                    targets = [name for pos, name in names if pos != payloads[0].start()]
                    if len(targets) == 1:
                        writes.append((targets[0], payloads[0][0][1:-1]))
        if action in PRODUCER_VERBS:
            if _qualifier_only(prefix) or _distributive_folder_scope(prefix):
                prior = _clause_object(tail, original, None) or prior
            continue
        if action not in ACTIONS or not _qualifier_only(prefix):
            continue
        group = _object_matches(prefix) if _phrases("each_word", prefix) else ()
        kind = _clause_object(tail, original, group[0][1] if group else prior, action=action)
        if action == "send":
            # A leading noun with a source is not an instruction to send.
            message_verb = _phrases("message_verb", verb[0])
            if message_verb and any(lo == 0 for lo, _ in _phrases("source_link", tail.lstrip())):
                continue
            if message_verb or (not kind and _WORDS.search(tail)):
                kind = "messages"
            # A file qualifying the address is not also an attachment.
            # Only cut the destination after an explicit message object.
            for lo, _ in _phrases("delegate_address", tail):
                if (any(obj == "messages" for _, obj in _object_matches(tail[:lo]))
                        and not _phrases("attachment_word", tail)):
                    tail, original, kind = tail[:lo], original[:lo], "messages"
                    break
            kind = _send_object(verb[0], tail, original, kind)
            if kind == "messages" and _phrases("file_content", tail):
                source = next((name for _, name, known, _ in _file_values(original) if known), prior_file)
        if action == "delete":
            from empty_folder_removal import requested as removes_empty_dirs
            if removes_empty_dirs(masked[start:right]):
                kind = "dirs"
        if kind:
            actions.add((action, kind))
            # A comma before the next quoted item in a list is not a new order.
            end = right
            while end < len(text) and text[end] == ",":
                item = re.match(r'\s*["“«][^"”»\n]+["”»]\s*', text[end + 1:])
                if item is None:
                    break
                end += 1 + item.end()
            # "Delete the people Alfa and Beta" ends in a name, not a second order.
            if action == "delete" and end < len(text):
                for lo, hi in phrase_spans("parser.compound.list_connector", masked):
                    if (lo == end and re.fullmatch(r"\s+[\w-]+\s*[.!?]?\s*", masked[hi:])
                            and not any(pos >= hi for _, pos in spans)):
                        end = len(text)
                        break
            clauses.append((action, kind, text[start:end]))
            prior = kind
        else:
            # The plan may suggest an object, but cannot supply its own authority.
            missing_object.add(action)

    implicit = detect_implicit_actions(masked, explicit_verbs=[v for v, _ in spans])
    clarification = {
        (entry["verb_canonical"], entry["object"]) for entry in implicit
        if entry["verb_canonical"] in ACTIONS and entry["strategy"] in {"ask", "auto"}
    }
    maintenance = not actions and any(_qualifier_only(masked[:start])
                                      for start, _ in _phrases("maintenance", masked))
    return Request(frozenset(actions), frozenset(clarification), maintenance, frozenset(missing_object),
                   source, tuple(writes), tuple(clauses), text)


def rules_at_plan(executor, args):
    """A role resolved by a backend may have either declared effect at planning."""
    try:
        rule = rule_for(executor, args)
        return (rule,) if rule else ()
    except UnresolvedAction:
        return tuple(rule for role in ("ordinary", "trash")
                     if (rule := rule_for(executor, args, folder_role=role)))


def decision(request, rules, *, position=0):
    if not rules or any(request.permits(rule) for rule in rules):
        return None
    first = rules[0]
    action, object_kind = first["action"], first["object"]
    return Rejection(position, action, object_kind,
                     ask=action in request.missing_object or (action, object_kind) in request.clarification)


def _arguments_imprint(args):
    return imprint({key: value for key, value in args.items() if not key.startswith("_")})


def _referenced_sources(args, history, catalog):
    from engine.executor import _referenced_steps

    producers = []
    source = ""
    for step in _referenced_steps(args, list(history)):
        executor = catalog.get(step.tool)
        if executor is None:
            continue
        producers.append(imprint((executor.name, _arguments_imprint(getattr(step, "args", {}) or {}))))
        if getattr(step, "ok", False):
            source = executor.name
    return tuple(sorted(set(producers))), source


@contextmanager
def bind_origin(args, history, catalog):
    current = _read_origin.set((*_referenced_sources(args, history, catalog), _arguments_imprint(args)))
    inputs = _sources.set((history, catalog, args))
    try:
        yield
    finally:
        _sources.reset(inputs)
        _read_origin.reset(current)


def _write_slots(args):
    if args.get("path"):
        yield args["path"], args, "content"
    for item in args.get("files") or ():
        if isinstance(item, dict):
            yield item.get("path"), item, "content"
    contents = args.get("contents")
    if isinstance(contents, list):
        for i, path in enumerate(args.get("paths") or ()):
            if i < len(contents):
                yield path, contents, i


def matches_write(request, plan, catalog):
    writers = {e.name for e in catalog if file_operation(e) == "write"}
    paths = [path for step in plan.steps if step.tool in writers for path, _, _ in _write_slots(step.args)]
    return paths == [target for target, _ in request.writes]


def restore_file_text(request, executor, args):
    if file_operation(executor) == "write":
        for path, row, field in _write_slots(args):
            for target, literal in request.writes:
                if path == target:
                    row[field] = literal


def file_operation(executor):
    return (getattr(executor, "filesystem", None) or {}).get("operation")


def _from_read(value, source, history, catalog, observed):
    """Trace the actual payload backwards. Every link must precede its consumer."""
    from engine.executor import _STEPREF_RE, _STEPSREF_RE, _resolve_stepref_with_fallback

    limit = len(history)
    while isinstance(value, str):
        single = _STEPREF_RE.fullmatch(value.strip())
        ref = single or _STEPSREF_RE.fullmatch(value.strip())
        if not ref:
            return False
        index = int(ref[1]) - int(bool(single))
        if not 0 <= index < limit:
            return False
        step = history[index]
        if index < len(observed):
            actual = observed[index]
            if (not actual.ok or actual.tool != step.tool or not isinstance(actual.result, dict)
                    or actual.result.get("truncated") or actual.result.get("readable") is False):
                return False
            part = _resolve_stepref_with_fallback(actual.result, ref[2])
            if not isinstance(part, str) or not part.strip():
                return False
        executor = catalog.get(step.tool)
        operation = file_operation(executor)
        if operation == "read":
            args = observed[index].args if index < len(observed) else step.args
            return ref[2] == "content" and args.get("path") == source
        # A path returned by a writer is not a transformation of its input.
        schema = getattr(executor, "args_schema", None) or {}
        if operation or "content" not in (schema.get("properties") or {}):
            return False
        limit = index
        value = step.args.get("content")
    return False


def inspect_plan(framework, query, context, catalog, *, seeds=(), observed=()):
    by_name = {executor.name: executor for executor in catalog or ()}
    text = request_text(query, context)
    current = active_request.get()
    request = current.request if current and current.text == text else None
    if _phrases("maintenance", text):
        request = request or evidence(text)
        if request.maintenance:
            return Rejection(0, "", "", ask=True)
    history = list(seeds)
    observed = observed or seeds
    for position, step in enumerate(framework.steps, 1):
        args = step.args or {}
        candidates = [(step.tool, args)]
        for name in ("on_approve", "on_reject"):
            branch = args.get(name)
            if isinstance(branch, dict) and isinstance(branch.get("args"), dict):
                tool = branch.get("tool", branch.get("executor"))
                if isinstance(tool, str):
                    candidates.append((tool, branch["args"]))
        for tool, effective in candidates:
            rules = rules_at_plan(by_name.get(tool), effective)
            if not rules:
                continue
            if request is None:
                request = evidence(text)
            rejection = decision(request, rules, position=position)
            if rejection:
                producers, source = _referenced_sources(effective, history, by_name)
                return replace(rejection, producers=producers, source=source, target=_arguments_imprint(effective))
            if request.file_source and any((r["action"], r["object"]) == ("send", "messages") for r in rules):
                messages = effective.get("messages")
                if not isinstance(messages, list) or not messages or not all(
                        isinstance(m, dict) and _from_read(m.get("body"), request.file_source, history, by_name, observed)
                        and not m.get("body_html") for m in messages):
                    return Rejection(position, "send", "messages", unread=request.file_source)
        history.append(step)
    return None


def refusal(rejection, context):
    from messages import get
    from monitor_request_actions import record

    context = context or {}
    if RESUMED_GRANT in context and not context.get(REQUEST_TEXT):
        return stale_consent()
    if rejection.unread:
        return {"ok": False, "error_class": REFUSED, "error": get("MSG_REQUEST_ACTION_UNREAD"), "ask": False}
    if rejection.ask and not rejection.action:
        return {"ok": False, "error_class": REFUSED,
                "error": get("MSG_REQUEST_ACTION_CLARIFY_SCOPE"), "ask": True}
    action = get(ACTION_MESSAGE_KEYS[rejection.action])
    if rejection.ask:
        text = get("MSG_REQUEST_ACTION_CLARIFY", action=action)
    else:
        # Without a structured origin, distinct turns must still warn. The
        # Monitor sees only the hash and the catalog name, if observed.
        owner = context.get("owner_user_id") or context.get("actor")
        origin = rejection.producers or (context.get("turn_id") or uuid4().hex,)
        count = record(imprint((owner, rejection.action, rejection.object_kind, rejection.target, origin)),
                       code=REFUSED, action=rejection.action, source=rejection.source)
        text = ""
        if count == 1:
            text = (get("MSG_REQUEST_ACTION_STOPPED_SOURCE", action=action,
                        source=get("MSG_REQUEST_ACTION_SOURCE_READ")) if rejection.source else
                    get("MSG_REQUEST_ACTION_STOPPED", action=action))
        elif count == 3:
            text = get("MSG_REQUEST_ACTION_REPEATED", action=action, count=count)
    return {"ok": False, "error_class": REFUSED, "error": text, "ask": rejection.ask}


def effective_arguments(executor, args, *, owner, device):
    """Use the same argument normalization and placement as the file broker."""
    from executor_helpers import normalize_array_args, normalize_unique_items

    schema = getattr(executor, "args_schema", None) or {}
    actual = normalize_unique_items(normalize_array_args(dict(args), schema), schema)
    if not device and owner:
        from filesystem_permissions import served_operation
        from server_filesystem import manifest_for, settled

        if broker_operation := served_operation(manifest_for(executor), actual):
            actual = settled(owner, broker_operation, actual)
    # An omitted signed default and that same value filled by the runtime are
    # one operation. An explicit runtime override still changes the imprint.
    defaults = {name: field["default"] for name, field in schema.get("properties", {}).items()
                if "default" in field}
    return {**defaults, **{key: value for key, value in actual.items() if not key.startswith("_")}}


def consent_fingerprint(executor, args, *, owner, device=None, partition=None):
    return imprint({
        "binding": executor_binding(executor), "owner": owner, "device": device or None,
        "arguments": effective_arguments(executor, args, owner=owner, device=device),
        "partition": partition,
    })


def invocation_grant(executor, action, args, *, owner, device=None, folder=None, recipients=None):
    grant = imprint(("roles", action, folder, consent_fingerprint(executor, args, owner=owner, device=device)))
    if recipients and (recipients.deliveries or recipients.identities):
        return imprint((grant, list(recipients.deliveries.items()), list(recipients.identities.items())))
    return grant


def resolve_folder(executor, args, **placement):
    from agent_runtime import _invoke_executor_impl

    observation = _invoke_executor_impl(
        executor, folder_probe_arguments(executor, args), _folder_probe=True, **placement)
    folder = observation.get(FOLDER_CHECK) if observation.get("ok") else None
    if (not isinstance(folder, dict) or folder.get("role") not in {"ordinary", "trash"}
            or not isinstance(folder.get("effective"), dict)):
        raise UnresolvedAction("the chosen backend did not resolve the destination")
    return folder


def _role_question(executor, rule, args, context, text, slots, grant):
    from approval_request import role_question
    from messages import get
    from monitor_request_actions import record

    producers, source, target = _read_origin.get()
    from request_action_roles import reading_source
    source, source_key, readers = reading_source(source)
    if not producers:
        producers = tuple(imprint((s.tool, _arguments_imprint(s.args))) for s in readers)
    action = rule["action"]
    role_key = tuple(slots)
    origin = producers or (context.get("turn_id") or uuid4().hex,)
    fingerprint = imprint((context.get("owner_user_id") or context.get("actor"), action,
                           rule["object"], target or _arguments_imprint(args), origin, role_key))
    count = record(fingerprint, code=REFUSED, action=action, source=source)
    label = get(ACTION_MESSAGE_KEYS[action])
    if count == 1:
        prompt = get("MSG_ACTION_ROLE_STOP", action=label, role="{role}",
                     source=get(source_key) if source_key else "").strip()
    else:
        prompt = get("MSG_ACTION_ROLE_SHORT", action=label, role="{role}")
    if count == 3:
        prompt = get("MSG_REQUEST_ACTION_REPEATED", action=label, count=count) + " " + prompt
    frozen = {"type": "resume_action_roles", "tool": executor.name, "args": args,
              "slots": role_key, "grant": grant, REQUEST_TEXT: text,
              **{k: context.get(k) for k in ("owner_user_id", "actor", "target_device",
                                             "target_device_id", "turn_id", "conversation_id",
                                             "source_request_id")}}
    rows = max((len(v) for v in args.values() if isinstance(v, list)), default=1)
    return role_question(prompt=prompt, slots=slots, count=rows, frozen=frozen)


def before_effect(executor, args, context, query):
    """Stop before a preview, a workload submission or a direct invocation."""
    from request_action_roles import uncertain_roles

    rules = rules_at_plan(executor, args)
    if not rules or RESUMED_GRANT in context or context.get("_row_consent"):
        return None
    current = active_request.get()
    request = current.request if current else evidence(request_text(query, context))
    if not any(request.permits(r) and any(uncertain_roles(request, r, args, context)) for r in rules):
        return None
    grant, stop = proposed_grant(executor, args, context, query)
    return stop or (None if grant else unresolved())


def proposed_grant(executor, args, context, query, *, report=True, answered=False):
    """Bind the question to the operation shown, on the host that would execute it."""
    if not rules_at_plan(executor, args):
        return "", None
    import devices
    import placement
    from agent_runtime import _canonicalize_remote_data_plane, finalize_local_executor_args
    from paired_device_arg_resolver import resolve_paired_device_args
    from program_start_consent import apply_saved
    from sandbox import invocation_skills

    owner = context.get("owner_user_id") or devices.owner_id_for_actor(context.get("actor") or "host")
    actor = context.get("actor") or "host"
    target = context.get("target_device")
    policy = getattr(executor, "placement", None) or {}
    device = None
    bound_id = context.get("target_device_id")
    try:
        args = resolve_paired_device_args(args, executor.args_schema, actor=actor)
        if placement.uses_device_selection(policy, target, colocated=bool(args.get("_colocate_server")),
                                           skills=invocation_skills(executor, args)):
            owner = devices.owner_id_for_actor(actor)
            candidates = [item for item in devices.list_devices()
                          if (getattr(item, "owner_user_id", "host") or "host") == owner
                          and (not bound_id or item.id == bound_id)]
            chosen = placement.choose_placement(policy, {"device": target} if target else None, candidates,
                                                platforms=getattr(executor, "platforms", None),
                                                executor_name=executor.name)
            if chosen != placement.SERVER:
                device = str(chosen)
        probe_args = args
        if device is not None:
            args = _canonicalize_remote_data_plane(apply_saved(executor, args, owner=owner, device_id=device))
        else:
            args = finalize_local_executor_args(executor, {**args, "_actor": actor}, owner_user_id=owner,
                                                create_person_folder=False)
        folder = None
        try:
            action = rule_for(executor, args)
        except UnresolvedAction:
            if device is not None:
                return "", unresolved()
            folder = resolve_folder(
                executor, probe_args, actor=actor, owner_user_id=owner,
                channel=context.get("channel"), turn_id=context.get("turn_id"),
            )
            action = rule_for(executor, args, folder_role=folder["role"])
        if action:
            rejection = decision(evidence(request_text(query, context)), (action,))
            if rejection:
                producers, source, target = _read_origin.get()
                stopped = refusal(replace(rejection, producers=producers, source=source, target=target), context) if report else None
                return "", stopped
            from self_recipient_resolver import MessageRecipients

            recipients = None if device else MessageRecipients.for_action(
                executor, action, args, owner=owner, actor=actor)
            grant = invocation_grant(executor, action["action"], args, owner=owner,
                                     device=device, folder=folder, recipients=recipients)
            if not answered:
                from request_action_roles import uncertain_roles
                text = request_text(query, context)
                slots = list(uncertain_roles(evidence(text), action, args, context))
                if slots:
                    return "", (_role_question(executor, action, probe_args, context, text, slots, grant)
                                if report else None)
            return grant, None
    except UnresolvedAction:
        return "", unresolved()
    except (placement.PlacementError, LookupError, TypeError, ValueError, OSError):
        return "", unresolved()
    return "", None


def consume_grant(executor, rule, args, *, owner, device=None, folder=None, recipients=None):
    current = active_request.get()
    context = current.context if current else {}
    if not rule:
        return None
    if RESUMED_GRANT not in context:
        if context.get("_sealed_rows"):
            return None
        return before_effect(executor, args, dict(context, owner_user_id=owner), current.text if current else "")
    saved = context[RESUMED_GRANT]
    if not saved or saved != invocation_grant(executor, rule["action"], args, owner=owner,
                                              device=device, folder=folder, recipients=recipients):
        return stale_consent()
    context[RESUMED_GRANT] = ""
    return None
