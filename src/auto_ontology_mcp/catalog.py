"""Catalog extraction: read schemas, profile columns, infer keys and joins.

This is Auto Ontology's ingestion step ("read sources: extract schemas,
profile columns, and sample values into the catalog") together with the
deterministic half of relationship resolution. Nothing here calls a model.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import re
import sqlite3
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

import sqlalchemy as sa

from . import inference, partitions
from .graph import key_holder
from .journal import JOURNAL_TABLES
from .config import split_patterns
from .datasources import (
    WITHHELD_ERROR,
    Connections,
    builtin_columns,
    builtin_tables,
    error_kind,
    native_name,
    qualified_name,
    quote_ident,
    scans_default_schema_only,
    short_error,
    sqlglot_dialect,
)
from .naming import id_base
from .profiling import (
    EMPTY_PROFILE,
    LOW_CARDINALITY_MAX,
    is_binary,
    is_large_object,
    pii_column_names,
    pii_name_rule,
    profile_rows,
    sample_key_candidates,
)
from .sqlcheck import inherited_pii, pii_tables, traced_lineage, transpile, view_sources
from .store import Store, new_id, now

logger = logging.getLogger(__name__)

_SYSTEM_SCHEMAS = {
    "information_schema", "pg_catalog", "pg_toast", "sys", "guest", "mysql",
    "performance_schema", "crdb_internal", "pg_extension",
}


def _property_changes(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    return {
        field: {"before": before[field], "after": value}
        for field, value in after.items()
        if before[field] != value
    }


def _default_schemas(inspector: sa.Inspector, backend: str) -> list[str | None]:
    if scans_default_schema_only(backend):
        return [None]
    try:
        names = inspector.get_schema_names()
    except Exception:
        return [None]
    keep = [
        n for n in names
        if n.lower() not in _SYSTEM_SCHEMAS and not n.lower().startswith(("pg_temp", "pg_toast", "db_"))
    ]
    return keep or [None]


SQLITE_SHADOW_SUFFIXES = ("_data", "_idx", "_content", "_docsize", "_config")


@dataclass(frozen=True)
class TableFilter:
    """Which tables and views a scan reads.

    Patterns are case-insensitive globs (``*``, ``?``; ``%`` works like ``*``;
    ``_`` is a literal character). A pattern with a dot matches
    ``schema.table``, otherwise the table name; tables in the login user's
    own schema (stored with an empty schema) match under that schema's name.
    ``!pattern`` excludes. With only exclusions, everything else is included.
    """

    include: tuple[str, ...]
    exclude: tuple[str, ...]
    given: tuple[str, ...] = ()

    @classmethod
    def parse(cls, patterns: str | Iterable[str] | None) -> "TableFilter | None":
        include: list[str] = []
        exclude: list[str] = []
        given: list[str] = []
        for item in split_patterns(patterns):
            negate = item.startswith("!")
            item = item[1:].strip() if negate else item
            if not item:
                continue
            given.append(f"!{item}" if negate else item)
            pattern = item.replace("%", "*").casefold()
            (exclude if negate else include).append(pattern)
        if not exclude and (not include or "*" in include):
            return None  # nothing given, or everything asked for
        return cls(tuple(include), tuple(exclude), tuple(given))

    @property
    def patterns(self) -> list[str]:
        """The patterns as written, for reports."""
        return list(self.given)

    @staticmethod
    def _hit(pattern: str, schema: str, table: str) -> bool:
        target = f"{schema}.{table}" if "." in pattern else table
        return fnmatch.fnmatchcase(target, pattern)

    def matches(self, schema: str | None, table: str, default_schema: str | None = None) -> bool:
        """*default_schema* is the login user's schema, used when *schema* is empty."""
        s, t = (schema or default_schema or "").casefold(), table.casefold()
        if self.include and not any(self._hit(p, s, t) for p in self.include):
            return False
        return not any(self._hit(p, s, t) for p in self.exclude)


@dataclass(frozen=True)
class PiiPatterns:
    """Which columns are tagged PII.

    Case-insensitive globs like :class:`TableFilter`, matched by how many dots a pattern has:
    ``email`` matches a column name in any table, ``users.*`` a table's columns and
    ``hr.staff.ssn`` a schema-qualified column. ``!pattern`` removes the tag. A column no pattern
    names keeps the tag it has, so a client without the patterns never lifts one; a scan also
    tags the columns :func:`~.profiling.pii_name_rule` names.
    """

    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    @classmethod
    def parse(cls, patterns: str | Iterable[str] | None) -> "PiiPatterns":
        include: list[str] = []
        exclude: list[str] = []
        for item in split_patterns(patterns):
            negate = item.startswith("!")
            item = item[1:].strip() if negate else item
            if item:
                (exclude if negate else include).append(item.replace("%", "*").casefold())
        return cls(tuple(include), tuple(exclude))

    def __bool__(self) -> bool:
        return bool(self.include or self.exclude)

    @staticmethod
    def _hit(pattern: str, schema: str, table: str, column: str) -> bool:
        target = {0: column, 1: f"{table}.{column}"}.get(pattern.count("."), f"{schema}.{table}.{column}")
        return fnmatch.fnmatchcase(target, pattern)

    def decide(self, schema: str | None, table: str, column: str) -> bool | None:
        """True to tag, False to untag, None to keep the column's current tag."""
        key = ((schema or "").casefold(), table.casefold(), column.casefold())
        if any(self._hit(p, *key) for p in self.exclude):
            return False
        if any(self._hit(p, *key) for p in self.include):
            return True
        return None


@dataclass
class _Probe:
    """What profiling one table read, before anything is written to the store."""

    stats: dict[str, dict[str, Any]]
    row_count: Any
    warnings: list[str]
    ok: bool
    withheld: bool = False  # the PII tags were unreadable, so the stored profiles are to be deleted
    primary_key: list[str] = field(default_factory=list)


# Columns one statement counts when proving which hold no value (_mark_empty_columns).
EMPTY_COUNT_BATCH = 500
UNIQUE_COUNT_BATCH = 16

PROFILING = "Profiling "
PROFILING_FAILED = " failed: "


def _profiling_warning(table: str, exc: BaseException, pii: bool) -> str:
    """The warning of a failed profile. A database can quote a value in its message, even of a column
    left out of the SELECT (a generated column computed from it, a view's), so a table with PII and a
    view over one keep none of it.
    """
    return f"{PROFILING}{table}{PROFILING_FAILED}{f'{error_kind(exc)}: [pii]' if pii else short_error(exc)}"


_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _ascii_fold(name: Any) -> str:
    """Fold a name as SQLite compares identifiers: ASCII letters only."""
    return str(name).translate(_ASCII_LOWER)


def _qualified_label(c: dict[str, Any]) -> str:
    return f"{c['schema_name']}.{c['table_name']}" if c.get("schema_name") else c["table_name"]


def _stored_empty_profile() -> dict[str, Any]:
    return {k: v for k, v in EMPTY_PROFILE.items() if k != "needs_distinct_probe"}


def _holds_values(c: dict[str, Any]) -> bool:
    return any(c.get(k) not in (None, 0, False) for k in _stored_empty_profile())


def _is_text_column(c: dict[str, Any]) -> bool:
    """A column whose values a name in a question could plausibly match: what _value_hits probes."""
    declared = (c.get("data_type") or "").lower()
    return bool(declared) and any(k in declared for k in ("char", "text", "string", "clob", "enum"))


# The longest value the index keeps. A column holding anything longer is not indexed at all, so a
# value is never hidden from both the local match and the remote probe.
VALUE_INDEX_MAX_LENGTH = 60


def _indexable_column(c: dict[str, Any], stats: dict[str, Any], row_count: Any, index_max: int) -> bool:
    """Whether the value index can hold this column, matching the filters _value_hits applies."""
    if not _is_text_column(c) or stats.get("format") or id_base(c["name"]) is not None:
        return False
    distinct = stats.get("distinct_in_sample")
    if not distinct:
        return False  # unknown, or every sampled value was NULL
    # A unique column is a lookup table's name column when the table is small, and a large table's
    # key otherwise; the row count tells them apart without a probe.
    if stats.get("is_unique") and row_count is not None and row_count > index_max:
        return False
    return distinct <= index_max or bool(stats.get("value_set_complete"))


def _indexable_values(values: list[Any]) -> bool:
    return all(isinstance(v, str) and len(v) <= VALUE_INDEX_MAX_LENGTH for v in values)


class _DuckDBInspector:
    """The metadata a scan reads, from DuckDB's own catalog functions.

    SQLAlchemy's DuckDB dialect reflects through ``pg_catalog``, which DuckDB 2.0 moved into the
    ``system`` catalog: ``get_columns`` fails with a missing ``pg_catalog.pg_collation`` and the
    key calls fail on ``REGCLASS``, so a scan read no column at all. The functions below are the
    stable interface, and they also answer in one query what reflection asks in several.
    """

    def __init__(self, connections: Connections, ds: dict[str, Any], engine: Any) -> None:
        self.connections = connections
        self.ds = ds
        self.engine = engine

    def _rows(self, sql: str) -> list[list[Any]]:
        return self.connections.run_readonly(self.ds, sql).rows

    @staticmethod
    def _literal(value: Any) -> str:
        return "'" + str(value).replace("'", "''") + "'"

    def _where(self, name: str, schema: str | None, column: str) -> str:
        # DuckDB schemas are spelled database.schema when reflection lists them; its own catalog
        # keeps database_name and schema_name apart. Without one, the current database and schema
        # scope the query: a same-named table in another schema must not contribute rows.
        database, bare = (schema.rsplit(".", 1) if schema and "." in schema else (None, schema))
        where = f"{column} = {self._literal(name)}"
        where += f" AND schema_name = {self._literal(bare)}" if bare else " AND schema_name = current_schema()"
        where += (
            f" AND database_name = {self._literal(database)}"
            if database
            else " AND database_name = current_database()"
        )
        return where

    # Listing still comes from SQLAlchemy: these calls read the DuckDB catalog directly and work.
    def get_schema_names(self) -> list[str]:
        return sa.inspect(self.engine).get_schema_names()

    @property
    def default_schema_name(self) -> str | None:
        return sa.inspect(self.engine).default_schema_name

    def get_table_names(self, schema: str | None = None) -> list[str]:
        if schema is None:
            # Listing without a schema spans every schema in the database, which would read two
            # tables of one name twice; the default scan reads the current schema only.
            rows = self._rows(
                "SELECT table_name FROM duckdb_tables() "
                "WHERE schema_name = current_schema() AND database_name = current_database() AND NOT internal"
            )
            return [row[0] for row in rows]
        return sa.inspect(self.engine).get_table_names(schema=schema)

    def get_view_names(self, schema: str | None = None) -> list[str]:
        if schema is None:
            rows = self._rows(
                "SELECT view_name FROM duckdb_views() "
                "WHERE schema_name = current_schema() AND database_name = current_database() AND NOT internal"
            )
            return [row[0] for row in rows]
        return sa.inspect(self.engine).get_view_names(schema=schema)

    def get_columns(self, table: str, schema: str | None = None) -> list[dict[str, Any]]:
        rows = self._rows(
            "SELECT column_name, data_type, is_nullable, column_default, comment FROM duckdb_columns() "
            f"WHERE {self._where(table, schema, 'table_name')} AND NOT internal ORDER BY column_index"
        )
        return [
            {"name": r[0], "type": r[1], "nullable": bool(r[2]), "default": r[3], "comment": r[4]}
            for r in rows
        ]

    def get_pk_constraint(self, table: str, schema: str | None = None) -> dict[str, Any]:
        rows = self._rows(
            "SELECT constraint_column_names FROM duckdb_constraints() "
            f"WHERE {self._where(table, schema, 'table_name')} AND constraint_type = 'PRIMARY KEY'"
        )
        columns: list[str] = []
        for row in rows:
            columns.extend(row[0] or [])
        return {"constrained_columns": columns}

    def get_foreign_keys(self, table: str, schema: str | None = None) -> list[dict[str, Any]]:
        rows = self._rows(
            "SELECT constraint_column_names, referenced_table, referenced_column_names, constraint_text "
            "FROM duckdb_constraints() "
            f"WHERE {self._where(table, schema, 'table_name')} AND constraint_type = 'FOREIGN KEY'"
        )
        keys = []
        for columns, referred_table, referred_columns, text in rows:
            if not referred_table:
                # Older DuckDBs report the reference only in the text: FOREIGN KEY (a) REFERENCES t(b).
                found = re.search(r"REFERENCES\s+([^\s(]+)\s*\(([^)]*)\)", text or "", re.IGNORECASE)
                if not found:
                    continue
                referred_table = found.group(1)
                referred_columns = [part.strip().strip('"') for part in found.group(2).split(",")]
            referred_schema = None
            if "." in referred_table:
                referred_schema, referred_table = referred_table.rsplit(".", 1)
                referred_schema = referred_schema.strip('"')
            constrained = list(columns or [])
            if not constrained:
                found = re.search(r"\(([^)]*)\)\s*REFERENCES", text or "", re.IGNORECASE)
                constrained = [part.strip().strip('"') for part in found.group(1).split(",")] if found else []
            keys.append(
                {
                    "constrained_columns": constrained,
                    "referred_schema": referred_schema,
                    "referred_table": referred_table.strip('"'),
                    "referred_columns": list(referred_columns or []),
                }
            )
        return keys

    def get_table_comment(self, table: str, schema: str | None = None) -> dict[str, Any]:
        for function, column in (("duckdb_tables()", "table_name"), ("duckdb_views()", "view_name")):
            rows = self._rows(
                f"SELECT comment FROM {function} WHERE {self._where(table, schema, column)} AND NOT internal"
            )
            if rows:
                return {"text": rows[0][0]}
        return {"text": None}

    def get_view_definition(self, view: str, schema: str | None = None) -> str | None:
        rows = self._rows(
            f"SELECT sql FROM duckdb_views() WHERE {self._where(view, schema, 'view_name')} AND NOT internal"
        )
        return rows[0][0] if rows else None


class Scanner:
    def __init__(
        self, store: Store, connections: Connections, sample_rows: int, workers: int = 1, value_index_max: int = 200
    ) -> None:
        self.store = store
        self.connections = connections
        self.sample_rows = sample_rows
        self.workers = max(1, workers)
        self.value_index_max = max(1, value_index_max)

    # ------------------------------------------------------------------ helpers
    def _run(self, ds: dict[str, Any], sql: str, max_rows: int | None = None) -> list[list[Any]]:
        dialect = sqlglot_dialect(ds.get("dialect"))
        return self.connections.run_readonly(ds, transpile(sql, dialect), max_rows=max_rows).rows

    @staticmethod
    def _qualify(table: dict[str, Any]) -> str:
        return qualified_name(table.get("schema_name") or None, table["name"])

    # --------------------------------------------------------------------- scan
    def scan(
        self,
        ds: dict[str, Any],
        *,
        schemas: list[str] | None = None,
        profile: bool = True,
        infer: bool = True,
        tables: TableFilter | None = None,
        workers: int | None = None,
        pii: PiiPatterns | None = None,
        auto_pii: bool = False,
        on_schema_change: Callable[[dict[str, Any], sqlite3.Connection], str] | None = None,
    ) -> dict[str, Any]:
        """Read the schema. With *tables*, only matching tables and views are read; tables
        scanned earlier that fall outside the filter stay in the catalog untouched. Of what a
        scanned view reads that the scan does not, only the column names and a view's definition
        are read, to trace its columns. *workers* reads and profiles that many tables at once; the
        result does not depend on it. *auto_pii* tags columns by their names as well as by *pii*."""
        workers = max(1, workers or self.workers)
        engine = self.connections.engine(ds)
        backend = engine.dialect.name
        dialect = engine.dialect

        def native(name: Any) -> Any:
            return native_name(dialect, name)

        def native_cols(names: list[Any] | None) -> list[Any]:
            return [native(n) for n in names or []]

        def new_inspector() -> Any:
            # DuckDB 2.0's reflection is broken; the scan reads its catalog functions instead.
            if backend == "duckdb":
                return _DuckDBInspector(self.connections, ds, engine)
            return sa.inspect(engine)

        inspector = new_inspector()
        wanted = schemas or ds.get("schemas") or None
        schema_list: list[str | None] = list(wanted) if wanted else _default_schemas(inspector, backend)
        warnings: list[str] = []
        try:
            login_schema = native(inspector.default_schema_name) or ""
        except Exception:  # noqa: BLE001
            login_schema = ""
        # Tables the scan could not read, and schemas it could not list: their catalog rows are
        # kept, not deleted as gone from the database (one timed-out reflection call must not
        # drop reviewed work).
        unread: set[tuple[str, str]] = set()
        unlisted: set[str] = set()

        def where(schema: Any) -> str:
            return native(schema) or login_schema

        # Partition keys, and the partitions a database lists as tables of their own (PostgreSQL):
        # those hold their parent's rows, so they are folded into it, not catalogued as near-copies.
        parts = partitions.read(
            backend,
            lambda sql: self.connections.run_readonly(ds, sql).rows,
            sorted({where(s) for s in schema_list} - {""}),
        )
        folded = 0

        extracted: list[dict[str, Any]] = []
        skipped = 0
        shadow: set[str] = set()
        if backend == "sqlite":
            # FTS5 and other virtual tables keep their data in shadow tables (x_data, x_idx, ...); skip those.
            try:
                with engine.connect() as conn:
                    virtual = [r[0] for r in conn.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type = 'table' AND sql LIKE 'CREATE VIRTUAL TABLE%'"
                    )]
                shadow = {f"{v}{suffix}" for v in virtual for suffix in SQLITE_SHADOW_SUFFIXES}
            except Exception:  # noqa: BLE001
                shadow = set()
        tasks: list[tuple[Any, Any, str]] = []
        # Every table and view listed, by folded schema and name, as the inspector names it: a
        # scanned view can read one the filter leaves out. Two names that differ only in case
        # stay two, so neither is taken for the other.
        listings: dict[str, dict[str, dict[Any, tuple[Any, Any, str]]]] = {}
        for schema in schema_list:
            try:
                names = [(n, "table") for n in inspector.get_table_names(schema=schema)]
                names += [(n, "view") for n in inspector.get_view_names(schema=schema)]
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"Could not list tables in schema {schema!r}: {short_error(exc)}")
                unlisted.add(native(schema) or "")
                continue
            listing = listings.setdefault((native(schema) or "").casefold(), {})
            for name, kind in names:
                listing.setdefault(native(name).casefold(), {})[name] = (schema, name, kind)
                if backend == "sqlite" and (name.startswith("sqlite_") or name in shadow or name in JOURNAL_TABLES):
                    continue
                if parts is not None and kind == "table" and (where(schema), native(name)) in parts.children:
                    folded += 1
                    continue
                if tables is not None and not tables.matches(native(schema), native(name), login_schema):
                    skipped += 1
                    continue
                tasks.append((schema, name, kind))

        # Reflection is four round trips per table. Each thread gets its own Inspector: SQLAlchemy's
        # is not thread safe, while the engine and its pool are.
        local = threading.local()

        def read_table(task: tuple[Any, Any, str]) -> tuple[dict[str, Any] | None, str | None, tuple[str, str] | None]:
            schema, name, kind = task
            found = getattr(local, "inspector", None)
            if found is None:
                found = local.inspector = new_inspector()  # type: ignore[attr-defined]
            try:
                cols = found.get_columns(name, schema=schema)
                pk = (found.get_pk_constraint(name, schema=schema) or {}).get("constrained_columns") or []
                fks = found.get_foreign_keys(name, schema=schema) if kind == "table" else []
            except Exception as exc:  # noqa: BLE001
                warning = f"Could not read {schema or ''}.{name}: {short_error(exc)}; its catalog entry is kept"
                return None, warning, (native(schema) or "", native(name))
            try:
                comment = (found.get_table_comment(name, schema=schema) or {}).get("text")
            except Exception:  # noqa: BLE001
                comment = None
            # Store names as the database spells them (Oracle: CUSTOMERS, not customers).
            cols = [{**c, "name": native(c["name"])} for c in cols]
            if backend == "sqlite":
                self._sqlite_storage_types(engine, schema, name, cols)
            fks = [
                {
                    **fk,
                    "constrained_columns": native_cols(fk.get("constrained_columns")),
                    "referred_columns": native_cols(fk.get("referred_columns")),
                    "referred_table": native(fk.get("referred_table")),
                    "referred_schema": native(fk.get("referred_schema")),
                }
                for fk in fks
            ]
            sources = definition = None
            if kind == "view":
                try:
                    definition = found.get_view_definition(name, schema=schema)
                    sources = view_sources(definition, sqlglot_dialect(backend))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Could not read the definition of view %s.%s: %s", schema or "", name, error_kind(exc))
                if sources is None:
                    logger.info("Unknown sources of view %s.%s: errors of its queries are withheld", schema or "", name)
            record = {
                "schema": native(schema) or "", "name": native(name), "kind": kind, "columns": cols,
                "view_sources": sources, "view_definition": definition,
                "pk": native_cols(pk), "fks": fks, "comment": comment,
            }
            if parts is not None:  # unread keys leave the stored ones alone
                record["partition_key"] = parts.keys.get((where(schema), native(name)), []) if kind == "table" else None
            return (
                record,
                None,
                None,
            )

        read_outside: dict[tuple[Any, Any], dict[str, Any] | None] = {}

        def outside(db: str, name: str, view_schema: str) -> dict[str, Any] | None:
            """The table or view this scan did not read that *db*.*name* is to a view in *view_schema*,
            read as far as tracing needs: its column names and a view's definition, no row. None
            when it is not listed, cannot be read, or is one of two the name could mean."""
            # Unqualified, databases look in the schema of the view or in the login's.
            places = (db,) if db else (view_schema, login_schema if view_schema else "")
            hits: list[tuple[Any, Any, str]] = []
            for key, place in {place.casefold(): place for place in places}.items():
                if key not in listings:
                    listing = listings[key] = {}
                    try:
                        for kind, names_of in (("table", inspector.get_table_names), ("view", inspector.get_view_names)):
                            for n in names_of(schema=place or None):
                                listing.setdefault(native(n).casefold(), {})[n] = (place or None, n, kind)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Could not list schema %r, which a scanned view reads: %s", place, error_kind(exc))
                hits += listings[key].get(name.casefold(), {}).values()
            if len(hits) != 1:
                logger.info(
                    "A scanned view reads %s, which is %s: its columns over it are withheld",
                    f"{db}.{name}" if db else name, "ambiguous" if hits else "not listed",
                )
                return None
            schema, raw, kind = hits[0]
            if (schema, raw) not in read_outside:
                record = None
                try:
                    definition = inspector.get_view_definition(raw, schema=schema) if kind == "view" else None
                    record = {
                        "schema": native(schema) or "", "name": native(raw), "kind": kind,
                        "columns": [{"name": native(c["name"])} for c in inspector.get_columns(raw, schema=schema)],
                        "view_definition": definition,
                        "view_sources": view_sources(definition, sqlglot_dialect(backend)) if kind == "view" else None,
                    }
                    logger.info("Read the columns of %s %s.%s outside the scan to trace a view over it", kind, schema or "", raw)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "Could not read %s.%s, which a scanned view reads: %s; its columns over it are withheld",
                        schema or "", raw, error_kind(exc),
                    )
                read_outside[schema, raw] = record
            return read_outside[schema, raw]

        if workers > 1 and len(tasks) > 1:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="scan") as pool:
                read = list(pool.map(read_table, tasks))
        else:
            read = [read_table(task) for task in tasks]
        # Merged in table order, so the catalog rows and the warnings read the same whatever the
        # threads did first.
        for record, warning, unread_key in read:
            if warning is not None:
                warnings.append(warning)
                unread.add(unread_key)  # type: ignore[arg-type]
            if record is not None:
                extracted.append(record)

        if tables is not None and not extracted:
            warnings.append(f"The table filter {', '.join(tables.patterns)} matched no table or view.")
        table_ids, schema_diff, change_event_id = self._upsert_catalog(
            ds, extracted, tables, unread=unread, unlisted=unlisted, login_schema=login_schema,
            selected_schemas={native(s) or login_schema for s in schema_list} if wanted else None,
            on_schema_change=on_schema_change,
        )
        self._sync_declared_fks(ds, extracted, table_ids, warnings, backend=backend)
        self._trace_views(ds, extracted, table_ids, backend, outside)
        # Tags go on before anything is sampled, so a column named PII is never read, nor a view
        # column that hands one out.
        pii_summary = self.tag_pii({**ds, "dialect": backend}, pii, auto=auto_pii)

        profiled = 0
        inferred_pks = []
        if profile:
            # Only what this scan read: earlier areas of a filtered catalog are not re-profiled.
            scanned = set(table_ids.values())
            targets = [table for table in self.store.tables(ds["id"]) if table["id"] in scanned]
            for table, probe in self._probe_all(ds, targets, workers):
                warnings.extend(probe.warnings)
                pk = self._commit_probe(table, probe, infer_key=infer)
                if pk:
                    inferred_pks.append(f"{table['name']}.{pk[0]}")
                profiled += int(probe.ok)
        # After the profiles, so one rewrite covers both the new tags and unreadable ones.
        self.store.scrub()

        inferred_summary: dict[str, Any] = {}
        if infer:
            # A filtered scan probes only candidate joins that touch what it read.
            scanned_ids = set(table_ids.values()) if tables is not None else None
            inferred_summary = {
                "inferred_primary_keys": inferred_pks,
                **self.infer_relationships(ds, probe=profile, scanned=scanned_ids),
            }

        with self.store.tx() as con:
            con.execute(
                "UPDATE datasource SET scanned_at = ?, dialect = ? WHERE id = ?",
                (now(), backend, ds["id"]),
            )
        partitioned = sum(1 for t in extracted if t.get("partition_key"))
        if folded:
            logger.info("Scan of %s folded %d partition(s) into %d partitioned table(s)", ds["name"], folded, partitioned)
        self.store.log("datasource", ds["id"], "scan", {"tables": len(extracted), "warnings": warnings[:20]})
        return {
            "tables": len(extracted),
            "columns": sum(len(t["columns"]) for t in extracted),
            "profiled_tables": profiled,
            "schema_diff": schema_diff,
            "change_event_id": change_event_id,
            **{k: pii_summary[k] for k in ("pii_columns", "pii_auto_tagged", "pii_inherited") if pii_summary[k]},
            **({"table_filter": tables.patterns, "skipped_by_filter": skipped} if tables is not None else {}),
            **({"partitioned_tables": partitioned} if partitioned else {}),
            **({"partitions_folded": folded} if folded else {}),
            **inferred_summary,
            "warnings": warnings[:30],
        }

    def _upsert_catalog(
        self,
        ds: dict[str, Any],
        extracted: list[dict[str, Any]],
        table_filter: TableFilter | None = None,
        *,
        unread: Iterable[tuple[str, str]] = (),
        unlisted: Iterable[str] = (),
        login_schema: str = "",
        selected_schemas: set[str] | None = None,
        on_schema_change: Callable[[dict[str, Any], sqlite3.Connection], str] | None = None,
    ) -> tuple[dict[tuple[str, str], str], dict[str, list[dict[str, Any]]], str | None]:
        unread, unlisted = set(unread), set(unlisted)
        seen: dict[tuple[str, str], str] = {}
        diff: dict[str, list[dict[str, Any]]] = {
            "added_tables": [], "removed_tables": [], "changed_tables": [],
            "added_columns": [], "removed_columns": [], "changed_columns": [],
        }
        event_id = None
        with self.store.tx() as con:
            con.execute("BEGIN IMMEDIATE")
            existing = {
                (row["schema_name"], row["name"]): row
                for row in con.execute("SELECT * FROM catalog_table WHERE datasource_id = ?", (ds["id"],))
            }
            for t in extracted:
                key = (t["schema"], t["name"])
                ref = {"schema": key[0], "table": key[1]}
                row = existing.get(key)
                pk = list(t["pk"])
                if row is None:
                    diff["added_tables"].append(ref)
                    tid = new_id("tbl")
                    self.store.insert(
                        "catalog_table",
                        {
                            "id": tid, "datasource_id": ds["id"], "schema_name": t["schema"], "name": t["name"],
                            "table_type": t["kind"], "description": t["comment"], "pk": pk, "pk_inferred": 0,
                            "view_sources": t["view_sources"],
                            **({"partition_key": t["partition_key"]} if "partition_key" in t else {}),
                        },
                        con,
                    )
                else:
                    tid = row["id"]
                    old_pk = [] if row["pk_inferred"] else json.loads(row["pk"] or "[]")
                    changes = _property_changes(
                        {"table_type": row["table_type"], "pk": old_pk},
                        {"table_type": t["kind"], "pk": pk},
                    )
                    if changes:
                        diff["changed_tables"].append({**ref, "changes": changes})
                    values: dict[str, Any] = {"table_type": t["kind"], "view_sources": t["view_sources"]}
                    if "partition_key" in t:
                        values["partition_key"] = t["partition_key"]
                    if t["comment"]:
                        values["description"] = t["comment"]
                    if pk or not row["pk_inferred"]:
                        values["pk"] = pk
                        values["pk_inferred"] = 0
                    self.store.update("catalog_table", tid, values, con)
                seen[key] = tid

                old_cols = {
                    c["name"]: c for c in con.execute(
                        "SELECT id, name, data_type, is_nullable FROM catalog_column WHERE table_id = ?", (tid,)
                    )
                }
                new_names = set()
                for ordinal, col in enumerate(t["columns"]):
                    name = col["name"]
                    new_names.add(name)
                    try:
                        dtype = str(col["type"])
                    except Exception:
                        dtype = type(col["type"]).__name__
                    nullable = bool(col.get("nullable", True))
                    if name in old_cols:
                        old = old_cols[name]
                        changes = _property_changes(
                            {"data_type": old["data_type"], "is_nullable": bool(old["is_nullable"])},
                            {"data_type": dtype, "is_nullable": nullable},
                        )
                        if changes:
                            diff["changed_columns"].append({**ref, "column": name, "changes": changes})
                        values = {"data_type": dtype, "is_nullable": nullable, "ordinal": ordinal}
                        if col.get("comment"):
                            values["description"] = col["comment"]
                        self.store.update("catalog_column", old_cols[name]["id"], values, con)
                    else:
                        if row is not None:
                            diff["added_columns"].append({**ref, "column": name})
                        self.store.insert(
                            "catalog_column",
                            {
                                "id": new_id("col"), "table_id": tid, "name": name, "data_type": dtype,
                                "is_nullable": nullable, "ordinal": ordinal,
                                "description": col.get("comment"),
                            },
                            con,
                        )
                for name, old in old_cols.items():
                    if name not in new_names:
                        diff["removed_columns"].append({**ref, "column": name})
                        con.execute("DELETE FROM catalog_column WHERE id = ?", (old["id"],))
            for key, row in existing.items():
                # Only tables the scan covered, listed and did not find are gone from the database.
                # Tables outside the filter, tables whose reflection failed and tables in a schema
                # that could not be listed were not looked at, so they are kept.
                schema, name = key
                if key in seen or key in unread or schema in unlisted:
                    continue
                if selected_schemas is not None and (schema or login_schema) not in selected_schemas:
                    continue
                if table_filter is None or table_filter.matches(schema, name, login_schema):
                    diff["removed_tables"].append({"schema": schema, "table": name})
                    con.execute("DELETE FROM catalog_table WHERE id = ?", (row["id"],))
            for entries in diff.values():
                entries.sort(key=lambda entry: (entry["schema"], entry["table"], entry.get("column", "")))
            if on_schema_change is not None and any(diff.values()):
                event_id = on_schema_change(diff, con)
        return seen, diff, event_id

    def _trace_views(
        self, ds: dict[str, Any], extracted: list[dict[str, Any]], table_ids: dict[tuple[str, str], str], backend: str,
        outside: Callable[[str, str, str], dict[str, Any] | None],
    ) -> None:
        """Store which columns feed each column of the views just read (see sqlcheck.traced_lineage).

        After the catalog rows are written, since a view is read against the columns of what it
        names; *outside* reads what it names that the catalog lacks. Only the lineage is kept: a
        definition can hold values in its literals.

        What the catalog holds and the scan did not read is read again where a view just read
        reads it (see _reread): the catalog has it as an earlier scan left it. A view's definition
        may hand out other columns by now, so it is traced again, and one that cannot be read is
        stored as a view of unknown sources: nothing that comes through it is sampled. A table may
        have other columns, or the same in another order, which is the order a star over it hands
        them out in: the views are traced by the column names it has now, and the catalog keeps its
        rows as they are. Where a table cannot be read, what a view reads from it is untraced, and
        the view is stored as one of unknown sources, so those columns are not sampled either.
        """
        views = [t for t in extracted if t["kind"] == "view"]
        if not views:
            return
        dialect = sqlglot_dialect(backend)
        reread, tables, blind = self._reread(ds, views, table_ids, outside)
        again = {table_id: view for table_id, view in reread.items() if view is not None}
        of_table: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for c in [*self.store.columns_for_datasource(ds["id"]), *builtin_columns(backend)]:
            # What was read again is traced by the columns it has now, as is a star over it. A table
            # that could not be read has none to go by.
            if c["table_id"] not in again and c["table_id"] not in tables:
                of_table[c["table_name"].casefold()].append(c)
        for source in [*again.values(), *(table for table in tables.values() if table is not None)]:
            of_table[source["name"].casefold()] += [
                {"schema_name": source["schema"], "table_name": source["name"], "name": c["name"], "data_type": None}
                for c in source["columns"]
            ]

        def lineage_of(view: dict[str, Any]) -> dict[str, list[list[str]] | None] | None:
            return traced_lineage(view, lambda name: of_table.get(name.casefold(), []), outside, dialect)

        # Traced before the store is written to: reading a source outside the catalog is a round trip.
        lineages = [lineage_of(t) for t in views]
        traced_again = {table_id: lineage_of(view) for table_id, view in again.items()}
        with self.store.tx() as con:
            for t, lineage in zip(views, lineages):
                table_id = table_ids[t["schema"], t["name"]]
                values: dict[str, Any] = {"view_lineage": lineage}
                if table_id in blind:
                    values["view_sources"] = None
                self.store.update("catalog_table", table_id, values, con)
            for table_id, view in reread.items():
                sources = None if view is None or table_id in blind else view["view_sources"]
                values = {"view_sources": sources, "view_lineage": traced_again.get(table_id)}
                self.store.update("catalog_table", table_id, values, con)
        traced = sum(lineage is not None for lineage in lineages)
        logger.info("Traced the column lineage of %d of %d views of %s", traced, len(views), ds["name"])
        if reread:
            logger.info(
                "Traced again %d catalog views of %s that the scan left out and its views read; %d could not be read",
                len(reread), ds["name"], len(reread) - len(again),
            )
        if tables:
            logger.info(
                "Read again the columns of %d catalog tables of %s that the scan did not read and its views read; "
                "%d could not be read",
                len(tables), ds["name"], sum(table is None for table in tables.values()),
            )
        if blind:
            logger.warning(
                "%d views of %s read a table that could not be read again: their columns over it are withheld "
                "until a scan can read it",
                len(blind), ds["name"],
            )

    def _reread(
        self, ds: dict[str, Any], views: list[dict[str, Any]], table_ids: dict[tuple[str, str], str],
        outside: Callable[[str, str, str], dict[str, Any] | None],
    ) -> tuple[dict[str, dict[str, Any] | None], dict[str, dict[str, Any] | None], set[str]]:
        """What the catalog holds that this scan did not read (*table_ids* has what it read) and
        *views* read, as *outside* reads it from the database now: the views by id, then the tables
        by id, each None where it cannot be read as what the catalog has it as. Last, the ids of
        the catalog views that read a table that cannot be read.

        Followed from view to view, through those the catalog lacks too: any of them can read
        something the catalog holds. No row is read, only definitions and column names.
        """
        by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for t in self.store.tables(ds["id"]):
            by_name[t["name"].casefold()].append(t)
        scanned = set(table_ids.values())
        reread: dict[str, dict[str, Any] | None] = {}
        tables: dict[str, dict[str, Any] | None] = {}
        blind: set[str] = set()
        walked: set[tuple[str, str]] = set()
        # Each view with its id in the catalog, None for one the catalog does not hold as a view.
        queue: list[tuple[dict[str, Any], str | None]] = [(view, table_ids[view["schema"], view["name"]]) for view in views]

        def follow(source: dict[str, Any] | None) -> None:
            if source is not None and source["kind"] == "view" and (source["schema"], source["name"]) not in walked:
                walked.add((source["schema"], source["name"]))
                queue.append((source, None))

        while queue:
            view, view_id = queue.pop()
            for db, name in view.get("view_sources") or []:
                hits = [
                    t for t in by_name.get(name.casefold(), [])
                    if not db or not t["schema_name"] or t["schema_name"].casefold() == db.casefold()
                ]
                if not hits:
                    follow(outside(db, name, view["schema"]))
                for t in hits:
                    if t["id"] in scanned:
                        continue
                    kind = "view" if t["table_type"] == "view" else "table"
                    found = reread if kind == "view" else tables
                    if t["id"] not in found:
                        source = outside(t["schema_name"] or "", t["name"], "")
                        found[t["id"]] = source if source is not None and source["kind"] == kind else None
                        if found[t["id"]] is None:
                            logger.warning(
                                "Could not read %s %s.%s again, which the scan did not read and a scanned view reads: %s",
                                kind, t["schema_name"] or "", t["name"],
                                "its sources are unknown until it can be read" if kind == "view"
                                else "the view columns over it are withheld until it can be read",
                            )
                        if kind == "view" and found[t["id"]] is not None:
                            queue.append((source, t["id"]))
                        elif kind == "table":
                            # A view by now: the views over it are traced through it, to what it reads.
                            follow(source)
                    if kind == "table" and found[t["id"]] is None and view_id is not None:
                        blind.add(view_id)
        return reread, tables, blind

    def _column_index(self, ds: dict[str, Any]) -> dict[tuple[str, str, str], dict[str, Any]]:
        return {
            ((c["schema_name"] or ""), c["table_name"], c["name"]): c
            for c in self.store.columns_for_datasource(ds["id"])
        }

    def _sqlite_storage_types(self, engine: sa.Engine, schema: Any, table: Any, cols: list[dict[str, Any]]) -> None:
        """Columns declared without a type reflect as NullType ('NULL'): give them the storage
        class typeof() reports for the first non-null value among the sampled rows."""
        untyped = [c for c in cols if isinstance(c.get("type"), sa.types.NullType)]
        if not untyped:
            return
        source = qualified_name(schema, table)
        picks = ", ".join(
            f"(SELECT typeof({quote_ident(c['name'])}) FROM (SELECT {quote_ident(c['name'])} FROM {source} "
            f"LIMIT {int(self.sample_rows)}) WHERE {quote_ident(c['name'])} IS NOT NULL LIMIT 1)"
            for c in untyped
        )
        try:
            with engine.connect() as conn:
                row = conn.exec_driver_sql(f"SELECT {picks}").fetchone()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not sample the storage types of untyped columns in %s: %s", table, error_kind(exc))
            return
        for col, kind in zip(untyped, row or ()):
            if kind and kind != "null":
                col["type"] = kind.upper()
                logger.info("Untyped column %s.%s stored as %s, from a sampled value", table, col["name"], col["type"])

    def _sync_declared_fks(
        self,
        ds: dict[str, Any],
        extracted: list[dict[str, Any]],
        table_ids: dict[tuple[str, str], str],
        warnings: list[str],
        *,
        backend: str | None = None,
    ) -> None:
        index = self._column_index(ds)
        sqlite = (backend or ds.get("dialect")) == "sqlite"
        # SQLite matches table and column names folding ASCII letters only (Ü and ü stay two
        # names), and REFERENCES parent without a column list means the parent's primary key.
        folded: dict[tuple[str, str], dict[str, Any]] = {}
        if sqlite:
            for (schema, table, col), c in index.items():
                entry = folded.setdefault((schema, _ascii_fold(table)), {"name": table, "cols": {}, "pk": c.get("table_pk")})
                entry["cols"].setdefault(_ascii_fold(col), col)
        with self.store.tx() as con:
            # Keys are read again from the schema on every scan: forget the memberships of the
            # tables this scan read, then record what is declared now.
            for table_id in set(table_ids.values()):
                con.execute(
                    "DELETE FROM relationship_constraint WHERE relationship_id IN "
                    "(SELECT r.id FROM relationship r JOIN catalog_column c ON c.id = r.source_column_id "
                    "WHERE c.table_id = ?)",
                    (table_id,),
                )
            for t in extracted:
                for fk in t["fks"]:
                    target_schema = fk.get("referred_schema") or t["schema"]
                    if sqlite or not t["schema"]:
                        target_schema = fk.get("referred_schema") or ""
                    target = fk.get("referred_table")
                    constrained = list(fk.get("constrained_columns") or [])
                    referred = list(fk.get("referred_columns") or [])
                    if sqlite:
                        own = folded.get((t["schema"], _ascii_fold(t["name"])))
                        if own:
                            constrained = [own["cols"].get(_ascii_fold(c), c) for c in constrained]
                        parent = folded.get((target_schema, _ascii_fold(target or "")))
                        if parent:
                            if parent["name"] != target:
                                logger.info("Declared FK %s → %s matched catalog table %s", t["name"], target, parent["name"])
                            target = parent["name"]
                            referred = [parent["cols"].get(_ascii_fold(c), c) for c in referred]
                            if not referred:
                                pk = parent["pk"]
                                referred = list(json.loads(pk) if isinstance(pk, str) else pk or [])
                                logger.info("Declared FK %s.%s → %s names no columns: using its primary key %s",
                                            t["name"], constrained, target, referred)
                    if constrained and not referred:
                        warnings.append(
                            f"Declared FK {t['name']}.{', '.join(map(str, constrained))} → {target} names no referred columns "
                            "and its primary key is unknown"
                        )
                        continue
                    # One declared key is one join: its pairs are recorded under a name naming the
                    # whole key (schema, both tables, both column lists). A pair shared by two keys
                    # (tenant_id in a multi-tenant schema) is listed under both.
                    source = f"{t['schema']}.{t['name']}" if t["schema"] else t["name"]
                    parent = f"{target_schema}.{target}" if target_schema else target
                    constraint = (
                        f"{source}({', '.join(map(str, constrained))}) → "
                        f"{parent}({', '.join(map(str, referred))})"
                    )
                    for position, (src, dst) in enumerate(zip(constrained, referred)):
                        s = index.get((t["schema"], t["name"], src))
                        d = index.get((target_schema, target, dst))
                        if not s or not d:
                            warnings.append(
                                f"Declared FK {t['name']}.{src} → {target}.{dst} points outside the scanned tables"
                            )
                            continue
                        row = con.execute(
                            "SELECT id FROM relationship WHERE source_column_id = ? AND target_column_id = ?",
                            (s["id"], d["id"]),
                        ).fetchone()
                        if row:
                            rel_id = row["id"]
                            self.store.update(
                                "relationship",
                                rel_id,
                                {
                                    "origin": "declared", "status": "accepted", "confidence": 1.0,
                                    "updated_at": now(),
                                },
                                con,
                            )
                        else:
                            rel_id = new_id("rel")
                            self.store.insert(
                                "relationship",
                                {
                                    "id": rel_id, "datasource_id": ds["id"], "source_column_id": s["id"],
                                    "target_column_id": d["id"], "origin": "declared", "status": "accepted",
                                    "confidence": 1.0, "evidence": {"reasons": ["declared foreign key constraint"]},
                                    "is_default": 1, "updated_at": now(),
                                },
                                con,
                            )
                        con.execute(
                            "INSERT OR REPLACE INTO relationship_constraint "
                            "(relationship_id, constraint_name, position) VALUES (?, ?, ?)",
                            (rel_id, constraint, position),
                        )

    def tag_pii(self, ds: dict[str, Any], patterns: PiiPatterns | None, *, auto: bool = False) -> dict[str, Any]:
        """Apply *patterns* to the catalog's PII tags and withhold the values of tagged columns.

        A column tagged after it was profiled keeps nothing profiling derived from its values:
        a stale ``is_unique`` would still make it a key candidate. Idempotent, and run with no
        patterns it is the backfill for tags set before this pass existed. With *auto*, a column
        no pattern decides is also tagged when its name matches a rule. ``pii_auto_tagged`` lists
        every column a rule matched; only the ones newly tagged are logged.

        A view column whose values come from a tagged column is tagged with it, and keeps the
        columns it comes from in ``pii_from`` (see sqlcheck.inherited_pii). Such a tag is not the
        column's own: it goes when its sources are untagged, and a ``!`` pattern on the view column
        keeps it off. ``pii_inherited`` lists these columns. A source a table filter left out of the
        catalog is judged by its name: the patterns, then with *auto* the name rules. So is a column
        that a cataloged table or view has gained since the scan that read it; a view column the names
        say nothing of is followed through the view's lineage. A column of a view the catalog lacks that
        a view reads is judged and followed the same way.
        """
        tagged, untagged, cleared = [], [], 0
        by_name: dict[str, str] = {}
        new_by_name: dict[str, str] = {}
        inherited: dict[str, list[str]] = {}
        new_inherited: dict[str, list[str]] = {}
        with self.store.tx() as con:
            columns = self.store.columns_for_datasource(ds["id"])
            labels = {c["id"]: f"{_qualified_label(c)}.{c['name']}" for c in columns}
            own: set[str] = set()
            excluded: set[str] = set()
            for c in columns:
                decision = patterns.decide(c.get("schema_name"), c["table_name"], c["name"]) if patterns else None
                rule = pii_name_rule(c["name"]) if auto and decision is None else None
                if rule:
                    by_name[labels[c["id"]]] = rule
                kept = bool(c.get("pii")) and not c.get("pii_from")
                if (kept or rule is not None) if decision is None else decision:
                    own.add(c["id"])
                elif decision is False:
                    excluded.add(c["id"])
            tables = [*self.store.tables(ds["id"]), *builtin_tables(ds.get("dialect"))]

            def outside(schema: str, table: str, column: str) -> bool | None:
                decision = patterns.decide(schema, table, column) if patterns else None
                if decision is None:
                    return True if auto and pii_name_rule(column) else None
                return decision

            judged = auto or bool(patterns and patterns.include)
            origins = inherited_pii(tables, columns, own, excluded, outside if judged else None)
            for c in columns:
                label = labels[c["id"]]
                origin = origins.get(c["id"])
                pii = c["id"] in own or origin is not None
                values: dict[str, Any] = {}
                if origin:
                    inherited[label] = origin
                if origin != (c.get("pii_from") or None):
                    values["pii_from"] = origin
                if pii != bool(c.get("pii")):
                    values["pii"] = pii
                    (tagged if pii else untagged).append(label)
                    if label in by_name:
                        new_by_name[label] = by_name[label]
                    if origin:
                        new_inherited[label] = origin
                # A column that becomes PII loses everything profiling derived from its values,
                # including the local value index, in the same update as the tag.
                scrub = pii and (_holds_values(c) or c.get("value_index_complete"))
                if scrub:
                    values.update(_stored_empty_profile())
                    values["value_index_complete"] = 0
                if values:
                    self.store.update("catalog_column", c["id"], values, con)
                if scrub:
                    self.store.clear_column_values(c["id"], con)
                    cleared += 1
            if cleared:
                self.store.mark_scrub(con)
            if tagged:
                self.store.mark_mask(con)
                # Now, before inference writes over these rows and no longer shows what to scrub.
                self._withhold_errors(con)
        if tagged or untagged or cleared:
            logger.info(
                "PII tags on %s: %d tagged, %d untagged, %d value profiles cleared",
                ds["name"], len(tagged), len(untagged), cleared,
            )
        if new_by_name:
            logger.info("PII tags on %s by column name: %s", ds["name"], new_by_name)
        if new_inherited:
            logger.info("PII tags on %s inherited by view columns: %s", ds["name"], new_inherited)
            # "users.*" and "unknown sources" stand for a view whose columns could not be told apart.
            untraced = sum(any(o.endswith(".*") or "." not in o for o in origin) for origin in new_inherited.values())
            if untraced:
                logger.info(
                    "%d view columns of %s could not be traced to their sources and are withheld; "
                    "a scan reads the view definitions again", untraced, ds["name"],
                )
        pii_columns = sorted(
            f"{_qualified_label(c)}.{c['name']}" for c in self.store.columns_for_datasource(ds["id"]) if c.get("pii")
        )
        return {
            "tagged": tagged, "untagged": untagged, "cleared": cleared, "pii_columns": pii_columns,
            "pii_auto_tagged": dict(sorted(by_name.items())),
            "pii_inherited": dict(sorted(inherited.items())),
        }

    def withhold_errors(self) -> None:
        """Drop the stored database messages of failed value probes and profiles of tables with PII
        columns and of the views over them."""
        with self.store.tx() as con:
            self._withhold_errors(con)

    def _withhold_errors(self, con: sqlite3.Connection) -> None:
        holds_pii = self._pii_tables(con)
        self._withhold_probe_errors(con, holds_pii)
        self._withhold_scan_errors(con, holds_pii)

    def _pii_tables(self, con: sqlite3.Connection, datasource_id: str | None = None) -> set[str]:
        """The tables and views whose database errors can quote PII (see sqlcheck.pii_tables), of one
        datasource or of all. Read through *con*, so the tags its transaction set count.
        """
        pii = {row[0] for row in con.execute("SELECT DISTINCT table_id FROM catalog_column WHERE pii")}
        by_datasource: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in con.execute(
            "SELECT t.id, t.datasource_id, t.schema_name, t.name, t.table_type, t.view_sources, d.dialect "
            "FROM catalog_table t JOIN datasource d ON d.id = t.datasource_id "
            "WHERE ?1 IS NULL OR t.datasource_id = ?1",
            (datasource_id,),
        ):
            table = dict(row)
            try:
                table["view_sources"] = json.loads(table["view_sources"] or "null")
            except ValueError:
                table["view_sources"] = None  # unknown, like a view scanned before its sources were kept
            by_datasource[table["datasource_id"]].append(table)
        found: set[str] = set()
        for tables in by_datasource.values():
            # Without a tagged column a datasource has nothing to withhold, whatever its views read.
            if any(t["id"] in pii for t in tables):
                found |= pii_tables(tables + builtin_tables(tables[0]["dialect"]), pii)
        return found

    def _can_quote_pii(self, ds: dict[str, Any], table: dict[str, Any]) -> bool:
        """Whether the database error of a read of *table* can quote PII. Unreadable tags count."""
        try:
            if pii_column_names(self.store.columns(table["id"])):
                return True
            with self.store.tx() as con:
                return table["id"] in self._pii_tables(con, ds["id"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not tell whether %s holds PII, its error is withheld: %s", table["name"], error_kind(exc))
            return True

    def _withhold_probe_errors(self, con: sqlite3.Connection, holds_pii: set[str]) -> None:
        like = f"%{inference.PROBE_FAILED}%"
        found = []  # (statement, row id, reasons)
        for row in con.execute(
            "SELECT r.id, r.evidence, s.table_id, t.table_id FROM relationship r "
            "JOIN catalog_column s ON s.id = r.source_column_id JOIN catalog_column t ON t.id = r.target_column_id "
            "WHERE r.evidence LIKE ?",
            (like,),
        ):
            if row[2] in holds_pii or row[3] in holds_pii:
                reasons = json.loads(row[1]).get("reasons") or []
                found.append(("UPDATE relationship SET evidence = json_set(evidence, '$.reasons', json(?)) WHERE id = ?", row[0], reasons))
        # Reviewing or deleting a relationship copied its reasons into the changelog, under column labels.
        pii: dict[str, bool] = {}
        for c in con.execute(
            "SELECT c.name, t.id, t.name AS table_name, t.schema_name "
            "FROM catalog_column c JOIN catalog_table t ON t.id = c.table_id"
        ):
            label = f"{_qualified_label(dict(c))}.{c['name']}"
            pii[label] = pii.get(label, False) or c["id"] in holds_pii
        for row in con.execute("SELECT seq, detail FROM changelog WHERE entity_type = 'relationship' AND detail LIKE ?", (like,)):
            detail = json.loads(row[1])
            # A column no longer in any catalog may have been PII.
            if pii.get(detail.get("source"), True) or pii.get(detail.get("target"), True):
                reasons = detail.get("evidence") or []
                found.append(("UPDATE changelog SET detail = json_set(detail, '$.evidence', json(?)) WHERE seq = ?", row[0], reasons))
        withheld = 0
        for statement, row_id, reasons in found:
            kept = [
                inference.PROBE_FAILED + "[pii]"
                if r.startswith(inference.PROBE_FAILED) and not WITHHELD_ERROR.fullmatch(r[len(inference.PROBE_FAILED):])
                else r
                for r in reasons
            ]
            if kept != reasons:
                con.execute(statement, (json.dumps(kept, ensure_ascii=False), row_id))
                withheld += 1
        if withheld:
            self.store.mark_scrub(con)
            logger.info("Withheld %d stored value probe errors", withheld)

    def _withhold_scan_errors(self, con: sqlite3.Connection, holds_pii: set[str]) -> None:
        """The profiling warnings each scan kept in the changelog."""
        pii: dict[tuple[str, str], bool] = {}  # (datasource id, table name) of the cataloged tables
        for t in con.execute(
            "SELECT t.datasource_id, t.name, t.id FROM catalog_table t "
            "WHERE EXISTS (SELECT 1 FROM catalog_column c WHERE c.table_id = t.id)"
        ):
            pii[t[0], t[1]] = pii.get((t[0], t[1]), False) or t[2] in holds_pii
        found = []  # (warnings, changelog seq)
        for row in con.execute(
            "SELECT seq, entity_id, detail FROM changelog "
            "WHERE entity_type = 'datasource' AND action = 'scan' AND detail LIKE ?",
            (f"%{PROFILING}%{PROFILING_FAILED}%",),
        ):
            warnings = json.loads(row[2]).get("warnings") or []
            kept = []
            for warning in warnings:
                head, failed, error = warning.partition(PROFILING_FAILED)
                # A table no longer in the catalog may have had PII columns.
                if (
                    failed and head.startswith(PROFILING) and not WITHHELD_ERROR.fullmatch(error)
                    and pii.get((row[1], head[len(PROFILING):]), True)
                ):
                    warning = f"{head}{failed}[pii]"
                kept.append(warning)
            if kept != warnings:
                found.append((json.dumps(kept, ensure_ascii=False), row[0]))
        if found:
            con.executemany("UPDATE changelog SET detail = json_set(detail, '$.warnings', json(?)) WHERE seq = ?", found)
            self.store.mark_scrub(con)
            logger.info("Withheld the stored profiling errors of %d scans", len(found))

    def _profile_table(self, ds: dict[str, Any], table: dict[str, Any], warnings: list[str]) -> bool:
        """Profile one table in place (the knowledge store refreshes its catalog this way)."""
        probe = self._probe_table(ds, table)
        warnings.extend(probe.warnings)
        if not probe.ok:
            return False
        self._commit_probe(table, probe)
        self.store.scrub()
        return True

    def _probe_all(self, ds: dict[str, Any], tables: list[dict[str, Any]], workers: int) -> list[tuple[dict[str, Any], _Probe]]:
        """Probe each table (reads only) and return the results in table order.

        One failing table must not stop the scan, so the failure is a probe that carries the
        warning, exactly as the serial loop produced it.
        """

        def run(table: dict[str, Any]) -> _Probe:
            try:
                return self._probe_table(ds, table)
            except Exception as exc:  # noqa: BLE001
                return _Probe({}, None, [_profiling_warning(table["name"], exc, self._can_quote_pii(ds, table))], False)

        if workers > 1 and len(tables) > 1:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="profile") as pool:
                return list(zip(tables, pool.map(run, tables)))
        return [(table, run(table)) for table in tables]

    def _probe_table(self, ds: dict[str, Any], table: dict[str, Any]) -> _Probe:
        """Read what profiling needs for one table: samples, a row count, small value sets.

        Nothing here writes to the store, so any number of these can run at once.
        """
        columns = self.store.columns(table["id"])
        if not columns:
            return _Probe({}, None, [], False)
        try:
            pii = pii_column_names(columns)
        except Exception as exc:  # noqa: BLE001
            # Guessing that no column is PII would move exactly the values the tags guard.
            logger.warning("Skipping value sampling of %s: could not read PII tags (%s)", table["name"], exc)
            return _Probe(
                {c["name"]: dict(EMPTY_PROFILE) for c in columns},
                table.get("row_count"),
                [f"Could not read the PII tags of {table['name']}: its values were not sampled and stored profiles were cleared"],
                True,
                withheld=True,
            )
        qualified = self._qualify(table)
        dialect = sqlglot_dialect(ds.get("dialect"))
        large = {c["name"] for c in columns if c["name"] not in pii and is_large_object(c.get("data_type"))}
        if large:
            logger.info("Left large-object columns of %s out of the sample: %s", table["name"], ", ".join(sorted(large)))
        selected = [c["name"] for c in columns if c["name"] not in pii and c["name"] not in large]
        stats: dict[str, dict[str, Any]] = {name: dict(EMPTY_PROFILE) for name in (*pii, *large)}
        if selected:
            # PII columns stay out of the SELECT itself, so their values never leave the database; large
            # objects too, so a sample of 1,000 rows does not read 1,000 documents in full.
            select_list = ", ".join(quote_ident(n) for n in selected) if pii or large else "*"
            try:
                result = self.connections.run_readonly(
                    ds, transpile(f"SELECT {select_list} FROM {qualified} LIMIT {self.sample_rows}", dialect),
                    max_rows=self.sample_rows,
                )
            except Exception as exc:  # noqa: BLE001
                # A view has no tagged column of its own: what it reads decides.
                holds_pii = bool(pii) or self._can_quote_pii(ds, table)
                return _Probe({}, None, [_profiling_warning(table["name"], exc, holds_pii)], False)
            stats.update(profile_rows(columns, result.columns, result.rows, pii))
        else:
            logger.info("Every column of %s is tagged PII or a large object: skipping value sampling", table["name"])
        row_count = None
        try:
            row_count = self._run(ds, f"SELECT COUNT(*) FROM {qualified}")[0][0]
        except Exception:  # noqa: BLE001
            pass
        primary_key = []
        if selected:
            self._mark_empty_columns(ds, table, stats, qualified, covered=len(result.rows) < self.sample_rows)
            if not table.get("pk") or table.get("pk_inferred"):
                sample_size = len(result.rows)
                candidates = sample_key_candidates(stats, selected, sample_size)
                covered = not result.truncated and (
                    row_count == sample_size or (row_count is None and sample_size < self.sample_rows)
                )
                verified = set(candidates) if covered else self._verify_unique_keys(ds, qualified, candidates)
                primary_key = inference.infer_primary_key(
                    table, [c | stats[c["name"]] for c in columns if c["name"] in verified],
                )

        for name, column_stats in stats.items():
            if not column_stats.get("needs_distinct_probe") or name in pii:
                continue
            try:
                quoted = quote_ident(name)
                rows = self._run(
                    ds,
                    f"SELECT DISTINCT {quoted} FROM {qualified} WHERE {quoted} IS NOT NULL LIMIT {LOW_CARDINALITY_MAX + 1}",
                )
                values = [r[0] for r in rows]
                # A binary value would be shown as a sample; without it the set is not complete either.
                if len(values) <= LOW_CARDINALITY_MAX and not any(is_binary(v) for v in values):
                    column_stats["distinct_values"] = values
                    merged = list(column_stats["sample_values"])
                    for value in values:
                        if value not in merged and not (isinstance(value, str) and len(value) > 60):
                            merged.append(value)
                    column_stats["sample_values"] = merged
                    column_stats["value_set_complete"] = True
            except Exception:  # noqa: BLE001
                pass

        # The local value index: the small value sets a question can name, kept so answerability
        # does not have to LIKE-sweep the database later. PII columns never reach this point with
        # values, and are excluded again in the commit.
        by_name = {c["name"]: c for c in columns}
        for name, column_stats in stats.items():
            column = by_name.get(name)
            column_stats["index_values"] = None
            if column is None or name in pii:
                continue
            if not _indexable_column(column, column_stats, row_count, self.value_index_max):
                continue
            if column_stats.get("value_set_complete"):
                values = column_stats.get("distinct_values")
            else:
                try:
                    quoted = quote_ident(name)
                    rows = self._run(
                        ds,
                        f"SELECT DISTINCT {quoted} FROM {qualified} WHERE {quoted} IS NOT NULL "
                        f"LIMIT {self.value_index_max + 1}",
                    )
                    found = [r[0] for r in rows]
                except Exception:  # noqa: BLE001
                    found = None
                values = found if found is not None and len(found) <= self.value_index_max else None
            if values is None or not _indexable_values(values):
                continue
            column_stats["index_values"] = values
        return _Probe(stats, row_count, [], True, primary_key=primary_key)

    def _verify_unique_keys(self, ds: dict[str, Any], qualified: str, candidates: list[str]) -> set[str]:
        """Check both uniqueness and absence of NULLs in the same aggregate snapshot."""
        verified: set[str] = set()

        def check(batch: list[str]) -> None:
            quoted = [quote_ident(name) for name in batch]
            counts = ", ".join(f"COUNT({col}), COUNT(DISTINCT {col})" for col in quoted)
            try:
                rows = self._run(ds, f"SELECT COUNT(*), {counts} FROM {qualified}", max_rows=2)
            except Exception as exc:  # noqa: BLE001
                # A type that cannot be compared must not suppress the other candidates.
                if len(batch) > 1:
                    middle = len(batch) // 2
                    check(batch[:middle])
                    check(batch[middle:])
                else:
                    logger.info("Could not verify key uniqueness for %s: %s", qualified, type(exc).__name__)
                return
            if len(rows) != 1 or len(rows[0]) != 1 + 2 * len(batch):
                return
            total, *counts_by_column = rows[0]
            if type(total) is not int or total <= 0:
                return
            for name, non_null, distinct in zip(batch, counts_by_column[::2], counts_by_column[1::2]):
                if type(non_null) is int and type(distinct) is int and total == non_null == distinct:
                    verified.add(name)

        for start in range(0, len(candidates), UNIQUE_COUNT_BATCH):
            check(candidates[start : start + UNIQUE_COUNT_BATCH])
        return verified

    def _mark_empty_columns(
        self, ds: dict[str, Any], table: dict[str, Any], stats: dict[str, dict[str, Any]], qualified: str, *, covered: bool
    ) -> None:
        """Prove which columns NULL in every sampled row hold no value in the whole table.

        Follows Auto Ontology's empty-column marks (#966): such a column looks like one never
        profiled, and a query filtering on it returns no rows. A sample that read the whole table is
        proof enough; otherwise one ``COUNT(col), ...`` statement per batch of columns settles it. A
        failed count leaves the rest unproven rather than marked.
        """
        blank = [name for name, s in stats.items() if s.get("null_fraction") == 1.0 and s.get("holds_no_value") is None]
        if not blank:
            return
        if covered:
            empty = set(blank)
        else:
            empty = set()
            for start in range(0, len(blank), EMPTY_COUNT_BATCH):
                batch = blank[start : start + EMPTY_COUNT_BATCH]
                counts = ", ".join(f"COUNT({quote_ident(name)})" for name in batch)
                try:
                    row = self._run(ds, f"SELECT {counts} FROM {qualified}")[0]
                except Exception as exc:  # noqa: BLE001
                    logger.info("Could not count the empty columns of %s: %s", table["name"], type(exc).__name__)
                    return
                for name, count in zip(batch, row):
                    if count == 0:
                        empty.add(name)
                    else:
                        stats[name]["holds_no_value"] = False
        for name in empty:
            stats[name]["holds_no_value"] = True
        if empty:
            logger.info("Columns of %s with no value: %s", table["name"], ", ".join(sorted(empty)))

    def _commit_probe(self, table: dict[str, Any], probe: _Probe, *, infer_key: bool = False) -> list[str]:
        """Write one table's profile and inferred key in one transaction."""
        update_key = infer_key and (not table.get("pk") or table.get("pk_inferred"))
        if not probe.ok and not (update_key and table.get("pk_inferred")):
            return []
        by_name = {c["name"]: c for c in self.store.columns(table["id"])}
        with self.store.tx() as con:
            if probe.withheld and any(_holds_values(c) for c in by_name.values()):
                self.store.mark_scrub(con)
            for name, s in probe.stats.items():
                col = by_name.get(name)
                if not col:
                    continue
                values = None if col.get("pii") else s.get("index_values")
                if values is None:
                    self.store.clear_column_values(col["id"], con)
                else:
                    self.store.replace_column_values(col["id"], values, con)
                self.store.update(
                    "catalog_column",
                    col["id"],
                    {
                        "sample_values": s["sample_values"],
                        "is_unique": s["is_unique"],
                        "null_fraction": s["null_fraction"],
                        "distinct_in_sample": s["distinct_in_sample"],
                        "min_value": s["min_value"],
                        "max_value": s["max_value"],
                        "format": s["format"],
                        "value_set_complete": bool(s.get("value_set_complete")),
                        "list_separator": s.get("list_separator"),
                        "value_index_complete": 1 if values is not None else 0,
                        "holds_no_value": s.get("holds_no_value"),
                    },
                    con,
                )
            if probe.ok:
                self.store.update("catalog_table", table["id"], {"row_count": probe.row_count, "profiled_at": now()}, con)
            if update_key and (probe.primary_key or table.get("pk_inferred")):
                pk = [name for name in probe.primary_key if name in by_name and not by_name[name].get("pii")]
                updated = con.execute(
                    "UPDATE catalog_table SET pk = ?, pk_inferred = ? "
                    "WHERE id = ? AND (pk_inferred = 1 OR pk IS NULL OR pk = '[]')",
                    (json.dumps(pk), int(bool(pk)), table["id"]),
                )
                if updated.rowcount:
                    return pk
        return []

    # --------------------------------------------------------------- inference
    def infer_relationships(
        self, ds: dict[str, Any], *, probe: bool = True, scanned: set[str] | None = None
    ) -> dict[str, Any]:
        """Infer joins using the current catalog keys. With *scanned*, candidate pairs with
        neither side among them keep their stored relationship and are not probed again, so a small
        filtered scan stays fast on a large catalog."""
        tables = self.store.tables(ds["id"])
        columns_by_table = {t["id"]: self.store.columns(t["id"]) for t in tables}
        with self.store.tx() as con:
            holds_pii = self._pii_tables(con, ds["id"])
        for t in tables:
            t["pii"] = t["id"] in holds_pii

        # FK candidates by name, confirmed by value containment.
        existing = {
            (r["source_column_id"], r["target_column_id"]): r
            for r in self.store.relationships(ds["id"], ("accepted", "proposed", "rejected"))
        }
        locked = {k for k, r in existing.items() if r["origin"] in ("declared", "manual") or (r.get("evidence") or {}).get("reviewed")}
        candidates, unlinked = inference.candidate_pairs(tables, columns_by_table, locked)
        kept: set[tuple[str, str]] = set()
        counts = {"accepted": 0, "proposed": 0}
        with_probe = probe
        keys: list[dict[str, Any]] | None = None  # single-column keys, built for the first chance check

        def key_of(cand: inference.Candidate) -> tuple[str, str]:
            return (cand.source["id"], cand.target["id"])

        # Everything the name rules kept is probed first, in batched statements; the decisions below
        # then run in candidate order, so the outcome does not depend on how the probes were folded.
        pending: list[inference.Candidate] = []
        for cand in candidates:
            key = key_of(cand)
            if key in locked:
                kept.add(key)
                continue
            if scanned is not None and cand.source["table_id"] not in scanned and cand.target["table_id"] not in scanned:
                if key in existing:
                    kept.add(key)  # the evidence from the scan that read these tables stands
                continue
            pending.append(cand)
        if with_probe and pending:
            inference.probe_containments(
                pending,
                run=lambda sql: self._run(ds, sql),
                qualify=self._qualify,
                quote=quote_ident,
            )
        # Writes are collected and committed once: a transaction per inferred relationship meant a
        # fresh SQLite connection (and its close) per row, which cost more than reading the values.
        writes: list[tuple[dict[str, Any] | None, tuple[str, str], dict[str, Any]]] = []
        drops: list[tuple[str, str]] = []
        for cand in pending:
            key = key_of(cand)
            if with_probe:
                if cand.containment is not None and cand.containment < inference.MIN_CONTAINMENT:
                    if keys is None:
                        keys = inference.key_columns(tables, columns_by_table)
                    inference.probe_chance(
                        cand,
                        run=lambda sql: self._run(ds, sql),
                        qualify=self._qualify,
                        quote=quote_ident,
                        decoys=inference.decoy_keys(cand, keys),
                    )
            verdict = inference.decide(cand)
            if verdict is None:
                continue
            status, confidence = verdict
            counts[status] += 1
            kept.add(key)
            evidence = {
                "reasons": cand.reasons,
                "name_score": cand.name_score,
                "containment": cand.containment,
                "probe_size": cand.probe_size,
            }
            if cand.extension_of:
                evidence["extension_of"] = cand.extension_of
            if cand.trimmed:
                evidence["trimmed"] = True
            if cand.chance is not None:
                evidence["chance"] = cand.chance
            writes.append((existing.get(key), key, {
                "origin": "inferred", "status": status, "confidence": confidence, "evidence": evidence,
                "role": cand.role, "updated_at": now(),
            }))
            if status == "accepted" and cand.extension_of:
                drops.append((key[0], f"key of an extension of {cand.extension_of}"))
        with self.store.tx() as con:
            for row, key, values in writes:
                if row:
                    self.store.update("relationship", row["id"], values, con)
                else:
                    self.store.insert(
                        "relationship",
                        {"id": new_id("rel"), "datasource_id": ds["id"], "source_column_id": key[0], "target_column_id": key[1], "is_default": 1, **values},
                        con,
                    )
            # Inferred rows no longer supported by evidence disappear (reviewed ones stay).
            for key, row in existing.items():
                if row["origin"] == "inferred" and key not in kept and key not in locked:
                    con.execute("DELETE FROM relationship WHERE id = ?", (row["id"],))
        for column_id, reason in drops:
            self.store.drop_key_attributes(column_id, reason)

        self._refresh_cardinality_and_defaults(ds)
        junctions = self._refresh_junctions(ds, tables, columns_by_table)
        return {
            "relationships_auto_accepted": counts["accepted"],
            "relationships_proposed": counts["proposed"],
            "junction_tables": junctions,
            "unlinked_id_columns": [f"{u['table']['name']}.{u['column']['name']}" for u in unlinked][:50],
        }

    def _refresh_cardinality_and_defaults(self, ds: dict[str, Any]) -> None:
        rels = self.store.relationships(ds["id"], ("accepted", "proposed"))
        # One default per unordered pair of tables: orders.customer_id and customers.last_order_id
        # join the same two tables, so only one of them may be the default path.
        groups: dict[frozenset[str], list[dict[str, Any]]] = defaultdict(list)
        with self.store.tx() as con:
            for r in rels:
                card = "one_to_one" if r.get("source_is_unique") else "many_to_one"
                con.execute("UPDATE relationship SET cardinality = ? WHERE id = ?", (card, r["id"]))
                if r["status"] == "accepted":
                    groups[inference.join_pair(r)].append(r)
            for group in groups.values():
                # A declared key is one join: choose the default among the keys' holder rows, so a
                # shared column (tenant_id in every key) is never picked as the default by mistake.
                units: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
                for r in group:
                    members = r.get("constraints") or []
                    if not members:
                        units[f"rel:{r['id']}"].append((0, r))
                    for member in members:
                        units[member["name"]].append((member.get("position") or 0, r))
                holders = []
                for entries in units.values():
                    entries.sort(key=lambda item: item[0])
                    holders.append(key_holder(entries))
                if len(holders) == 1:
                    if not (holders[0].get("evidence") or {}).get("reviewed"):
                        for r in group:
                            con.execute(
                                "UPDATE relationship SET is_default = ? WHERE id = ?",
                                (1 if r["id"] == holders[0]["id"] else 0, r["id"]),
                            )
                    continue
                if any((r.get("evidence") or {}).get("default_reviewed") for r in group):
                    continue
                chosen = inference.default_join_choice(holders)
                logger.info(
                    "join default for %s: %s",
                    " <-> ".join(sorted({group[0]["source_table"], group[0]["target_table"]})),
                    next(f"{r['source_table']}.{r['source_column']} ({r.get('origin')})" for r in holders if r["id"] == chosen),
                )
                for r in group:
                    con.execute("UPDATE relationship SET is_default = ? WHERE id = ?", (1 if r["id"] == chosen else 0, r["id"]))

    def _refresh_junctions(
        self, ds: dict[str, Any], tables: list[dict[str, Any]], columns_by_table: dict[str, list[dict[str, Any]]]
    ) -> list[str]:
        fk_cols: dict[str, set[str]] = defaultdict(set)
        for r in self.store.relationships(ds["id"], ("accepted",)):
            fk_cols[r["source_table_id"]].add(r["source_column"])
        found = []
        with self.store.tx() as con:
            for t in tables:
                if (t.get("junction_reason") or "").startswith("host:"):
                    if t.get("is_junction"):
                        found.append(t["name"])
                    continue
                verdict = inference.junction_verdict(t, columns_by_table[t["id"]], fk_cols.get(t["id"], set()))
                if verdict is None:
                    self.store.update("catalog_table", t["id"], {"is_junction": 0, "junction_reason": None}, con)
                    continue
                certain, reason = verdict
                self.store.update(
                    "catalog_table", t["id"],
                    {"is_junction": 1 if certain else 0, "junction_reason": reason if certain else f"candidate: {reason}"},
                    con,
                )
                found.append(t["name"] if certain else f"{t['name']} (candidate)")
        return found
