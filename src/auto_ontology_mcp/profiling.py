"""Column profiling from a bounded row sample.

Follows Auto Ontology's ``calculate_columns_profiling`` (Apache-2.0, NVIDIA):
sample up to N rows, record uniqueness and the most common values per column,
probe the full distinct set of small text enums, and infer date notations.

Columns tagged PII are never profiled, following Auto Ontology's PII value
withholding (87583ba9, 3eb8fa6b): their values stay out of the sample query, the
DISTINCT probes and the store, and when the tags cannot be read nothing is
sampled and every stored value profile is cleared.

:func:`pii_name_rule` follows the direct rules of Auto Ontology's
``pii_detection/rules.py``: a column whose whole name says it holds personal data
is tagged by the scan, from the name alone. Its table-dependent rules (``name``,
``address``, ``id`` on a person table) and its LLM step are not carried over.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from datetime import datetime
from typing import Any, Iterable

logger = logging.getLogger(__name__)

TOP_N = 5
LOW_CARDINALITY_MAX = 25
MAX_SAMPLE_LEN = 40
_EXCLUDED_SAMPLE_TYPES = ("uuid", "blob", "bytea", "binary", "image")
_TEXT_TYPES = ("char", "text", "string", "clob", "enum", "varchar")
_NUMERIC_TYPES = ("int", "real", "float", "double", "numeric", "decimal", "number", "money")
_DATE_TYPES = ("date", "time")

# (strptime pattern, notation shown to the model) in descending specificity.
_DATE_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("%Y-%m-%d %H:%M:%S.%f", "YYYY-MM-DD HH:MM:SS.f"),
    ("%Y-%m-%dT%H:%M:%S.%f", "YYYY-MM-DDTHH:MM:SS.f"),
    ("%Y-%m-%d %H:%M:%S", "YYYY-MM-DD HH:MM:SS"),
    ("%Y-%m-%dT%H:%M:%S", "YYYY-MM-DDTHH:MM:SS"),
    ("%Y-%m-%d %H:%M", "YYYY-MM-DD HH:MM"),
    ("%Y-%m-%d", "YYYY-MM-DD"),
    ("%Y/%m/%d", "YYYY/MM/DD"),
    ("%d/%m/%Y", "DD/MM/YYYY"),
    ("%m/%d/%Y", "MM/DD/YYYY"),
    ("%d-%m-%Y", "DD-MM-YYYY"),
    ("%m-%d-%Y", "MM-DD-YYYY"),
    ("%d.%m.%Y", "DD.MM.YYYY"),
    ("%Y%m%d", "YYYYMMDD"),
    ("%H:%M:%S", "HH:MM:SS"),
)
_INDISTINGUISHABLE = (
    frozenset({"DD/MM/YYYY", "MM/DD/YYYY"}),
    frozenset({"DD-MM-YYYY", "MM-DD-YYYY"}),
)
_PATTERN_OF = {label: pattern for pattern, label in _DATE_CANDIDATES}
# A day or month written before the year (07/05/2023, 5.7.2023): text order is not date order.
_YEAR_LAST = re.compile(r"\s*\d{1,2}[/.-]\d{1,2}[/.-]\d{4}")


# Every catalog_column field profiling derives from a column's values, as it is stored when the
# values are withheld (a PII column, or a table whose PII tags could not be read).
EMPTY_PROFILE: dict[str, Any] = {
    "sample_values": None,
    "list_separator": None,
    "is_unique": None,
    "null_fraction": None,
    "distinct_in_sample": None,
    "min_value": None,
    "max_value": None,
    "format": None,
    "value_set_complete": False,
    "needs_distinct_probe": False,
    "holds_no_value": None,
}


# Role or channel words that may lead a field name (customer_email, home phone).
_PII_PREFIXES = (
    "preferred|personal|primary|secondary|alternate|business|billing|shipping|mailing|customer|"
    "employee|contact|patient|member|person|client|user|household|home|work|postal"
)
# (category, names with separators removed). The whole column name has to match: a part of it
# would also tag email_verified, phone_type or email_address_hash.
_PII_NAME_RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (category, re.compile(f"(?:{_PII_PREFIXES})*(?:{names})"))
    for category, names in (
        ("government_id", "ssn|socialsecurity(?:number)?|passport(?:number)?|drivers?license|taxpayerid|taxid|nationalid"),
        ("email_address", "email(?:address)?"),
        ("phone_number", "phone(?:number)?|telephone|mobile(?:phone|number)?|cellphone|fax(?:number)?"),
        ("date_of_birth", "dateofbirth|birthdate|dob"),
        ("payment_card", "creditcard(?:number)?|debitcard(?:number)?|cardnumber"),
        ("banking", "bankaccount(?:number)?|iban|swiftcode"),
        ("credential", "password|passcode|pincode"),
        ("biometric", "fingerprint|biometric|retinascan|faceprint"),
        ("online_identifier", "ipaddress|macaddress"),
    )
)


def pii_name_rule(column: str) -> str | None:
    """The category of personal data a column's name states, or None."""
    name = re.sub(r"[^a-z0-9]+", "", column.lower())
    return next((category for category, rule in _PII_NAME_RULES if rule.fullmatch(name)), None)


def pii_column_names(columns: Iterable[dict[str, Any]]) -> set[str]:
    """Names of the catalog *columns* tagged PII, which are never sampled.

    Raises LookupError when a column carries no readable tag: guessing that it is not PII
    would move exactly the values the tag guards.
    """
    names: set[str] = set()
    for col in columns:
        tag = col.get("pii")
        if tag is None:
            raise LookupError(f"the PII tag of column {col.get('name')!r} is unreadable")
        if tag:
            names.add(col["name"])
    return names


def is_text_type(data_type: str | None) -> bool:
    t = (data_type or "").lower()
    return any(k in t for k in _TEXT_TYPES) or t == ""


def is_numeric_type(data_type: str | None) -> bool:
    t = (data_type or "").lower()
    return any(k in t for k in _NUMERIC_TYPES)


def is_date_type(data_type: str | None) -> bool:
    t = (data_type or "").lower()
    return any(k in t for k in _DATE_TYPES)


# Large-object types: a sample SELECT reads each value in full and none is ever shown as a sample, so
# they stay out of it (idea from NVIDIA Auto Ontology's unsampled_column_types, 70706112).
LARGE_OBJECT_TYPES = frozenset({
    "BLOB", "MEDIUMBLOB", "LONGBLOB", "CLOB", "NCLOB", "DBCLOB", "BFILE", "LONG", "LONG RAW", "BYTEA", "IMAGE",
})


def is_large_object(data_type: str | None) -> bool:
    """Whether a column declared *data_type* holds large objects (``LONG RAW``, ``BLOB(1M)``, ``VARBINARY(MAX)``)."""
    t = " ".join((data_type or "").upper().split())
    return t.split("(", 1)[0].strip() in LARGE_OBJECT_TYPES or t.replace(" ", "") == "VARBINARY(MAX)"


def is_binary(value: Any) -> bool:
    """Bytes, or text holding a NUL (a DuckDB GEOMETRY reads as its WKB): no use as a sample value.

    A driver's bytes reach the profile as "<21 bytes>", which a model would copy into a filter.
    Idea from NVIDIA Auto Ontology (8d7c0769, ``utils/sample_values.py``)."""
    return isinstance(value, (bytes, bytearray, memoryview)) or (isinstance(value, str) and "\x00" in value)


def _sample_key(value: Any) -> str:
    return repr(value)


def _parses_all(pattern: str, values: list[str]) -> bool:
    for v in values:
        try:
            parsed = datetime.strptime(v, pattern)
        except ValueError:
            return False
        if "%Y" in pattern and not (1900 <= parsed.year <= 2099):
            return False
    return True


def infer_date_format(values: Iterable[Any]) -> str | None:
    """Notation shared by every sampled value, or None when there is none or it is ambiguous."""
    strings = []
    for v in values:
        if v is None:
            continue
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return None
        s = str(v).strip()
        if not s or len(s) > 40:
            return None
        strings.append(s)
        if len(strings) >= 200:
            break
    if len(strings) < 3:
        return None
    matches = [label for pattern, label in _DATE_CANDIDATES if _parses_all(pattern, strings)]
    if not matches:
        return None
    first = matches[0]
    for pair in _INDISTINGUISHABLE:
        if first in pair and len(pair & set(matches)) == 2:
            return None
    # Pure digit strings that only match YYYYMMDD are often ids, not dates.
    if first == "YYYYMMDD" and not all(len(s) == 8 for s in strings):
        return None
    return first


def _date_range(values: list[str], notation: str | None) -> tuple[str | None, str | None]:
    """The earliest and the latest of *values* as they are stored, or (None, None).

    The notation comes from the first values only, so a later one may not parse with it. Text
    order then still serves notations that lead with the year; for the others no range is
    better than a wrong one.
    """
    distinct = list(dict.fromkeys(values))
    if notation:
        pattern = _PATTERN_OF[notation]
        try:
            by_date = {v: datetime.strptime(v.strip(), pattern) for v in distinct}
        except ValueError:
            pass
        else:
            return min(distinct, key=by_date.__getitem__), max(distinct, key=by_date.__getitem__)
    if any(_YEAR_LAST.match(v) for v in distinct):
        return None, None
    return min(distinct), max(distinct)


_LIST_SEPARATORS = (",", ";", "|")


def infer_list_separator(values: list[Any]) -> str | None:
    """The separator of a text column that stores lists ('SLE, SjS'), or None.

    A column counts as a list column when at least two distinct values contain the
    separator and most of the items those values split into also occur on their own
    ('SLE' and 'SjS' are values too). Free text that happens to contain commas
    (addresses, names) fails the second test, because its pieces never stand alone.
    """
    strings = {v.strip() for v in values if isinstance(v, str) and v.strip()}
    if len(strings) < 3:
        return None
    standalone = {s.casefold() for s in strings}
    for sep in _LIST_SEPARATORS:
        multi = [s for s in strings if sep in s]
        if len(multi) < 2:
            continue
        items = [i.strip().casefold() for s in multi for i in s.split(sep) if i.strip()]
        if items and sum(1 for i in items if i in standalone) / len(items) >= 0.6:
            return sep
    return None


def _json_ready(value: Any) -> Any:
    from .datasources import json_value

    return json_value(value)


def sample_key_candidates(
    stats: dict[str, dict[str, Any]], selected: list[str], sample_size: int
) -> list[str]:
    """Columns with one distinct, non-null value per sampled row."""
    return [
        name for name in selected
        if stats.get(name, {}).get("is_unique")
        and stats[name]["distinct_in_sample"] == sample_size
    ]


def profile_rows(
    columns: list[dict[str, Any]],
    column_names: list[str],
    rows: list[list[Any]],
    pii_columns: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Profile each column of a row sample.

    Returns ``{column: {sample_values, is_unique, null_fraction,
    distinct_in_sample, min_value, max_value, format, needs_distinct_probe}}``.
    A column in *pii_columns* gets :data:`EMPTY_PROFILE` whatever the sample holds.
    """
    pii_columns = pii_columns or set()
    type_by_name = {c["name"]: c.get("data_type") for c in columns}
    total = len(rows)
    out: dict[str, dict[str, Any]] = {}
    for idx, name in enumerate(column_names):
        if name in pii_columns:
            out[name] = dict(EMPTY_PROFILE)
            continue
        raw = [row[idx] for row in rows if row[idx] is not None]
        values = [_json_ready(v) for v in raw]
        keys = [_sample_key(v) for v in values]
        counter = Counter(keys)
        first_by_key: dict[str, Any] = {}
        for k, v in zip(keys, values):
            first_by_key.setdefault(k, v)
        binary = {k for k, v in zip(keys, raw) if is_binary(v)}
        if binary:
            logger.info("Left %d binary value(s) of column %s out of its samples", len(binary), name)
        declared = type_by_name.get(name)
        is_unique = bool(keys) and len(counter) == len(keys)
        top = [first_by_key[k] for k, _ in counter.most_common() if k not in binary][:TOP_N]

        lowered = (declared or "").lower()
        keep_samples = not any(k in lowered for k in _EXCLUDED_SAMPLE_TYPES)
        samples = [
            v
            for v in top
            if keep_samples and not isinstance(v, (dict, list)) and not (isinstance(v, str) and len(v) > MAX_SAMPLE_LEN)
        ]

        fmt = infer_date_format(values) if is_date_type(declared) or is_text_type(declared) else None
        minimum = maximum = None
        comparable = [v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if comparable and (is_numeric_type(declared) or len(comparable) == len(values)):
            minimum, maximum = min(comparable), max(comparable)
        elif is_date_type(declared) or (fmt and all(isinstance(v, str) for v in values)):
            strings = [v for v in values if isinstance(v, str)]
            if strings:
                minimum, maximum = _date_range(strings, fmt)

        list_sep = infer_list_separator(values) if is_text_type(declared) and fmt is None else None
        if list_sep:
            # Show a list-shaped value among the samples so the model sees the shape.
            example = next((first_by_key[k] for k, _ in counter.most_common() if list_sep in str(first_by_key[k])), None)
            if example is not None and example not in samples and len(str(example)) <= MAX_SAMPLE_LEN:
                samples = samples[: TOP_N - 1] + [example]

        out[name] = {
            "sample_values": samples,
            "list_separator": list_sep,
            "is_unique": is_unique,
            "null_fraction": round((total - len(values)) / total, 4) if total else None,
            "distinct_in_sample": len(counter),
            "min_value": None if minimum is None else str(minimum),
            "max_value": None if maximum is None else str(maximum),
            "format": fmt,
            # False once a value was seen; a column NULL in every sampled row stays unproven (None)
            # until a count over the whole table says it holds no value (Scanner).
            "holds_no_value": False if values else None,
            # Small text enums get a DISTINCT probe so rare values (e.g. a
            # 'Cancelled' status hidden behind a dominant one) are not missed.
            "needs_distinct_probe": (
                not is_unique
                and is_text_type(declared)
                and fmt is None
                and 0 < len(counter) <= LOW_CARDINALITY_MAX
                and not binary
            ),
        }
    return out
