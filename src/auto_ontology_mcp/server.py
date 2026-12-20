"""The MCP surface: tools, prompts and a guide resource."""

from __future__ import annotations

import functools
import inspect
import logging
import sqlite3
from typing import Annotated, Any, Callable, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import __version__, guidance, impact, trilogy
from .config import Settings
from .service import KNOWN_ENTITIES_LIMIT, OntologyError, OntologyService

logger = logging.getLogger(__name__)

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
READ_DB = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
WRITE_DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False)
WRITE_DB = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True)
WRITE_DB_DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True)

TABLES_ARG = (
    "Tables and views to read, for very large schemas: case-insensitive globs such as ['SALES_*', 'HR.EMP*', "
    "'!*_LOG'] (* and ? wildcards, % works like *, _ is literal, schema.table when the pattern has a dot, ! excludes). "
    "Tables scanned earlier that fall outside the filter are kept, so a catalog can grow area by area. "
    "['*'] reads everything. Default: the datasource's saved filter, else AUTO_ONTOLOGY_SCAN_TABLES, else all tables."
)

PII_ARG = (
    "Columns whose values are personal data, as case-insensitive globs: 'email' (that column in every table), "
    "'users.phone', 'hr.staff.*'; '!users.nickname' removes a tag. Tagged columns are never sampled or stored, and "
    "lookup_values and validate_sql do not return their values. Saved with the datasource and added to "
    "AUTO_ONTOLOGY_PII_COLUMNS; a tag stays until a '!' pattern removes it. A scan and a server start also tag "
    "columns whose name states personal data (email, phone, ssn, date_of_birth, card_number, password, ...), except "
    "in the knowledge store; a scan lists them in pii_auto_tagged. '!' turns that off for a column. A view column whose "
    "values come from a tagged column (login AS handle, UPPER(login)) is tagged with it and listed in pii_inherited."
)

DatasourceArg = Annotated[
    str | None,
    Field(description="Datasource name. Optional when only one datasource is registered."),
]

MultiDatasourceArg = Annotated[
    str | None,
    Field(
        description="Datasource name, '*' for every permitted datasource, or a comma-separated list such as 'retail,targets,knowledge'. Optional when only one datasource is registered."
    ),
]

ImpactTables = Annotated[list[str] | None, Field(description="Changed tables, e.g. ['orders'].")]
ImpactColumns = Annotated[list[str] | None, Field(description="Changed columns as 'table.column'.")]
ImpactTerms = Annotated[list[str] | None, Field(description="Changed Terms or metrics by name, e.g. ['Order', 'Net Revenue'].")]
ImpactSource = Annotated[int | None, Field(ge=1, description="source_id of a revised document (from ingest_ontology_anything or get_source).")]


class ColumnAssignment(BaseModel):
    column: str = Field(description="Physical column name, exactly as listed in candidate_columns.")
    display_name: str = Field(description="User-friendly label with spaces, e.g. 'Order Date'.")
    description: str | None = Field(default=None, description="Optional one-sentence business description.")


class TermInput(BaseModel):
    name: str = Field(description="Business Term name with spaces, e.g. 'Purchase Order'.")
    description: str = Field(description="Business meaning: what one row is and which population it covers.")
    synonyms: list[str] = Field(default_factory=list, description="Alternate names actually used (abbreviations, other languages).")
    columns: list[ColumnAssignment] = Field(description="Every candidate column of the table, each assigned to exactly one Term.")


class ColumnUpdate(BaseModel):
    column: str = Field(description="Physical column name mapped by this Term.")
    display_name: str | None = Field(default=None, description="New user-friendly label with spaces, e.g. 'Order Date'; omit to keep current label.")
    description: str | None = Field(default=None, description="New one-sentence business description; omit to keep current description.")
    add_synonyms: list[str] | None = Field(
        default=None, description="The user's own words for this column to append, e.g. '주문 상태' for Order Status; search finds the column by them."
    )


class EntityColumn(BaseModel):
    name: str = Field(description="snake_case English column name, e.g. 'paid_on', 'total_krw'. 'id' and '_*' are reserved.")
    type: str = Field(default="text", description="text, integer, number, date, datetime, boolean, or ref:<Entity> (e.g. 'ref:Merchant').")
    display_name: str | None = Field(default=None, description="Label in the user's words, e.g. 'Paid On'.")
    description: str | None = Field(default=None, description="Meaning, unit or format.")
    required: bool = Field(default=False, description="Reject records without this value.")
    enum_values: list[str] | None = Field(
        default=None, description="Allowed values as the source lists them, e.g. ['Rust', 'Go']; kept in the schema and exported, not enforced on records."
    )
    subclass_of: str | list[str] | None = Field(default=None, description="Parent property (rdfs:subPropertyOf) of this column or relation, kept and exported.")
    disjoint_with: str | list[str] | None = Field(default=None, description="Properties this column or relation can never share a value with, kept and exported.")
    cardinality: dict[str, int | None] | None = Field(default=None, description="How many values one record may hold, {'min': 0, 'max': 1}; max null means unbounded. Kept and exported.")
    enum: list[str | int | float] | None = Field(default=None, description="Closed list of allowed values from the source ontology; kept and exported, not enforced.")
    key: bool | None = Field(default=None, description="True when this column identifies a record in the source ontology; kept and exported.")
    unit: str | None = Field(default=None, description="Unit of measure of the values, e.g. 'kg', 'KRW', 'ms'; kept and exported.")
    constraints: list[Any] | dict[str, Any] | str | None = Field(default=None, description="Further rules as the source states them (text or objects such as {'pattern': '^[A-Z]{3}$'}); kept and exported as given.")
    iri: str | None = Field(default=None, description="Global identifier (IRI) of this property, e.g. 'https://schema.org/birthDate'.")
    same_as: str | list[str] | None = Field(default=None, description="IRIs or names of equivalent properties in other vocabularies (owl:equivalentProperty).")


class OntologyRules(BaseModel):
    """Constraints a source ontology declares on a type; stored as given and exported by export_ontology."""

    subclass_of: str | list[str] | None = Field(default=None, description="Parent type name(s) (rdfs:subClassOf), e.g. 'Person'.")
    disjoint_with: str | list[str] | None = Field(default=None, description="Types no instance of this one can also be (owl:disjointWith).")
    cardinality: dict[str, int | None] | None = Field(default=None, description="How many instances or values are allowed, {'min': 0, 'max': null}.")
    enum: list[str | int | float] | None = Field(default=None, description="Closed list of the allowed instances or values of this type.")
    key: bool | str | list[str] | None = Field(default=None, description="Identifying property name(s) of this type in the source ontology.")
    unit: str | None = Field(default=None, description="Unit of measure this type is expressed in, e.g. 'USD'.")
    constraints: list[Any] | dict[str, Any] | str | None = Field(default=None, description="Further rules as the source states them (text or objects), kept and exported as given.")
    iri: str | None = Field(default=None, description="Global identifier (IRI) of this type, e.g. 'https://schema.org/Person'.")
    same_as: str | list[str] | None = Field(default=None, description="IRIs or names of equivalent types in other vocabularies (owl:equivalentClass).")


OntologyArg = Annotated[
    OntologyRules | None,
    Field(description="Ontology constraints of this type (subclass_of, disjoint_with, cardinality, enum, key, unit, constraints, iri, same_as); an empty value removes one."),
]


class SourceInput(BaseModel):
    id: int | None = Field(default=None, description="Existing source id; omit to register a new source.")
    title: str | None = Field(default=None, description="File name, page title or a short label, e.g. 'IMG_2041.jpg'.")
    kind: str | None = Field(default=None, description="Source format such as pdf, image, web, note, conversation, email, or book.")
    uri: str | None = Field(default=None, description="Path or URL of the original, when known.")
    author: str | None = Field(default=None, description="Author, organization, or speaker who created the source.")
    published_on: str | None = Field(default=None, description="Publication or capture date in YYYY-MM-DD format.")
    summary: str | None = Field(default=None, description="What the source is about, in a sentence or two.")
    content: str | None = Field(default=None, description="A short excerpt; save longer parts as passages and keep the full text as the original.")
    original: str | None = Field(default=None, description="Path of the original that is already in the Obsidian vault, relative to the vault, e.g. 'Clippings/Article.md'.")
    original_text: str | None = Field(default=None, description="Full markdown text saved as a new note in the vault's originals folder; passing updated text creates a new note and keeps the old one.")
    original_file: str | None = Field(default=None, description="Absolute path of a local file (PDF, image, document) to copy into the vault as the original; changed files are copied beside the old one.")
    tags: list[str] | dict[str, Any] | None = Field(default=None, description="Classification tags for this source (e.g. ['official', 'filing'] or {'team': 'platform'}), stored as JSON for conflict resolution priority.")
    authority: str | None = Field(default=None, description="Authority grade of this source (e.g. 'official', 'primary', 'secondary', 'unverified', or a numeric rank).")


class PassageInput(BaseModel):
    text: str = Field(description="One idea from the source: verbatim words (kind='quote') or section summary (kind='summary'). Split long text into separate passages.")
    kind: Literal["quote", "summary", "note"] = Field(default="quote", description="quote (words as written), summary (a section in other words) or note (the user's own comment).")
    heading: str | None = Field(default=None, description="Section heading in the original; links then open the original at that heading.")
    locator: str | None = Field(default=None, description="Page, timestamp or line, e.g. 'p. 12', '00:13:20', 'line 40'.")
    terms: list[str] | None = Field(default=None, description="Terms (concepts or entities) the passage is about; missing ones are created as empty concepts.")
    note: str | None = Field(default=None, description="Optional caveat or personal comment attached to this passage.")
    id: int | None = Field(default=None, description="Existing passage id to update in place.")
    status: Literal["unverified", "disputed", "authorized", "superseded", "retracted"] | None = Field(
        default=None, description="Fact-level approval status for this passage: unverified, disputed, authorized, superseded, or retracted."
    )
    authorized_by: str | None = Field(default=None, description="Reviewer or authority who approved this passage.")
    authorized_at: str | None = Field(default=None, description="ISO 8601 timestamp when this passage was authorized.")


class RelationInput(BaseModel):
    relation: str = Field(description="snake_case verb: is_a, part_of, has_part, instance_of, related_to, depends_on, causes, used_for, contrasts_with, same_as, example_of, ...")
    target: str = Field(description="Target Term name; created as an empty concept if it does not exist yet.")
    description: str | None = Field(default=None, description="Optional brief explanation of how the source Term relates to the target Term.")
    evidence: str | None = Field(default=None, description="Quote that supports the link.")
    valid_from: str | int | None = Field(default=None, description="ISO year, year-month, date, or datetime when this relation became valid (e.g. '2025', '2025-01', or '2025-01-01').")
    valid_until: str | int | None = Field(default=None, description="ISO year, year-month, date, or datetime when this relation stopped being valid.")
    superseded_by: str | None = Field(default=None, description="Relation id that superseded this relation.")
    retracted_reason: str | None = Field(default=None, description="Explanation recorded when this relation is retracted.")
    status: Literal["unverified", "disputed", "authorized", "superseded", "retracted"] | None = Field(
        default=None, description="Fact-level approval status for this relation: unverified, disputed, authorized, superseded, or retracted."
    )
    authorized_by: str | None = Field(default=None, description="Reviewer or authority who approved this relation.")
    authorized_at: str | None = Field(default=None, description="ISO 8601 timestamp when this relation was authorized.")


class RelationRef(BaseModel):
    relation: str = Field(description="Exact snake_case relation verb to remove, e.g. 'related_to'.")
    target: str = Field(description="Exact target Term name whose link should be removed.")


SourceArg = Annotated[
    int | SourceInput | None,
    Field(description="Where this came from: an existing source id, or a new source to register (deduplicated by uri or title)."),
]

DEFINE_ENTITY_DESCRIPTION = (
    "Create, extend, or delete a table-backed entity in the personal knowledge store (a Term with typed columns). "
    "Use for countable or filterable facts; search first with search_ontology or list_terms to reuse existing entities. "
    "Use save_concept for prose definitions and save_table_terms for external SQL databases. "
    "Adds new columns without altering existing column types; keys enable upsert in add_records. "
    "Pass delete=true to drop the entity (requires force=true if rows exist, permanently deleting all records). "
    "Returns the entity schema and table metadata."
)


class GlossaryEntry(BaseModel):
    name: str = Field(description="Abbreviation or jargon, e.g. 'MRR'.")
    definition: str = Field(description="What it means, e.g. 'monthly recurring revenue'.")


def _tool_errors(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except OntologyError as exc:
            raise ToolError(str(exc)) from exc
        except sqlite3.IntegrityError as exc:
            # The store's own wording (UNIQUE constraint failed: term.name ...) means nothing to the caller.
            logger.warning("%s: integrity error: %s", fn.__name__, exc)
            raise ToolError(
                f"{fn.__name__} would duplicate or break a link to something already saved (a name, key or reference in use). "
                "Nothing was changed. Look it up with search_ontology or get_term, then update it instead."
            ) from exc
        except sqlite3.Error as exc:
            logger.warning("%s: store error: %s", fn.__name__, exc)
            raise ToolError(f"{fn.__name__} could not read or write the store. Nothing was changed; check_readiness shows its state.") from exc

    return wrapper


# Which group each tool belongs to (AUTO_ONTOLOGY_TOOLSETS). 'answer' is always on.
TOOL_GROUPS: dict[str, str] = {
    **dict.fromkeys(
        ["check_readiness", "search_ontology", "get_term", "describe_table", "find_join_path", "check_answerable",
         "get_query_context", "lookup_values", "validate_sql", "run_sql", "check_answer", "save_example_query", "search",
         "fetch"],
        "answer",
    ),
    **dict.fromkeys(
        ["add_datasource", "scan_datasource", "get_modeling_worklist", "save_table_terms", "list_relationships",
         "set_relationship", "suggest_sql_attributes", "save_sql_attribute", "update_term", "save_glossary"],
        "model",
    ),
    **dict.fromkeys(
        ["define_entity", "add_records", "edit_records", "read_fact", "list_conflicts", "resolve_conflict", "save_concept", "save_passages", "index_vault", "search_text",
         "get_source", "list_terms", "recent_changes", "export_wiki", "audit_rules", "verify_source_authority"],
        "knowledge",
    ),
    **dict.fromkeys(["export_ontology", "import_ontology", "ingest_ontology_anything", "apply_lean_mappings"], "share"),
    **dict.fromkeys(
        ["save_golden_query", "stage_changes", "analyze_impact", "list_change_events", "register_report", "revalidate_impacted"],
        "model",
    ),
}

# Read-only tools outside the 'answer' group that the readonly and analyst presets add.
_REVIEW_TOOLS = frozenset({
    "search_text", "get_source", "list_terms", "recent_changes", "read_fact", "list_conflicts",
    "analyze_impact", "list_change_events", "audit_rules",
})

# Purpose-built tool presets (AUTO_ONTOLOGY_TOOL_PRESET): 'readonly' excludes save_example_query and all writes.
TOOL_PRESETS: dict[str, frozenset[str]] = {
    "readonly": frozenset({
        "check_readiness", "search_ontology", "get_term", "describe_table", "find_join_path",
        "check_answerable", "get_query_context", "lookup_values", "validate_sql", "run_sql",
        "check_answer", "search", "fetch",
    }) | _REVIEW_TOOLS,
    "answer": frozenset(name for name, grp in TOOL_GROUPS.items() if grp == "answer"),
    "analyst": frozenset(name for name, grp in TOOL_GROUPS.items() if grp == "answer") | _REVIEW_TOOLS,
    "modeler": frozenset(name for name, grp in TOOL_GROUPS.items() if grp in ("answer", "model")),
    "knowledge": frozenset(name for name, grp in TOOL_GROUPS.items() if grp in ("answer", "knowledge")),
    "admin": frozenset(TOOL_GROUPS.keys()),
    "all": frozenset(TOOL_GROUPS.keys()),
}


def build_server(settings: Settings | None = None, service: OntologyService | None = None) -> FastMCP:
    settings = settings or Settings.from_env()
    svc = service or OntologyService(settings)
    semantic_on = bool(svc.semantic_status().get("enabled"))
    instructions = guidance.server_instructions(settings.toolsets, semantic=semantic_on)
    logger.info("server instructions: search guidance=%s", "hybrid" if semantic_on else "lexical")
    mcp = FastMCP(
        name="auto-ontology",
        instructions=instructions,
        version=__version__,
        website_url="https://github.com/gogoymh/auto-ontology-mcp",
    )

    preset_tools: frozenset[str] | None = None
    if getattr(settings, "tool_preset", None):
        preset_name = settings.tool_preset
        if preset_name not in TOOL_PRESETS:
            raise OntologyError(f"Unknown tool preset {preset_name!r}; choose from {', '.join(sorted(TOOL_PRESETS))}.")
        preset_tools = TOOL_PRESETS[preset_name]

    def tool(annotations: ToolAnnotations, **kw: Any) -> Callable[[Callable[..., Any]], Any]:
        def deco(fn: Callable[..., Any]) -> Any:
            if preset_tools is not None:
                if fn.__name__ not in preset_tools:
                    return fn
            elif TOOL_GROUPS[fn.__name__] not in settings.toolsets:
                return fn  # not exposed; the function stays importable for tests
            sig = inspect.signature(fn)

            @functools.wraps(fn)
            def guarded(*args: Any, **kwargs: Any) -> Any:
                bound = sig.bind_partial(*args, **kwargs)
                ds_arg = bound.arguments.get("datasource")
                if fn.__name__ == "add_datasource" and not ds_arg:
                    ds_arg = bound.arguments.get("name")
                if (
                    fn.__name__ in ("search_ontology", "check_answerable", "get_query_context")
                    and isinstance(ds_arg, str)
                    and (ds_arg.strip() == "*" or "," in ds_arg)
                ):
                    svc._check_access(datasource=None, tool=fn.__name__)
                else:
                    svc._check_access(
                        datasource=ds_arg if isinstance(ds_arg, str) and ds_arg else None,
                        tool=fn.__name__,
                    )
                if not annotations.read_only_hint and fn.__name__ != "stage_changes":
                    svc.staging.check_write_access()  # before any file is written; the stores check again at commit
                return fn(*args, **kwargs)

            return mcp.tool(annotations=annotations, **kw)(_tool_errors(guarded))

        return deco

    # ------------------------------------------------------------- readiness
    @tool(READ_DB, title="Check datasource and ontology readiness")
    def check_readiness() -> dict[str, Any]:
        """Inspect every registered datasource and the personal knowledge store to report SQL connectivity, modeling coverage (Terms, relationships, SQL attributes), record counts, and recommended next steps. Call at the start of a session or after unexpected failures; use list_terms or describe_table to inspect specific ontology objects instead. Opens registered databases read-only and returns per-datasource status summaries."""
        return svc.check_readiness()

    # ---------------------------------------------------------- datasources
    if settings.allow_datasource_tools:

        @tool(WRITE_DB, title="Register a database datasource")
        def add_datasource(
            name: Annotated[str, Field(description="Short datasource identifier without path separators, e.g. 'shop'.")],
            url: Annotated[
                str,
                Field(
                    description="SQLAlchemy URL, e.g. sqlite:////abs/path/file.db, "
                    "postgresql+psycopg://user:pass@host:5432/db, mysql+pymysql://user:pass@host/db, duckdb:///file.duckdb, "
                    "oracle+oracledb://user:pass@host:1521/?service_name=ORCLPDB1. Or the absolute path of a CSV, TSV, JSON, "
                    "JSONL or XLSX file, or of a folder of them."
                ),
            ],
            description: Annotated[str | None, Field(description="Brief business summary of what this database holds.")] = None,
            schemas: Annotated[list[str] | None, Field(description="Schemas to include (default: all non-system schemas).")] = None,
            scan: Annotated[bool, Field(description="Scan the schema and profile columns immediately after connecting.")] = True,
            tables: Annotated[list[str] | None, Field(description=TABLES_ARG + " Saved with the datasource for later scans.")] = None,
            pii_columns: Annotated[list[str] | None, Field(description=PII_ARG)] = None,
        ) -> dict[str, Any]:
            """Register a relational database by SQLAlchemy URL, or data files by path (each file or sheet becomes a table of a private copy), verify read-only connectivity, and optionally scan its schema. Use only when the user supplies a URL or path; never invent credentials, and use scan_datasource instead to re-read an already registered database. Connections are strictly read-only and never modify the target database. Reusing an existing name updates its URL and saved filter while preserving modeled Terms; fails with the connection or driver error if unreachable."""
            return svc.add_datasource(name, url, description, schemas, scan, tables, pii_columns)

        @tool(WRITE_DB, title="Scan database schema and profiles")
        def scan_datasource(
            datasource: DatasourceArg = None,
            schemas: Annotated[list[str] | None, Field(description="Limit this scan to these database schemas.")] = None,
            profile: Annotated[bool, Field(description="Sample rows to profile columns and verify inferred joins.")] = True,
            tables: Annotated[list[str] | None, Field(description=TABLES_ARG + " Applies to this scan only.")] = None,
            pii_columns: Annotated[list[str] | None, Field(description=PII_ARG)] = None,
        ) -> dict[str, Any]:
            """Re-read a registered database or changed data files to refresh schema, profiles, and inferred joins. Use get_modeling_worklist to inspect unmodeled tables afterwards. The schema_diff reports added or removed tables and columns and before/after values for table kind, declared primary keys, column types, and nullability. Changes after the first scan have a change_event_id you can find in list_change_events. Connects read-only to the database and preserves modeling for unchanged catalog objects."""
            return svc.scan_datasource(datasource, schemas, profile, tables, pii_columns)

    # ------------------------------------------------------------- modeling
    @tool(READ, title="Get unmodeled tables worklist")
    def get_modeling_worklist(
        datasource: DatasourceArg = None,
        limit: Annotated[int, Field(ge=1, le=10, description="Maximum unmodeled or updated tables to return (1-10).")] = 3,
        tables: Annotated[list[str] | None, Field(description="Specific table names to model or re-model instead of the next pending batch.")] = None,
    ) -> dict[str, Any]:
        """Fetch the next batch of unmodeled database tables (or modeled tables with newly scanned columns), including candidate column profiles, foreign keys, linked Terms, and modeling rules. Use while building an ontology over a SQL database, paired with save_table_terms until remaining is 0; use define_entity for personal knowledge entities and describe_table to inspect one table without modeling rules. Returns tables, remaining count, and current_terms for tables with new columns."""
        return svc.get_modeling_worklist(datasource, limit, tables)

    @tool(WRITE_DESTRUCTIVE, title="Save business Terms for a table")
    def save_table_terms(
        table: Annotated[str, Field(description="Physical table name, schema-qualified if needed (e.g. 'sales.orders').")],
        terms: Annotated[list[TermInput], Field(description="Proposed business Terms for this table (usually exactly one Term per table).")],
        column_descriptions: Annotated[
            dict[str, str] | None, Field(description="Optional {column: one-sentence description} map for non-obvious columns.")
        ] = None,
        is_junction: Annotated[
            bool | None, Field(description="Set true only when each row solely associates two or more entities (bridge table).")
        ] = None,
        datasource: DatasourceArg = None,
    ) -> dict[str, Any]:
        """Save business Terms and column mappings for one scanned database table. Use for tables returned by get_modeling_worklist; use update_term to tweak a single existing Term, define_entity for knowledge store tables, and save_concept for prose definitions. Replaces the table's previous Terms (same-named Terms update; unreferenced Terms without SQL attributes are removed; unassigned candidate columns attach to the first Term). Validates atomically so unknown columns, duplicates, or cross-table name clashes save nothing and return every error. New Terms start as draft."""
        return svc.save_table_terms(table, [t.model_dump() for t in terms], column_descriptions, is_junction, datasource)

    @tool(READ, title="List table join relationships")
    def list_relationships(
        status: Annotated[
            Literal["proposed", "accepted", "rejected", "all"],
            Field(description="Filter joins by review status: 'proposed', 'accepted', 'rejected', or 'all'."),
        ] = "proposed",
        table: Annotated[str | None, Field(description="Restrict results to relationships touching this table.")] = None,
        datasource: DatasourceArg = None,
    ) -> dict[str, Any]:
        """List table join relationships with their evidence (declared FK, inferred name/containment scores, or manual), plus multi-role joins, unlinked identifier columns, and ad-hoc query joins not yet recorded. Use to audit the join graph before or during modeling and act with set_relationship; use find_join_path to get the shortest join route between two Terms. Returns grouped relationships, role notes, and review rules."""
        return svc.list_relationships(datasource, status, table)

    @tool(WRITE_DESTRUCTIVE, title="Update a table join relationship")
    def set_relationship(
        action: Annotated[
            Literal["accept", "reject", "add", "update", "delete"],
            Field(description="Operation to perform: accept or reject a proposed join, add a missing one, update metadata/default flag, or delete permanently."),
        ],
        relationship_id: Annotated[str | None, Field(description="Relationship id from list_relationships (alternative to passing source and target).")] = None,
        source: Annotated[str | None, Field(description="Foreign-key column formatted as 'table.column' (used with target when adding or without relationship_id).")] = None,
        target: Annotated[str | None, Field(description="Referenced key column formatted as 'table.column' (used with source).")] = None,
        role: Annotated[str | None, Field(description="Business role when multiple columns reference the same table, e.g. 'billing'.")] = None,
        description: Annotated[str | None, Field(description="Business meaning of this join relationship.")] = None,
        is_default: Annotated[bool | None, Field(description="Set true to mark this join as the default path between its two tables.")] = None,
        datasource: DatasourceArg = None,
    ) -> dict[str, Any]:
        """Modify one join relationship between two table columns: accept or reject a proposed join, add a missing one, update its role/description/default flag, or delete it permanently. Use after reviewing joins in list_relationships; use find_join_path to inspect active routes instead. Identify the join by relationship_id or by source and target ('table.column'). Only accepted joins enter join paths and survive re-scans; action='delete' removes the record permanently while 'reject' preserves the negative decision. Fails if the columns or relationship do not exist."""
        return svc.set_relationship(action, relationship_id, source, target, role, description, is_default, datasource)

    @tool(READ, title="Suggest reusable SQL attributes")
    def suggest_sql_attributes(
        term: Annotated[str | None, Field(description="Restrict candidate mining to one Term name, synonym, or id.")] = None,
        limit: Annotated[int, Field(ge=1, description="Maximum candidate SQL attributes to return (>= 1).")] = 15,
        datasource: DatasourceArg = None,
    ) -> dict[str, Any]:
        """Mine candidate reusable SQL attributes (measures, filters, dimensions, and join patterns) from executed queries, verified examples, bridge tables, and column profiles, alongside promotion rules. Use after Terms are modeled and persist worthwhile candidates with save_sql_attribute; use get_term to inspect attributes already saved on a Term. Returns candidates and a more_available count."""
        return svc.suggest_sql_attributes(datasource, term, limit)

    @tool(WRITE_DB_DESTRUCTIVE, title="Save or delete a SQL attribute")
    def save_sql_attribute(
        term: Annotated[str, Field(description="Owning Term name, synonym, or id.")],
        name: Annotated[str, Field(description="Title Case attribute name, e.g. 'Net Revenue'.")],
        expression: Annotated[
            str | None,
            Field(
                description="SQL in the datasource dialect. measure/dimension/filter: a fragment over the Term's own "
                "table qualified by the bare table name (SUM(order_lines.line_total)). join/query: a full SELECT."
            ),
        ] = None,
        description: Annotated[str | None, Field(description="Business meaning of the expression and when to use it.")] = None,
        kind: Annotated[
            Literal["measure", "filter", "dimension", "join", "query"],
            Field(description="Expression category: 'measure', 'filter', or 'dimension' for single-table fragments; 'join' or 'query' for full SELECT statements."),
        ] = "measure",
        status: Annotated[Literal["draft", "certified", "deprecated"] | None, Field(description="Set 'certified' only after explicit user approval.")] = None,
        delete: Annotated[bool, Field(description="Set true to permanently delete this SQL attribute.")] = False,
        datasource: DatasourceArg = None,
    ) -> dict[str, Any]:
        """Create, update, certify, or permanently delete a named SQL expression attached to a Term. Use to persist candidates from suggest_sql_attributes or reusable business metrics; use save_example_query for full question-and-SQL pairs and update_term for Term definitions. Probes the expression read-only against the database before saving and rejects broken SQL without saving. Editing a certified attribute's expression resets it to draft; delete=true removes it permanently. Values compared with PII columns are stored as ? (in the description as [pii]) and the columns are listed in pii_masked."""
        return svc.save_sql_attribute(term, name, expression, description, kind, status, delete, datasource)

    @tool(WRITE_DESTRUCTIVE, title="Edit, certify, or delete a Term")
    def update_term(
        term: Annotated[str, Field(description="Existing Term name, synonym, or id.")],
        name: Annotated[str | None, Field(description="Replacement business Term name with spaces; omit to keep current name.")] = None,
        description: Annotated[str | None, Field(description="Replacement one-to-two sentence business definition; omit to keep current definition.")] = None,
        synonyms: Annotated[list[str] | None, Field(description="Complete synonym list replacing all existing synonyms.")] = None,
        add_synonyms: Annotated[list[str] | None, Field(description="Additional synonyms to append, e.g. user vocabulary or translations.")] = None,
        status: Annotated[
            Literal["draft", "certified", "deprecated"] | None,
            Field(description="Approval state; pass 'certified' only when a person explicitly confirmed the definition."),
        ] = None,
        note: Annotated[str | None, Field(description="Reviewer note explaining the change or certification.")] = None,
        column_updates: Annotated[list[ColumnUpdate] | None, Field(description="Updates to display names or descriptions of mapped columns.")] = None,
        delete: Annotated[bool, Field(description="Set true to permanently delete this Term, its column mappings, SQL attributes, and relations.")] = False,
        datasource: DatasourceArg = None,
    ) -> dict[str, Any]:
        """Edit metadata, synonyms, column labels, or approval status of one existing Term, or delete it permanently. Use for targeted edits after modeling or to add user synonyms; use save_table_terms to remodel all Terms on a table, save_concept for concept markdown bodies and typed relations, save_glossary for abbreviations, and define_entity(delete=true) to drop knowledge entities. Editing a certified Term's name or description resets it to draft unless status is also passed; delete=true permanently removes the Term, its mappings, SQL attributes, and relations."""
        updates = [c.model_dump() for c in column_updates] if column_updates else None
        return svc.update_term(term, name, description, synonyms, add_synonyms, status, note, updates, delete, datasource)

    @tool(WRITE_DESTRUCTIVE, title="Save or delete glossary entries")
    def save_glossary(
        entries: Annotated[list[GlossaryEntry] | None, Field(description="Glossary abbreviation/jargon entries to create or update.")] = None,
        delete: Annotated[list[str] | None, Field(description="Exact entry names to permanently delete from the selected scope.")] = None,
        global_scope: Annotated[bool, Field(description="Set true to store or delete entries across all datasources instead of one datasource.")] = False,
        datasource: DatasourceArg = None,
    ) -> dict[str, Any]:
        """Create, update, or permanently delete glossary entries mapping abbreviations and internal jargon (e.g. MRR to monthly recurring revenue) in either one datasource or global scope. Use for shorthand expansions that feed search_ontology and get_query_context; use update_term or save_table_terms for column-backed business Terms and save_concept for longer explanations. Same-named entries upsert in place; names passed in delete are permanently removed from the chosen scope."""
        payload = [e.model_dump() for e in entries] if entries else None
        return svc.save_glossary(payload, delete, datasource, global_scope)

    # ------------------------------------------------------- knowledge store
    @tool(WRITE_DESTRUCTIVE, title="Define, alter, or delete a knowledge entity", description=DEFINE_ENTITY_DESCRIPTION)
    def define_entity(
        name: Annotated[str, Field(description="Singular entity (Term) name, e.g. 'Receipt', 'Book', or '운동 기록'.")],
        columns: Annotated[list[EntityColumn] | None, Field(description="Columns to create or append; existing column types cannot be changed.")] = None,
        description: Annotated[str | None, Field(description="One-sentence definition of what one record represents.")] = None,
        table: Annotated[str | None, Field(description="snake_case SQLite table name; required when name is not English.")] = None,
        keys: Annotated[list[str] | None, Field(description="Natural-key column names (e.g. ['isbn']) used to upsert matching rows in add_records.")] = None,
        synonyms: Annotated[list[str] | None, Field(description="Alternate names or translations for this entity.")] = None,
        delete: Annotated[bool, Field(description="Set true to drop the entity (fails while rows exist unless force=true).")] = False,
        force: Annotated[bool, Field(description="Set true with delete=true to permanently delete the entity and all of its records.")] = False,
        ontology: OntologyArg = None,
    ) -> dict[str, Any]:
        cols = [c.model_dump() for c in columns] if columns else None
        rules = ontology.model_dump(exclude_unset=True) if ontology else None
        return svc.knowledge.define_entity(name, cols, description, table, keys, synonyms, delete, force, rules)

    @tool(WRITE, title="Insert or upsert knowledge records")
    def add_records(
        entity: Annotated[str, Field(description="Existing knowledge entity (Term) name, e.g. 'Receipt'.")],
        records: Annotated[
            list[dict[str, Any]],
            Field(
                description="List of record objects mapping column names to values. Strings like '12,000원' or '2026/10/03' are normalized; "
                "ref columns accept an id, name (auto-created when create_missing_refs=true), or object. Optional per record: id (update row), _locator, _evidence, _note, _source. _recorded_at is when the source recorded the value and _superseded_at is when it corrected it."
            ),
        ],
        source: SourceArg = None,
        on_conflict: Annotated[
            Literal["update", "skip", "error", "flag"],
            Field(description="Conflict policy when a record matches an existing row by natural keys or identical values: 'update', 'skip', 'error', or 'flag' (preserve both values in conflicts and mark disputed)."),
        ] = "update",
        create_missing_refs: Annotated[bool, Field(description="Set true to auto-create referenced entity rows (e.g. a new merchant or author) by name.")] = True,
    ) -> dict[str, Any]:
        """Insert or upsert structured records into an existing knowledge entity with source provenance, locators, and supporting quotes. Use after define_entity for countable facts; use edit_records to update or delete existing rows by id, save_concept for prose explanations, and save_passages for searchable document excerpts. Validates the entire batch atomically (normalizing currency/dates and resolving refs) so any invalid record aborts the write and returns all errors. Returns inserted, updated, and skipped ids."""
        src = source.model_dump(exclude_none=True) if isinstance(source, SourceInput) else source
        return svc.knowledge.add_records(entity, records, src, on_conflict, create_missing_refs)

    @tool(WRITE_DESTRUCTIVE, title="Update or delete knowledge records by ID")
    def edit_records(
        entity: Annotated[str, Field(description="Knowledge entity (Term) name whose records to modify, e.g. 'Receipt'.")],
        action: Annotated[
            Literal["update", "delete", "authorize", "supersede", "retract"],
            Field(description="Operation to perform on the specified record ids: 'update' fields, 'delete' permanently, 'authorize' facts, 'supersede' with a replacement record, or 'retract' with a reason."),
        ],
        ids: Annotated[list[int], Field(description="Integer record ids to modify (find them with run_sql or get_source).")],
        values: Annotated[dict[str, Any] | None, Field(description="For update/authorize/supersede/retract: column values and metadata (_locator, _evidence, _note, _valid_from, _valid_until, _status, _authorized_by, _superseded_by, _retracted_reason).")] = None,
        source: SourceArg = None,
    ) -> dict[str, Any]:
        """Update specific fields, transition fact approval/lineage state, or permanently delete existing knowledge entity records by integer id. Use after locating row ids with run_sql or get_source; use add_records to insert or upsert new rows and define_entity to alter columns or drop the whole entity. action='update' modifies supplied columns while recording value history; authorize/supersede/retract manage fact governance and lineage; action='delete' is permanent and fails if referenced."""
        src = source.model_dump(exclude_none=True) if isinstance(source, SourceInput) else source
        return svc.knowledge.edit_records(entity, action, ids, values, src)

    @tool(READ, title="Read a fact at its valid and recorded times")
    def read_fact(
        entity: Annotated[str, Field(description="Name of the knowledge entity.")],
        keys: Annotated[dict[str, Any], Field(description="Values for every declared natural-key column.")],
        field: Annotated[str, Field(description="Name of the property to read.")],
        valid_at: Annotated[str, Field(description="Date when the fact applies.")],
        known_at: Annotated[str, Field(description="RFC 3339 timestamp when the source record was known.")],
    ) -> dict[str, Any]:
        """Fetch the value of a field for a natural key on a valid date, using only records known at the requested timestamp. Returns the matching source titles, locators and quotes, and identifies overlapping values or unknown record times. Use add_records to ingest the cited versions."""
        return svc.knowledge.read_fact(entity, keys, field, valid_at, known_at)

    @tool(READ, title="List fact conflicts across sources")
    def list_conflicts(
        entity: Annotated[str | None, Field(description="Optional knowledge entity name to filter conflicts (e.g. 'Company').")] = None,
        status: Annotated[Literal["open", "resolved", "dismissed", "all"], Field(description="Filter conflicts by status: 'open', 'resolved', 'dismissed', or 'all'.")] = "open",
        record_id: Annotated[int | None, Field(ge=1, description="Optional integer record id to inspect conflicts for one specific row.")] = None,
        limit: Annotated[int, Field(ge=1, le=500, description="Maximum conflict rows to return (1-500).")] = 50,
    ) -> dict[str, Any]:
        """List stored fact conflicts recorded by add_records with on_conflict='flag' when multiple sources disagree on the same entity record. Returns both existing and incoming values, source tags, authority grades, locators, and evidence quotes. Use before resolve_conflict to review disputed facts; use get_source to inspect full provenance for either source."""
        return svc.knowledge.list_conflicts(entity, status, record_id, limit)

    @tool(WRITE, title="Update and resolve fact conflicts")
    def resolve_conflict(
        conflict_id: Annotated[int | None, Field(ge=1, description="Integer conflict id from list_conflicts; omit with decision='policy' to resolve all open conflicts matching entity.")] = None,
        decision: Annotated[
            Literal["policy", "keep_existing", "accept_incoming", "custom", "dismiss"],
            Field(description="Resolution mode: 'policy' (rank by tag_priority and source authority), 'keep_existing', 'accept_incoming', 'custom', or 'dismiss'."),
        ] = "policy",
        tag_priority: Annotated[list[str] | None, Field(description="Ordered list of source tags from highest to lowest priority for policy resolution (e.g. ['official', 'filing', 'blog']).")] = None,
        use_authority: Annotated[bool, Field(description="Set true to compare source authority grades when tag_priority ties or is omitted.")] = True,
        custom_values: Annotated[dict[str, Any] | None, Field(description="Custom column values to write when decision='custom'.")] = None,
        resolved_by: Annotated[str | None, Field(description="Reviewer name or policy identifier recorded on the resolved conflict and authorized fact.")] = None,
        authorize: Annotated[bool, Field(description="Set true to mark the record as authorized once no open conflicts remain on it.")] = False,
        note: Annotated[str | None, Field(description="Optional review note explaining why this resolution was chosen.")] = None,
        entity: Annotated[str | None, Field(description="Optional entity name filter when resolving multiple open conflicts by policy.")] = None,
    ) -> dict[str, Any]:
        """Update and resolve open fact conflicts recorded by add_records(on_conflict='flag') using either a source tag/authority priority policy or manual human review. Use after inspecting candidates with list_conflicts; writes winning values while preserving replaced values in _value_history and optionally marks the record authorized once all its conflicts are settled."""
        return svc.knowledge.resolve_conflict(conflict_id, decision, tag_priority, use_authority, custom_values, resolved_by, authorize, note, entity)

    @tool(WRITE, title="Create or update a knowledge concept")
    def save_concept(
        name: Annotated[str, Field(description="Concept (Term) name in any language, e.g. 'Spaced Repetition'.")],
        description: Annotated[str | None, Field(description="One-sentence business or conceptual definition.")] = None,
        body: Annotated[str | None, Field(description="Markdown wiki body replacing the current body: overview, mechanics, examples, open questions.")] = None,
        append_body: Annotated[str | None, Field(description="Markdown section appended to the current body without replacing existing text.")] = None,
        synonyms: Annotated[list[str] | None, Field(description="Additional synonyms to append to this concept.")] = None,
        relations: Annotated[list[RelationInput] | None, Field(description="Typed directed links from this concept to other Terms.")] = None,
        remove_relations: Annotated[list[RelationRef] | None, Field(description="Existing typed links to unlink from this concept.")] = None,
        source: SourceArg = None,
        locator: Annotated[str | None, Field(description="Location in the source (page, chapter, heading, or timestamp).")] = None,
        evidence: Annotated[str | None, Field(description="Supporting quote from the source.")] = None,
        status: Annotated[Literal["draft", "certified", "deprecated"] | None, Field(description="Set 'certified' only when the user explicitly confirms.")] = None,
        datasource: Annotated[str | None, Field(description="Target datasource; defaults to 'knowledge', or pass a database datasource to document its Terms.")] = None,
        ontology: OntologyArg = None,
    ) -> dict[str, Any]:
        """Create or update a concept Term with a one-sentence definition, markdown wiki body, typed relations, and source provenance. Use for ideas, frameworks, or documenting existing entity Terms; use define_entity and add_records for countable facts, save_passages for document excerpts, and update_term(delete=true) to delete a Term. body replaces existing prose while append_body adds to it; missing relation targets are created as empty stub concepts. Editing a certified concept resets its status to draft. Values that code in the text compares with PII columns are stored as ? and listed in pii_masked."""
        src = source.model_dump(exclude_none=True) if isinstance(source, SourceInput) else source
        rels = [r.model_dump() for r in relations] if relations else None
        removes = [r.model_dump() for r in remove_relations] if remove_relations else None
        rules = ontology.model_dump(exclude_unset=True) if ontology else None
        return svc.knowledge.save_concept(name, description, body, append_body, synonyms, rels, removes, src, locator, evidence, status, datasource, rules)

    @tool(WRITE_DESTRUCTIVE, title="Save or replace source passages")
    def save_passages(
        passages: Annotated[list[PassageInput] | None, Field(description="Excerpts or section summaries to insert or update (up to 200 per call).")] = None,
        source: SourceArg = None,
        delete_ids: Annotated[list[int] | None, Field(description="Passage ids to permanently delete (confirm with the user first).")] = None,
        replace: Annotated[
            bool,
            Field(description="Set true when re-ingesting a revised source: passages becomes the complete set and unmentioned passages of that source are permanently deleted."),
        ] = False,
    ) -> dict[str, Any]:
        """Store, update, replace, or delete searchable excerpts and section summaries for one source document, linked to Terms and an Obsidian vault original. Use for articles, papers, books, or notes you want searchable via search_text; use add_records for structured facts and save_concept for concept definitions. Identical text from the same source updates in place; replace=true requires source and passages and permanently prunes stale passages; delete_ids permanently removes specified passages. Returns inserted, updated, unchanged, deleted ids, and any stub concepts created."""
        src = source.model_dump(exclude_none=True) if isinstance(source, SourceInput) else source
        items = [x.model_dump(exclude_none=True) for x in passages] if passages else None
        return svc.knowledge.save_passages(items, src, delete_ids, replace)

    @tool(WRITE, title="Index the notes of the Obsidian vault")
    def index_vault(
        path: Annotated[str | None, Field(description="Folder inside the vault to index, relative to it (default: the whole vault).")] = None,
        exclude: Annotated[list[str] | None, Field(description="Vault-relative globs of notes or folders to leave out, e.g. ['Templates/*', '*.excalidraw.md'].")] = None,
        dry_run: Annotated[bool, Field(description="Report what would be added, changed, moved or removed without writing anything.")] = False,
        limit: Annotated[int, Field(ge=1, le=5000, description="Most notes to write in one call; call again for the rest.")] = 500,
    ) -> dict[str, Any]:
        """Store the user's Obsidian vault in the knowledge store without a model: each markdown note becomes a source, a concept Term and one passage per heading, and [[wikilinks]] between notes become links_to relations. Call it first when the user mentions their notes or vault, before search_text and relation SQL, and again after edits: unchanged notes are skipped, changed ones re-read, deleted ones removed, moved ones keep ids. Do not copy vault notes into save_passages. Skips .obsidian, .trash, export pages and unsafe files with reasons. Returns counts, unresolved_links, skipped and warnings."""
        return svc.knowledge.index_vault(path, exclude, dry_run, limit)

    @tool(READ, title="Full-text search in the knowledge store")
    def search_text(
        query: Annotated[str, Field(description="Words to search for as written in sources, passages, or Term bodies (any language).")],
        kinds: Annotated[
            list[Literal["passage", "term", "source"]] | None,
            Field(description="Restrict hits to 'passage', 'term', or 'source' (default: all three)."),
        ] = None,
        source: Annotated[int | None, Field(ge=1, description="Restrict results to passages belonging to this integer source id.")] = None,
        term: Annotated[str | None, Field(description="Restrict results to passages linked to this Term name.")] = None,
        limit: Annotated[int, Field(ge=1, le=50, description="Maximum ranked hits to return (1-50).")] = 10,
        authorized: Annotated[bool, Field(description="Set true to return only authorized facts and exclude unverified or disputed hits.")] = False,
    ) -> dict[str, Any]:
        """Run BM25 full-text, compound-substring, and optional local hybrid vector search across knowledge store passages, Term bodies, and sources. Use when searching inside stored prose or quotes; use search_ontology to search structured schema catalogs across any datasource, and get_source to inspect everything from one source. Strips Korean particles, falls back to any-word matching, and fuses local embeddings via RRF when the semantic extra is installed. Passage hits include truncated and passage_ref for reopening the full text with get_source. Returns ranked snippets, disputed warnings, Obsidian [[links]], fts_query, and a SQL example."""
        return svc.knowledge.search_text(query, list(kinds) if kinds else None, limit, source, term, authorized=authorized)

    @tool(READ, title="Inspect a knowledge source and provenance")
    def get_source(
        source: Annotated[str, Field(description="Source id (e.g. '3' or 'source:3') or a substring of its title.")],
        passage_ref: Annotated[str | None, Field(description="Passage reference from search_text. Requires a numeric source id.")] = None,
    ) -> dict[str, Any]:
        """Retrieve one knowledge source by id or title substring together with its Obsidian original path and every item derived from it (entity records, concepts, relations, and passages). Use to cite provenance or audit what a document contributed; use search_text to find sources by content and describe_table for physical database tables. With passage_ref, return the full matching passage, source metadata, current fact status and warnings. Search again if the reference is unavailable."""
        return svc.knowledge.get_source(source, passage_ref)

    @tool(READ, title="List Terms in a datasource")
    def list_terms(
        kind: Annotated[
            Literal["all", "entity", "concept"],
            Field(description="Filter Terms by kind: 'all', 'entity' (table-backed records), or 'concept' (markdown definitions)."),
        ] = "all",
        status: Annotated[Literal["draft", "certified", "deprecated"] | None, Field(description="Filter to Terms with this approval status.")] = None,
        limit: Annotated[int, Field(ge=1, le=500, description="Maximum Terms per page (1-500).")] = 200,
        offset: Annotated[int, Field(ge=0, description="Zero-based pagination offset (>= 0).")] = 0,
        datasource: DatasourceArg = None,
    ) -> dict[str, Any]:
        """List a paginated index of every Term (entities and concepts) in one datasource with one-line definitions, status, synonyms, record/relation counts, and empty-stub flags. Use to browse the catalog or check existing Terms before creating new ones; use search_ontology for keyword search and get_term for one Term's complete details. Returns total count, offset, and paged term summaries."""
        return svc.list_terms(datasource, kind, status, limit, offset)

    @tool(READ, title="List recent ontology and knowledge changes")
    def recent_changes(
        limit: Annotated[int, Field(ge=1, le=500, description="Maximum changelog entries to return, newest first (1-500).")] = 30,
    ) -> dict[str, Any]:
        """Return the newest changelog entries across all datasources and the personal knowledge store, recording Terms, records, concepts, relationships, passages, and SQL attributes added, updated, certified, or deleted. Use to review recent session activity or answer 'what changed lately'; use check_readiness for current aggregate counts and get_term for a Term's current state. Returns up to limit entries ordered newest first with timestamps and action details."""
        return svc.recent_changes(limit)

    @tool(WRITE, title="Export ontology as an Obsidian vault")
    def export_wiki(datasource: DatasourceArg = None) -> dict[str, Any]:
        """Generate an Obsidian-compatible markdown vault for one datasource (defaulting to the knowledge store): one page per Term with synonym aliases, [[links]], and passages, one per source, plus index.md and log.md. Use to browse or inspect the knowledge graph in Obsidian; use export_ontology to serialize the semantic layer as a single portable YAML/JSON file. Writes into AUTO_ONTOLOGY_VAULT/auto-ontology (or ~/.auto-ontology-mcp/wiki/<datasource>), prunes only previously generated pages, never alters originals, and is strictly one-way (Obsidian edits are not read back)."""
        return svc.export_wiki(datasource)

    # -------------------------------------------------------------- reading
    @tool(READ, title="Search ontology catalog by keyword")
    def search_ontology(
        query: Annotated[str, Field(description="Lexical keywords to match: a business noun, metric, column name, or stored value.")],
        kinds: Annotated[
            list[Literal["term", "attribute", "sql_attribute", "glossary", "table", "example", "source", "value"]] | None,
            Field(description="Restrict matches to specific catalog object kinds (default: all kinds)."),
        ] = None,
        limit: Annotated[int, Field(ge=1, le=50, description="Maximum ranked hits to return (1-50).")] = 10,
        datasource: MultiDatasourceArg = None,
    ) -> dict[str, Any]:
        """Search one or several datasources' ontology catalogs (pass '*' or 'retail,targets,knowledge') across Terms, mapped columns, SQL attributes, glossary entries, verified examples, sources, unmodeled tables, and knowledge record values. Use as the primary discovery tool when exact names are unknown; use list_terms to browse all Terms, get_term for one Term, and search_text for deep knowledge-store prose search. Merges ranked hits with datasource tags and blends local embeddings when installed."""
        return svc.search_ontology(query, list(kinds) if kinds else None, limit, datasource)

    @tool(READ, title="Get full details of one Term")
    def get_term(
        term: Annotated[str, Field(description="Exact Term name, synonym, or id.")],
        datasource: DatasourceArg = None,
    ) -> dict[str, Any]:
        """Retrieve complete business and schema details for one Term: definition, status, synonyms, markdown body, mapped columns with sample values/formats, SQL attributes, join conditions, typed relations, sources, and knowledge record counts. Use to explain 'what is X' or inspect one known Term; use search_ontology when the Term name is unknown, list_terms to browse all Terms, describe_table for raw physical columns, and get_query_context when gathering multi-Term SQL context. Fails with closest Term suggestions if unmatched."""
        return svc.get_term(term, datasource)

    @tool(READ, title="Describe a physical database table")
    def describe_table(
        table: Annotated[str, Field(description="Physical table name, schema-qualified if needed (e.g. 'sales.orders').")],
        datasource: DatasourceArg = None,
    ) -> dict[str, Any]:
        """Inspect one physical table's complete catalog metadata: all columns (including unmapped ones), keys, partition key, junction flag, attached Terms and attributes, join relationships, and SQL attributes. Use to verify raw table structure or unmapped columns; use get_term for business meaning, get_query_context for multi-Term SQL generation, and get_source for knowledge provenance. Fails with closest table name suggestions if the table does not exist."""
        return svc.describe_table(table, datasource)

    @tool(READ, title="Find shortest join path between Terms")
    def find_join_path(
        source: Annotated[str, Field(description="Starting Term name or physical table name.")],
        target: Annotated[str, Field(description="Destination Term name or physical table name.")],
        datasource: DatasourceArg = None,
    ) -> dict[str, Any]:
        """Compute the shortest chain of accepted relationships between two Terms or tables, returning ON conditions, a ready FROM/JOIN clause, fan-out warnings, shared-parent caveats, and alternative join roles (e.g. billing vs delivery city). Use when checking one specific pairwise join; use get_query_context to assemble columns, attributes, and joins for a full multi-Term query, and list_relationships to review unapproved joins. Returns found=false when no accepted path connects them."""
        return svc.find_join_path(source, target, datasource)

    # ------------------------------------------------------------ answering
    @tool(READ, title="Check if the ontology covers a question")
    def check_answerable(
        question: Annotated[str, Field(description="The user's natural-language question.")],
        entities: Annotated[
            list[str] | None,
            Field(description="1-5 entity phrases extracted from the question in the ontology's language. " + guidance.ENTITY_RULES),
        ] = None,
        datasource: MultiDatasourceArg = None,
    ) -> dict[str, Any]:
        """Evaluate before writing SQL whether one or several datasources (pass '*' or a comma-separated list) cover every entity in a user question, returning per-entity coverage with datasource tags, cross-source join key hints when entities span sources, an overall verdict, and next steps. Call first in the answering workflow and then call get_query_context for covered Terms; do not substitute uncovered metrics. Use search_ontology for ad-hoc keyword exploration instead."""
        return svc.check_answerable(question, entities, datasource)

    @tool(READ, title="Assemble SQL query context for Terms")
    def get_query_context(
        terms: Annotated[list[str], Field(description="List of Term names, 'datasource.Term' qualifiers, synonyms, or ids needed to answer the question.")],
        question: Annotated[str | None, Field(description="User question used to retrieve matching verified example SQL queries.")] = None,
        datasource: MultiDatasourceArg = None,
        authorized: Annotated[bool, Field(description="Set true to filter concept relations to authorized facts and include authorized-only SQL guidance.")] = False,
    ) -> dict[str, Any]:
        """Assemble everything needed to write SQL for Terms in one or several datasources (pass '*' or 'a,b'): qualified tables ('datasource.table' across sources), mapped columns with samples/formats, SQL attributes, internal join paths, cross_source_joins candidates with key-format and fan-out cautions, examples, glossary, and SQLite multi-source rules. Call after check_answerable instead of separate get_term, describe_table, and find_join_path calls; use lookup_values next for filter literals."""
        return svc.get_query_context(terms, question, datasource, authorized=authorized)

    @tool(READ_DB, title="Look up stored values in a column")
    def lookup_values(
        column: Annotated[str, Field(description="Target column formatted as 'table.column' (or 'schema.table.column').")],
        contains: Annotated[str | None, Field(description="Case-insensitive substring to filter values; omit to return the most frequent values.")] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="Maximum distinct values to return (1-100).")] = 20,
        datasource: DatasourceArg = None,
    ) -> dict[str, Any]:
        """Query live distinct values stored in one column ('table.column') to ground exact literal filters (places, products, statuses) before writing SQL. Use after get_query_context whenever a WHERE filter value is uncertain; use search_ontology to find which table or column holds a concept. Returns matching values with row counts, close spelling suggestions when contains matches nothing, or top values when contains is omitted."""
        return svc.lookup_values(column, contains, limit, datasource)

    @tool(READ_DB, title="Validate a SQL query against the ontology")
    def validate_sql(
        sql: Annotated[str, Field(description="Single read-only SELECT statement in the datasource's SQL dialect.")],
        datasource: DatasourceArg = None,
        question: Annotated[
            str | None,
            Field(description="User question; percentages in it are checked against the scale of filtered columns, and years, time windows, top-N, ordering, shares, scales and distinct counts it states are checked against the query."),
        ] = None,
    ) -> dict[str, Any]:
        """Validate a single SELECT query without returning rows: enforces the read-only guard, checks table/column names, verifies joins and default roles, flags near-miss literals, percent-vs-fraction scale mismatches, one-to-many fan-out under aggregations, and conditions the question states that the query drops (a year, a time window, top-N, ordering, a share), and runs a database dry run. Qualify each table by datasource (demo.states JOIN targets.targets); it runs in SQLite. Always call before run_sql and pass question; use run_sql only after fixing every error. Returns ok, errors, warnings, and the draft/certified status of relied-on Terms."""
        return svc.validate_sql(sql, datasource, question)

    @tool(READ_DB, title="Execute a read-only SQL query")
    def run_sql(
        sql: Annotated[str, Field(description="Single read-only SELECT statement in the datasource's SQL dialect.")],
        question: Annotated[
            str | None,
            Field(description="User question logged with the query for provenance and used to check percent-vs-fraction thresholds and the years, top-N, ordering and shares it states."),
        ] = None,
        max_rows: Annotated[int, Field(ge=1, description="Maximum rows to return (>= 1; capped by the server's AUTO_ONTOLOGY_MAX_ROWS limit).")] = 100,
        datasource: DatasourceArg = None,
        authorized: Annotated[bool, Field(description="Set true to restrict knowledge-store fact tables in the query to authorized rows only.")] = False,
        policy: Annotated[
            Literal["explore", "verify", "report"] | None,
            Field(description="Execution policy: 'explore' (warn only), 'verify' (block on validation errors), or 'report' (strict validation + authorized knowledge facts + review metadata)."),
        ] = None,
        current: Annotated[
            bool,
            Field(description="Set true to answer with what is true now: knowledge-store entity tables, term_relations and passages in the query are limited to rows that are not superseded or retracted (old versions and withdrawn facts stay in the tables otherwise). Unverified and disputed rows stay; authorized=true is stricter. Ignored on other datasources."),
        ] = False,
    ) -> dict[str, Any]:
        """Execute one read-only SELECT query against a registered datasource and return columns, rows, row_count, truncated flag, relied-on Terms (with draft/certified status), and warnings. Qualify a table with a registered datasource name (FROM demo.states JOIN targets.targets) to read several sources in one query; the combined query runs in SQLite. Call after validate_sql passes; use lookup_values to inspect single-column values instead. Refuses writes, DDL, multiple statements, and uncataloged tables on a read-only connection, and logs the query with question for provenance."""
        return svc.run_sql(sql, question, max_rows, datasource, authorized=authorized, policy=policy, current=current)

    @tool(READ_DB, title="Check an answer's figures against its query rows")
    def check_answer(
        answer: Annotated[str, Field(description="The answer text you are about to send to the user, as written.")],
        query_id: Annotated[
            str | None,
            Field(description="The query_id run_sql returned for the query this answer reports. Omit it and sql for an answer written from search, fetch or search_text: only the knowledge store's superseded and retracted facts are checked then."),
        ] = None,
        sql: Annotated[
            str | None,
            Field(description="The SQL the answer reports, run again when query_id is missing or no longer kept."),
        ] = None,
        question: Annotated[str | None, Field(description="User question; numbers it states are not checked against the rows.")] = None,
        earlier: Annotated[
            str | None,
            Field(description="Text written before the final query ran (assumptions, a draft); its figures the rows do not hold are flagged."),
        ] = None,
        datasource: DatasourceArg = None,
    ) -> dict[str, Any]:
        """Validate the figures a written answer cites against the rows of the query it reports, before replying. Call after run_sql with its query_id. A figure is backed by a cell, the row count, a column sum or mean, or a difference, ratio or share (K/M/B, 만/억, % understood); years, dates, ranks, small counts and numbers in the question or SQL are skipped. ok=false flags a different query, an empty result or an earlier draft, and verdict retired flags figures or quotes of superseded or retracted knowledge facts with what replaced them. Without query_id and sql only that check runs, for answers from search or fetch."""
        return svc.check_answer(answer, query_id, sql, question, earlier, datasource)

    @tool(WRITE_DB, title="Save a verified example SQL query")
    def save_example_query(
        question: Annotated[str, Field(description="Natural-language question in the user's words.")],
        sql: Annotated[str, Field(description="Validated read-only SELECT query that correctly answered the question.")],
        note: Annotated[str | None, Field(description="Optional rationale explaining business rules, filters, or exclusions in this SQL.")] = None,
        datasource: DatasourceArg = None,
    ) -> dict[str, Any]:
        """Store a user-confirmed question and SQL pair so get_query_context surfaces it for similar future questions and suggest_sql_attributes can mine reusable logic from it. Call only after the user confirms an answer is correct; use save_sql_attribute for standalone reusable expressions instead. Validates the SQL against the ontology and database first (saving nothing if validation fails); saving the same question again updates its SQL in place. Values compared with PII columns are stored as ? (in the question and note as [pii]) and the columns are listed in pii_masked."""
        return svc.save_example_query(question, sql, note, datasource)

    # --------------------------------------------------------- import/export
    @tool(READ, title="Export semantic layer as YAML or JSON")
    def export_ontology(
        format: Annotated[Literal["yaml", "json"], Field(description="Output serialization format: 'yaml' (human-readable) or 'json'.")] = "yaml",
        datasource: DatasourceArg = None,
        known_entities: Annotated[
            bool,
            Field(
                description="Set true to put a known_entities list first in the document: one {type, name, aliases, keys} item per current record, "
                "as Ontology Anything's --known-entities reads it, so the same file serves --schema and --known-entities. "
                "Superseded and retracted records go to retired_entities with their status and successor. "
                f"Lists at most {KNOWN_ENTITIES_LIMIT} records and notes a cut in known_entities_truncated."
            ),
        ] = False,
        records: Annotated[
            bool,
            Field(
                description="Set true to add records: {Entity: [rows]} with each row's _status, _superseded_by (by keys), valid time, "
                "retraction reason and _value_history, as ingest_ontology_anything takes them back. PII columns are left out."
            ),
        ] = False,
    ) -> dict[str, Any]:
        """Serialize one datasource's entire semantic layer as a single YAML or JSON document containing tables, relationships, Terms with column mappings, SQL attributes, concepts, typed relations, glossary entries, and example queries. Use for backup, review, version control, or migrating via import_ontology; use export_wiki to render Obsidian markdown pages instead. Record rows are left out unless known_entities=true lists current names and keys (retired ones apart) or records=true carries every row with its fact status and history for a lossless move."""
        return svc.export_ontology(datasource, format, known_entities, records=records)

    @tool(WRITE_DESTRUCTIVE, title="Import semantic layer document")
    def import_ontology(
        document: Annotated[str, Field(description="YAML or JSON ontology document previously produced by export_ontology.")],
        datasource: DatasourceArg = None,
    ) -> dict[str, Any]:
        """Import a YAML or JSON semantic layer document produced by export_ontology into an already scanned datasource, matching tables and columns by name. Prerequisite: register and scan the target datasource first with add_datasource or scan_datasource; use save_table_terms or update_term for incremental single-table edits. Upserts same-named items and replaces each imported table's Terms as in save_table_terms; items with missing tables, columns, or invalid SQL are skipped and listed (partial apply). Recreates missing knowledge entities empty without importing record rows."""
        return svc.import_ontology(document, datasource)

    # ------------------------------------------------- staging and rollback
    @tool(WRITE_DESTRUCTIVE, title="Save or delete a golden regression query")
    def save_golden_query(
        name: Annotated[str, Field(description="Short unique label of the regression question, e.g. 'active customers'.")],
        sql: Annotated[str | None, Field(description="Read-only SELECT whose result must keep holding after every staged change.")] = None,
        expect_rows: Annotated[int | None, Field(ge=0, description="Exact number of rows the query must return.")] = None,
        min_rows: Annotated[int | None, Field(ge=0, description="Fewest rows the query may return, e.g. 1 for 'must not come back empty'.")] = None,
        max_rows: Annotated[int | None, Field(ge=0, description="Most rows the query may return, e.g. to catch a join that fans out.")] = None,
        datasource: DatasourceArg = None,
        delete: Annotated[bool, Field(description="Set true to permanently remove the golden query with this name.")] = False,
        expected_values: Annotated[dict[str, Any] | list[dict[str, Any]] | None, Field(description="Expected column values for row 0 (dict) or multiple rows (list of dicts).")] = None,
        tolerance: Annotated[float | None, Field(ge=0, description="Absolute numeric tolerance for expected_values comparisons.")] = None,
        rel_tolerance: Annotated[float | None, Field(ge=0, description="Relative numeric tolerance (e.g. 0.01 for 1%) for expected_values.")] = None,
        max_duplicate_rate: Annotated[float | None, Field(ge=0, le=1, description="Maximum allowed duplicate row fraction (0.0 to 1.0).")] = None,
        duplicate_key_columns: Annotated[list[str] | None, Field(description="Key column names to check for duplicates.")] = None,
        ledger_sql: Annotated[str | None, Field(description="Read-only ledger SQL query whose aggregate must reconcile with this query.")] = None,
        reconcile_column: Annotated[str | None, Field(description="Column name to reconcile between sql and ledger_sql.")] = None,
        reconcile_tolerance: Annotated[float | None, Field(ge=0, description="Absolute tolerance for ledger reconciliation.")] = None,
    ) -> dict[str, Any]:
        """Save, update or delete a golden query: a representative read-only SQL question with row-count, expected value/tolerance, duplicate-rate, and ledger reconciliation assertions that stage_changes runs on every verify. Register a few before letting an AI write mappings, records or schema on its own; use save_example_query for confirmed answers that guide get_query_context instead. The SQL is checked to be read-only when saved; the same name updates in place."""
        return svc.staging.save_golden_query(
            name, sql, expect_rows, min_rows, max_rows, datasource, delete,
            expected_values=expected_values, tolerance=tolerance, rel_tolerance=rel_tolerance,
            max_duplicate_rate=max_duplicate_rate, duplicate_key_columns=duplicate_key_columns,
            ledger_sql=ledger_sql, reconcile_column=reconcile_column, reconcile_tolerance=reconcile_tolerance,
        )

    @tool(WRITE_DESTRUCTIVE, title="Stage, verify, commit or roll back changes")
    def stage_changes(
        action: Annotated[
            Literal["begin", "verify", "commit", "rollback", "finish", "status", "recover"],
            Field(description="begin (snapshot the stores), verify (run golden queries and the disputed check), commit, rollback, "
                  "finish (verify, then commit on pass or roll back on failure), status, or recover (after abnormal termination)."),
        ],
        label: Annotated[str | None, Field(description="With begin: what the staged batch of changes is, e.g. 'import minutes.pdf'.")] = None,
        max_disputed_increase: Annotated[
            int | None, Field(ge=0, description="With verify or finish: how many new disputed facts are tolerated (default: 0 in report policy, else 5 or half the count at begin).")
        ] = None,
        force: Annotated[bool, Field(description="With commit or recover: force commit without verify or recover a live session.")] = False,
        owner: Annotated[str | None, Field(description="Optional owner identifier for staging ownership enforcement.")] = None,
        exclusive: Annotated[bool, Field(description="With begin: refuse every write of other sessions while staging is open; they can still read.")] = False,
        policy: Annotated[Literal["explore", "verify", "report"] | None, Field(description="With verify or finish: 'report' enforces max_disputed_increase=0.")] = None,
    ) -> dict[str, Any]:
        """Run autonomous writes as a transaction: begin snapshots the ontology and knowledge stores, then write with define_entity, add_records or save_table_terms; verify runs every save_golden_query check and flags a surge of disputed facts; commit keeps the changes; rollback restores the snapshot, keeps every row other sessions saved meanwhile, and lists in conflicts each row both sides changed (the other session's value stays). finish does verify and then commit or rollback in one call."""
        st = svc.staging
        if action == "begin":
            return st.begin(label, owner=owner, exclusive=exclusive)
        if action == "verify":
            return st.verify(max_disputed_increase, policy=policy, owner=owner)
        if action == "commit":
            return st.commit(force, owner=owner)
        if action == "rollback":
            return st.rollback(owner=owner)
        if action == "recover":
            return st.recover(force=force)
        if action == "finish":
            return st.finish(max_disputed_increase, policy=policy, owner=owner)
        return st.status()

    # ------------------------------------------------ change impact (model)

    @tool(READ, title="Find what a change affects")
    def analyze_impact(
        tables: ImpactTables = None,
        columns: ImpactColumns = None,
        terms: ImpactTerms = None,
        source_id: ImpactSource = None,
        datasource: DatasourceArg = None,
    ) -> dict[str, Any]:
        """List the facts, example queries, golden queries and registered reports a change touches. Call after a document revision, schema change or metric edit, before revalidate_impacted; name at least one of tables, columns, terms or source_id. Returns the impacted items and totals, including how many are registered in all."""
        impact.require_change_target(tables, columns, terms, source_id)
        return impact.analyze_impact(svc, datasource=datasource, tables=tables, columns=columns, terms=terms, source_id=source_id)

    @tool(WRITE_DB, title="Re-run only what a change affects")
    def revalidate_impacted(
        tables: ImpactTables = None,
        columns: ImpactColumns = None,
        terms: ImpactTerms = None,
        source_id: ImpactSource = None,
        datasource: DatasourceArg = None,
    ) -> dict[str, Any]:
        """Run analyze_impact for the same change, then re-run only the impacted golden queries and reports and re-validate the impacted example queries; unrelated ones are skipped and counted. Use after a document revision or schema change instead of re-running everything. Records each report's last status. Returns all_passed and per-item results."""
        return impact.revalidate_change(svc, datasource=datasource, tables=tables, columns=columns, terms=terms, source_id=source_id)

    @tool(WRITE_DB, title="Register a report for impact tracking")
    def register_report(
        name: Annotated[str, Field(description="Unique report name, e.g. 'Monthly Orders Report'; the same name updates it.")],
        sql: Annotated[str, Field(description="Read-only SELECT the report runs.")],
        question: Annotated[str | None, Field(description="Question the report answers.")] = None,
        terms: Annotated[list[str] | None, Field(description="Terms or metrics the report relies on, so a change to them flags it.")] = None,
        policy: Annotated[Literal["explore", "verify", "report"], Field(description="Execution policy used when it is revalidated.")] = "report",
        datasource: DatasourceArg = None,
    ) -> dict[str, Any]:
        """Register or update a named report so analyze_impact can find it and revalidate_impacted can re-run it after a change. Use for recurring reports people rely on; use save_golden_query for row-count assertions and save_example_query for answered questions. The SQL is checked to be read-only."""
        return impact.register_report(svc, name, sql, datasource=datasource, question=question, terms=terms, policy=policy)

    @tool(READ, title="List detected changes")
    def list_change_events(
        kind: Annotated[
            Literal["document_revision", "schema_change", "metric_change"] | None,
            Field(description="Only this kind of change (default: all)."),
        ] = None,
        limit: Annotated[int, Field(ge=1, le=500, description="Maximum events, newest first (1-500).")] = 50,
    ) -> dict[str, Any]:
        """List detected document revisions, schema changes and metric edits, newest first, each with its diff and the impact found at the time. Use to answer 'what changed and what did it affect'; use recent_changes for the full write log."""
        return {"events": impact.list_change_events(svc, kind=kind, limit=limit)}

    # ------------------------------------------- rules and authority (knowledge)
    @tool(READ, title="Audit ontology rules against records")
    def audit_rules(
        entity: Annotated[str | None, Field(description="Only this knowledge entity (default: all).")] = None,
    ) -> dict[str, Any]:
        """Validate knowledge records against their entities' rules (required, enum, pattern): lists enforced rules, rules only stored, and each violating row. Use after add_records or ingest_ontology_anything, and before trusting a report on that entity."""
        return svc.knowledge.audit_rules(entity)

    @tool(WRITE, title="Verify a source's authority (admin)")
    def verify_source_authority(
        source_id: Annotated[int, Field(ge=1, description="Source id from get_source or ingest_ontology_anything.")],
        authority: Annotated[str, Field(description="Authority the reviewer confirms: official, primary, secondary, unverified, or a rank.")],
        verified_by: Annotated[str, Field(description="Reviewer name recorded with the verification.")],
        note: Annotated[str | None, Field(description="Why this grade was given.")] = None,
    ) -> dict[str, Any]:
        """Store a reviewer's verified authority for a source, kept apart from the grade the ingestor claimed; resolve_conflict then trusts the verified grade. For an admin who did not ingest the source; find the id with get_source. Returns both grades and authority_mismatch when the claim was higher."""
        return svc.knowledge.verify_source_authority(source_id, authority, verified_by, note)

    # ------------------------------------------------ Ontology Trilogy (share)
    @tool(WRITE_DESTRUCTIVE, title="Ingest Ontology Anything output")
    def ingest_ontology_anything(
        payload: Annotated[str, Field(description="JSON printed by 'ontology-anything extract <file> -f auto_ontology_mcp': source, entities, records, concepts, passages, glossary, held.")],
    ) -> dict[str, Any]:
        """Import Ontology Anything's extraction into the knowledge store: defines entities, upserts records, saves concepts and replaces the source's passages. Re-sending the same document is deduplicated; a revised one records a change event (then call revalidate_impacted with its source_id). Keys match the current record, not superseded or retracted ones; an older value is never written back over it but listed in stale_facts (apply a real change with edit_records supersede). Returns what was stored, held facts, the rule audit, and warnings when a vault note could not be linked."""
        return trilogy.ingest_ontology_anything(svc, trilogy.parse_payload(payload, "ontology_anything"))

    @tool(WRITE_DB, title="Apply Meta Ontology Lean mappings")
    def apply_lean_mappings(
        mappings: Annotated[str, Field(description="JSON from 'meta-ontology export --to auto-ontology-mcp': term_relations [{name, relation, target}], relationships [{source, target}] as 'table.column', skipped, fact_conflicts and derived_from.")],
        datasource: Annotated[str, Field(description="Datasource the joins belong to.")] = "knowledge",
    ) -> dict[str, Any]:
        """Save Term relations and joins checked in Meta Ontology Lean. Before applying joins, run ingest_ontology_anything or scan_datasource for their tables. You can apply Term relations and review diagnostics before registering a datasource. Returns mapping_verification from Lean and data_verification from live join containment. Review any joins_skipped and fact_conflicts in the result. When present, derived_from lists report and source hashes and warns about count mismatches."""
        return trilogy.apply_meta_ontology_lean(svc, trilogy.parse_payload(mappings, "lean"), datasource=datasource)

    # ------------------------------------------- ChatGPT connectors / research
    @tool(READ, title="Search ontology documents for connectors")
    def search(
        query: Annotated[str, Field(description="Lexical search words (Term names, table names, columns, or source titles) matched across all datasources.")],
    ) -> dict[str, Any]:
        """Search Terms, tables, and sources across all datasources and return compact {id, title, url} connector records for follow-up with fetch. Intended exclusively for ChatGPT connectors and deep-research clients that require the search/fetch pair; all other MCP clients should use search_ontology (catalog search) or search_text (knowledge-store full-text search) instead. Returns a results list with opaque document ids."""
        return {"results": svc.search_documents(query)}

    @tool(READ, title="Fetch one ontology document by connector ID")
    def fetch(
        id: Annotated[str, Field(description="Opaque document id returned by search, e.g. 'term:term_ab12', 'table:tbl_1', or 'source:3'.")],
    ) -> dict[str, Any]:
        """Retrieve the full text and metadata of one ontology document (a Term, physical table, or knowledge source) using an opaque id returned by search. Intended exclusively as the second step for ChatGPT connectors and deep-research clients; all other MCP clients should call get_term, describe_table, or get_source directly for structured JSON. Fails if the id is unknown or malformed."""
        return svc.fetch_document(id)

    # --------------------------------------------------------------- prompts
    @mcp.prompt(name="build_ontology", description="Walk through modeling a datasource end to end.")
    def build_ontology_prompt(datasource: str = "") -> str:
        target = f" for datasource '{datasource}'" if datasource else ""
        return (
            f"Build the semantic layer{target} with the auto-ontology tools.\n"
            "1. check_readiness. If not scanned, scan_datasource.\n"
            "2. list_relationships(status='proposed') and decide each with set_relationship; add relationships for "
            "unlinked_id_columns whose meaning is clear; set is_default where a table has several roles.\n"
            "3. Loop: get_modeling_worklist → save_table_terms for every table returned, until remaining is 0.\n"
            "4. suggest_sql_attributes → save_sql_attribute for the ones with business meaning.\n"
            "5. Summarize what you built and list what a person should review before certifying.\n\n"
            + guidance.TERM_RULES
        )

    @mcp.prompt(name="answer_question", description="Answer a data question through the ontology.")
    def answer_question_prompt(question: str) -> str:
        return (
            f"Answer this question from the data: {question}\n\n"
            "Follow: check_answerable → get_query_context → lookup_values (for literals) → write SQL → validate_sql → "
            "run_sql → check the rows → draft the answer → check_answer(answer, query_id) → answer with the SQL.\n\n"
            + guidance.SQL_RULES
            + "\n"
            + guidance.ANSWER_CHECKLIST
        )

    @mcp.prompt(name="remember", description="Store what I shared (files, images, notes) in the knowledge store.")
    def remember_prompt(what: str = "") -> str:
        subject = f" about: {what}" if what else ""
        return (
            f"Read what I shared in this conversation{subject} and store it with the auto-ontology tools.\n"
            "0. If it is about my own notes or Obsidian vault, call index_vault first, then search_text and SQL "
            "over term_relations (links_to); do not copy vault notes into save_passages yourself.\n"
            "1. search_ontology(datasource='knowledge') for the things involved; reuse existing Terms.\n"
            "2. Facts to count or compare: define_entity if needed, then add_records with source and _evidence.\n"
            "3. Ideas and explanations: save_concept with a definition, a body and typed relations, with the source.\n"
            "4. Documents (articles, papers, notes): keep the full text as the original in Obsidian (source.original, "
            "original_text or original_file) and save_passages for the excerpts and section summaries worth finding "
            "again, each with its heading or locator and the Terms it is about.\n"
            "5. Tell me what you stored, what you were unsure about, and anything you left out.\n\n"
            + guidance.KNOWLEDGE_RULES
        )

    @mcp.prompt(name="review_ontology", description="Find gaps and risks in the current ontology.")
    def review_ontology_prompt(datasource: str = "") -> str:
        target = f" of '{datasource}'" if datasource else ""
        return (
            f"Review the ontology{target}: call check_readiness, export_ontology and list_relationships(status='all'). "
            "Report Terms whose descriptions do not state their grain, attributes with unclear names, joins with "
            "roles but no default, unlinked identifier columns, measures without SQL attributes, and anything a "
            "person should certify. For the knowledge store also report empty (stub) concepts, records without a "
            "source, likely duplicate records or Terms, and concepts whose bodies contradict each other. "
            "Propose concrete fixes but do not certify or delete anything yourself."
        )

    @mcp.resource("ontology://guide", name="guide", description="How to use this server.", mime_type="text/markdown")
    def guide() -> str:
        return "\n\n".join(
            [
                "# Auto Ontology MCP",
                instructions,
                "## Modeling rules\n" + guidance.TERM_RULES,
                "## Relationship review\n" + guidance.RELATIONSHIP_RULES,
                "## SQL attributes\n" + guidance.SQL_ATTRIBUTE_RULES,
                "## Writing SQL\n" + guidance.SQL_RULES,
                "## Checking answers\n" + guidance.ANSWER_CHECKLIST,
                "## Storing knowledge\n" + guidance.KNOWLEDGE_RULES,
            ]
        )

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "version": __version__})

    mcp.service = svc  # type: ignore[attr-defined]
    return mcp
