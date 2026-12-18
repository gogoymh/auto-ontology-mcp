"""SQLite-backed ontology store.

Holds what Auto Ontology keeps in Postgres: the physical catalog (tables,
columns, profiles), relationships between columns, and the semantic layer on
top (Terms, ColumnAttributes, SqlAttributes), plus a glossary, verified
example queries, a query log and a change log.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator, Protocol

logger = logging.getLogger(__name__)

SCHEMA = """
PRAGMA foreign_keys = ON;

-- A counter that moves with every committed write, so a cache can tell whether the rows it read
-- are still the rows in the store. Bumped inside the transaction that writes.
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
INSERT OR IGNORE INTO meta (key, value) VALUES ('revision', 0);

CREATE TABLE IF NOT EXISTS datasource (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL,
    dialect TEXT,
    description TEXT,
    schemas TEXT,
    table_filter TEXT,
    pii_columns TEXT,
    created_at TEXT NOT NULL,
    scanned_at TEXT
);

CREATE TABLE IF NOT EXISTS catalog_table (
    id TEXT PRIMARY KEY,
    datasource_id TEXT NOT NULL REFERENCES datasource(id) ON DELETE CASCADE,
    schema_name TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    table_type TEXT,
    description TEXT,
    row_count INTEGER,
    pk TEXT,
    pk_inferred INTEGER NOT NULL DEFAULT 0,
    is_junction INTEGER NOT NULL DEFAULT 0,
    junction_reason TEXT,
    profiled_at TEXT,
    view_sources TEXT,
    view_lineage TEXT,
    partition_key TEXT,
    UNIQUE (datasource_id, schema_name, name)
);

CREATE TABLE IF NOT EXISTS catalog_column (
    id TEXT PRIMARY KEY,
    table_id TEXT NOT NULL REFERENCES catalog_table(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    data_type TEXT,
    is_nullable INTEGER,
    ordinal INTEGER,
    description TEXT,
    sample_values TEXT,
    is_unique INTEGER,
    null_fraction REAL,
    distinct_in_sample INTEGER,
    min_value TEXT,
    max_value TEXT,
    format TEXT,
    value_set_complete INTEGER NOT NULL DEFAULT 0,
    list_separator TEXT,
    pii INTEGER NOT NULL DEFAULT 0,
    pii_from TEXT,
    value_index_complete INTEGER NOT NULL DEFAULT 0,
    holds_no_value INTEGER,
    UNIQUE (table_id, name)
);

CREATE TABLE IF NOT EXISTS catalog_column_value (
    column_id TEXT NOT NULL REFERENCES catalog_column(id) ON DELETE CASCADE,
    value TEXT NOT NULL,
    PRIMARY KEY (column_id, value)
);

CREATE TABLE IF NOT EXISTS relationship (
    id TEXT PRIMARY KEY,
    datasource_id TEXT NOT NULL REFERENCES datasource(id) ON DELETE CASCADE,
    source_column_id TEXT NOT NULL REFERENCES catalog_column(id) ON DELETE CASCADE,
    target_column_id TEXT NOT NULL REFERENCES catalog_column(id) ON DELETE CASCADE,
    origin TEXT NOT NULL,
    status TEXT NOT NULL,
    confidence REAL,
    evidence TEXT,
    cardinality TEXT,
    is_default INTEGER NOT NULL DEFAULT 1,
    role TEXT,
    description TEXT,
    verification_layer TEXT,
    updated_at TEXT,
    UNIQUE (source_column_id, target_column_id)
);

-- One column pair can belong to several declared keys (tenant_id is in every key of a
-- multi-tenant schema), so each key lists its pairs with their position in the key.
CREATE TABLE IF NOT EXISTS relationship_constraint (
    relationship_id TEXT NOT NULL REFERENCES relationship(id) ON DELETE CASCADE,
    constraint_name TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (relationship_id, constraint_name)
);

CREATE TABLE IF NOT EXISTS term (
    id TEXT PRIMARY KEY,
    datasource_id TEXT NOT NULL REFERENCES datasource(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    description TEXT,
    synonyms TEXT,
    status TEXT NOT NULL DEFAULT 'draft',
    primary_table_id TEXT REFERENCES catalog_table(id) ON DELETE SET NULL,
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    certified_at TEXT,
    kind TEXT NOT NULL DEFAULT 'entity',
    body TEXT,
    spec TEXT,
    -- Ontology constraints (subclass_of, disjoint_with, cardinality, enum, key, unit, constraints,
    -- iri, same_as) as JSON, kept for export_ontology.
    ontology TEXT,
    UNIQUE (datasource_id, name)
);

-- Typed links between Terms (is_a, part_of, related_to, ...), as in Auto Ontology's
-- semantic relationship types. source_id points at sources.id in the knowledge store.
CREATE TABLE IF NOT EXISTS term_relation (
    id TEXT PRIMARY KEY,
    datasource_id TEXT NOT NULL REFERENCES datasource(id) ON DELETE CASCADE,
    source_term_id TEXT NOT NULL REFERENCES term(id) ON DELETE CASCADE,
    relation TEXT NOT NULL,
    target_term_id TEXT NOT NULL REFERENCES term(id) ON DELETE CASCADE,
    description TEXT,
    source_id INTEGER,
    evidence TEXT,
    valid_from TEXT,
    valid_until TEXT,
    superseded_by TEXT,
    retracted_reason TEXT,
    value_history TEXT,
    status TEXT NOT NULL DEFAULT 'unverified',
    authorized_by TEXT,
    authorized_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (source_term_id, relation, target_term_id)
);

-- Which knowledge sources a Term's definition or body came from.
CREATE TABLE IF NOT EXISTS term_source (
    term_id TEXT NOT NULL REFERENCES term(id) ON DELETE CASCADE,
    source_id INTEGER NOT NULL,
    locator TEXT,
    evidence TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (term_id, source_id)
);

CREATE TABLE IF NOT EXISTS column_attribute (
    id TEXT PRIMARY KEY,
    term_id TEXT NOT NULL REFERENCES term(id) ON DELETE CASCADE,
    column_id TEXT NOT NULL REFERENCES catalog_column(id) ON DELETE CASCADE,
    display_name TEXT NOT NULL,
    description TEXT,
    synonyms TEXT,
    UNIQUE (term_id, column_id)
);

CREATE TABLE IF NOT EXISTS sql_attribute (
    id TEXT PRIMARY KEY,
    term_id TEXT NOT NULL REFERENCES term(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    description TEXT,
    expression TEXT NOT NULL,
    kind TEXT NOT NULL,
    source TEXT,
    status TEXT NOT NULL DEFAULT 'draft',
    validation TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    certified_at TEXT,
    UNIQUE (term_id, name)
);

CREATE TABLE IF NOT EXISTS glossary (
    id TEXT PRIMARY KEY,
    datasource_id TEXT REFERENCES datasource(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    definition TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS glossary_scope_name
    ON glossary (COALESCE(datasource_id, ''), name);

CREATE TABLE IF NOT EXISTS example_query (
    id TEXT PRIMARY KEY,
    datasource_id TEXT NOT NULL REFERENCES datasource(id) ON DELETE CASCADE,
    question TEXT NOT NULL,
    sql TEXT NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL
);

-- Representative questions whose results must hold after every staged change (stage_changes verify).
CREATE TABLE IF NOT EXISTS golden_query (
    id TEXT PRIMARY KEY,
    datasource_id TEXT NOT NULL REFERENCES datasource(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    sql TEXT NOT NULL,
    expect_rows INTEGER,
    min_rows INTEGER,
    max_rows INTEGER,
    assertions TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (datasource_id, name)
);

-- Registered reports that can be traced for impact and selectively revalidated when schemas, metrics, or sources change.
CREATE TABLE IF NOT EXISTS saved_report (
    id TEXT PRIMARY KEY,
    datasource_id TEXT NOT NULL REFERENCES datasource(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    question TEXT,
    sql TEXT NOT NULL,
    terms TEXT,
    policy TEXT NOT NULL DEFAULT 'report',
    last_verified_at TEXT,
    last_status TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (datasource_id, name)
);

-- Structured change events (document revision, schema diff, metric edit) for change tracking and impact analysis.
CREATE TABLE IF NOT EXISTS change_event (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    datasource_id TEXT,
    target TEXT NOT NULL,
    summary TEXT,
    diff TEXT,
    impact TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS query_log (
    id TEXT PRIMARY KEY,
    datasource_id TEXT NOT NULL REFERENCES datasource(id) ON DELETE CASCADE,
    question TEXT,
    sql TEXT NOT NULL,
    status TEXT NOT NULL,
    row_count INTEGER,
    truncated INTEGER,
    error TEXT,
    terms TEXT,
    executed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS changelog (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT,
    action TEXT NOT NULL,
    detail TEXT
);

CREATE INDEX IF NOT EXISTS idx_column_table ON catalog_column (table_id);
CREATE INDEX IF NOT EXISTS idx_attr_term ON column_attribute (term_id);
CREATE INDEX IF NOT EXISTS idx_attr_column ON column_attribute (column_id);
CREATE INDEX IF NOT EXISTS idx_sqlattr_term ON sql_attribute (term_id);
CREATE INDEX IF NOT EXISTS idx_rel_source ON relationship (source_column_id);
CREATE INDEX IF NOT EXISTS idx_rel_target ON relationship (target_column_id);
CREATE INDEX IF NOT EXISTS idx_term_table ON term (primary_table_id);

-- Not 0 while values deleted from the store may still be in its files (see Store.scrub). A store
-- scanned before this mark existed starts pending: it may hold values an earlier version cleared.
INSERT OR IGNORE INTO meta (key, value) SELECT 'scrub_pending', EXISTS (SELECT 1 FROM catalog_column);

-- Not 0 while stored queries may hold values of PII columns. A store with queries starts pending:
-- an earlier version stored them as written.
INSERT OR IGNORE INTO meta (key, value)
SELECT 'mask_pending', EXISTS (SELECT 1 FROM query_log) OR EXISTS (SELECT 1 FROM example_query);
-- SQL attributes and Term bodies are masked since a later version: a store that has them is pending once more.
UPDATE meta SET value = value + 1 WHERE key = 'mask_pending'
    AND NOT EXISTS (SELECT 1 FROM meta WHERE key = 'mask_prose')
    AND (EXISTS (SELECT 1 FROM sql_attribute) OR EXISTS (SELECT 1 FROM term WHERE body IS NOT NULL));
INSERT OR IGNORE INTO meta (key, value) VALUES ('mask_prose', 1);
-- Likewise for the values measures over PII columns returned, which were stored with their validation.
UPDATE meta SET value = value + 1 WHERE key = 'mask_pending'
    AND NOT EXISTS (SELECT 1 FROM meta WHERE key = 'mask_measure')
    AND EXISTS (SELECT 1 FROM sql_attribute);
INSERT OR IGNORE INTO meta (key, value) VALUES ('mask_measure', 1);
-- Likewise for database error messages, which can quote the values a query read.
UPDATE meta SET value = value + 1 WHERE key = 'mask_pending'
    AND NOT EXISTS (SELECT 1 FROM meta WHERE key = 'mask_error')
    AND EXISTS (SELECT 1 FROM query_log WHERE error IS NOT NULL);
INSERT OR IGNORE INTO meta (key, value) VALUES ('mask_error', 1);
-- And for the messages of failed value probes, kept as evidence of a relationship and in its changelog.
UPDATE meta SET value = value + 1 WHERE key = 'mask_pending'
    AND NOT EXISTS (SELECT 1 FROM meta WHERE key = 'mask_probe')
    AND (EXISTS (SELECT 1 FROM relationship WHERE evidence LIKE '%value probe failed:%')
        OR EXISTS (SELECT 1 FROM changelog WHERE entity_type = 'relationship' AND detail LIKE '%value probe failed:%'));
INSERT OR IGNORE INTO meta (key, value) VALUES ('mask_probe', 1);
-- And for the messages of failed profiles, kept in the changelog entry of their scan.
UPDATE meta SET value = value + 1 WHERE key = 'mask_pending'
    AND NOT EXISTS (SELECT 1 FROM meta WHERE key = 'mask_profiling')
    AND (EXISTS (SELECT 1 FROM changelog WHERE entity_type = 'datasource' AND detail LIKE '%Profiling % failed: %')
        -- Value probe errors are now withheld for every relationship of a table with a PII column.
        OR EXISTS (SELECT 1 FROM relationship WHERE evidence LIKE '%value probe failed:%')
        OR EXISTS (SELECT 1 FROM changelog WHERE entity_type = 'relationship' AND detail LIKE '%value probe failed:%'));
INSERT OR IGNORE INTO meta (key, value) VALUES ('mask_profiling', 1);
-- Query errors are now withheld by the tables read, not only by the tagged columns.
UPDATE meta SET value = value + 1 WHERE key = 'mask_pending'
    AND NOT EXISTS (SELECT 1 FROM meta WHERE key = 'mask_table_error')
    AND EXISTS (SELECT 1 FROM query_log WHERE error IS NOT NULL);
INSERT OR IGNORE INTO meta (key, value) VALUES ('mask_table_error', 1);
-- Profiling and value probe errors are now withheld for the views over tables with PII columns too.
UPDATE meta SET value = value + 1 WHERE key = 'mask_pending'
    AND NOT EXISTS (SELECT 1 FROM meta WHERE key = 'mask_view_error')
    AND (EXISTS (SELECT 1 FROM changelog WHERE entity_type = 'datasource' AND detail LIKE '%Profiling % failed: %')
        OR EXISTS (SELECT 1 FROM relationship WHERE evidence LIKE '%value probe failed:%')
        OR EXISTS (SELECT 1 FROM changelog WHERE entity_type = 'relationship' AND detail LIKE '%value probe failed:%'));
INSERT OR IGNORE INTO meta (key, value) VALUES ('mask_view_error', 1);

-- A scan now follows a view through the views outside the catalog, to the tables under them. Lineage
-- stored earlier may end at a column of such a view, whose name tells nothing of what it hands out:
-- lineage that names anything outside the catalog is unknown once, until the next scan.
UPDATE catalog_table SET view_lineage = NULL
WHERE view_lineage IS NOT NULL AND NOT EXISTS (SELECT 1 FROM meta WHERE key = 'lineage_outside')
    AND CASE WHEN json_valid(view_lineage) THEN EXISTS (
        SELECT 1 FROM json_each(catalog_table.view_lineage) AS col,
            json_each(CASE WHEN col.type = 'array' THEN col.value ELSE '[]' END) AS ref
        WHERE NOT EXISTS (
            SELECT 1 FROM catalog_table AS t
            WHERE t.datasource_id = catalog_table.datasource_id
                AND lower(t.name) = lower(CASE WHEN ref.type = 'array' THEN json_extract(ref.value, '$[1]') END)
        )
    ) ELSE 1 END;
INSERT OR IGNORE INTO meta (key, value) VALUES ('lineage_outside', 1);

-- Lineage now keeps the columns of the views outside the catalog it passes through, so their names can
-- be judged. Earlier lineage lacks them: where no ref names a source that is not a table of the
-- catalog (a view outside it then, cataloged since or not), it is unknown once, until the next scan.
UPDATE catalog_table SET view_lineage = NULL
WHERE view_lineage IS NOT NULL AND NOT EXISTS (SELECT 1 FROM meta WHERE key = 'lineage_through')
    AND CASE WHEN json_valid(view_lineage) AND json_valid(view_sources) THEN EXISTS (
        SELECT 1 FROM (
            SELECT lower(CASE WHEN type = 'array' THEN json_extract(value, '$[1]') END) AS name
            FROM json_each(catalog_table.view_sources)
        ) AS source
        WHERE NOT EXISTS (
            SELECT 1 FROM catalog_table AS t
            WHERE t.datasource_id = catalog_table.datasource_id
                AND t.table_type IS NOT 'view' AND lower(t.name) = source.name
        ) AND NOT EXISTS (
            SELECT 1 FROM json_each(catalog_table.view_lineage) AS col,
                json_each(CASE WHEN col.type = 'array' THEN col.value ELSE '[]' END) AS ref
            WHERE lower(CASE WHEN ref.type = 'array' THEN json_extract(ref.value, '$[1]') END) = source.name
        )
    ) ELSE 1 END;
INSERT OR IGNORE INTO meta (key, value) VALUES ('lineage_through', 1);
"""

JSON_FIELDS = {"schemas", "table_filter", "pii_columns", "pk", "sample_values", "evidence", "synonyms", "validation", "terms", "detail", "spec", "view_sources", "view_lineage", "partition_key", "pii_from", "value_history", "ontology", "assertions", "diff", "impact"}

# Columns added after the first release; ALTER TABLE brings older stores up to date.
_MIGRATIONS: dict[str, list[tuple[str, str]]] = {
    "datasource": [
        ("table_filter", "TEXT"),
        ("pii_columns", "TEXT"),
    ],
    "catalog_table": [
        ("view_sources", "TEXT"),
        ("view_lineage", "TEXT"),
        ("partition_key", "TEXT"),
    ],
    "catalog_column": [
        ("list_separator", "TEXT"),
        ("pii", "INTEGER NOT NULL DEFAULT 0"),
        ("pii_from", "TEXT"),
        ("value_index_complete", "INTEGER NOT NULL DEFAULT 0"),
        ("holds_no_value", "INTEGER"),
    ],
    "column_attribute": [
        ("synonyms", "TEXT"),
    ],
    "term": [
        ("kind", "TEXT NOT NULL DEFAULT 'entity'"),
        ("body", "TEXT"),
        ("spec", "TEXT"),
        ("ontology", "TEXT"),
    ],
    "term_relation": [
        ("valid_from", "TEXT"),
        ("valid_until", "TEXT"),
        ("superseded_by", "TEXT"),
        ("retracted_reason", "TEXT"),
        ("value_history", "TEXT"),
        ("status", "TEXT NOT NULL DEFAULT 'unverified'"),
        ("authorized_by", "TEXT"),
        ("authorized_at", "TEXT"),
    ],
    "golden_query": [
        ("assertions", "TEXT"),
    ],
    "relationship": [
        ("verification_layer", "TEXT"),
    ],
}


def now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _decode(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    for key in JSON_FIELDS & out.keys():
        if isinstance(out[key], str):
            try:
                out[key] = json.loads(out[key])
            except ValueError:
                pass
    return out


def _encode(value: Any) -> Any:
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, default=str)
    if isinstance(value, bool):
        return int(value)
    return value


class WriteGate(Protocol):
    """What every write transaction of both stores passes while a staging is open (see staging.py)."""

    def open(self) -> bool: ...

    def before_commit(self, con: sqlite3.Connection, store: str) -> None: ...


def connect(path: Path, gate: WriteGate | None, timeout: float = 30) -> sqlite3.Connection:
    """A connection for one store operation; while a staging is open it also tracks schema changes."""
    if gate is not None and gate.open():
        from .journal import StagedConnection  # noqa: PLC0415 (only while staging)

        return sqlite3.connect(path, timeout=timeout, factory=StagedConnection)
    return sqlite3.connect(path, timeout=timeout)


def gated(con: sqlite3.Connection, gate: WriteGate | None, store: str) -> None:
    """Let an open staging record (or refuse) what the transaction wrote, just before it commits."""
    wrote = con.total_changes or getattr(con, "wrote_schema", False)
    if wrote and gate is not None and gate.open():
        gate.before_commit(con, store)


class Store:
    """Thin data-access layer. One short-lived connection per operation."""

    busy_timeout_s: float = 30
    gate: WriteGate | None = None

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self.tx() as con:
            for table, columns in _MIGRATIONS.items():
                existing = {r[1] for r in con.execute(f"PRAGMA table_info({table})").fetchall()}
                if not existing:
                    continue  # fresh store: SCHEMA creates the full table
                for name, decl in columns:
                    if name not in existing:
                        con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
            con.executescript(SCHEMA)
            con.execute("PRAGMA journal_mode = WAL")

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            con = connect(self.path, self.gate, self.busy_timeout_s)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA foreign_keys = ON")
            # The store runs in WAL mode, where NORMAL cannot corrupt the file and skips an fsync per
            # commit; only the last commits before a power loss (not a process crash) may roll back.
            con.execute("PRAGMA synchronous = NORMAL")
            try:
                yield con
                gated(con, self.gate, "ontology")
                if con.total_changes:
                    # A write happened in this transaction: move the revision in the same commit, so a
                    # reader never sees the new rows with the old revision (or the reverse).
                    con.execute("UPDATE meta SET value = value + 1 WHERE key = 'revision'")
                con.commit()
            except BaseException:
                con.rollback()
                raise
            finally:
                con.close()

    def mark_scrub(self, con: sqlite3.Connection) -> None:
        """Record, in the transaction that deletes values, that the files still hold their bytes."""
        con.execute("UPDATE meta SET value = value + 1 WHERE key = 'scrub_pending'")

    def mark_mask(self, con: sqlite3.Connection) -> None:
        """Record, in the transaction that tags a column PII, that stored text may hold its values."""
        con.execute("UPDATE meta SET value = value + 1 WHERE key = 'mask_pending'")

    def scrub(self) -> bool:
        """Rewrite the store and empty its WAL if values were deleted since the last time.

        SQLite leaves deleted bytes in free pages and in the WAL. ``secure_delete`` reaches neither
        the WAL's older frames nor pages freed before it was on, so the file is vacuumed instead.
        When another process keeps the store busy, the mark stays and a later call retries.
        """
        with self._lock:
            con = sqlite3.connect(self.path, timeout=self.busy_timeout_s, isolation_level=None)
            try:
                mark = con.execute("SELECT value FROM meta WHERE key = 'scrub_pending'").fetchone()[0]
                if not mark:
                    return False
                con.execute("VACUUM")
                if con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    logger.warning("Could not empty the WAL of %s: the store is in use, will retry", self.path)
                    return False
                # Only the mark read above: a deletion another process made meanwhile stays pending.
                con.execute("UPDATE meta SET value = 0 WHERE key = 'scrub_pending' AND value = ?", (mark,))
            except sqlite3.Error as exc:
                logger.warning("Could not scrub deleted values from %s, will retry: %s", self.path, exc)
                return False
            finally:
                con.close()
        logger.info("Scrubbed deleted values from the store files")
        return True

    # ------------------------------------------------------------------ generic
    def all(self, sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
        with self.tx() as con:
            return [_decode(r) for r in con.execute(sql, params).fetchall()]  # type: ignore[misc]

    def one(self, sql: str, params: tuple | list = ()) -> dict[str, Any] | None:
        with self.tx() as con:
            return _decode(con.execute(sql, params).fetchone())

    def scalar(self, sql: str, params: tuple | list = ()) -> Any:
        with self.tx() as con:
            row = con.execute(sql, params).fetchone()
            return row[0] if row else None

    def revision(self) -> int:
        """A counter that moves with every committed write, for caches keyed on the store."""
        with self.tx() as con:
            row = con.execute("SELECT value FROM meta WHERE key = 'revision'").fetchone()
        return int(row[0]) if row else 0

    def insert(self, table: str, values: dict[str, Any], con: sqlite3.Connection | None = None) -> None:
        cols = list(values)
        sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})"
        params = [_encode(values[c]) for c in cols]
        if con is not None:
            con.execute(sql, params)
        else:
            with self.tx() as c:
                c.execute(sql, params)

    def update(
        self, table: str, row_id: str, values: dict[str, Any], con: sqlite3.Connection | None = None
    ) -> None:
        if not values:
            return
        sets = ", ".join(f"{k} = ?" for k in values)
        params = [_encode(v) for v in values.values()] + [row_id]
        sql = f"UPDATE {table} SET {sets} WHERE id = ?"
        if con is not None:
            con.execute(sql, params)
        else:
            with self.tx() as c:
                c.execute(sql, params)

    # ------------------------------------------------------- column value index
    def column_values(self, column_ids: list[str]) -> dict[str, list[str]]:
        """The values indexed for these columns, keyed by column id."""
        out: dict[str, list[str]] = {}
        for start in range(0, len(column_ids), 500):
            chunk = column_ids[start : start + 500]
            marks = ", ".join("?" for _ in chunk)
            for row in self.all(
                f"SELECT column_id, value FROM catalog_column_value WHERE column_id IN ({marks})", chunk
            ):
                out.setdefault(row["column_id"], []).append(row["value"])
        return out

    def replace_column_values(self, column_id: str, values: list[str], con: sqlite3.Connection) -> None:
        con.execute("DELETE FROM catalog_column_value WHERE column_id = ?", (column_id,))
        if values:
            con.executemany(
                "INSERT OR IGNORE INTO catalog_column_value (column_id, value) VALUES (?, ?)",
                [(column_id, str(value)) for value in values],
            )

    def clear_column_values(self, column_id: str, con: sqlite3.Connection | None = None) -> None:
        if con is not None:
            con.execute("DELETE FROM catalog_column_value WHERE column_id = ?", (column_id,))
            return
        with self.tx() as c:
            c.execute("DELETE FROM catalog_column_value WHERE column_id = ?", (column_id,))

    def log(
        self,
        entity_type: str,
        entity_id: str | None,
        action: str,
        detail: dict[str, Any] | None = None,
        con: sqlite3.Connection | None = None,
    ) -> None:
        self.insert(
            "changelog",
            {
                "at": now(),
                "entity_type": entity_type,
                "entity_id": entity_id,
                "action": action,
                "detail": detail or {},
            },
            con,
        )

    def drop_key_attributes(self, column_id: str, reason: str) -> list[str]:
        """Remove the draft Term attributes mapped to *column_id*, once its key became a reference.

        An extension table's key (dim_customer.id -> customers.id) identifies the parent's entity, so
        an attribute of its own would model the same entity twice. Certified Terms keep theirs: the
        user signed those off. Returns the display names removed.
        """
        with self.tx() as con:
            rows = con.execute(
                "SELECT a.id, a.display_name FROM column_attribute a JOIN term tm ON tm.id = a.term_id "
                "WHERE a.column_id = ? AND tm.status != 'certified'",
                (column_id,),
            ).fetchall()
            for row in rows:
                con.execute("DELETE FROM column_attribute WHERE id = ?", (row["id"],))
            if rows:
                self.log("column", column_id, "drop_key_attributes", {"removed": [r["display_name"] for r in rows], "reason": reason}, con)
        if rows:
            logger.info("drop_key_attributes: %d attribute(s) of column %s removed (%s)", len(rows), column_id, reason)
        return [r["display_name"] for r in rows]

    # -------------------------------------------------------------- datasources
    def datasources(self) -> list[dict[str, Any]]:
        return self.all("SELECT * FROM datasource ORDER BY name")

    def datasource_by_name(self, name: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM datasource WHERE name = ? OR id = ?", (name, name))

    # ------------------------------------------------------------------ catalog
    def tables(self, datasource_id: str) -> list[dict[str, Any]]:
        return self.all(
            "SELECT * FROM catalog_table WHERE datasource_id = ? ORDER BY schema_name, name",
            (datasource_id,),
        )

    def table(self, table_id: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM catalog_table WHERE id = ?", (table_id,))

    def columns(self, table_id: str) -> list[dict[str, Any]]:
        return self.all(
            "SELECT * FROM catalog_column WHERE table_id = ? ORDER BY ordinal, name", (table_id,)
        )

    def columns_for_datasource(self, datasource_id: str) -> list[dict[str, Any]]:
        return self.all(
            """
            SELECT c.*, t.name AS table_name, t.schema_name AS schema_name, t.pk AS table_pk, t.row_count AS table_rows
            FROM catalog_column c JOIN catalog_table t ON t.id = c.table_id
            WHERE t.datasource_id = ?
            ORDER BY t.schema_name, t.name, c.ordinal
            """,
            (datasource_id,),
        )

    def column(self, column_id: str) -> dict[str, Any] | None:
        return self.one(
            """
            SELECT c.*, t.name AS table_name, t.schema_name AS schema_name, t.datasource_id
            FROM catalog_column c JOIN catalog_table t ON t.id = c.table_id
            WHERE c.id = ?
            """,
            (column_id,),
        )

    # ------------------------------------------------------------ relationships
    def relationships(
        self, datasource_id: str, statuses: tuple[str, ...] = ("accepted",)
    ) -> list[dict[str, Any]]:
        marks = ", ".join("?" for _ in statuses)
        rows = self.all(
            f"""
            SELECT r.*,
                   sc.name AS source_column, st.id AS source_table_id,
                   st.name AS source_table, st.schema_name AS source_schema,
                   sc.is_unique AS source_is_unique, sc.data_type AS source_type,
                   tc.name AS target_column, tt.id AS target_table_id,
                   tt.name AS target_table, tt.schema_name AS target_schema,
                   tc.is_unique AS target_is_unique, tc.data_type AS target_type
            FROM relationship r
            JOIN catalog_column sc ON sc.id = r.source_column_id
            JOIN catalog_table st ON st.id = sc.table_id
            JOIN catalog_column tc ON tc.id = r.target_column_id
            JOIN catalog_table tt ON tt.id = tc.table_id
            WHERE r.datasource_id = ? AND r.status IN ({marks})
            ORDER BY st.schema_name, st.name, sc.ordinal
            """,
            (datasource_id, *statuses),
        )
        if not rows:
            return rows
        # The declared keys each pair belongs to, in the key's own column order.
        memberships: dict[str, list[dict[str, Any]]] = {}
        for m in self.all(
            "SELECT rc.relationship_id, rc.constraint_name, rc.position "
            "FROM relationship_constraint rc JOIN relationship r ON r.id = rc.relationship_id "
            "WHERE r.datasource_id = ? ORDER BY rc.constraint_name, rc.position",
            (datasource_id,),
        ):
            memberships.setdefault(m["relationship_id"], []).append(
                {"name": m["constraint_name"], "position": m["position"]}
            )
        for row in rows:
            row["constraints"] = memberships.get(row["id"], [])
        return rows

    # -------------------------------------------------------------------- terms
    def terms(self, datasource_id: str) -> list[dict[str, Any]]:
        return self.all(
            """
            SELECT tm.*, t.name AS table_name, t.schema_name AS schema_name
            FROM term tm LEFT JOIN catalog_table t ON t.id = tm.primary_table_id
            WHERE tm.datasource_id = ? ORDER BY tm.name
            """,
            (datasource_id,),
        )

    def term(self, term_id: str) -> dict[str, Any] | None:
        return self.one(
            """
            SELECT tm.*, t.name AS table_name, t.schema_name AS schema_name
            FROM term tm LEFT JOIN catalog_table t ON t.id = tm.primary_table_id
            WHERE tm.id = ?
            """,
            (term_id,),
        )

    def term_attributes(self, term_id: str) -> list[dict[str, Any]]:
        return self.all(
            """
            SELECT a.*, c.name AS column_name, c.data_type, c.sample_values, c.is_unique,
                   c.format, c.null_fraction, c.min_value, c.max_value, c.value_set_complete, c.list_separator, c.pii,
                   c.holds_no_value, t.id AS table_id, t.name AS table_name, t.schema_name AS schema_name
            FROM column_attribute a
            JOIN catalog_column c ON c.id = a.column_id
            JOIN catalog_table t ON t.id = c.table_id
            WHERE a.term_id = ? ORDER BY c.ordinal
            """,
            (term_id,),
        )

    def attributes_for_datasource(self, datasource_id: str) -> list[dict[str, Any]]:
        return self.all(
            """
            SELECT a.*, tm.name AS term_name, tm.status AS term_status,
                   c.name AS column_name, c.data_type, c.table_id, c.sample_values,
                   c.format, c.value_set_complete, c.is_unique, c.list_separator, c.pii,
                   c.value_index_complete, t.profiled_at AS table_profiled_at,
                   t.name AS table_name, t.schema_name AS schema_name
            FROM column_attribute a
            JOIN term tm ON tm.id = a.term_id
            JOIN catalog_column c ON c.id = a.column_id
            JOIN catalog_table t ON t.id = c.table_id
            WHERE tm.datasource_id = ?
            """,
            (datasource_id,),
        )

    def sql_attributes(self, term_id: str) -> list[dict[str, Any]]:
        return self.all("SELECT * FROM sql_attribute WHERE term_id = ? ORDER BY name", (term_id,))

    def sql_attributes_for_datasource(self, datasource_id: str) -> list[dict[str, Any]]:
        return self.all(
            """
            SELECT s.*, tm.name AS term_name, tm.primary_table_id
            FROM sql_attribute s JOIN term tm ON tm.id = s.term_id
            WHERE tm.datasource_id = ? ORDER BY tm.name, s.name
            """,
            (datasource_id,),
        )

    def glossary(self, datasource_id: str | None) -> list[dict[str, Any]]:
        return self.all(
            "SELECT * FROM glossary WHERE datasource_id IS NULL OR datasource_id = ? ORDER BY name",
            (datasource_id,),
        )

    def examples(self, datasource_id: str) -> list[dict[str, Any]]:
        return self.all(
            "SELECT * FROM example_query WHERE datasource_id = ? ORDER BY created_at DESC",
            (datasource_id,),
        )
