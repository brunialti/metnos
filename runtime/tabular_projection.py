# SPDX-License-Identifier: MIT
"""Projection of structured records into user-labelled tabular columns.

The labels shown in a spreadsheet are presentation text; record keys are a
machine contract.  Treating the two lists as positional peers can therefore
put valid values under false headings.  This module compiles an explicit,
deterministic projection and fails closed when the relationship is ambiguous.

Two inputs are supported:

* ``column_specs`` is the language-independent contract.  Each item names a
  display ``header``, a canonical record ``source`` and an optional closed-set
  ``transform`` (``identity``, ``basename`` or ``dirname``).
* legacy ``columns`` are resolved through exact keys and a small semantic
  vocabulary.  Ordinals select repeated concepts (for example the first and
  second path); a filename may be derived from the corresponding path.
* optional producer ``field_roles`` disambiguate fields without relying on
  their names or dictionary position; display labels remain localized text.

There is deliberately no positional whole-record fallback.  An unresolved
header is an error, because an incomplete sheet is safer than a plausible but
mislabelled one.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import ntpath
import posixpath
import re
import unicodedata
from typing import Any, Iterable

from field_synonyms import field_group
from record_dates import specific_date_fields


_TRANSFORMS = frozenset({"identity", "basename", "dirname"})

# I nomi canonici sono il contratto tecnico di ``field_roles``. Le loro
# superfici e gli ordinali localizzati sono posseduti dal detection lexicon.
_TABULAR_CONCEPTS = frozenset({
    "path", "directory", "name", "description", "size", "hash", "score",
    "keywords", "date", "domain", "origin", "duplicate", "url", "count",
    "number", "amount", "status",
})

# Positive roles may be incomplete: a missing role never proves a conflict.
# Only this declared semantic opposition is enforced, for any producer/domain.
# Other concepts (e.g. path/name/amount) are not presumed mutually exclusive.
_OPPOSING_ROLES = (frozenset({"origin", "duplicate"}),)


def _read_concept_aliases(*, whole: bool) -> dict[str, list[str]]:
    try:
        from detection_lexicon_seed_residual_nz import tabular_concept_aliases
        return tabular_concept_aliases(include_whole_names=whole)
    except Exception:  # noqa: BLE001 - un lessico incerto non deve indovinare
        return {}


def _concept_aliases() -> dict[str, list[str]]:
    return _read_concept_aliases(whole=False)


def _ordinal_aliases() -> dict[str, list[str]]:
    try:
        from detection_lexicon_seed_residual_nz import tabular_ordinals
        return tabular_ordinals()
    except Exception:  # noqa: BLE001 - un lessico incerto non deve indovinare
        return {}


class TabularProjectionError(ValueError):
    """Raised when a user-facing header cannot be mapped without guessing."""

    def __init__(self, unresolved: Iterable[str], fields: Iterable[str],
                 reason: str = "ambiguous_or_missing") -> None:
        self.unresolved = tuple(str(item) for item in unresolved)
        self.fields = tuple(str(item) for item in fields)
        self.reason = reason
        super().__init__(
            f"{reason}: columns={list(self.unresolved)!r}, "
            f"fields={list(self.fields)!r}"
        )


@dataclass(frozen=True)
class ColumnProjection:
    header: str
    source: str
    transform: str = "identity"


def _normalize(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or "").casefold())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return "_".join(re.findall(r"[^\W_]+", text, re.UNICODE))


def _tokens(value: Any) -> tuple[str, ...]:
    normalized = _normalize(value)
    return tuple(token for token in normalized.split("_") if token)


def _numeric_identity(value: Any) -> str:
    """Technical labels may separate letters and digits without an ordinal.

    Preserve word boundaries and stronger spelling matches. A number in an
    identifier names that field before it can select the Nth semantic field.
    """
    return re.sub(r"(?<=[^\W\d_])_(?=\d)|(?<=\d)_(?=[^\W\d_])", "", _normalize(value))


def _concepts(value: Any, *, whole: bool = False) -> set[str]:
    normalized = _normalize(value)
    token_set = set() if whole else set(_tokens(value))
    found: set[str] = set()
    alias_groups = _read_concept_aliases(whole=True) if whole else _concept_aliases()
    for concept, aliases in alias_groups.items():
        normalized_aliases = {_normalize(alias) for alias in aliases}
        if normalized in normalized_aliases or token_set & normalized_aliases:
            found.add(concept)
    return found


def equivalent_column_source(source: str, fields: Iterable[str]) -> str | None:
    """Find one whole-name alias, respecting stronger spellings and date roles."""
    name = _normalize(source)
    keys = {field: _normalize(field) for field in fields}
    if not keys or name in keys.values():
        return None  # The caller already owns exact and spelling matches.
    concepts = _concepts(name, whole=True)
    surfaces = {name, *concepts}
    variants = {alias for term in surfaces for alias in field_group(term)}
    date_fields = specific_date_fields(name)
    matches = []
    for field, key in keys.items():
        if specific_date_fields(key) != date_fields:
            continue
        other = _concepts(key, whole=True)
        if concepts and other:
            same = bool(concepts & other)
        else:
            same = key in variants or bool(surfaces.intersection(field_group(key)))
        if same:
            matches.append(field)
    return matches[0] if len(matches) == 1 else None


def _ordinal(value: Any) -> int | None:
    ordinal_words = {
        _normalize(form): int(canonical)
        for canonical, forms in _ordinal_aliases().items()
        if str(canonical).isdigit()
        for form in forms
    }
    for token in _tokens(value):
        if token.isdigit() and int(token) > 0:
            return int(token)
        if token in ordinal_words:
            return ordinal_words[token]
    return None


def _usable(value: Any) -> bool:
    return value is not None and value != "" and value != []


def _sample_values(entries: list[dict], field: str, limit: int = 12) -> list:
    values = []
    for entry in entries:
        value = entry.get(field)
        if _usable(value):
            values.append(value)
        if len(values) >= limit:
            break
    return values


def _looks_like_path(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    text = value.strip()
    if re.match(r"^[a-z][a-z0-9+.-]*://", text, re.I):
        return False
    return ("/" in text or "\\" in text
            or bool(re.match(r"^[A-Za-z]:$", text)))


def _looks_like_hash(value: Any) -> bool:
    return isinstance(value, str) and bool(
        re.fullmatch(r"(?:[A-Fa-f0-9]{32}|[A-Fa-f0-9]{40}|[A-Fa-f0-9]{64})",
                     value.strip())
    )


def _declared_field_roles(field_roles: Iterable[dict] | None
                          ) -> dict[str, set[str]]:
    """Normalize producer-declared field semantics, independent of key names."""
    out: dict[str, set[str]] = {}
    for item in field_roles or []:
        if not isinstance(item, dict):
            continue
        field = item.get("field")
        roles = item.get("roles")
        if not isinstance(field, str) or not field or not isinstance(roles, list):
            continue
        normalized = {
            _normalize(role) for role in roles
            if isinstance(role, str) and _normalize(role) in _TABULAR_CONCEPTS
        }
        if normalized:
            out.setdefault(field, set()).update(normalized)
    return out


def _opposed_roles(left: set[str], right: set[str]) -> bool:
    return any(any(role in left and other in right
                   for role in pair for other in pair if role != other)
               for pair in _OPPOSING_ROLES)


def _transformed_roles(roles: set[str], transform: str) -> set[str]:
    if transform == "identity":
        return roles
    # A path derivation needs an explicitly declared path-like input. Do not
    # infer that type from a field name or a sample value.
    if not roles & {"path", "directory"}:
        return set()
    if transform == "basename":
        return (roles - {"path", "directory"}) | {"name"}
    return (roles - {"name"}) | {"path", "directory"}


def _explicit_role_source(header: str, source: str, transform: str,
                          fields: list[str], declared: dict[str, set[str]]) -> str:
    """Repair only a positively declared conflict with one provable mapping.

    Header text and transforms remain the caller's. Incomplete producer roles
    or unfamiliar labels leave an explicit mapping alone. Contradictory roles
    and unresolved conflicts cannot silently produce a misleading heading.
    """
    source_roles = declared.get(source, set())
    if _opposed_roles(source_roles, source_roles):
        raise TabularProjectionError([header], fields, "field_role_conflict")
    # Technical identities such as "Duplicate Of" -> duplicate_of are stronger
    # than an isolated localized token ("duplicate") in that same identity.
    if _normalize(header) == _normalize(source):
        return source
    if not any(source_roles & pair for pair in _OPPOSING_ROLES):
        # No declaration can prove a conflict: preserve the explicit contract
        # without even consulting the presentation vocabulary.
        return source
    concepts = _concepts(header)
    if not _opposed_roles(concepts, source_roles):
        return source
    opposing_concepts = set().union(*_OPPOSING_ROLES)
    if not concepts - opposing_concepts:
        # A role-only label changes which entity supplies the value, not its
        # declared kind. An explicit header concept remains authoritative.
        concepts |= _transformed_roles(source_roles, transform) - opposing_concepts
    candidates = [field for field in fields
                  if not _opposed_roles(declared.get(field, set()),
                                        declared.get(field, set()))
                  and concepts <= _transformed_roles(
                      declared.get(field, set()), transform)]
    if len(candidates) != 1:
        raise TabularProjectionError([header], fields, "field_role_conflict")
    return candidates[0]


def _field_concept_strength(entries: list[dict], field: str,
                            declared_roles: dict[str, set[str]]
                            ) -> dict[str, int]:
    strengths = {concept: 3 for concept in _concepts(field)}
    for concept in declared_roles.get(field, set()):
        strengths[concept] = 5
    samples = _sample_values(entries, field)
    if samples and sum(_looks_like_path(v) for v in samples) * 2 >= len(samples):
        strengths["path"] = max(strengths.get("path", 0), 1)
    if samples and sum(_looks_like_hash(v) for v in samples) * 2 >= len(samples):
        strengths["hash"] = max(strengths.get("hash", 0), 1)
    return strengths


def _fields(entries: list[dict]) -> list[str]:
    """Every public key of every record, in order of first appearance.

    Identity is decided over the whole list: a key seen only late can collide
    with an early spelling or be the populated sibling of an empty alias.
    Values are sampled separately (``_sample_values``).
    """
    out: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        for raw in entry.keys():
            field = str(raw)
            if not field.startswith("_") and field not in seen:
                seen.add(field)
                out.append(field)
    return out


def _choose(candidates: list[tuple[str, int]], ordinal: int | None,
            used: set[str]) -> str | None:
    if ordinal is not None:
        return candidates[ordinal - 1][0] if ordinal <= len(candidates) else None
    if len(candidates) == 1:
        return candidates[0][0]
    if not candidates:
        return None
    best_strength = max(strength for _, strength in candidates)
    strongest = [field for field, strength in candidates
                 if strength == best_strength]
    if len(strongest) == 1:
        return strongest[0]
    unused = [field for field in strongest if field not in used]
    return unused[0] if len(unused) == 1 else None


def _legacy_projection(entries: list[dict], columns: list[str],
                       fields: list[str], field_roles: Iterable[dict] | None
                       ) -> list[ColumnProjection]:
    populated = {field: bool(_sample_values(entries, field)) for field in fields}
    declared_roles = _declared_field_roles(field_roles)
    strengths = {field: _field_concept_strength(
        entries, field, declared_roles) for field in fields}
    try:
        from detection_lexicon_seed_reconciliation import load
        aliases = load() if not all(populated.values()) else None
    except Exception:  # An unavailable alias vocabulary preserves empty identities.
        aliases = None
    projections: list[ColumnProjection] = []
    unresolved: list[str] = []
    used: set[str] = set()

    for header in columns:
        exact = header if header in fields else None
        if exact is None:
            # Resolve identity before consulting values. Broader normalization
            # must not override a unique spelling match or hide collisions.
            matches = [field for field in fields
                       if field.strip().casefold() == header.strip().casefold()]
            if not matches:
                matches = [field for field in fields
                           if _normalize(field) == _normalize(header)]
            if not matches:
                matches = [field for field in fields
                           if _numeric_identity(field) == _numeric_identity(header)]
            if len(matches) > 1:
                unresolved.append(header)
                continue
            exact = matches[0] if matches else None
        if exact is not None and populated.get(exact):
            projections.append(ColumnProjection(header, exact))
            used.add(exact)
            continue

        candidates_by_name = strengths
        if exact is not None:
            canonical = aliases.canonical_field(header) if aliases else None
            words = set(_tokens(header))
            candidates_by_name = {
                field: evidence for field, evidence in strengths.items()
                if words <= set(_tokens(field)) or (
                    canonical is not None and aliases.canonical_field(field) == canonical)}

        concepts = _concepts(header)
        wants_directory = "directory" in concepts
        if wants_directory:
            concepts = (concepts - {"directory"}) | {"path"}
        ordinal = _ordinal(header)
        chosen: str | None = None
        transform = "identity"
        # Without an identity, populated semantic ambiguity stays an error.
        populated_candidates = False

        # A requested filename can be materialized from the corresponding
        # path when the producer exposes only paths.  This is a derivation,
        # not a guessed source value, and works for POSIX and Windows paths.
        if "name" in concepts:
            name_candidates = [
                (field, evidence.get("name", 0))
                for field, evidence in candidates_by_name.items()
                if evidence.get("name") and populated.get(field)
            ]
            populated_candidates = bool(name_candidates)
            chosen = _choose(name_candidates, ordinal, used)
            if chosen is None and not name_candidates:
                path_candidates = [
                    (field, evidence.get("path", 0))
                    for field, evidence in strengths.items()
                    if evidence.get("path") and populated.get(field)
                ]
                populated_candidates = populated_candidates or bool(path_candidates)
                chosen = _choose(path_candidates, ordinal, set())
                transform = "basename" if chosen is not None else "identity"

        if chosen is None:
            # Prefer the concept with the strongest unique evidence.  If a
            # label expresses two incompatible concepts, ambiguity is honest.
            selections: list[tuple[str, str, int]] = []
            for concept in sorted(concepts - {"name"}):
                candidates = [
                    (field, evidence.get(concept, 0))
                    for field, evidence in candidates_by_name.items()
                    if evidence.get(concept) and populated.get(field)
                ]
                populated_candidates = populated_candidates or bool(candidates)
                candidate = _choose(candidates, ordinal, used)
                if candidate is not None:
                    selections.append(
                        (candidate, concept, strengths[candidate][concept]))
            unique_sources = {source for source, _, _ in selections}
            if len(unique_sources) == 1:
                chosen = selections[0][0]
            elif selections:
                best = max(score for _, _, score in selections)
                top = {source for source, _, score in selections if score == best}
                if len(top) == 1:
                    chosen = next(iter(top))

        if chosen is None and (exact is not None or not populated_candidates):
            # Preserve an empty identity; without one, only a unique empty
            # concept with no populated competitor can supply the column.
            empty = [(field, max(strengths[field].get(concept, 0) for concept in concepts))
                     for field in fields if not populated.get(field)
                     and any(strengths[field].get(concept) for concept in concepts)]
            chosen = exact or _choose(empty, ordinal, used)
            if chosen is not None:
                projections.append(ColumnProjection(header, chosen))
                used.add(chosen)
                continue
            if not empty:
                chosen = equivalent_column_source(header, fields)
        if chosen is None:
            unresolved.append(header)
            continue
        elif wants_directory:
            transform = "dirname"
        projections.append(ColumnProjection(header, chosen, transform))
        used.add(chosen)

    if unresolved:
        raise TabularProjectionError(unresolved, fields)
    return projections


def compile_projection(entries: list[dict], columns: Iterable[str] | None = None,
                       column_specs: Iterable[dict] | None = None,
                       field_roles: Iterable[dict] | None = None
                       ) -> list[ColumnProjection]:
    """Compile a safe column projection for ``entries``.

    Explicit specs take precedence.  If they are absent, legacy headers are
    resolved semantically.  The function never falls back to dict order.
    """
    fields = _fields(entries)
    specs = list(column_specs or [])
    if specs:
        projections: list[ColumnProjection] = []
        invalid: list[str] = []
        declared_roles = _declared_field_roles(field_roles)
        for index, spec in enumerate(specs, start=1):
            if not isinstance(spec, dict):
                invalid.append(f"#{index}")
                continue
            header = str(spec.get("header") or "").strip()
            source = str(spec.get("source") or "").strip()
            transform = str(spec.get("transform") or "identity").strip().lower()
            if (not header or source not in fields or transform not in _TRANSFORMS):
                invalid.append(header or f"#{index}")
                continue
            source = _explicit_role_source(
                header, source, transform, fields, declared_roles)
            projections.append(ColumnProjection(header, source, transform))
        if invalid:
            raise TabularProjectionError(invalid, fields, "invalid_column_specs")
        return projections

    headers = [str(column).strip() for column in (columns or [])
               if isinstance(column, str) and column.strip()]
    if not headers:
        return [ColumnProjection(field, field) for field in fields]
    return _legacy_projection(entries, headers, fields, field_roles)


def unproduced_headers(fields: Iterable[str], columns=None, column_specs=None) -> tuple[str, ...]:
    """Headers proved impossible from a declared record schema, without values.

    Reuse the actual writer's identity resolution. A legacy semantic label may
    still resolve from values or runtime roles: leave that decision to execution.
    """
    try:
        compile_projection([dict.fromkeys(fields)], columns, column_specs)
    except TabularProjectionError as error:
        if column_specs:
            return error.unresolved
        return tuple(header for header in error.unresolved if not _concepts(header))
    return ()


def scope_sheet_columns(args: dict, sheet: str, fields: set[str], owners: dict[str, str]) -> None:
    """Keep an explicitly assigned calculation on the sheet that produces it."""
    key = "column_specs" if args.get("column_specs") else "columns"
    columns = args.get(key)
    if not owners or not sheet or not isinstance(columns, list) or not columns:
        return
    missing = set(unproduced_headers(fields, args.get("columns"), args.get("column_specs")))
    foreign = {name.casefold() for name, owner in owners.items() if owner != sheet}
    kept, represented = [], set()
    for column in columns:
        header = column.get("header") if isinstance(column, dict) else column
        source = column.get("source") if isinstance(column, dict) else column
        if not isinstance(header, str) or not isinstance(source, str):
            return  # The writer validates malformed specifications.
        if header in missing and header.casefold() == source.casefold() and source.casefold() in foreign:
            continue
        kept.append(column)
        represented.update((header.casefold(), source.casefold()))
    for name, owner in owners.items():
        if owner == sheet and name in fields and name.casefold() not in represented:
            kept.append({"header": name, "source": name} if key == "column_specs" else name)
    if kept and kept != columns:
        args[key] = kept


def _transform(value: Any, operation: str) -> Any:
    if operation == "identity":
        return value
    text = "" if value is None else str(value)
    path_module = ntpath if "\\" in text else posixpath
    return (path_module.basename(text) if operation == "basename"
            else path_module.dirname(text))


def _cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    if isinstance(value, (list, tuple, set)):
        return ", ".join(str(item) for item in value)
    return value


def project_entries(entries: Iterable[dict], columns: Iterable[str] | None = None,
                    column_specs: Iterable[dict] | None = None,
                    field_roles: Iterable[dict] | None = None) -> list[list]:
    """Return ``[header, *data_rows]`` using a compiled safe projection."""
    records = [entry for entry in (entries or []) if isinstance(entry, dict)]
    projection = compile_projection(
        records, columns, column_specs, field_roles)
    if not projection:
        return []
    rows: list[list] = [[column.header for column in projection]]
    for entry in records:
        rows.append([
            _cell(_transform(entry.get(column.source), column.transform))
            for column in projection
        ])
    return rows


__all__ = [
    "ColumnProjection", "TabularProjectionError", "compile_projection",
    "project_entries",
]
