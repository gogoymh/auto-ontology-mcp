"""The personal knowledge store: the one place the server writes.

The host model reads documents, images and conversations; this module stores
what it extracts using Auto Ontology's building blocks:

- entities: a Term backed by a table whose rows are instances (receipts,
  books, people), with typed columns and references to other entities, which
  become declared foreign keys and therefore relationships;
- concepts: a Term without a table, with a definition and a markdown body
  (a wiki page), linked to other Terms by typed relations (is_a, part_of, ...);
- sources: where each record, concept and relation came from.

Everything is written to ``knowledge.sqlite`` through parameterized statements
built here. ``run_sql`` stays read-only, and connected datasources are never
written to.
"""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator

from . import vault
from .errors import KnowledgeError
from .rust_regex import compile_pattern
from .naming import (
    clean_label,
    find_term,
    has_arabic,
    normalize_arabic,
    normalize_arabic_stem,
    strip_arabic_diacritics,
    term_key,
    to_label,
)
from .store import connect, gated, new_id, now
from .textindex import INDEX_TABLES, TextIndex

logger = logging.getLogger(__name__)

if TYPE_CHECKING:  # pragma: no cover
    from .service import OntologyService

KNOWLEDGE_DS = "knowledge"
SOURCES_TABLE = "sources"
CONFLICTS_TABLE = "conflicts"
MAX_RECORDS = 500
FACT_STATUSES = ("unverified", "disputed", "authorized", "superseded", "retracted")
# Statuses of facts that stay in their table but are no longer true: an old version and a withdrawn one.
RETIRED_STATUSES = ("superseded", "retracted")
# Most figures or quotes of one answer held against retired facts in one call.
_MAX_MATCH_VALUES = 200
# The one place that knows which columns hold a fact's status and history, by status column:
# entity tables use the underscore names, term_relations and passages the plain ones.
_HISTORY_COLUMNS: dict[str, dict[str, str]] = {
    "_status": {
        "valid_from": "_valid_from", "valid_until": "_valid_until", "superseded_by": "_superseded_by",
        "retracted_reason": "_retracted_reason", "value_history": "_value_history",
    },
    "status": {
        "valid_from": "valid_from", "valid_until": "valid_until", "superseded_by": "superseded_by",
        "retracted_reason": "retracted_reason", "value_history": "value_history",
    },
}


@dataclass(frozen=True)
class FactHistory:
    """How many retired rows a knowledge fact table keeps, and the columns that tell them apart.

    A column is None when the table does not have it (passages have no valid time)."""

    table: str
    status: str
    valid_from: str | None
    valid_until: str | None
    superseded_by: str | None
    history: tuple[str, ...]
    superseded: int
    retracted: int

    @property
    def retired(self) -> int:
        return self.superseded + self.retracted

    @property
    def filters(self) -> frozenset[str]:
        """Columns whose use in a query shows it chose which version of a fact to read."""
        return frozenset(c.casefold() for c in (self.status, self.valid_until, *self.history) if c)
AUTHORITY_RANKS: dict[str, float] = {
    "official": 5.0,
    "authoritative": 5.0,
    "primary": 4.0,
    "verified": 4.0,
    "high": 4.0,
    "secondary": 3.0,
    "internal": 3.0,
    "medium": 3.0,
    "tertiary": 2.0,
    "low": 2.0,
    "unverified": 1.0,
    "rumor": 0.0,
}
ENTITY_EXTRA_SYSTEM_COLUMNS: tuple[tuple[str, str], ...] = (
    ("_status", "TEXT NOT NULL DEFAULT 'unverified'"),
    ("_authorized_by", "TEXT"),
    ("_authorized_at", "TEXT"),
    ("_recorded_at", "TEXT"),
    ("_superseded_at", "TEXT"),
    ("_valid_from", "TEXT"),
    ("_valid_until", "TEXT"),
    ("_superseded_by", "INTEGER"),
    ("_retracted_reason", "TEXT"),
    ("_value_history", "TEXT"),
)
SYSTEM_COLUMNS = (
    "id",
    "_source_id",
    "_source_locator",
    "_evidence",
    "_note",
    "_status",
    "_authorized_by",
    "_authorized_at",
    "_recorded_at",
    "_superseded_at",
    "_valid_from",
    "_valid_until",
    "_superseded_by",
    "_retracted_reason",
    "_value_history",
    "_created_at",
    "_updated_at",
)
RECORD_META_KEYS = {
    "id",
    "_locator",
    "_evidence",
    "_note",
    "_source",
    "_status",
    "_authorized_by",
    "_authorized_at",
    "_recorded_at",
    "_superseded_at",
    "_valid_from",
    "_valid_until",
    "_superseded_by",
    "_retracted_reason",
    "_value_history",
}
TYPES = {"text": "TEXT", "integer": "INTEGER", "number": "REAL", "date": "TEXT", "datetime": "TEXT", "boolean": "INTEGER"}
SUGGESTED_RELATIONS = (
    "is_a", "part_of", "has_part", "instance_of", "related_to", "depends_on", "causes", "used_for",
    "contrasts_with", "same_as", "example_of", "authored_by", "located_in",
)
_IDENT = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_RELATION = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_LABEL_COLUMNS = ("name", "title", "label", "full_name", "display_name")
_ARABIC_LABEL_STEMS = frozenset({"اسم", "عنوان", "تسمية", "اسم كامل", "الاسم الكامل"})
_TRUE = {"true", "yes", "y", "1", "t", "on", "예", "네", "참", "نعم", "صحيح", "صح", "اجل", "موافق", "فعال", "بلي"}
_FALSE = {"false", "no", "n", "0", "f", "off", "아니오", "아니요", "거짓", "لا", "خطا", "كلا", "غلط", "غير فعال", "باطل"}
_EASTERN_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫٬", "01234567890123456789.,")
_AR_TRANSLIT_MAP = {
    "ا": "a", "أ": "a", "إ": "i", "آ": "aa", "ٱ": "a", "ب": "b", "پ": "p", "ت": "t",
    "ث": "th", "ٹ": "t", "ج": "j", "چ": "ch", "ح": "h", "خ": "kh", "د": "d", "ذ": "dh",
    "ڈ": "d", "ر": "r", "ز": "z", "ژ": "zh", "ڑ": "r", "س": "s", "ش": "sh", "ص": "s",
    "ض": "d", "ط": "t", "ظ": "z", "ع": "a", "غ": "gh", "ف": "f", "ڤ": "v", "ق": "q",
    "ڨ": "g", "ك": "k", "ک": "k", "ڪ": "k", "گ": "g", "ڭ": "ng", "ل": "l", "م": "m",
    "ن": "n", "ں": "n", "ه": "h", "ھ": "h", "ۀ": "h", "ة": "h", "و": "w", "ؤ": "w",
    "ي": "y", "ى": "a", "ی": "y", "ے": "e", "ئ": "y", "ء": "a", "ٻ": "b",
}


def normalize_digits(text: str) -> str:
    return (text or "").translate(_EASTERN_ARABIC_DIGITS)


def transliterate_arabic_ident(name: str) -> str:
    """Convert an Arabic/Persian/Urdu label into a snake_case ASCII SQLite identifier.

    Returns '' if any alphabetic character is outside ASCII and ``_AR_TRANSLIT_MAP`` so
    mixed or unsupported scripts never drop letters silently.
    """
    raw = normalize_digits(strip_arabic_diacritics(name or ""))
    out: list[str] = []
    for ch in raw:
        if ch in _AR_TRANSLIT_MAP:
            out.append(_AR_TRANSLIT_MAP[ch])
        elif ch.isascii() and ch.isalnum():
            out.append(ch.lower())
        elif not ch.isalpha():
            out.append("_")
        else:
            return ""
    ident = re.sub(r"_+", "_", "".join(out)).strip("_")
    if ident and ident[0].isdigit():
        ident = f"t_{ident}"
    return ident[:63]


def _disambiguate_ident(base: str, taken: set[str], *, ref_suffix: bool = False) -> str:
    if ref_suffix:
        stem = base[:-3] if base.endswith("_id") else base
        cand = f"{stem}_id"
        n = 2
        while cand in taken:
            suf = f"_{n}_id"
            cand = f"{stem[: 63 - len(suf)].rstrip('_')}{suf}"
            n += 1
        return cand
    cand = base
    n = 2
    while cand in taken:
        suf = f"_{n}"
        cand = f"{base[: 63 - len(suf)].rstrip('_')}{suf}"
        n += 1
    return cand


def _column_lookup(columns: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    cols = {c["name"]: c for c in columns}
    aliases: dict[str, str] = {}
    for c in columns:
        cname = c["name"]
        if c["type"] == "ref" and cname.endswith("_id"):
            aliases.setdefault(cname[:-3], cname)
        disp = c.get("display_name")
        if disp:
            for form in (disp, clean_label(disp), disp.casefold(), normalize_arabic(disp).casefold()):
                if form and form not in cols:
                    aliases.setdefault(form, cname)
    return cols, aliases


def _resolve_col_key(key: str, cols: dict[str, dict[str, Any]], aliases: dict[str, str]) -> str | None:
    if key in cols:
        return key
    stripped = key.strip()
    for candidate in (stripped, stripped.casefold(), normalize_arabic(stripped).casefold()):
        if candidate in cols:
            return candidate
        if candidate in aliases:
            return aliases[candidate]
    return None

SOURCES_DDL = f"""
CREATE TABLE IF NOT EXISTS {SOURCES_TABLE} (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    kind TEXT,
    uri TEXT,
    author TEXT,
    published_on TEXT,
    captured_at TEXT NOT NULL,
    summary TEXT,
    content TEXT,
    original TEXT,
    tags TEXT,
    authority TEXT,
    claimed_authority TEXT,
    verified_authority TEXT,
    authority_verified_by TEXT,
    authority_verified_at TEXT,
    content_hash TEXT
)
"""
SOURCE_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("claimed_authority", "TEXT"),
    ("verified_authority", "TEXT"),
    ("authority_verified_by", "TEXT"),
    ("authority_verified_at", "TEXT"),
    ("content_hash", "TEXT"),
)
CONFLICTS_DDL = f"""
CREATE TABLE IF NOT EXISTS {CONFLICTS_TABLE} (
    id INTEGER PRIMARY KEY,
    entity TEXT NOT NULL,
    table_name TEXT NOT NULL,
    record_id INTEGER NOT NULL,
    field_name TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    existing_values TEXT NOT NULL,
    incoming_values TEXT NOT NULL,
    existing_source_id INTEGER REFERENCES {SOURCES_TABLE}(id),
    incoming_source_id INTEGER REFERENCES {SOURCES_TABLE}(id),
    existing_locator TEXT,
    incoming_locator TEXT,
    existing_evidence TEXT,
    incoming_evidence TEXT,
    resolution TEXT,
    resolution_policy TEXT,
    resolved_by TEXT,
    resolved_at TEXT,
    note TEXT,
    created_at TEXT NOT NULL
)
"""
SOURCE_FIELDS = ("title", "kind", "uri", "author", "published_on", "summary", "content", "original", "tags", "authority")
SOURCE_SPEC = {
    "table": SOURCES_TABLE,
    "columns": [
        {"name": "title", "type": "text", "display_name": "Title", "required": True},
        {"name": "kind", "type": "text", "display_name": "Kind", "description": "pdf, image, web, note, conversation, email, ..."},
        {"name": "uri", "type": "text", "display_name": "URI", "description": "File path or URL of the original"},
        {"name": "author", "type": "text", "display_name": "Author"},
        {"name": "published_on", "type": "date", "display_name": "Published On"},
        {"name": "captured_at", "type": "datetime", "display_name": "Captured At"},
        {"name": "summary", "type": "text", "display_name": "Summary"},
        {"name": "content", "type": "text", "display_name": "Content", "description": "Transcribed text or excerpt"},
        {"name": "original", "type": "text", "display_name": "Original in Obsidian",
         "description": "Vault-relative path of the full original in the Obsidian vault; link it as [[path]]"},
        {"name": "tags", "type": "text", "display_name": "Tags",
         "description": "JSON array of source classification tags used for conflict resolution priority"},
        {"name": "authority", "type": "text", "display_name": "Authority",
         "description": "Authority grade of the source (e.g. official, primary, secondary, unverified, or numeric rank)"},
    ],
    "keys": [],
    "label": "title",
    "builtin": True,
}
SOURCE_DESCRIPTION = "A document, image, web page, note or conversation that knowledge was taken from."
RESERVED_TABLES = frozenset({SOURCES_TABLE, CONFLICTS_TABLE, *INDEX_TABLES})


def _normalize_tags(raw: Any) -> str | None:
    """Normalize source tags (list of strings or key-value dict) into compact JSON."""
    if raw is None:
        return None
    if isinstance(raw, dict):
        cleaned_dict = {str(k).strip(): v for k, v in raw.items() if str(k).strip()}
        return json.dumps(cleaned_dict, ensure_ascii=False, default=str)
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        if stripped.startswith(("[", "{")):
            try:
                parsed = json.loads(stripped)
            except ValueError as exc:
                raise KnowledgeError(f"source tags JSON is invalid: {exc}") from exc
            if isinstance(parsed, dict):
                return json.dumps(parsed, ensure_ascii=False, default=str)
            if not isinstance(parsed, list):
                raise KnowledgeError("source tags must be a list of strings or a JSON object")
            items = parsed
        else:
            items = [p.strip() for p in stripped.split(",") if p.strip()]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        raise KnowledgeError("source tags must be a list of strings or an object")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in items:
        s = str(item).strip()
        if s and s.casefold() not in seen:
            seen.add(s.casefold())
            cleaned.append(s)
    return json.dumps(cleaned, ensure_ascii=False)


def _parse_tags(raw: Any) -> list[str] | dict[str, Any]:
    if not raw:
        return []
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except ValueError:
            pass
        return [p.strip() for p in raw.split(",") if p.strip()]
    return []


def _tag_tokens(tags: Any) -> set[str]:
    if isinstance(tags, dict):
        tokens: set[str] = set()
        for k, v in tags.items():
            ks = str(k).strip().casefold()
            if ks:
                tokens.add(ks)
            if v is not None and str(v).strip():
                vs = str(v).strip().casefold()
                tokens.add(vs)
                if ks:
                    tokens.add(f"{ks}:{vs}")
        return tokens
    if isinstance(tags, list):
        return {str(t).strip().casefold() for t in tags if str(t).strip()}
    return set()


def _normalize_authority(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise KnowledgeError("source authority cannot be a boolean")
    s = str(raw).strip()
    return s or None


def _authority_score(authority: str | None) -> float | None:
    if not authority:
        return None
    s = str(authority).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    return AUTHORITY_RANKS.get(s.casefold())


def _instant(value: str) -> tuple[datetime, str]:
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})", str(value), re.I | re.ASCII)
    if not match:
        raise KnowledgeError("Expected an RFC 3339 timestamp with a timezone")
    base, fraction, zone = match.groups()
    if zone.upper() != "Z" and (int(zone[1:3]) > 23 or int(zone[4:]) > 59):
        raise KnowledgeError("Invalid timezone offset")
    return datetime.fromisoformat(base + zone.upper().replace("Z", "+00:00")).astimezone(UTC), (fraction or "").rstrip("0")


def _coerce_temporal(value: Any, field: str) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise KnowledgeError(f"{field}: expected an ISO year, date or datetime, got a boolean")
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    text = normalize_digits(unicodedata.normalize("NFKC", str(value).strip()))
    if re.match(r"^[0-9]{4}$", text):
        return text
    m_ym = re.match(r"^([0-9]{4})[-/.]([0-9]{1,2})$", text)
    if m_ym:
        month = int(m_ym[2])
        if not 1 <= month <= 12:
            raise KnowledgeError(f"{field}: {text!r} is not a valid year-month")
        return f"{m_ym[1]}-{month:02d}"
    if re.match(r"^[0-9]{4}[-/.][0-9]{1,2}[-/.][0-9]{1,2}$", text):
        return coerce(text, "date")
    try:
        return coerce(text, "datetime")
    except KnowledgeError as exc:
        raise KnowledgeError(f"{field}: {exc}") from exc



# Ontology constraint metadata kept on entity types, their columns (ref columns are the relation
# types) and concepts, so export_ontology hands Ontology Anything's --schema the rules it extracted.
# Stored as given and exported unchanged; none of it is enforced on records.
ONTOLOGY_KEYS = ("subclass_of", "disjoint_with", "cardinality", "enum", "key", "unit", "constraints", "iri", "same_as")
_NAMES_OR_NAME = ("subclass_of", "disjoint_with", "same_as")


def _names(value: Any, key: str) -> str | list[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value):
        return list(dict.fromkeys(v.strip() for v in value))
    raise KnowledgeError(f"{key} must be a name or a list of names, e.g. ['Person']")


def ontology_meta(raw: dict[str, Any] | None, old: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate the ONTOLOGY_KEYS in raw and merge them over old.

    A key left out or None keeps the old value; an empty value ('', [], {}) removes it.
    """
    out = dict(old or {})
    for key in ONTOLOGY_KEYS:
        value = (raw or {}).get(key)
        if value is None:
            continue
        if value in ("", [], {}):
            out.pop(key, None)
            continue
        if key in _NAMES_OR_NAME:
            value = _names(value, key)
        elif key == "cardinality":
            if not isinstance(value, dict) or set(value) - {"min", "max"}:
                raise KnowledgeError("cardinality must be {'min': int, 'max': int or null}")
            lo, hi = value.get("min"), value.get("max")
            for bound in (lo, hi):
                if bound is not None and (not isinstance(bound, int) or isinstance(bound, bool) or bound < 0):
                    raise KnowledgeError("cardinality min and max must be whole numbers of 0 or more")
            if lo is not None and hi is not None and lo > hi:
                raise KnowledgeError(f"cardinality min {lo} is above max {hi}")
            value = {k: v for k, v in (("min", lo), ("max", hi)) if k in value}
        elif key == "enum":
            if not isinstance(value, list) or not all(isinstance(v, (str, int, float)) and not isinstance(v, bool) for v in value):
                raise KnowledgeError("enum must be a list of values, e.g. ['open', 'closed']")
            value = list(dict.fromkeys(value))
        elif key == "key":
            if not (isinstance(value, bool) or isinstance(value, str) or (isinstance(value, list) and all(isinstance(v, str) for v in value))):
                raise KnowledgeError("key must be true/false, a column name or a list of column names")
        elif key in ("unit", "iri"):
            if not isinstance(value, str):
                raise KnowledgeError(f"{key} must be text, e.g. {'kg' if key == 'unit' else 'https://schema.org/Person'!r}")
            value = value.strip()
        elif key == "constraints":
            if not isinstance(value, (list, dict, str)):
                raise KnowledgeError("constraints must be a list of rules (text or objects), an object or text")
            try:
                value = json.loads(json.dumps(value))
            except (TypeError, ValueError) as exc:
                raise KnowledgeError(f"constraints must be plain JSON: {exc}") from exc
        out[key] = value
    return out


def _validate_fact_status(value: Any) -> str:
    s = str(value).strip().lower()
    if s not in FACT_STATUSES:
        raise KnowledgeError(f"status must be one of {', '.join(FACT_STATUSES)} (got {value!r}).")
    return s


def _append_history(current_json: Any, entry: dict[str, Any]) -> str:
    items: list[dict[str, Any]] = []
    if isinstance(current_json, list):
        items = list(current_json)
    elif isinstance(current_json, str) and current_json.strip():
        try:
            parsed = json.loads(current_json)
            if isinstance(parsed, list):
                items = parsed
        except ValueError:
            pass
    items.append(entry)
    return json.dumps(items, ensure_ascii=False, default=str)


_HISTORY_EXAMPLE = '[{"at": "2026-01-05", "action": "update", "previous_values": {"ceo": "Alice"}}]'
# Longest _superseded_by chain followed from a retired row to the current one (guards against cycles).
_MAX_CHAIN = 32


def _portable_history(raw: Any) -> list[dict[str, Any]]:
    """A record's ``_value_history`` as given to add_records: a list of objects, each with at and action."""
    items = raw
    if isinstance(raw, str):
        try:
            items = json.loads(raw)
        except ValueError:
            items = None
    if not isinstance(items, list) or not all(
        isinstance(e, dict) and str(e.get("at") or "").strip() and str(e.get("action") or "").strip() for e in items
    ):
        raise KnowledgeError(f"_value_history must be a list of objects, each with 'at' and 'action', e.g. {_HISTORY_EXAMPLE}")
    return json.loads(json.dumps(items, ensure_ascii=False, default=str))


def _merge_history(current_json: Any, incoming: list[dict[str, Any]]) -> str | None:
    """Stored history joined with *incoming* entries it lacks, in time order; None when nothing is new.

    An entry's superseded_by is a local id here and keys after export_ontology(records=true), so it
    does not tell entries apart."""
    def canon(e: dict[str, Any]) -> str:
        return json.dumps({k: v for k, v in e.items() if k != "superseded_by"}, sort_keys=True, ensure_ascii=False, default=str)

    merged = _parse_history(current_json)
    seen = {canon(e) for e in merged}
    added = False
    for entry in incoming:
        c = canon(entry)
        if c not in seen:
            seen.add(c)
            merged.append(entry)
            added = True
    if not added:
        return None
    merged.sort(key=lambda e: str(e.get("at") or ""))
    return json.dumps(merged, ensure_ascii=False, default=str)


def _same_value(a: Any, b: Any) -> bool:
    """Whether two stored values say the same thing: text ignores case and outer spaces."""
    if isinstance(a, str) and isinstance(b, str):
        return a.strip().casefold() == b.strip().casefold()
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    return a == b


@dataclass(frozen=True)
class _Found:
    """The row a record's keys lead to and the retired rows that share them.

    ``current`` is False when only retired rows match and no successor is current: ``id`` is then the
    latest retired row, which callers must not overwrite with an older document's values."""

    id: int | None
    retired: tuple[dict[str, Any], ...] = ()
    current: bool = True


def _as_float(value: Any) -> float | None:
    """A stored or history value as a float to compare with an answer's figure; None when not a number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def _parse_history(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return parsed
        except ValueError:
            pass
    return []


def is_builtin(term: dict[str, Any] | None) -> bool:
    """Sources, passages, the Term mirror and the search indexes: tables the server owns."""
    spec = (term or {}).get("spec") or {}
    return bool(spec.get("builtin")) or spec.get("table") in RESERVED_TABLES


def to_ident(name: str) -> str:
    """snake_case identifier from a label; '' when nothing ASCII is left."""
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", (name or "").strip())
    ident = re.sub(r"[^0-9a-zA-Z]+", "_", words).strip("_").lower()
    if ident and ident[0].isdigit():
        ident = f"t_{ident}"
    return ident[:63]


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _parse_type(raw: str | None, ref: str | None) -> tuple[str, str | None]:
    t = (raw or "text").strip().lower()
    if t.startswith("ref:"):
        return "ref", (raw or "").strip()[4:].strip() or ref  # the target as written, e.g. StaffMember
    if t in ("ref", "reference", "link"):
        return "ref", ref
    aliases = {"string": "text", "str": "text", "int": "integer", "float": "number", "real": "number",
               "decimal": "number", "numeric": "number", "bool": "boolean", "timestamp": "datetime"}
    t = aliases.get(t, t)
    if t not in TYPES:
        raise KnowledgeError(f"Unknown column type {raw!r}. Use one of {', '.join(TYPES)} or ref:<Entity>.")
    return t, None


def coerce(value: Any, ctype: str) -> Any:
    """Normalize one value to its column type; raises KnowledgeError with a readable reason."""
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return None
    if ctype == "text":
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        return str(value).strip()
    if ctype in ("integer", "number"):
        if isinstance(value, bool):
            raise KnowledgeError(f"expected a {ctype}, got a boolean")
        if isinstance(value, (int, float)):
            number = value
        else:
            text = normalize_digits(str(value).strip())
            if "%" in text or "٪" in text:
                raise KnowledgeError(f"{text!r} is a percentage; pass the number you want stored (12 or 0.12)")
            cleaned = re.sub(
                r"[\s,_$€£¥₩₺﷼]|(?i:krw|usd|eur|jpy|won|원|sar|aed|qar|egp|kwd|jod|omr|bhd|try|tl)"
                r"|(?:ر\.\s*س|د\.\s*[إا]|ج\.\s*م|ر\.\s*ق|د\.\s*ك|د\.\s*[أا]|ر\.\s*ع|د\.\s*ب|ل\.\s*س|د\.\s*ع|د\.\s*م|د\.\s*ت)\.?"
                r"|ريال|درهم|جنيه|دينار",
                "",
                text,
            )
            try:
                number = float(cleaned)
            except ValueError as exc:
                raise KnowledgeError(f"{text!r} is not a number") from exc
        if ctype == "integer":
            if float(number) != int(float(number)):
                raise KnowledgeError(f"{value!r} is not a whole number")
            return int(float(number))
        return float(number)
    if ctype == "boolean":
        if isinstance(value, bool):
            return int(value)
        text = normalize_arabic(normalize_digits(str(value).strip())).lower()
        if text in _TRUE:
            return 1
        if text in _FALSE:
            return 0
        raise KnowledgeError(f"{value!r} is not true/false")
    if ctype == "date":
        if isinstance(value, datetime):
            return value.date().isoformat()
        if isinstance(value, date):
            return value.isoformat()
        text = normalize_digits(str(value).strip())
        m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", text)
        if not m:
            raise KnowledgeError(f"{text!r} is not a date; use YYYY-MM-DD")
        try:
            return date(int(m[1]), int(m[2]), int(m[3])).isoformat()
        except ValueError as exc:
            raise KnowledgeError(f"{text!r} is not a valid date") from exc
    if ctype == "datetime":
        if isinstance(value, datetime):
            return value.isoformat(timespec="seconds")
        text = normalize_digits(str(value).strip()).replace("/", "-")
        try:
            return datetime.fromisoformat(text).isoformat(timespec="seconds")
        except ValueError as exc:
            raise KnowledgeError(f"{value!r} is not a date-time; use ISO 8601 (2026-11-06T14:30)") from exc
    raise KnowledgeError(f"unsupported type {ctype}")


def _constraint_pattern(item: Any) -> str | None:
    """The regex of a pattern constraint: {'pattern': ...}, or the older {'params': {'pattern': ...}} form."""
    if not isinstance(item, dict):
        return None
    pat = item.get("pattern")
    if pat is None and isinstance(item.get("params"), dict):
        pat = item["params"].get("pattern")
    return pat if isinstance(pat, str) and pat else None


def concept_row(
    ds_id: str, name: str, stamp: str, description: str = "", synonyms: list[str] | None = None, body: str | None = None
) -> dict[str, Any]:
    """A new draft concept Term row, as save_concept, save_passages and index_vault create them."""
    return {
        "id": new_id("term"), "datasource_id": ds_id, "name": name, "description": description, "synonyms": synonyms or [],
        "status": "draft", "kind": "concept", "body": body, "created_at": stamp, "updated_at": stamp,
    }


class Knowledge:
    def __init__(self, svc: "OntologyService") -> None:
        self.svc = svc
        self.store = svc.store
        self.path: Path = svc.settings.home / "knowledge.sqlite"
        self.index = TextIndex(self)

    # --------------------------------------------------------------- vault
    @property
    def vault_root(self) -> Path:
        """The Obsidian vault that holds originals; the export folder unless AUTO_ONTOLOGY_VAULT is set."""
        return (self.svc.settings.vault or self.svc.settings.home / "wiki" / KNOWLEDGE_DS).expanduser()

    @property
    def wiki_dir(self) -> Path:
        """Where export_wiki writes the knowledge store: the vault itself, or a subfolder of the user's own vault."""
        return self.vault_root if self.svc.settings.vault is None else self.vault_root / "auto-ontology"

    @property
    def originals_dir(self) -> Path:
        return self.wiki_dir / "originals"

    # ------------------------------------------------------------ plumbing
    @contextmanager
    def _write(self, foreign_keys: bool = True) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        con = connect(self.path, self.store.gate)
        con.row_factory = sqlite3.Row
        if foreign_keys:
            con.execute("PRAGMA foreign_keys = ON")
        try:
            yield con
            gated(con, self.store.gate, KNOWLEDGE_DS)
            con.commit()
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()

    def ds(self, create: bool = True) -> dict[str, Any] | None:
        ds = self.store.datasource_by_name(KNOWLEDGE_DS)
        if ds and self.path.exists():
            self.index.ensure_schema(ds)
        if ds or not create:
            return ds
        with self._write() as con:
            con.execute(SOURCES_DDL)
            con.execute(CONFLICTS_DDL)
        ds = {
            "id": new_id("ds"),
            "name": KNOWLEDGE_DS,
            "url": f"sqlite:///{self.path.resolve()}",
            "dialect": "sqlite",
            "description": "Personal knowledge store: entities, concepts and sources saved by the assistant.",
            "created_at": now(),
        }
        self.store.insert("datasource", ds)
        self._refresh(ds)
        self._ensure_source_term(ds)
        self.index.ensure_schema(ds)
        return self.store.datasource_by_name(KNOWLEDGE_DS)

    def _ensure_entity_columns(self, con: sqlite3.Connection, table: str) -> bool:
        """Add governance/lineage system columns to an existing entity table if missing."""
        existing = {r[1] for r in con.execute(f"PRAGMA table_info({q(table)})")}
        if not existing:
            return False
        added = False
        for col_name, col_ddl in ENTITY_EXTRA_SYSTEM_COLUMNS:
            if col_name not in existing:
                con.execute(f"ALTER TABLE {q(table)} ADD COLUMN {q(col_name)} {col_ddl}")
                added = True
        return added

    def _ensure_source_term(self, ds: dict[str, Any]) -> dict[str, Any]:
        return self._ensure_term(ds, "Source", SOURCE_DESCRIPTION, SOURCE_SPEC)

    def is_knowledge(self, ds: dict[str, Any]) -> bool:
        return ds.get("name") == KNOWLEDGE_DS

    def _refresh(self, ds: dict[str, Any], profile: tuple[str, ...] = ()) -> None:
        """Sync the catalog after DDL or writes, and re-profile the tables that changed."""
        scanner = self.svc.scanner
        scanner.scan(ds, profile=False, infer=False)
        scanner._refresh_cardinality_and_defaults(ds)
        tables = {t["name"]: t for t in self.store.tables(ds["id"])}
        warnings: list[str] = []
        for name in dict.fromkeys(profile):
            if name in tables:
                scanner._profile_table(ds, tables[name], warnings)

    def _find_term(self, ds: dict[str, Any], ref: str) -> dict[str, Any] | None:
        return find_term(self.store.terms(ds["id"]), ref)

    def entity(self, ds: dict[str, Any], ref: str) -> dict[str, Any]:
        t = self._find_term(ds, ref)
        if t is None or not t.get("spec"):
            names = [x["name"] for x in self.store.terms(ds["id"]) if x.get("spec") and not is_builtin(x)]
            hint = f" Entities: {', '.join(names)}." if names else ""
            raise KnowledgeError(f"{ref!r} is not a knowledge entity. Create it with define_entity first.{hint}")
        if is_builtin(t):
            raise KnowledgeError(_builtin_message(t))
        return t

    def _ensure_term(self, ds: dict[str, Any], name: str, description: str, spec: dict[str, Any]) -> dict[str, Any]:
        t = self._find_term(ds, name)
        table = next((x for x in self.store.tables(ds["id"]) if x["name"] == spec["table"]), None)
        stamp = now()
        if t is None:
            tid = new_id("term")
            self.store.insert(
                "term",
                {
                    "id": tid, "datasource_id": ds["id"], "name": name, "description": description, "synonyms": [],
                    "status": "draft", "primary_table_id": table["id"] if table else None, "kind": "entity",
                    "spec": spec, "created_at": stamp, "updated_at": stamp,
                },
            )
        else:
            tid = t["id"]
            self.store.update("term", tid, {"spec": spec, "kind": "entity", "primary_table_id": table["id"] if table else None, "updated_at": stamp})
        self._sync_attributes(ds, tid, name, spec)
        return self.store.term(tid)  # type: ignore[return-value]

    def _sync_attributes(self, ds: dict[str, Any], term_id: str, term_name: str, spec: dict[str, Any]) -> None:
        table = next((x for x in self.store.tables(ds["id"]) if x["name"] == spec["table"]), None)
        if table is None:
            return
        cols = {c["name"]: c for c in self.store.columns(table["id"])}
        wanted: dict[str, tuple[str, str | None]] = {"id": (f"{term_name} ID", "Row id in the knowledge store")}
        for c in spec["columns"]:
            wanted[c["name"]] = (c.get("display_name") or to_label(c["name"]), c.get("description"))
        with self.store.tx() as con:
            con.execute("DELETE FROM column_attribute WHERE term_id = ?", (term_id,))
            for col_name, (display, desc) in wanted.items():
                col = cols.get(col_name)
                if col is None:
                    continue
                self.store.insert(
                    "column_attribute",
                    {"id": new_id("attr"), "term_id": term_id, "column_id": col["id"], "display_name": display, "description": desc},
                    con,
                )
                if desc:
                    con.execute("UPDATE catalog_column SET description = ? WHERE id = ?", (desc, col["id"]))

    # ------------------------------------------------------------ entities
    def define_entity(
        self,
        name: str,
        columns: list[dict[str, Any]] | None = None,
        description: str | None = None,
        table: str | None = None,
        keys: list[str] | None = None,
        synonyms: list[str] | None = None,
        delete: bool = False,
        force: bool = False,
        ontology: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ds = self.ds()
        label = clean_label(name)
        if not label:
            raise KnowledgeError("Give the entity a name, e.g. 'Receipt'.")
        existing = self._find_term(ds, label)
        if delete:
            return self._delete_entity(ds, existing, label, force)
        if is_builtin(existing):
            raise KnowledgeError(_builtin_message(existing))
        term_meta = ontology_meta(ontology, (existing or {}).get("ontology"))

        spec = dict(existing["spec"]) if existing and existing.get("spec") else None
        if spec:
            table_name = spec["table"]
        else:
            table_name = to_ident(table or label)
            if not table_name and not table and has_arabic(label):
                base_table = transliterate_arabic_ident(label)
                if base_table:
                    taken_tables = {t["name"] for t in self.store.tables(ds["id"])} | set(RESERVED_TABLES)
                    candidate = base_table
                    n = 2
                    while (
                        candidate in taken_tables
                        or candidate.startswith("sqlite_")
                        or candidate.endswith("_fts")
                    ):
                        suf = f"_{n}"
                        candidate = f"{base_table[: 63 - len(suf)].rstrip('_')}{suf}"
                        n += 1
                    table_name = candidate
            if table and to_ident(table) != table:
                raise KnowledgeError(f"table must be snake_case ASCII (got {table!r}; try {to_ident(table)!r}).")
            if not table_name or not _IDENT.match(table_name):
                raise KnowledgeError(f"Pass table=<snake_case English name> for {label!r}, e.g. table='receipts'.")
            if table_name in RESERVED_TABLES or table_name.startswith("sqlite_") or table_name.endswith("_fts"):
                raise KnowledgeError(f"Table name {table_name!r} is reserved; pass another table name.")
            clash = self._find_term(ds, label)
            if clash is None and any(t["name"] == table_name for t in self.store.tables(ds["id"])):
                raise KnowledgeError(f"A table named {table_name!r} already exists; pass another table name.")

        old_cols = {c["name"]: c for c in (spec or {}).get("columns", [])}
        old_by_display = {
            normalize_arabic(c["display_name"]).casefold(): c
            for c in old_cols.values()
            if c.get("display_name")
        }
        taken_cols = set(old_cols) | set(SYSTEM_COLUMNS)
        seen_in_call: set[str] = set()
        new_specs: list[dict[str, Any]] = []
        problems: list[str] = []
        for raw in columns or []:
            try:
                new_specs.append(
                    self._column_spec(
                        ds,
                        raw,
                        table_name,
                        old_cols=old_cols,
                        old_by_display=old_by_display,
                        taken_cols=taken_cols,
                        seen_in_call=seen_in_call,
                    )
                )
            except KnowledgeError as exc:
                problems.append(f"column {raw.get('name')!r}: {exc}")
        if problems:
            raise KnowledgeError("Nothing was changed:\n- " + "\n- ".join(problems))
        if not spec and not new_specs:
            raise KnowledgeError("A new entity needs at least one column.")

        merged: list[dict[str, Any]] = [dict(c) for c in (spec or {}).get("columns", [])]
        added: list[dict[str, Any]] = []
        for c in new_specs:
            if c["name"] in old_cols:
                prev = old_cols[c["name"]]
                if prev["type"] != c["type"] or prev.get("ref") != c.get("ref"):
                    problems.append(f"column {c['name']!r} is {prev['type']}; types cannot change (add a new column instead)")
                    continue
                for m in merged:
                    if m["name"] == c["name"]:
                        for k in ("display_name", "description", "required", "enum_values"):
                            if c.get(k) is not None:
                                m[k] = c[k]
                        meta = ontology_meta(c.get("_ontology"), {k: m[k] for k in ONTOLOGY_KEYS if k in m})
                        for k in ONTOLOGY_KEYS:
                            m.pop(k, None)
                        m.update(meta)
            else:
                c.update(ontology_meta(c.get("_ontology")))
                merged.append(c)
                added.append(c)
        for m in merged:
            m.pop("_ontology", None)
        if problems:
            raise KnowledgeError("Nothing was changed:\n- " + "\n- ".join(problems))

        merged_cols, merged_aliases = _column_lookup(merged)
        names = set(merged_cols)
        raw_keys = list(keys) if keys is not None else (spec or {}).get("keys", [])
        new_keys = [_resolve_col_key(k, merged_cols, merged_aliases) or k for k in raw_keys]
        unknown = [raw_k for raw_k, resolved_k in zip(raw_keys, new_keys) if resolved_k not in names]
        if unknown:
            raise KnowledgeError(f"keys {unknown} are not columns of {label}.")
        rows = self._count(table_name) if spec else 0
        if spec and keys is not None and sorted(keys) != sorted(spec.get("keys", [])) and rows:
            raise KnowledgeError(f"{label} already has {rows} records; keys can only change while it is empty.")

        with self._write() as con:
            if not spec:
                cols_sql = ["id INTEGER PRIMARY KEY"] + [self._column_ddl(c) for c in merged] + [
                    f"_source_id INTEGER REFERENCES {SOURCES_TABLE}(id)",
                    "_source_locator TEXT", "_evidence TEXT", "_note TEXT",
                    *(f"{q(col_name)} {col_ddl}" for col_name, col_ddl in ENTITY_EXTRA_SYSTEM_COLUMNS),
                    "_created_at TEXT NOT NULL", "_updated_at TEXT NOT NULL",
                ]
                con.execute(f"CREATE TABLE {q(table_name)} ({', '.join(cols_sql)})")
            else:
                self._ensure_entity_columns(con, table_name)
                for c in added:
                    con.execute(f"ALTER TABLE {q(table_name)} ADD COLUMN {self._column_ddl(c)}")

        new_spec = {"table": table_name, "columns": merged, "keys": new_keys, "label": self._label_column(merged, new_keys)}
        # The name as the caller spelled it ('StaffMember' for the Term 'Staff Member'): export_ontology
        # gives it back as the type of known_entities, so the extractor that defined it finds its own type.
        defined_as = (spec or {}).get("defined_as") or " ".join(name.split())
        if defined_as != label:
            new_spec["defined_as"] = defined_as
        self._refresh(ds)
        stamp = now()
        if existing is None:
            tid = new_id("term")
            table_row = next(t for t in self.store.tables(ds["id"]) if t["name"] == table_name)
            self.store.insert(
                "term",
                {
                    "id": tid, "datasource_id": ds["id"], "name": label, "description": description or "",
                    "synonyms": [s.strip() for s in synonyms or [] if s.strip()], "status": "draft",
                    "primary_table_id": table_row["id"], "kind": "entity", "spec": new_spec,
                    "ontology": term_meta or None, "created_at": stamp, "updated_at": stamp,
                },
            )
        else:
            tid = existing["id"]
            table_row = next(t for t in self.store.tables(ds["id"]) if t["name"] == table_name)
            values: dict[str, Any] = {"spec": new_spec, "kind": "entity", "primary_table_id": table_row["id"], "updated_at": stamp,
                                      "ontology": term_meta or None}
            if description is not None and description != (existing.get("description") or ""):
                values["description"] = description
                if existing["status"] == "certified":
                    values.update(status="draft", certified_at=None)
            if synonyms:
                merged_syn = list(existing.get("synonyms") or [])
                for s in synonyms:
                    if s.strip() and s.strip().casefold() not in {x.casefold() for x in merged_syn}:
                        merged_syn.append(s.strip())
                values["synonyms"] = merged_syn
            self.store.update("term", tid, values)
        self._sync_attributes(ds, tid, label, new_spec)
        self.store.log("knowledge_entity", tid, "define", {"table": table_name, "added": [c["name"] for c in added]})
        self.index.sync()
        return {
            "entity": label,
            "table": table_name,
            "created": existing is None or not spec,
            "added_columns": [c["name"] for c in added],
            "columns": [self._column_view(c) for c in merged],
            "keys": new_keys,
            "label_column": new_spec["label"],
            **({"ontology": term_meta} if term_meta else {}),
            "records": self._count(table_name),
            "next_step": "Add rows with add_records(entity, records=[{column: value, ...}], source={...}).",
        }

    def _column_spec(
        self,
        ds: dict[str, Any],
        raw: dict[str, Any],
        table_name: str,
        *,
        old_cols: dict[str, dict[str, Any]] | None = None,
        old_by_display: dict[str, dict[str, Any]] | None = None,
        taken_cols: set[str] | None = None,
        seen_in_call: set[str] | None = None,
    ) -> dict[str, Any]:
        raw_name = (raw.get("name") or "").strip()
        name = raw_name
        ctype, ref = _parse_type(raw.get("type"), raw.get("ref"))
        ident = to_ident(name)
        orig_display = raw.get("display_name")
        transliterated = False
        reused_existing = False
        if not ident and has_arabic(name):
            disp_key = normalize_arabic(clean_label(name)).casefold()
            existing_col = (old_by_display or {}).get(disp_key)
            if existing_col is not None:
                ident = existing_col["name"][:-3] if existing_col["type"] == "ref" and existing_col["name"].endswith("_id") else existing_col["name"]
                reused_existing = True
            else:
                ident = transliterate_arabic_ident(name)
            orig_display = orig_display or name
            name = ident
            transliterated = True
        if not ident or ident != name:
            raise KnowledgeError(f"name must be snake_case ASCII (try {ident or 'amount_krw'!r})")
        if ident == "id" or ident.startswith("_"):
            raise KnowledgeError("'id' and names starting with '_' are reserved for the store")
        spec: dict[str, Any] = {
            "name": ident,
            "type": ctype,
            "display_name": clean_label(orig_display or "") or None,
            "description": raw.get("description"),
            "required": bool(raw.get("required")),
        }
        meta_in = {k: raw.get(k) for k in ONTOLOGY_KEYS if raw.get(k) is not None}
        if meta_in:
            ontology_meta(meta_in)  # fail fast on a bad value; define_entity merges it
            spec["_ontology"] = meta_in
        # Allowed values as the extractor declared them; kept for export_ontology, not enforced on records.
        enum_values = raw.get("enum_values")
        if enum_values is not None:
            if not isinstance(enum_values, list) or not all(isinstance(v, (str, int, float)) and not isinstance(v, bool) for v in enum_values):
                raise KnowledgeError("enum_values must be a list of values, e.g. ['Rust', 'Go']")
            values = list(dict.fromkeys(v.strip() if isinstance(v, str) else v for v in enum_values))
            if values:
                spec["enum_values"] = values
        if ctype == "ref":
            if not ref:
                raise KnowledgeError("ref columns need a target: type='ref:Merchant'")
            target = self._find_term(ds, ref)
            if target is None or not target.get("spec"):
                raise KnowledgeError(f"ref target {ref!r} is not an entity yet; define it first")
            spec["ref"] = target["name"]
            spec["ref_table"] = target["spec"]["table"]
            if not ident.endswith("_id"):
                spec["name"] = f"{ident}_id"
            spec["display_name"] = spec["display_name"] or target["name"]

        call_key = normalize_arabic(clean_label(raw_name)).casefold() if transliterated else spec["name"]
        if seen_in_call is not None:
            if call_key in seen_in_call:
                raise KnowledgeError(f"duplicate column {raw_name!r}")
            seen_in_call.add(call_key)

        if taken_cols is not None:
            if transliterated and not reused_existing and spec["name"] in taken_cols:
                spec["name"] = _disambiguate_ident(ident, taken_cols, ref_suffix=(ctype == "ref"))
            taken_cols.add(spec["name"])
        return spec

    @staticmethod
    def _column_ddl(c: dict[str, Any]) -> str:
        if c["type"] == "ref":
            return f"{q(c['name'])} INTEGER REFERENCES {q(c['ref_table'])}(id)"
        return f"{q(c['name'])} {TYPES[c['type']]}"

    @staticmethod
    def _label_column(columns: list[dict[str, Any]], keys: list[str]) -> str | None:
        by_name = {c["name"]: c for c in columns}
        for k in keys:
            if by_name.get(k, {}).get("type") == "text":
                return k
        for n in _LABEL_COLUMNS:
            if by_name.get(n, {}).get("type") == "text":
                return n
        for c in columns:
            if c["type"] == "text" and c.get("display_name"):
                disp_norm = normalize_arabic(c["display_name"]).casefold()
                disp_stem = normalize_arabic_stem(c["display_name"]).casefold()
                if disp_norm in _ARABIC_LABEL_STEMS or disp_stem in _ARABIC_LABEL_STEMS:
                    return c["name"]
        for c in columns:
            if c["type"] == "text":
                return c["name"]
        return None

    @staticmethod
    def _column_view(c: dict[str, Any]) -> dict[str, Any]:
        out = {"name": c["name"], "type": c["type"] if c["type"] != "ref" else f"ref:{c['ref']}"}
        for k in ("display_name", "description", "enum_values"):
            if c.get(k):
                out[k] = c[k]
        if c.get("required"):
            out["required"] = True
        out.update({k: c[k] for k in ONTOLOGY_KEYS if k in c})
        return out

    def _count(self, table: str) -> int:
        if not self.path.exists():
            return 0
        with self._write() as con:
            try:
                return con.execute(f"SELECT COUNT(*) FROM {q(table)}").fetchone()[0]
            except sqlite3.OperationalError:
                return 0

    def _delete_entity(self, ds: dict[str, Any], term: dict[str, Any] | None, label: str, force: bool) -> dict[str, Any]:
        if term is None or not term.get("spec"):
            raise KnowledgeError(f"No knowledge entity named {label!r}.")
        if is_builtin(term):
            raise KnowledgeError(_builtin_message(term))
        table = term["spec"]["table"]
        rows = self._count(table)
        if rows and not force:
            raise KnowledgeError(f"{term['name']} has {rows} records. Pass force=true to delete the entity and its records.")
        referencing = [
            t["name"] for t in self.store.terms(ds["id"])
            if t.get("spec") and any(c.get("ref_table") == table for c in t["spec"]["columns"])
        ]
        if referencing:
            raise KnowledgeError(f"{', '.join(referencing)} reference {term['name']}; remove those first.")
        with self._write() as con:
            con.execute(f"DROP TABLE {q(table)}")
        with self.store.tx() as con:
            con.execute("DELETE FROM term WHERE id = ?", (term["id"],))
        self._refresh(ds)
        self.store.log("knowledge_entity", term["id"], "delete", {"table": table, "records": rows})
        self.index.sync()
        return {"deleted": term["name"], "records_deleted": rows}

    def _ensure_source_columns(self, con: sqlite3.Connection) -> None:
        existing = {r[1] for r in con.execute(f"PRAGMA table_info({SOURCES_TABLE})").fetchall()}
        if not existing:
            con.execute(SOURCES_DDL)
            return
        for col_name, col_ddl in SOURCE_EXTRA_COLUMNS:
            if col_name not in existing:
                con.execute(f"ALTER TABLE {SOURCES_TABLE} ADD COLUMN {col_name} {col_ddl}")

    # ------------------------------------------------------------- sources
    def _source_id(self, con: sqlite3.Connection, source: Any, replaced: list[dict[str, Any]] | None = None) -> int | None:
        """Resolve or register a source. ``replaced`` collects originals that a changed document replaced."""
        if source is None:
            return None
        self._ensure_source_columns(con)
        if isinstance(source, bool):
            raise KnowledgeError("source must be an id or an object with a title")
        if isinstance(source, (int, str)) and str(source).removeprefix("source:").isdigit():
            sid = int(str(source).removeprefix("source:"))
            if not con.execute(f"SELECT 1 FROM {SOURCES_TABLE} WHERE id = ?", (sid,)).fetchone():
                raise KnowledgeError(f"No source with id {sid}.")
            return sid
        if not isinstance(source, dict):
            raise KnowledgeError("source must be an id or an object with a title")
        if source.get("id") is not None:
            sid = self._source_id(con, source["id"])
            updates: dict[str, Any] = {}
            if source.get("original"):
                updates["original"] = vault.link_existing(self.vault_root, str(source["original"]))
            if source.get("tags") is not None:
                updates["tags"] = _normalize_tags(source["tags"])
            if source.get("authority") is not None:
                norm_auth = _normalize_authority(source["authority"])
                updates["authority"] = norm_auth
                updates["claimed_authority"] = norm_auth
            if source.get("claimed_authority") is not None:
                updates["claimed_authority"] = _normalize_authority(source["claimed_authority"])
            if updates:
                sets = ", ".join(f"{k} = ?" for k in updates)
                con.execute(f"UPDATE {SOURCES_TABLE} SET {sets} WHERE id = ?", (*updates.values(), sid))
            self._store_original(con, sid, source, replaced)
            return sid
        title = (source.get("title") or "").strip()
        uri = source.get("uri").strip() if isinstance(source.get("uri"), str) else ""
        if not title:
            if uri:
                title = uri
            else:
                raise KnowledgeError("source needs a title (e.g. the file name or page title)")
        values = {k: source.get(k) for k in SOURCE_FIELDS if source.get(k) not in (None, "")}
        if "published_on" in values:
            values["published_on"] = coerce(values["published_on"], "date")
        if "original" in values:
            values["original"] = vault.link_existing(self.vault_root, str(values["original"]))
        if "tags" in values:
            values["tags"] = _normalize_tags(values["tags"])
        if "authority" in values:
            norm_auth = _normalize_authority(values["authority"])
            values["authority"] = norm_auth
            values["claimed_authority"] = norm_auth
        if source.get("claimed_authority") is not None:
            values["claimed_authority"] = _normalize_authority(source["claimed_authority"])
        sid = self._upsert_source(con, title, values)
        self._store_original(con, sid, source, replaced)
        return sid

    def _find_source(
        self, con: sqlite3.Connection, title: str, values: dict[str, Any], *, any_kind: bool = False
    ) -> sqlite3.Row | None:
        """The stored source this one describes: the same uri, else the same vault note, else the same title.

        Notes are named after their file, so a vault holds many called 'Meeting'. A note that names its vault
        path (``original``) therefore never matches a note at another path that is still there; one whose old
        path is gone has moved and keeps its source. A note ``index_vault`` indexed is never a title match:
        its passages belong to that index. ``any_kind`` lets a title match a source of another kind.
        """
        if values.get("uri"):
            row = con.execute(f"SELECT * FROM {SOURCES_TABLE} WHERE uri = ?", (values["uri"],)).fetchone()
            if row is not None:
                return row
        kind, path = values.get("kind"), None
        if kind == "note" and values.get("original"):
            path = str(values["original"])
            row = con.execute(f"SELECT * FROM {SOURCES_TABLE} WHERE kind = 'note' AND original = ?", (path,)).fetchone()
            if row is not None:
                return row
        for row in con.execute(f"SELECT * FROM {SOURCES_TABLE} WHERE lower(title) = lower(?) ORDER BY id", (title,)).fetchall():
            if (row["kind"] or "") != (kind or "") and (path or not any_kind or row["kind"] == vault.INDEXED_NOTE_KIND):
                continue
            if path and row["original"] and (self.vault_root / row["original"]).is_file():
                continue
            return row
        return None

    def _upsert_source(self, con: sqlite3.Connection, title: str, values: dict[str, Any]) -> int:
        row = self._find_source(con, title, values)
        if row:
            updates = {k: v for k, v in values.items() if k != "title"}
            if updates:
                sets = ", ".join(f"{k} = ?" for k in updates)
                con.execute(f"UPDATE {SOURCES_TABLE} SET {sets} WHERE id = ?", (*updates.values(), row["id"]))
            return int(row["id"])
        return self._insert_source(con, title, values)

    @staticmethod
    def _insert_source(con: sqlite3.Connection, title: str, values: dict[str, Any]) -> int:
        """Insert a new source row stamped with the capture time; returns its id."""
        values = {**values, "title": title, "captured_at": datetime.now(UTC).replace(microsecond=0).isoformat()}
        cols = ", ".join(values)
        cur = con.execute(f"INSERT INTO {SOURCES_TABLE} ({cols}) VALUES ({', '.join('?' for _ in values)})", tuple(values.values()))
        return int(cur.lastrowid)

    def _store_original(
        self, con: sqlite3.Connection, sid: int, source: dict[str, Any], replaced: list[dict[str, Any]] | None = None
    ) -> None:
        """Keep the full original in the Obsidian vault: write transcribed text or copy a local file.

        The same original again changes nothing. A changed one (the document was updated) becomes a
        new note or file next to the old one, and the source points at the new version; the old one
        stays in the vault. An original the user linked from elsewhere in the vault (original=<path>)
        is theirs to maintain and is never replaced this way.
        """
        text, file = source.get("original_text"), source.get("original_file")
        if not text and not file:
            return
        row = dict(con.execute(f"SELECT * FROM {SOURCES_TABLE} WHERE id = ?", (sid,)).fetchone())
        current = row.get("original")
        if current and (self.vault_root / current).exists() and not self._saved_original(current):
            return
        if file:
            path = vault.copy_file(self.vault_root, self.originals_dir, str(file))
        else:
            path = vault.write_text(self.vault_root, self.originals_dir, row, str(text))
        if path == current:
            return
        con.execute(f"UPDATE {SOURCES_TABLE} SET original = ? WHERE id = ?", (path, sid))
        if current and (self.vault_root / current).exists():
            change = {"source_id": sid, "title": row.get("title"), "previous": current, "original": path}
            self.store.log("source", str(sid), "replace_original", change)
            if replaced is not None:
                replaced.append(change)

    def _saved_original(self, path: str) -> bool:
        """Whether an original is one this server saved (in the originals folder), not a note the user linked."""
        return vault.inside((self.vault_root / path).resolve(), self.originals_dir.resolve())

    # -------------------------------------------------------------- records
    def _resolve_ref(
        self, con: sqlite3.Connection, ds: dict[str, Any], column: dict[str, Any], value: Any,
        create: bool, source_id: int | None, created: dict[str, list[str]],
        retired_refs: list[dict[str, Any]] | None = None,
    ) -> int | None:
        if value is None or value == "":
            return None
        target = self.entity(ds, column["ref"])
        tspec, table = target["spec"], target["spec"]["table"]
        if isinstance(value, bool):
            raise KnowledgeError("a reference cannot be a boolean")
        if isinstance(value, int) or (isinstance(value, str) and value.strip().isdigit() and not tspec.get("label")):
            row = con.execute(f"SELECT id FROM {q(table)} WHERE id = ?", (int(value),)).fetchone()
            if not row:
                raise KnowledgeError(f"{target['name']} has no record with id {value}")
            return int(row["id"])
        if isinstance(value, dict):
            fields = value
        else:
            label = tspec.get("label")
            if not label:
                raise KnowledgeError(f"{target['name']} has no text column to match {value!r}; pass its id")
            fields = {label: value}
        found = self._find(con, target, self._coerce_fields(target, fields, strict=False))
        if found.id is not None:
            if not found.current:
                status = next((r["_status"] for r in found.retired if r["id"] == found.id), None)
                logger.info("reference to %s %r links retired id %s (%s): no current record", target["name"], value, found.id, status)
                if retired_refs is not None:
                    retired_refs.append({"entity": target["name"], "value": value, "id": found.id, "status": status})
            return found.id
        if not create:
            raise KnowledgeError(f"no {target['name']} matches {value!r} (set create_missing_refs to add it)")
        values = self._coerce_fields(target, fields, strict=True)
        missing = [c["name"] for c in tspec["columns"] if c.get("required") and values.get(c["name"]) is None]
        if missing:
            raise KnowledgeError(f"cannot create {target['name']} {value!r}: required {missing}")
        rid = self._insert(con, table, values, source_id, None, None, None)
        created.setdefault(target["name"], []).append(str(value if not isinstance(value, dict) else fields))
        return rid

    def _coerce_fields(self, term: dict[str, Any], fields: dict[str, Any], strict: bool) -> dict[str, Any]:
        cols, aliases = _column_lookup(term["spec"]["columns"])
        out: dict[str, Any] = {}
        for key, value in fields.items():
            name = _resolve_col_key(key, cols, aliases)
            col = cols.get(name) if name else None
            if col is None:
                if strict:
                    raise KnowledgeError(f"{term['name']} has no column {key!r}")
                continue
            out[name] = value if col["type"] == "ref" else coerce(value, col["type"])
        return out

    @staticmethod
    def _probe(term: dict[str, Any], values: dict[str, Any]) -> dict[str, Any] | None:
        """Columns that identify a record: its keys (or, without keys, the label / all given values)."""
        spec = term["spec"]
        keys = spec.get("keys") or []
        if keys and all(values.get(k) is not None for k in keys):
            return {k: values[k] for k in keys}
        if not keys and spec.get("label") and set(values) == {spec["label"]}:
            return {spec["label"]: values[spec["label"]]}
        if not keys and values and all(not isinstance(v, dict) for v in values.values()):
            return {k: v for k, v in values.items() if not isinstance(v, (dict, list))}
        return None

    def _probe_rows(self, con: sqlite3.Connection, table: str, probe: dict[str, Any], extra: str = "") -> list[dict[str, Any]]:
        self._ensure_entity_columns(con, table)
        conds, params = [], []
        for k, v in probe.items():
            if v is None:
                conds.append(f"{q(k)} IS NULL")
            elif isinstance(v, str):
                conds.append(f"lower(trim({q(k)})) = lower(trim(?))")
                params.append(v)
            else:
                conds.append(f"{q(k)} = ?")
                params.append(v)
        where = " AND ".join(conds) + extra
        return [dict(r) for r in con.execute(f"SELECT * FROM {q(table)} WHERE {where} ORDER BY id LIMIT 200", params)]

    @staticmethod
    def _chain_end(con: sqlite3.Connection, table: str, row: dict[str, Any]) -> dict[str, Any] | None:
        """The current row a retired row's _superseded_by chain ends in; None for a dead end or a cycle."""
        seen = {row["id"]}
        nxt = row.get("_superseded_by")
        for _ in range(_MAX_CHAIN):
            if nxt is None or nxt in seen:
                return None
            r = con.execute(f"SELECT * FROM {q(table)} WHERE id = ?", (nxt,)).fetchone()
            if r is None:
                return None
            r = dict(r)
            if r.get("_status") not in RETIRED_STATUSES:
                return r
            seen.add(r["id"])
            nxt = r.get("_superseded_by")
        return None

    def _find(self, con: sqlite3.Connection, term: dict[str, Any], values: dict[str, Any], *, unversioned: bool = False) -> _Found:
        """The record *values* identify, preferring the current one over superseded or retracted rows.

        Exactly one current row wins; with only retired rows the _superseded_by chain leads to the current
        one; with none current the latest retired row comes back with ``current=False``. Two current rows
        sharing the keys stay an error."""
        probe = self._probe(term, values)
        if probe is None:
            return _Found(None)
        table, keys = term["spec"]["table"], term["spec"].get("keys") or []
        rows = self._probe_rows(con, table, probe, " AND _recorded_at IS NULL" if unversioned else "")
        if not rows:
            return _Found(None)
        current = [r for r in rows if r.get("_status") not in RETIRED_STATUSES]
        retired = tuple(r for r in rows if r.get("_status") in RETIRED_STATUSES)
        if len(current) > 1 and keys:
            raise KnowledgeError(
                f"keys {keys} match several current {term['name']} records (ids {[r['id'] for r in current]}); "
                "keep one and retire the others with edit_records supersede or retract"
            )
        if current:
            return _Found(int(current[0]["id"]), retired)
        ends = {}
        for r in sorted(retired, key=lambda r: -r["id"]):
            end = self._chain_end(con, table, r)
            if end is not None:
                ends[int(end["id"])] = end
        if len(ends) > 1 and keys:
            raise KnowledgeError(f"keys {keys} lead to several current {term['name']} records (ids {sorted(ends)}) through _superseded_by")
        if ends:
            end_id = min(ends)
            logger.info("match %s %s: followed _superseded_by to current id %s", term["name"], probe, end_id)
            return _Found(end_id, retired)
        return _Found(int(retired[-1]["id"]), retired, current=False)

    def _match(self, con: sqlite3.Connection, term: dict[str, Any], values: dict[str, Any]) -> int | None:
        """Id of the existing row *values* identify (see _find)."""
        return self._find(con, term, values).id

    def _match_retired(self, con: sqlite3.Connection, term: dict[str, Any], values: dict[str, Any]) -> int | None:
        """A retired row with the same keys and the same given values: where a retired record lands again."""
        probe = self._probe(term, values)
        if probe is None:
            return None
        for r in self._probe_rows(con, term["spec"]["table"], probe):
            if r.get("_status") in RETIRED_STATUSES and all(
                _same_value(r.get(k), v) for k, v in values.items() if not isinstance(v, (dict, list))
            ):
                return int(r["id"])
        return None

    def _portable_ref(self, con: sqlite3.Connection, term: dict[str, Any], rid: Any) -> dict[str, Any] | str | int | None:
        """How another store finds row *rid*: its keys as {column: value}, else its label, else the id."""
        if rid is None:
            return None
        spec = term["spec"]
        row = con.execute(f"SELECT * FROM {q(spec['table'])} WHERE id = ?", (rid,)).fetchone()
        if row is None:
            return rid
        row = dict(row)
        keys, label = spec.get("keys") or [], spec.get("label")
        if keys and all(row.get(k) is not None for k in keys):
            return {k: row[k] for k in keys}
        if label and row.get(label) is not None:
            return str(row[label])
        return rid

    @staticmethod
    def _superseded_ref(term: dict[str, Any], raw: Any) -> tuple[str, Any]:
        """A record's _superseded_by as ('id', n), ('keys', {...}) or ('label', text), checked before writing."""
        label = term["spec"].get("label")
        fix = (
            f"_superseded_by must name the newer {term['name']} record: its id, its label such as 'Acme', "
            f"or {{\"keys\": {{column: value}}}} (got {raw!r})"
        )
        if isinstance(raw, bool):
            raise KnowledgeError(fix)
        if isinstance(raw, int):
            return ("id", raw)
        if isinstance(raw, dict):
            keys = raw.get("keys")
            if isinstance(keys, dict) and keys:
                return ("keys", keys)
            if isinstance(raw.get("name"), str) and raw["name"].strip() and label:
                return ("label", raw["name"].strip())
            raise KnowledgeError(fix)
        if isinstance(raw, str) and raw.strip():
            if raw.strip().isdigit() and not label:
                return ("id", int(raw.strip()))
            if not label:
                raise KnowledgeError(f"{term['name']} has no text label column; give _superseded_by as {{\"keys\": {{column: value}}}} or an id")
            return ("label", raw.strip())
        raise KnowledgeError(fix)

    def _resolve_superseded(self, con: sqlite3.Connection, term: dict[str, Any], ref: tuple[str, Any], own_id: int) -> int:
        kind, val = ref
        table = term["spec"]["table"]
        if kind == "id":
            if not con.execute(f"SELECT 1 FROM {q(table)} WHERE id = ?", (val,)).fetchone():
                raise KnowledgeError(f"_superseded_by {val}: no {term['name']} record has that id; give the newer record's keys instead")
            target: int | None = int(val)
        else:
            fields = val if kind == "keys" else {term["spec"]["label"]: val}
            target = self._find(con, term, self._coerce_fields(term, fields, strict=True)).id
            if target is None:
                raise KnowledgeError(
                    f"_superseded_by {val!r} matches no {term['name']} record; put the newer record in the same "
                    "payload or add it first"
                )
        if target == own_id:
            raise KnowledgeError(f"_superseded_by {val!r} points at the record itself; name the newer {term['name']} record")
        return target

    @staticmethod
    def _extract_record_meta(rec: dict[str, Any]) -> dict[str, Any]:
        meta: dict[str, Any] = {}
        if rec.get("_status") is not None:
            meta["_status"] = _validate_fact_status(rec["_status"])
        if rec.get("_authorized_by") is not None:
            meta["_authorized_by"] = str(rec["_authorized_by"]).strip() or None
        if rec.get("_authorized_at") is not None:
            meta["_authorized_at"] = _coerce_temporal(rec["_authorized_at"], "_authorized_at")
        if meta.get("_status") == "authorized" and not meta.get("_authorized_at"):
            meta["_authorized_at"] = now()
        for key in ("_recorded_at", "_superseded_at"):
            if rec.get(key) is not None:
                _instant(rec[key])
                meta[key] = rec[key]
        if "_superseded_at" in meta and ("_recorded_at" not in meta or _instant(meta["_recorded_at"]) >= _instant(meta["_superseded_at"])):
            raise KnowledgeError("_superseded_at requires an earlier _recorded_at")
        if rec.get("_valid_from") is not None:
            meta["_valid_from"] = _coerce_temporal(rec["_valid_from"], "_valid_from")
        if rec.get("_valid_until") is not None:
            meta["_valid_until"] = _coerce_temporal(rec["_valid_until"], "_valid_until")
        if rec.get("_superseded_by") is not None:
            meta["_superseded_by"] = int(rec["_superseded_by"])
        if rec.get("_retracted_reason") is not None:
            meta["_retracted_reason"] = str(rec["_retracted_reason"]).strip() or None
        return meta

    def _insert(self, con, table, values, source_id, locator, evidence, note, extra: dict[str, Any] | None = None) -> int:
        stamp = now()
        row = {
            **values,
            "_source_id": source_id,
            "_source_locator": locator,
            "_evidence": evidence,
            "_note": note,
            "_status": "unverified",
            **(extra or {}),
            "_created_at": stamp,
            "_updated_at": stamp,
        }
        cols = ", ".join(q(k) for k in row)
        cur = con.execute(f"INSERT INTO {q(table)} ({cols}) VALUES ({', '.join('?' for _ in row)})", tuple(row.values()))
        return int(cur.lastrowid)

    def _update(self, con, table, rid, values, source_id, locator, evidence, note, extra: dict[str, Any] | None = None) -> None:
        row = dict(values)
        for k, v in (("_source_id", source_id), ("_source_locator", locator), ("_evidence", evidence), ("_note", note)):
            if v is not None:
                row[k] = v
        if extra:
            row.update(extra)
        row["_updated_at"] = now()
        sets = ", ".join(f"{q(k)} = ?" for k in row)
        con.execute(f"UPDATE {q(table)} SET {sets} WHERE id = ?", (*row.values(), rid))

    def add_records(
        self,
        entity: str,
        records: list[dict[str, Any]],
        source: Any = None,
        on_conflict: str = "update",
        create_missing_refs: bool = True,
    ) -> dict[str, Any]:
        self.svc.staging.check_write_access()
        ds = self.ds()
        term = self.entity(ds, entity)
        spec, table = term["spec"], term["spec"]["table"]
        if not records:
            raise KnowledgeError("records is empty.")
        if len(records) > MAX_RECORDS:
            raise KnowledgeError(f"At most {MAX_RECORDS} records per call.")
        if on_conflict not in ("update", "skip", "error", "flag"):
            raise KnowledgeError("on_conflict must be update, skip, error or flag.")
        cols, aliases = _column_lookup(spec["columns"])

        # Validate everything first so a bad row writes nothing.
        prepared, problems = [], []
        for i, rec in enumerate(records, 1):
            if not isinstance(rec, dict):
                problems.append(f"record {i}: expected an object")
                continue
            values, refs = {}, {}
            try:
                rec_meta = self._extract_record_meta({k: v for k, v in rec.items() if k not in ("_superseded_by", "_value_history")})
                sup_ref = self._superseded_ref(term, rec["_superseded_by"]) if rec.get("_superseded_by") is not None else None
                history = _portable_history(rec["_value_history"]) if rec.get("_value_history") is not None else None
            except (KnowledgeError, ValueError) as exc:
                problems.append(f"record {i}: {exc}")
                continue
            for key, value in rec.items():
                if key in RECORD_META_KEYS:
                    continue
                name = _resolve_col_key(key, cols, aliases)
                col = cols.get(name) if name else None
                if col is None:
                    problems.append(f"record {i}: unknown column {key!r} (columns: {', '.join(cols)}; add it with define_entity)")
                    continue
                if col["type"] == "ref":
                    refs[name] = value
                    continue
                try:
                    values[name] = coerce(value, col["type"])
                except KnowledgeError as exc:
                    problems.append(f"record {i}: {key}: {exc}")
            prepared.append((i, rec, values, refs, rec_meta, sup_ref, history))
        if problems:
            raise KnowledgeError("Nothing was saved. Fix these and call add_records again:\n- " + "\n- ".join(problems[:40]))

        result: dict[str, list[int]] = {"inserted": [], "updated": [], "unchanged": [], "skipped": []}
        flagged: list[int] = []
        conflict_ids: list[int] = []
        created_refs: dict[str, list[str]] = {}
        retired_refs: list[dict[str, Any]] = []
        stale: list[dict[str, Any]] = []
        # Successors named by _superseded_by, resolved once every row of the payload is written.
        pending: list[tuple[int, int, tuple[str, Any]]] = []
        touched = {table}
        replaced: list[dict[str, Any]] = []
        with self._write() as con:
            self._ensure_entity_columns(con, table)
            con.execute(CONFLICTS_DDL)
            batch_source = self._source_id(con, source, replaced)
            if batch_source is not None:
                touched.add(SOURCES_TABLE)
            for i, rec, values, refs, rec_meta, sup_ref, history in prepared:
                try:
                    sid = self._source_id(con, rec["_source"], replaced) if rec.get("_source") is not None else batch_source
                    for name, value in refs.items():
                        values[name] = self._resolve_ref(con, ds, cols[name], value, create_missing_refs, sid, created_refs, retired_refs)
                        touched.add(cols[name]["ref_table"])
                    found = _Found(None)
                    if rec.get("id") is not None:
                        rid = int(rec["id"])
                        if not con.execute(f"SELECT 1 FROM {q(table)} WHERE id = ?", (rid,)).fetchone():
                            raise KnowledgeError(f"no {term['name']} with id {rid}")
                    elif "_recorded_at" in rec_meta:
                        version = {**values, "_valid_from": None, "_valid_until": None, **rec_meta,
                                   "_source_id": sid, "_source_locator": rec.get("_locator"), "_evidence": rec.get("_evidence")}
                        end = version.pop("_superseded_at", None)
                        where = " AND ".join(f"{q(k)} IS ?" for k in version)
                        match = con.execute(f"SELECT id, _superseded_at FROM {q(table)} WHERE {where}", tuple(version.values())).fetchone()
                        if match:
                            if end and not match[1]:
                                con.execute(f"UPDATE {q(table)} SET _superseded_at=? WHERE id=?", (end, match[0]))
                                result["updated"].append(match[0])
                            elif end and _instant(match[1]) != _instant(end):
                                raise KnowledgeError("Conflicting superseded_at timestamps for the same source version")
                            else:
                                result["unchanged"].append(match[0])
                            continue
                        rid = None
                    elif rec_meta.get("_status") in RETIRED_STATUSES:
                        # A retired record lands on the retired row it describes, never on the current one.
                        rid = self._match_retired(con, term, values) if values else None
                    else:
                        found = self._find(con, term, values, unversioned=True) if values else _Found(None)
                        rid = found.id
                        if rid is not None and not found.current:
                            old = next(r for r in found.retired if r["id"] == rid)
                            if self._intended(rec, rec_meta, old, found.retired):
                                logger.info("add_records %s: retired id %s (%s) gets a new current record", term["name"], rid, old["_status"])
                                rid = None
                            else:
                                stale.extend(self._stale_retired(term, values, old))
                                logger.info(
                                    "add_records %s: kept retired id %s (%s) as it is; the record has no newer _valid_from or _status",
                                    term["name"], rid, old["_status"],
                                )
                                continue
                    if rid is None:
                        missing = [c for c, s in cols.items() if s.get("required") and values.get(c) is None]
                        if missing:
                            raise KnowledgeError(f"required {missing} missing")
                        extra = dict(rec_meta)
                        if history:
                            extra["_value_history"] = json.dumps(history, ensure_ascii=False, default=str)
                        rid = self._insert(con, table, values, sid, rec.get("_locator"), rec.get("_evidence"), rec.get("_note"), extra=extra)
                        result["inserted"].append(rid)
                        if sup_ref is not None:
                            pending.append((i, rid, sup_ref))
                        continue
                    if sup_ref is not None:
                        pending.append((i, rid, sup_ref))
                    if rec.get("id") is None and on_conflict == "error":
                        raise KnowledgeError(f"matches existing {term['name']} id {rid}")
                    if rec.get("id") is None and on_conflict == "skip":
                        result["skipped"].append(rid)
                        continue
                    current = dict(con.execute(f"SELECT * FROM {q(table)} WHERE id = ?", (rid,)).fetchone())
                    changes = {k: v for k, v in values.items() if current.get(k) != v}
                    blocked: list[dict[str, Any]] = []
                    if (
                        changes and rec.get("id") is None and on_conflict == "update" and found.id == rid
                        and not self._intended(rec, rec_meta, current, found.retired)
                    ):
                        blocked = self._stale_current(con, term, current, changes, found.retired)
                        for s in blocked:
                            changes.pop(s["field"], None)
                        stale.extend(blocked)
                    meta_updates = {k: v for k, v in rec_meta.items() if current.get(k) != v}
                    merged_history = _merge_history(current.get("_value_history"), history) if history else None
                    if merged_history is not None:
                        meta_updates["_value_history"] = merged_history
                    meta_changed = (
                        any(rec.get(k) is not None for k in ("_locator", "_evidence", "_note"))
                        or (sid is not None and current.get("_source_id") != sid)
                        or bool(meta_updates)
                    )
                    if blocked and not changes and not meta_updates:
                        # The record only repeats older values: its source must not replace the current one's.
                        continue
                    if rec.get("id") is None and on_conflict == "flag":
                        if not changes:
                            result["unchanged"].append(rid)
                            continue
                        existing_vals = {k: current.get(k) for k in changes}
                        cur = con.execute(
                            f"""
                            INSERT INTO {CONFLICTS_TABLE} (
                                entity, table_name, record_id, field_name, status,
                                existing_values, incoming_values,
                                existing_source_id, incoming_source_id,
                                existing_locator, incoming_locator,
                                existing_evidence, incoming_evidence,
                                note, created_at
                            ) VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                term["name"],
                                table,
                                rid,
                                ",".join(sorted(changes)),
                                json.dumps(existing_vals, ensure_ascii=False, default=str),
                                json.dumps(changes, ensure_ascii=False, default=str),
                                current.get("_source_id"),
                                sid,
                                current.get("_source_locator"),
                                rec.get("_locator"),
                                current.get("_evidence"),
                                rec.get("_evidence"),
                                rec.get("_note"),
                                now(),
                            ),
                        )
                        cid = int(cur.lastrowid)
                        con.execute(
                            f"UPDATE {q(table)} SET _status = 'disputed', _updated_at = ? WHERE id = ?",
                            (now(), rid),
                        )
                        flagged.append(rid)
                        conflict_ids.append(cid)
                        touched.add(CONFLICTS_TABLE)
                        continue
                    if not changes and not meta_changed:
                        result["unchanged"].append(rid)
                        continue
                    extra_update = dict(meta_updates)
                    if changes:
                        prev_vals = {k: current.get(k) for k in changes}
                        extra_update["_value_history"] = _append_history(
                            extra_update.get("_value_history") or current.get("_value_history"),
                            {
                                "at": now(),
                                "action": "update",
                                "previous_values": prev_vals,
                                "source_id": current.get("_source_id"),
                                "locator": current.get("_source_locator"),
                                "evidence": current.get("_evidence"),
                            },
                        )
                    self._update(con, table, rid, changes, sid, rec.get("_locator"), rec.get("_evidence"), rec.get("_note"), extra=extra_update)
                    result["updated"].append(rid)
                except (KnowledgeError, sqlite3.Error) as exc:
                    raise KnowledgeError(f"Nothing was saved. record {i}: {exc}") from exc
            # Second pass: a successor may come after the row it replaces in the same payload.
            for i, rid, ref in pending:
                try:
                    target = self._resolve_superseded(con, term, ref, rid)
                except (KnowledgeError, sqlite3.Error) as exc:
                    raise KnowledgeError(f"Nothing was saved. record {i}: {exc}") from exc
                row = con.execute(f"SELECT _superseded_by FROM {q(table)} WHERE id = ?", (rid,)).fetchone()
                if row is not None and row[0] != target:
                    con.execute(f"UPDATE {q(table)} SET _superseded_by = ?, _updated_at = ? WHERE id = ?", (target, now(), rid))
                    if rid in result["unchanged"]:
                        result["unchanged"].remove(rid)
                        result["updated"].append(rid)
        self._refresh(ds, tuple(touched))
        log_counts = {k: len(v) for k, v in result.items()}
        if flagged:
            log_counts["flagged"] = len(flagged)
        if stale:
            log_counts["stale"] = len(stale)
            logger.info("add_records %s: %d older values kept out of current records", term["name"], len(stale))
        self.store.log("knowledge_records", term["id"], "add", log_counts)
        self.index.sync()
        out: dict[str, Any] = {
            "entity": term["name"],
            "table": table,
            **{k: v for k, v in result.items()},
            "created_references": created_refs,
            "source_id": batch_source,
            **({"originals_replaced": replaced} if replaced else {}),
            "total_records": self._count(table),
        }
        if flagged or on_conflict == "flag":
            out["flagged"] = flagged
            out["conflict_ids"] = conflict_ids
        if stale:
            out["stale"] = stale
        if retired_refs:
            out["retired_references"] = retired_refs
        return out

    @staticmethod
    def _intended(rec: dict[str, Any], rec_meta: dict[str, Any], row: dict[str, Any], retired: Iterable[dict[str, Any]]) -> bool:
        """Whether a record means to change *row* even back to an older value: it states _status, or a
        _valid_from later than the row's own (else the end of the version it replaced, else its last write)."""
        if rec.get("_status") is not None:
            return True
        incoming = rec_meta.get("_valid_from")
        if not incoming:
            return False
        base = row.get("_valid_from") or max((r.get("_valid_until") or "" for r in retired), default="") or row.get("_updated_at") or ""
        return str(incoming) > str(base)

    def _stale_current(
        self, con: sqlite3.Connection, term: dict[str, Any], current: dict[str, Any], changes: dict[str, Any],
        retired: Iterable[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Fields of *changes* whose incoming value this record already left behind: the value of a
        superseded or retracted row with the same keys or one replaced by it, or a previous value in its
        own history. Checked newest first, so the same input always gives the same answer."""
        table = term["spec"]["table"]
        olds = {r["id"]: r for r in retired}
        for r in con.execute(f"SELECT * FROM {q(table)} WHERE _superseded_by = ?", (current["id"],)):
            if r["_status"] in RETIRED_STATUSES:
                olds.setdefault(r["id"], dict(r))
        older = sorted(olds.values(), key=lambda r: -r["id"])
        history = [e for e in reversed(_parse_history(current.get("_value_history"))) if isinstance(e.get("previous_values"), dict)]
        out: list[dict[str, Any]] = []
        for field in sorted(changes):
            incoming = changes[field]
            if incoming is None:
                continue
            hit = next((r for r in older if r.get(field) is not None and _same_value(r[field], incoming)), None)
            from_history = hit is None and any(
                field in e["previous_values"] and _same_value(e["previous_values"][field], incoming) for e in history
            )
            if hit is None and not from_history:
                continue
            out.append({
                "entity": term["name"], "id": current["id"], "field": field, "incoming": incoming,
                "current": current.get(field),
                "retired_id": hit["id"] if hit else None,
                "retired_status": hit["_status"] if hit else None,
                "retracted_reason": hit.get("_retracted_reason") if hit else None,
            })
            logger.info(
                "add_records %s: kept id %s %s=%r; incoming %r is %s",
                term["name"], current["id"], field, current.get(field), incoming,
                f"the value of {hit['_status']} id {hit['id']}" if hit else "a previous value in its history",
            )
        return out

    @staticmethod
    def _stale_retired(term: dict[str, Any], values: dict[str, Any], old: dict[str, Any]) -> list[dict[str, Any]]:
        """Stale entries for a record whose keys match only a retired row that no current row replaced."""
        keys = set(term["spec"].get("keys") or [])
        fields = sorted(k for k in values if k not in keys) or [None]
        return [
            {
                "entity": term["name"], "id": None, "field": f, "incoming": values.get(f) if f else None,
                "current": None, "retired_id": old["id"], "retired_status": old["_status"],
                "retracted_reason": old.get("_retracted_reason"),
            }
            for f in fields
        ]

    def edit_records(self, entity: str, action: str, ids: list[int], values: dict[str, Any] | None = None, source: Any = None) -> dict[str, Any]:
        self.svc.staging.check_write_access()
        ds = self.ds()
        term = self.entity(ds, entity)
        spec, table = term["spec"], term["spec"]["table"]
        if not ids:
            raise KnowledgeError("ids is empty; find them with run_sql or search first.")
        ids = [int(i) for i in ids][:MAX_RECORDS]
        marks = ",".join("?" for _ in ids)
        replaced: list[dict[str, Any]] = []
        with self._write() as con:
            self._ensure_entity_columns(con, table)
            found = {r[0] for r in con.execute(f"SELECT id FROM {q(table)} WHERE id IN ({marks})", ids)}
            missing = [i for i in ids if i not in found]
            if missing:
                raise KnowledgeError(f"No {term['name']} records with ids {missing}.")
            if action == "delete":
                blockers = []
                for other in self.store.terms(ds["id"]):
                    ospec = other.get("spec")
                    for c in (ospec or {}).get("columns", []):
                        if c.get("ref_table") == table:
                            n = con.execute(f"SELECT COUNT(*) FROM {q(ospec['table'])} WHERE {q(c['name'])} IN ({marks})", ids).fetchone()[0]
                            if n:
                                blockers.append(f"{n} {other['name']} record(s) via {c['name']}")
                if blockers:
                    raise KnowledgeError("Not deleted; still referenced by " + ", ".join(blockers) + ". Update or delete those first.")
                con.execute(f"DELETE FROM {q(table)} WHERE id IN ({marks})", ids)
                touched = {table}
                result: dict[str, Any] = {"deleted": ids}
            elif action == "update":
                if not values:
                    raise KnowledgeError("update needs values.")
                cols, aliases = _column_lookup(spec["columns"])
                sid = self._source_id(con, source, replaced)
                created: dict[str, list[str]] = {}
                clean: dict[str, Any] = {}
                touched = {table}
                meta_updates = self._extract_record_meta(values)
                for key, value in values.items():
                    if key in RECORD_META_KEYS:
                        continue
                    name = _resolve_col_key(key, cols, aliases)
                    col = cols.get(name) if name else None
                    if col is None:
                        raise KnowledgeError(f"{term['name']} has no column {key!r}.")
                    if col["type"] == "ref":
                        clean[name] = self._resolve_ref(con, ds, col, value, True, sid, created)
                        touched.add(col["ref_table"])
                    else:
                        clean[name] = coerce(value, col["type"])
                for rid in ids:
                    current = dict(con.execute(f"SELECT * FROM {q(table)} WHERE id = ?", (rid,)).fetchone())
                    extra = dict(meta_updates)
                    changed_cols = {k: current.get(k) for k, v in clean.items() if current.get(k) != v}
                    if changed_cols:
                        extra["_value_history"] = _append_history(
                            current.get("_value_history"),
                            {
                                "at": now(),
                                "action": "update",
                                "previous_values": changed_cols,
                                "source_id": current.get("_source_id"),
                                "locator": current.get("_source_locator"),
                                "evidence": current.get("_evidence"),
                            },
                        )
                    self._update(con, table, rid, clean, sid, values.get("_locator"), values.get("_evidence"), values.get("_note"), extra=extra)
                result = {"updated": ids, "created_references": created}
            elif action == "authorize":
                vals = values or {}
                by = str(vals.get("_authorized_by") or vals.get("authorized_by") or "user").strip()
                at = _coerce_temporal(vals.get("_authorized_at") or vals.get("authorized_at"), "_authorized_at") or now()
                touched = {table}
                for rid in ids:
                    current = dict(con.execute(f"SELECT * FROM {q(table)} WHERE id = ?", (rid,)).fetchone())
                    hist = _append_history(
                        current.get("_value_history"),
                        {"at": at, "action": "authorize", "previous_status": current.get("_status"), "by": by},
                    )
                    con.execute(
                        f"UPDATE {q(table)} SET _status = 'authorized', _authorized_by = ?, _authorized_at = ?, _value_history = ?, _updated_at = ? WHERE id = ?",
                        (by, at, hist, now(), rid),
                    )
                result = {"authorized": ids, "authorized_by": by, "authorized_at": at}
            elif action == "retract":
                vals = values or {}
                reason = str(vals.get("_retracted_reason") or vals.get("retracted_reason") or vals.get("reason") or "").strip()
                if not reason:
                    raise KnowledgeError("retract requires a retracted_reason (or reason) in values.")
                valid_until = _coerce_temporal(vals.get("_valid_until") or vals.get("valid_until"), "_valid_until")
                touched = {table}
                user_cols = [c["name"] for c in spec["columns"]]
                for rid in ids:
                    current = dict(con.execute(f"SELECT * FROM {q(table)} WHERE id = ?", (rid,)).fetchone())
                    hist = _append_history(
                        current.get("_value_history"),
                        {
                            "at": now(),
                            "action": "retract",
                            "previous_status": current.get("_status"),
                            "previous_values": {c: current.get(c) for c in user_cols},
                            "reason": reason,
                        },
                    )
                    upd = {
                        "_status": "retracted",
                        "_retracted_reason": reason,
                        "_value_history": hist,
                        "_updated_at": now(),
                    }
                    if valid_until is not None:
                        upd["_valid_until"] = valid_until
                    sets = ", ".join(f"{q(k)} = ?" for k in upd)
                    con.execute(f"UPDATE {q(table)} SET {sets} WHERE id = ?", (*upd.values(), rid))
                result = {"retracted": ids, "retracted_reason": reason}
            elif action == "supersede":
                vals = values or {}
                cols, aliases = _column_lookup(spec["columns"])
                user_cols = [c["name"] for c in spec["columns"]]
                touched = {table}
                explicit_target = vals.get("_superseded_by") if vals.get("_superseded_by") is not None else vals.get("superseded_by")
                if explicit_target is not None:
                    target_id = int(explicit_target)
                    if not con.execute(f"SELECT 1 FROM {q(table)} WHERE id = ?", (target_id,)).fetchone():
                        raise KnowledgeError(f"No {term['name']} record with id {target_id} to supersede with.")
                    valid_until = _coerce_temporal(vals.get("_valid_until") or vals.get("valid_until"), "_valid_until")
                    for rid in ids:
                        current = dict(con.execute(f"SELECT * FROM {q(table)} WHERE id = ?", (rid,)).fetchone())
                        hist = _append_history(
                            current.get("_value_history"),
                            {
                                "at": now(),
                                "action": "supersede",
                                "superseded_by": target_id,
                                "previous_status": current.get("_status"),
                                "previous_values": {c: current.get(c) for c in user_cols},
                            },
                        )
                        upd: dict[str, Any] = {
                            "_status": "superseded",
                            "_superseded_by": target_id,
                            "_value_history": hist,
                            "_updated_at": now(),
                        }
                        if valid_until is not None:
                            upd["_valid_until"] = valid_until
                        sets = ", ".join(f"{q(k)} = ?" for k in upd)
                        con.execute(f"UPDATE {q(table)} SET {sets} WHERE id = ?", (*upd.values(), rid))
                    result = {"superseded": ids, "superseded_by": target_id}
                else:
                    if not vals:
                        raise KnowledgeError("supersede needs either superseded_by or new field values in values.")
                    sid = self._source_id(con, source, replaced)
                    if sid is not None:
                        touched.add(SOURCES_TABLE)
                    created = {}
                    new_fields: dict[str, Any] = {}
                    new_meta = self._extract_record_meta(vals)
                    for key, value in vals.items():
                        if key in RECORD_META_KEYS or key in ("valid_from", "valid_until", "superseded_by", "retracted_reason"):
                            continue
                        name = _resolve_col_key(key, cols, aliases)
                        col = cols.get(name) if name else None
                        if col is None:
                            raise KnowledgeError(f"{term['name']} has no column {key!r}.")
                        if col["type"] == "ref":
                            new_fields[name] = self._resolve_ref(con, ds, col, value, True, sid, created)
                            touched.add(col["ref_table"])
                        else:
                            new_fields[name] = coerce(value, col["type"])
                    if "valid_from" in vals and "_valid_from" not in new_meta:
                        new_meta["_valid_from"] = _coerce_temporal(vals["valid_from"], "valid_from")
                    if "valid_until" in vals and "_valid_until" not in new_meta:
                        new_meta["_valid_until"] = _coerce_temporal(vals["valid_until"], "valid_until")
                    new_ids: list[int] = []
                    for rid in ids:
                        current = dict(con.execute(f"SELECT * FROM {q(table)} WHERE id = ?", (rid,)).fetchone())
                        merged_vals = {c: current.get(c) for c in user_cols}
                        merged_vals.update(new_fields)
                        new_sid = sid if sid is not None else current.get("_source_id")
                        new_rid = self._insert(
                            con,
                            table,
                            merged_vals,
                            new_sid,
                            vals.get("_locator"),
                            vals.get("_evidence"),
                            vals.get("_note"),
                            extra=new_meta,
                        )
                        new_ids.append(new_rid)
                        old_valid_until = new_meta.get("_valid_from") or now()
                        hist = _append_history(
                            current.get("_value_history"),
                            {
                                "at": now(),
                                "action": "supersede",
                                "superseded_by": new_rid,
                                "previous_status": current.get("_status"),
                                "previous_values": {c: current.get(c) for c in user_cols},
                            },
                        )
                        con.execute(
                            f"UPDATE {q(table)} SET _status = 'superseded', _superseded_by = ?, _valid_until = COALESCE(_valid_until, ?), _value_history = ?, _updated_at = ? WHERE id = ?",
                            (new_rid, old_valid_until, hist, now(), rid),
                        )
                    result = {"superseded": ids, "created_ids": new_ids, "created_references": created}
            else:
                raise KnowledgeError("action must be update, delete, authorize, supersede or retract.")
        self._refresh(ds, tuple(touched))
        self.store.log("knowledge_records", term["id"], action, {"ids": ids})
        self.index.sync()
        if replaced:
            result["originals_replaced"] = replaced
        return {"entity": term["name"], **result, "total_records": self._count(table)}

    # ------------------------------------------------------------ conflicts
    def verify_source_authority(
        self,
        source_id: int,
        verified_authority: str,
        verified_by: str,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Admin/reviewer verification of a source's authority grade, separate from the ingestor's claim."""
        ds = self.ds(create=False)
        if ds is None or not self.path.exists():
            raise KnowledgeError("The knowledge store is empty.")
        norm = _normalize_authority(verified_authority)
        if not norm:
            raise KnowledgeError("verified_authority is required.")
        reviewer = (verified_by or "").strip()
        if not reviewer:
            raise KnowledgeError("verified_by is required.")
        ts = now()
        with self._write() as con:
            self._ensure_source_columns(con)
            row = con.execute(
                f"SELECT id, title, authority, claimed_authority FROM {SOURCES_TABLE} WHERE id = ?",
                (int(source_id),),
            ).fetchone()
            if not row:
                raise KnowledgeError(f"No source with id {source_id}.")
            claimed = row["claimed_authority"] or row["authority"]
            con.execute(
                f"UPDATE {SOURCES_TABLE} SET verified_authority = ?, authority_verified_by = ?, authority_verified_at = ? WHERE id = ?",
                (norm, reviewer, ts, int(source_id)),
            )
        claimed_score = _authority_score(claimed)
        verified_score = _authority_score(norm)
        mismatch = bool(
            claimed_score is not None and verified_score is not None and claimed_score > verified_score
        )
        self.store.log(
            "source_authority",
            str(source_id),
            "verify",
            {
                "claimed_authority": claimed,
                "verified_authority": norm,
                "verified_by": reviewer,
                "authority_mismatch": mismatch,
                "note": note,
            },
        )
        return {
            "source_id": int(source_id),
            "title": row["title"],
            "claimed_authority": claimed,
            "verified_authority": norm,
            "verified_by": reviewer,
            "verified_at": ts,
            "authority_mismatch": mismatch,
            **({"note": note} if note else {}),
        }

    def _source_meta(self, con: sqlite3.Connection, source_id: int | None) -> dict[str, Any]:
        if source_id is None:
            return {
                "source_id": None,
                "source_title": None,
                "source_tags": [],
                "source_authority": None,
                "claimed_authority": None,
                "verified_authority": None,
                "authority_verified_by": None,
                "authority_verified_at": None,
                "authority_mismatch": False,
            }
        self._ensure_source_columns(con)
        row = con.execute(
            f"SELECT id, title, tags, authority, claimed_authority, verified_authority, authority_verified_by, authority_verified_at "
            f"FROM {SOURCES_TABLE} WHERE id = ?",
            (source_id,),
        ).fetchone()
        if not row:
            return {
                "source_id": source_id,
                "source_title": None,
                "source_tags": [],
                "source_authority": None,
                "claimed_authority": None,
                "verified_authority": None,
                "authority_verified_by": None,
                "authority_verified_at": None,
                "authority_mismatch": False,
            }
        claimed = row["claimed_authority"] or row["authority"]
        verified = row["verified_authority"]
        c_score = _authority_score(claimed)
        v_score = _authority_score(verified)
        mismatch = bool(c_score is not None and v_score is not None and c_score > v_score)
        return {
            "source_id": row["id"],
            "source_title": row["title"],
            "source_tags": _parse_tags(row["tags"]),
            "source_authority": verified or claimed,
            "claimed_authority": claimed,
            "verified_authority": verified,
            "authority_verified_by": row["authority_verified_by"],
            "authority_verified_at": row["authority_verified_at"],
            "authority_mismatch": mismatch,
        }

    def _format_conflict(self, con: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        r = dict(row)
        existing_src = self._source_meta(con, r.get("existing_source_id"))
        incoming_src = self._source_meta(con, r.get("incoming_source_id"))
        try:
            existing_vals = json.loads(r["existing_values"])
        except (TypeError, ValueError):
            existing_vals = r["existing_values"]
        try:
            incoming_vals = json.loads(r["incoming_values"])
        except (TypeError, ValueError):
            incoming_vals = r["incoming_values"]
        fields = [f for f in (r.get("field_name") or "").split(",") if f]
        return {
            "id": r["id"],
            "entity": r["entity"],
            "table_name": r["table_name"],
            "record_id": r["record_id"],
            "fields": fields,
            "status": r["status"],
            "existing": {
                "values": existing_vals,
                **existing_src,
                "locator": r.get("existing_locator"),
                "evidence": r.get("existing_evidence"),
            },
            "incoming": {
                "values": incoming_vals,
                **incoming_src,
                "locator": r.get("incoming_locator"),
                "evidence": r.get("incoming_evidence"),
            },
            "resolution": r.get("resolution"),
            "resolution_policy": r.get("resolution_policy"),
            "resolved_by": r.get("resolved_by"),
            "resolved_at": r.get("resolved_at"),
            "note": r.get("note"),
            "created_at": r["created_at"],
        }

    def list_conflicts(
        self,
        entity: str | None = None,
        status: str = "open",
        record_id: int | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        ds = self.ds(create=False)
        if ds is None or not self.path.exists():
            return {"conflicts": [], "total": 0, "open_count": 0}
        if status not in ("open", "resolved", "dismissed", "all"):
            raise KnowledgeError("status must be open, resolved, dismissed or all.")
        limit = max(1, min(int(limit or 50), 500))
        where, params = [], []
        if entity:
            t = self._find_term(ds, entity)
            ent_name = t["name"] if t else entity
            where.append("lower(entity) = lower(?)")
            params.append(ent_name)
        if status != "all":
            where.append("status = ?")
            params.append(status)
        if record_id is not None:
            where.append("record_id = ?")
            params.append(int(record_id))
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        with self._write() as con:
            con.execute(CONFLICTS_DDL)
            rows = con.execute(
                f"SELECT * FROM {CONFLICTS_TABLE}{clause} ORDER BY id ASC LIMIT ?",
                (*params, limit),
            ).fetchall()
            total = con.execute(f"SELECT COUNT(*) FROM {CONFLICTS_TABLE}{clause}", params).fetchone()[0]
            open_count = con.execute(f"SELECT COUNT(*) FROM {CONFLICTS_TABLE} WHERE status = 'open'").fetchone()[0]
            items = [self._format_conflict(con, r) for r in rows]
        return {"conflicts": items, "total": total, "open_count": open_count}

    def _rank_source_side(
        self,
        src: dict[str, Any],
        tag_priority: list[str] | None,
        use_authority: bool,
        require_verified_authority: bool = False,
    ) -> tuple[int, int, float]:
        """Higher tuple wins: (tag_rank, verified_flag, authority_score).

        Admin-verified authority always takes precedence over an unverified ingestor claim.
        """
        tag_rank = -1
        if tag_priority:
            src_tags = _tag_tokens(src.get("source_tags"))
            n = len(tag_priority)
            for idx, ptag in enumerate(tag_priority):
                if ptag.strip().casefold() in src_tags:
                    tag_rank = n - idx
                    break
        verified_flag = 0
        auth_score = -1.0
        if use_authority:
            if src.get("verified_authority"):
                verified_flag = 1
                sc = _authority_score(src.get("verified_authority"))
                if sc is not None:
                    auth_score = sc
            elif not require_verified_authority:
                sc = _authority_score(src.get("claimed_authority") or src.get("source_authority"))
                if sc is not None:
                    auth_score = sc
        return (tag_rank, verified_flag, auth_score)

    def audit_rules(self, entity: str | None = None) -> dict[str, Any]:
        """Classify ontology rules into enforced vs stored_only and report violating rows."""
        ds = self.ds(create=False)
        if ds is None or not self.path.exists():
            return {"entities": [], "enforced_rules": [], "stored_only_rules": [], "violating_rows": []}
        terms = self.store.terms(ds["id"])
        entity_terms = [t for t in terms if t.get("kind") == "entity" and isinstance(t.get("spec"), dict)]
        if entity:
            entity_terms = [t for t in entity_terms if t["name"].casefold() == entity.casefold()]
        enforced_all: list[dict[str, Any]] = []
        stored_only_all: list[dict[str, Any]] = []
        violations_all: list[dict[str, Any]] = []
        per_entity: list[dict[str, Any]] = []

        STORED_ONLY_KEYS = ("subclass_of", "disjoint_with", "cardinality", "unit", "iri", "same_as")

        with self._write() as con:
            for t in entity_terms:
                spec = t["spec"]
                table = spec.get("table")
                if not table:
                    continue
                ent_enforced: list[dict[str, Any]] = []
                ent_stored: list[dict[str, Any]] = []
                ent_violations: list[dict[str, Any]] = []

                ont = t.get("ontology") if isinstance(t.get("ontology"), dict) else {}
                for k in STORED_ONLY_KEYS:
                    if ont.get(k) not in (None, "", []):
                        ent_stored.append({"entity": t["name"], "scope": "type", "rule": k, "value": ont[k]})
                if ont.get("enum"):
                    ent_stored.append({"entity": t["name"], "scope": "type", "rule": "enum", "value": ont["enum"]})
                rules = ont.get("constraints")
                if isinstance(rules, list):  # how the source table is partitioned says nothing a row could break
                    rules = [c for c in rules if not (isinstance(c, dict) and c.get("kind") == "partition_key")]
                if rules:
                    ent_stored.append({"entity": t["name"], "scope": "type", "rule": "constraints", "value": rules})

                table_exists = bool(
                    con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
                )
                rows = [dict(r) for r in con.execute(f"SELECT * FROM {q(table)}").fetchall()] if table_exists else []

                for col in spec.get("columns", []):
                    cname = col["name"]
                    if col.get("required"):
                        ent_enforced.append({"entity": t["name"], "column": cname, "rule": "required", "value": True})
                        for r in rows:
                            if r.get(cname) in (None, ""):
                                ent_violations.append({"entity": t["name"], "table": table, "row_id": r.get("id"), "column": cname, "rule": "required", "value": r.get(cname), "expected": "non-empty"})
                    enum_vals = col.get("enum") or col.get("enum_values")
                    if enum_vals:
                        ent_enforced.append({"entity": t["name"], "column": cname, "rule": "enum", "value": list(enum_vals)})
                        allowed_set = {str(v) for v in enum_vals}
                        for r in rows:
                            val = r.get(cname)
                            if val is not None and str(val) not in allowed_set:
                                ent_violations.append({"entity": t["name"], "table": table, "row_id": r.get("id"), "column": cname, "rule": "enum", "value": val, "expected": list(enum_vals)})
                    cons = col.get("constraints")
                    if cons:
                        cons_list = cons if isinstance(cons, list) else [cons]
                        for citem in cons_list:
                            pat = _constraint_pattern(citem)
                            rx = compile_pattern(pat) if pat is not None else None
                            if rx is not None:
                                ent_enforced.append({"entity": t["name"], "column": cname, "rule": "pattern", "value": pat})
                                for r in rows:
                                    val = r.get(cname)
                                    if val is not None and not rx.search(str(val)):
                                        ent_violations.append({"entity": t["name"], "table": table, "row_id": r.get("id"), "column": cname, "rule": "pattern", "value": val, "expected": pat})
                            elif pat is not None:
                                # Like Ontology Anything, a pattern this engine cannot compile is skipped, not fatal.
                                ent_stored.append({"entity": t["name"], "column": cname, "rule": "pattern", "value": pat, "reason": "pattern_not_supported"})
                            else:
                                ent_stored.append({"entity": t["name"], "column": cname, "rule": "constraints", "value": citem})
                    for k in STORED_ONLY_KEYS:
                        if col.get(k) not in (None, "", []):
                            ent_stored.append({"entity": t["name"], "column": cname, "rule": k, "value": col[k]})

                enforced_all.extend(ent_enforced)
                stored_only_all.extend(ent_stored)
                violations_all.extend(ent_violations)
                per_entity.append({
                    "entity": t["name"],
                    "table": table,
                    "enforced_rules": ent_enforced,
                    "stored_only_rules": ent_stored,
                    "violating_rows": ent_violations,
                })
        return {
            "entities": per_entity,
            "enforced_rules": enforced_all,
            "stored_only_rules": stored_only_all,
            "violating_rows": violations_all,
        }

    def approval_and_conflict_history(
        self,
        entity: str | None = None,
        record_id: int | None = None,
    ) -> dict[str, Any]:
        """Return full approval status history and conflict resolution history."""
        conflicts = self.list_conflicts(entity=entity, status="all", record_id=record_id, limit=500)
        changelog = self.store.all(
            "SELECT * FROM changelog WHERE entity_type IN ('source_authority', 'knowledge_records', 'conflict', 'term') ORDER BY seq ASC"
        )
        return {
            "conflicts": conflicts["conflicts"],
            "open_conflicts": conflicts["open_count"],
            "audit_events": changelog,
        }

    def resolve_conflict(
        self,
        conflict_id: int | None = None,
        decision: str = "policy",
        tag_priority: list[str] | None = None,
        use_authority: bool = True,
        custom_values: dict[str, Any] | None = None,
        resolved_by: str | None = None,
        authorize: bool = False,
        note: str | None = None,
        entity: str | None = None,
        require_verified_authority: bool = False,
    ) -> dict[str, Any]:
        ds = self.ds(create=False)
        if ds is None or not self.path.exists():
            raise KnowledgeError("The knowledge store is empty.")
        if decision not in ("policy", "keep_existing", "accept_incoming", "custom", "dismiss"):
            raise KnowledgeError("decision must be policy, keep_existing, accept_incoming, custom or dismiss.")
        if decision == "custom" and not custom_values:
            raise KnowledgeError("decision='custom' requires custom_values.")
        if conflict_id is None and decision != "policy":
            raise KnowledgeError("Pass conflict_id for manual decisions (keep_existing, accept_incoming, custom, dismiss).")

        touched: set[str] = {CONFLICTS_TABLE}
        resolved_items: list[dict[str, Any]] = []
        unresolved_ties: list[dict[str, Any]] = []
        stamp = now()
        actor = (resolved_by or ("policy" if decision == "policy" else "reviewer")).strip()

        with self._write() as con:
            con.execute(CONFLICTS_DDL)
            if conflict_id is not None:
                row = con.execute(f"SELECT * FROM {CONFLICTS_TABLE} WHERE id = ?", (int(conflict_id),)).fetchone()
                if row is None:
                    raise KnowledgeError(f"No conflict with id {conflict_id}.")
                targets = [row]
            else:
                where = ["status = 'open'"]
                params: list[Any] = []
                if entity:
                    t = self._find_term(ds, entity)
                    where.append("lower(entity) = lower(?)")
                    params.append(t["name"] if t else entity)
                targets = con.execute(
                    f"SELECT * FROM {CONFLICTS_TABLE} WHERE {' AND '.join(where)} ORDER BY id ASC",
                    params,
                ).fetchall()

            for row in targets:
                cid = int(row["id"])
                table = row["table_name"]
                rid = int(row["record_id"])
                self._ensure_entity_columns(con, table)
                touched.add(table)
                current_row = con.execute(f"SELECT * FROM {q(table)} WHERE id = ?", (rid,)).fetchone()
                if current_row is None:
                    raise KnowledgeError(f"Record {row['entity']} id {rid} no longer exists.")
                current = dict(current_row)
                incoming_vals = json.loads(row["incoming_values"])

                chosen = decision
                policy_desc = None
                if decision == "policy":
                    ex_meta = self._source_meta(con, row["existing_source_id"])
                    in_meta = self._source_meta(con, row["incoming_source_id"])
                    ex_rank = self._rank_source_side(ex_meta, tag_priority, use_authority, require_verified_authority=require_verified_authority)
                    in_rank = self._rank_source_side(in_meta, tag_priority, use_authority, require_verified_authority=require_verified_authority)
                    policy_desc = json.dumps(
                        {"tag_priority": tag_priority or [], "use_authority": use_authority, "existing_rank": ex_rank, "incoming_rank": in_rank},
                        ensure_ascii=False,
                    )
                    if in_rank > ex_rank:
                        chosen = "accept_incoming"
                    elif ex_rank > in_rank:
                        chosen = "keep_existing"
                    else:
                        unresolved_ties.append({
                            "conflict_id": cid,
                            "entity": row["entity"],
                            "record_id": rid,
                            "reason": "Tie between existing and incoming source priority; manual review required.",
                        })
                        continue

                new_status_val = "dismissed" if chosen == "dismiss" else "resolved"
                if chosen == "accept_incoming":
                    prev_vals = {k: current.get(k) for k in incoming_vals}
                    hist = _append_history(
                        current.get("_value_history"),
                        {
                            "at": stamp,
                            "action": "resolve_conflict",
                            "conflict_id": cid,
                            "resolution": chosen,
                            "previous_values": prev_vals,
                            "source_id": current.get("_source_id"),
                            "locator": current.get("_source_locator"),
                            "evidence": current.get("_evidence"),
                            "by": actor,
                        },
                    )
                    self._update(
                        con,
                        table,
                        rid,
                        incoming_vals,
                        row["incoming_source_id"],
                        row["incoming_locator"],
                        row["incoming_evidence"],
                        note,
                        extra={"_value_history": hist},
                    )
                elif chosen == "custom":
                    term = self.entity(ds, row["entity"])
                    cols, aliases = _column_lookup(term["spec"]["columns"])
                    coerced: dict[str, Any] = {}
                    for k, v in (custom_values or {}).items():
                        cname = _resolve_col_key(k, cols, aliases)
                        col = cols.get(cname) if cname else None
                        if col is None:
                            raise KnowledgeError(f"{term['name']} has no column {k!r}.")
                        coerced[cname] = coerce(v, col["type"]) if col["type"] != "ref" else int(v)
                    prev_vals = {k: current.get(k) for k in coerced}
                    hist = _append_history(
                        current.get("_value_history"),
                        {
                            "at": stamp,
                            "action": "resolve_conflict",
                            "conflict_id": cid,
                            "resolution": chosen,
                            "previous_values": prev_vals,
                            "source_id": current.get("_source_id"),
                            "by": actor,
                        },
                    )
                    self._update(con, table, rid, coerced, None, None, None, note, extra={"_value_history": hist})

                con.execute(
                    f"""
                    UPDATE {CONFLICTS_TABLE}
                    SET status = ?, resolution = ?, resolution_policy = ?, resolved_by = ?, resolved_at = ?, note = COALESCE(?, note)
                    WHERE id = ?
                    """,
                    (new_status_val, chosen, policy_desc, actor, stamp, note, cid),
                )

                remaining = con.execute(
                    f"SELECT COUNT(*) FROM {CONFLICTS_TABLE} WHERE table_name = ? AND record_id = ? AND status = 'open'",
                    (table, rid),
                ).fetchone()[0]
                if remaining == 0:
                    if authorize:
                        con.execute(
                            f"UPDATE {q(table)} SET _status = 'authorized', _authorized_by = ?, _authorized_at = ?, _updated_at = ? WHERE id = ?",
                            (actor, stamp, stamp, rid),
                        )
                        rec_status = "authorized"
                    else:
                        con.execute(
                            f"UPDATE {q(table)} SET _status = 'unverified', _updated_at = ? WHERE id = ? AND _status = 'disputed'",
                            (stamp, rid),
                        )
                        rec_status = "unverified"
                else:
                    rec_status = "disputed"

                resolved_items.append({
                    "conflict_id": cid,
                    "entity": row["entity"],
                    "record_id": rid,
                    "resolution": chosen,
                    "record_status": rec_status,
                    "resolved_by": actor,
                    "resolved_at": stamp,
                })

        self._refresh(ds, tuple(touched))
        self.store.log("conflicts", str(conflict_id) if conflict_id is not None else (entity or "all"), "resolve", {"resolved": len(resolved_items), "ties": len(unresolved_ties)})
        self.index.sync()
        return {
            "resolved": resolved_items,
            "resolved_count": len(resolved_items),
            "unresolved_ties": unresolved_ties,
        }

    # ------------------------------------------------------------- concepts
    def save_concept(
        self,
        name: str,
        description: str | None = None,
        body: str | None = None,
        append_body: str | None = None,
        synonyms: list[str] | None = None,
        relations: list[dict[str, Any]] | None = None,
        remove_relations: list[dict[str, Any]] | None = None,
        source: Any = None,
        locator: str | None = None,
        evidence: str | None = None,
        status: str | None = None,
        datasource: str | None = None,
        ontology: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ds = self.svc.ds(datasource) if datasource else self.ds()
        label = clean_label(name)
        if not label:
            raise KnowledgeError("Give the concept a name.")
        ontology_meta(ontology)  # fail before anything is written
        if status and status not in ("draft", "certified", "deprecated"):
            raise KnowledgeError("status must be draft, certified or deprecated.")
        rels = []
        for r in relations or []:
            rel = to_ident(r.get("relation") or "")
            if not _RELATION.match(rel):
                raise KnowledgeError(f"relation {r.get('relation')!r} must be a short snake_case verb such as {', '.join(SUGGESTED_RELATIONS[:6])}.")
            if not (r.get("target") or "").strip():
                raise KnowledgeError("each relation needs a target Term name.")
            entry = {**r, "relation": rel}
            if entry.get("status") is not None:
                entry["status"] = _validate_fact_status(entry["status"])
            if entry.get("valid_from") is not None:
                entry["valid_from"] = _coerce_temporal(entry["valid_from"], "valid_from")
            if entry.get("valid_until") is not None:
                entry["valid_until"] = _coerce_temporal(entry["valid_until"], "valid_until")
            if entry.get("authorized_at") is not None:
                entry["authorized_at"] = _coerce_temporal(entry["authorized_at"], "authorized_at")
            if entry.get("status") == "authorized" and not entry.get("authorized_at"):
                entry["authorized_at"] = now()
            rels.append(entry)

        source_id = None
        replaced: list[dict[str, Any]] = []
        if source is not None:
            self.ds()
            with self._write() as con:
                source_id = self._source_id(con, source, replaced)

        term = self._find_term(ds, label)
        stamp = now()
        created = term is None
        # Code in the definition and the body is stored without the values compared with PII columns.
        old_body = "" if created else term.get("body") or ""
        new_body = old_body if body is None else body
        if append_body:
            new_body = (new_body.rstrip() + "\n\n" + append_body.strip()).strip()
        (description, new_body), pii_masked = self.svc.mask_prose(description, new_body)
        if created:
            tid = new_id("term")
            self.store.insert(
                "term",
                {
                    "id": tid, "datasource_id": ds["id"], "name": label, "description": description or "",
                    "synonyms": [s.strip() for s in synonyms or [] if s.strip()], "status": status or "draft",
                    "kind": "concept", "body": (new_body or None), "created_at": stamp, "updated_at": stamp,
                    "certified_at": stamp if status == "certified" else None, "ontology": ontology_meta(ontology) or None,
                },
            )
        else:
            tid = term["id"]
            values: dict[str, Any] = {}
            meaning = False
            if description is not None and description != (term.get("description") or ""):
                values["description"] = description
                meaning = True
            if new_body != old_body:
                values["body"] = new_body
                meaning = True
            if synonyms:
                merged = list(term.get("synonyms") or [])
                for s in synonyms:
                    if s.strip() and s.strip().casefold() not in {x.casefold() for x in merged}:
                        merged.append(s.strip())
                values["synonyms"] = merged
            if ontology:
                meta = ontology_meta(ontology, term.get("ontology"))
                if meta != (term.get("ontology") or {}):
                    values["ontology"] = meta or None
            if status:
                values["status"] = status
                values["certified_at"] = stamp if status == "certified" else None
            elif meaning and term["status"] == "certified":
                values.update(status="draft", certified_at=None)
            if values:
                values["updated_at"] = stamp
                self.store.update("term", tid, values)

        stubs: list[str] = []
        with self.store.tx() as con:
            if source_id is not None:
                con.execute(
                    "INSERT OR REPLACE INTO term_source (term_id, source_id, locator, evidence, created_at) VALUES (?, ?, ?, ?, ?)",
                    (tid, source_id, locator, evidence, stamp),
                )
        for r in rels:
            target = self._find_term(ds, r["target"])
            if is_builtin(target) and self.is_knowledge(ds):
                raise KnowledgeError(f"{target['name']!r} is a built-in table of the store, not a Term to relate to.")
            if target is None:
                row = concept_row(ds["id"], clean_label(r["target"]), stamp)
                target_id = row["id"]
                self.store.insert("term", row)
                stubs.append(clean_label(r["target"]))
            else:
                target_id = target["id"]
            with self.store.tx() as con:
                self._save_relation(con, ds["id"], tid, target_id, r, source_id, stamp)
        removed = 0
        for r in remove_relations or []:
            target = self._find_term(ds, r.get("target") or "")
            if target is None:
                continue
            with self.store.tx() as con:
                cur = con.execute(
                    "DELETE FROM term_relation WHERE source_term_id = ? AND relation = ? AND target_term_id = ?",
                    (tid, to_ident(r.get("relation") or ""), target["id"]),
                )
                removed += cur.rowcount
        self.store.log("concept", tid, "create" if created else "update", {"relations": len(rels), "removed": removed})
        if self.is_knowledge(ds):
            self.index.sync()
        view = self.svc.get_term(tid, datasource=ds["name"])
        out = {"created": created, "stub_concepts_created": stubs, "relations_removed": removed, "concept": view}
        if pii_masked:
            logger.info("Masked PII values in the concept %s: %s", tid, ", ".join(pii_masked))
            out["pii_masked"] = pii_masked
        if replaced:
            out["originals_replaced"] = replaced
        return out

    @staticmethod
    def _save_relation(
        con: sqlite3.Connection, ds_id: str, tid: str, target_id: str, r: dict[str, Any], source_id: int | None, stamp: str
    ) -> None:
        """Insert one typed relation, or update the changed fields of the same one and keep the old values in its history."""
        existing_rel = con.execute(
            "SELECT * FROM term_relation WHERE source_term_id = ? AND relation = ? AND target_term_id = ?",
            (tid, r["relation"], target_id),
        ).fetchone()
        if existing_rel is None:
            rel_status = r.get("status") or "unverified"
            con.execute(
                """
                INSERT INTO term_relation (
                    id, datasource_id, source_term_id, relation, target_term_id,
                    description, source_id, evidence,
                    valid_from, valid_until, superseded_by, retracted_reason,
                    value_history, status, authorized_by, authorized_at, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id("rel"),
                    ds_id,
                    tid,
                    r["relation"],
                    target_id,
                    r.get("description"),
                    source_id,
                    r.get("evidence"),
                    r.get("valid_from"),
                    r.get("valid_until"),
                    r.get("superseded_by"),
                    r.get("retracted_reason"),
                    None,
                    rel_status,
                    r.get("authorized_by"),
                    r.get("authorized_at"),
                    stamp,
                ),
            )
        else:
            ex = dict(existing_rel)
            updates: dict[str, Any] = {}
            for col, new_val in (
                ("description", r.get("description")),
                ("source_id", source_id),
                ("evidence", r.get("evidence")),
                ("valid_from", r.get("valid_from")),
                ("valid_until", r.get("valid_until")),
                ("superseded_by", r.get("superseded_by")),
                ("retracted_reason", r.get("retracted_reason")),
                ("status", r.get("status")),
                ("authorized_by", r.get("authorized_by")),
                ("authorized_at", r.get("authorized_at")),
            ):
                if new_val is not None and new_val != ex.get(col):
                    updates[col] = new_val
            if updates:
                prev_snapshot = {k: ex.get(k) for k in updates}
                updates["value_history"] = _append_history(
                    ex.get("value_history"),
                    {
                        "at": stamp,
                        "action": "update",
                        "previous_values": prev_snapshot,
                        "source_id": ex.get("source_id"),
                    },
                )
                sets = ", ".join(f"{k} = ?" for k in updates)
                con.execute(
                    f"UPDATE term_relation SET {sets} WHERE id = ?",
                    (*updates.values(), ex["id"]),
                )

    def _record_entities(self, ds: dict[str, Any]) -> list[dict[str, Any]]:
        return sorted(
            (t for t in self.store.terms(ds["id"]) if t.get("spec") and not is_builtin(t)), key=lambda t: t["name"].casefold()
        )

    @staticmethod
    def _status_filter(con: sqlite3.Connection, table: str, retired: bool) -> str:
        """WHERE clause choosing current (or retired) rows; tables made before fact status hold only current rows."""
        if "_status" not in {r[1] for r in con.execute(f"PRAGMA table_info({q(table)})")}:
            return "WHERE 0" if retired else ""
        marks = ", ".join(f"'{s}'" for s in RETIRED_STATUSES)
        return f"WHERE _status {'IN' if retired else 'NOT IN'} ({marks})"

    def known_entities(self, ds: dict[str, Any], limit: int) -> dict[str, Any]:
        """Stored records as Ontology Anything's ``--known-entities`` reads them: one item per current row,
        ``{"type", "name", "aliases", "keys"}``, at most ``limit`` rows; a cut is noted with the total.

        Superseded and retracted rows go to ``retired_entities`` instead, each with its status and the
        name and keys of the record that replaced it, so the extractor never takes an old version as current."""
        items: list[dict[str, Any]] = []
        retired_items: list[dict[str, Any]] = []
        total = 0
        if not self.is_knowledge(ds) or not self.path.exists():
            return {"known_entities": items}
        terms = self.store.terms(ds["id"])
        aliases: dict[str, list[str]] = {}
        for t in terms:
            if (t.get("kind") or "entity") == "concept" and t.get("synonyms"):
                aliases.setdefault(term_key(t["name"]), []).extend(t["synonyms"])
        with self._write() as con:
            for t in self._record_entities(ds):
                spec = t["spec"]
                label = spec.get("label")
                keys = [k for k in spec.get("keys") or [] if k != label]
                if not label and not keys:
                    continue
                cols = list(dict.fromkeys([c for c in (label, *keys) if c]))
                kind = spec.get("defined_as") or t["name"]

                def entry(vals: dict[str, Any]) -> dict[str, Any] | None:
                    name = vals.get(label) if label else None
                    if name is None or not str(name).strip():
                        name = next((vals[k] for k in keys if vals.get(k) is not None), None)
                    if name is None or not str(name).strip():
                        return None
                    return {"name": str(name), "keys": {k: vals[k] for k in spec.get("keys") or [] if vals.get(k) is not None}}

                try:
                    live = self._status_filter(con, spec["table"], retired=False)
                    total += con.execute(f"SELECT COUNT(*) FROM {q(spec['table'])} {live}").fetchone()[0]
                    room = limit - len(items)
                    rows = con.execute(
                        f"SELECT {', '.join(q(c) for c in cols)} FROM {q(spec['table'])} {live} ORDER BY id LIMIT ?", (max(room, 0),)
                    ).fetchall()
                    old_room = limit - len(retired_items)
                    old_rows = con.execute(
                        f"SELECT id, _status, _superseded_by, _retracted_reason, _valid_until, {', '.join(q(c) for c in cols)} "
                        f"FROM {q(spec['table'])} {self._status_filter(con, spec['table'], retired=True)} ORDER BY id LIMIT ?",
                        (old_room,),
                    ).fetchall() if old_room > 0 and live else []
                except sqlite3.OperationalError as exc:
                    logger.warning("known_entities: skipped %s: %s", spec["table"], exc)
                    continue
                for row in rows:
                    e = entry(dict(zip(cols, row)))
                    if e is None:
                        total -= 1
                        continue
                    items.append({
                        "type": kind,
                        "name": e["name"],
                        "aliases": list(dict.fromkeys(aliases.get(term_key(e["name"]), []))),
                        "keys": e["keys"],
                    })
                for row in old_rows:
                    e = entry({c: row[c] for c in cols})
                    if e is None:
                        continue
                    successor = None
                    if row["_superseded_by"] is not None:
                        nxt = con.execute(
                            f"SELECT {', '.join(q(c) for c in cols)} FROM {q(spec['table'])} WHERE id = ?", (row["_superseded_by"],)
                        ).fetchone()
                        successor = entry(dict(zip(cols, nxt))) if nxt else None
                    retired_items.append({
                        "type": kind, "name": e["name"], "keys": e["keys"], "status": row["_status"],
                        "superseded_by": successor, "retracted_reason": row["_retracted_reason"],
                        "valid_until": row["_valid_until"],
                    })
        out: dict[str, Any] = {"known_entities": items}
        if retired_items:
            out["retired_entities"] = retired_items
        if total > len(items):
            out["known_entities_truncated"] = {"limit": limit, "listed": len(items), "total": total}
        return out

    def read_fact(self, entity: str, keys: dict[str, Any], field: str, valid_at: str, known_at: str) -> dict[str, Any]:
        ds = self.svc._authorize_ds("read_fact", KNOWLEDGE_DS)
        spec = self.entity(ds, entity)["spec"]
        table = spec["table"]
        if not keys or set(keys) != set(spec.get("keys", [])) or field not in {c["name"] for c in spec["columns"]}:
            raise KnowledgeError("Supply the complete natural key and a declared field")
        private = {c["name"] for c in self.store.columns_for_datasource(ds["id"]) if c["table_name"] == table and c.get("pii")}
        if private:
            raise KnowledgeError("Historical citations are withheld for tables containing PII")
        day = _coerce_temporal(valid_at, "valid_at")
        if not day:
            raise KnowledgeError("valid_at is required")
        moment = _instant(known_at)
        facts = []
        unknown = False
        where = " AND ".join(f"r.{q(k)} IS ?" for k in keys)
        with self._write() as con:
            self._ensure_entity_columns(con, table)
            rows = con.execute(f"SELECT r.*, s.title AS source FROM {q(table)} r LEFT JOIN {SOURCES_TABLE} s ON r._source_id=s.id WHERE {where}", tuple(keys.values()))
            for row in rows:
                if row[field] is None or (row["_valid_from"] and day < row["_valid_from"]) or (row["_valid_until"] and day >= row["_valid_until"]):
                    continue
                if not row["_recorded_at"]:
                    unknown = True
                    continue
                if moment < _instant(row["_recorded_at"]) or (row["_superseded_at"] and moment >= _instant(row["_superseded_at"])):
                    continue
                facts.append(dict(value=row[field], source=row["source"], locator=row["_source_locator"], evidence=row["_evidence"],
                                  recorded_at=row["_recorded_at"]))
        facts.sort(key=lambda f: json.dumps(f, sort_keys=True))
        distinct = {f["value"] for f in facts}
        status = "conflict" if len(distinct) > 1 else "unknown" if unknown else "confirmed" if facts else "no_evidence"
        return {"status": status, "facts": facts, "unknown_history": unknown}

    def export_records(self, ds: dict[str, Any], limit: int, withheld: frozenset[tuple[str, str]] = frozenset()) -> dict[str, Any]:
        """Every entity's rows as ``{"records": {Entity: [row]}}``, the form ingest_ontology_anything and
        add_records take back: fact status, valid time, authorization, retraction reason and value history
        ride along, and _superseded_by and references name their target by keys (or label) rather than a
        local id, so the rows land the same in another store. Columns in *withheld* (PII) are left out,
        also from the history. At most *limit* rows; a cut is noted with the total."""
        records: dict[str, list[dict[str, Any]]] = {}
        listed = total = 0
        if not self.is_knowledge(ds) or not self.path.exists():
            return {"records": records}
        with self._write() as con:
            for t in self._record_entities(ds):
                spec, table = t["spec"], t["spec"]["table"]
                shown = [c for c in spec["columns"] if (table.casefold(), c["name"].casefold()) not in withheld]
                hidden = {c["name"] for c in spec["columns"]} - {c["name"] for c in shown}
                targets = {c["name"]: self.entity(ds, c["ref"]) for c in shown if c["type"] == "ref" and c.get("ref")}
                try:
                    self._ensure_entity_columns(con, table)
                    total += con.execute(f"SELECT COUNT(*) FROM {q(table)}").fetchone()[0]
                    rows = con.execute(f"SELECT * FROM {q(table)} ORDER BY id LIMIT ?", (max(limit - listed, 0),)).fetchall()
                except sqlite3.OperationalError as exc:
                    logger.warning("export_records: skipped %s: %s", table, exc)
                    continue
                out_rows = []
                for row in map(dict, rows):
                    rec: dict[str, Any] = {}
                    for c in shown:
                        v = row.get(c["name"])
                        if v is None:
                            continue
                        rec[c["name"]] = self._portable_ref(con, targets[c["name"]], v) if c["name"] in targets else v
                    rec["_status"] = row.get("_status") or "unverified"
                    if row.get("_superseded_by") is not None:
                        ref = self._portable_ref(con, t, row["_superseded_by"])
                        rec["_superseded_by"] = {"keys": ref} if isinstance(ref, dict) else ref
                    for k in ("_recorded_at", "_superseded_at", "_valid_from", "_valid_until", "_retracted_reason", "_authorized_by", "_authorized_at"):
                        if row.get(k) is not None:
                            rec[k] = row[k]
                    history = []
                    for e in _parse_history(row.get("_value_history")):
                        e = dict(e)
                        if isinstance(e.get("previous_values"), dict) and hidden:
                            e["previous_values"] = {k: v for k, v in e["previous_values"].items() if k not in hidden}
                        if isinstance(e.get("superseded_by"), int) and not isinstance(e["superseded_by"], bool):
                            ref = self._portable_ref(con, t, e["superseded_by"])
                            e["superseded_by"] = {"keys": ref} if isinstance(ref, dict) else ref
                        history.append(e)
                    if history:
                        rec["_value_history"] = history
                    out_rows.append(rec)
                listed += len(out_rows)
                if out_rows:
                    records[t["name"]] = out_rows
        out: dict[str, Any] = {"records": records}
        if total > listed:
            out["records_truncated"] = {"limit": limit, "listed": listed, "total": total}
        logger.info("export_records: %d rows of %d entities%s", listed, len(records), " (truncated)" if total > listed else "")
        return out

    # ------------------------------------------------------------- passages
    def save_passages(
        self, passages: list[dict[str, Any]] | None = None, source: Any = None, delete_ids: list[int] | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        return self.index.save_passages(passages, source, delete_ids, replace)

    def index_vault(
        self, path: str | None = None, exclude: list[str] | str | None = None, dry_run: bool = False, limit: int | None = None,
    ) -> dict[str, Any]:
        """Index the vault's markdown notes (or one folder of it) without a model; see ``vaultindex``."""
        from .vaultindex import DEFAULT_LIMIT, index_vault  # noqa: PLC0415 (vaultindex imports this module lazily)

        return index_vault(self, path, exclude, dry_run, limit or DEFAULT_LIMIT)

    def search_text(
        self,
        query: str,
        kinds: list[str] | None = None,
        limit: int = 10,
        source: int | None = None,
        term: str | None = None,
        authorized: bool = False,
    ) -> dict[str, Any]:
        return self.index.search(query, kinds, limit, source, term, authorized=authorized)

    # -------------------------------------------------------------- reading
    def relations_view(self, term_id: str) -> list[dict[str, Any]]:
        rows = self.store.all(
            """
            SELECT r.id, r.relation, r.description, r.source_id, r.evidence,
                   r.valid_from, r.valid_until, r.superseded_by, r.retracted_reason,
                   r.value_history, r.status, r.authorized_by, r.authorized_at,
                   s.id AS from_id, s.name AS from_name, t.id AS to_id, t.name AS to_name
            FROM term_relation r JOIN term s ON s.id = r.source_term_id JOIN term t ON t.id = r.target_term_id
            WHERE r.source_term_id = ? OR r.target_term_id = ?
            ORDER BY r.relation, s.name, t.name
            """,
            (term_id, term_id),
        )
        out = []
        for r in rows:
            outgoing = r["from_id"] == term_id
            item: dict[str, Any] = {
                "direction": "outgoing" if outgoing else "incoming",
                "relation": r["relation"],
                "term": r["to_name"] if outgoing else r["from_name"],
            }
            for k in ("description", "evidence", "source_id"):
                if r.get(k) is not None:
                    item[k] = r[k]
            extra_fields = (
                "valid_from",
                "valid_until",
                "superseded_by",
                "retracted_reason",
                "authorized_by",
                "authorized_at",
                "value_history",
            )
            status = r.get("status") or "unverified"
            has_governance = status != "unverified" or any(r.get(k) is not None for k in extra_fields)
            if has_governance:
                item["id"] = r["id"]
                item["status"] = status
                for k in extra_fields:
                    if r.get(k) is not None:
                        item[k] = r[k]
            out.append(item)
        return out

    def term_sources(self, term_id: str) -> list[dict[str, Any]]:
        links = self.store.all("SELECT * FROM term_source WHERE term_id = ? ORDER BY created_at", (term_id,))
        if not links or not self.path.exists():
            return []
        ids = [link["source_id"] for link in links]
        with self._write() as con:
            rows = {r["id"]: dict(r) for r in con.execute(
                f"SELECT id, title, kind, uri FROM {SOURCES_TABLE} WHERE id IN ({','.join('?' for _ in ids)})", ids
            )}
        return [
            {**rows.get(link["source_id"], {"id": link["source_id"]}), **({"locator": link["locator"]} if link.get("locator") else {}),
             **({"evidence": link["evidence"]} if link.get("evidence") else {})}
            for link in links
        ]

    def entity_stats(self, term: dict[str, Any]) -> dict[str, Any]:
        spec = term.get("spec") or {}
        if not spec or not self.path.exists():
            return {}
        table = spec["table"]
        with self._write() as con:
            try:
                total = con.execute(f"SELECT COUNT(*) FROM {q(table)}").fetchone()[0]
                if is_builtin(term):
                    return {"records": total, "built_in": True}
                sourced = con.execute(f"SELECT COUNT(*) FROM {q(table)} WHERE _source_id IS NOT NULL").fetchone()[0]
                n_sources = con.execute(f"SELECT COUNT(DISTINCT _source_id) FROM {q(table)}").fetchone()[0]
            except sqlite3.OperationalError:
                return {}
        return {
            "records": total,
            "records_with_source": sourced,
            "distinct_sources": n_sources,
            "keys": spec.get("keys") or [],
            "label_column": spec.get("label"),
            "columns": [self._column_view(c) for c in spec["columns"]],
            "provenance": f"join {table}._source_id = sources.id to cite where a record came from",
        }

    def get_source(self, source: Any, passage_ref: str | None = None) -> dict[str, Any]:
        ds = self.ds(create=False)
        if ds is None or not self.path.exists():
            raise KnowledgeError("The knowledge store is empty.")
        with self._write() as con:
            if passage_ref is not None:
                return self.index.open_passage(con, ds, source, passage_ref)
            if isinstance(source, (int,)) or str(source).removeprefix("source:").isdigit():
                row = con.execute(f"SELECT * FROM {SOURCES_TABLE} WHERE id = ?", (int(str(source).removeprefix("source:")),)).fetchone()
            else:
                row = con.execute(
                    f"SELECT * FROM {SOURCES_TABLE} WHERE lower(title) LIKE lower(?) OR uri = ? ORDER BY id DESC LIMIT 1",
                    (f"%{source}%", str(source)),
                ).fetchone()
            if row is None:
                raise KnowledgeError(f"No source matches {source!r}.")
            src = dict(row)
            if "tags" in src:
                src["tags"] = _parse_tags(src["tags"])
            derived = []
            for t in self.store.terms(ds["id"]):
                spec = t.get("spec")
                if not spec or is_builtin(t):
                    continue
                ids = [r[0] for r in con.execute(f"SELECT id FROM {q(spec['table'])} WHERE _source_id = ? ORDER BY id LIMIT 50", (src["id"],))]
                if ids:
                    n = con.execute(f"SELECT COUNT(*) FROM {q(spec['table'])} WHERE _source_id = ?", (src["id"],)).fetchone()[0]
                    derived.append({"entity": t["name"], "records": n, "ids": ids})
        content = src.get("content") or ""
        if len(content) > 4000:
            src["content"] = content[:4000] + f"… ({len(content)} characters)"
        concepts = self.store.all(
            "SELECT t.name, ts.locator, ts.evidence FROM term_source ts JOIN term t ON t.id = ts.term_id WHERE ts.source_id = ?",
            (src["id"],),
        )
        relations = self.store.all(
            """
            SELECT s.name AS source_term, r.relation, t.name AS target_term FROM term_relation r
            JOIN term s ON s.id = r.source_term_id JOIN term t ON t.id = r.target_term_id WHERE r.source_id = ?
            """,
            (src["id"],),
        )
        passages = self.index.passages_for(source_id=src["id"])
        out = {"source": src, "records": derived, "concepts": concepts, "relations": relations, "passages": passages}
        if src.get("original"):
            out["original_link"] = vault.wikilink(src["original"], label=src["title"])
        return out

    def sources_for_search(self) -> list[dict[str, Any]]:
        if not self.path.exists() or self.ds(create=False) is None:
            return []
        with self._write() as con:
            try:
                return [dict(r) for r in con.execute(
                    f"SELECT id, title, kind, uri, summary, substr(content, 1, 5000) AS content FROM {SOURCES_TABLE} ORDER BY id DESC LIMIT 2000"
                )]
            except sqlite3.OperationalError:
                return []

    def stats(self) -> dict[str, Any]:
        ds = self.ds(create=False)
        if ds is None:
            return {}
        terms = self.store.terms(ds["id"])
        entities = [t for t in terms if t.get("spec") and not is_builtin(t)]
        concepts = [t for t in terms if (t.get("kind") or "entity") == "concept"]
        stubs = [t["name"] for t in concepts if not (t.get("description") or t.get("body"))]
        records = without_source = 0
        for t in entities:
            st = self.entity_stats(t)
            records += st.get("records", 0)
            without_source += st.get("records", 0) - st.get("records_with_source", 0)
        n_sources = self.entity_stats(next((t for t in terms if t.get("spec", {}) and t["spec"]["table"] == SOURCES_TABLE), {})).get("records", 0) if terms else 0
        relations = self.store.scalar("SELECT COUNT(*) FROM term_relation WHERE datasource_id = ?", (ds["id"],)) or 0
        passages = originals = 0
        if self.path.exists():
            with self._write() as con:
                try:
                    passages = con.execute("SELECT COUNT(*) FROM passages").fetchone()[0]
                    originals = con.execute(f"SELECT COUNT(*) FROM {SOURCES_TABLE} WHERE original IS NOT NULL").fetchone()[0]
                except sqlite3.OperationalError:
                    pass
        return {
            "entities": [t["name"] for t in entities],
            "records": records,
            "records_without_source": without_source,
            "concepts": len(concepts),
            "stub_concepts": stubs[:30],
            "relations": relations,
            "sources": n_sources,
            "sources_with_original": originals,
            "passages": passages,
            "vault": str(self.vault_root),
            "full_text_search": self.index.fts_available(),
            "semantic_search": self.index.semantic_available(),
        }


    def fact_tables(self, ds: dict[str, Any]) -> dict[str, str]:
        """Map knowledge fact table names to their approval status column name."""
        if not self.is_knowledge(ds) or not self.path.exists():
            return {}
        out: dict[str, str] = {"term_relations": "status", "passages": "status"}
        for t in self.store.terms(ds["id"]):
            spec = t.get("spec")
            if spec and not is_builtin(t):
                out[spec["table"]] = "_status"
        return out

    def history_counts(self, ds: dict[str, Any], tables: set[str] | list[str]) -> dict[str, FactHistory]:
        """Superseded and retracted row counts of the queried knowledge fact tables, one COUNT each."""
        if not self.is_knowledge(ds) or not self.path.exists() or not tables:
            return {}
        by_name = {name.casefold(): (name, col) for name, col in self.fact_tables(ds).items()}
        wanted = {by_name[t.casefold()] for t in tables if t and t.casefold() in by_name}
        found: dict[str, FactHistory] = {}
        if not wanted:
            return found
        with self._write() as con:
            for tname, status_col in sorted(wanted):
                try:
                    cols = {r[1].casefold(): r[1] for r in con.execute(f"PRAGMA table_info({q(tname)})")}
                    if status_col.casefold() not in cols:
                        continue
                    row = con.execute(
                        f"SELECT COUNT(CASE WHEN {q(status_col)} = 'superseded' THEN 1 END), "
                        f"COUNT(CASE WHEN {q(status_col)} = 'retracted' THEN 1 END) FROM {q(tname)} "
                        f"WHERE {q(status_col)} IN ('superseded', 'retracted')"
                    ).fetchone()
                except sqlite3.OperationalError:
                    continue
                names = {key: cols.get(col.casefold()) for key, col in _HISTORY_COLUMNS[status_col].items()}
                found[tname] = FactHistory(
                    table=tname,
                    status=cols[status_col.casefold()],
                    valid_from=names["valid_from"],
                    valid_until=names["valid_until"],
                    superseded_by=names["superseded_by"],
                    history=tuple(c for c in (names["superseded_by"], names["retracted_reason"], names["value_history"]) if c),
                    superseded=int(row[0] or 0),
                    retracted=int(row[1] or 0),
                )
        return found

    def history_probe(self, ds: dict[str, Any]) -> Callable[[str], FactHistory | None] | None:
        """A per-call lookup of one table's FactHistory that probes each table at most once."""
        if not self.is_knowledge(ds):
            return None
        cache: dict[str, FactHistory | None] = {}

        def probe(table: str) -> FactHistory | None:
            key = table.casefold()
            if key not in cache:
                cache[key] = next(iter(self.history_counts(ds, [table]).values()), None)
            return cache[key]

        return probe

    def retired_matches(
        self,
        values: Iterable[float],
        quotes: Iterable[str] = (),
        *,
        withheld: frozenset[tuple[str, str]] = frozenset(),
    ) -> dict[str, list[dict[str, Any]]]:
        """Superseded and retracted facts that hold one of *values* or contain one of *quotes*.

        Returns ``records`` (retired entity rows and old values kept in their value history, with
        the value that replaced them), ``current`` (live rows holding one of the values, so a
        figure that is still true somewhere is not called old), ``passages`` (retired passages
        containing a quote, with their source) and ``current_quotes`` (quotes a live passage also
        contains). Every read is narrowed in SQL by the values or the quote. *withheld* holds
        ``(table, column)`` pairs, casefolded, of PII columns: their values are never matched and
        a withheld label is left out."""
        out: dict[str, list[Any]] = {"records": [], "current": [], "passages": [], "current_quotes": []}
        ds = self.ds(create=False)
        if ds is None or not self.path.exists():
            return out
        nums = sorted({float(v) for v in values if isinstance(v, (int, float)) and math.isfinite(v)})[:_MAX_MATCH_VALUES]
        texts = list(dict.fromkeys(" ".join(str(t).split()) for t in quotes if t and str(t).strip()))[:_MAX_MATCH_VALUES]
        if not nums and not texts:
            return out
        status_of = self.fact_tables(ds)
        retired = list(RETIRED_STATUSES)
        marks = ", ".join("?" for _ in retired)
        with self._write() as con:
            if nums:
                for t in self.store.terms(ds["id"]):
                    spec = t.get("spec")
                    if not spec or is_builtin(t) or spec["table"] not in status_of:
                        continue
                    try:
                        self._retired_values(con, spec, status_of[spec["table"]], nums, withheld, out)
                    except sqlite3.OperationalError as exc:
                        logger.warning("retired_matches: skipped %s: %s", spec["table"], exc)
            pstatus = status_of.get("passages")
            if texts and pstatus and ("passages", "text") not in withheld:
                body = "replace(replace(replace(p.text, char(13), ' '), char(10), ' '), char(9), ' ')"
                for text in texts:
                    try:
                        rows = con.execute(
                            f"SELECT p.id, p.{q(pstatus)}, p.heading, p.locator, s.id, s.title, s.uri, s.original "
                            f"FROM passages p LEFT JOIN {SOURCES_TABLE} s ON s.id = p.source_id "
                            f"WHERE p.{q(pstatus)} IN ({marks}) AND instr(lower({body}), lower(?)) > 0 ORDER BY p.id LIMIT 5",
                            (*retired, text),
                        ).fetchall()
                        live = con.execute(
                            f"SELECT 1 FROM passages p WHERE COALESCE(p.{q(pstatus)}, '') NOT IN ({marks}) "
                            f"AND instr(lower({body}), lower(?)) > 0 LIMIT 1",
                            (*retired, text),
                        ).fetchone()
                    except sqlite3.OperationalError as exc:
                        logger.warning("retired_matches: passages skipped: %s", exc)
                        break
                    if live:
                        out["current_quotes"].append(text)
                    for pid, status, heading, locator, sid, title, uri, original in rows:
                        source = {"id": sid, "title": title, "uri": uri, "original": original, "passage_id": pid,
                                  "heading": heading, "locator": locator}
                        out["passages"].append({
                            "quote": text, "table": "passages", "record_id": pid, "status": status,
                            "source": {k: v for k, v in source.items() if v is not None},
                        })
        logger.info(
            "retired_matches: values=%d quotes=%d -> records=%d current=%d passages=%d",
            len(nums), len(texts), len(out["records"]), len(out["current"]), len(out["passages"]),
        )
        return out

    @staticmethod
    def _retired_values(
        con: sqlite3.Connection,
        spec: dict[str, Any],
        status_col: str,
        nums: list[float],
        withheld: frozenset[tuple[str, str]],
        out: dict[str, list[Any]],
    ) -> None:
        """One entity table's part of retired_matches: three reads, each filtered by *nums*."""
        table = spec["table"]
        tkey = table.casefold()
        fields = [
            c["name"] for c in spec["columns"]
            if c.get("type") in ("integer", "number") and (tkey, c["name"].casefold()) not in withheld
        ]
        if not fields:
            return
        names = _HISTORY_COLUMNS[status_col]
        by, why, hist = names["superseded_by"], names["retracted_reason"], names["value_history"]
        label = spec.get("label")
        if label and (tkey, label.casefold()) in withheld:
            label = None
        retired = list(RETIRED_STATUSES)
        smarks = ", ".join("?" for _ in retired)
        vmarks = ", ".join("?" for _ in nums)
        hit = " OR ".join(f"{q(f)} IN ({vmarks})" for f in fields)
        hit_args = [v for _ in fields for v in nums]
        wanted = set(nums)
        cols = f"id, {q(label) if label else 'NULL'}, {q(status_col)}, {q(by)}, {q(why)}, " + ", ".join(q(f) for f in fields)

        def current_of(rid: int, field: str) -> Any:
            """The value of *field* in the live record that replaced *rid*, following the chain."""
            seen: set[int] = set()
            while rid is not None and rid not in seen and len(seen) < 20:
                seen.add(rid)
                row = con.execute(f"SELECT {q(status_col)}, {q(by)}, {q(field)} FROM {q(table)} WHERE id = ?", (rid,)).fetchone()
                if row is None:
                    return None
                if row[0] not in RETIRED_STATUSES:
                    return row[2]
                if row[0] != "superseded" or row[1] is None:
                    return None
                rid = int(row[1])
            return None

        def record(row: tuple, field: str, value: float, **extra: Any) -> dict[str, Any]:
            rid, lab, status, sup, reason = row[:5]
            item = {"table": table, "record_id": rid, "label": lab, "field": field, "value": value, "status": status,
                    "superseded_by": sup, "retracted_reason": reason, **extra}
            if "current" not in item and status == "superseded" and sup is not None:
                item["current"] = current_of(int(sup), field)
            return item

        for row in con.execute(
            f"SELECT {cols} FROM {q(table)} WHERE {q(status_col)} IN ({smarks}) AND ({hit})", (*retired, *hit_args)
        ):
            for f, v in zip(fields, row[5:]):
                if _as_float(v) in wanted:
                    out["records"].append(record(row, f, _as_float(v)))
        for row in con.execute(
            f"SELECT {cols} FROM {q(table)} WHERE COALESCE({q(status_col)}, '') NOT IN ({smarks}) AND ({hit})",
            (*retired, *hit_args),
        ):
            for f, v in zip(fields, row[5:]):
                if _as_float(v) in wanted:
                    out["current"].append({"table": table, "record_id": row[0], "label": row[1], "field": f, "value": _as_float(v)})
        old = " OR ".join(f"json_extract(j.value, '$.previous_values.{f}') IN ({vmarks})" for f in fields)
        for row in con.execute(
            f"SELECT {cols}, {q(hist)} FROM {q(table)} WHERE {q(hist)} IS NOT NULL "
            f"AND EXISTS (SELECT 1 FROM json_each({q(table)}.{q(hist)}) j WHERE {old})",
            hit_args,
        ):
            live = row[2] not in RETIRED_STATUSES
            now_vals = dict(zip(fields, row[5:-1]))
            for entry in _parse_history(row[-1]):
                prev = entry.get("previous_values") if isinstance(entry, dict) else None
                if not isinstance(prev, dict):
                    continue
                for f in fields:
                    v = _as_float(prev.get(f))
                    # A value the record holds again (1000 -> 1200 -> 1000) is not old.
                    if v not in wanted or v == _as_float(now_vals.get(f)):
                        continue
                    if live:
                        item = record(row, f, v, current=now_vals.get(f), changed_at=entry.get("at"))
                        item["status"] = "superseded"
                    else:
                        item = record(row, f, v, changed_at=entry.get("at"))
                    out["records"].append(item)

    def disputed_summary(self, ds: dict[str, Any], tables: set[str] | list[str]) -> list[dict[str, Any]]:
        """Return disputed fact counts for any queried knowledge fact tables."""
        if not self.is_knowledge(ds) or not self.path.exists() or not tables:
            return []
        ftables = self.fact_tables(ds)
        by_table_term = {
            t["spec"]["table"]: t["name"]
            for t in self.store.terms(ds["id"])
            if t.get("spec") and not is_builtin(t)
        }
        findings: list[dict[str, Any]] = []
        with self._write() as con:
            has_conflicts = bool(
                con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (CONFLICTS_TABLE,)).fetchone()
            )
            for tname in sorted(set(tables)):
                status_col = ftables.get(tname)
                if not status_col:
                    continue
                try:
                    cols = {r[1] for r in con.execute(f"PRAGMA table_info({q(tname)})")}
                    if status_col not in cols:
                        continue
                    n_disputed = con.execute(
                        f"SELECT COUNT(*) FROM {q(tname)} WHERE {q(status_col)} = 'disputed'"
                    ).fetchone()[0]
                except sqlite3.OperationalError:
                    continue
                if n_disputed > 0:
                    open_c = 0
                    if has_conflicts:
                        open_c = con.execute(
                            f"SELECT COUNT(*) FROM {CONFLICTS_TABLE} WHERE table_name = ? AND status = 'open'",
                            (tname,),
                        ).fetchone()[0]
                    findings.append({
                        "table": tname,
                        "entity": by_table_term.get(tname, tname),
                        "disputed_count": n_disputed,
                        "open_conflicts": open_c,
                    })
        return findings


def _builtin_message(term: dict[str, Any]) -> str:
    table = (term.get("spec") or {}).get("table")
    if table == SOURCES_TABLE:
        return "Source is built in; describe sources through the source parameter of the write tools."
    if table == CONFLICTS_TABLE:
        return "Conflict is built in; inspect and resolve conflicts with list_conflicts and resolve_conflict."
    if table == "passages":
        return f"{term['name']} is built in; store passages with save_passages."
    return f"{term['name']} is built in and read-only; it mirrors or indexes what save_concept, define_entity and save_passages store."
