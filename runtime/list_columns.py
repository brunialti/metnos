# SPDX-License-Identifier: MIT
"""Values of listed records copied from the page, not rewritten by a model.

A list page shows its records as repeated rows whose fields the browser lays
out on separate lines or table cells (`sites_collection_sources.list_rows`).
The code finds the columns: rows of one shape align field by field; a field
equal in every row and followed by a changing one is that column's label.
The model can identify columns once per shape, then read one of the fields
absent from those columns from the visible text of each numbered row.
The code copies every column value independently of those answers.
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field as dataclass_field

from time_window_parser import first_observed_date, normalize_observed_date, observed_month_names

_MAX_COLUMNS = 24
_MAX_EXAMPLE_CHARS = 60
_DERIVED_BATCH_ROWS = 24
_DERIVED_QUERY_CHARS = 12000
_ITEMS = frozenset({"yes", "no"})


def _date(value: str, months: dict | None) -> bool:
    # A month or a day; a bare number is a code even when it reads as a date.
    return (any(ch.isdigit() for ch in value) and not value.isdigit()
            and re.fullmatch(r"\d{4}-\d{2}(?:-\d{2})?",
                             normalize_observed_date(value, month_names=months) or "") is not None)


def _amount(value: str) -> bool:
    from record_identity import _number

    return (_number(value) is not None
            and (any(unicodedata.category(ch) == "Sc" for ch in value)
                 or re.search(r"\d[.,]\d{2}(?!\d)", value) is not None))


def kind(value: str, months: dict | None = None) -> str:
    """Closed kind of one field value, from its form only. `months`: the
    catalog's month names, read once by a caller classifying many values."""
    if not value:
        return "empty"
    if _date(value, months):
        return "date"
    if _amount(value):
        return "amount"
    if not re.search(r"\s", value) and re.search(r"\d", value) and len(value) >= 4:
        return "code"
    return "text"


def _fold(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


@dataclass
class _Column:
    position: int
    label: str = ""
    prefix: int = 0          # words of a label written in the value's own field
    kind: str = "text"


@dataclass
class _Template:
    shape: tuple
    labels: dict             # position -> folded label text
    columns: list            # offered columns, numbered from 1

    @property
    def signature(self) -> tuple:
        return (self.shape, tuple(sorted(self.labels.items())),
                tuple((c.position, c.prefix) for c in self.columns))


def _template(rows: list[list[str]], months: dict | None = None) -> _Template:
    """Columns of rows of one shape (at least two rows)."""
    shape = tuple(kind(value, months) for value in rows[0])
    constant = [len({_fold(row[i]) for row in rows}) == 1 for i in range(len(shape))]
    labels = {i: _fold(rows[0][i]) for i in range(len(shape) - 1)
              if constant[i] and shape[i] == "text" and not constant[i + 1]}
    columns = []
    for i in range(len(shape)):
        if i in labels:
            continue
        column = _Column(i, label=rows[0][i - 1].rstrip(" :") if i - 1 in labels else "",
                         kind=shape[i])
        if shape[i] == "text" and not constant[i]:
            # «Due 12/03/2030» in one field: the words every row starts with
            # are the label when what follows is a typed value in every row.
            words = [row[i].split() for row in rows]
            common = 0
            while (all(len(w) > common + 1 for w in words)
                   and len({_fold(w[common]) for w in words}) == 1):
                common += 1
            kinds = {kind(" ".join(w[common:]), months) for w in words} if common else set()
            if common and len(kinds) == 1 and kinds <= {"date", "amount", "code"}:
                column.prefix, column.kind = common, kinds.pop()
                column.label = " ".join(words[0][:common]).rstrip(" :")
        if column.kind != "empty":
            columns.append(column)
    return _Template(shape, labels, columns[:_MAX_COLUMNS])


def _value(row: list[str], column: _Column) -> str:
    text = row[column.position]
    return " ".join(text.split()[column.prefix:]) if column.prefix else text


def _matches(template: _Template, row: list[str], months: dict | None = None) -> bool:
    """A single row read with a template learned from other rows: same shape
    and the same labels."""
    return (tuple(kind(value, months) for value in row) == template.shape
            and all(_fold(row[i]) == label for i, label in template.labels.items())
            and all(kind(_value(row, c), months) == c.kind for c in template.columns if c.prefix))


def _choice(template: _Template, rows: list[list[str]], fields: list[str], instruction: str,
            tier: str, date_field, call_llm, *, headed: bool = False,
            project: bool = False, matched_fields: dict | None = None) -> dict | None:
    """The model's closed choice for one template, checked; None if unusable."""
    import i18n
    import prompt_loader

    columns = []
    for n, column in enumerate(template.columns, 1):
        examples = list(dict.fromkeys(_value(row, column)[:_MAX_EXAMPLE_CHARS] for row in rows
                                      if _value(row, column)))[:3]
        columns.append({"n": n, "label": column.label, "kind": column.kind, "examples": examples})
    try:
        request = {"request": instruction, "fields": fields, "columns": columns}
        if headed:
            request["headed"] = True
        if project:
            request["project"] = True
        if matched_fields:
            request["matched_fields"] = matched_fields
        raw, _meta = call_llm(
            json.dumps(request, ensure_ascii=False),
            prompt_loader.get("extract_entries_list_columns", i18n.current_lang()),
            tier=tier, max_tokens=64 + 12 * len(fields))
        found = re.search(r"\{.*\}", str(raw or ""), re.S)
        answer = json.loads(found.group()) if found else None
    except Exception:  # noqa: BLE001 -- no usable answer leaves the model path
        return None
    if not isinstance(answer, dict) or answer.get("items") not in _ITEMS:
        return None
    if answer["items"] == "no":
        return {"items": "no"}
    chosen, identifier = answer.get("fields"), answer.get("identifier")
    count = len(template.columns)
    if (not isinstance(chosen, dict) or not set(chosen) <= set(fields)
            or any(type(n) is not int or not 0 <= n <= count for n in chosen.values())
            or type(identifier) is not int or not 0 <= identifier <= count):
        return None
    if matched_fields:
        chosen = {name: n for name, n in chosen.items() if n not in matched_fields.values()}
        chosen.update(matched_fields)
    used = [n for n in chosen.values() if n]
    # The row's own code may sit in a column no requested field takes (real
    # run Fastweb, 10/11/2026: fields date, amount, description, status; the
    # model named the number column, the choice was refused and nine rows
    # lost their identity). `_record` keeps it under `own_code_field()`.
    if len(used) != len(set(used)) or len(used) < (1 if headed else 2):
        return None
    for name, n in chosen.items():
        if n and date_field(name) and template.columns[n - 1].kind != "date":
            return None
    if identifier and template.columns[identifier - 1].kind != "code":
        return None
    if identifier and len({_value(row, template.columns[identifier - 1]) for row in rows}) < len(rows):
        # Each row's own code differs from every other row's: a code repeated
        # across rows belongs to their container (a customer, a contract).
        return None
    return {"items": "yes", "fields": {name: n for name, n in chosen.items() if n},
            "identifier": identifier}


def _headed_template(headings, rows, months) -> _Template:
    columns = []
    for i, label in enumerate(headings[:_MAX_COLUMNS]):
        values = {kind(row[i], months) for row in rows if row[i]}
        columns.append(_Column(i, label=label, kind=values.pop() if len(values) == 1 else "text"))
    return _Template(tuple(c.kind for c in columns), dict(enumerate(headings)), columns)


def _heading_choice(template, fields, field_key, date_field):
    """Unambiguous projection from the headings and requested schema."""
    numbers: dict[str, list[int]] = {}
    for n, column in enumerate(template.columns, 1):
        numbers.setdefault(field_key(column.label), []).append(n)
    chosen = {}
    for name in fields:
        candidates = numbers.get(field_key(name), [])
        if not candidates:
            continue
        if len(candidates) != 1:
            return None
        n = candidates[0]
        if n in chosen.values() or (date_field(name) and template.columns[n - 1].kind != "date"):
            return None
        chosen[name] = n
    return {"items": "yes", "fields": chosen, "identifier": 0} if chosen else None


def own_code_field() -> str:
    """Public field holding a listed row's own code when no requested field
    takes its column; localized, the sheet shows it under this name."""
    from messages import get as message
    name = message("MSG_RECORD_OWN_CODE_FIELD")
    # No literal fallback (§7.13): a missing translation shows its code.
    return name if name and not name.startswith("<missing:") else "MSG_RECORD_OWN_CODE_FIELD"


def _record(row: list[str], template: _Template, choice: dict, fields: list[str],
            *, observed: bool = False) -> dict:
    record = {name: "" for name in fields}
    facts, labels = [], {}
    columns = dict(choice["fields"])
    own = choice["identifier"]
    if own and own not in columns.values():
        name = own_code_field()
        # A requested field of that name mapped elsewhere keeps its column.
        if columns.get(name, 0) == 0:
            columns[name] = own
    for name, n in columns.items():
        column = template.columns[n - 1]
        value = _value(row, column)
        record[name] = value
        if column.label:
            labels[name] = column.label
        if value:
            facts.append({"field": name, "value": value, "owner": "self",
                          "role": "identifier" if n == own else "attribute",
                          "quote": row[column.position]})
    record["_identity_facts"] = facts
    record["_record_extraction"] = "copied"
    if observed:
        # A roleless restriction can match any cell of this observed row.
        record["_record_text_fields"] = list(row)
    if labels:
        record["_record_field_labels"] = labels
    return record


def _has_value(text: str, months: dict | None = None) -> bool:
    """Whether text left beside the copied rows still shows a date (read by
    the shared helper of observed dates) or an amount the model should read."""
    for line in text.splitlines():
        if first_observed_date(line, month_names=months):
            return True
        words = line.split()
        if any(_amount(" ".join(words[n:n + size])) for size in (1, 2)
               for n in range(len(words) - size + 1) if any(ch.isdigit() for ch in words[n])):
            return True
    return False


@dataclass
class Listed:
    records: dict = dataclass_field(default_factory=dict)    # source index -> copied records
    residual: dict = dataclass_field(default_factory=dict)   # source index -> text for the model
    meta: dict = dataclass_field(default_factory=dict)       # closed diagnostics counters
    observed_rows: int = 0                                  # distinct potentially relevant rows
    unread_rows: int = 0                                    # bound rows with no usable reading
    unverified_blocks: int = 0                              # unread spans without known row boundaries
    derived: list = dataclass_field(default_factory=list)   # copied record, missing fields, row text


def _derived_replies(raw: str):
    """Keep every complete numbered reply, even when the last line is cut."""
    decoder = json.JSONDecoder()
    raw = raw.lstrip()
    if raw.startswith("```"):
        raw = raw.partition("\n")[2].lstrip()
    if re.match(r"\[\s*\[", raw):
        raw = raw[1:].lstrip()
    while raw.startswith("["):
        try:
            reply, end = decoder.raw_decode(raw)
        except ValueError:
            raw = raw.partition("\n")[2].lstrip()
        else:
            yield reply
            raw = raw[end:].lstrip(", \t\r\n")


def _derived_batches(rows: dict, room: int):
    batch = []
    used = 0
    for number, (_record, row_text) in rows.items():
        size = len(json.dumps([number, row_text], ensure_ascii=False)) + 2
        if size > room:
            continue
        if len(batch) == _DERIVED_BATCH_ROWS or used + size > room:
            yield batch
            batch, used = [], 0
        batch.append(number)
        used += size
    if batch:
        yield batch


def fill_derived_cells(listed: Listed, instruction: str, tier: str, *, call_llm,
                       record_usage, progress) -> tuple[int, str | None]:
    """Read only the missing cells. A reply is bound to this row and batch."""
    if not listed.derived:
        return 0, None
    import i18n
    import prompt_loader
    from llm_invocation import LocalModelUnavailable

    by_fields: dict = {}
    for number, (record, fields, row_text) in enumerate(listed.derived, 1):
        by_fields.setdefault(fields, {})[number] = (record, row_text)
    total = len(listed.derived)
    done = 0
    progress(done, total)
    prompt = prompt_loader.get("extract_entries_derived_cells", i18n.current_lang())
    for fields, rows in by_fields.items():
        envelope = {"request": instruction, "fields": fields, "rows": []}
        room = _DERIVED_QUERY_CHARS - len(json.dumps(envelope, ensure_ascii=False))
        for batch in _derived_batches(rows, room):
            pending = dict.fromkeys(batch)
            for _attempt in range(2):
                query = json.dumps({**envelope, "rows": [[n, rows[n][1]] for n in pending]},
                                   ensure_ascii=False)
                cap = min(4096, 32 + 28 * len(pending) * len(fields))
                try:
                    raw, usage = call_llm(query, prompt, tier=tier, max_tokens=cap,
                                          max_query_chars=_DERIVED_QUERY_CHARS)
                except LocalModelUnavailable as exc:
                    return total - done, str(exc)
                except Exception:  # an unread batch leaves the copied rows usable
                    continue
                record_usage(usage, cap)
                for reply in _derived_replies(str(raw or "")):
                    if (not isinstance(reply, list) or len(reply) != len(fields) + 1
                            or type(reply[0]) is not int or reply[0] not in pending):
                        continue
                    number, *values = reply
                    record, row_text = rows[number]
                    witness = _fold(row_text)
                    if any(value is not None and (not isinstance(value, str) or not _fold(value)
                                                  or _fold(value) not in witness)
                           for value in values):
                        continue
                    record.update((field, value) for field, value in zip(fields, values)
                                  if value is not None)
                    pending.pop(number)
                    done += 1
                progress(done, total)
                if not pending:
                    break
    return total - done, None


def copy_listed_rows(sources: list, fields: list[str], instruction: str, tier: str,
                     *, call_llm, date_field=lambda _name: False, field_key=_fold) -> Listed:
    """Copy the requested fields of every bound row of the listed sources.

    Rows of one page are grouped by their shape; a shape seen in two rows or
    more gives a template, a single row is read only with a template of the
    same shape and labels. Sources whose rows are not all copied stay whole
    for the model.
    """
    from sites_collection_sources import repeated_list_rows

    listed = Listed()
    meta = listed.meta
    months = observed_month_names()
    # A photo only covers earlier rows if it survived this extraction's limits.
    repeated = repeated_list_rows(sources)

    def note(key, n=1):
        meta[key] = meta.get(key, 0) + n

    pages: dict[tuple, list] = {}
    observed, bounded, skipped, sectioned = {}, {}, {}, {}
    for index, source in enumerate(sources):
        rows = source.get("_source_list") if isinstance(source, dict) else None
        if not (isinstance(rows, dict) and isinstance(rows.get("ref"), str)
                and isinstance(rows.get("rows"), list)):
            continue
        text = source.get("text") if isinstance(source.get("text"), str) else ""
        for ordinal, row in enumerate(rows["rows"]):
            segments = row.get("segments") if isinstance(row, dict) else None
            start, end = (row.get("start"), row.get("end")) if isinstance(row, dict) else (None, None)
            labels = row.get("headings") if isinstance(row, dict) else None
            headings = (tuple(labels) if isinstance(labels, list) and isinstance(segments, list)
                        and len(labels) == len(segments) and all(isinstance(s, str) and s for s in labels)
                        else ())
            if (isinstance(segments, list) and segments and all(isinstance(s, str) for s in segments)
                    and type(start) is int and type(end) is int and 0 <= start < end <= len(text)):
                span = start, end
                if ordinal in repeated.get(index, ()):
                    skipped.setdefault(index, set()).add(span)
                if rows.get("observed") is True or headings:
                    observed.setdefault(index, set()).add(span)
                    # The browser can bind a fragment of a visual row. Count
                    # it as one row only with an independent structural witness.
                    types = [kind(value, months) for value in segments] if len(segments) >= 3 else []
                    if (headings or row.get("sectioned") is True
                            or (types.count("date") == 1 and types.count("amount") == 1)):
                        bounded.setdefault(index, set()).add(span)
                if row.get("sectioned") is True:
                    sectioned.setdefault(index, set()).add(span)
                pages.setdefault((rows["ref"], headings), []).append((index, start, end, segments))
    if not pages and not skipped:
        return listed
    groups, singles, templates = [], [], {}
    for (_ref, headings), rows in pages.items():
        if headings:
            groups.append((rows, headings))
            continue
        by_shape: dict[tuple, list] = {}
        for item in rows:
            by_shape.setdefault(tuple(kind(value, months) for value in item[3]), []).append(item)
        for items in by_shape.values():
            (groups if len(items) > 1 else singles).append((items, ()))
    choices: dict[tuple, dict | None] = {}

    def choose(template, rows, *, headed=False, project=False):
        key = headed, project, template.signature
        if key not in choices:
            heading_choice = _heading_choice(template, fields, field_key, date_field) if headed else None
            if heading_choice and not instruction:
                choices[key] = heading_choice
                return heading_choice
            choices[key] = _choice(template, rows, fields, instruction, tier, date_field, call_llm,
                                   headed=headed, project=project,
                                   matched_fields=heading_choice["fields"] if heading_choice else None)
            note("list_choice_calls")
            # Diagnostics: the kind of the column each field took, never values.
            choice = choices[key]
            meta.setdefault("list_choices", []).append(
                "unusable" if choice is None else choice["items"] if choice["items"] == "no" else " ".join(
                    f"{name}:{template.columns[n - 1].kind}{'+label' if template.columns[n - 1].label else ''}"
                    f"{'+id' if n == choice['identifier'] else ''}"
                    for name, n in sorted(choice["fields"].items()))
                + ("" if not choice["identifier"] or choice["identifier"] in choice["fields"].values()
                   else f" own:{template.columns[choice['identifier'] - 1].kind}+id"))
        return choices[key]

    copied: dict[int, list] = {}
    page_labels: dict[tuple, set] = {}

    def kept(item):
        index, start, end, _segments = item
        return (start, end) not in skipped.get(index, ())

    def copy_row(index, start, end, segments, template, choice):
        observed_row = (start, end) in observed.get(index, ())
        record = _record(segments, template, choice, fields, observed=observed_row)
        if observed_row:
            missing = tuple(name for name in fields if name not in choice["fields"])
            if missing:
                record["_record_derived_fields"] = missing
                row_text = "\n".join(_value(segments, column) for column in template.columns
                                     if column.kind == "text" and _value(segments, column))
                if row_text:
                    listed.derived.append((record, missing, row_text))
        copied.setdefault(index, []).append((start, end, record))

    for items, headings in groups:
        retained = [item for item in items if kept(item)]
        if not retained:
            continue
        rows = [item[3] for item in items]
        template = _headed_template(headings, rows, months) if headings else _template(rows, months)
        if not headings:
            templates.setdefault(template.signature, template)
        choice = choose(template, rows, headed=bool(headings),
                        project=bool(headings) or any(item[0] in observed for item in items))
        if choice is None:
            note("list_unusable_choices")
            continue
        if choice["items"] == "no":
            note("list_not_items")
            for index, start, end, _segments in items:
                if ((start, end) in observed.get(index, ())
                        and (start, end) not in sectioned.get(index, ())):
                    skipped.setdefault(index, set()).add((start, end))
            continue
        for index, start, end, segments in retained:
            copy_row(index, start, end, segments, template, choice)
        # The same label read as two different fields on one page is declared.
        page = items[0][0]
        for name, n in choice["fields"].items():
            label = template.columns[n - 1].label
            if label:
                page_labels.setdefault((str(sources[page].get("url")), _fold(label)), set()).add(name)
    changes = sum(1 for names in page_labels.values() if len(names) > 1)
    if changes:
        meta["list_choice_changes"] = changes
    for items, _ in singles:
        if not kept(items[0]):
            continue
        index, start, end, segments = items[0]
        template = next((t for t in templates.values() if _matches(t, segments, months)), None)
        choice = choices.get((False, index in observed, template.signature)) if template else None
        if not choice or choice.get("items") != "yes":
            continue
        copy_row(index, start, end, segments, template, choice)
        note("list_single_rows")
    for index in copied.keys() | skipped.keys() | observed.keys():
        source = sources[index]
        declared = source["_source_list"]["rows"]
        text = source["text"]
        rows = sorted(copied.get(index, ()), key=lambda item: item[0])
        ignored = skipped.get(index, set())
        copied_spans = {row[:2] for row in rows}
        if rows:
            listed.records[index] = [record for _start, _end, record in rows]
            note("list_copied_rows", len(rows))
        if index in observed:
            distinct = observed[index] - ignored
            missing = distinct - copied_spans
            unread = missing.intersection(bounded.get(index, ()))
            listed.observed_rows += len(distinct & copied_spans) + len(unread)
            listed.unread_rows += len(unread)
            listed.unverified_blocks += len(missing - unread)
        # A known row shape must never be expanded into a whole-page rewrite
        # just because the model's column choice was unusable.
        removed = copied_spans | ignored | sectioned.get(index, set())
        if not removed:
            continue
        pieces, tail = [], 0
        for start, end in sorted(removed):
            pieces.append(text[tail:start])
            tail = end
        pieces.append(text[tail:])
        left = "\n".join(piece.strip() for piece in pieces if piece.strip())
        left_rows = len(declared) - len(removed)
        unread_observed = bool(observed.get(index, set()) - removed)
        listed.residual[index] = left if unread_observed or _has_value(left, months) else ""
        if left_rows:
            note("list_rows_left_to_model", left_rows)
    return listed
