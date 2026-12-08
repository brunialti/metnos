# SPDX-License-Identifier: MIT
"""A very long answer is delivered as a file, not written whole in the chat.

Roberto, 12/11/2026: a job answered with a table of 500 rows, 147,000
characters, shown whole in the conversation. An answer longer than a person
reads in a chat goes into a file to download, chosen by its nature: a sheet
when it is a table, a text otherwise. The chat keeps the beginning and says
where the rest is (§2.7: what is cut is declared, with shown and total).

One rule for every turn and channel: it is applied where a turn is closed
(``TurnLog.write``), on the message as the person would have read it. The
file rides the turn's ordinary attachments, so the web chat shows a link to
download and Telegram receives a document.
"""
from __future__ import annotations

from contextlib import suppress
import hashlib
import json
import os
import time
import uuid
from itertools import islice
from pathlib import Path

import config as C
from logging_setup import get_logger

log = get_logger(__name__)

# Longer than this, an answer is a document. About a hundred lines.
MAX_CHAT_ANSWER_CHARS = 6000
# Rows a results file may hold. In the chat an answer is cut to what a person
# reads; a file can carry them all (Roberto, 13/11/2026: «128k o 256k»).
FILE_ROWS = 256_000
# What stays in the chat fits one pushed message on every channel.
SHORT_ANSWER_CHARS = 3200
_SHOWN_ROWS = 20
# A file nobody can reach any more is not kept: the links of a turn resolve
# only while the turn is recent.
KEEP_DAYS = 30
# Marks the engine puts around a table cell that must not wrap (private use).
_NOWRAP = ("", "")
_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def presentation_limits(executor):
    schema = getattr(executor, "args_schema", None) or {}
    properties = schema.get("properties", schema)
    return {name: spec for name, spec in properties.items()
            if isinstance(spec, dict) and spec.get("pipeline_role") == "presentation_limit"
            and type(spec.get("complete_value")) is int}


def complete_presentation_args(executor, args):
    """Widen only omitted, declared presentation caps before execution/admission."""
    missing_caps = {name: _complete_presentation_value(spec)
                    for name, spec in presentation_limits(executor).items()
                    if name not in args}
    return {**args, **missing_caps} if missing_caps else args


def _complete_presentation_value(spec):
    value = spec["complete_value"]
    return min(value if value > 0 else FILE_ROWS, FILE_ROWS, spec.get("maximum", FILE_ROWS))


def retain_presentation_contract(executor, args, result):
    """Keep the declared limits with the result, including across a long job."""
    limits = presentation_limits(executor)
    if not isinstance(result, dict) or not limits:
        return result
    result = {**result, "_presentation_limits": limits,
              "_presentation_contract": getattr(executor, "presentation", None)
              or result.get("_presentation_contract")}
    field = result.get("cap_field")
    spec = limits.get(field)
    if (result.get("truncated") is True and spec and field in args
            and args[field] not in (0, _complete_presentation_value(spec))):
        return {**result, "truncated_intentional": True}
    return result


def answers_dir() -> Path:
    return C.PATH_USER_DATA / "answers"


# ---- reading the message ------------------------------------------------------

def _is_row(line: str) -> bool:
    text = line.strip()
    return len(text) >= 2 and text.startswith("|") and text.endswith("|")


def _cells(line: str) -> list[str]:
    """The cells of one table line; ``\\|`` is a bar inside a cell."""
    body = line.strip()[1:-1]
    cells, current, index = [], [], 0
    while index < len(body):
        char = body[index]
        if char == "\\" and body[index + 1:index + 2] == "|":
            current.append("|")
            index += 2
            continue
        if char == "|":
            cells.append("".join(current))
            current = []
        else:
            current.append(char)
        index += 1
    cells.append("".join(current))
    return [cell.replace(_NOWRAP[0], "").replace(_NOWRAP[1], "").strip() for cell in cells]


def _is_separator(line: str) -> bool:
    if not _is_row(line):
        return False
    cells = _cells(line)
    return bool(cells) and all(
        len(cell) >= 3 and set(cell) <= set("-:") and "-" in cell for cell in cells)


def largest_table(text: str) -> tuple[int, int] | None:
    """Line span ``(first, end)`` of the table with most rows, header and
    separator included, or None when the message holds no table."""
    lines = text.split("\n")
    best, index = None, 0
    while index < len(lines) - 1:
        if _is_row(lines[index]) and _is_separator(lines[index + 1]):
            end = index + 2
            while end < len(lines) and _is_row(lines[end]):
                end += 1
            if best is None or end - index > best[1] - best[0]:
                best = (index, end)
            index = end
        else:
            index += 1
    return best


def _bounded(text: str, limit: int) -> str:
    from markdown_limits import omitted_items_notice, prefix

    head, omitted = prefix(text, limit)
    if omitted:
        return "\n\n".join(filter(None, (head, omitted_items_notice(omitted))))
    if len(head) < len(text.strip()):
        return (head + " …").lstrip()
    return head


# ---- writing the file ---------------------------------------------------------

def _native(value: str):
    """A plain whole number as a number, so the sheet sorts and sums it;
    every other cell stays the text it is."""
    digits = value[1:] if value.startswith("-") else value
    if digits.isascii() and digits.isdigit() and len(digits) <= 15 and (
            digits == "0" or not digits.startswith("0")):
        return int(value)
    return value


def _write_sheet(path: Path, header: list[str], rows,
                 notes: list[str], *, sheet: str, notes_sheet: str) -> None:
    import openpyxl
    from openpyxl.cell import WriteOnlyCell

    book = openpyxl.Workbook(write_only=True)
    table = book.create_sheet(sheet[:31] or "Sheet")
    table.freeze_panes = "A2"

    def append(worksheet, values) -> None:
        cells = []
        for value in values:
            cell = WriteOnlyCell(worksheet, value=_native(value))
            # Text is written as text: a cell that begins with «=» is shown,
            # never computed (the same rule as the shared sheet writer).
            if isinstance(cell.value, str):
                cell.data_type = "s"
            cells.append(cell)
        worksheet.append(cells)

    try:
        append(table, header)
        for row in rows:
            append(table, row)
        if notes:
            other = book.create_sheet(notes_sheet[:31] or "Notes")
            for line in notes:
                append(other, [line])
        book.save(path)
    except Exception:
        # A failed streaming write can leave private worksheet XML in TMPDIR.
        # openpyxl only removes it automatically once that sheet is archived.
        for worksheet in book.worksheets:
            writer = worksheet._writer
            if writer is not None and os.path.exists(writer.out):
                if not worksheet.closed:
                    with suppress(Exception):
                        worksheet.close()
                with suppress(Exception):
                    writer.close()
                with suppress(OSError):
                    writer.cleanup()
        raise


def _store(name: str, write) -> Path:
    """Write through a temporary file; the final name appears complete."""
    folder = answers_dir()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = folder / name
    staged = folder / f".{name}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        write(staged)
        os.chmod(staged, 0o600)
        os.replace(staged, target)
    finally:
        try:
            staged.unlink()
        except OSError:
            pass
    return target


def prune(now: float | None = None) -> int:
    """Remove answer files older than ``KEEP_DAYS``; returns how many."""
    limit = (now if now is not None else time.time()) - KEEP_DAYS * 86400
    removed = 0
    try:
        candidates = list(answers_dir().iterdir())
    except OSError:
        return 0
    for item in candidates:
        try:
            if item.is_file() and item.stat().st_mtime < limit:
                item.unlink()
                removed += 1
        except OSError:
            continue
    return removed


# ---- every result, not only the rows a chat shows -------------------------------

def _rendered_table(step, lines: list[str], span: tuple[int, int]) -> dict | None:
    """Recognize a renderer-owned block, including its count notice, by
    extent and fingerprint; never by the localized words of that notice."""
    result = getattr(step, "result", None)
    rendered = result.get("_rendered_table") if isinstance(result, dict) else None
    if not isinstance(rendered, dict):
        return None
    first, end = span
    count = rendered.get("lines")
    if (type(count) is not int or count < end - first
            or first + count > len(lines) or rendered.get("shown") != end - first - 2):
        return None
    block = "\n".join(lines[first:first + count])
    if hashlib.sha256(block.encode("utf-8")).hexdigest() != rendered.get("sha256"):
        return None
    return rendered


def _records(turn, lines: list[str], span: tuple[int, int]):
    """The records of the last step that produced a list, with the tool that
    produced them and the step, or None. They are what the answer's table was
    drawn from: the chat shows a bounded number of rows, the tool returned
    them all."""
    fallback = None
    for step in reversed(getattr(turn, "steps", None) or []):
        result = getattr(step, "result", None)
        entries = result.get("entries") if isinstance(result, dict) else None
        if not (isinstance(entries, list) and entries) and isinstance(result, dict):
            entries = result.get("results")
        if (isinstance(entries, list) and entries
                and all(isinstance(entry, dict) for entry in entries)):
            found = entries, str(getattr(step, "chosen_tool", "") or ""), step
            if _rendered_table(step, lines, span) is not None:
                return found
            if fallback is None:
                fallback = found
    return fallback


def _beyond_the_cap(turn, step, tool: str, have: int):
    """The records of a reading step that its tool cut at its own cap on
    results, asked again with the cap raised to what a file holds; None when
    there is nothing more to ask or no way to ask.

    the design guide §2.11, exception of 13/11/2026: when the answer becomes a file
    the cap widens by itself, without asking. Only for a tool that produces
    by reading (never one that changes something, never one that works on a
    list it was given), only for a cap that is an argument of that tool, and
    only through the turn's own way of running a step.
    """
    import vocab

    run = getattr(turn, "_rerun_step", None)
    result = getattr(step, "result", None)
    field = (result.get("file_cap_field") or result.get("cap_field")) if isinstance(result, dict) else None
    verb = tool.partition("_")[0]
    if (not callable(run) or not isinstance(field, str) or not field
            or result.get("truncated") is not True or result.get("truncated_intentional")
            or result.get("cap_expandable") is False
            or verb not in vocab.SAFE_VERBS or verb in vocab.PROCESSOR_VERBS):
        return None
    args = getattr(step, "resolved_args", None) or getattr(step, "raw_args", None)
    if not isinstance(args, dict) or type(args.get(field, 0)) is not int:
        return None
    total = result.get("available_total")
    wanted = min(total, FILE_ROWS) if type(total) is int and total > 0 else FILE_ROWS
    if wanted <= have:
        return None
    again = run(tool, {**args, field: wanted})
    entries = again.get("entries") if isinstance(again, dict) and again.get("ok") is not False else None
    if (not isinstance(entries, list) or len(entries) <= have
            or not all(isinstance(entry, dict) for entry in entries)):
        return None
    return entries, again


def _all_rows(entries: list, tool: str, header: list[str],
              shown_with: dict | None = None):
    """Every record as the row the chat would have shown, same columns; None
    when the records are not what the message's table was drawn from.

    ``shown_with`` is the table the step's result carried when the message
    was drawn (its tool's own, or the one of the step its records came from);
    without it the tool's declared table is read from the catalog. The
    columns are the ones the message showed, whatever the further rows hold.
    """
    from engine import executor as engine

    presentation = shown_with
    try:
        if not presentation:
            from loader import load_catalog
            known = load_catalog().executors.get(tool)
            presentation = getattr(known, "presentation", None)
    except Exception as exc:  # noqa: BLE001 - without a catalog the plain table is used
        log.debug("long_answers: presentation of %s unavailable: %r", tool, exc)
    contract = presentation.get("list") if isinstance(presentation, dict) else None
    if isinstance(contract, dict) and contract.get("columns"):
        declared = {str(spec["key"]): spec for spec in contract["columns"]}
        if not header or any(key not in declared for key in header):
            return None
        columns = [declared[key] for key in header]
        rows = ([engine._presentation_cell_text(entry, column) for column in columns]
                for entry in islice(entries, FILE_ROWS))
        return rows, min(len(entries), FILE_ROWS)
    paged = engine._paged_tables.set(False)
    try:
        table = engine._entries_table(entries[:FILE_ROWS], max_rows=FILE_ROWS,
                                      max_chars=10 ** 9, presentation=presentation,
                                      columns=header)
    finally:
        engine._paged_tables.reset(paged)
    lines = table.split("\n")
    if len(lines) < 3 or not _is_row(lines[0]) or not _is_separator(lines[1]) \
            or _cells(lines[0]) != header:
        return None
    rows = [_cells(line) for line in lines[2:] if _is_row(line)]
    return rows, len(rows)


def _without_step_notices(turn, step, text: str) -> str:
    """``text`` without the cut notices of ``step``, and the turn without the
    question to widen that step: the file holds what they spoke of."""
    number = getattr(step, "step_num", None)
    for notice in (getattr(turn, "_truncation_notices_by_step", None) or {}).get(number, ()):
        text = text.replace(notice, "", 1)
    caps = getattr(turn, "expandable_caps", None)
    if isinstance(caps, list):
        turn.expandable_caps = [cap for cap in caps if not (
            isinstance(cap, dict) and cap.get("step_num") == number and "cap_field" in cap)]
    return text.strip()


# ---- the rule -----------------------------------------------------------------

def _texts() -> dict:
    from messages import get as message

    return {key: message(code) for key, code in (
        ("stem", "MSG_LONG_ANSWER_FILE_STEM"), ("sheet", "MSG_LONG_ANSWER_SHEET"),
        ("notes", "MSG_LONG_ANSWER_NOTES"))}


def _as_sheet(text: str, span: tuple[int, int], token: str, texts: dict, turn=None):
    from messages import get as message

    lines = text.split("\n")
    first, end = span
    header, rows = _cells(lines[first]), [_cells(line) for line in lines[first + 2:end]]
    # The file holds every record the tool returned, not only the rows the
    # message had room for.
    found = _records(turn, lines, span) if turn is not None else None
    shown = total = len(rows)
    widened = sheet_source = None
    if found is not None:
        entries, tool, step = found
        original_count = len(entries)
        rendered = _rendered_table(step, lines, span)
        if rendered is not None:
            total = rendered["total"]
        try:
            widened = _beyond_the_cap(turn, step, tool, len(entries))
        except Exception as exc:  # noqa: BLE001 - what the tool returned the first time is still there
            log.warning("long_answers: step not run again without its cap (%r)", exc)
        if widened is not None:
            entries = widened[0]
        complete = None
        if len(entries) > shown:
            try:
                shown_with = getattr(step, "result", None)
                complete = _all_rows(
                    entries, tool, header,
                    shown_with.get("_presentation_contract")
                    if isinstance(shown_with, dict) else None)
            except Exception as exc:  # noqa: BLE001 - the rows of the message are still there
                log.warning("long_answers: full results not rendered (%r), message rows kept", exc)
        if complete is not None and complete[1] > shown:
            rows, shown = complete
            total = len(entries)
            if rendered is not None and shown >= original_count:
                sheet_source = step
            if widened is not None:
                # The file now holds what the notice of this step said was
                # left out: the notice and the question to widen go away, and
                # what is still missing is said with the new numbers.
                beyond = widened[1].get("available_total") if widened[1].get("truncated") is True else None
                total = beyond if type(beyond) is int and beyond > len(entries) else len(entries)
                text = _without_step_notices(turn, step, text)
                lines = text.split("\n")
                span = largest_table(text)
                first, end = span if span is not None else (first, end)
        if rendered is not None and shown >= max(total, len(entries)):
            # Only a complete file replaces the whole renderer-owned block.
            # A failed reconstruction or a file cap keeps its cut visible.
            end = first + rendered["lines"]
    before, after = "\n".join(lines[:first]).strip(), "\n".join(lines[end:]).strip()
    notes = [line for block in (before, after) for line in block.split("\n") if line.strip()]
    name = f"{texts['stem']}-{token}.xlsx"
    path = _store(name, lambda staged: _write_sheet(
        staged, header, rows, notes, sheet=texts["sheet"], notes_sheet=texts["notes"]))
    # In the chat: the outcome in short, not the first rows (Roberto,
    # 13/11/2026). What the tool itself said before and after the table stays.
    notice = (message("MSG_LONG_ANSWER_RESULTS", total=total, name=name) if shown >= total
              else message("MSG_LONG_ANSWER_RESULTS_CAPPED", shown=shown, total=total, name=name))
    prose = max(200, (SHORT_ANSWER_CHARS - len(notice)) // 2 - 100)
    short = "\n\n".join(part for part in (
        _bounded(before, prose), notice, _bounded(after, prose)) if part)
    return path, _XLSX_MIME, short, sheet_source


def _as_text(text: str, token: str, texts: dict):
    from markdown_limits import omitted_items_notice, prefix
    from messages import get as message

    name = f"{texts['stem']}-{token}.txt"
    path = _store(name, lambda staged: staged.write_text(text, encoding="utf-8"))
    head, omitted = prefix(text, SHORT_ANSWER_CHARS)
    notice = message("MSG_LONG_ANSWER_TEXT", shown=len(head), total=len(text), name=name)
    return path, "text/plain", "\n\n".join(
        filter(None, (head, omitted_items_notice(omitted), notice))), None


def _complete_results(turn):
    """The last actual result, expanded by its declared default, not prose length."""
    for step in reversed(getattr(turn, "steps", ())):
        tool = getattr(step, "chosen_tool", "")
        if not tool or tool == "final_answer" or tool.startswith("@"):
            continue
        result = getattr(step, "result", None)
        if not isinstance(result, dict) or result.get("source_complete") is not True:
            return None
        args = getattr(step, "resolved_args", None) or getattr(step, "raw_args", {})
        entries = result.get("entries", result.get("results"))
        if not isinstance(entries, list) or result.get("truncated_intentional"):
            return None
        for field, spec in (result.get("_presentation_limits") or {}).items():
            default = spec.get("default")
            complete = _complete_presentation_value(spec)
            if (type(default) is int and default > 0 and len(entries) > default
                    and (field not in args or args[field] in (0, complete))):
                return entries, result, step
        return None


def _complete_sheet(found, text, token, texts):
    from engine import executor as engine
    from messages import get as message
    from partitioned_runs import notice as partition_notice

    entries, result, step = found
    count = min(len(entries), FILE_ROWS)
    contract = (result.get("_presentation_contract") or {}).get("list", {})
    columns = contract.get("columns") or []
    if columns:
        filled = [spec for spec in columns if any(
            not engine._blank(engine._presentation_value(row, spec))
            for row in islice(entries, count))]
        columns = filled or columns
    else:
        columns = [{"key": key, "source": key} for key in engine._generic_columns(
            [row for row in islice(entries, count) if isinstance(row, dict)],
            engine._TABLE_MAX_COLS, None)]
    if not columns:
        raise ValueError("results have no tabular presentation")
    header = [str(spec["key"]) for spec in columns]
    def row(record):
        values = (engine._presentation_value(record, spec) for spec in columns)
        return [json.dumps(value, ensure_ascii=False, sort_keys=True)
                if isinstance(value, (list, tuple, dict)) else str(value) for value in values]

    rows = (row(record) for record in islice(entries, count))
    name = f"{texts['stem']}-{token}.xlsx"
    path = _store(name, lambda staged: _write_sheet(
        staged, header, rows, text.splitlines(),
        sheet=texts["sheet"], notes_sheet=texts["notes"]))
    total = max(len(entries), result.get("available_total") or 0)
    notice = (message("MSG_LONG_ANSWER_RESULTS", total=total, name=name) if count >= total
              else message("MSG_LONG_ANSWER_RESULTS_CAPPED", shown=count, total=total, name=name))
    partitions = _bounded(partition_notice(result), SHORT_ANSWER_CHARS // 2)
    prose = text.removesuffix(partition_notice(result)).rstrip()
    budget = max(200, SHORT_ANSWER_CHARS - len(notice) - len(partitions) - 4)
    short = "\n\n".join(part for part in (_bounded(prose, budget), partitions, notice) if part)
    return path, _XLSX_MIME, short, step if count == len(entries) else None


def deliver_as_file(turn) -> bool:
    """Move a too-long answer of ``turn`` into a file among its attachments
    and leave its beginning as the message; True when it was done.

    Never raises: a file that cannot be written leaves the beginning with the
    cut declared, which is still better than a wall of text.
    """
    text = str(getattr(turn, "final_message", "") or "")
    # A turn that ends in an error can carry a wall of text too (16/11/2026:
    # what a long job had found, 300,000 characters, given back when a later
    # step failed). A question keeps its form and is never moved.
    kind = getattr(turn, "final_kind", "")
    if kind != "answer" and kind != "error":
        return False
    from messages import get as message

    token = (str(getattr(turn, "turn_id", "") or "") or uuid.uuid4().hex)[:8]
    try:
        try:
            complete = _complete_results(turn)
        except Exception as exc:  # noqa: BLE001 - optional metadata never breaks an old answer
            log.debug("long_answers: complete-list metadata unavailable: %r", exc)
            complete = None
        if len(text) <= MAX_CHAT_ANSWER_CHARS and complete is None:
            return False
        texts = _texts()
        span = largest_table(text)
        made = _complete_sheet(complete, text, token, texts) if complete else None
        if made is None and span is not None and span[1] - span[0] - 2 > _SHOWN_ROWS:
            try:
                made = _as_sheet(text, span, token, texts, turn)
            except Exception as exc:  # noqa: BLE001 - the text file still holds it all
                log.warning("long_answers: sheet not written (%r), text instead", exc)
        path, mime, short, sheet_source = made or _as_text(text, token, texts)
    except Exception as exc:  # noqa: BLE001 - never the reason a turn is lost
        from markdown_limits import omitted_items_notice, prefix

        log.warning("long_answers: answer file not written: %r", exc)
        head, omitted = prefix(text, SHORT_ANSWER_CHARS)
        turn.final_message = "\n\n".join(filter(None, (
            head, omitted_items_notice(omitted),
            message("MSG_LONG_ANSWER_NO_FILE", shown=len(head), total=len(text)))))
        return False
    turn.final_message = short
    turn.attachments = list(getattr(turn, "attachments", None) or []) + [{
        "kind": "file", "path": str(path), "basename": path.name, "mime": mime}]
    if sheet_source is not None:
        turn._sheet_source_step = sheet_source
    prune()
    return True
