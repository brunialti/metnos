# SPDX-License-Identifier: MIT
"""The date of a record: one rule for every object (15/11/2026).

A record's date is when it was last changed; when nothing says that, when it
was made; when nothing says either, the date it carries. The names a producer
may use for each of the three are the documented variants of `field_synonyms`,
so a file, a message, an event, a contact and a sheet row are read alike and
no domain is named here.

A field counts only where its value reads as an instant: `created: true` is a
flag, an elapsed time is not a date. Values are compared as instants whatever
their form (epoch number, ISO text with or without a zone, a mail-style date,
a written date), never as text.
"""
from __future__ import annotations

from datetime import date, datetime, time
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import config
from field_synonyms import field_group
from observed_dates import normalize_observed_date

# Reading order of a record's date: last change, making, the date it carries.
DATE_ROLES = (
    ("modified", field_group("modified_at")),
    ("created", field_group("created_at")),
    ("dated", tuple(name for name in field_group("date")
                    if name not in field_group("modified_at")
                    and name not in field_group("created_at"))),
)
DATE_FIELDS = tuple(dict.fromkeys(
    name for _role, names in DATE_ROLES for name in names))

# Seconds since the epoch between 1973 and 5138; the coarser units a producer
# may expose (milli, micro, nano) are told apart by magnitude.
_EPOCH_UNITS = ((1e8, 1e11, 1.0), (1e11, 1e14, 1e3), (1e14, 1e17, 1e6),
                (1e17, 1e20, 1e9))


def specific_date_fields(key_text: str) -> tuple[str, ...]:
    """Names for the requested date role, if the request specifies one."""
    name = key_text.strip().casefold().replace(" ", "_")
    return next((group for role, group in DATE_ROLES if role != "dated" and name in group), ())


def date_role(field: str) -> str | None:
    name = field.strip().casefold().replace(" ", "_")
    return next((role for role, fields in DATE_ROLES if name in fields), None)


def _epoch(number: float) -> float | None:
    for low, high, unit in _EPOCH_UNITS:
        if low <= number < high:
            return number / unit
    return None


def _observed_zone():
    try:
        return ZoneInfo(config.DEFAULT_TIMEZONE)
    except ZoneInfoNotFoundError:
        # A device may only have its system clock, without an IANA database.
        return None


def instant(value) -> float | None:
    """Seconds since the epoch for a value that is a date, else None.

    A day is its first instant and a month its first day, on the instance's
    clock; an instant that names no zone is read on the same clock. A bare
    number is a date only by its magnitude; a boolean never is.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return _epoch(float(value))
        except OverflowError:
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    from executor_helpers import date_text

    text = str(date_text(value)).strip()
    try:
        return _epoch(float(text))
    except ValueError:
        pass
    if not any(ch.isdigit() for ch in text):
        return None
    # Named months come from the server catalog. The device bundle also
    # reads canonical, numeric and mail-style dates with the shared parser.
    try:
        from time_window_parser import observed_month_names
    except ModuleNotFoundError as error:
        if error.name != "time_window_parser":
            raise
        month_names = {}
    else:
        month_names = observed_month_names()
    canonical = normalize_observed_date(text, month_names=month_names)
    if not isinstance(canonical, str):
        return None
    canonical = canonical.strip()
    try:
        if len(canonical) == 7 and canonical[4] == "-":
            canonical += "-01"
        if "T" in canonical or " " in canonical:
            moment = datetime.fromisoformat(canonical)
        else:
            moment = datetime.combine(date.fromisoformat(canonical), time())
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_observed_zone())
    try:
        return moment.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def chat_date(day: date) -> str:
    return f"{day.day:02d}/{day.month:02d}/{day.year:04d}"


def with_request_instant(schema: dict | None, args: dict, request_instant: float) -> dict:
    """Freeze the request time as ordinary data, including for durable reads."""
    for name, spec in ((schema or {}).get("properties") or {}).items():
        if (isinstance(spec, dict) and spec.get("pipeline_role") == "normalized_literal"
                and spec.get("semantic_type") == "request_instant"):
            return {**args, name: str(request_instant)}
    return args


_OBSERVED_DATE_ROLE = "observed_date"
_EPOCH_SECONDS_ROLE = "epoch_seconds"


def observed_field(name: str, *, epoch_seconds: bool = False) -> dict:
    roles = [_OBSERVED_DATE_ROLE]
    if epoch_seconds:
        roles.append(_EPOCH_SECONDS_ROLE)
    return {"field": name, "roles": roles}


class ObservedDates:
    """Use a producer's field types to compare recorded facts to request time."""

    def __init__(self, args):
        self.fields = {}
        for item in args.get("field_roles") or []:
            if not isinstance(item, dict):
                continue
            field, roles = item.get("field"), item.get("roles")
            if isinstance(field, str) and isinstance(roles, list) and _OBSERVED_DATE_ROLE in roles:
                self.fields[field] = _EPOCH_SECONDS_ROLE in roles
        self.zone = _observed_zone()
        cutoff = args.get("request_instant")
        self.cutoff = datetime.now(self.zone).timestamp() if cutoff is None else float(cutoff)
        self.future_count = 0
        self.future_example = None
        self.unreadable_count = 0
        self.unreadable_example = ""

    def check(self, field: str, row: dict) -> float | None:
        if field not in row:
            return None
        value = row[field]
        try:
            seconds = (float(value) if self.fields[field] and not isinstance(value, bool)
                       else instant(value))
            moment = datetime.fromtimestamp(seconds, self.zone) if seconds is not None else None
        except (OverflowError, OSError, TypeError, ValueError):
            moment = None
        if moment is None:
            self.unreadable_count += 1
            if not self.unreadable_example and (
                    isinstance(value, (str, float)) or
                    isinstance(value, int) and value.bit_length() <= 116):
                text = str(value).strip()
                if re.fullmatch(r"[0-9TtZz+.,:/ -]{1,35}", text):
                    self.unreadable_example = text
            return None
        if seconds > self.cutoff:
            self.future_count += 1
            if self.future_example is None or seconds < self.future_example:
                self.future_example = seconds
            return None
        return seconds

    def exclusions(self) -> dict:
        count = self.future_count + self.unreadable_count
        if not count:
            return {}
        example = ""
        if self.future_example is not None:
            moment = datetime.fromtimestamp(self.future_example, self.zone)
            example = chat_date(moment) + moment.strftime(" %H:%M:%S")
        return {"count": count, "future": self.future_count,
                "future_example": example, "unreadable_example": self.unreadable_example}


def merge_date_exclusions(reports) -> dict:
    count = future = 0
    future_example = unreadable_example = ""
    for report in reports:
        if not isinstance(report, dict):
            continue
        total, later = report.get("count"), report.get("future")
        if type(total) is not int or type(later) is not int or total <= 0 or not 0 <= later <= total:
            continue
        count += total
        future += later
        example = report.get("future_example")
        if not future_example and isinstance(example, str):
            future_example = example
        example = report.get("unreadable_example")
        if not unreadable_example and isinstance(example, str):
            unreadable_example = example
    if not count:
        return {}
    return {"count": count, "future": future,
            "future_example": future_example, "unreadable_example": unreadable_example}


def date_exclusion_notice(results) -> str:
    from messages import get

    merged = merge_date_exclusions(result.get("date_exclusions") for result in results
                                   if isinstance(result, dict))
    if not merged:
        return ""
    count, future = merged["count"], merged["future"]
    code = ("MSG_OBSERVED_DATES_UNREADABLE" if not future else
            "MSG_OBSERVED_DATES_FUTURE" if future == count else "MSG_OBSERVED_DATES_EXCLUDED")
    example = (merged["future_example"] or merged["unreadable_example"]
               or get("MSG_OBSERVED_DATES_INVALID_EXAMPLE"))
    return get(code, count=count, example=example)


# Records looked at to tell what a field holds; the comparison reads them all.
_SAMPLE = 200


def _field_names(entries) -> list[str]:
    names: dict[str, None] = {}
    for entry in entries[:_SAMPLE]:
        if isinstance(entry, dict):
            for key in entry:
                if isinstance(key, str) and not key.startswith("_"):
                    names.setdefault(key)
    return list(names)


def _is_number(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return True


def holds_dates(entries, field: str) -> bool:
    """These records hold dates in this field: at least one value reads as a
    date and none reads as anything else. In a field no producer documents as
    a date, a number is a quantity: only written dates count there."""
    documented = field in DATE_FIELDS
    seen = False
    for entry in (entries or [])[:_SAMPLE]:
        if not isinstance(entry, dict):
            continue
        value = entry.get(field)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        if not documented and (not isinstance(value, str) or _is_number(value)):
            return False
        if instant(value) is None:
            return False
        seen = True
    return seen


def date_fields(entries, declared=()) -> list[tuple[str, str]]:
    """Every field of these records that holds dates, as (field, role), in
    the reading order of the rule; fields no producer documents come last,
    with the role "dated"."""
    entries = entries if isinstance(entries, list) else []
    names = _field_names(entries)
    found = [(field, role) for role, group in DATE_ROLES for field in group
             if field in names and (field in declared or holds_dates(entries, field))]
    found += [(field, "dated") for field in names
              if field not in DATE_FIELDS and (field in declared or holds_dates(entries, field))]
    return found


def date_field(entries, declared=()) -> str | None:
    """The field that holds the date of these records, by the rule. None when
    they carry no date, or only date columns no producer documents and more
    than one: which of them is meant is the person's to say."""
    found = date_fields(entries, declared)
    documented = [field for field, _role in found if field in DATE_FIELDS]
    if documented:
        return documented[0]
    return found[0][0] if len(found) == 1 else None
