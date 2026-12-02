"""Compose source actions from labels on numbered words, without rewriting text."""
from __future__ import annotations

import re
from enum import StrEnum

from vocab import (ACTIONS, OBJECTS, OBJECT_DEFAULT_MUTATING_VERB,
                   PRECURSOR_VERBS, PROCESSOR_VERBS)


class SourceRole(StrEnum):
    SOURCE = "source"
    DESTINATION = "destination"
    LITERAL = "literal"
    EMPTY = "empty"
    OTHER = "other"


class SourceProducerUnavailable(ValueError):
    """The planner's catalog has no producer for a proposed source pair."""


def needs_source(actions: list[dict]) -> bool:
    for action in actions:
        verb, obj = action["verb"], action["object"]
        if verb in PRECURSOR_VERBS:
            return False
        if verb in PROCESSOR_VERBS or (
                verb in {"create", "write"} and OBJECT_DEFAULT_MUTATING_VERB.get(obj) == "write"):
            return True
    return False


def missing_artifact_consumer(query: str, actions: list[dict]) -> bool:
    """An artifact of a different type may be the output omitted from a lone read."""
    if len(actions) != 1 or actions[0]["verb"] not in PRECURSOR_VERBS:
        return False
    from compound_decomposer import _format_hint_mapping
    text = query.casefold()
    return any(obj != actions[0]["object"] and re.search(r"\b" + re.escape(hint) + r"\b", text)
               for hint, (obj, _format) in _format_hint_mapping().items())


def compose_sources(actions: list[dict], roles, word_count: int, *,
                    available_pairs: set[tuple[str, str]],
                    missing_destination: bool = False) -> list[dict]:
    """Invalid labels raise before any change; ``action=0`` labels an omitted action.

    Other action numbers refer to the unchanged, one-based legacy decomposition;
    source numbers refer to labels. Word numbers identify the same source, so
    two reads with the same verb/object but different words remain distinct.
    """
    if not isinstance(roles, list) or len(roles) > 64:
        raise ValueError("roles must be a list of at most 64 labels")
    if not roles:
        return actions
    existing = []
    referenced = set()
    for node in roles:
        if not isinstance(node, dict) or set(node) != {
                "role", "words", "action", "verb", "object", "source"}:
            raise ValueError("invalid label fields")
        role, words, action, source = (node[k] for k in
                                       ("role", "words", "action", "source"))
        if (not all(isinstance(node[k], str) for k in ("role", "verb", "object"))
                or role not in SourceRole or node["verb"] not in ACTIONS
                or node["object"] not in OBJECTS):
            raise ValueError("label outside the closed vocabulary")
        if (not isinstance(words, list) or not words
                or any(type(w) is not int or not 1 <= w <= word_count for w in words)
                or words != sorted(set(words))):
            raise ValueError("unaligned word references")
        if type(action) is not int or not 0 <= action <= len(actions):
            raise ValueError("invalid action reference")
        if type(source) is not int or not 0 <= source <= len(roles):
            raise ValueError("invalid source reference")
        if action:
            existing.append(action)
            if any(node[k] != actions[action - 1].get(k) for k in ("verb", "object")):
                raise ValueError("label disagrees with its action")
        elif role != SourceRole.SOURCE and not (
                missing_destination and role == SourceRole.DESTINATION and source
                and node["verb"] in {"create", "write"}
                and OBJECT_DEFAULT_MUTATING_VERB.get(node["object"]) == "write"):
            raise ValueError("invalid new action")
        if role == SourceRole.SOURCE:
            if node["verb"] not in PRECURSOR_VERBS:
                raise ValueError("a source label must read data")
            if (node["verb"], node["object"]) not in available_pairs:
                raise SourceProducerUnavailable
        if source:
            if role not in {SourceRole.SOURCE, SourceRole.DESTINATION}:
                raise ValueError("invalid source relationship")
            referenced.add(source)
    if existing != list(range(1, len(actions) + 1)):
        raise ValueError("labels must cover each existing action once")
    if any(roles[index - 1]["role"] != SourceRole.SOURCE for index in referenced):
        raise ValueError("a link must point to a source label")
    if any(not n["action"] and n["role"] == SourceRole.SOURCE and i not in referenced
           for i, n in enumerate(roles, 1)):
        raise ValueError("unconsumed new source")

    composed, positions, visiting, sources = [], {}, set(), {}

    def emit(index):
        if index in positions:
            return positions[index]
        if index in visiting:
            raise ValueError("cyclic source relationship")
        visiting.add(index)
        node = roles[index - 1]
        source = emit(node["source"]) if node["source"] else 0
        pair = {k: node[k] for k in ("verb", "object")}
        key = (node["verb"], node["object"], tuple(node["words"]), source)
        if node["role"] == SourceRole.SOURCE and key in sources:
            position = sources[key]
        else:
            if source:
                pair["source_action"] = source
            pair["source_words"] = node["words"]
            composed.append(pair)
            position = len(composed)
            if node["role"] == SourceRole.SOURCE:
                sources[key] = position
        positions[index] = position
        visiting.remove(index)
        return position

    for i in range(1, len(roles) + 1):
        emit(i)
    # Literal/empty labels alone leave the historical mono/compound path intact.
    return composed if any(a.get("source_action") for a in composed) else actions
