"""The `auto-ontology-mcp/v1` document that export_ontology writes and import_ontology reads.

This module is the single definition of that document. The JSON Schema shipped in
``schemas/export_ontology.v1.schema.json`` is generated from it (``scripts/gen_export_schema.py``),
and import_ontology validates every document against it before reading a key.

Rules of the definition:
- Keys every v1 export has written since the first release are required; keys that only some
  exports write (``kind``, ``body``, ``spec``, ``ontology``, ``known_entities``, ``records``, ...)
  are optional, so documents written by older versions still pass.
- import_ontology reads older, sparse v1 documents as it always did: a missing key is a problem there
  only when the reader needs it (``READ_REQUIRED``); a wrong type is always one.
- Unknown keys are allowed at the top level and in every object, so a reader built for this
  schema keeps working when a later v1 export adds a key. Adding keys keeps v1; removing,
  renaming or retyping a key is a breaking change and needs `auto-ontology-mcp/v2`.
"""

from __future__ import annotations

import json
import logging
import re
from importlib import resources
from typing import Any, Literal, NotRequired, TypedDict

from pydantic import ConfigDict, TypeAdapter, ValidationError, with_config

logger = logging.getLogger(__name__)

FORMAT = "auto-ontology-mcp/v1"
SCHEMA_FILE = "export_ontology.v1.schema.json"
SCHEMA_ID = "https://github.com/gogoymh/auto-ontology-mcp/blob/main/src/auto_ontology_mcp/schemas/export_ontology.v1.schema.json"
SCHEMA_TITLE = "Auto Ontology MCP export document (auto-ontology-mcp/v1)"

_OPEN = ConfigDict(extra="allow", strict=True)

TermStatus = Literal["draft", "certified", "deprecated"]
SqlAttributeKind = Literal["measure", "filter", "dimension", "join", "query"]
RelationshipStatus = Literal["accepted", "proposed", "rejected"]
FactStatus = Literal["unverified", "disputed", "authorized", "superseded", "retracted"]
Names = str | list[str]


@with_config(_OPEN)
class Datasource(TypedDict):
    name: str
    dialect: str | None
    url: str | None
    description: str | None


@with_config(_OPEN)
class Table(TypedDict):
    table: str
    primary_key: list[str]
    is_junction: bool
    description: str | None
    columns: dict[str, str | None]  # column name -> description; only described columns are listed


@with_config(_OPEN)
class Relationship(TypedDict):
    source: str  # table.column
    target: str  # table.column
    status: RelationshipStatus
    origin: str
    confidence: float | None
    role: str | None
    is_default: bool
    cardinality: str | None
    description: str | None
    constraints: NotRequired[list[str]]
    trimmed: NotRequired[bool]
    chance: NotRequired[float]


@with_config(_OPEN)
class TermColumn(TypedDict):
    column: str
    display_name: str | None
    description: NotRequired[str]
    synonyms: NotRequired[list[str]]


@with_config(_OPEN)
class SqlAttribute(TypedDict):
    name: str
    kind: SqlAttributeKind
    status: TermStatus
    description: str | None
    expression: str


@with_config(_OPEN)
class Cardinality(TypedDict):
    min: NotRequired[int | None]
    max: NotRequired[int | None]


@with_config(_OPEN)
class Ontology(TypedDict):
    """Schema and semantic rules carried unchanged between the Trilogy repositories."""

    subclass_of: NotRequired[Names]
    disjoint_with: NotRequired[Names]
    same_as: NotRequired[Names]
    cardinality: NotRequired[Cardinality]
    enum: NotRequired[list[str | int | float]]
    key: NotRequired[bool | str | list[str]]
    unit: NotRequired[str]
    iri: NotRequired[str]
    constraints: NotRequired[list[Any] | dict[str, Any] | str]


@with_config(_OPEN)
class SpecColumn(Ontology):
    """A column of a knowledge entity; the ontology rules of the column sit beside its other keys."""

    name: str
    type: str  # text, integer, number, date, boolean, ref, ...
    display_name: NotRequired[str | None]
    description: NotRequired[str | None]
    required: NotRequired[bool]
    enum_values: NotRequired[list[str | int | float]]
    ref: NotRequired[str]  # target entity of a `ref` column
    ref_table: NotRequired[str]


@with_config(_OPEN)
class Spec(TypedDict):
    """A knowledge entity's table definition."""

    table: str
    columns: list[SpecColumn]
    keys: NotRequired[list[str]]
    label: NotRequired[str | None]


@with_config(_OPEN)
class Term(TypedDict):
    name: str
    table: str | None
    status: TermStatus
    description: str | None
    synonyms: list[str]
    columns: list[TermColumn]
    sql_attributes: list[SqlAttribute]
    kind: NotRequired[str]  # written only when not "entity" (e.g. "concept")
    body: NotRequired[str]
    spec: NotRequired[Spec]
    ontology: NotRequired[Ontology]


@with_config(_OPEN)
class GlossaryEntry(TypedDict):
    name: str
    definition: str


@with_config(_OPEN)
class ExampleQuery(TypedDict):
    question: str
    sql: str
    note: str | None


@with_config(_OPEN)
class TermRelation(TypedDict):
    source: str
    relation: str
    target: str
    description: NotRequired[str]


@with_config(_OPEN)
class Truncated(TypedDict):
    limit: int
    listed: int
    total: int


@with_config(_OPEN)
class KnownEntity(TypedDict):
    type: str
    name: str
    aliases: list[str]
    keys: dict[str, Any]


@with_config(_OPEN)
class Successor(TypedDict):
    name: str
    keys: dict[str, Any]


@with_config(_OPEN)
class RetiredEntity(TypedDict):
    type: str
    name: str
    keys: dict[str, Any]
    status: Literal["superseded", "retracted"]
    superseded_by: Successor | None
    retracted_reason: str | None
    valid_until: str | None


@with_config(_OPEN)
class Record(TypedDict):
    _status: FactStatus
    _value_history: NotRequired[list[dict[str, Any]]]


@with_config(_OPEN)
class ExportDocument(TypedDict):
    format: Literal["auto-ontology-mcp/v1"]
    exported_at: str
    datasource: Datasource
    tables: list[Table]
    relationships: list[Relationship]
    terms: list[Term]
    glossary: list[GlossaryEntry]
    example_queries: list[ExampleQuery]
    term_relations: list[TermRelation]
    known_entities: NotRequired[list[KnownEntity]]
    retired_entities: NotRequired[list[RetiredEntity]]
    known_entities_truncated: NotRequired[Truncated]
    records: NotRequired[dict[str, list[Record]]]
    records_truncated: NotRequired[Truncated]


_ADAPTER: TypeAdapter[ExportDocument] = TypeAdapter(ExportDocument)


def build_schema() -> dict[str, Any]:
    """The JSON Schema (draft 2020-12) of ExportDocument, as committed in schemas/."""
    body = _ADAPTER.json_schema(mode="validation")
    body.pop("title", None)
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": SCHEMA_ID,
        "title": SCHEMA_TITLE,
        "description": (
            "The document export_ontology writes and import_ontology reads. Unknown keys are allowed at "
            "the top level and in every object; adding keys keeps v1, any other change needs v2."
        ),
        **body,
    }


def render_schema() -> str:
    return json.dumps(build_schema(), indent=2, ensure_ascii=False, sort_keys=False) + "\n"


def shipped_schema() -> dict[str, Any]:
    """The committed schema file, read from the installed package."""
    return json.loads(resources.files(__package__).joinpath("schemas", SCHEMA_FILE).read_text(encoding="utf-8"))


# Pydantic names the branch of a union it tried ("str", "list[str]", "dict[str,any]") in an error's location.
_UNION_BRANCH = re.compile(r"(str|int|float|bool|none|list|dict)(\[.*\])?")


def _path(loc: tuple[Any, ...]) -> str:
    out = ""
    for part in loc:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += f".{part}" if out else str(part)
    return out or "(document)"


# Keys import_ontology cannot do without, as paths with list indexes left out. Any other key the
# schema requires may be missing from a document handed to import_ontology (older, sparse v1 exports).
READ_REQUIRED = frozenset({
    "format", "terms.name", "terms.spec.table", "terms.spec.columns", "terms.spec.columns.name",
    "terms.spec.columns.type", "terms.columns.column", "terms.sql_attributes.name", "terms.sql_attributes.expression",
    "relationships.source", "relationships.target", "term_relations.source", "term_relations.relation",
    "term_relations.target", "glossary.name", "glossary.definition", "example_queries.question", "example_queries.sql",
})


def _ref_targets(doc: Any) -> list[tuple[str, str]]:
    """A `ref` column needs the entity it points to; JSON Schema alone cannot say so for one type value."""
    out: list[tuple[str, str]] = []
    terms = doc.get("terms") if isinstance(doc, dict) else None
    for i, term in enumerate(terms if isinstance(terms, list) else []):
        spec = term.get("spec") if isinstance(term, dict) else None
        cols = spec.get("columns") if isinstance(spec, dict) else None
        for j, col in enumerate(cols if isinstance(cols, list) else []):
            if isinstance(col, dict) and col.get("type") == "ref" and not (isinstance(col.get("ref"), str) and col["ref"].strip()):
                out.append((f"terms[{i}].spec.columns[{j}].ref", "a ref column needs the entity it points to, e.g. 'Customer'"))
    return out


def problems(doc: Any, limit: int = 5, *, reading: bool = False) -> list[str]:
    """Where *doc* breaks the v1 format, as 'path: what is wrong' lines; empty when it is valid.

    With *reading*, only keys in READ_REQUIRED have to be present, as import_ontology needs.
    """
    seen: dict[str, str] = {}
    try:
        _ADAPTER.validate_python(doc)
    except ValidationError as exc:
        for err in exc.errors(include_url=False):
            loc = tuple(p for p in err["loc"] if not _UNION_BRANCH.fullmatch(str(p)))
            if reading and err["type"] == "missing" and ".".join(str(p) for p in loc if not isinstance(p, int)) not in READ_REQUIRED:
                continue
            seen.setdefault(_path(loc), err["msg"])
    for path, msg in _ref_targets(doc):
        seen.setdefault(path, msg)
    return [f"{p}: {m}" for p, m in list(seen.items())[:limit]]
