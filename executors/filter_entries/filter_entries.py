#!/usr/bin/env python3
"""
filter_entries — executor di Metnos v1.1.

Filtra una lista generica di "entries" (dict) in base a criteri. Pensato
per essere chained dopo fs_list / fs_find / qualunque executor che produca
una lista di oggetti con campi prevedibili (es. {name, kind, size, mime}).

E' un executor PURO: nessun I/O, nessuna capability speciale richiesta.

Tipi di filtro supportati (cumulativi: AND fra criteri diversi, OR dentro
liste di valori):

  - kind             = "image"  oppure ["image","video"]   match esatto su entry.kind
  - type             = "file"  oppure ["file","dir"]       match esatto su entry.type
  - mime_prefix      = "image/"                            entry.mime.startswith(...)
  - name_glob        = "*.jpg" oppure "*.jpg,*.png"        glob case-insensitive su entry.name
  - name_regex       = "^IMG_.*\\.(jpe?g|png)$"             regex case-insensitive su entry.name
  - size_min         = 1024                                 byte min (incluso)
  - size_max         = 10485760                             byte max (incluso)
  - mtime_after      = "2026-01-01"                         ISO date/datetime
  - mtime_before     = "2026-12-31"                         ISO date/datetime
  - where_field      = "relevance"   nome di un campo qualunque della entry
  - where_in         = ["high","medium"]   keep se entry[where_field] e' in lista
  - where_not_in     = ["junk","low"]      keep se entry[where_field] NON e' in lista
  - where_value      = "high"           shortcut per where_in=["high"]

Contratto:
    stdin:  JSON con args (entries: list[dict], + criteri)
    stdout: JSON {ok, entries, metadata: {count_in, count_out, dropped}}
"""
import datetime as _dt
import fnmatch
import os
import re
import sys
import unicodedata
from collections import Counter
from math import inf
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, os.environ.get("METNOS_RUNTIME") or next(
    str(p / "runtime") for p in Path(__file__).resolve().parents
    if (p / "runtime" / "config.py").is_file()))
from messages import get as _msg  # noqa: E402
from record_dates import ObservedDates, instant as record_instant  # noqa: E402
from executor_helpers import run_stdio, date_text  # noqa: E402
from time_window_parser import observed_date_period  # noqa: E402
from tabular_records import merge_source_metadata  # noqa: E402
from field_synonyms import LABEL_FIELDS, field_group  # noqa: E402


def _ensure_list(v):
    if v is None:
        return []
    if isinstance(v, list):
        return [x for x in v if x is not None]
    return [v]


def _parse_compound_pattern(value):
    """str con virgole/pipe -> list[str]; lista -> lista; None -> []."""
    out: list[str] = []
    if value is None:
        return out
    if isinstance(value, list):
        for v in value:
            out.extend(_parse_compound_pattern(v))
        return out
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return out
        parts = re.split(r"[,|]", s) if any(sep in s for sep in (",", "|")) else [s]
        for p in parts:
            p = p.strip()
            if p:
                out.append(p)
    return out


def _as_number(value):
    """The number a value holds, or None: a bound compares numbers only."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip().replace(",", ".").replace("−", "-"))
    except ValueError:
        return None


def _fold_text(value):
    return unicodedata.normalize("NFC", value.casefold())


_PERSON_JOINERS = str.maketrans({"’": "'", "‐": "-", "‑": "-"})
_PERSON_BREAKS = re.compile(r"[/;|&\n\r()\[\]{}<–—>]")


def _person_words(value, *, preserve_case=False):
    text = (unicodedata.normalize("NFC", value) if preserve_case else _fold_text(value))
    text = text.translate(_PERSON_JOINERS)
    text = "".join(char if char.isalnum() or char in "'-"
                   or unicodedata.category(char).startswith("M") else " " for char in text)
    return [word for token in text.split() if (word := token.strip("'-"))]


def _person_phrases(value, width, *, preserve_case=False):
    if not isinstance(value, str):
        return
    for part in _PERSON_BREAKS.split(value):
        names = part.split(",")
        # A comma can separate the two parts of one complete name.
        if len(names) == 2:
            words = _person_words(part, preserve_case=preserve_case)
            if len(words) == width:
                yield words
        for name in names:
            words = _person_words(name, preserve_case=preserve_case)
            for start in range(len(words) - width + 1):
                yield words[start:start + width]


def _person_fields(entry):
    yield from (value for key, value in entry.items()
                if isinstance(key, str) and not key.startswith("_"))
    provenance = entry.get("_record_provenance")
    for row in (entry, *(provenance if isinstance(provenance, list) else ())):
        if isinstance(row, dict) and row.get("_record_extraction") == "copied":
            fields = row.get("_record_text_fields")
            if isinstance(fields, list):
                yield from fields


def _name_values(entry, field):
    return (entry.get(field),) if field else _person_fields(entry)


def _one_letter_edit(left, right):
    shorter, longer = sorted((left, right), key=len)
    extra = len(longer) - len(shorter)
    if len(shorter) < 4 or extra > 1 or shorter == longer:
        return False
    index = next((i for i, (a, b) in enumerate(zip(shorter, longer)) if a != b), len(shorter))
    if extra:
        return longer[index].isalpha() and shorter[index:] == longer[index + 1:]
    return (shorter[index].isalpha() and longer[index].isalpha()
            and shorter[index + 1:] == longer[index + 1:])


def _nearby_person(entries, expected, field):
    wanted = Counter(expected)
    unique = name = None
    count = 0
    for entry in entries:
        matched = False
        for value in _name_values(entry, field):
            for words in _person_phrases(value, len(expected), preserve_case=True):
                form = Counter(_fold_text(word) for word in words)
                missing = list((wanted - form).elements())
                added = list((form - wanted).elements())
                if len(missing) != 1 or len(added) != 1 or not _one_letter_edit(missing[0], added[0]):
                    continue
                if unique is not None and form != unique:
                    return None
                if unique is None:
                    unique, name = form, " ".join(words)
                matched = True
        count += matched
    return (name, count) if name else None


def _parse_iso_to_epoch(s):
    if not s:
        return None
    s = date_text(s)
    try:
        # date pure ('2026-01-01') o datetime ('2026-01-01T10:00:00')
        if "T" not in s and " " not in s:
            d = _dt.date.fromisoformat(s)
            return _dt.datetime(d.year, d.month, d.day, tzinfo=_dt.timezone.utc).timestamp()
        return _dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


_TIME_START_FIELDS = ("start", "started_at", "taken_at_iso", "mtime_iso",
                       "fired_at", "ts")
_TIME_END_FIELDS = ("end", "finished_at", "taken_at_iso", "mtime_iso",
                     "fired_at", "ts")


def _to_epoch(v):
    """Coerce ISO string / epoch number to float epoch. Return None se invalid."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = date_text(v).strip()
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            pass
        try:
            import datetime as _dt
            return _dt.datetime.fromisoformat(
                s.replace("Z", "+00:00")
            ).timestamp()
        except Exception:
            return None
    return None


def _entry_window(e, field_start: str | None = None,
                    field_end: str | None = None, observed_dates: ObservedDates | None = None):
    """Estrae (start_epoch, end_epoch) da una entry. Field-name esplicito
    o autodetect tra `_TIME_START_FIELDS`/`_TIME_END_FIELDS`. Se solo
    start (foto/file istantanei), end=start."""
    if not isinstance(e, dict):
        return None, None
    field_start = field_start or next((key for key in _TIME_START_FIELDS if e.get(key) is not None), None)
    field_end = field_end or next((key for key in _TIME_END_FIELDS if e.get(key) is not None), None)
    if observed_dates and field_start in observed_dates.fields:
        s_epoch = observed_dates.check(field_start, e)
    else:
        s_epoch = _to_epoch(e.get(field_start))
    if s_epoch is None:
        return None, None
    if observed_dates and field_end in observed_dates.fields and e.get(field_end) is not None:
        e_epoch = observed_dates.check(field_end, e)
        if e_epoch is None:
            return None, None
    else:
        e_epoch = _to_epoch(e.get(field_end))
    if e_epoch is None or e_epoch < s_epoch:
        e_epoch = s_epoch
    return s_epoch, e_epoch


def _extract_time_windows(entries: list, field_start: str | None = None,
                            field_end: str | None = None):
    """Per ogni entry estrae (start_epoch, end_epoch, label). Saltate
    quelle senza time info."""
    out = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        s, en = _entry_window(e, field_start, field_end)
        if s is None:
            continue
        label = (e.get("summary") or e.get("name")
                 or e.get("title") or e.get("id") or "?")
        out.append((s, en, str(label)[:80]))
    return out


def _invoke(args, *, check_name=True):
    entries = args.get("entries")
    if not isinstance(entries, list):
        return {
            "ok": False,
            "error_class": "invalid_input",
            "error_code": "entries_not_list",
            "error": _msg("ERR_ARG_NOT_LIST_OF", arg="entries", of="dicts"),
        }

    kinds = _ensure_list(args.get("kind"))
    types = _ensure_list(args.get("type"))
    mime_prefix = args.get("mime_prefix")
    name_globs = _parse_compound_pattern(args.get("name_glob"))
    name_regex_str = args.get("name_regex")
    name_regex = None
    if name_regex_str:
        try:
            name_regex = re.compile(name_regex_str, re.IGNORECASE)
        except re.error as e:
            return {
                "ok": False,
                "error_class": "invalid_input",
                "error_code": "invalid_name_regex",
                "error": _msg("ERR_ARG_INVALID", arg="name_regex", reason=str(e)),
            }
    size_min = args.get("size_min")
    size_max = args.get("size_max")
    mtime_after = _parse_iso_to_epoch(args.get("mtime_after"))
    mtime_before = _parse_iso_to_epoch(args.get("mtime_before"))

    # Filtro generico per campo arbitrario. where_field nomina la chiave da
    # consultare sulla entry; where_in/where_not_in/where_value sono i valori
    # ammessi/esclusi. Pensato per filtrare su campi arricchiti da executor
    # upstream (es. relevance prodotta da classify_entries).
    where_field = args.get("where_field")
    where_in = _ensure_list(args.get("where_in"))
    where_not_in = _ensure_list(args.get("where_not_in"))
    where_present = args.get("where_present")
    raw_where_value = args.get("where_value")
    # Backward-compatible interpretation of a common planner spelling.  The
    # manifest now exposes the typed ``where_present`` operator, but plans
    # produced by older/cached proposers may still use these two sentinels.
    _value_names_presence = False
    if where_present is None and isinstance(raw_where_value, str):
        _presence_alias = raw_where_value.strip().casefold().replace("-", "_")
        if _presence_alias in {"not_empty", "non_empty", "present"}:
            where_present, _value_names_presence = True, True
        elif _presence_alias in {"empty", "missing", "absent"}:
            where_present, _value_names_presence = False, True
    # A value is a criterion and is never dropped (seen live on 15/11/2026:
    # ``where_value`` given together with ``where_present=true`` was ignored
    # and every entry with a non-empty field passed).  A field that holds the
    # value is present, so the two are applied together; a value asked of a
    # field that must be absent can match nothing and is refused.
    if raw_where_value is not None and not _value_names_presence:
        if where_present is False:
            return {
                "ok": False,
                "error_class": "invalid_input",
                "error_code": "where_value_on_absent_field",
                "error": _msg("ERR_ARG_INVALID", arg="where_value",
                              reason="where_present=false"),
            }
        if not where_in:
            where_in = [raw_where_value]

    # Producer schemas often expose collections with plural names while a
    # natural-language plan names the singular field (email -> emails).  If
    # the requested key does not exist and exactly one direct singular/plural
    # counterpart does, resolve it deterministically.  No fuzzy matching.
    if where_field and entries and not any(
            isinstance(e, dict) and where_field in e for e in entries):
        _field_candidates = {
            candidate
            for e in entries if isinstance(e, dict)
            for candidate in e
            if not str(candidate).startswith("_") and (
                candidate == f"{where_field}s"
                or (str(where_field).endswith("s")
                    and candidate == str(where_field)[:-1])
            )
        }
        if not _field_candidates:
            # A documented variant of the same field (`field_synonyms`): the
            # person says «title», the records carry `summary`.  Only when
            # exactly one variant is there.
            _variants = set(field_group(str(where_field).casefold()))
            _field_candidates = {
                candidate
                for e in entries if isinstance(e, dict)
                for candidate in e
                if not str(candidate).startswith("_") and candidate in _variants
            }
        if len(_field_candidates) == 1:
            where_field = _field_candidates.pop()
    # Operatori di stringa su where_field arbitrario (15/5/2026):
    # bug live "trova appuntamenti HLT" → LLM passava where_in=["HLT*"]
    # pensando wildcard; where_in e' match esatto. Aggiunto starts_with,
    # contains, glob, regex per coprire i pattern naturali. Case-insensitive
    # di default (coerente con name_glob/name_regex).
    where_starts_with = args.get("where_starts_with")
    where_ends_with = args.get("where_ends_with")
    where_contains = args.get("where_contains")
    where_glob = args.get("where_glob")
    where_name = args.get("where_name")
    where_name_field = where_field
    where_name_words = sorted(_person_words(where_name)) if isinstance(where_name, str) else []
    if where_name is not None and not where_name_words:
        return {
            "ok": False,
            "error_class": "invalid_input",
            "error_code": "invalid_where_name",
            "error": _msg("ERR_ARG_MISSING", arg="where_name"),
        }
    where_direction = args.get("where_direction")
    where_sign = where_exact = None
    if where_direction is not None:
        if isinstance(where_direction, dict):
            if where_direction.keys() == {"sign"} and where_direction["sign"] in ("positive", "negative"):
                where_sign = where_direction["sign"]
            elif where_direction.keys() == {"value"} and isinstance(where_direction["value"], str):
                where_exact = _fold_text(where_direction["value"].strip())
        if where_sign is None and not where_exact:
            return {"ok": False, "error_class": "invalid_input", "error_code": "invalid_where_direction",
                    "error": _msg("ERR_ARG_INVALID", arg="where_direction",
                                  reason=str(where_direction)[:80])}
    where_regex_str = args.get("where_regex")
    where_regex_re = None
    if where_regex_str:
        try:
            where_regex_re = re.compile(where_regex_str, re.IGNORECASE)
        except re.error as e:
            return {
                "ok": False,
                "error_class": "invalid_input",
                "error_code": "invalid_where_regex",
                "error": _msg("ERR_ARG_INVALID", arg="where_regex", reason=str(e)),
            }
    # Calendar periods (Roberto, 8/10/2026): a date filter is always a list
    # of inclusive [from, to] ISO intervals; an entry is kept when its value
    # falls in, or overlaps, one of them.
    where_periods = None
    if args.get("where_periods") is not None:
        try:
            where_periods = [(_dt.date.fromisoformat(str(low)),
                              _dt.date.fromisoformat(str(high)))
                             for low, high in args["where_periods"]]
            if not where_periods or any(low > high for low, high in where_periods):
                raise ValueError("empty or reversed period")
        except (TypeError, ValueError) as e:
            return {
                "ok": False,
                "error_class": "invalid_input",
                "error_code": "invalid_where_periods",
                "error": _msg("ERR_ARG_INVALID", arg="where_periods", reason=str(e)),
            }
    period_unreadable = 0
    # Bounds on a field that holds numbers (15/11/2026): «bigger than», «at
    # least», «at most» were planned as an exact value, because the only
    # bounds were the ones of file size and time.  Inclusive, like those.
    where_min = where_max = None
    for _bound in ("where_min", "where_max"):
        if args.get(_bound) is None:
            continue
        _number = _as_number(args.get(_bound))
        if _number is None:
            return {
                "ok": False,
                "error_class": "invalid_input",
                "error_code": "invalid_where_bound",
                "error": _msg("ERR_ARG_INVALID", arg=_bound,
                              reason=str(args.get(_bound))[:80]),
            }
        if _bound == "where_min":
            where_min = _number
        else:
            where_max = _number
    _has_where_str_op = any(x is not None for x in (
        where_starts_with, where_ends_with, where_contains, where_glob,
        where_regex_str, where_min, where_max, where_direction)) or bool(where_field and where_name)
    # A test on a text with no field named is a test on the name of the
    # record, when the records carry exactly one field that names them.
    if not where_field and any(x is not None for x in (
            where_starts_with, where_ends_with, where_contains, where_glob,
            where_regex_str)):
        _labels = {field for e in entries if isinstance(e, dict)
                   for field in e if field in LABEL_FIELDS}
        if len(_labels) == 1:
            where_field = _labels.pop()
    if (where_in or where_not_in or _has_where_str_op or where_periods
            or where_present is not None) and not where_field:
        return {
            "ok": False,
            "error_class": "invalid_input",
            "error_code": "missing_where_field",
            "error": _msg("ERR_FILTER_WHERE_FIELD"),
        }
    # A field named without a test on it is a criterion lost on the way
    # (15/11/2026: an operator this tool does not have was dropped from the
    # plan, and every entry passed as if it had been selected).  Refused,
    # unless the call selects the entries in another way.
    _selects_otherwise = bool(
        kinds or types or mime_prefix or name_globs or name_regex
        or size_min is not None or size_max is not None
        or mtime_after is not None or mtime_before is not None
        or args.get("overlap_entries"))
    if (where_field and not _selects_otherwise
            and not (where_in or where_not_in or _has_where_str_op or where_periods
                     or where_present is not None)):
        return {
            "ok": False,
            "error_class": "invalid_input",
            "error_code": "where_field_without_test",
            "error": _msg("ERR_FILTER_WHERE_TEST", field=where_field),
        }

    # A field no entry has is a wrong name, not an empty result: selecting on
    # it would hand on zero entries as if none matched (offline plan of
    # 4/11/2026, «tipo» on a sheet whose columns are «Entrate»/«Uscite»).
    # Selecting where the field is absent stays a valid predicate.
    records = [e for e in entries if isinstance(e, dict)]
    if (where_field and records
            and (where_in or _has_where_str_op or where_periods or where_present is True)
            and not any(where_field in e for e in records)):
        supported = sorted({str(k) for e in records for k in e
                            if not str(k).startswith("_")})[:24]
        return {
            "ok": False,
            "error_class": "invalid_input",
            "error_code": "unknown_where_field",
            "error": _msg("ERR_UNKNOWN_FIELDS", unknown=where_field,
                          supported=", ".join(supported)),
            "entries": [],
        }

    observed_dates = ObservedDates(args)
    check_mtime = mtime_after is not None or mtime_before is not None
    date_field = args.get("record_date_field")
    check_where_date = where_field in observed_dates.fields and bool(
        where_periods or where_in or where_not_in or _has_where_str_op)

    def keep(e):
        nonlocal period_unreadable
        if not isinstance(e, dict):
            return False
        if kinds and e.get("kind") not in kinds:
            return False
        if types and e.get("type") not in types:
            return False
        if mime_prefix and not (e.get("mime") or "").startswith(mime_prefix):
            return False
        name = e.get("name") or ""
        if name_globs:
            nlower = name.lower()
            if not any(fnmatch.fnmatchcase(nlower, g.lower()) for g in name_globs):
                return False
        if name_regex and not name_regex.search(name):
            return False
        size = e.get("size")
        if size_min is not None and (size is None or size < size_min):
            return False
        if size_max is not None and (size is None or size > size_max):
            return False
        # I producer filesystem canonici non erano coerenti sul nome:
        # `list_dirs` espone mtime_epoch, `find_files` espone mtime. Il filtro
        # temporale deve consumare entrambi senza costringere il planner a una
        # trasformazione artificiale (turn live 67d22e8c). ISO resta ammesso
        # per producer esterni; valori non interpretabili vengono esclusi in
        # modo deterministico quando un bound è richiesto.
        if check_mtime:
            mtime_field = date_field or ("mtime_epoch" if e.get("mtime_epoch") is not None else "mtime")
            mt = e.get(mtime_field)
            if mtime_field in observed_dates.fields:
                mt = observed_dates.check(mtime_field, e)
            elif date_field:
                mt = record_instant(mt)
            elif mt is not None and not isinstance(mt, (int, float)):
                try:
                    mt = float(mt)
                except (TypeError, ValueError):
                    mt = _parse_iso_to_epoch(mt)
            if (mt is None or (mtime_after is not None and mt < mtime_after)
                    or (mtime_before is not None and mt > mtime_before)):
                return False
        if check_name and where_name is not None:
            if not any(sorted(phrase) == where_name_words for value in _name_values(e, where_name_field)
                       for phrase in _person_phrases(value, len(where_name_words))):
                return False
        if where_field is not None:
            v = e.get(where_field)
            if check_where_date:
                instant = observed_dates.check(where_field, e)
                if instant is None:
                    return False
            if where_exact is not None and (not isinstance(v, str) or _fold_text(v.strip()) != where_exact):
                return False
            if where_present is not None:
                is_present = v is not None and v != ""
                if isinstance(v, (list, tuple, set, dict)):
                    is_present = bool(v)
                if bool(where_present) != is_present:
                    return False
            # where_in / where_not_in: match esatto, MA tollera wildcard glob
            # quando un valore contiene '*' o '?' (15/5/2026 §7.3). Bug live:
            # LLM passa where_in=["HLT*"] pensando wildcard; il match esatto
            # falliva. Applichiamo fnmatch case-insensitive sul valore stringa.
            v_str = str(v) if v is not None else ""
            v_lower = v_str.lower()
            # Campo-LISTA (es. category_hints=['list','bulk'], tags, labels):
            # match per INTERSEZIONE — keep se UN elemento della lista matcha un
            # pattern. Generale §7.3 (non solo mail). Scalare: comportamento
            # invariato (match esatto / glob su str(v)).
            def _matches_any(patterns):
                if isinstance(v, list):
                    vl = [str(x).lower() for x in v if x is not None]
                    for pat in patterns:
                        p = str(pat).lower()
                        glob = ("*" in p or "?" in p)
                        for x in vl:
                            if fnmatch.fnmatchcase(x, p) if glob else x == p:
                                return True
                    return False
                for pat in patterns:
                    p = str(pat)
                    if "*" in p or "?" in p:
                        if fnmatch.fnmatchcase(v_lower, p.lower()):
                            return True
                    elif v == pat or v_str == p:
                        return True
                return False
            if where_in and not _matches_any(where_in):
                return False
            if where_not_in and _matches_any(where_not_in):
                return False
            # Operatori di stringa su where_field (15/5/2026).
            # Coerce a string lowercase per case-insensitive matching.
            v_str = str(v) if v is not None else ""
            v_lower = v_str.lower()
            if where_starts_with is not None:
                if not v_lower.startswith(str(where_starts_with).lower()):
                    return False
            if where_ends_with is not None:
                if not v_lower.endswith(str(where_ends_with).lower()):
                    return False
            if where_min is not None or where_max is not None or where_sign is not None:
                if where_sign is not None and type(v) is bool:
                    return False
                number = v if where_sign is not None and type(v) is int else _as_number(v)
                if (number is None
                        or (where_min is not None and number < where_min)
                        or (where_max is not None and number > where_max)
                        or (where_sign == "positive" and not 0 < number < inf)
                        or (where_sign == "negative" and not -inf < number < 0)):
                    return False
            if where_contains is not None:
                if str(where_contains).lower() not in v_lower:
                    return False
            if where_glob is not None:
                if not fnmatch.fnmatchcase(v_lower, str(where_glob).lower()):
                    return False
            if where_regex_re is not None and not where_regex_re.search(v_str):
                return False
            if where_periods is not None:
                if check_where_date:
                    day = _dt.datetime.fromtimestamp(instant, observed_dates.zone).date()
                    span = (day, day)
                else:
                    span = observed_date_period(v)
                if span is None:
                    period_unreadable += 1
                    return False
                if not any(span[0] <= high and low <= span[1]
                           for low, high in where_periods):
                    return False
        return True

    filtered = [e for e in entries if keep(e)]

    # Temporal overlap filter (15/5/2026 §7.3): AND fra `filtered` e
    # `overlap_entries` su finestra temporale di ogni entry. Pattern
    # general-purpose per pipeline "due liste filtrate, intersezione".
    # Esempio: read_events → filter HLT (lista A) + filter MNM (lista B)
    # → filter overlap A vs B → eventi A che si sovrappongono con B.
    #
    # Time window di una entry: (start, end). Field estratti in ordine:
    # 'start'/'end' (events), 'started_at'/'finished_at' (history task),
    # 'taken_at_iso' (foto: punto, end=start), 'mtime' (file: punto).
    # Parsing tollerante (ISO, epoch).
    overlap_entries = args.get("overlap_entries")
    overlap_field_start = args.get("overlap_field_start") or None
    overlap_field_end = args.get("overlap_field_end") or None
    n_temporal_dropped = 0
    if isinstance(overlap_entries, list) and overlap_entries:
        other_windows = _extract_time_windows(
            overlap_entries, overlap_field_start, overlap_field_end,
        )
        if other_windows:
            kept_temporal: list[dict] = []
            for e in filtered:
                e_start, e_end = _entry_window(
                    e, overlap_field_start, overlap_field_end, observed_dates,
                )
                if e_start is None:
                    continue  # no temporal info → exclude (deterministic)
                hits = []
                for o_start, o_end, o_label in other_windows:
                    if e_start <= o_end and o_start <= e_end:
                        hits.append(o_label)
                if hits:
                    e_copy = dict(e)
                    e_copy["_overlap_with"] = hits[:3]
                    kept_temporal.append(e_copy)
            n_temporal_dropped = len(filtered) - len(kept_temporal)
            filtered = kept_temporal

    result = {
        "ok": True,
        "entries": filtered,
        "metadata": {
            "count_in": len(entries),
            "count_out": len(filtered),
            "dropped": len(entries) - len(filtered),
            "criteria": {
                "kind": kinds or None,
                "type": types or None,
                "mime_prefix": mime_prefix,
                "name_glob": name_globs or None,
                "name_regex": name_regex_str,
                "size_min": size_min,
                "size_max": size_max,
                "mtime_after": args.get("mtime_after"),
                "mtime_before": args.get("mtime_before"),
                "where_field": where_field,
                "where_present": where_present,
                "where_in": where_in or None,
                "where_not_in": where_not_in or None,
                "where_starts_with": where_starts_with,
                "where_ends_with": where_ends_with,
                "where_min": where_min,
                "where_max": where_max,
                "where_contains": where_contains,
                "where_glob": where_glob,
                "where_regex": where_regex_str,
                "where_periods": args.get("where_periods"),
                "period_unreadable": period_unreadable,
                "overlap_dropped": n_temporal_dropped,
            },
        },
    }
    if where_name is not None or where_direction is not None:
        result["used"] = len(filtered)
    if exclusions := observed_dates.exclusions():
        result["date_exclusions"] = exclusions
    if period_unreadable:
        result.update(
            partial=True, truncated=True, truncated_what=_msg("MSG_OBJECT_ENTRIES"),
            used=len(filtered), available_total=len(entries),
            partial_reason=_msg("MSG_FILTER_PERIOD_UNREADABLE", n=period_unreadable,
                                field=where_field),
        )
    if check_name and where_name_words and not filtered:
        frozen = {**args, "request_instant": str(observed_dates.cutoff)}
        eligible = _invoke(frozen, check_name=False)["entries"]
        if suggestion := _nearby_person(eligible, where_name_words, where_name_field):
            from approval_request import approval_request

            name, count = suggestion
            note = _msg("MSG_FILTER_PERSON_NO_MATCH", name=name, count=count)
            prompt = _msg("MSG_FILTER_PERSON_TRY")
            resume_args = {key: value for key, value in frozen.items()
                           if not key.startswith("_") and key not in {"from_step", "overlap_step"}}
            resume_args["where_name"] = name
            question = approval_request(
                prompt=prompt,
                title=_msg("MSG_FILTER_PERSON_TITLE"),
                on_approve={"tool": "filter_entries", "args": resume_args},
            )
            question["needs_inputs"]["description"] = note
            result.update(question, final_message_hint=f"{note} {prompt}", unanswered_message=note)
    return result


def invoke(args):
    """Keep collection completeness and evidence scoped to the retained rows."""
    try:
        inherited = merge_source_metadata(args.get("source_metadata"))
    except ValueError:
        return {"ok": False, "error_class": "invalid_args", "entries": [],
                "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_INVALID", arg="source_metadata",
                              reason="invalid_source_metadata")}
    result = _invoke(args)
    if result.get("ok") is True and result["metadata"]["count_out"] < result["metadata"]["count_in"]:
        # Collection limits still affect the selection. Aggregate row counts
        # describe the input population and cannot describe a narrowed set.
        inherited = [item for item in inherited
                     if item.get("reason_code") not in {"record_enrichment", "identifier_merge"}]
    local = []
    if result.get("partial") is True:
        # The filter's own count domain remains independent of source counts.
        local.append({"producer": "filter_entries", "scope": uuid4().hex,
                      "partial": True, "truncated": result.get("truncated") is True,
                      "reason_code": "period_unreadable",
                      "used": result["metadata"]["count_out"],
                      "available_total": result["metadata"]["count_in"]})
    try:
        result["source_metadata"] = merge_source_metadata(inherited, local)
    except ValueError:
        return {"ok": False, "entries": [], "source_metadata": inherited,
                "error_class": "invalid_source_metadata", "error_code": "ERR_ARG_INVALID",
                "error": _msg("ERR_ARG_INVALID", arg="source_metadata",
                              reason="invalid_source_metadata")}
    # Filtering keeps the meaning of every source field, even with no rows.
    if result.get("ok") is True and isinstance(args.get("field_roles"), list):
        result["entry_field_roles"] = args["field_roles"]
    return result


def main():
    run_stdio(invoke)


if __name__ == "__main__":
    main()
