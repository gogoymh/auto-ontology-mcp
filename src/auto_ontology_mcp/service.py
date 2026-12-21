"""Ontology operations behind the MCP tools.

Kept separate from the MCP layer so they can be tested and used from the CLI.
"""

from __future__ import annotations

import difflib
import json
import logging
import sqlite3
import threading
import time
import urllib.parse
from collections import OrderedDict, defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any, Callable

import yaml
from sqlglot import exp

from . import __version__, answers, cross_source, files, guidance, impact, partitions, structure
from .catalog import PiiPatterns, Scanner, TableFilter
from .config import Settings, split_patterns
from .datasources import (
    Connections,
    builtin_columns,
    builtin_sources,
    builtin_tables,
    WITHHELD_ERROR,
    error_kind,
    mask_url,
    normalize_url,
    short_error,
    sqlglot_dialect,
)
from .errors import KnowledgeError, OntologyError  # noqa: F401 (re-exported)
from .graph import JoinGraph, key_holder, shared_parents
from .inference import detect_table_families, join_pair, names_own_table
from .knowledge import KNOWLEDGE_DS, ONTOLOGY_KEYS, RETIRED_STATUSES, SOURCES_TABLE, Knowledge, is_builtin, ontology_meta
from .naming import clean_label, compact, find_term, id_base, to_label
from .profiling import is_numeric_type
from .search import KINDS as SEARCH_DOC_KINDS, NAME_SUFFIX, Doc, build_docs, doc_text, name_text, search
from .semantic import LEARN_FLOOR_RATIO, VectorIndex, content_hash
from .sqlcheck import (
    MaskedSql,
    SqlGuardError,
    _coarse_type,
    analyze,
    extract_expressions,
    first_statement,
    guard_readonly,
    guard_sources,
    mask_pii_code,
    mask_pii_literals,
    pii_outputs,
    pii_reads,
    pii_select_indices,
    mask_pii_markdown,
    mask_text,
    normalize_sql,
)
from .staging import Staging
from .store import Store, new_id, now
from .validation import Validator, limited, qtable

logger = logging.getLogger(__name__)

_CROSS_SOURCE_SQL = (
    "A query can join tables of several datasources by qualifying each table with the datasource name, "
    "for example FROM demo.states JOIN targets.targets. The combined query runs in SQLite."
)

# A search that finds nothing by its own words is remembered this long (seconds) so the next
# search, usually the model's translation, can offer to save it as a synonym.
LEARN_WINDOW_S = 600
LEARN_MEMORY = 5
LEARN_CANDIDATES = 3

TERM_STATUSES = ("draft", "certified", "deprecated")
SQL_ATTR_KINDS = ("measure", "filter", "dimension", "join", "query")
SAMPLES_SHOWN = 3  # sample values per column in Term and table views (complete value sets are shown in full)
SAMPLE_CHARS = 40
KNOWN_ENTITIES_LIMIT = 5000  # rows export_ontology(known_entities=true) lists before it notes the cut
# A column profiling proved NULL in every row (Auto Ontology #966). A snapshot of scan time, not a
# ban: a later load may fill it, so the model is told to prefer another column, not to avoid it.
EMPTY_COLUMN_NOTE = "no values when scanned; prefer another column unless the question needs this one"
# Missing driver module → the package extra that installs it.
_DRIVER_EXTRAS = {
    "psycopg": "postgres", "psycopg2": "postgres", "pymysql": "mysql", "duckdb_engine": "duckdb", "duckdb": "duckdb",
    "oracledb": "oracle", "cx_Oracle": "oracle",
}
_MEASURE_WORDS = {"amount", "price", "cost", "total", "revenue", "sales", "qty", "quantity", "profit", "margin", "value", "spend", "fee", "tax", "balance", "salary", "income", "discount"}


def _label(schema: str | None, name: str) -> str:
    return f"{schema}.{name}" if schema else name


def _shared_parent_note(shared: dict[str, Any]) -> str:
    parent, children = shared["parent"], shared["children"]
    listed = " and ".join(children) if len(children) == 2 else ", ".join(children)
    return (
        f"{listed} meet only at {parent}: each of them is joined one-to-many from {parent}, so the path pairs "
        f"every row of one with every row of the other for the same {parent} row. Use it for pairs or for a grouping "
        f"by one side; to count or sum them side by side, aggregate each in its own subquery or CTE and join the "
        f"results on {parent}. It does not say which row of one became or belongs to which row of the other."
    )


def _in_http_request() -> bool:
    """Whether an HTTP client made this call, also when something other than ``serve`` started the transport."""
    from fastmcp.server.dependencies import get_http_request

    try:
        return get_http_request() is not None
    except RuntimeError:
        return False


def _tags_by_name(ds: dict[str, Any]) -> bool:
    """Whether column names alone tag PII. Not in the knowledge store: its values were saved to be
    found again, and search and fetch return them anyway. Patterns still tag its columns."""
    return ds["name"] != KNOWLEDGE_DS


# The prepared documents cost about 0.9 KB per field (measured at 20,000 documents). A cache entry
# is kept below this size, so a large catalog is rebuilt per call rather than held in memory.
DOCS_CACHE_MAX_FIELDS = 20_000


# Remote probes a value lookup may send in one question. The small numbers apply only when the
# local index can answer for the catalog as it stands; otherwise the budget is what this path had
# before the index existed, so a stale catalog or a store scanned by an earlier version never
# answers worse than it used to.
VALUE_PROBE_BUDGET = 8
SEARCH_VALUE_BUDGET = 6
REMOTE_ONLY_BUDGET = 60
SEARCH_REMOTE_ONLY_BUDGET = 40


class OntologyService:
    def __init__(self, settings: Settings) -> None:
        from .security import AccessPolicy, CredentialStore, resolve_url

        self.settings = settings
        self.session_id = new_id("sess")
        self.principal: str | None = getattr(settings, "user", None)
        self.serves_http = False
        """Set once the HTTP transport starts: files then come only from the folders the operator listed."""
        self.store = Store(settings.store_path)
        self.credentials = CredentialStore(
            backend=getattr(settings, "credential_backend", "file"),
            file_path=settings.store_path.parent / ".credentials.json",
        )
        self._access_policy = (
            AccessPolicy.from_file(settings.access_policy_path)
            if getattr(settings, "access_policy_path", None)
            else None
        )
        self.connections = Connections(
            settings.query_timeout_s,
            oracle_client_lib=settings.oracle_client_lib,
            url_resolver=lambda u: resolve_url(u, self.credentials),
            copies=files.FileCopies(settings.home / "files"),
        )
        self.scanner = Scanner(
            self.store, self.connections, settings.profile_sample_rows,
            settings.scan_workers, settings.value_index_max,
        )
        vec_path = settings.store_path.with_name(f"{settings.store_path.stem}.vectors.sqlite")
        self.vectors = VectorIndex(
            vec_path,
            enabled=settings.semantic_search,
            model_name=settings.embedding_model,
            cache_dir=settings.embedding_cache_dir,
            min_similarity=settings.min_similarity,
        )
        self._synced_ontology_digest: dict[str, tuple[str, str]] = {}
        # (datasource id, phrase, monotonic time) of recent searches that matched nothing by their words.
        self._missed: list[tuple[str, str, float]] = []
        # The per-revision cached document list last synced per datasource: the same list object
        # means the same documents, so the vector sync skips hashing every document again.
        self._synced_docs: dict[str, tuple[Any, list[Any]]] = {}
        # Per datasource: (vector sync cache key, noise level per document) for check_answerable.
        self._noise: dict[str, tuple[tuple[str, str], dict[tuple[str, str], float]]] = {}
        self.knowledge = Knowledge(self)
        self.staging = Staging(self)
        # Documents are rebuilt per search today; one entry per datasource, keyed on the store's
        # revision, removes the rebuild without ever serving a stale set.
        self._docs_cache: dict[str, tuple[int, list[Any]]] = {}
        # validate_sql's catalog rows per datasource, keyed on the same revision.
        self._validator_cache: dict[str, tuple[int, tuple[list[dict[str, Any]], ...]]] = {}
        # The last RECENT_RESULTS run_sql results as the client saw them (PII masked), so check_answer
        # can hold an answer against its query_id without running the query again.
        self._recent: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._recent_lock = threading.Lock()
        self._apply_pii_tags()

    def _apply_pii_tags(self) -> None:
        """Tag PII columns already in the catalog, so patterns and name rules hold without a re-scan."""
        for ds in self.store.datasources():
            try:
                self.scanner.tag_pii(ds, self._pii_patterns(ds), auto=_tags_by_name(ds))
            except Exception:  # noqa: BLE001
                logger.warning("Could not apply PII tags to %s", ds["name"], exc_info=True)
        self._mask_stored_queries()
        self.store.scrub()

    def _catalogs(self) -> list[tuple[list[dict[str, Any]], str | None]]:
        """(columns, dialect) of every datasource with a PII column, for text that names none."""
        catalogs = ((self._query_columns(ds), self.dialect(ds)) for ds in self.store.datasources())
        return [(columns, dialect) for columns, dialect in catalogs if any(c.get("pii") for c in columns)]

    def mask_prose(self, *texts: str | None) -> tuple[list[str | None], list[str]]:
        """*texts* without the PII values their code compares, and those columns.

        A value found in the code of one text is masked wherever it repeats in any of them.
        """
        catalogs = self._catalogs()
        found = [mask_pii_markdown(t, catalogs) if t and catalogs else None for t in texts]
        values = [v for f in found if f for v in f.values]
        masked = [mask_text(f.sql if f else t, values) for t, f in zip(texts, found)]
        return masked, sorted({c for f in found if f for c in f.columns})

    def _mask_attribute(
        self, ds: dict[str, Any], term: dict[str, Any], expression: str, columns: list[dict[str, Any]]
    ) -> MaskedSql:
        tbl = self.store.table(term["primary_table_id"]) if term.get("primary_table_id") else None
        table = (tbl.get("schema_name") or None, tbl["name"]) if tbl else None
        return mask_pii_code(expression, columns, self.dialect(ds), table)

    def _measure_pii(self, ds: dict[str, Any], term: dict[str, Any], expression: str, columns: list[dict[str, Any]]) -> list[str]:
        """The PII columns whose values the measure *expression* can return."""
        if not any(c.get("pii") for c in columns):
            return []
        tbl = self.store.table(term["primary_table_id"]) if term.get("primary_table_id") else None
        if tbl is None:
            return []
        return pii_outputs(expression, columns, self.dialect(ds), (tbl.get("schema_name") or None, tbl["name"]))

    def _mask_stored_attributes(self, ds: dict[str, Any]) -> int:
        """Mask the SQL attributes of *ds* and their changelog entries, and drop the measured values
        that are PII; how many attributes had a literal masked."""
        columns, dialect = self._query_columns(ds), self.dialect(ds)
        terms = {t["name"]: t for t in self.store.terms(ds["id"])}
        by_id = {t["id"]: t for t in terms.values()}
        attributes = []
        masked = dropped = 0
        for s in self.store.sql_attributes_for_datasource(ds["id"]):
            term = by_id[s["term_id"]]
            found = self._mask_attribute(ds, term, s["expression"], columns)
            validation = dict(s.get("validation") or {})
            values: dict[str, Any] = {}
            if found.values:
                masked += 1
                if validation.get("probe"):
                    validation["probe"] = mask_pii_literals(validation["probe"], columns, dialect).sql
                values = {"expression": found.sql, "description": mask_text(s.get("description"), found.values), "validation": validation}
            if "value_over_whole_table" in validation:
                withheld = self._measure_pii(ds, term, s["expression"], columns)
                if withheld:
                    dropped += 1
                    del validation["value_over_whole_table"]
                    validation["pii_withheld"] = withheld
                    values["validation"] = validation
            if values:
                attributes.append((s["id"], values))
        entries = []
        for row in self.store.all("SELECT seq, detail FROM changelog WHERE entity_type = 'sql_attribute' AND action = 'upsert'"):
            detail = row["detail"] or {}
            term = terms.get(detail.get("term"))
            if term is None:
                continue
            found = self._mask_attribute(ds, term, detail.get("expression") or "", columns)
            if found.values:
                entries.append((found.sql, row["seq"]))
        if attributes or entries:
            with self.store.tx() as con:
                for sid, values in attributes:
                    self.store.update("sql_attribute", sid, values, con)
                con.executemany("UPDATE changelog SET detail = json_set(detail, '$.expression', ?) WHERE seq = ?", entries)
                self.store.mark_scrub(con)
        if dropped:
            logger.info("Dropped the stored PII values of %d measures of %s", dropped, ds["name"])
        return masked

    def _mask_stored_terms(self) -> int:
        """Mask the definitions and bodies of all Terms; how many Terms changed."""
        changed = []
        for t in self.store.all("SELECT id, description, body FROM term"):
            (description, body), columns = self.mask_prose(t["description"], t["body"])
            if columns:
                changed.append((t["id"], {"description": description, "body": body}))
        if changed:
            with self.store.tx() as con:
                for tid, values in changed:
                    self.store.update("term", tid, values, con)
                self.store.mark_scrub(con)
        return len(changed)

    def _mask_stored_queries(self) -> None:
        """Mask PII literals in the SQL and prose stored before their columns were tagged, and
        withhold the stored database errors of the queries, value probes and profiles that read their tables.

        Runs only while the store's mark says a column was tagged since the last pass.
        """
        mark = self.store.scalar("SELECT value FROM meta WHERE key = 'mask_pending'")
        if not mark:
            return
        logged = examples = attributes = terms = errors = 0
        failed = False
        for ds in self.store.datasources():
            try:
                columns, dialect = self._query_columns(ds), self.dialect(ds)
                tables = self._query_tables(ds)
                log_rows = self.store.all("SELECT id, sql, question, error FROM query_log WHERE datasource_id = ?", (ds["id"],))
                example_rows = self.store.examples(ds["id"])
                with self.store.tx() as con:
                    changed = 0
                    for table, rows, extra in (("query_log", log_rows, "error"), ("example_query", example_rows, "note")):
                        for row in rows:
                            masked = mask_pii_literals(row["sql"], columns, dialect)
                            rewritten = bool(masked.values) or masked.sql != row["sql"]
                            values = {}
                            if rewritten:
                                values = {"sql": masked.sql}
                                values.update({k: mask_text(row[k], masked.values) for k in ("question", extra)})
                            # The message is all that is left of an old error, so its kind is unknown: all of it goes.
                            error = row.get("error")
                            if error and not WITHHELD_ERROR.fullmatch(error) and pii_reads(row["sql"], tables, columns, dialect):
                                values["error"] = "[pii]"
                                errors += 1
                            if not values:
                                continue
                            self.store.update(table, row["id"], values, con)
                            changed += 1
                            if not rewritten:
                                continue
                            if table == "query_log":
                                logged += 1
                                continue
                            examples += 1
                            if values["question"] != row["question"]:
                                con.execute(
                                    "UPDATE changelog SET detail = json_set(detail, '$.question', ?) "
                                    "WHERE entity_type = 'example_query' AND entity_id = ?",
                                    (values["question"], row["id"]),
                                )
                    if changed:
                        self.store.mark_scrub(con)
                attributes += self._mask_stored_attributes(ds)
            except Exception:  # noqa: BLE001
                failed = True
                logger.warning("Could not mask PII values in the stored queries of %s, will retry", ds["name"], exc_info=True)
        try:
            self.scanner.withhold_errors()
        except Exception:  # noqa: BLE001
            failed = True
            logger.warning("Could not withhold the stored value probe and profiling errors, will retry", exc_info=True)
        try:
            terms = self._mask_stored_terms()
            # The knowledge store mirrors Term bodies into its own file.
            self.knowledge.index.sync(force=True)
            self.knowledge.index.scrub()
        except Exception:  # noqa: BLE001
            failed = True
            logger.warning("Could not mask PII values in the stored Term bodies, will retry", exc_info=True)
        if not failed:
            with self.store.tx() as con:
                # Only the mark read above: a column another process tagged meanwhile stays pending.
                con.execute("UPDATE meta SET value = 0 WHERE key = 'mask_pending' AND value = ?", (mark,))
        if logged or examples:
            logger.info("Masked PII values in %d logged and %d example queries", logged, examples)
        if errors:
            logger.info("Withheld the stored database errors of %d queries", errors)
        if attributes or terms:
            logger.info("Masked PII values in %d SQL attributes and %d Terms", attributes, terms)

    def _pii_patterns(self, ds: dict[str, Any], extra: list[str] | None = None) -> PiiPatterns:
        """PII patterns for *ds*: the environment's, the datasource's saved ones, then *extra*."""
        return PiiPatterns.parse([*self.settings.pii_columns, *(ds.get("pii_columns") or []), *(extra or [])])

    def semantic_status(self) -> dict[str, Any]:
        return self.vectors.status()

    # =============================================================== resolution
    def ds(self, name: str | None = None) -> dict[str, Any]:
        all_ds = self.store.datasources()
        if name:
            hit = self.store.datasource_by_name(name)
            if hit:
                return hit
            raise OntologyError(
                f"No datasource named {name!r}. Available: {', '.join(d['name'] for d in all_ds) or 'none'}."
            )
        if len(all_ds) == 1:
            return all_ds[0]
        if not all_ds:
            raise OntologyError(
                "No datasource is registered yet. Call add_datasource(name, url), or run "
                "`auto-ontology-mcp demo` in a terminal to load the sample retail database."
            )
        raise OntologyError(
            f"Several datasources exist ({', '.join(d['name'] for d in all_ds)}); pass datasource=<name>."
        )

    def dialect(self, ds: dict[str, Any]) -> str | None:
        return sqlglot_dialect(ds.get("dialect"))

    def table_ref(self, ds: dict[str, Any], ref: str) -> dict[str, Any]:
        ref = (ref or "").strip().strip('"`[]')
        tables = self.store.tables(ds["id"])
        if "." in ref:
            schema, name = ref.rsplit(".", 1)
            hits = [t for t in tables if t["name"].casefold() == name.casefold() and (t["schema_name"] or "").casefold() == schema.casefold()]
        else:
            hits = [t for t in tables if t["name"].casefold() == ref.casefold()]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise OntologyError(f"Table {ref!r} is ambiguous: {', '.join(_label(t['schema_name'], t['name']) for t in hits)}.")
        names = [_label(t["schema_name"], t["name"]) for t in tables]
        close = difflib.get_close_matches(ref, names, n=5, cutoff=0.5)
        raise OntologyError(f"Unknown table {ref!r}." + (f" Did you mean: {', '.join(close)}?" if close else ""))

    def column_ref(self, ds: dict[str, Any], ref: str) -> dict[str, Any]:
        if "." not in (ref or ""):
            raise OntologyError(f"Write columns as table.column (got {ref!r}).")
        table_part, col_name = ref.rsplit(".", 1)
        table = self.table_ref(ds, table_part)
        cols = self.store.columns(table["id"])
        for c in cols:
            if c["name"].casefold() == col_name.strip().strip('"`').casefold():
                return {**c, "table_name": table["name"], "schema_name": table["schema_name"], "table": table}
        close = difflib.get_close_matches(col_name, [c["name"] for c in cols], n=5, cutoff=0.5)
        raise OntologyError(f"Table {table['name']} has no column {col_name!r}." + (f" Did you mean: {', '.join(close)}?" if close else ""))

    def term_ref(self, ds: dict[str, Any], ref: str) -> dict[str, Any]:
        ref = (ref or "").strip()
        found = find_term(self.store.terms(ds["id"]), ref)
        if found is not None:
            return found
        hits = self._search(ds, ref, kinds=["term"], limit=5)
        suggestion = f" Closest Terms: {', '.join(h['name'] for h in hits)}." if hits else ""
        raise OntologyError(f"No Term named {ref!r}.{suggestion}")

    def _qualified(self, ds: dict[str, Any], table: dict[str, Any]) -> str:
        return qtable(table.get("schema_name") or None, table["name"]).sql(dialect=self.dialect(ds))

    def _catalog_tables(self, ds: dict[str, Any]) -> list[tuple[str, str]]:
        tables = [(t["schema_name"] or "", t["name"]) for t in self.store.tables(ds["id"])]
        return tables + builtin_sources(ds.get("dialect"))

    def _run(self, ds: dict[str, Any], sql: str, max_rows: int | None = 1000) -> list[list[Any]]:
        return self.connections.run_readonly(ds, sql, max_rows=max_rows).rows

    # ================================================================ readiness
    def check_readiness(self) -> dict[str, Any]:
        self._check_access(tool="check_readiness")
        out = []
        for ds in self.store.datasources():
            ok, err = self.connections.test(ds)
            tables = self.store.tables(ds["id"])
            terms = self.store.terms(ds["id"])
            gaps = self._modeling_gaps(ds)
            modeled, remaining = gaps["modeled"], gaps["without_terms"]
            changed = [t for t in tables if t["id"] in gaps["new_columns"]]
            rels = self.store.relationships(ds["id"], ("accepted", "proposed"))
            sql_attrs = self.store.sql_attributes_for_datasource(ds["id"])
            if not ok:
                verdict, step = "unreachable", f"Fix the connection ({err}); the catalog can still be read but no SQL can run."
            elif not tables:
                verdict, step = "not_scanned", "Call scan_datasource."
            elif not terms:
                verdict, step = "not_modeled", "Call get_modeling_worklist and save_table_terms for each table."
            elif remaining:
                verdict, step = "partially_modeled", f"{len(remaining)} table(s) still have no Term; continue with get_modeling_worklist."
            elif changed:
                verdict, step = "partially_modeled", (
                    f"{len(changed)} modeled table(s) have columns added since they were modeled; map them with get_modeling_worklist."
                )
            else:
                verdict, step = "ready", "Ask questions: check_answerable → get_query_context → validate_sql → run_sql."
            notes = []
            examples = self.store.examples(ds["id"])
            if verdict == "ready" and ds["name"] != KNOWLEDGE_DS:
                if not sql_attrs and not examples:
                    notes.append(
                        "No SQL attributes or verified example queries yet: every count, total and filter will be "
                        "written from scratch. Before relying on answers, run suggest_sql_attributes and save the "
                        "measures and filters a person agrees with, and save_example_query for confirmed answers."
                    )
                if terms and not any(t["status"] == "certified" for t in terms):
                    notes.append("No Term is certified yet; answers will cite draft Terms until a person certifies them.")
            if ds["name"] == KNOWLEDGE_DS:
                stats = self.knowledge.stats()
                if not stats.get("entities") and not stats.get("concepts"):
                    verdict, step = "empty", "Save what the user shares: define_entity + add_records for facts, save_concept for ideas."
                else:
                    verdict, step = "ready", "Search with datasource='knowledge'; cite sources via _source_id or get_source."
            out.append(
                {
                    "datasource": ds["name"],
                    "dialect": ds.get("dialect"),
                    "url": mask_url(ds["url"]),
                    "description": ds.get("description"),
                    "can_execute_sql": ok,
                    "connection_error": err,
                    "scanned_at": ds.get("scanned_at"),
                    "tables": len(tables),
                    "modeled_tables": len(modeled),
                    "tables_without_terms": [t["name"] for t in remaining][:30],
                    "tables_with_new_columns": [t["name"] for t in changed][:30],
                    "terms": {"total": len(terms), "certified": sum(t["status"] == "certified" for t in terms)},
                    "relationships": {
                        "accepted": sum(r["status"] == "accepted" for r in rels),
                        "proposed": sum(r["status"] == "proposed" for r in rels),
                    },
                    "sql_attributes": len(sql_attrs),
                    "example_queries": len(examples),
                    "verdict": verdict,
                    "next_step": step,
                    **({"notes": notes} if notes else {}),
                    **({"knowledge": self.knowledge.stats()} if ds["name"] == KNOWLEDGE_DS else {}),
                }
            )
        return {
            "server_version": __version__,
            "datasources": out,
            "can_add_datasources": self.settings.allow_datasource_tools,
            "semantic_search": self.semantic_status(),
            "next_step": None if out else (
                "No datasource yet. To keep personal knowledge, start with define_entity or save_concept "
                "(the 'knowledge' store is created on first use). To query a database, call add_datasource(name, url) "
                "or run `auto-ontology-mcp demo` in a terminal."
            ),
        }

    # ============================================================== datasources
    def _file_access(self) -> files.FileAccess:
        """What this caller may read: over HTTP, only the folders the operator listed."""
        return files.FileAccess(roots=tuple(self.settings.file_roots), restricted=self.serves_http or _in_http_request())

    def _convert_files(self, ds_id: str, url: str) -> dict[str, Any]:
        """Read the files behind *url* into the datasource's SQLite copy."""
        source = files.source_path(url)
        assert source is not None and self.connections.copies is not None
        return self.connections.copies.build(ds_id, source, self._file_access(), before_swap=lambda: self.connections.forget(ds_id))

    def datasource_url(self, url: str) -> str:
        """*url* as the store keeps it: a file path becomes a ``file://`` URL."""
        path = files.source_path(url)
        return self._file_access().resolve(path).as_uri() if path is not None else normalize_url(url)

    def add_datasource(
        self, name: str, url: str, description: str | None = None, schemas: list[str] | None = None, scan: bool = True,
        tables: list[str] | None = None, pii_columns: list[str] | None = None,
    ) -> dict[str, Any]:
        self._check_access(datasource=(name or "").strip() or None, tool="add_datasource")
        if not self.settings.allow_datasource_tools:
            raise OntologyError("Adding datasources over MCP is disabled on this server (AUTO_ONTOLOGY_ALLOW_DATASOURCE_TOOLS=0).")
        name = (name or "").strip()

        # The name becomes a directory name under the wiki export, so no path separators.
        if not name or len(name) > 64 or "/" in name or "\\" in name or "\0" in name or name in (".", ".."):
            raise OntologyError("Give the datasource a short name (1-64 characters, no path separators).")
        try:
            url = self.datasource_url(url)
        except OntologyError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise OntologyError(f"Not a valid SQLAlchemy URL: {short_error(exc)}") from exc
        existing = self.store.datasource_by_name(name)
        ds = {
            "id": existing["id"] if existing else new_id("ds"),
            "name": name,
            "url": url,
            "description": description,
            "schemas": schemas or None,
            # Re-adding a datasource (say, a new password) keeps its saved filter; ['*'] clears it.
            "table_filter": split_patterns(tables) or (existing or {}).get("table_filter") or None,
            # PII patterns only accumulate: a re-add without them must not lift a tag.
            "pii_columns": _merged_patterns((existing or {}).get("pii_columns"), pii_columns),
            "created_at": existing["created_at"] if existing else now(),
        }
        converted = self._convert_files(ds["id"], url) if files.is_file_url(url) else None
        self.connections.forget(ds["id"])
        try:
            engine = self.connections.engine(ds)
            ds["dialect"] = engine.dialect.name
        except ModuleNotFoundError as exc:
            extra = _DRIVER_EXTRAS.get((exc.name or "").split(".")[0], "postgres")
            raise OntologyError(
                f"The database driver is not installed ({exc.name}). Install the matching extra, e.g. "
                f"`uvx --from 'auto-ontology-mcp[{extra}]' …` or `pip install 'auto-ontology-mcp[{extra}]'`."
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise OntologyError(f"Could not open the datasource: {short_error(exc)}") from exc
        ok, err = self.connections.test(ds)
        if not ok:
            self.connections.forget(ds["id"])
            raise OntologyError(f"Connection test failed: {err}")
        if existing:
            self.store.update("datasource", ds["id"], {k: v for k, v in ds.items() if k != "id"})
        else:
            self.store.insert("datasource", ds)
        self.store.log("datasource", ds["id"], "upsert", {"name": name, "url": mask_url(url)})
        result: dict[str, Any] = {"datasource": name, "dialect": ds["dialect"], "url": mask_url(url), "connected": True}
        if converted:
            result["files"] = converted
        else:
            self.connections.copies.remove(ds["id"])  # of an earlier file source under this name
        if scan:
            result["scan"] = self._scan(self._authorize_ds("scan_datasource", name))
        else:
            result["next_step"] = "Call scan_datasource to read the schema."
        return result

    def _table_filter(self, ds: dict[str, Any], tables: list[str] | None) -> tuple[TableFilter | None, str | None]:
        """The scan's table filter and where it came from: the call, the datasource or the environment."""
        if ds["name"] == KNOWLEDGE_DS:
            return None, None
        for source, patterns in (("argument", tables), ("datasource", ds.get("table_filter")), ("env", self.settings.scan_tables)):
            if split_patterns(patterns):  # blank input counts as not given
                return TableFilter.parse(patterns), source
        return None, None

    def scan_datasource(
        self, datasource: str | None = None, schemas: list[str] | None = None, profile: bool = True,
        tables: list[str] | None = None, pii_columns: list[str] | None = None,
    ) -> dict[str, Any]:
        ds = self._authorize_ds("scan_datasource", datasource)
        if split_patterns(pii_columns):
            merged = _merged_patterns(ds.get("pii_columns"), pii_columns)
            self.store.update("datasource", ds["id"], {"pii_columns": merged})
            self.store.log("datasource", ds["id"], "pii_columns", {"patterns": merged})
            ds = {**ds, "pii_columns": merged}
        converted = self._convert_files(ds["id"], ds["url"]) if files.is_file_url(ds["url"]) else None
        summary = self._scan(ds, schemas, profile, tables)
        return {**summary, "files": converted} if converted else summary

    def _scan(self, ds: dict[str, Any], schemas: list[str] | None = None, profile: bool = True, tables: list[str] | None = None) -> dict[str, Any]:
        table_filter, filter_source = self._table_filter(ds, tables)

        def record_schema_change(diff: dict[str, Any], con: sqlite3.Connection) -> str:
            return impact.record_schema_change(self, ds, diff, con)

        summary = self.scanner.scan(
            ds, schemas=schemas, profile=profile, tables=table_filter, pii=self._pii_patterns(ds), auto_pii=_tags_by_name(ds),
            on_schema_change=record_schema_change if ds.get("scanned_at") else None,
        )
        self._mask_stored_queries()
        self.store.scrub()
        if table_filter is not None:
            summary["table_filter_source"] = filter_source
        ds = self.ds(ds["name"])
        gaps = self._modeling_gaps(ds)
        names = {t["id"]: _label(t["schema_name"], t["name"]) for t in gaps["tables"]}
        summary["tables_without_terms"] = len(gaps["without_terms"])
        summary["new_columns_on_modeled_tables"] = {names[tid]: [c["name"] for c in cols] for tid, cols in gaps["new_columns"].items()}
        model = "Model tables with get_modeling_worklist" + (
            " (it also returns modeled tables that gained columns)." if gaps["new_columns"] else "."
        )
        summary["next_step"] = (
            f"Review proposed relationships with list_relationships, then {model[0].lower()}{model[1:]}"
            if summary.get("relationships_proposed")
            else model
        )
        return {"datasource": ds["name"], **summary}

    # ================================================================= modeling
    def _modeled_table_ids(self, ds: dict[str, Any]) -> set[str]:
        ids = {t["primary_table_id"] for t in self.store.terms(ds["id"]) if t.get("primary_table_id")}
        ids |= {a["table_id"] for a in self.store.attributes_for_datasource(ds["id"])}
        return ids

    def _fk_columns(self, ds: dict[str, Any], statuses: tuple[str, ...] = ("accepted",)) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in self.store.relationships(ds["id"], statuses):
            out[r["source_table_id"]].append(r)
        return out

    def _candidate_columns(self, ds: dict[str, Any], table: dict[str, Any], fks: dict[str, list[dict[str, Any]]] | None = None) -> list[dict[str, Any]]:
        fks = fks if fks is not None else self._fk_columns(ds)
        fk_names = {r["source_column"] for r in fks.get(table["id"], [])}
        return [c for c in self.store.columns(table["id"]) if c["name"] not in fk_names]

    def _modeling_gaps(self, ds: dict[str, Any]) -> dict[str, Any]:
        """Tables with no Term yet, and modeled tables with columns no Term maps (added since they were
        modeled: save_table_terms maps every candidate column, so an unmapped one is new)."""
        tables = self.store.tables(ds["id"])
        modeled = self._modeled_table_ids(ds)
        fks = self._fk_columns(ds)
        knowledge = self.knowledge.is_knowledge(ds)  # entities map their own columns through define_entity
        mapped = {a["column_id"] for a in self.store.attributes_for_datasource(ds["id"])}
        without_terms, new_columns = [], {}
        for t in tables:
            cand = self._candidate_columns(ds, t, fks)
            if not cand:
                continue
            if t["id"] not in modeled:
                without_terms.append(t)
            elif not knowledge:
                unmapped = [c for c in cand if c["id"] not in mapped]
                if unmapped:
                    new_columns[t["id"]] = unmapped
        return {"tables": tables, "modeled": modeled, "fks": fks, "without_terms": without_terms, "new_columns": new_columns}

    @staticmethod
    def _column_view(c: dict[str, Any]) -> dict[str, Any]:
        """One column as the model sees it. Only what helps write SQL: a complete value set in full,
        a few short samples otherwise, and flags only when they are set."""
        out: dict[str, Any] = {"column": c["name"], "type": c.get("data_type")}
        if c.get("description"):
            out["description"] = c["description"]
        if c.get("pii"):
            # A view column says which tagged columns its values come from.
            origin = f", inherited from {', '.join(c['pii_from'])}" if c.get("pii_from") else ""
            out["pii"] = f"Tagged PII{origin}: the server withholds its values."
            return out
        samples = c.get("sample_values")
        if samples:
            if c.get("value_set_complete"):
                out["all_values"] = samples
            else:
                out["sample_values"] = [
                    v[:SAMPLE_CHARS] + "…" if isinstance(v, str) and len(v) > SAMPLE_CHARS else v for v in samples[:SAMPLES_SHOWN]
                ]
        if c.get("list_separator"):
            out["holds_lists"] = (
                f"Values are '{c['list_separator']}'-separated lists; match one item, not the whole value."
            )
        if c.get("is_unique"):
            out["unique_in_sample"] = True
        null_fraction = round(c.get("null_fraction") or 0, 2)
        if c.get("holds_no_value"):
            out["no_values"] = EMPTY_COLUMN_NOTE
        elif null_fraction:
            out["null_fraction"] = null_fraction
        if c.get("format"):
            out["format"] = c["format"]
        if c.get("min_value") is not None and c.get("max_value") is not None and not c.get("value_set_complete"):
            out["range_in_sample"] = [c["min_value"], c["max_value"]]
        return out

    def get_modeling_worklist(self, datasource: str | None = None, limit: int = 3, tables: list[str] | None = None) -> dict[str, Any]:
        ds = self._authorize_ds("get_modeling_worklist", datasource)
        gaps = self._modeling_gaps(ds)
        all_tables, fks, modeled, new_columns = gaps["tables"], gaps["fks"], gaps["modeled"], gaps["new_columns"]
        if not all_tables:
            raise OntologyError("The datasource has not been scanned yet. Call scan_datasource first.")
        terms = self.store.terms(ds["id"])
        term_by_table = defaultdict(list)
        for t in terms:
            if t.get("primary_table_id"):
                term_by_table[t["primary_table_id"]].append(t["name"])

        if tables:
            todo = [self.table_ref(ds, ref) for ref in tables]
        else:
            pending = [*gaps["without_terms"], *(t for t in all_tables if t["id"] in new_columns)]
            pending.sort(key=lambda t: (t["id"] in new_columns, len(fks.get(t["id"], [])), t["schema_name"], t["name"]))
            todo = pending[: max(1, min(limit, 10))]
        incoming = defaultdict(list)
        for r in self.store.relationships(ds["id"], ("accepted",)):
            incoming[r["target_table_id"]].append(r)

        bridge_only = [
            t["name"] for t in all_tables if t["id"] not in modeled and not self._candidate_columns(ds, t, fks)
        ]
        mapping: dict[str, list[dict[str, Any]]] = defaultdict(list)
        if any(t["id"] in new_columns for t in todo):
            for a in self.store.attributes_for_datasource(ds["id"]):
                mapping[a["term_id"]].append(a)
        items = []
        for t in todo:
            cand = self._candidate_columns(ds, t, fks)
            item: dict[str, Any] = {}
            if t["id"] in new_columns:
                item["new_columns"] = [c["name"] for c in new_columns[t["id"]]]
                item["current_terms"] = [
                    {
                        "name": term["name"],
                        "description": term.get("description"),
                        "synonyms": term.get("synonyms") or [],
                        "columns": [
                            {"column": a["column_name"], "display_name": a["display_name"], **({"description": a["description"]} if a.get("description") else {})}
                            for a in mapping[term["id"]] if a["table_id"] == t["id"]
                        ],
                    }
                    for term in terms if term.get("primary_table_id") == t["id"]
                ]
            items.append(
                {
                    **item,
                    "table": _label(t["schema_name"], t["name"]),
                    "table_type": t.get("table_type"),
                    "row_count": t.get("row_count"),
                    "description": t.get("description"),
                    "primary_key": t.get("pk") or [],
                    "primary_key_inferred": bool(t.get("pk_inferred")),
                    "junction": t.get("junction_reason"),
                    "candidate_columns": [self._column_view(c) for c in cand],
                    "foreign_keys": [
                        {
                            "column": r["source_column"],
                            "references": f"{_label(r['target_schema'], r['target_table'])}.{r['target_column']}",
                            "role": r.get("role"),
                            "target_terms": term_by_table.get(r["target_table_id"], []),
                        }
                        for r in fks.get(t["id"], [])
                    ],
                    "referenced_by": [
                        f"{_label(r['source_schema'], r['source_table'])}.{r['source_column']}" for r in incoming.get(t["id"], [])
                    ],
                    "existing_terms": term_by_table.get(t["id"], []),
                }
            )
        remaining = len(gaps["without_terms"]) + len(new_columns)
        step = "For each table above call save_table_terms(table, terms=[...]). Then call get_modeling_worklist again."
        if any("new_columns" in i for i in items):
            step += (
                " Tables with new_columns are already modeled: send their current_terms back with each new column"
                " added to the Term it belongs to (a Term left out is removed, a column left out goes to the first Term)."
            )
        return {
            "datasource": ds["name"],
            "instructions": guidance.TERM_RULES,
            "progress": {
                "tables": len(all_tables), "modeled": len(modeled), "remaining": remaining,
                "modeled_with_new_columns": len(new_columns),
            },
            "tables": items,
            "tables_with_only_foreign_keys": bridge_only,
            "next_step": step if items else "Every table with candidate columns has Terms. Review relationships and SQL attributes next.",
        }

    def save_table_terms(
        self,
        table: str,
        terms: list[dict[str, Any]],
        column_descriptions: dict[str, str] | None = None,
        is_junction: bool | None = None,
        datasource: str | None = None,
    ) -> dict[str, Any]:
        ds = self._authorize_ds("save_table_terms", datasource)
        tbl = self.table_ref(ds, table)
        if not terms:
            raise OntologyError("Give at least one Term.")
        columns = {c["name"].casefold(): c for c in self.store.columns(tbl["id"])}
        candidates = {c["name"].casefold() for c in self._candidate_columns(ds, tbl)}
        other_terms = {
            t["name"].casefold(): t for t in self.store.terms(ds["id"]) if t.get("primary_table_id") != tbl["id"]
        }

        assigned: dict[str, str] = {}
        cleaned = []
        problems = []
        for raw in terms:
            name = clean_label(raw.get("name") or "")
            if not name:
                problems.append("A Term has no name.")
                continue
            if len(name) > 80:
                problems.append(f"Term name too long: {name[:40]}…")
            if name.casefold() in other_terms:
                owner = other_terms[name.casefold()]
                problems.append(
                    f"Term {name!r} already exists for table {owner.get('table_name')}. Choose a qualified name "
                    f"(e.g. '{name} ({to_label(tbl['name'])})') or edit that Term with update_term."
                )
            cols = []
            for entry in raw.get("columns") or []:
                key = (entry.get("column") or "").strip().strip('"`').casefold()
                col = columns.get(key)
                if col is None:
                    close = difflib.get_close_matches(key, list(columns), n=3, cutoff=0.5)
                    problems.append(f"Column {entry.get('column')!r} is not in {tbl['name']}." + (f" Did you mean {', '.join(close)}?" if close else ""))
                    continue
                if key in assigned:
                    problems.append(f"Column {col['name']} is assigned to both {assigned[key]!r} and {name!r}; assign it once.")
                    continue
                assigned[key] = name
                cols.append(
                    {
                        "column": col,
                        "display_name": clean_label(entry.get("display_name") or "") or to_label(col["name"]),
                        "description": entry.get("description"),
                    }
                )
            cleaned.append(
                {
                    "name": name,
                    "description": (raw.get("description") or "").strip(),
                    "synonyms": [s.strip() for s in raw.get("synonyms") or [] if s and s.strip()],
                    "columns": cols,
                }
            )
        if len({t["name"].casefold() for t in cleaned}) != len(cleaned):
            problems.append("Two Terms in this call have the same name.")
        if problems:
            raise OntologyError("Nothing was saved. Fix these and call save_table_terms again:\n- " + "\n- ".join(problems))

        auto_assigned = []
        for key in sorted(candidates - set(assigned)):
            col = columns[key]
            cleaned[0]["columns"].append({"column": col, "display_name": to_label(col["name"]), "description": None})
            auto_assigned.append(col["name"])

        existing = {t["name"].casefold(): t for t in self.store.terms(ds["id"]) if t.get("primary_table_id") == tbl["id"]}
        saved, reset_to_draft, kept, removed = [], [], [], []
        with self.store.tx() as con:
            for t in cleaned:
                prev = existing.get(t["name"].casefold())
                if prev:
                    tid = prev["id"]
                    changed = (prev.get("description") or "") != t["description"] or sorted(prev.get("synonyms") or []) != sorted(t["synonyms"])
                    values: dict[str, Any] = {"name": t["name"], "description": t["description"], "synonyms": t["synonyms"], "updated_at": now()}
                    if changed and prev["status"] == "certified":
                        values.update(status="draft", certified_at=None)
                        reset_to_draft.append(t["name"])
                    self.store.update("term", tid, values, con)
                else:
                    tid = new_id("term")
                    self.store.insert(
                        "term",
                        {
                            "id": tid, "datasource_id": ds["id"], "name": t["name"], "description": t["description"],
                            "synonyms": t["synonyms"], "status": "draft", "primary_table_id": tbl["id"],
                            "created_at": now(), "updated_at": now(),
                        },
                        con,
                    )
                t["id"] = tid
                saved.append(t)
            new_names = {t["name"].casefold() for t in cleaned}
            for key, prev in existing.items():
                if key in new_names:
                    continue
                has_sql = con.execute("SELECT COUNT(*) FROM sql_attribute WHERE term_id = ?", (prev["id"],)).fetchone()[0]
                if has_sql:
                    kept.append(prev["name"])
                else:
                    con.execute("DELETE FROM term WHERE id = ?", (prev["id"],))
                    removed.append(prev["name"])
            col_ids = [c["id"] for c in columns.values()]
            marks = ",".join("?" for _ in col_ids)
            term_ids = [t["id"] for t in saved] + [p["id"] for p in existing.values() if p["name"] in kept]
            tmarks = ",".join("?" for _ in term_ids)
            # Remodelling keeps the user's own words saved on a column (update_term column add_synonyms).
            kept_syns = {
                (r["term_id"], r["column_id"]): r["synonyms"]
                for r in con.execute(
                    f"SELECT term_id, column_id, synonyms FROM column_attribute WHERE column_id IN ({marks}) AND term_id IN ({tmarks}) AND synonyms IS NOT NULL",
                    (*col_ids, *term_ids),
                )
            }
            con.execute(f"DELETE FROM column_attribute WHERE column_id IN ({marks}) AND term_id IN ({tmarks})", (*col_ids, *term_ids))
            for t in saved:
                for c in t["columns"]:
                    self.store.insert(
                        "column_attribute",
                        {"id": new_id("attr"), "term_id": t["id"], "column_id": c["column"]["id"], "display_name": c["display_name"], "description": c["description"],
                         "synonyms": kept_syns.get((t["id"], c["column"]["id"]))},
                        con,
                    )
            for col_name, desc in (column_descriptions or {}).items():
                col = columns.get(col_name.strip().casefold())
                if col and desc:
                    self.store.update("catalog_column", col["id"], {"description": desc.strip()}, con)
            if is_junction is not None:
                self.store.update(
                    "catalog_table", tbl["id"],
                    {"is_junction": bool(is_junction), "junction_reason": "host: confirmed junction" if is_junction else "host: not a junction"},
                    con,
                )
            self.store.log("table", tbl["id"], "save_terms", {"terms": [t["name"] for t in saved], "removed": removed}, con)

        progress = self.get_modeling_worklist(ds["name"], limit=1)
        return {
            "table": _label(tbl["schema_name"], tbl["name"]),
            "saved_terms": [
                {"id": t["id"], "name": t["name"], "attributes": [c["display_name"] for c in t["columns"]]} for t in saved
            ],
            "auto_assigned_columns": auto_assigned,
            "certified_terms_reset_to_draft": reset_to_draft,
            "removed_terms": removed,
            "kept_terms_with_sql_attributes": kept,
            "progress": progress["progress"],
            "next_table": progress["tables"][0]["table"] if progress["tables"] else None,
        }

    # ============================================================ relationships
    def _relationship_view(self, r: dict[str, Any]) -> dict[str, Any]:
        ev = r.get("evidence") or {}
        view = {
            "id": r["id"],
            "source": f"{_label(r['source_schema'], r['source_table'])}.{r['source_column']}",
            "target": f"{_label(r['target_schema'], r['target_table'])}.{r['target_column']}",
            "status": r["status"],
            "origin": r["origin"],
            "confidence": r.get("confidence"),
            "role": r.get("role"),
            "is_default": bool(r.get("is_default")),
            "cardinality": r.get("cardinality"),
            "containment": ev.get("containment"),
            "evidence": ev.get("reasons") or [],
            "description": r.get("description"),
        }
        names = [member["name"] for member in r.get("constraints") or []]
        if names:
            view["constraints"] = names
        if ev.get("trimmed"):
            view["trimmed"] = True  # keys match only with surrounding whitespace trimmed
        if ev.get("chance") is not None:
            view["chance"] = ev["chance"]  # best share values that cannot refer to the key reached
        return view

    def list_relationships(self, datasource: str | None = None, status: str = "proposed", table: str | None = None) -> dict[str, Any]:
        ds = self._authorize_ds("list_relationships", datasource)
        statuses = ("accepted", "proposed", "rejected") if status == "all" else (status,)
        if status not in ("all", "accepted", "proposed", "rejected"):
            raise OntologyError("status must be proposed, accepted, rejected or all.")
        rels = self.store.relationships(ds["id"], statuses)
        if table:
            tbl = self.table_ref(ds, table)
            rels = [r for r in rels if tbl["id"] in (r["source_table_id"], r["target_table_id"])]
        groups = defaultdict(list)
        for r in self.store.relationships(ds["id"], ("accepted",)):
            groups[(r["source_table"], r["target_table"])].append(r)
        roles = []
        for (s, t), g in groups.items():
            # One declared key is one join, not alternatives to each other; relationships no key
            # lists are joins of their own. A pair shared by two keys shows in both.
            by_key: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
            for r in g:
                members = r.get("constraints") or []
                if not members:
                    by_key[f"rel:{r['id']}"].append((0, r))
                for member in members:
                    by_key[member["name"]].append((member.get("position") or 0, r))
            if len(by_key) < 2:
                continue
            entries = []
            for rows in by_key.values():
                rows.sort(key=lambda item: item[0])
                columns = ", ".join(r["source_column"] for _, r in rows)
                first = key_holder(rows)
                role = first.get("role") or "default"
                default = ", DEFAULT" if first.get("is_default") else ""
                entries.append(f"{columns} (role: {role}{default}) [{first['id']}]")
            roles.append({"from": s, "to": t, "relationships": entries})
        return {
            "datasource": ds["name"],
            "instructions": guidance.RELATIONSHIP_RULES,
            "relationships": [self._relationship_view(r) for r in rels],
            "multi_role_joins": roles,
            "unlinked_id_columns": self._unlinked_columns(ds),
            "joins_seen_in_queries": self._observed_joins(ds),
        }

    def _observed_joins(self, ds: dict[str, Any]) -> list[dict[str, Any]]:
        """Join predicates used by successful queries that are not relationships yet."""
        sqls = [r["sql"] for r in self.store.all(
            "SELECT sql FROM query_log WHERE datasource_id = ? AND status = 'ok' ORDER BY executed_at DESC LIMIT 300", (ds["id"],)
        )] + [e["sql"] for e in self.store.examples(ds["id"])]
        if not sqls:
            return []
        cols = self.store.columns_for_datasource(ds["id"])
        index = {((c.get("schema_name") or "").casefold(), c["table_name"].casefold(), c["name"].casefold()): c for c in cols}
        known = {
            frozenset({r["source_column_id"], r["target_column_id"]})
            for r in self.store.relationships(ds["id"], ("accepted", "proposed", "rejected"))
        }
        seen: dict[frozenset, dict[str, Any]] = {}
        for sql in sqls:
            try:
                analysis = analyze(sql, cols, self.dialect(ds))
            except Exception:  # noqa: BLE001
                continue
            for a, b, _ in analysis.joins:
                ca = index.get((a.schema.casefold(), a.table.casefold(), a.column.casefold()))
                cb = index.get((b.schema.casefold(), b.table.casefold(), b.column.casefold()))
                if not ca or not cb:
                    continue
                key = frozenset({ca["id"], cb["id"]})
                if key in known:
                    continue
                entry = seen.setdefault(key, {"join": f"{a.table}.{a.column} = {b.table}.{b.column}", "uses": 0})
                entry["uses"] += 1
        return sorted(seen.values(), key=lambda e: -e["uses"])[:20]

    def _unlinked_columns(self, ds: dict[str, Any]) -> list[dict[str, Any]]:
        rels = self.store.relationships(ds["id"], ("accepted", "proposed", "rejected"))
        linked = {r["source_column_id"] for r in rels} | {r["target_column_id"] for r in rels if r["status"] != "rejected"}
        tables = {t["id"]: t for t in self.store.tables(ds["id"])}
        pk_cols = []
        for t in tables.values():
            if len(t.get("pk") or []) == 1:
                for c in self.store.columns(t["id"]):
                    if c["name"] == t["pk"][0]:
                        pk_cols.append((t, c))
        out = []
        for t in tables.values():
            pk = set(t.get("pk") or [])
            for c in self.store.columns(t["id"]):
                if c["id"] in linked or c["name"] in pk or id_base(c["name"]) is None or names_own_table(c["name"], t["name"]):
                    continue
                compatible = []
                lo, hi = _num(c.get("min_value")), _num(c.get("max_value"))
                for pt, pc in pk_cols:
                    if pt["id"] == t["id"] and not any(w in compact(c["name"]) for w in ("parent", "manager", "reports")):
                        continue
                    plo, phi = _num(pc.get("min_value")), _num(pc.get("max_value"))
                    if lo is not None and plo is not None and (lo < plo or hi > phi):
                        continue
                    if (is_numeric_type(c.get("data_type"))) != (is_numeric_type(pc.get("data_type"))):
                        continue
                    compatible.append(f"{_label(pt['schema_name'], pt['name'])}.{pc['name']}")
                out.append(
                    {
                        "column": f"{_label(t['schema_name'], t['name'])}.{c['name']}",
                        "sample_values": c.get("sample_values"),
                        "value_compatible_targets": compatible[:12],
                    }
                )
        return out[:40]

    def _cross_datasource_relationship(self, ds: dict[str, Any], source: str, target: str) -> dict[str, Any] | None:
        """A join across datasources is not stored: relationship.datasource_id is one datasource."""
        names = {d["name"].casefold() for d in self.store.datasources()}
        tables = self.store.tables(ds["id"])
        schemas = {(t.get("schema_name") or "").casefold() for t in tables if t.get("schema_name")}
        local = {t["name"].casefold() for t in tables}
        anchor = ds["name"].casefold()
        for ref in (source, target):
            parts = [p for p in (ref or "").split(".") if p]
            if len(parts) < 2:
                continue
            first = parts[0].casefold()
            if first == anchor or first in schemas or first in local:
                continue
            if first in names:
                return {
                    "saved": False,
                    "message": (
                        f"{ref} names datasource {first}, and a relationship is stored for one datasource only. "
                        "Write the join in the query as FROM demo.states JOIN targets.targets. "
                        "The combined query runs in SQLite."
                    ),
                }
        return None

    def set_relationship(
        self,
        action: str,
        relationship_id: str | None = None,
        source: str | None = None,
        target: str | None = None,
        role: str | None = None,
        description: str | None = None,
        is_default: bool | None = None,
        datasource: str | None = None,
    ) -> dict[str, Any]:
        ds = self._authorize_ds("set_relationship", datasource)
        action = (action or "").lower()
        if action not in ("accept", "reject", "add", "update", "delete"):
            raise OntologyError("action must be accept, reject, add, update or delete.")
        rel = None
        if action == "add":
            if not source or not target:
                raise OntologyError("add needs source='table.column' and target='table.column'.")
            refused = self._cross_datasource_relationship(ds, source, target)
            if refused is not None:
                return refused
            s, t = self.column_ref(ds, source), self.column_ref(ds, target)
            existing = self.store.one(
                "SELECT id FROM relationship WHERE source_column_id = ? AND target_column_id = ?", (s["id"], t["id"])
            )
            evidence: dict[str, Any] = {"reasons": ["added by the host model"], "reviewed": True}
            v = Validator(dialect=self.dialect(ds), catalog_columns=[], relationships=[], attributes=[], sql_attributes=[], run=lambda q: self._run(ds, q))
            measured = v._containment({**s}, {**t})
            if measured is not None:
                ratio, trimmed = measured
                evidence["containment"] = round(ratio, 4)
                evidence["reasons"].append(f"{ratio:.0%} of sampled source values exist in the target")
                if trimmed:
                    evidence["trimmed"] = True
                    evidence["reasons"].append("values match only with surrounding whitespace trimmed: join on TRIM(...)")
            values = {
                "origin": "manual", "status": "accepted", "confidence": 1.0, "evidence": evidence,
                "role": role, "description": description, "updated_at": now(),
                "cardinality": "one_to_one" if s.get("is_unique") else "many_to_one",
            }
            if existing:
                rid = existing["id"]
                self.store.update("relationship", rid, values)
            else:
                rid = new_id("rel")
                self.store.insert(
                    "relationship",
                    {"id": rid, "datasource_id": ds["id"], "source_column_id": s["id"], "target_column_id": t["id"], "is_default": 1, **values},
                )
            rel = self._rel_by_id(ds, rid)
        else:
            rel = self._find_rel(ds, relationship_id, source, target)
            if action == "delete":
                self.store.all("DELETE FROM relationship WHERE id = ?", (rel["id"],))
                self.store.log("relationship", rel["id"], "delete", self._relationship_view(rel))
                return {"deleted": self._relationship_view(rel)}
            ev = dict(rel.get("evidence") or {})
            ev["reviewed"] = True
            values = {"evidence": ev, "updated_at": now()}
            if action == "accept":
                values["status"] = "accepted"
            elif action == "reject":
                values["status"] = "rejected"
            if role is not None:
                values["role"] = role or None
            if description is not None:
                values["description"] = description
            self.store.update("relationship", rel["id"], values)
            rel = self._rel_by_id(ds, rel["id"])

        if is_default is not None:
            group = [
                r for r in self.store.relationships(ds["id"], ("accepted", "proposed"))
                if join_pair(r) == join_pair(rel)
            ]
            with self.store.tx() as con:
                for r in group:
                    ev = dict(r.get("evidence") or {})
                    ev["default_reviewed"] = True
                    flag = (r["id"] == rel["id"]) if is_default else (0 if r["id"] == rel["id"] else r.get("is_default"))
                    self.store.update("relationship", r["id"], {"is_default": bool(flag), "evidence": ev}, con)
        dropped: list[str] = []
        if rel["status"] == "accepted":
            # An accepted reference from a table's own single key makes that table an extension of the
            # target (dim_customer.id -> customers.id): its key no longer models an entity of its own.
            source_table = self.store.table(rel["source_table_id"]) or {}
            if (source_table.get("pk") or []) == [rel["source_column"]]:
                dropped = self.store.drop_key_attributes(
                    rel["source_column_id"], f"key of an extension of {rel['target_table']}"
                )
        self.scanner._refresh_cardinality_and_defaults(ds)
        self.scanner._refresh_junctions(ds, self.store.tables(ds["id"]), {t["id"]: self.store.columns(t["id"]) for t in self.store.tables(ds["id"])})
        rel = self._rel_by_id(ds, rel["id"])
        self.store.log("relationship", rel["id"], action, self._relationship_view(rel))
        out: dict[str, Any] = {"relationship": self._relationship_view(rel)}
        if dropped:
            out["removed_key_attributes"] = dropped
        return out

    def _rel_by_id(self, ds: dict[str, Any], rid: str) -> dict[str, Any]:
        for r in self.store.relationships(ds["id"], ("accepted", "proposed", "rejected")):
            if r["id"] == rid:
                return r
        raise OntologyError(f"No relationship with id {rid!r}.")

    def _find_rel(self, ds: dict[str, Any], rid: str | None, source: str | None, target: str | None) -> dict[str, Any]:
        if rid:
            return self._rel_by_id(ds, rid)
        if source and target:
            s, t = self.column_ref(ds, source), self.column_ref(ds, target)
            for r in self.store.relationships(ds["id"], ("accepted", "proposed", "rejected")):
                if r["source_column_id"] == s["id"] and r["target_column_id"] == t["id"]:
                    return r
            raise OntologyError(f"No relationship {source} → {target}; use action='add' to create it.")
        raise OntologyError("Pass relationship_id, or source and target.")

    # ========================================================== SQL attributes
    def suggest_sql_attributes(self, datasource: str | None = None, term: str | None = None, limit: int = 15) -> dict[str, Any]:
        ds = self._authorize_ds("suggest_sql_attributes", datasource)
        dialect = self.dialect(ds)
        terms = self.store.terms(ds["id"])
        if term:
            terms = [self.term_ref(ds, term)]
        if not terms:
            raise OntologyError("No Terms yet. Model tables first (get_modeling_worklist).")
        existing = {normalize_sql(s["expression"]) for s in self.store.sql_attributes_for_datasource(ds["id"])}
        cols_by_table = {t["id"]: self.store.columns(t["id"]) for t in self.store.tables(ds["id"])}
        tables = {t["id"]: t for t in self.store.tables(ds["id"])}
        candidates: list[dict[str, Any]] = []

        # 1. Expressions mined from executed and verified queries (Auto Ontology mines warehouse history).
        history = [r["sql"] for r in self.store.all("SELECT sql FROM query_log WHERE datasource_id = ? AND status = 'ok' ORDER BY executed_at DESC LIMIT 500", (ds["id"],))]
        history += [e["sql"] for e in self.store.examples(ds["id"])] * 3  # verified queries weigh more
        catalog_cols = self.store.columns_for_datasource(ds["id"])
        usage: dict[tuple[str, str], dict[str, Any]] = {}
        for sql in history:
            try:
                analysis = analyze(sql, catalog_cols, dialect)
            except Exception:  # noqa: BLE001
                continue
            table_names = {t.casefold() for _, t in analysis.tables}
            for expr in extract_expressions(sql, dialect):
                low = expr.casefold()
                for t in terms:
                    tname = (t.get("table_name") or "").casefold()
                    if not tname or tname not in table_names:
                        continue
                    cols = {c["name"].casefold() for c in cols_by_table.get(t["primary_table_id"], [])}
                    if not any(c in low for c in cols):
                        continue
                    key = (t["id"], normalize_sql(expr))
                    if key[1] in existing:
                        continue
                    entry = usage.setdefault(key, {"term": t["name"], "expression": expr, "uses": 0, "source": "query history", "example_sql": sql})
                    entry["uses"] += 1
        candidates.extend(sorted(usage.values(), key=lambda e: -e["uses"]))

        # 2. Bridge tables: one join pattern through each junction.
        rels = self.store.relationships(ds["id"], ("accepted",))
        term_by_table = {t["primary_table_id"]: t for t in self.store.terms(ds["id"]) if t.get("primary_table_id")}
        for tbl in tables.values():
            if not tbl.get("is_junction"):
                continue
            pairs = [r for r in rels if r["source_table_id"] == tbl["id"]]
            if len(pairs) < 2:
                continue
            owner = term_by_table.get(pairs[0]["target_table_id"])
            if term and owner and owner["id"] != terms[0]["id"]:
                continue
            sql = self._bridge_sql(ds, tbl, pairs)
            if normalize_sql(sql) in existing:
                continue
            candidates.append(
                {
                    "term": owner["name"] if owner else None,
                    "expression": sql,
                    "kind_hint": "join",
                    "source": f"bridge table {tbl['name']}",
                    "note": "Name it after the association (e.g. 'Product Tags'); pick the owning Term.",
                }
            )

        # 3. Starter candidates from profiles, useful before any query history exists.
        for t in terms:
            if not t.get("primary_table_id"):
                continue
            tname = t["table_name"]
            added = 0
            for c in cols_by_table.get(t["primary_table_id"], []):
                words = set(w.lower() for w in to_label(c["name"]).split())
                if is_numeric_type(c.get("data_type")) and id_base(c["name"]) is None and words & _MEASURE_WORDS:
                    expr = f"SUM({tname}.{c['name']})"
                    if normalize_sql(expr) not in existing:
                        candidates.append({"term": t["name"], "expression": expr, "kind_hint": "measure", "source": "column profile"})
                        added += 1
                elif c.get("value_set_complete") and c.get("sample_values") and 1 < len(c["sample_values"]) <= 8:
                    for v in c["sample_values"][:4]:
                        if isinstance(v, str):
                            expr = f"{tname}.{c['name']} = '{v}'"
                            if normalize_sql(expr) not in existing:
                                candidates.append({"term": t["name"], "expression": expr, "kind_hint": "filter", "source": "column profile"})
                                added += 1
                if added >= 6:
                    break
        return {
            "datasource": ds["name"],
            "instructions": guidance.SQL_ATTRIBUTE_RULES,
            "candidates": candidates[: max(1, limit)],
            "more_available": max(0, len(candidates) - limit),
            "next_step": "Save the ones that capture business meaning with save_sql_attribute; skip the rest.",
        }

    def _bridge_sql(self, ds: dict[str, Any], bridge: dict[str, Any], pairs: list[dict[str, Any]]) -> str:
        dialect = self.dialect(ds)
        alias_b = bridge["name"]
        select = exp.select("*").from_(qtable(bridge.get("schema_name") or None, bridge["name"]).as_(alias_b))
        used = {alias_b}
        for r in pairs:
            alias = r["target_table"]
            if alias in used:
                alias = f"{r['target_table']}_{r.get('role') or r['source_column']}"
            used.add(alias)
            select = select.join(
                qtable(r.get("target_schema") or None, r["target_table"]).as_(alias),
                on=exp.EQ(
                    this=exp.column(r["source_column"], table=alias_b),
                    expression=exp.column(r["target_column"], table=alias),
                ),
            )
        return select.sql(dialect=dialect)

    def _validate_attribute(self, ds: dict[str, Any], term: dict[str, Any], expression: str, kind: str) -> dict[str, Any]:
        dialect = self.dialect(ds)
        tbl = self.store.table(term["primary_table_id"]) if term.get("primary_table_id") else None
        withheld: list[str] = []
        if kind in ("join", "query"):
            try:
                tree = guard_readonly(expression, dialect)
                guard_sources(tree, self._catalog_tables(ds))
            except SqlGuardError as exc:
                raise OntologyError(f"{kind} attributes must be a full read-only SELECT: {exc}") from exc
            probe = limited(_nulled(tree), 1, dialect).sql(dialect=dialect)
        else:
            if tbl is None:
                raise OntologyError("This Term has no table, so a fragment cannot be checked. Use kind='query' with a full SELECT.")
            frm = qtable(tbl.get("schema_name") or None, tbl["name"]).as_(tbl["name"]).sql(dialect=dialect)
            if kind == "filter":
                probe = f"SELECT COUNT(*) FROM {frm} WHERE {expression}"
            else:
                probe = f"SELECT {expression} AS value FROM {frm}"
                if kind == "measure":
                    withheld = self._measure_pii(ds, term, expression, self._query_columns(ds))
                    if withheld:
                        # The database still checks the expression, but returns only whether it is NULL.
                        probe = f"SELECT CASE WHEN (\n{expression}\n) IS NULL THEN 0 ELSE 1 END AS value FROM {frm}"
            try:
                probe_tree = guard_readonly(probe, dialect)
                guard_sources(probe_tree, self._catalog_tables(ds))
            except SqlGuardError as exc:
                raise OntologyError(f"Expression is not a valid read-only fragment: {exc}") from exc
            if probe_tree.find(exp.Placeholder):
                probe = _nulled(probe_tree).sql(dialect=dialect)
            if kind == "dimension":
                # Dialect-correct row limit (LIMIT, TOP or FETCH FIRST).
                probe = _nulled(probe_tree).limit(1).sql(dialect=dialect)
        try:
            rows = self._run(ds, probe, max_rows=1)
        except Exception as exc:  # noqa: BLE001
            hint = ""
            if kind not in ("join", "query"):
                hint = f" Fragments run as `{probe[:160]}`; reference columns as {tbl['name']}.<column>. Use kind='query' for expressions that need other tables."
            raise OntologyError(f"The database rejected the expression: {short_error(exc)}.{hint}") from exc
        result: dict[str, Any] = {"ok": True, "checked_at": now(), "probe": probe}
        if kind == "filter" and rows:
            result["matching_rows"] = rows[0][0]
        elif withheld:
            logger.info("Stored no value of a measure that returns PII: %s", ", ".join(withheld))
            result["pii_withheld"] = withheld
        elif kind == "measure" and rows:
            result["value_over_whole_table"] = rows[0][0]
        return result

    def save_sql_attribute(
        self,
        term: str,
        name: str,
        expression: str | None = None,
        description: str | None = None,
        kind: str = "measure",
        status: str | None = None,
        delete: bool = False,
        datasource: str | None = None,
    ) -> dict[str, Any]:
        ds = self._authorize_ds("save_sql_attribute", datasource)
        t = self.term_ref(ds, term)
        name = clean_label(name)
        prev = self.store.one("SELECT * FROM sql_attribute WHERE term_id = ? AND lower(name) = lower(?)", (t["id"], name))
        if delete:
            if not prev:
                raise OntologyError(f"Term {t['name']} has no SQL attribute {name!r}.")
            self.store.all("DELETE FROM sql_attribute WHERE id = ?", (prev["id"],))
            self.store.log("sql_attribute", prev["id"], "delete", {"term": t["name"], "name": name})
            return {"deleted": {"term": t["name"], "name": name}}
        kind = (kind or "measure").lower()
        if kind not in SQL_ATTR_KINDS:
            raise OntologyError(f"kind must be one of {', '.join(SQL_ATTR_KINDS)}.")
        if status and status not in TERM_STATUSES:
            raise OntologyError(f"status must be one of {', '.join(TERM_STATUSES)}.")
        expression = (expression or (prev or {}).get("expression") or "").strip().rstrip(";")
        if not expression:
            raise OntologyError("expression is required.")
        validation = self._validate_attribute(ds, t, expression, kind)
        # The expression is checked as written and stored without the values compared with PII columns.
        columns = self._query_columns(ds)
        masked = self._mask_attribute(ds, t, expression, columns)
        if masked.values:
            expression = masked.sql
            validation["probe"] = mask_pii_literals(validation["probe"], columns, self.dialect(ds)).sql
            description = mask_text(description, masked.values)
            if description is None and prev:
                kept = mask_text(prev.get("description"), masked.values)
                description = kept if kept != prev.get("description") else None
        stamp = now()
        if prev:
            changed = prev["expression"] != expression or (description is not None and description != prev.get("description")) or prev["kind"] != kind
            values: dict[str, Any] = {"expression": expression, "kind": kind, "validation": validation, "updated_at": stamp}
            if description is not None:
                values["description"] = description
            new_status = status or ("draft" if changed and prev["status"] == "certified" else prev["status"])
            values["status"] = new_status
            values["certified_at"] = stamp if new_status == "certified" and prev["status"] != "certified" else (prev.get("certified_at") if new_status == "certified" else None)
            self.store.update("sql_attribute", prev["id"], values)
            sid = prev["id"]
        else:
            sid = new_id("sqla")
            self.store.insert(
                "sql_attribute",
                {
                    "id": sid, "term_id": t["id"], "name": name, "description": description or "", "expression": expression,
                    "kind": kind, "source": "host", "status": status or "draft", "validation": validation,
                    "created_at": stamp, "updated_at": stamp, "certified_at": stamp if status == "certified" else None,
                },
            )
        self.store.log("sql_attribute", sid, "upsert", {"term": t["name"], "name": name, "expression": expression})
        saved = self.store.one("SELECT * FROM sql_attribute WHERE id = ?", (sid,))
        out = {"term": t["name"], "sql_attribute": _sql_attr_view(saved)}
        if masked.columns:
            logger.info("Masked PII values in the SQL attribute %s: %s", sid, ", ".join(masked.columns))
            out["pii_masked"] = masked.columns
        return out

    # ==================================================================== terms
    def update_term(
        self,
        term: str,
        name: str | None = None,
        description: str | None = None,
        synonyms: list[str] | None = None,
        add_synonyms: list[str] | None = None,
        status: str | None = None,
        note: str | None = None,
        column_updates: list[dict[str, Any]] | None = None,
        delete: bool = False,
        datasource: str | None = None,
    ) -> dict[str, Any]:
        ds = self._authorize_ds("update_term", datasource)
        t = self.term_ref(ds, term)
        if self.knowledge.is_knowledge(ds) and is_builtin(t):
            raise OntologyError(f"{t['name']} is built into the knowledge store and cannot be changed.")
        if delete:
            if t.get("spec"):
                raise OntologyError(f"{t['name']} stores records; delete it with define_entity(name, delete=true).")
            self.store.all("DELETE FROM term WHERE id = ?", (t["id"],))
            self.store.log("term", t["id"], "delete", {"name": t["name"]})
            return {"deleted": t["name"]}
        values: dict[str, Any] = {}
        meaning_changed = False
        if name:
            new_name = clean_label(name)
            clash = self.store.one("SELECT id FROM term WHERE datasource_id = ? AND lower(name) = lower(?) AND id != ?", (ds["id"], new_name, t["id"]))
            if clash:
                raise OntologyError(f"Another Term is already named {new_name!r}.")
            if new_name != t["name"]:
                values["name"] = new_name
                meaning_changed = True
        if description is not None and description != (t.get("description") or ""):
            values["description"] = description
            meaning_changed = True
        syns = list(t.get("synonyms") or [])
        if synonyms is not None:
            syns = [s.strip() for s in synonyms if s and s.strip()]
        for s in add_synonyms or []:
            if s and s.strip() and s.strip().casefold() not in {x.casefold() for x in syns}:
                syns.append(s.strip())
        if syns != (t.get("synonyms") or []):
            values["synonyms"] = syns
        if note is not None:
            values["note"] = note
        if status:
            if status not in TERM_STATUSES:
                raise OntologyError(f"status must be one of {', '.join(TERM_STATUSES)}.")
            values["status"] = status
            values["certified_at"] = now() if status == "certified" else None
        elif meaning_changed and t["status"] == "certified":
            values["status"] = "draft"
            values["certified_at"] = None
        changed_attrs = []
        if column_updates:
            attrs = {a["column_name"].casefold(): a for a in self.store.term_attributes(t["id"])}
            for cu in column_updates:
                a = attrs.get((cu.get("column") or "").casefold())
                if not a:
                    raise OntologyError(f"Term {t['name']} has no column {cu.get('column')!r}. Its columns: {', '.join(a['column_name'] for a in attrs.values())}.")
                upd = {}
                if cu.get("display_name"):
                    upd["display_name"] = clean_label(cu["display_name"])
                if cu.get("description") is not None:
                    upd["description"] = cu["description"]
                col_syns = list(a.get("synonyms") or [])
                for syn in cu.get("add_synonyms") or []:
                    if syn and syn.strip() and syn.strip().casefold() not in {x.casefold() for x in col_syns}:
                        col_syns.append(syn.strip())
                if col_syns != (a.get("synonyms") or []):
                    upd["synonyms"] = col_syns
                if upd:
                    self.store.update("column_attribute", a["id"], upd)
                    changed_attrs.append(a["column_name"])
        if values:
            values["updated_at"] = now()
            self.store.update("term", t["id"], values)
        self.store.log("term", t["id"], "update", {k: v for k, v in values.items() if k != "updated_at"} | ({"columns": changed_attrs} if changed_attrs else {}))
        return {"term": self.get_term(t["id"], datasource=ds["name"], brief=True)}

    def save_glossary(self, entries: list[dict[str, str]] | None = None, delete: list[str] | None = None, datasource: str | None = None, global_scope: bool = False) -> dict[str, Any]:
        if global_scope:
            self._check_access(tool="save_glossary")
            ds_id = None
        else:
            ds_id = self._authorize_ds("save_glossary", datasource)["id"]
        saved, removed = [], []
        with self.store.tx() as con:
            for e in entries or []:
                name, definition = (e.get("name") or "").strip(), (e.get("definition") or "").strip()
                if not name or not definition:
                    raise OntologyError("Each glossary entry needs a name and a definition.")
                row = con.execute("SELECT id FROM glossary WHERE COALESCE(datasource_id, '') = ? AND lower(name) = lower(?)", (ds_id or "", name)).fetchone()
                if row:
                    con.execute("UPDATE glossary SET definition = ?, updated_at = ? WHERE id = ?", (definition, now(), row["id"]))
                else:
                    self.store.insert("glossary", {"id": new_id("gls"), "datasource_id": ds_id, "name": name, "definition": definition, "updated_at": now()}, con)
                saved.append(name)
            for name in delete or []:
                cur = con.execute("DELETE FROM glossary WHERE COALESCE(datasource_id, '') = ? AND lower(name) = lower(?)", (ds_id or "", name))
                if cur.rowcount:
                    removed.append(name)
        return {"saved": saved, "deleted": removed, "glossary": [{"name": g["name"], "definition": g["definition"]} for g in self.store.glossary(ds_id)]}

    # ================================================================== reading
    def _docs(self, ds: dict[str, Any]):
        # The revision moves with every committed write to the store, so one number says whether the
        # documents read a moment ago still describe the ontology. The knowledge datasource also
        # carries the knowledge store's sources, which this revision does not track, so it is rebuilt.
        cacheable = ds["name"] != KNOWLEDGE_DS
        revision = self.store.revision() if cacheable else 0
        cached = self._docs_cache.get(ds["id"]) if cacheable else None
        if cached is not None and cached[0] == revision:
            return cached[1]
        relations = self.store.all(
            """
            SELECT r.source_term_id, r.relation, t.name AS target_name FROM term_relation r
            JOIN term t ON t.id = r.target_term_id WHERE r.datasource_id = ?
            """,
            (ds["id"],),
        )
        docs = build_docs(
            self.store.terms(ds["id"]),
            self.store.attributes_for_datasource(ds["id"]),
            self.store.sql_attributes_for_datasource(ds["id"]),
            self.store.glossary(ds["id"]),
            [t for t in self.store.tables(ds["id"]) if t["name"] != SOURCES_TABLE],
            self.store.examples(ds["id"]),
            relations=relations,
            sources=self.knowledge.sources_for_search() if ds["name"] == KNOWLEDGE_DS else [],
        )
        fields = sum(len(doc.prepared) for doc in docs)
        if not cacheable:
            return docs
        if fields <= DOCS_CACHE_MAX_FIELDS:
            self._docs_cache[ds["id"]] = (revision, docs)
        else:
            # The prepared documents cost about 0.9 KB per field; past this point the server keeps
            # its memory flat and rebuilds instead.
            self._docs_cache.pop(ds["id"], None)
        return docs

    def _sync_ontology_vectors(self, ds: dict[str, Any], docs: list[Doc]) -> None:
        last = self._synced_docs.get(ds["id"])
        if last is not None and last[0] is self.vectors and last[1] is docs and self.vectors.path.exists():
            return
        by_kind: dict[str, dict[str, str]] = {k: {} for k in SEARCH_DOC_KINDS}
        digest_parts: list[str] = []
        for doc in docs:
            text = doc_text(doc)
            if not text:
                continue
            by_kind.setdefault(doc.kind, {})[doc.id] = text
            digest_parts.append(f"{doc.kind}:{doc.id}:{content_hash(text)}")
            name = name_text(doc)
            if name:
                # A second vector of the bare name: short queries ("매출", "turnover") sit
                # close to "Revenue" but far from the full text with its samples and SQL.
                by_kind[doc.kind][doc.id + NAME_SUFFIX] = name
                digest_parts.append(f"{doc.kind}:{doc.id}{NAME_SUFFIX}:{content_hash(name)}")
        digest = content_hash("\n".join(sorted(digest_parts)))
        cache_key = (self.vectors.model_name, digest)
        if self._synced_ontology_digest.get(ds["id"]) == cache_key and self.vectors.path.exists():
            return
        scope = f"ontology:{ds['id']}"
        self.vectors.sync_many([(scope, kind, items) for kind, items in by_kind.items()])
        self._synced_ontology_digest[ds["id"]] = cache_key
        self._synced_docs[ds["id"]] = (self.vectors, docs)

    def _search(
        self,
        ds: dict[str, Any],
        query: str,
        kinds: list[str] | None = None,
        limit: int = 10,
        docs=None,
        *,
        strict: bool = False,
    ) -> list[dict[str, Any]]:
        """Lexical search fused with vector hits above the model's floor.

        ``strict`` (check_answerable) keeps a vector hit only when it clears max(floor, the
        document's noise level) by the model's answerable margin, so a name close to everything
        ("Tag" sits at 0.87 from "재고" with MiniLM) cannot cover a phrase by its cosine.
        """
        doc_list = docs if docs is not None else self._docs(ds)
        if not self.vectors.is_available():
            return search(query, doc_list, kinds=kinds, limit=limit)
        floor = self.vectors.min_similarity
        self._sync_ontology_vectors(ds, doc_list)
        wanted = [k for k in (kinds or SEARCH_DOC_KINDS) if k in SEARCH_DOC_KINDS] or list(SEARCH_DOC_KINDS)
        vec_hits = self.vectors.search(
            f"ontology:{ds['id']}",
            wanted,
            query,
            limit=max(limit * 3, 25),
            min_similarity=floor,
        )
        # A document scores the better of its full-text and name vectors.
        sem_scores: dict[tuple[str, str], float] = {}
        for h in vec_hits:
            key = (h.kind, h.item_id.removesuffix(NAME_SUFFIX))
            if h.similarity > sem_scores.get(key, -1.0):
                sem_scores[key] = h.similarity
        min_semantic = floor
        if strict:
            margin = self.vectors.answerable_margin
            noise = self._noise_levels(ds)
            kept = {k: s for k, s in sem_scores.items() if s >= max(floor, noise.get(k, 0.0)) + margin}
            dropped = sorted(set(sem_scores) - set(kept))
            if dropped and any(sem_scores[k] >= floor + margin for k in dropped):
                logger.info(
                    "check_answerable: %r ignores vector hits on noisy names %s",
                    query, ", ".join(f"{k[1]}={sem_scores[k]}/noise {noise.get(k)}" for k in dropped if sem_scores[k] >= floor + margin),
                )
            sem_scores, min_semantic = kept, floor + margin
        return search(query, doc_list, kinds=kinds, limit=limit, semantic_scores=sem_scores, min_semantic=min_semantic)

    def _noise_levels(self, ds: dict[str, Any]) -> dict[tuple[str, str], float]:
        """Noise level per (kind, document id), recomputed only when the vector index changes."""
        key = self._synced_ontology_digest.get(ds["id"])
        cached = self._noise.get(ds["id"])
        if key is not None and cached is not None and cached[0] == key:
            return cached[1]
        levels = self.vectors.noise_levels(
            f"ontology:{ds['id']}", list(SEARCH_DOC_KINDS), key=lambda iid: iid.removesuffix(NAME_SUFFIX)
        )
        if key is not None and levels:
            self._noise[ds["id"]] = (key, levels)
        return levels

    @staticmethod
    def _is_multi_datasource_spec(datasource: str | None) -> bool:
        if not isinstance(datasource, str):
            return False
        spec = datasource.strip()
        return spec == "*" or "," in spec

    def _resolve_multi_datasources(
        self,
        tool: str,
        datasource: str,
        *,
        principal: str | None = None,
    ) -> list[dict[str, Any]]:
        spec = datasource.strip()
        self._check_access(principal=principal, datasource=None, tool=tool)
        if spec == "*":
            all_ds = self.store.datasources()
            if not all_ds:
                raise OntologyError(
                    "No datasource is registered yet. Call add_datasource(name, url), or run "
                    "`auto-ontology-mcp demo` in a terminal to load the sample retail database."
                )
            allowed: list[dict[str, Any]] = []
            for d in all_ds:
                try:
                    self._check_access(principal=principal, datasource=d["name"], tool=tool)
                    allowed.append(d)
                except OntologyError:
                    continue
            if not allowed:
                raise OntologyError("Access denied: user is not permitted to access any registered datasource.")
            return allowed

        parts = [p.strip() for p in spec.split(",") if p.strip()]
        if not parts:
            raise OntologyError("No datasource names supplied.")
        seen: set[str] = set()
        resolved: list[dict[str, Any]] = []
        for part in parts:
            if part == "*":
                raise OntologyError("Use datasource='*' alone or pass an explicit comma-separated list of datasources.")
            key = part.casefold()
            if key in seen:
                continue
            seen.add(key)
            self._check_access(principal=principal, datasource=part, tool=tool)
            d = self.ds(part)
            self._check_access(principal=principal, datasource=d["name"], tool=tool)
            resolved.append(d)
        return resolved

    def search_ontology(
        self,
        query: str,
        kinds: list[str] | None = None,
        limit: int = 10,
        datasource: str | None = None,
        *,
        principal: str | None = None,
    ) -> dict[str, Any]:
        if self._is_multi_datasource_spec(datasource):
            return self._search_ontology_multi(
                query, kinds=kinds, limit=limit, datasource=str(datasource), principal=principal
            )
        ds = self._authorize_ds("search_ontology", datasource, principal=principal)
        semantic_on = self.vectors.is_available()
        hits = self._search(ds, query, kinds=[k for k in kinds if k != "value"] if kinds else None, limit=max(1, min(limit, 50)))
        # Records are searched by their stored text in the knowledge store (and elsewhere on request).
        if (kinds is None and self.knowledge.is_knowledge(ds)) or (kinds and "value" in kinds):
            for v in self._value_hits(ds, query, [self._value_budget(ds, SEARCH_VALUE_BUDGET)]):
                hits.append({"kind": "value", "term": v["term"], "attribute": v["attribute"], "column": v["column"], "values": v["values"]})
        out: dict[str, Any] = {
            "datasource": ds["name"],
            "query": query,
            "search_mode": "hybrid" if semantic_on else "lexical",
            "hits": hits,
        }
        if kinds is None and self.knowledge.is_knowledge(ds):
            try:
                text = self.knowledge.search_text(query, limit=5)
            except KnowledgeError:
                text = {"hits": []}
            if text["hits"]:
                out["text_hits"] = text["hits"]
                out["text_hint"] = "Passages, bodies and sources that mention these words; search_text returns more, with filters."
        out["hint"] = None if hits or out.get("text_hits") else (
            "Nothing matched lexically or semantically. Try the schema's own words, a synonym, singular/plural, or translate the phrase."
            if semantic_on
            else "Nothing matched lexically. Try the schema's own words, a synonym, singular/plural, or translate the phrase."
        )
        learn = self._learn_suggestion(ds, query, hits)
        if learn:
            out["learn"] = learn
        return out

    def _search_ontology_multi(
        self,
        query: str,
        *,
        kinds: list[str] | None,
        limit: int,
        datasource: str,
        principal: str | None,
    ) -> dict[str, Any]:
        datasources = self._resolve_multi_datasources("search_ontology", datasource, principal=principal)
        semantic_on = self.vectors.is_available()
        cap = max(1, min(limit, 50))
        scored_hits: list[tuple[float, int, dict[str, Any]]] = []
        value_hits: list[dict[str, Any]] = []
        text_hits: list[dict[str, Any]] = []
        base_kinds = [k for k in kinds if k != "value"] if kinds else None
        for idx, ds in enumerate(datasources):
            if self.knowledge.is_knowledge(ds):
                self.knowledge.index.sync()
            for h in self._search(ds, query, kinds=base_kinds, limit=cap):
                tagged = {**h, "datasource": ds["name"]}
                scored_hits.append((float(h.get("score") or 0.0), -idx, tagged))
            if (kinds is None and self.knowledge.is_knowledge(ds)) or (kinds and "value" in kinds):
                for v in self._value_hits(ds, query, [self._value_budget(ds, SEARCH_VALUE_BUDGET)]):
                    value_hits.append({
                        "datasource": ds["name"],
                        "kind": "value",
                        "term": v["term"],
                        "attribute": v["attribute"],
                        "column": v["column"],
                        "values": v["values"],
                    })
            if kinds is None and self.knowledge.is_knowledge(ds):
                try:
                    text = self.knowledge.search_text(query, limit=5)
                except KnowledgeError:
                    text = {"hits": []}
                for th in text.get("hits") or []:
                    text_hits.append({**th, "datasource": ds["name"]})
        scored_hits.sort(key=lambda item: (-item[0], -item[1]))
        hits = [item[2] for item in scored_hits[:cap]] + value_hits
        out: dict[str, Any] = {
            "datasource": datasource.strip(),
            "datasources": [d["name"] for d in datasources],
            "query": query,
            "search_mode": "hybrid" if semantic_on else "lexical",
            "hits": hits,
        }
        if text_hits:
            out["text_hits"] = text_hits
            out["text_hint"] = "Passages, bodies and sources that mention these words; search_text returns more, with filters."
        out["hint"] = None if hits or text_hits else (
            "Nothing matched lexically or semantically. Try the schema's own words, a synonym, singular/plural, or translate the phrase."
            if semantic_on
            else "Nothing matched lexically. Try the schema's own words, a synonym, singular/plural, or translate the phrase."
        )
        return out

    def _learn_suggestion(self, ds: dict[str, Any], query: str, hits: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Turn a missed phrase into an update_term call once a later search finds what it meant.

        The embedding model alone cannot tie every phrase to the schema: "주문 상태" sits at 0.31
        from "Order Status" with the default model, below unrelated names such as "Tag". So a
        search that matches nothing by its own words is remembered, and when the next search (the
        model's translation, "Order Status") hits a Term or column by its words, the reply names
        the update_term call that saves the user's phrase there. With embeddings on, a pairing is
        offered only when the phrase is at least loosely close to the hit (half the model's floor),
        which drops unrelated misses such as "astrophysics telescope" (0.09 from "Order").
        """
        phrase = (query or "").strip()
        if not phrase:
            return None
        stamp = time.monotonic()
        recent = [m for m in self._missed if m[0] == ds["id"] and stamp - m[2] <= LEARN_WINDOW_S]
        lexical = [h for h in hits if h.get("match") != "semantic"]
        if not lexical:
            self._missed = [m for m in recent if m[1].casefold() != phrase.casefold()][-(LEARN_MEMORY - 1):] + [(ds["id"], phrase, stamp)]
            logger.info("search_ontology: no lexical match for %r in %s; remembered for a synonym suggestion", phrase, ds["name"])
            return {
                "phrase": phrase,
                "hint": (
                    "Nothing matched these words directly. Search again with the schema's own words (translate the phrase); "
                    "the reply will offer the update_term call that saves this phrase as a synonym."
                ),
            }
        targets = [h for h in lexical if h["kind"] in ("term", "attribute")][:LEARN_CANDIDATES]
        if not recent or not targets:
            return None
        _, missed, _ = recent[-1]
        if missed.casefold() == phrase.casefold():
            return None
        if self.vectors.is_available():
            floor = self.vectors.min_similarity * LEARN_FLOOR_RATIO
            sims = self.vectors.similarities(missed, [h["name"].rsplit(" › ", 1)[-1] for h in targets])
            if sims is not None:
                targets = [h for h, sim in zip(targets, sims) if sim >= floor]
        self._missed = [m for m in self._missed if m[1] != missed]
        if not targets:
            logger.info("search_ontology: %r is not close to the hits for %r; no synonym suggestion", missed, phrase)
            return None
        candidates = []
        for h in targets:
            if h["kind"] == "term":
                call = {"term": h["name"], "add_synonyms": [missed]}
            else:
                call = {"term": h["term"], "column_updates": [{"column": h["column"].rsplit(".", 1)[-1], "add_synonyms": [missed]}]}
            candidates.append({"kind": h["kind"], "name": h["name"], "update_term": call})
        logger.info("search_ontology: suggesting %r as a synonym of %s", missed, ", ".join(c["name"] for c in candidates))
        return {
            "phrase": missed,
            "hint": (
                f"The earlier search for {missed!r} matched nothing by its own words. If the user meant one of these, "
                "call update_term with its arguments so the phrase finds it directly next time."
            ),
            "candidates": candidates,
        }

    def get_term(
        self,
        term: str,
        datasource: str | None = None,
        brief: bool = False,
        *,
        principal: str | None = None,
    ) -> dict[str, Any]:
        ds = self._authorize_ds("get_term", datasource, principal=principal)
        t = self.term_ref(ds, term)
        attrs = self.store.term_attributes(t["id"])
        out: dict[str, Any] = {
            "id": t["id"],
            "name": t["name"],
            "status": t["status"],
            "description": t.get("description"),
            "synonyms": t.get("synonyms") or [],
            "table": _label(t.get("schema_name"), t["table_name"]) if t.get("table_name") else None,
            "note": t.get("note"),
            "certified_at": t.get("certified_at"),
            "kind": t.get("kind") or "entity",
        }
        if t.get("body"):
            out["body"] = t["body"]
        if brief:
            out["attributes"] = [a["display_name"] for a in attrs]
            return out
        table = self.store.table(t["primary_table_id"]) if t.get("primary_table_id") else None
        pk_col = _single_pk_column(table) if table else None
        part_key = (table or {}).get("partition_key") or []
        out["attributes"] = [
            {
                "name": a["display_name"],
                **({"synonyms": a["synonyms"]} if a.get("synonyms") else {}),
                **self._column_view({**a, "name": a["column_name"], "description": a.get("description")}),
                **({"primary_key": True} if pk_col and a["column_name"].casefold() == pk_col else {}),
                **({"partition_key": True} if a["column_name"] in part_key else {}),
            }
            for a in attrs
        ]
        if part_key:
            out["partitioned_by"] = partitions.note(part_key)
        out["sql_attributes"] = [_sql_attr_view(s) for s in self.store.sql_attributes(t["id"])]
        out["related_terms"] = self._related_terms(ds, t)
        out["relations"] = self.knowledge.relations_view(t["id"])
        sources = self.knowledge.term_sources(t["id"])
        if sources:
            out["sources"] = sources
        if t.get("spec"):
            out["knowledge"] = self.knowledge.entity_stats(t)
        return out

    def _related_terms(self, ds: dict[str, Any], t: dict[str, Any]) -> list[dict[str, Any]]:
        if not t.get("primary_table_id"):
            return []
        term_by_table = defaultdict(list)
        for x in self.store.terms(ds["id"]):
            if x.get("primary_table_id"):
                term_by_table[x["primary_table_id"]].append(x["name"])
        related = []
        for r in self.store.relationships(ds["id"], ("accepted",)):
            if r["source_table_id"] == t["primary_table_id"] and r["target_table_id"] != r["source_table_id"]:
                other, direction = r["target_table_id"], "references"
            elif r["target_table_id"] == t["primary_table_id"] and r["source_table_id"] != r["target_table_id"]:
                other, direction = r["source_table_id"], "referenced_by"
            elif r["source_table_id"] == r["target_table_id"] == t["primary_table_id"]:
                other, direction = r["source_table_id"], "self_reference"
            else:
                continue
            related.append(
                {
                    "terms": term_by_table.get(other, []),
                    "direction": direction,
                    "join": f"{r['source_table']}.{r['source_column']} = {r['target_table']}.{r['target_column']}",
                    "multiplicity": ("many-to-one" if direction == "references" else "one-to-many") if r.get("cardinality") != "one_to_one" else "one-to-one",
                    "role": r.get("role"),
                    "is_default": bool(r.get("is_default")),
                }
            )
        return related

    def list_terms(
        self, datasource: str | None = None, kind: str = "all", status: str | None = None, limit: int = 200, offset: int = 0
    ) -> dict[str, Any]:
        """The index: every Term with its one-line definition, like an LLM Wiki's index.md."""
        ds = self._authorize_ds("list_terms", datasource)
        if kind not in ("all", "entity", "concept"):
            raise OntologyError("kind must be all, entity or concept.")
        terms = self.store.terms(ds["id"])
        rel_counts: dict[str, int] = defaultdict(int)
        for r in self.store.all("SELECT source_term_id, target_term_id FROM term_relation WHERE datasource_id = ?", (ds["id"],)):
            rel_counts[r["source_term_id"]] += 1
            rel_counts[r["target_term_id"]] += 1
        rows = []
        built_in = []
        for t in terms:
            tkind = t.get("kind") or "entity"
            if self.knowledge.is_knowledge(ds) and is_builtin(t):
                built_in.append(f"{t['name']} ({t['table_name']})" if t.get("table_name") else t["name"])
                continue
            if kind != "all" and tkind != kind:
                continue
            if status and t["status"] != status:
                continue
            item: dict[str, Any] = {
                "name": t["name"],
                "kind": tkind,
                "status": t["status"],
                "description": (t.get("description") or "")[:200],
            }
            if t.get("synonyms"):
                item["synonyms"] = t["synonyms"]
            if t.get("table_name"):
                item["table"] = _label(t.get("schema_name"), t["table_name"])
            if t.get("spec"):
                item["records"] = self.knowledge.entity_stats(t).get("records", 0)
            if rel_counts.get(t["id"]):
                item["relations"] = rel_counts[t["id"]]
            if tkind == "concept" and not (t.get("description") or t.get("body")):
                item["empty"] = True
            rows.append(item)
        page = rows[offset: offset + max(1, min(limit, 500))]
        out = {"datasource": ds["name"], "total": len(rows), "offset": offset, "terms": page}
        if built_in:
            out["built_in_tables"] = built_in
            out["built_in_note"] = "Tables the store keeps for you (sources, passages, the Term mirror and search indexes); query them with SQL."
        return out

    def recent_changes(self, limit: int = 30) -> dict[str, Any]:
        """What was added or changed lately, newest first, like an LLM Wiki's log.md."""
        self._check_access(tool="recent_changes")
        rows = self.store.all(
            "SELECT * FROM changelog WHERE NOT (entity_type = 'datasource' AND action = 'scan') ORDER BY seq DESC LIMIT ?",
            (max(1, min(limit, 500)),),
        )
        names = {t["id"]: t["name"] for t in self.store.all("SELECT id, name FROM term")}
        changes = []
        for r in rows:
            d = r.get("detail") or {}
            subject = names.get(r.get("entity_id") or "", "") or d.get("name") or d.get("question") or d.get("table") or r.get("entity_id") or ""
            if r["entity_type"] == "knowledge_records":
                counts = ", ".join(f"{v} {k}" for k, v in d.items() if isinstance(v, int) and v) if r["action"] == "add" else f"ids {d.get('ids')}"
                what = f"{subject}: records {r['action']} ({counts or 'no change'})"
            elif r["entity_type"] == "sql_attribute":
                what = f"SQL attribute {d.get('term', '')} › {d.get('name', subject)}: {r['action']}"
            elif r["entity_type"] == "relationship":
                what = f"relationship {d.get('source', '')} → {d.get('target', '')}: {r['action']}"
            elif r["entity_type"] == "source" and r["action"] == "replace_original":
                what = f"source {d.get('title') or subject}: new original {d.get('original')} (previous {d.get('previous')} kept)"
            else:
                what = f"{r['entity_type'].replace('_', ' ')} {subject}: {r['action']}"
            changes.append({"at": r["at"], "what": what})
        return {"changes": changes}

    def export_wiki(self, datasource: str | None = None, directory: str | None = None) -> dict[str, Any]:
        from pathlib import Path

        from .wiki import export_wiki

        if datasource is None and self.knowledge.ds(create=False) is not None:
            datasource = KNOWLEDGE_DS
        ds = self._authorize_ds("export_wiki", datasource)
        if self.knowledge.is_knowledge(ds):
            self.knowledge.index.sync()
            default = self.knowledge.wiki_dir
        else:
            default = self.settings.home / "wiki" / ds["name"]
            if not default.resolve().is_relative_to((self.settings.home / "wiki").resolve()):
                raise OntologyError(f"Datasource name {ds['name']!r} is not a safe directory name; rename the datasource before exporting.")
        target = Path(directory).expanduser() if directory else default
        return export_wiki(self, ds, target)

    def describe_table(self, table: str, datasource: str | None = None) -> dict[str, Any]:
        ds = self._authorize_ds("describe_table", datasource)
        tbl = self.table_ref(ds, table)
        attrs = defaultdict(list)
        for a in self.store.attributes_for_datasource(ds["id"]):
            if a["table_id"] == tbl["id"]:
                attrs[a["column_id"]].append(f"{a['term_name']} › {a['display_name']}")
        rels = [self._relationship_view(r) for r in self.store.relationships(ds["id"], ("accepted", "proposed")) if tbl["id"] in (r["source_table_id"], r["target_table_id"])]
        terms = [t for t in self.store.terms(ds["id"]) if t.get("primary_table_id") == tbl["id"]]
        part_key = tbl.get("partition_key") or []
        return {
            "table": _label(tbl["schema_name"], tbl["name"]),
            "qualified_name": self._qualified(ds, tbl),
            "table_type": tbl.get("table_type"),
            "row_count": tbl.get("row_count"),
            "description": tbl.get("description"),
            "primary_key": tbl.get("pk") or [],
            "primary_key_inferred": bool(tbl.get("pk_inferred")),
            "junction": tbl.get("junction_reason"),
            **({"partition_key": part_key, "partition_note": partitions.note(part_key)} if part_key else {}),
            "terms": [{"name": t["name"], "status": t["status"], "description": t.get("description")} for t in terms],
            "columns": [
                {
                    **self._column_view(c),
                    **({"partition_key": True} if c["name"] in part_key else {}),
                    "attributes": attrs.get(c["id"], []),
                }
                for c in self.store.columns(tbl["id"])
            ],
            "relationships": rels,
            "sql_attributes": [
                {"term": t["name"], **_sql_attr_view(s)} for t in terms for s in self.store.sql_attributes(t["id"])
            ],
        }

    def _graph(self, ds: dict[str, Any]) -> JoinGraph:
        return JoinGraph(self.store.relationships(ds["id"], ("accepted",)), self.store.tables(ds["id"]))

    def _table_of(self, ds: dict[str, Any], ref: str) -> dict[str, Any]:
        """Resolve a Term name or a table name to a catalog table."""
        try:
            t = self.term_ref(ds, ref)
            if t.get("primary_table_id"):
                return self.store.table(t["primary_table_id"])  # type: ignore[return-value]
        except OntologyError:
            pass
        return self.table_ref(ds, ref)

    def _render_join(self, ds: dict[str, Any], hops: list[dict[str, Any]]) -> str | None:
        if not hops:
            return None
        dialect = self.dialect(ds)
        tables = {_label(t["schema_name"], t["name"]): t for t in self.store.tables(ds["id"])}
        first = tables[hops[0]["from"]]
        select = exp.select("*").from_(qtable(first.get("schema_name") or None, first["name"]).as_(first["name"]))
        joined = {hops[0]["from"]}
        for hop in hops:
            target = hop["to"] if hop["to"] not in joined else hop["from"]
            if target in joined:
                continue
            t = tables[target]
            select = select.join(qtable(t.get("schema_name") or None, t["name"]).as_(t["name"]), on=hop["on"])
            joined.add(target)
        text = select.sql(dialect=dialect, pretty=True)
        idx = text.find("FROM ")
        return text[idx:] if idx >= 0 else text

    def find_join_path(self, source: str, target: str, datasource: str | None = None) -> dict[str, Any]:
        ds = self._authorize_ds("find_join_path", datasource)
        a, b = self._table_of(ds, source), self._table_of(ds, target)
        g = self._graph(ds)
        hops = g.best_path(a["id"], b["id"])
        if hops is None:
            return {
                "found": False,
                "message": f"No chain of accepted relationships connects {a['name']} and {b['name']}. "
                "Check list_relationships for proposed or unlinked columns.",
                "cross_source": _CROSS_SOURCE_SQL,
            }
        alternatives = []
        for hop in hops:
            ta = next(t for t in g.tables.values() if _label(t["schema_name"], t["name"]) == hop["from"])
            tb = next(t for t in g.tables.values() if _label(t["schema_name"], t["name"]) == hop["to"])
            alts = [x for x in g.alternatives(ta["id"], tb["id"]) if x["relationship_id"] != hop["relationship_id"]]
            if alts:
                alternatives.append({"between": f"{hop['from']} and {hop['to']}", "chosen": hop["on"], "other_roles": [f"{x['on']} (role: {x['role']})" for x in alts]})
        return {
            "found": True,
            "from": _label(a["schema_name"], a["name"]),
            "to": _label(b["schema_name"], b["name"]),
            "hops": hops,
            "join_sql": self._render_join(ds, hops),
            "fan_out_warning": [f"{h['from']} → {h['to']} is one-to-many: rows of {h['from']} repeat." for h in hops if h["fans_out"]],
            "shared_parent_warning": [_shared_parent_note(s) for s in shared_parents(hops)],
            "role_alternatives": alternatives,
            "cross_source": _CROSS_SOURCE_SQL,
        }

    # ============================================================== answering
    def _probe_entity_in_datasource(
        self,
        ds: dict[str, Any],
        ent: str,
        docs: Any,
        value_budget: list[int],
    ) -> tuple[dict[str, Any], float]:
        found = self._search(
            ds,
            ent,
            kinds=["term", "attribute", "sql_attribute", "glossary", "table"],
            limit=6,
            docs=docs,
            strict=True,
        )
        glossary = [h for h in found if h["kind"] == "glossary"]
        hits = [h for h in found if h["kind"] != "glossary"][:3]
        top = hits[0] if hits else None
        entry: dict[str, Any] = {"entity": ent}
        if glossary and glossary[0]["score"] >= 0.55:
            entry["glossary"] = {"name": glossary[0]["name"], "definition": glossary[0].get("definition")}
        resolved = []
        if "glossary" in entry and not (top and top["kind"] != "table" and top["score"] >= 0.55):
            resolved = self._glossary_targets(ds, entry["glossary"]["definition"] or "", docs)
        if top and top["kind"] != "table" and top["score"] >= 0.55:
            state = "covered"
            weight = 1.0
        elif resolved:
            state = "covered_via_glossary"
            weight = 1.0
            hits = resolved
            top = hits[0]
        else:
            values = self._value_hits(ds, ent, value_budget)
            if values:
                state = "covered_by_value"
                weight = 1.0
                entry["value_matches"] = values
            elif top and (top["score"] >= 0.35 or top["kind"] == "table"):
                state = "weak" if top["kind"] != "table" else "unmodeled_table"
                weight = 0.5
            else:
                state = "not_covered"
                weight = 0.0
        entry.update(state=state, matches=hits)
        return entry, weight

    def check_answerable(
        self,
        question: str,
        entities: list[str] | None = None,
        datasource: str | None = None,
        *,
        principal: str | None = None,
    ) -> dict[str, Any]:
        if self._is_multi_datasource_spec(datasource):
            return self._check_answerable_multi(
                question, entities=entities, datasource=str(datasource), principal=principal
            )
        ds = self._authorize_ds("check_answerable", datasource, principal=principal)
        docs = self._docs(ds)
        raw_entities = entities
        if not entities:
            from .naming import QUESTION_WORDS, tokens

            entities = [t for t in dict.fromkeys(tokens(question)) if t not in QUESTION_WORDS][:6]
        results = []
        covered = 0.0
        value_budget = [self._value_budget(ds, VALUE_PROBE_BUDGET)]  # shared by every entity of the question
        for ent in entities:
            entry, weight = self._probe_entity_in_datasource(ds, ent, docs, value_budget)
            covered += weight
            results.append(entry)
        coverage = round(covered / len(entities), 2) if entities else 0.0
        missing = [r["entity"] for r in results if r["state"] == "not_covered"]
        weak = [r["entity"] for r in results if r["state"] in ("weak", "unmodeled_table")]
        if not missing and not weak:
            verdict, advice = "answerable", (
                "Call get_query_context with the matched Terms. Entities covered by value are filter literals: "
                "use the exact stored values shown in value_matches."
            )
        elif missing and len(missing) == len(entities):
            verdict, advice = "not_answerable", "Nothing in the ontology covers this question. Tell the user what data would be needed."
        elif missing:
            verdict, advice = "partially_answerable", (
                f"No Term covers: {', '.join(missing)}. Do not substitute a similar measure; tell the user what is missing "
                "and offer what can be answered, or search again with other words first."
            )
        else:
            verdict, advice = "uncertain", f"Weak matches for: {', '.join(weak)}. Check them with get_term or search_ontology before writing SQL."
        # Every entity having a Term is not enough: the Terms' tables must also be linked.
        links = self._entity_links(ds, results)
        unlinked = [x for x in links if x["state"] in ("only_through_shared_parent", "not_linked")]
        if unlinked and verdict == "answerable":
            verdict = "uncertain"
            advice = " ".join(x["note"] for x in unlinked) + " " + advice
        # Meeting at a table the question names (counts per company) keeps the verdict; say how to count.
        per_parent = [x["note"] for x in links if x["state"] == "through_parent_in_question"]
        if per_parent:
            advice = " ".join(per_parent) + " " + advice
        concepts = sorted({
            m["name"] for r in results if r["state"] == "covered" for m in r["matches"][:1]
            if m["kind"] == "term" and m.get("term_kind") == "concept"
        })
        if concepts:
            advice += (
                f" Concepts matched ({', '.join(concepts)}): answer 'what is / what do I know about' questions from "
                "get_term (definition, body, relations, sources) rather than SQL."
            )
        return {
            "datasource": ds["name"],
            "question": question,
            "coverage": coverage,
            "verdict": verdict,
            "entities": results,
            "links": links,
            "next_step": advice,
            "entity_rules": None if raw_entities else guidance.ENTITY_RULES,
        }

    def _check_answerable_multi(
        self,
        question: str,
        *,
        entities: list[str] | None,
        datasource: str,
        principal: str | None,
    ) -> dict[str, Any]:
        datasources = self._resolve_multi_datasources("check_answerable", datasource, principal=principal)
        for ds in datasources:
            if self.knowledge.is_knowledge(ds):
                self.knowledge.index.sync()
        raw_entities = entities
        if not entities:
            from .naming import QUESTION_WORDS, tokens

            entities = [t for t in dict.fromkeys(tokens(question)) if t not in QUESTION_WORDS][:6]
        docs_by_id = {ds["id"]: self._docs(ds) for ds in datasources}
        budgets_by_id = {ds["id"]: [self._value_budget(ds, VALUE_PROBE_BUDGET)] for ds in datasources}
        state_rank = {
            "covered": 5,
            "covered_via_glossary": 4,
            "covered_by_value": 3,
            "weak": 2,
            "unmodeled_table": 2,
            "not_covered": 0,
        }
        results: list[dict[str, Any]] = []
        covered = 0.0
        for ent in entities:
            best_ds: dict[str, Any] | None = None
            best_entry: dict[str, Any] | None = None
            best_weight = 0.0
            best_key = (-1, -1.0, 0)
            for idx, ds in enumerate(datasources):
                entry, weight = self._probe_entity_in_datasource(
                    ds, ent, docs_by_id[ds["id"]], budgets_by_id[ds["id"]]
                )
                top_score = max((float(m.get("score") or 0.0) for m in entry.get("matches") or []), default=0.0)
                rank_key = (state_rank.get(entry["state"], 0), top_score, -idx)
                if rank_key > best_key:
                    best_key = rank_key
                    best_ds = ds
                    best_entry = entry
                    best_weight = weight
            assert best_entry is not None and best_ds is not None
            matched_ds_name = best_ds["name"] if best_entry["state"] != "not_covered" else None
            best_entry["datasource"] = matched_ds_name
            if matched_ds_name:
                best_entry["matches"] = [{**m, "datasource": matched_ds_name} for m in best_entry.get("matches") or []]
                if "value_matches" in best_entry:
                    best_entry["value_matches"] = [
                        {**vm, "datasource": matched_ds_name} for vm in best_entry["value_matches"]
                    ]
            covered += best_weight
            results.append(best_entry)

        coverage = round(covered / len(entities), 2) if entities else 0.0
        missing = [r["entity"] for r in results if r["state"] == "not_covered"]
        weak = [r["entity"] for r in results if r["state"] in ("weak", "unmodeled_table")]
        if not missing and not weak:
            verdict, advice = "answerable", (
                f"Call get_query_context(terms=[...], datasource={datasource.strip()!r}) with matched 'datasource.Term' names. "
                "Entities covered by value are filter literals: use the exact stored values shown in value_matches."
            )
        elif missing and len(missing) == len(entities):
            verdict, advice = "not_answerable", "Nothing in the selected ontologies covers this question. Tell the user what data would be needed."
        elif missing:
            verdict, advice = "partially_answerable", (
                f"No Term covers: {', '.join(missing)}. Do not substitute a similar measure; tell the user what is missing "
                "and offer what can be answered, or search again with other words first."
            )
        else:
            verdict, advice = "uncertain", f"Weak matches for: {', '.join(weak)}. Check them with get_term or search_ontology before writing SQL."

        by_ds_name = {ds["name"]: ds for ds in datasources}
        grouped_results: dict[str, list[dict[str, Any]]] = defaultdict(list)
        matched_tables: list[tuple[dict[str, Any], dict[str, Any], str]] = []
        seen_table_ids: set[str] = set()
        for r in results:
            ds_name = r.get("datasource")
            if not ds_name or ds_name not in by_ds_name:
                continue
            ds = by_ds_name[ds_name]
            grouped_results[ds_name].append(r)
            tbl, term_label = self._matched_entity_table(ds, r)
            if tbl is not None and tbl["id"] not in seen_table_ids:
                seen_table_ids.add(tbl["id"])
                matched_tables.append((ds, tbl, term_label))

        links: list[dict[str, Any]] = []
        for ds_name, ds_results in grouped_results.items():
            if len(ds_results) >= 2:
                for lnk in self._entity_links(by_ds_name[ds_name], ds_results):
                    links.append({**lnk, "datasource": ds_name})

        unlinked = [x for x in links if x["state"] in ("only_through_shared_parent", "not_linked")]
        if unlinked and verdict == "answerable":
            verdict = "uncertain"
            advice = " ".join(x["note"] for x in unlinked) + " " + advice
        per_parent = [x["note"] for x in links if x["state"] == "through_parent_in_question"]
        if per_parent:
            advice = " ".join(per_parent) + " " + advice

        distinct_matched_ds = list(dict.fromkeys(r["datasource"] for r in results if r.get("datasource")))
        if len(distinct_matched_ds) >= 2:
            cross_candidates = self._discover_cross_source_joins(
                [(ds, tbl) for ds, tbl, _term in matched_tables]
            )
            if cross_candidates:
                hints = [c["on"] for c in cross_candidates[:4]]
                note = (
                    f"Matched entities span datasources ({', '.join(distinct_matched_ds)}). "
                    f"Qualify tables as datasource.table in one SQLite query; candidate join key(s): {'; '.join(hints)}."
                )
                links.append({
                    "between": distinct_matched_ds,
                    "state": "cross_source",
                    "candidates": cross_candidates,
                    "note": note,
                })
                advice = note + " " + advice
            else:
                note = (
                    f"Matched entities span datasources ({', '.join(distinct_matched_ds)}), "
                    "and no obvious shared join key was detected automatically; inspect columns in get_query_context before joining."
                )
                links.append({
                    "between": distinct_matched_ds,
                    "state": "cross_source_unlinked",
                    "candidates": [],
                    "note": note,
                })
                if verdict == "answerable":
                    verdict = "uncertain"
                advice = note + " " + advice

        concepts = sorted({
            f"{r['datasource']}.{m['name']}"
            for r in results
            if r["state"] == "covered" and r.get("datasource")
            for m in r["matches"][:1]
            if m["kind"] == "term" and m.get("term_kind") == "concept"
        })
        if concepts:
            advice += (
                f" Concepts matched ({', '.join(concepts)}): answer 'what is / what do I know about' questions from "
                "get_term (definition, body, relations, sources) rather than SQL."
            )
        return {
            "datasource": datasource.strip(),
            "datasources": [d["name"] for d in datasources],
            "question": question,
            "coverage": coverage,
            "verdict": verdict,
            "entities": results,
            "links": links,
            "next_step": advice,
            "entity_rules": None if raw_entities else guidance.ENTITY_RULES,
        }

    def _matched_entity_table(
        self, ds: dict[str, Any], entry: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        ref = None
        if entry["state"] in ("covered", "covered_via_glossary") and entry.get("matches"):
            top = entry["matches"][0]
            if top["kind"] == "table":
                try:
                    tbl = self.table_ref(ds, top["name"])
                    return tbl, tbl["name"]
                except OntologyError:
                    return None, ""
            ref = top["name"] if top["kind"] == "term" else top.get("term")
        elif entry["state"] == "covered_by_value" and entry.get("value_matches"):
            ref = entry["value_matches"][0].get("term")
        elif entry["state"] == "unmodeled_table" and entry.get("matches"):
            try:
                tbl = self.table_ref(ds, entry["matches"][0]["name"])
                return tbl, tbl["name"]
            except OntologyError:
                return None, ""
        if not ref:
            return None, ""
        try:
            term = self.term_ref(ds, ref)
        except OntologyError:
            return None, ""
        tid = term.get("primary_table_id")
        if not tid:
            return None, term["name"]
        return self.store.table(tid), term["name"]

    def _column_sample_set(self, ds: dict[str, Any], table_name: str, col: dict[str, Any]) -> set[str]:
        if col.get("pii"):
            return set()
        raw = col.get("sample_values")
        if isinstance(raw, list) and raw:
            return {str(v).strip().casefold() for v in raw if v is not None}
        path = cross_source._sqlite_file(self, ds, raise_on_missing_cred=False)
        if path is None:
            return set()
        try:
            uri = "file:" + urllib.parse.quote(str(path), safe="/:") + "?mode=ro"
            con = sqlite3.connect(uri, uri=True)
            try:
                qt = '"' + table_name.replace('"', '""') + '"'
                qc = '"' + str(col["name"]).replace('"', '""') + '"'
                rows = con.execute(
                    f"SELECT DISTINCT {qc} FROM {qt} WHERE {qc} IS NOT NULL LIMIT 50"
                ).fetchall()
                return {str(r[0]).strip().casefold() for r in rows if r and r[0] is not None}
            finally:
                con.close()
        except Exception:  # noqa: BLE001
            return set()

    def _is_column_unique(self, ds: dict[str, Any], tbl: dict[str, Any], col: dict[str, Any]) -> bool:
        if col.get("is_unique"):
            return True
        if _single_pk_column(tbl) == col["name"].casefold():
            return True
        if self.knowledge.is_knowledge(ds):
            for t in self.store.terms(ds["id"]):
                spec = t.get("spec") or {}
                keys = spec.get("keys") or []
                if t.get("primary_table_id") == tbl["id"] and len(keys) == 1 and str(keys[0]).casefold() == col["name"].casefold():
                    # Only unique across all rows if there are no retired duplicates yet.
                    counts = self.knowledge.history_counts(ds, [tbl["name"]]).get(tbl["name"])
                    if counts is None or not counts.retired:
                        return True
        return False

    def _discover_cross_source_joins(
        self,
        tables_with_ds: list[tuple[dict[str, Any], dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        """Deterministic cross-datasource join candidates ranked by key stem, type compatibility and value overlap."""
        from .naming import compact_singular

        def key_stem(tbl_name: str, col_name: str) -> tuple[str, bool]:
            base = id_base(col_name)
            if base == "":
                return compact_singular(tbl_name), True
            if base is not None:
                return compact_singular(base), True
            return compact_singular(col_name), False

        candidates: list[tuple[tuple[int, int, int, float, int], dict[str, Any]]] = []
        for i, (ds_a, tbl_a) in enumerate(tables_with_ds):
            cols_a = [c for c in self.store.columns(tbl_a["id"]) if not c["name"].startswith("_")]
            for ds_b, tbl_b in tables_with_ds[i + 1 :]:
                if ds_a["id"] == ds_b["id"]:
                    continue
                cols_b = [c for c in self.store.columns(tbl_b["id"]) if not c["name"].startswith("_")]
                pair_hits: list[tuple[tuple[int, int, int, float, int], dict[str, Any]]] = []
                for ca in cols_a:
                    if ca.get("pii"):
                        continue
                    stem_a, id_like_a = key_stem(tbl_a["name"], ca["name"])
                    bare_a = id_base(ca["name"]) == ""
                    for cb in cols_b:
                        if cb.get("pii"):
                            continue
                        stem_b, id_like_b = key_stem(tbl_b["name"], cb["name"])
                        bare_b = id_base(cb["name"]) == ""
                        exact_name = ca["name"].casefold() == cb["name"].casefold() and not (bare_a and bare_b and stem_a != stem_b)
                        stem_match = bool(stem_a and stem_a == stem_b and (id_like_a or id_like_b or exact_name))
                        if bare_a and bare_b and stem_a != stem_b:
                            continue

                        a_coarse = _coarse_type(ca.get("data_type"))
                        b_coarse = _coarse_type(cb.get("data_type"))
                        a_num = a_coarse in ("BIGINT", "DOUBLE", "BOOLEAN")
                        b_num = b_coarse in ("BIGINT", "DOUBLE", "BOOLEAN")
                        type_compatible = a_num == b_num

                        sa = self._column_sample_set(ds_a, tbl_a["name"], ca)
                        sb = self._column_sample_set(ds_b, tbl_b["name"], cb)
                        overlap: float | None = None
                        if sa and sb:
                            overlap = round(len(sa & sb) / min(len(sa), len(sb)), 2)

                        high_value_match = (
                            not exact_name
                            and not stem_match
                            and type_compatible
                            and a_coarse == "TEXT"
                            and overlap is not None
                            and overlap >= 0.5
                            and min(len(sa), len(sb)) >= 2
                        )
                        if not (exact_name or stem_match or high_value_match):
                            continue
                        # Drop non-key same-named measure/date columns (e.g. amount = amount) that don't overlap as keys.
                        if not id_like_a and not id_like_b and a_coarse in ("DOUBLE", "TIMESTAMP", "DATE"):
                            continue

                        left_ref = f"{ds_a['name']}.{tbl_a['name']}.{ca['name']}"
                        right_ref = f"{ds_b['name']}.{tbl_b['name']}.{cb['name']}"
                        a_unique = self._is_column_unique(ds_a, tbl_a, ca)
                        b_unique = self._is_column_unique(ds_b, tbl_b, cb)
                        if a_unique and b_unique:
                            cardinality = "one_to_one"
                        elif a_unique and not b_unique:
                            cardinality = "one_to_many"
                        elif not a_unique and b_unique:
                            cardinality = "many_to_one"
                        else:
                            cardinality = "many_to_many"

                        cautions: list[str] = []
                        if not type_compatible:
                            cautions.append(
                                f"Key format differs: {left_ref} is {ca.get('data_type') or 'unknown'} and "
                                f"{right_ref} is {cb.get('data_type') or 'unknown'}; cast or format both sides before joining."
                            )
                        elif overlap is not None and overlap < 0.05:
                            cautions.append(
                                f"Sampled values of {left_ref} and {right_ref} barely overlap ({overlap:.0%}); confirm code formats match."
                            )

                        if cardinality == "one_to_many":
                            cautions.append(
                                f"Fan-out caution: {ds_a['name']}.{tbl_a['name']} rows repeat for each matching "
                                f"{ds_b['name']}.{tbl_b['name']} row; aggregate {ds_b['name']}.{tbl_b['name']} first before summing {ds_a['name']}.{tbl_a['name']}."
                            )
                        elif cardinality == "many_to_one":
                            cautions.append(
                                f"Fan-out caution: {ds_b['name']}.{tbl_b['name']} rows repeat for each matching "
                                f"{ds_a['name']}.{tbl_a['name']} row; aggregate {ds_a['name']}.{tbl_a['name']} first before summing {ds_b['name']}.{tbl_b['name']}."
                            )
                        elif cardinality == "many_to_many":
                            cautions.append(
                                f"Fan-out caution: neither {left_ref} nor {right_ref} is unique; aggregate by the join key in a CTE/subquery before joining."
                            )

                        score_key = (
                            1 if (exact_name and (id_like_a or id_like_b or a_unique or b_unique)) else 0,
                            1 if (exact_name or stem_match) else 0,
                            1 if type_compatible else 0,
                            overlap if overlap is not None else 0.25,
                            1 if (a_unique or b_unique) else 0,
                        )
                        pair_hits.append((
                            score_key,
                            {
                                "left": left_ref,
                                "right": right_ref,
                                "on": f"{left_ref} = {right_ref}",
                                "type_compatible": type_compatible,
                                "sample_overlap": overlap,
                                "cardinality": cardinality,
                                "cautions": cautions,
                            },
                        ))
                pair_hits.sort(key=lambda item: item[0], reverse=True)
                candidates.extend(pair_hits[:2])
        candidates.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in candidates]

    def _glossary_targets(self, ds: dict[str, Any], definition: str, docs) -> list[dict[str, Any]]:
        """What a glossary definition points at in the semantic model.

        A definition that names a Term, attribute or SQL attribute ("Order Line › Revenue") points at
        it; the longest name wins, so an attribute beats its Term. Otherwise the definition is
        searched like a phrase.
        """
        text = definition.casefold()
        named = [d for d in docs if d.kind in ("term", "attribute", "sql_attribute") and d.title and d.title.casefold() in text]
        if named:
            named.sort(key=lambda d: -len(d.title))
            return [{**d.payload, "kind": d.kind, "id": d.id, "name": d.title, "score": 1.0} for d in named[:3]]
        hits = self._search(ds, definition, kinds=["term", "attribute", "sql_attribute"], limit=3, docs=docs, strict=True)
        return [h for h in hits if h["score"] >= 0.35]

    def _entity_links(self, ds: dict[str, Any], results: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """How the tables behind the matched entities connect.

        linked: a path that ties rows to rows. through_parent_in_question: they meet only at a table
        another entity of the question maps to (companies, for counts per company), which is how
        such a question is grouped. only_through_shared_parent: they meet only at a table the
        question does not name. not_linked: no path at all.
        """
        tables: dict[str, dict[str, Any]] = {}
        for r in results:
            ref = None
            if r["state"] in ("covered", "covered_via_glossary") and r["matches"]:
                top = r["matches"][0]
                ref = top["name"] if top["kind"] == "term" else top.get("term")
            elif r["state"] == "covered_by_value" and r.get("value_matches"):
                ref = r["value_matches"][0].get("term")
            if not ref:
                continue
            try:
                term = self.term_ref(ds, ref)
            except OntologyError:
                continue
            tid = term.get("primary_table_id")
            if tid and tid not in tables:
                tables[tid] = {"term": term["name"], "entity": r["entity"]}
        if len(tables) < 2:
            return []
        g = self._graph(ds)
        ids = list(tables)
        links = []
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                ta, tb = tables[a]["term"], tables[b]["term"]
                linked = g.linked_path(a, b)
                if linked is not None:
                    links.append({"between": [ta, tb], "state": "linked", "path": [h["on"] for h in linked]})
                    continue
                # Both reach a table another entity of the question maps to (counts per company).
                parent = next(
                    (p for p in ids if p not in (a, b) and g.linked_path(a, p) is not None and g.linked_path(b, p) is not None),
                    None,
                )
                hops = g.path(a, b)
                if hops is None and parent is None:
                    links.append({
                        "between": [ta, tb],
                        "state": "not_linked",
                        "note": f"No chain of relationships links {ta} and {tb}: they cannot be combined row by row. "
                        "Answer each part on its own, or tell the user the data does not link them.",
                    })
                    continue
                if parent is not None:
                    through = tables[parent]["term"]
                    links.append({
                        "between": [ta, tb],
                        "state": "through_parent_in_question",
                        "through": through,
                        "note": f"{ta} and {tb} meet only at {through}, which the question also names: count or sum "
                        f"each per {through} in its own subquery or CTE, then join the results on {through}. Joining "
                        f"{ta} and {tb} rows to each other directly repeats them and does not say which belongs to which.",
                    })
                    continue
                shared = shared_parents(hops)
                if shared:
                    through = shared[0]["parent"]
                    links.append({
                        "between": [ta, tb],
                        "state": "only_through_shared_parent",
                        "through": through,
                        "path": [h["on"] for h in hops],
                        "note": f"{ta} and {tb} meet only at {through}: the path pairs every {ta} row with every "
                        f"{tb} row of the same {through} row. That fits a question about pairs or a grouping by one side, "
                        f"but nothing says which {ta} row became or belongs to which {tb} row. If the question needs "
                        "that, add a condition that ties the two rows (for example the same person) or say the data "
                        "has no such link.",
                    })
                else:
                    links.append({"between": [ta, tb], "state": "linked", "path": [h["on"] for h in hops]})
        return links

    def _value_hits(self, ds: dict[str, Any], phrase: str, budget: list[int]) -> list[dict[str, Any]]:
        """Text columns of modeled Terms whose stored values contain every word of *phrase*."""
        import re

        from .naming import STOPWORDS

        words = [w for w in re.findall(r"\w+", phrase.casefold()) if len(w) >= 2 and w not in STOPWORDS]
        if not words or len(words) > 8:
            return []
        dialect = self.dialect(ds)
        found: list[dict[str, Any]] = []
        candidates = []
        for a in self.store.attributes_for_datasource(ds["id"]):
            dtype = (a.get("data_type") or "").lower()
            if a.get("pii") or a.get("format") or id_base(a["column_name"]) is not None:
                continue
            if not any(k in dtype for k in ("char", "text", "string", "clob", "enum")) and dtype:
                continue
            candidates.append(a)
        # Cheap pass over stored samples first, then live probes.
        for a in candidates:
            samples = a.get("sample_values") if isinstance(a.get("sample_values"), list) else []
            matched = [v for v in samples if isinstance(v, str) and all(w in v.casefold() for w in words)]
            if matched:
                found.append({"term": a["term_name"], "attribute": a["display_name"], "column": f"{a['table_name']}.{a['column_name']}", "values": matched[:3]})
        if found:
            return found[:3]
        candidates.sort(key=lambda a: (0 if a.get("value_set_complete") else 1, 0 if "name" in a["column_name"].lower() else 1))
        # The local value index answers without a round trip; the remote probe is what is left for
        # columns whose values are not indexed, or for a catalog too old to trust.
        indexed = self._value_index_fresh(ds)
        if indexed:
            found = self._local_value_hits(ds, candidates, words)
            if found:
                return found[:3]
        for a in candidates:
            if indexed and a.get("value_index_complete") and self._column_index_fresh(ds, a):
                continue  # every value it holds was in the index, and none of them matched
            if budget[0] <= 0 or len(found) >= 3:
                break
            budget[0] -= 1
            col = exp.column(exp.to_identifier(a["column_name"], quoted=True))
            cond = None
            for w in words:
                like = exp.Like(this=exp.Lower(this=exp.cast(col.copy(), "TEXT")), expression=exp.Literal.string(f"%{w}%"))
                cond = like if cond is None else exp.and_(cond, like)
            q = exp.select(col).distinct().from_(qtable(a.get("schema_name") or None, a["table_name"])).where(cond).limit(3)
            try:
                rows = self._run(ds, q.sql(dialect=dialect), max_rows=3)
            except Exception:  # noqa: BLE001
                continue
            if rows:
                found.append({"term": a["term_name"], "attribute": a["display_name"], "column": f"{a['table_name']}.{a['column_name']}", "values": [r[0] for r in rows]})
        return found

    def _value_budget(self, ds: dict[str, Any], small: int) -> int:
        """The remote probes one question may send here.

        The small budget assumes the local index can answer for the catalog as it stands: some
        column is indexed, and no table was profiled past its age. Otherwise the question gets the
        budget this path had before the index existed, so an old store or a filtered scan does not
        answer worse than it used to.
        """
        cutoff = (datetime.now(UTC) - timedelta(days=self.settings.value_index_max_age_days)).replace(
            microsecond=0
        ).isoformat()
        counts = self.store.one(
            """
            SELECT
                SUM(CASE WHEN c.value_index_complete = 1 AND COALESCE(t.profiled_at, d.scanned_at) >= ?
                         THEN 1 ELSE 0 END) AS usable,
                SUM(CASE WHEN COALESCE(t.profiled_at, d.scanned_at) IS NULL
                          OR COALESCE(t.profiled_at, d.scanned_at) < ? THEN 1 ELSE 0 END) AS stale
            FROM catalog_column c
            JOIN catalog_table t ON t.id = c.table_id
            JOIN datasource d ON d.id = t.datasource_id
            WHERE t.datasource_id = ?
            """,
            (cutoff, cutoff, ds["id"]),
        )
        usable = (counts or {}).get("usable") or 0
        stale = (counts or {}).get("stale") or 0
        return small if usable and not stale else self._remote_only_budget(small)

    def _remote_only_budget(self, small: int) -> int:
        return SEARCH_REMOTE_ONLY_BUDGET if small == SEARCH_VALUE_BUDGET else REMOTE_ONLY_BUDGET

    def _fresh_since(self, stamp: Any) -> bool:
        if not stamp:
            return False
        try:
            when = datetime.fromisoformat(str(stamp))
        except ValueError:
            return False
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return (datetime.now(UTC) - when).total_seconds() <= self.settings.value_index_max_age_days * 86400

    def _value_index_fresh(self, ds: dict[str, Any]) -> bool:
        """Whether the catalog is young enough for the local value index to be trusted."""
        return self._fresh_since(ds.get("scanned_at"))

    def _column_index_fresh(self, ds: dict[str, Any], attribute: dict[str, Any]) -> bool:
        """A filtered scan profiles some tables and not others, so the table's own stamp wins."""
        return self._fresh_since(attribute.get("table_profiled_at") or ds.get("scanned_at"))

    def _local_value_hits(
        self, ds: dict[str, Any], candidates: list[dict[str, Any]], words: list[str]
    ) -> list[dict[str, Any]]:
        """The candidates whose indexed values contain every word, in candidate order."""
        usable = [
            a["column_id"]
            for a in candidates
            if a.get("value_index_complete") and self._column_index_fresh(ds, a)
        ]
        if not usable:
            return []
        indexed = self.store.column_values(usable)
        found: list[dict[str, Any]] = []
        for a in candidates:
            stored = indexed.get(a["column_id"]) or []
            matched = [v for v in stored if isinstance(v, str) and all(w in v.casefold() for w in words)]
            if not matched:
                continue
            found.append(
                {"term": a["term_name"], "attribute": a["display_name"],
                 "column": f"{a['table_name']}.{a['column_name']}", "values": matched[:3]}
            )
            if len(found) >= 3:
                break
        return found

    def get_query_context(
        self,
        terms: list[str],
        question: str | None = None,
        datasource: str | None = None,
        authorized: bool = False,
        *,
        principal: str | None = None,
    ) -> dict[str, Any]:
        if self._is_multi_datasource_spec(datasource):
            return self._get_query_context_multi(
                terms,
                question=question,
                datasource=str(datasource),
                authorized=authorized,
                principal=principal,
            )
        ds = self._authorize_ds("get_query_context", datasource, principal=principal)
        if self.knowledge.is_knowledge(ds):
            self.knowledge.index.sync()
        dialect = self.dialect(ds)
        resolved, unresolved = [], []
        for ref in terms:
            try:
                resolved.append(self.term_ref(ds, ref))
            except OntologyError as exc:
                unresolved.append(str(exc))
        if not resolved:
            raise OntologyError("None of the Terms resolved. " + " ".join(unresolved))
        seen_ids: set[str] = set()
        term_views = []
        table_ids: list[str] = []
        queried_tables: dict[str, dict[str, Any]] = {}
        context_warnings: list[str] = []
        for t in resolved:
            if t["id"] in seen_ids:
                continue
            seen_ids.add(t["id"])
            view = self.get_term(t["id"], datasource=ds["name"], principal=principal)
            view.pop("related_terms", None)
            view.pop("id", None)
            if self.knowledge.is_knowledge(ds) and view.get("relations"):
                disputed_rels = [r for r in view["relations"] if r.get("status") == "disputed"]
                if disputed_rels:
                    context_warnings.append(
                        f"Term '{view['name']}' has {len(disputed_rels)} disputed relation(s); review before relying on them or pass authorized=true."
                    )
                if authorized:
                    view["relations"] = [r for r in view["relations"] if r.get("status") == "authorized"]
            for key in ("note", "certified_at", "synonyms", "relations", "sql_attributes", "sources"):
                if not view.get(key):
                    view.pop(key, None)
            if view.get("kind") == "entity":
                view.pop("kind")
            if t.get("primary_table_id"):
                tbl = self.store.table(t["primary_table_id"])
                view["qualified_table"] = self._qualified(ds, tbl)
                if tbl:
                    queried_tables[tbl["name"]] = view
                if t["primary_table_id"] not in table_ids:
                    table_ids.append(t["primary_table_id"])
            term_views.append(view)

        if self.knowledge.is_knowledge(ds) and queried_tables:
            for d in self.knowledge.disputed_summary(ds, list(queried_tables)):
                v = queried_tables.get(d["table"])
                if v is not None:
                    v["disputed_records"] = d["disputed_count"]
                    v["open_conflicts"] = d["open_conflicts"]
                context_warnings.append(
                    f"Entity '{d['entity']}' ({d['table']}) has {d['disputed_count']} disputed record(s) "
                    f"({d['open_conflicts']} open conflict(s)); review with list_conflicts or filter with _status = 'authorized' (or run_sql(..., authorized=true))."
                )
            retired = []
            for name, h in self.knowledge.history_counts(ds, list(queried_tables)).items():
                v = queried_tables.get(name)
                if v is None or not h.retired:
                    continue
                if h.superseded:
                    v["superseded_records"] = h.superseded
                if h.retracted:
                    v["retracted_records"] = h.retracted
                retired.append(f"{name} ({h.superseded} superseded, {h.retracted} retracted)")
            if retired and not authorized:
                context_warnings.append(
                    "Old versions and withdrawn facts stay in their tables: " + ", ".join(retired) + ". "
                    "For what is true now, add _status NOT IN ('superseded', 'retracted') for each of these tables, "
                    "or pass current=true to run_sql."
                )

        g = self._graph(ds)
        hops, unreachable = g.connect(table_ids)
        role_notes = []
        for hop in hops:
            ids = [k for k, v in g.tables.items() if _label(v["schema_name"], v["name"]) in (hop["from"], hop["to"])]
            if len(ids) == 2:
                alts = [x for x in g.alternatives(ids[0], ids[1]) if x["relationship_id"] != hop["relationship_id"]]
                if alts:
                    role_notes.append(f"{hop['on']} is the default; other roles: " + "; ".join(f"{x['on']} ({x['role']})" for x in alts))

        examples = []
        all_examples = self.store.examples(ds["id"])
        if question and all_examples:
            ex_docs = [d for d in self._docs(ds) if d.kind == "example"]
            for hit in self._search(ds, question, kinds=["example"], limit=3, docs=ex_docs):
                if hit["score"] >= 0.35:
                    examples.append({"question": hit["name"], "sql": hit["sql"], "score": hit["score"]})
        if len(examples) < 3:
            names = {g.tables[tid]["name"].casefold() for tid in table_ids}
            for e in all_examples:
                if any(n in e["sql"].casefold() for n in names) and all(x["question"] != e["question"] for x in examples):
                    examples.append({"question": e["question"], "sql": e["sql"]})
                if len(examples) >= 3:
                    break
        glossary = self.store.glossary(ds["id"])
        out: dict[str, Any] = {
            "datasource": ds["name"],
            "dialect": dialect or ds.get("dialect"),
            "terms": term_views,
            "join_path": {
                "hops": hops,
                "join_sql": self._render_join(ds, hops),
                "role_notes": role_notes,
                "shared_parent_notes": [_shared_parent_note(s) for s in shared_parents(hops)],
                "unreachable_terms": [g.tables[t]["name"] for t in unreachable],
            },
            "verified_examples": examples,
            "glossary": [{"name": x["name"], "definition": x["definition"]} for x in glossary[:30]],
            "unresolved": unresolved,
            "sql_rules": guidance.SQL_RULES,
            "answer_checklist": guidance.ANSWER_CHECKLIST,
            "next_step": "Write the SQL, check literals with lookup_values if unsure, then validate_sql and run_sql.",
        }
        same = _attributes_in_several_tables(term_views)
        if same:
            out["same_attribute_in_several_tables"] = same
        similar = self._similar_tables(ds, table_ids)
        if similar:
            out["similar_tables"] = similar
        families = self._table_families(ds, table_ids)
        if families:
            out["table_families"] = families
        if context_warnings:
            out["warnings"] = list(dict.fromkeys(context_warnings))
        if authorized:
            out["authorized_only"] = True
            out["sql_rules"] = (
                out["sql_rules"]
                + "\n- Authorized-only mode is active: filter knowledge entity tables with _status = 'authorized' (or call run_sql with authorized=true)."
            )
        for view in term_views:  # one line per column: the same facts as get_term, a third shorter
            view["columns"] = [_column_line(a) for a in view.pop("attributes", [])]
        return out

    def _get_query_context_multi(
        self,
        terms: list[str],
        *,
        question: str | None,
        datasource: str,
        authorized: bool,
        principal: str | None,
    ) -> dict[str, Any]:
        datasources = self._resolve_multi_datasources("get_query_context", datasource, principal=principal)
        by_key = {ds["name"].casefold(): ds for ds in datasources}
        for ds in datasources:
            if self.knowledge.is_knowledge(ds):
                self.knowledge.index.sync()

        resolved: list[tuple[dict[str, Any], dict[str, Any]]] = []
        unresolved: list[str] = []
        terms_by_ds = {ds["id"]: self.store.terms(ds["id"]) for ds in datasources}

        for raw_ref in terms:
            ref = (raw_ref or "").strip()
            if not ref:
                continue
            if "." in ref:
                prefix, rest = ref.split(".", 1)
                target_ds = by_key.get(prefix.strip().casefold())
                if target_ds is not None and rest.strip():
                    try:
                        resolved.append((target_ds, self.term_ref(target_ds, rest.strip())))
                    except OntologyError as exc:
                        unresolved.append(f"{target_ds['name']}: {exc}")
                    continue
            matches: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for ds in datasources:
                hit = find_term(terms_by_ds[ds["id"]], ref)
                if hit is not None:
                    matches.append((ds, hit))
            if len(matches) == 1:
                resolved.append(matches[0])
            elif len(matches) > 1:
                listed = ", ".join(f"{d['name']}.{t['name']}" for d, t in matches)
                unresolved.append(
                    f"Term {ref!r} exists in multiple datasources ({listed}); qualify it as 'datasource.Term'."
                )
            else:
                suggestions: list[str] = []
                for ds in datasources:
                    for h in self._search(ds, ref, kinds=["term"], limit=2):
                        suggestions.append(f"{ds['name']}.{h['name']}")
                hint = f" Closest Terms: {', '.join(suggestions[:5])}." if suggestions else ""
                unresolved.append(f"No Term named {ref!r}.{hint}")

        if not resolved:
            raise OntologyError("None of the Terms resolved. " + " ".join(unresolved))

        seen_ids: set[str] = set()
        term_views: list[dict[str, Any]] = []
        table_ids_by_ds: dict[str, list[str]] = defaultdict(list)
        tables_with_ds: list[tuple[dict[str, Any], dict[str, Any]]] = []
        knowledge_queried_tables: dict[str, tuple[dict[str, Any], dict[str, dict[str, Any]]]] = {}
        context_warnings: list[str] = []

        for ds, t in resolved:
            if t["id"] in seen_ids:
                continue
            seen_ids.add(t["id"])
            view = self.get_term(t["id"], datasource=ds["name"], principal=principal)
            view.pop("related_terms", None)
            view.pop("id", None)
            view["datasource"] = ds["name"]
            if self.knowledge.is_knowledge(ds) and view.get("relations"):
                disputed_rels = [r for r in view["relations"] if r.get("status") == "disputed"]
                if disputed_rels:
                    context_warnings.append(
                        f"Term '{ds['name']}.{view['name']}' has {len(disputed_rels)} disputed relation(s); review before relying on them or pass authorized=true."
                    )
                if authorized:
                    view["relations"] = [r for r in view["relations"] if r.get("status") == "authorized"]
            for key in ("note", "certified_at", "synonyms", "relations", "sql_attributes", "sources"):
                if not view.get(key):
                    view.pop(key, None)
            if view.get("kind") == "entity":
                view.pop("kind")
            if t.get("primary_table_id"):
                tbl = self.store.table(t["primary_table_id"])
                if tbl is not None:
                    view["qualified_table"] = f"{ds['name']}.{tbl['name']}"
                    if tbl["id"] not in table_ids_by_ds[ds["id"]]:
                        table_ids_by_ds[ds["id"]].append(tbl["id"])
                        tables_with_ds.append((ds, tbl))
                    if self.knowledge.is_knowledge(ds):
                        _, qmap = knowledge_queried_tables.setdefault(ds["id"], (ds, {}))
                        qmap[tbl["name"]] = view
            term_views.append(view)

        for kds, queried_tables in knowledge_queried_tables.values():
            for d in self.knowledge.disputed_summary(kds, list(queried_tables)):
                v = queried_tables.get(d["table"])
                if v is not None:
                    v["disputed_records"] = d["disputed_count"]
                    v["open_conflicts"] = d["open_conflicts"]
                context_warnings.append(
                    f"Entity '{d['entity']}' ({kds['name']}.{d['table']}) has {d['disputed_count']} disputed record(s) "
                    f"({d['open_conflicts']} open conflict(s)); review with list_conflicts or filter with _status = 'authorized' (or run_sql(..., authorized=true))."
                )
            retired = []
            for name, h in self.knowledge.history_counts(kds, list(queried_tables)).items():
                v = queried_tables.get(name)
                if v is None or not h.retired:
                    continue
                if h.superseded:
                    v["superseded_records"] = h.superseded
                if h.retracted:
                    v["retracted_records"] = h.retracted
                retired.append(f"{kds['name']}.{name} ({h.superseded} superseded, {h.retracted} retracted)")
            if retired and not authorized:
                context_warnings.append(
                    "Old versions and withdrawn facts stay in their tables: " + ", ".join(retired) + ". "
                    "For what is true now, add _status NOT IN ('superseded', 'retracted') for each of these tables, "
                    "or pass current=true to run_sql."
                )

        all_hops: list[dict[str, Any]] = []
        all_role_notes: list[str] = []
        all_shared_notes: list[str] = []
        all_unreachable: list[str] = []
        by_datasource_paths: dict[str, dict[str, Any]] = {}
        for ds in datasources:
            tids = table_ids_by_ds.get(ds["id"]) or []
            if not tids:
                continue
            g = self._graph(ds)
            hops, unreachable = g.connect(tids)
            ds_role_notes: list[str] = []
            qualified_hops: list[dict[str, Any]] = []
            for hop in hops:
                ids = [k for k, v in g.tables.items() if _label(v["schema_name"], v["name"]) in (hop["from"], hop["to"])]
                if len(ids) == 2:
                    alts = [x for x in g.alternatives(ids[0], ids[1]) if x["relationship_id"] != hop["relationship_id"]]
                    if alts:
                        note = f"{ds['name']}: {hop['on']} is the default; other roles: " + "; ".join(
                            f"{x['on']} ({x['role']})" for x in alts
                        )
                        ds_role_notes.append(note)
                        all_role_notes.append(note)
                qhop = {**hop, "datasource": ds["name"]}
                qualified_hops.append(qhop)
                all_hops.append(qhop)
            ds_shared = [_shared_parent_note(s) for s in shared_parents(hops)]
            all_shared_notes.extend(ds_shared)
            ds_unreach = [f"{ds['name']}.{g.tables[tid]['name']}" for tid in unreachable]
            all_unreachable.extend(ds_unreach)
            by_datasource_paths[ds["name"]] = {
                "hops": qualified_hops,
                "join_sql": self._render_join(ds, hops),
                "role_notes": ds_role_notes,
                "shared_parent_notes": ds_shared,
                "unreachable_terms": ds_unreach,
            }

        cross_source_joins = self._discover_cross_source_joins(tables_with_ds)

        examples: list[dict[str, Any]] = []
        glossary_seen: set[str] = set()
        glossary: list[dict[str, str]] = []
        for ds in datasources:
            if question and len(examples) < 3:
                ex_docs = [d for d in self._docs(ds) if d.kind == "example"]
                for hit in self._search(ds, question, kinds=["example"], limit=3, docs=ex_docs):
                    if hit["score"] >= 0.35 and all(x["question"] != hit["name"] for x in examples):
                        examples.append({
                            "datasource": ds["name"],
                            "question": hit["name"],
                            "sql": hit["sql"],
                            "score": hit["score"],
                        })
            for g_entry in self.store.glossary(ds["id"]):
                g_key = g_entry["name"].casefold()
                if g_key not in glossary_seen and len(glossary) < 30:
                    glossary_seen.add(g_key)
                    glossary.append({"name": g_entry["name"], "definition": g_entry["definition"]})

        used_ds_names = list(dict.fromkeys(v["datasource"] for v in term_views))
        anchor_hint = used_ds_names[0] if used_ds_names else datasources[0]["name"]
        cross_rules = (
            guidance.SQL_RULES
            + "\n- Cross-source SQLite execution: qualify every table as datasource.table (e.g. "
            + ", ".join(v["qualified_table"] for v in term_views if v.get("qualified_table"))[:160]
            + f"), use SQLite functions (e.g. strftime), and pass datasource={anchor_hint!r} to validate_sql and run_sql."
        )
        out: dict[str, Any] = {
            "datasource": datasource.strip(),
            "datasources": [d["name"] for d in datasources],
            "dialect": "sqlite",
            "terms": term_views,
            "join_path": {
                "hops": all_hops,
                "join_sql": None,
                "role_notes": all_role_notes,
                "shared_parent_notes": all_shared_notes,
                "unreachable_terms": all_unreachable,
                "by_datasource": by_datasource_paths,
            },
            "cross_source_joins": cross_source_joins,
            "verified_examples": examples[:3],
            "glossary": glossary,
            "unresolved": unresolved,
            "sql_rules": cross_rules,
            "answer_checklist": guidance.ANSWER_CHECKLIST,
            "next_step": (
                f"Write one SQLite query qualifying every table as datasource.table, review cross_source_joins cautions, "
                f"then call validate_sql(..., datasource={anchor_hint!r}) and run_sql(..., datasource={anchor_hint!r})."
            ),
        }
        if context_warnings:
            out["warnings"] = list(dict.fromkeys(context_warnings))
        if authorized:
            out["authorized_only"] = True
            out["sql_rules"] = (
                out["sql_rules"]
                + "\n- Authorized-only mode is active: filter knowledge entity tables with _status = 'authorized' (or call run_sql with authorized=true)."
            )
        for view in term_views:
            view["columns"] = [_column_line(a) for a in view.pop("attributes", [])]
        return out

    def _similar_tables(self, ds: dict[str, Any], table_ids: list[str]) -> list[str]:
        """Near-copy tables in the same datasource, so the model checks which copy fits."""
        if not table_ids:
            return []
        all_tables = self.store.tables(ds["id"])
        by_id = {t["id"]: t for t in all_tables}
        cols_by_table: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for c in self.store.columns_for_datasource(ds["id"]):
            cols_by_table[c["table_id"]].append(c)
        return _similar_table_notes(
            [by_id[tid] for tid in table_ids if tid in by_id],
            all_tables,
            cols_by_table,
        )

    def _table_families(self, ds: dict[str, Any], table_ids: list[str]) -> list[str]:
        """Prefix-family warnings when queried tables belong to parallel schema copies."""
        if not table_ids:
            return []
        all_tables = self.store.tables(ds["id"])
        by_id = {t["id"]: t for t in all_tables}
        cols_by_table: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for c in self.store.columns_for_datasource(ds["id"]):
            cols_by_table[c["table_id"]].append(c)
        rels = self.store.relationships(ds["id"], ("accepted", "proposed"))
        return _table_family_notes(
            [by_id[tid] for tid in table_ids if tid in by_id],
            all_tables,
            cols_by_table,
            rels,
        )

    def lookup_values(self, column: str, contains: str | None = None, limit: int = 20, datasource: str | None = None) -> dict[str, Any]:
        ds = self._authorize_ds("lookup_values", datasource)
        col = self.column_ref(ds, column)
        if col.get("pii"):
            logger.info("lookup_values refused on PII column %s.%s", col["table_name"], col["name"])
            raise OntologyError(
                f"{col['table_name']}.{col['name']} is tagged PII, so the server does not return its values. "
                "Do not filter on a guessed value; ask the user for the exact value if the question needs one."
            )
        dialect = self.dialect(ds)
        table = qtable(col.get("schema_name") or None, col["table_name"])
        c = exp.column(exp.to_identifier(col["name"], quoted=True))
        limit = max(1, min(limit, 100))
        if contains:
            cond = exp.Like(this=exp.Lower(this=exp.cast(c, "TEXT")), expression=exp.Literal.string(f"%{contains.strip().lower()}%"))
            q = exp.select(c, exp.Count(this=exp.Star()).as_("n")).from_(table).where(cond).group_by(c).order_by(exp.Ordered(this=exp.column("n"), desc=True)).limit(limit)
            rows = self._run(ds, q.sql(dialect=dialect), max_rows=limit)
            matches = [{"value": r[0], "rows": r[1]} for r in rows]
            close: list[Any] = []
            if not matches:
                q2 = exp.select(c).distinct().from_(table).where(exp.Not(this=exp.Is(this=c, expression=exp.Null()))).limit(2000)
                values = [r[0] for r in self._run(ds, q2.sql(dialect=dialect), max_rows=2000) if isinstance(r[0], str)]
                close = difflib.get_close_matches(contains, values, n=8, cutoff=0.5)
            return {"column": f"{col['table_name']}.{col['name']}", "contains": contains, "matches": matches, "close_values": close}
        q = exp.select(c, exp.Count(this=exp.Star()).as_("n")).from_(table).group_by(c).order_by(exp.Ordered(this=exp.column("n"), desc=True)).limit(limit + 1)
        rows = self._run(ds, q.sql(dialect=dialect), max_rows=limit + 1)
        return {
            "column": f"{col['table_name']}.{col['name']}",
            "top_values": [{"value": r[0], "rows": r[1]} for r in rows[:limit]],
            "more_values_exist": len(rows) > limit,
        }

    def _query_columns(self, ds: dict[str, Any]) -> list[dict[str, Any]]:
        """Every column a query on *ds* can name."""
        columns = self.store.columns_for_datasource(ds["id"]) + builtin_columns(ds.get("dialect"))
        if self.knowledge.is_knowledge(ds):
            columns = columns + self.knowledge.index.pseudo_columns(columns)
        return columns

    def _query_tables(self, ds: dict[str, Any]) -> list[dict[str, Any]]:
        """Every table and view a query on *ds* can read."""
        return self.store.tables(ds["id"]) + builtin_tables(ds.get("dialect"))

    def _validator_inputs(self, ds: dict[str, Any]) -> tuple[list[dict[str, Any]], ...]:
        """The catalog rows a Validator reads, cached per store revision as _docs is.

        Reading them took four store connections per validate_sql, about half its time. The revision
        moves with every committed write, so a cached set is never stale; the knowledge datasource
        also reads the knowledge store, which the revision does not track, so it is read anew.
        """
        cacheable = not self.knowledge.is_knowledge(ds)
        revision = self.store.revision() if cacheable else 0
        cached = self._validator_cache.get(ds["id"]) if cacheable else None
        if cached is not None and cached[0] == revision:
            return cached[1]
        inputs = (
            self._query_columns(ds),
            self.store.relationships(ds["id"], ("accepted", "proposed", "rejected")),
            self.store.attributes_for_datasource(ds["id"]),
            self.store.sql_attributes_for_datasource(ds["id"]),
            self.store.examples(ds["id"]),
        )
        if cacheable:
            self._validator_cache[ds["id"]] = (revision, inputs)
        return inputs

    def _validator(self, ds: dict[str, Any]) -> Validator:
        columns, relationships, attributes, sql_attributes, examples = self._validator_inputs(ds)
        return Validator(
            dialect=self.dialect(ds),
            catalog_columns=columns,
            relationships=relationships,
            attributes=attributes,
            sql_attributes=sql_attributes,
            example_queries=examples,
            run=lambda q: self._run(ds, q, max_rows=1000),
            builtin_tables=builtin_sources(ds.get("dialect")),
            history=self.knowledge.history_probe(ds),
        )

    def _cross_route(self, sql: str, ds: dict[str, Any]) -> cross_source.Route | None:
        names = [d["name"] for d in self.store.datasources()]
        if not cross_source.mentions(sql, names):
            return None
        return cross_source.decide(self, sql, ds)

    def validate_sql(self, sql: str, datasource: str | None = None, question: str | None = None) -> dict[str, Any]:
        ds = self._authorize_ds("validate_sql", datasource)
        if self.knowledge.is_knowledge(ds):
            self.knowledge.index.sync()
        route = self._cross_route(sql, ds)
        if route is not None and route.kind == "cross":
            for name in route.sources:
                if name.casefold() != ds["name"].casefold():
                    self._check_access(datasource=name, tool="validate_sql")
            result = cross_source.validate(self, route, question)
            result["datasource"] = ds["name"]
            result["dialect"] = "sqlite"
            if result["valid"] and not result["warnings"]:
                result["next_step"] = "Run it with run_sql."
            elif result["valid"]:
                result["next_step"] = "The query runs, but read every warning: fix the SQL or explain why the warning does not apply."
            else:
                result["next_step"] = "Fix the errors and validate again."
            return result
        checked = route.sql if route is not None else sql
        result = self._validator(ds).validate(checked, probe=True, question=question)
        if route is not None and route.notes:
            result["notes"] = [*result["notes"], *route.notes]
        result["datasource"] = ds["name"]
        result["dialect"] = self.dialect(ds)
        if result["valid"] and result.get("corrected_sql"):
            result["next_step"] = (
                "Run corrected_sql with run_sql instead of this query: it aggregates each one-side row once, which "
                "fixes the Fan-out warning, and it validated clean. Read the other warnings before you answer."
            )
        elif result["valid"] and not result["warnings"]:
            result["next_step"] = "Run it with run_sql."
        elif result["valid"]:
            result["next_step"] = "The query runs, but read every warning: fix the SQL or explain why the warning does not apply."
        else:
            result["next_step"] = "Fix the errors and validate again."
        return result

    @staticmethod
    def _rewrite_sql_authorized(tree: exp.Expression, fact_tables: dict[str, str], dialect: str | None) -> str:
        """Scope every queried knowledge fact table to authorized rows via inline subquery."""
        return OntologyService._rewrite_sql_scoped(
            tree, fact_tables, dialect,
            lambda col: exp.EQ(this=col, expression=exp.Literal.string("authorized")),
        )

    @staticmethod
    def _rewrite_sql_current(tree: exp.Expression, fact_tables: dict[str, str], dialect: str | None) -> str:
        """Scope every queried knowledge fact table to rows that are not superseded or retracted."""
        return OntologyService._rewrite_sql_scoped(
            tree, fact_tables, dialect,
            lambda col: exp.Not(this=exp.In(this=col, expressions=[exp.Literal.string(s) for s in RETIRED_STATUSES])),
        )

    @staticmethod
    def _rewrite_sql_scoped(
        tree: exp.Expression,
        fact_tables: dict[str, str],
        dialect: str | None,
        keep: Callable[[exp.Expression], exp.Expression],
    ) -> str:
        """Replace every queried knowledge fact table with an inline subquery of the rows *keep* admits."""
        cloned = tree.copy()
        cte_names = {c.alias_or_name.casefold() for c in cloned.find_all(exp.CTE) if c.alias_or_name}
        lower_map = {k.casefold(): (k, v) for k, v in fact_tables.items()}
        for tbl in list(cloned.find_all(exp.Table)):
            name = tbl.name
            if not name or name.casefold() in cte_names:
                continue
            match = lower_map.get(name.casefold())
            if match is None:
                continue
            real_name, status_col = match
            alias_name = tbl.alias or name
            inner = (
                exp.select(exp.Star())
                .from_(exp.Table(this=exp.to_identifier(real_name, quoted=True)))
                .where(keep(exp.column(status_col, quoted=True)))
            )
            subq = exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier(alias_name, quoted=True)))
            tbl.replace(subq)
        return cloned.sql(dialect=dialect)

    def _check_access(
        self,
        *,
        principal: str | None = None,
        datasource: str | None = None,
        tool: str | None = None,
    ) -> None:
        policy = getattr(self, "_access_policy", None)
        if policy is None:
            return
        from .security import current_principal

        policy.authorize(principal or current_principal(self.principal), datasource=datasource, tool=tool)

    def _authorize_ds(
        self,
        tool: str,
        datasource: str | None = None,
        *,
        principal: str | None = None,
    ) -> dict[str, Any]:
        self._check_access(principal=principal, datasource=datasource, tool=tool)
        ds = self.ds(datasource)
        self._check_access(principal=principal, datasource=ds["name"], tool=tool)
        return ds

    def _protect_pii_rows(
        self,
        ds: dict[str, Any],
        sql: str,
        columns: list[str],
        rows: list[list[Any]],
        dialect: str | None,
        *,
        mode: str = "mask",
        catalog_columns: list[dict[str, Any]] | None = None,
    ) -> tuple[list[list[Any]], list[str]]:
        # A cross-source query can select a tagged column from a source other than the anchor.
        query_cols = self._query_columns(ds) if catalog_columns is None else catalog_columns
        pii_col_indices = pii_select_indices(sql, query_cols, dialect, columns)
        masked_indices = sorted(pii_col_indices)
        if not masked_indices:
            return rows, []
        masked_names = [columns[i] for i in masked_indices]
        if mode == "block":
            raise OntologyError(f"Query blocked by PII result policy: output contains PII column(s) {', '.join(masked_names)}.")
        new_rows: list[list[Any]] = []
        for row in rows:
            r = list(row)
            for idx in masked_indices:
                if r[idx] is not None:
                    r[idx] = "[REDACTED]" if mode == "redact" else "***"
            new_rows.append(r)
        return new_rows, masked_names

    def _extract_applied_joins(self, tree: exp.Expression) -> list[str]:
        joins: list[str] = []
        for join in tree.find_all(exp.Join):
            on_expr = join.args.get("on")
            using_expr = join.args.get("using")
            target = join.this.sql() if join.this else ""
            if on_expr is not None:
                joins.append(f"JOIN {target} ON {on_expr.sql()}")
            elif using_expr is not None:
                joins.append(f"JOIN {target} USING ({', '.join(u.sql() for u in using_expr)})")
            else:
                joins.append(f"JOIN {target}")
        return joins

    def _verification_questions(
        self,
        ds: dict[str, Any],
        grounding: dict[str, Any],
        warnings: list[str],
        disputed_warnings: list[str],
    ) -> list[str]:
        questions: list[str] = []
        draft_terms = [t["term"] for t in grounding.get("terms", []) if t.get("status") != "certified"]
        if draft_terms:
            questions.append(
                f"Are the definitions of draft/unreviewed term(s) {', '.join(draft_terms)} approved for reporting?"
            )
        if any("role" in w.lower() or "billing" in w.lower() or "delivery" in w.lower() for w in warnings):
            questions.append("Confirm whether the default join role (e.g. delivery vs billing) matches the requested basis.")
        if disputed_warnings:
            questions.append("Resolve open disputed facts in the knowledge store before finalizing the report.")
        return questions

    def run_sql(
        self,
        sql: str,
        question: str | None = None,
        max_rows: int = 100,
        datasource: str | None = None,
        authorized: bool = False,
        policy: str | None = None,
        principal: str | None = None,
        current: bool = False,
    ) -> dict[str, Any]:
        eff_policy = (policy or getattr(self.settings, "execution_policy", None) or "explore").strip().lower()
        if eff_policy not in ("explore", "verify", "report"):
            raise OntologyError(f"Unknown execution policy {eff_policy!r}; choose from explore, verify, report.")
        ds = self._authorize_ds("run_sql", datasource, principal=principal)
        if self.knowledge.is_knowledge(ds):
            self.knowledge.index.sync()
            if eff_policy == "report":
                authorized = True
        route = self._cross_route(sql, ds)
        extra_notes: list[str] = []
        if route is not None:
            if route.kind == "cross":
                for name in route.sources:
                    if name.casefold() != ds["name"].casefold():
                        self._check_access(principal=principal, datasource=name, tool="run_sql")
                if eff_policy == "report" and any(self.knowledge.is_knowledge(self.ds(n)) for n in route.sources):
                    authorized = True
                return cross_source.execute(
                    self, route, question=question, max_rows=max_rows, authorized=authorized,
                    policy=eff_policy, principal=principal, current=current,
                )
            extra_notes = list(route.notes)
            sql = route.sql
        dialect = self.dialect(ds)
        try:
            tree = guard_readonly(sql, dialect)
            guard_sources(tree, self._catalog_tables(ds))
        except SqlGuardError as exc:
            raise OntologyError(str(exc)) from exc
        cap = max(1, min(int(max_rows or 100), self.settings.max_rows))
        validator = self._validator(ds)
        # Percent-vs-fraction checks run here too (two cheap min/max probes per compared column): a model
        # that skips validate_sql still hears that 0.18 against a 0-1 rate column is 18%, not 0.18%.
        # current and authorized both run on rows that are not superseded or retracted.
        current = bool(current) and self.knowledge.is_knowledge(ds)
        settled = current or (authorized and self.knowledge.is_knowledge(ds))
        static = validator.validate(
            sql, probe=(eff_policy in ("verify", "report")), scale=True, question=question, current=settled
        )
        qid = new_id("q")
        # The query runs as written; the log keeps it without the values compared with PII columns.
        masked = mask_pii_literals(sql, self._query_columns(ds), dialect)
        logged_question = mask_text(question, masked.values)
        if masked.columns:
            logger.info("Masked PII values in the logged query %s: %s", qid, ", ".join(masked.columns))

        applied_joins = self._extract_applied_joins(tree)
        term_review_status = [
            {"term": t["term"], "status": t.get("status", "draft")}
            for t in static["grounding"].get("terms", [])
        ]

        if eff_policy in ("verify", "report") and not static.get("valid"):
            self.store.insert(
                "query_log",
                {
                    "id": qid, "datasource_id": ds["id"], "question": logged_question, "sql": masked.sql,
                    "status": "blocked", "error": "; ".join(static["errors"]),
                    "terms": [t["term"] for t in term_review_status], "executed_at": now(),
                },
            )
            return {
                "query_id": qid,
                "datasource": ds["name"],
                "policy": eff_policy,
                "blocked": True,
                "columns": [],
                "rows": [],
                "row_count": 0,
                "truncated": False,
                "errors": list(static["errors"]),
                "warnings": list(static["warnings"]),
                "notes": [*static["notes"], *extra_notes],
                "grounding": static["grounding"],
                "applied_joins": applied_joins,
                "term_review_status": term_review_status,
                "verification_questions": self._verification_questions(ds, static["grounding"], static["warnings"], []),
            }

        exec_sql = first_statement(sql.strip(), dialect)
        disputed_warnings: list[str] = []
        if self.knowledge.is_knowledge(ds):
            cte_names = {c.alias_or_name.casefold() for c in tree.find_all(exp.CTE) if c.alias_or_name}
            ref_tables = {t.name for t in tree.find_all(exp.Table) if t.name and t.name.casefold() not in cte_names}
            if authorized:
                ftables = self.knowledge.fact_tables(ds)
                if ftables:
                    exec_sql = self._rewrite_sql_authorized(tree, ftables, dialect)
            else:
                if current:
                    ftables = self.knowledge.fact_tables(ds)
                    if ftables:
                        exec_sql = self._rewrite_sql_current(tree, ftables, dialect)
                for d in self.knowledge.disputed_summary(ds, ref_tables):
                    disputed_warnings.append(
                        f"Table '{d['table']}' ({d['entity']}) has {d['disputed_count']} disputed record(s) "
                        f"({d['open_conflicts']} open conflict(s)); review with list_conflicts or pass authorized=true to return only authorized facts."
                    )

        try:
            result = self.connections.run_readonly(ds, exec_sql, max_rows=cap)
        except Exception as exc:  # noqa: BLE001
            err = short_error(exc)
            # A database can quote a value in its message (a failed cast, a bad JSON path), of a column
            # the query does not name too (a generated column, a view's).
            read = pii_reads(sql, self._query_tables(ds), self._query_columns(ds), dialect)
            if read:
                logger.info("Withheld the database error of the logged query %s: it reads %s", qid, ", ".join(read))
            logged_error = f"{error_kind(exc)}: [pii]" if read else mask_text(err, masked.values)
            self.store.insert("query_log", {"id": qid, "datasource_id": ds["id"], "question": logged_question, "sql": masked.sql, "status": "error", "error": logged_error, "executed_at": now()})
            raise OntologyError(f"The database returned an error: {err}. Call validate_sql for details.") from exc
        terms_used = [t["term"] for t in static["grounding"].get("terms", [])]
        self.store.insert(
            "query_log",
            {
                "id": qid, "datasource_id": ds["id"], "question": logged_question, "sql": masked.sql, "status": "ok",
                "row_count": len(result.rows), "truncated": result.truncated, "terms": terms_used, "executed_at": now(),
            },
        )
        warnings = list(static["errors"]) + list(static["warnings"]) + disputed_warnings
        stale = self.connections.copies.stale(ds["id"], ds["url"])
        if stale:
            warnings.append(stale)
        is_empty = not result.rows
        is_empty_agg = (
            not is_empty
            and tree.find(exp.Where) is not None
            and structure.is_aggregate_over_nothing(tree, result.rows)
        )
        if static.get("valid") and (is_empty or is_empty_agg):
            literal_check = validator.validate(sql, probe=True, current=settled)
            warnings += [w for w in literal_check["warnings"] if w not in warnings]
            if is_empty_agg or tree.find(exp.Where, exp.Having) is not None:
                empty_warnings = validator.diagnose_empty_result(
                    tree,
                    aggregate=is_empty_agg,
                    existing_warnings=warnings,
                )
                warnings += [w for w in empty_warnings if w not in warnings]

        rows_out = result.rows
        pii_masked_cols: list[str] = []
        pii_mode = getattr(self.settings, "pii_result_mode", "allow")
        if pii_mode in ("mask", "redact", "block") and rows_out:
            rows_out, pii_masked_cols = self._protect_pii_rows(ds, sql, result.columns, rows_out, dialect, mode=pii_mode)

        out: dict[str, Any] = {
            "query_id": qid,
            "datasource": ds["name"],
            "policy": eff_policy,
            "blocked": False,
            "columns": result.columns,
            "rows": rows_out,
            "row_count": len(rows_out),
            "truncated": result.truncated,
            "warnings": warnings,
            "notes": [*static["notes"], *extra_notes],
            "grounding": static["grounding"],
            "applied_joins": applied_joins,
            "term_review_status": term_review_status,
            "verification_questions": self._verification_questions(ds, static["grounding"], warnings, disputed_warnings),
        }
        if pii_masked_cols:
            out["pii_masked_columns"] = pii_masked_cols
        if authorized:
            out["authorized_only"] = True
        if current:
            out["current_only"] = True
        if disputed_warnings:
            out["disputed_warnings"] = disputed_warnings
        if result.truncated:
            out["notes"].append(f"Only the first {cap} rows are shown; do not present them as a complete list or total.")
        self._remember_result(
            qid, ds, sql, question, rows_out, result.truncated,
            datasources=[ds["name"]], principal=principal,
        )
        return out

    RECENT_RESULTS = 32

    def _remember_result(
        self, qid: str, ds: dict[str, Any], sql: str, question: str | None, rows: list[list[Any]], truncated: bool,
        dialect: str | None = None, *, datasources: list[str] | None = None, principal: str | None = None,
    ) -> None:
        from .security import current_principal

        eff_principal = principal or current_principal(self.principal)
        sources = list(dict.fromkeys(datasources)) if datasources else [ds["name"]]
        with self._recent_lock:
            self._recent[qid] = {
                "datasource": ds["name"],
                "datasources": sources,
                "principal": eff_principal,
                "sql": sql,
                "question": question or "",
                "rows": rows,
                "truncated": truncated,
                "dialect": dialect or self.dialect(ds),
            }
            while len(self._recent) > self.RECENT_RESULTS:
                self._recent.popitem(last=False)

    def check_answer(
        self,
        answer: str,
        query_id: str | None = None,
        sql: str | None = None,
        question: str | None = None,
        earlier: str | None = None,
        datasource: str | None = None,
        principal: str | None = None,
    ) -> dict[str, Any]:
        """Hold the figures of a written answer against the rows of the query it reports (answers.py),
        and its figures and quotes against the knowledge store's superseded and retracted facts.

        Without query_id and sql only the knowledge store is checked: an answer written from
        search, fetch or search_text results."""
        if not (answer or "").strip():
            raise OntologyError("answer is required: pass the text you are about to send to the user.")
        qid = (query_id or "").strip()
        hit: dict[str, Any] | None = None
        if qid:
            with self._recent_lock:
                hit = self._recent.get(qid)
            if hit is None:
                if not (sql or "").strip():
                    raise OntologyError(
                        f"No recent result for query_id {qid!r} (the server keeps the last {self.RECENT_RESULTS}); "
                        "pass sql to run the query again."
                    )
            else:
                for ds_name in hit.get("datasources") or [hit["datasource"]]:
                    self._authorize_ds("check_answer", ds_name, principal=principal)
                policy = getattr(self, "_access_policy", None)
                if policy is not None:
                    from .security import current_principal

                    caller = principal or current_principal(self.principal)
                    owner = hit.get("principal")
                    if owner is not None and caller != owner:
                        grant = policy.users.get(caller or "")
                        if grant is None or grant.role != "admin":
                            raise OntologyError(
                                f"Access denied: user {caller!r} cannot check query_id {qid!r} created by another user."
                            )
        if hit is None and (sql or "").strip():
            ran = self.run_sql(sql, question, self.settings.max_rows, datasource, principal=principal)
            if ran.get("blocked"):
                raise OntologyError("The query was blocked by validation: " + "; ".join(ran.get("errors") or []))
            qid = ran["query_id"]
            with self._recent_lock:
                hit = self._recent[qid]
        if hit is not None:
            asked = question if question is not None else hit["question"]
            report = answers.check_answer_numbers(
                answer,
                hit["rows"],
                question=asked,
                sql=hit["sql"],
                dialect=hit["dialect"],
                earlier=earlier or "",
                truncated=hit["truncated"],
            )
            report = {"query_id": qid, "row_count": len(hit["rows"]), **report}
        else:
            asked = question
            report = {"query_id": None, "row_count": 0, "ok": True, "verdict": "nothing_to_check", "backed": [], "unbacked": []}
        message = {
            "stale": "The answer cites {f}, which an earlier text states and these rows do not hold. Replace them with the rows' values.",
            "empty_result": "The query returned no rows, yet the answer cites {f}. Say that nothing matched, or find the query that holds them.",
            "contradicted": "None of the figures the answer cites ({f}) is in the rows or follows from them, and it cites none of the rows' values: it describes a different query. Rewrite it from these rows.",
        }.get(report["verdict"])
        if message:
            report["message"] = message.format(f=", ".join(report.get("flagged") or []))
        elif report["verdict"] == "partly_backed":
            report["message"] = (
                f"Not found in the rows or their sums, means, differences or ratios: {', '.join(report['unbacked'])}. "
                "Keep them only if you computed them yourself, and say how."
            )
        if hit is not None and hit["truncated"]:
            report["note"] = "The result was truncated, so its row count and column totals were not used as backing."
        retired = self._retired_citations(answer, asked or "", hit, principal)
        if retired is None and hit is None:
            # The same words whether there is no knowledge store or the caller may not read it.
            raise OntologyError(
                "Pass the query_id run_sql returned, or the sql the answer reports. Without them only an answer "
                "from the knowledge store can be checked, and there is none this caller can read."
            )
        if retired:
            row_message = report.get("message")
            report = {**report, "ok": False, "verdict": "retired", "row_verdict": report["verdict"], "retired": retired}
            report["message"] = answers.retired_message(retired) + (f" {row_message}" if row_message else "")
        logger.info(
            "check_answer %s: retired=%d verdict=%s backed=%d unbacked=%d",
            qid or "knowledge", len(retired or []), report["verdict"], len(report["backed"]), len(report["unbacked"]),
        )
        return report

    def _retired_citations(
        self, answer: str, question: str, hit: dict[str, Any] | None, principal: str | None
    ) -> list[dict[str, Any]] | None:
        """Figures and quotes of *answer* that only superseded or retracted knowledge facts hold.

        None when there is no knowledge store or the caller may not read it: then nothing about
        its retired facts is returned. PII columns are neither matched nor shown."""
        kds = self.knowledge.ds(create=False)
        if kds is None or not self.knowledge.path.exists():
            return None
        try:
            self._check_access(principal=principal, datasource=kds["name"], tool="check_answer")
        except OntologyError:
            logger.info("check_answer: retired facts not checked, the caller may not read %s", kds["name"])
            return None
        sql, dialect = (hit["sql"], hit["dialect"]) if hit else ("", None)
        figs = answers.checked_figures(answer, question=question, sql=sql, dialect=dialect)
        cited_quotes = answers.quotes(answer)
        if not figs and not cited_quotes:
            return []
        withheld = frozenset(
            (str(c["table_name"]).casefold(), str(c["name"]).casefold())
            for c in self.store.columns_for_datasource(kds["id"]) if c.get("pii")
        )
        facts = self.knowledge.retired_matches(
            [v for f in figs for v, _ in f.readings], cited_quotes, withheld=withheld
        )
        return answers.retired_citations(
            answer, facts, question=question, sql=sql, dialect=dialect,
            rows=hit["rows"] if hit else None, truncated=bool(hit and hit["truncated"]),
        )

    def save_example_query(self, question: str, sql: str, note: str | None = None, datasource: str | None = None) -> dict[str, Any]:
        ds = self._authorize_ds("save_example_query", datasource)
        route = self._cross_route(sql, ds)
        if route is not None and route.kind == "cross":
            for name in route.sources:
                if name.casefold() != ds["name"].casefold():
                    self._check_access(datasource=name, tool="save_example_query")
            check = cross_source.validate(self, route)
        else:
            check = self._validator(ds).validate(route.sql if route is not None else sql, probe=False)
        if not check["valid"]:
            raise OntologyError("Not saved; the SQL does not validate: " + "; ".join(check["errors"]))
        q = (question or "").strip()
        if not q:
            raise OntologyError("question is required.")
        if route is not None and route.kind == "cross":
            vc = cross_source._virtual_catalog(self, route)
            masked = mask_pii_literals(route.sql, vc.all_columns, "sqlite")
            if not masked.columns:
                masked = MaskedSql(sql.strip())
        else:
            masked = mask_pii_literals(sql.strip(), self._query_columns(ds), self.dialect(ds))
        q, note = mask_text(q, masked.values), mask_text(note, masked.values)
        prev = self.store.one("SELECT id FROM example_query WHERE datasource_id = ? AND lower(question) = lower(?)", (ds["id"], q))
        if prev:
            self.store.update("example_query", prev["id"], {"sql": masked.sql, "note": note})
            eid = prev["id"]
        else:
            eid = new_id("ex")
            self.store.insert("example_query", {"id": eid, "datasource_id": ds["id"], "question": q, "sql": masked.sql, "note": note, "created_at": now()})
        self.store.log("example_query", eid, "upsert", {"question": q})
        out = {"saved": {"id": eid, "question": q}, "examples": len(self.store.examples(ds["id"]))}
        if masked.columns:
            logger.info("Masked PII values in the example query %s: %s", eid, ", ".join(masked.columns))
            out["pii_masked"] = masked.columns
        return out

    # ======================================================== export / import
    def export_ontology(
        self, datasource: str | None = None, fmt: str = "yaml", known_entities: bool = False,
        known_entities_limit: int = KNOWN_ENTITIES_LIMIT, records: bool = False,
    ) -> dict[str, Any]:
        ds = self._authorize_ds("export_ontology", datasource)
        tables = self.store.tables(ds["id"])
        known: dict[str, Any] = {}
        if known_entities:
            known = self.knowledge.known_entities(ds, max(0, known_entities_limit))
        rows: dict[str, Any] = {}
        if records:
            # Tagged PII columns stay out of exported rows, as run_sql and check_answer withhold them.
            withheld = frozenset(
                (str(c["table_name"]).casefold(), str(c["name"]).casefold())
                for c in self.store.columns_for_datasource(ds["id"]) if c.get("pii")
            )
            rows = self.knowledge.export_records(ds, max(0, known_entities_limit), withheld)
        doc = {
            **known,
            "format": "auto-ontology-mcp/v1",
            "exported_at": now(),
            "datasource": {"name": ds["name"], "dialect": ds.get("dialect"), "url": mask_url(ds["url"]), "description": ds.get("description")},
            "tables": [
                {
                    "table": _label(t["schema_name"], t["name"]),
                    "primary_key": t.get("pk") or [],
                    "is_junction": bool(t.get("is_junction")),
                    "description": t.get("description"),
                    "columns": {c["name"]: c.get("description") for c in self.store.columns(t["id"]) if c.get("description")},
                }
                for t in tables
            ],
            "relationships": [
                {k: v for k, v in self._relationship_view(r).items() if k not in ("id", "evidence", "containment")}
                for r in self.store.relationships(ds["id"], ("accepted", "proposed", "rejected"))
            ],
            "terms": [],
            "glossary": [{"name": g["name"], "definition": g["definition"]} for g in self.store.glossary(ds["id"])],
            "example_queries": [{"question": e["question"], "sql": e["sql"], "note": e.get("note")} for e in self.store.examples(ds["id"])],
        }
        doc.update(rows)
        for t in self.store.terms(ds["id"]):
            doc["terms"].append(
                {
                    "name": t["name"],
                    "table": _label(t.get("schema_name"), t["table_name"]) if t.get("table_name") else None,
                    "status": t["status"],
                    "description": t.get("description"),
                    "synonyms": t.get("synonyms") or [],
                    "columns": [
                        {"column": a["column_name"], "display_name": a["display_name"], **({"description": a["description"]} if a.get("description") else {}),
                         **({"synonyms": a["synonyms"]} if a.get("synonyms") else {})}
                        for a in self.store.term_attributes(t["id"])
                    ],
                    "sql_attributes": [
                        {"name": s["name"], "kind": s["kind"], "status": s["status"], "description": s.get("description"), "expression": s["expression"]}
                        for s in self.store.sql_attributes(t["id"])
                    ],
                    **({"kind": t["kind"]} if (t.get("kind") or "entity") != "entity" else {}),
                    **({"body": t["body"]} if t.get("body") else {}),
                    **({"spec": {k: v for k, v in t["spec"].items() if k != "defined_as"}} if t.get("spec") else {}),
                    **({"ontology": t["ontology"]} if t.get("ontology") else {}),
                }
            )
        doc["term_relations"] = [
            {"source": r["from_name"], "relation": r["relation"], "target": r["to_name"],
             **({"description": r["description"]} if r.get("description") else {})}
            for r in self.store.all(
                """
                SELECT s.name AS from_name, r.relation, t.name AS to_name, r.description FROM term_relation r
                JOIN term s ON s.id = r.source_term_id JOIN term t ON t.id = r.target_term_id
                WHERE r.datasource_id = ? ORDER BY s.name, r.relation, t.name
                """,
                (ds["id"],),
            )
        ]
        text = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=120) if fmt == "yaml" else json.dumps(doc, ensure_ascii=False, indent=2)
        out = {"format": fmt, "document": text, "terms": len(doc["terms"]), "relationships": len(doc["relationships"])}
        if known_entities:
            out["known_entities"] = len(known["known_entities"])
            if known.get("known_entities_truncated"):
                out["known_entities_truncated"] = known["known_entities_truncated"]
            out["retired_entities"] = len(known.get("retired_entities") or [])
            logger.info(
                "Exported %d known and %d retired entities of %s%s", out["known_entities"], out["retired_entities"], ds["name"],
                " (truncated)" if "known_entities_truncated" in out else "",
            )
        if records:
            out["records"] = sum(len(v) for v in rows["records"].values())
            if rows.get("records_truncated"):
                out["records_truncated"] = rows["records_truncated"]
        return out

    def import_ontology(self, document: str, datasource: str | None = None) -> dict[str, Any]:
        ds = self._authorize_ds("import_ontology", datasource)
        try:
            doc = yaml.safe_load(document)
        except yaml.YAMLError as exc:
            raise OntologyError(f"Could not parse the document as YAML/JSON: {exc}") from exc
        if not isinstance(doc, dict) or doc.get("format") != "auto-ontology-mcp/v1":
            raise OntologyError("Expected a document exported by export_ontology (format: auto-ontology-mcp/v1).")
        from .export_format import problems  # noqa: PLC0415 (builds the validator only when a document is imported)

        broken = problems(doc, reading=True)
        if broken:
            logger.info("import_ontology: rejected a malformed document: %s", "; ".join(broken))
            raise OntologyError(
                "The document does not match the auto-ontology-mcp/v1 format "
                "(schemas/export_ontology.v1.schema.json); nothing was imported:\n- " + "\n- ".join(broken)
            )
        if not self.store.tables(ds["id"]):
            raise OntologyError("Scan the datasource before importing (scan_datasource).")
        report: dict[str, list[str]] = {"terms": [], "relationships": [], "sql_attributes": [], "skipped": []}
        existing_tables = {_label(t["schema_name"], t["name"]) for t in self.store.tables(ds["id"])}
        # Knowledge entities whose tables do not exist here yet: recreate them (empty) from their spec.
        pending = [
            t for t in doc.get("terms") or []
            if t.get("spec") and self.knowledge.is_knowledge(ds) and t["spec"]["table"] not in existing_tables
        ]
        for _ in range(len(pending) + 1):
            if not pending:
                break
            retry = []
            for t in pending:
                cols = [
                    {**{k: c.get(k) for k in ("name", "display_name", "description", "required", "enum_values", *ONTOLOGY_KEYS)},
                     "type": f"ref:{c['ref']}" if c["type"] == "ref" else c["type"]}
                    for c in t["spec"]["columns"]
                ]
                try:
                    self.knowledge.define_entity(t["name"], cols, t.get("description"), t["spec"]["table"], t["spec"].get("keys"), t.get("synonyms"),
                                                 ontology=t.get("ontology"))
                    report["terms"].append(t["name"])
                except KnowledgeError:
                    retry.append(t)
            if len(retry) == len(pending):
                report["skipped"] += [f"entity {t['name']}: its references could not be created" for t in retry]
                break
            pending = retry
        for rel in doc.get("relationships") or []:
            if self.knowledge.is_knowledge(ds) and rel.get("origin") == "declared":
                continue  # recreated with the entity tables
            try:
                self.set_relationship(
                    "add", source=rel["source"], target=rel["target"], role=rel.get("role"),
                    description=rel.get("description"), is_default=rel.get("is_default"), datasource=ds["name"],
                )
                if rel.get("status") in ("proposed", "rejected"):
                    r = self._find_rel(ds, None, rel["source"], rel["target"])
                    self.store.update("relationship", r["id"], {"status": rel["status"]})
                report["relationships"].append(f"{rel['source']} → {rel['target']}")
            except OntologyError as exc:
                report["skipped"].append(f"relationship {rel.get('source')} → {rel.get('target')}: {exc}")
        recreated = {t["name"] for t in doc.get("terms") or [] if t.get("spec") and t["name"] in report["terms"]}
        by_table: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for t in doc.get("terms") or []:
            if t.get("table") and t["name"] not in recreated and not (t.get("spec") and self.knowledge.is_knowledge(ds)):
                by_table[t["table"]].append(t)
            elif not t.get("table") and not t.get("spec"):
                try:
                    self.knowledge.save_concept(
                        t["name"], t.get("description"), body=t.get("body"), synonyms=t.get("synonyms"),
                        status=t.get("status") if t.get("status") != "draft" else None, datasource=ds["name"],
                        ontology=t.get("ontology"),
                    )
                    report["terms"].append(t["name"])
                except OntologyError as exc:
                    report["skipped"].append(f"concept {t.get('name')}: {exc}")
        for table, tlist in by_table.items():
            try:
                self.save_table_terms(
                    table,
                    [{"name": t["name"], "description": t.get("description"), "synonyms": t.get("synonyms"), "columns": t.get("columns")} for t in tlist],
                    datasource=ds["name"],
                )
                for t in tlist:
                    col_syns = [{"column": c["column"], "add_synonyms": c["synonyms"]} for c in t.get("columns") or [] if c.get("synonyms")]
                    if (t.get("status") and t["status"] != "draft") or col_syns:
                        self.update_term(
                            t["name"], status=t["status"] if t.get("status") != "draft" else None,
                            column_updates=col_syns or None, datasource=ds["name"],
                        )
                    report["terms"].append(t["name"])
                    for s in t.get("sql_attributes") or []:
                        try:
                            self.save_sql_attribute(t["name"], s["name"], s["expression"], s.get("description"), s.get("kind", "measure"), status=s.get("status"), datasource=ds["name"])
                            report["sql_attributes"].append(f"{t['name']} › {s['name']}")
                        except OntologyError as exc:
                            report["skipped"].append(f"SQL attribute {t['name']} › {s.get('name')}: {exc}")
            except OntologyError as exc:
                report["skipped"].append(f"terms for {table}: {exc}")
        by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in doc.get("term_relations") or []:
            by_source[r["source"]].append({"relation": r["relation"], "target": r["target"], "description": r.get("description")})
        for name, rels in by_source.items():
            try:
                self.knowledge.save_concept(name, relations=rels, datasource=ds["name"])
                report.setdefault("term_relations", []).extend(f"{name} {r['relation']} {r['target']}" for r in rels)
            except OntologyError as exc:
                report["skipped"].append(f"relations of {name}: {exc}")
        # Constraints of Terms imported by a path that does not take them (save_table_terms).
        by_name = {t["name"]: t for t in self.store.terms(ds["id"])}
        for t in doc.get("terms") or []:
            have = by_name.get(t.get("name"))
            if t.get("ontology") and have and have.get("ontology") != t["ontology"]:
                try:
                    self.store.update("term", have["id"], {"ontology": ontology_meta(t["ontology"])})
                except OntologyError as exc:
                    report["skipped"].append(f"constraints of {t['name']}: {exc}")
        if doc.get("glossary"):
            self.save_glossary(doc["glossary"], datasource=ds["name"])
        for e in doc.get("example_queries") or []:
            try:
                self.save_example_query(e["question"], e["sql"], e.get("note"), datasource=ds["name"])
            except OntologyError as exc:
                report["skipped"].append(f"example {e.get('question')!r}: {exc}")
        out: dict[str, Any] = {
            "datasource": ds["name"],
            "imported": {k: len(v) for k, v in report.items() if k != "skipped"},
            "skipped": report["skipped"],
        }
        if self.knowledge.is_knowledge(ds):
            audit = self.knowledge.audit_rules()
            out["enforced_rules"] = audit["enforced_rules"]
            out["stored_only_rules"] = audit["stored_only_rules"]
            out["violating_rows"] = audit["violating_rows"]
        return out

    # ===================================================== ChatGPT search/fetch
    def fetch_document(self, doc_id: str) -> dict[str, Any]:
        self._check_access(tool="fetch")
        kind, _, rid = doc_id.partition(":")
        if kind == "source":
            data = self.knowledge.get_source(rid)
            src = data["source"]
            lines = [f"# {src['title']}", "", src.get("summary") or "", "", src.get("content") or ""]
            for r in data["records"]:
                lines.append(f"- {r['records']} {r['entity']} record(s): ids {r['ids'][:20]}")
            for c in data["concepts"]:
                lines.append(f"- concept {c['name']}" + (f" ({c['locator']})" if c.get("locator") else ""))
            for p in data.get("passages") or []:
                where = ", ".join(x for x in (p.get("heading"), p.get("locator")) if x)
                lines.append(f"- passage {p['id']} ({p['kind']}{', ' + where if where else ''}): {p['text'][:300]}")
            return {"id": doc_id, "title": src["title"], "text": "\n".join(lines), "url": src.get("uri") or f"ontology://knowledge/source/{rid}", "metadata": {"kind": src.get("kind")}}
        for ds in self.store.datasources():
            if kind == "term" and self.store.one("SELECT id FROM term WHERE id = ? AND datasource_id = ?", (rid, ds["id"])):
                data = self.get_term(rid, datasource=ds["name"])
                return {"id": doc_id, "title": data["name"], "text": _markdown_term(data), "url": f"ontology://{ds['name']}/term/{rid}", "metadata": {"datasource": ds["name"], "status": data["status"]}}
            if kind == "table" and self.store.one("SELECT id FROM catalog_table WHERE id = ? AND datasource_id = ?", (rid, ds["id"])):
                tbl = self.store.table(rid)
                data = self.describe_table(_label(tbl["schema_name"], tbl["name"]), datasource=ds["name"])
                return {"id": doc_id, "title": data["table"], "text": yaml.safe_dump(data, sort_keys=False, allow_unicode=True), "url": f"ontology://{ds['name']}/table/{rid}", "metadata": {"datasource": ds["name"]}}
        raise OntologyError(f"Unknown document id {doc_id!r}.")

    def search_documents(self, query: str) -> list[dict[str, Any]]:
        self._check_access(tool="search")
        results = []
        for ds in self.store.datasources():
            for hit in self._search(ds, query, limit=10):
                if hit["kind"] in ("term", "table", "source"):
                    results.append({"id": f"{hit['kind']}:{hit['id']}", "title": f"{hit['name']} ({ds['name']})", "url": f"ontology://{ds['name']}/{hit['kind']}/{hit['id']}"})
                elif hit["kind"] in ("attribute", "sql_attribute"):
                    t = self.store.one("SELECT tm.id FROM term tm WHERE tm.datasource_id = ? AND tm.name = ?", (ds["id"], hit.get("term")))
                    if t and not any(r["id"] == f"term:{t['id']}" for r in results):
                        results.append({"id": f"term:{t['id']}", "title": f"{hit['term']} ({ds['name']})", "url": f"ontology://{ds['name']}/term/{t['id']}"})
        return results[:10]


def _merged_patterns(saved: list[str] | None, added: list[str] | None) -> list[str] | None:
    """Saved patterns followed by the new ones, without repeats."""
    merged = list(dict.fromkeys([*split_patterns(saved), *split_patterns(added)]))
    return merged or None


def _num(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _sql_value(v: Any) -> str:
    return "'" + v.replace("'", "''") + "'" if isinstance(v, str) else json.dumps(v, default=str)


def _single_pk_column(table: dict[str, Any] | None) -> str | None:
    """Casefolded name of a table's primary key when it is a single column, else None.

    Composite primary keys stay unmarked: no single column identifies a row on its own, and marking
    one invites COUNT(DISTINCT ...) when counting rows.
    """
    keys = [str(k) for k in (table.get("pk") or [])] if table else []
    return keys[0].casefold() if len(keys) == 1 else None


def _column_line(a: dict[str, Any]) -> str:
    """`column [Label] TYPE, flags: description. Values: ...` for one attribute view from _column_view."""
    head = a["column"]
    if a.get("name") and a["name"].casefold() != a["column"].casefold():
        head += f" [{a['name']}]"
    flags = [a.get("type") or "?"]
    if a.get("primary_key"):
        flags.append("PRIMARY KEY")
    if a.get("partition_key"):
        flags.append("partition key")
    if a.get("pii"):
        flags.append("PII, values withheld")
    if a.get("unique_in_sample"):
        flags.append("unique")
    if a.get("no_values"):
        flags.append(a["no_values"])
    elif a.get("null_fraction"):
        flags.append(f"{round(a['null_fraction'] * 100)}% null")
    if a.get("format"):
        flags.append(f"format {a['format']}")
    line = f"{head} ({', '.join(flags)})"
    if a.get("description"):
        line += f": {a['description'].rstrip('.')}."
    if a.get("all_values"):
        line += " All values: " + ", ".join(_sql_value(v) for v in a["all_values"]) + "."
    elif a.get("sample_values"):
        line += " e.g. " + ", ".join(_sql_value(v) for v in a["sample_values"]) + "."
    if a.get("range_in_sample"):
        line += f" Range {a['range_in_sample'][0]} to {a['range_in_sample'][1]}."
    if a.get("holds_lists"):
        line += " " + a["holds_lists"]
    return line


def _attributes_in_several_tables(term_views: list[dict[str, Any]]) -> list[str]:
    """Notes for attributes whose name appears on more than one table in the context.

    Wide schemas often copy a field into several tables (a school's charter funding type in the
    school directory and in the meal-program file). The copies can disagree, so the model should
    take the one from the table the question is about rather than whichever it saw first.
    """
    cols = []
    for v in term_views:
        table = v.get("table")
        for a in v.get("attributes") or []:
            if isinstance(a, dict) and table:
                values = {x.casefold() for x in (a.get("all_values") or a.get("sample_values") or []) if isinstance(x, str) and len(x) >= 3}
                cols.append((table, f"{table}.{a['column']}", a["name"].casefold(), values, bool(a.get("all_values"))))
    notes = []
    for i, a in enumerate(cols):
        for b in cols[i + 1:]:
            if a[0] == b[0]:
                continue
            shared = a[3] & b[3]
            # The same label alone is not enough ("Name" on products and on customers): the values must overlap.
            same_label = a[2] == b[2] and shared
            # Two small code lists that mostly hold the same values are the same field under different names.
            same_codes = a[4] and b[4] and len(shared) >= 2 and len(shared) >= 0.5 * min(len(a[3]), len(b[3]))
            if same_label or same_codes:
                notes.append(
                    f"{a[1]} and {b[1]} hold the same field in different tables and may disagree; "
                    "use the one from the table (or records) the question names."
                )
    return notes[:8]


_MIN_SIMILAR_SHARED = 3
_MIN_SIMILAR_JACCARD = 0.5
_MIN_SIMILAR_CONTAINMENT = 0.8
_MAX_SIMILAR_WIDTH_RATIO = 2.0
_SIMILAR_PER_TABLE = 3
_MAX_SIMILAR_DIFF_COLS = 6


def _table_with_rows(table: dict[str, Any]) -> str:
    name = _label(table.get("schema_name"), table["name"])
    rows = table.get("row_count")
    return f"{name} ({rows} rows)" if rows is not None else name


def _only_columns_note(label: str, columns: list[str]) -> str:
    if not columns:
        return f"{label} has no columns of its own"
    shown = ", ".join(columns[:_MAX_SIMILAR_DIFF_COLS])
    if len(columns) > _MAX_SIMILAR_DIFF_COLS:
        shown += f" and {len(columns) - _MAX_SIMILAR_DIFF_COLS} more"
    return f"only {label} has {shown}"


def _similar_table_notes(
    targets: list[dict[str, Any]],
    catalog: list[dict[str, Any]],
    columns_by_table: dict[str, list[dict[str, Any]]],
) -> list[str]:
    """Warn when a queried table has near-copies in the same datasource (e.g. current vs archive).

    Adapted from NVIDIA Auto Ontology's sibling-table check: compares tables by casefolded column
    names and reports shared column count, row counts, and columns unique to each side.
    """
    col_maps = {
        t["id"]: {c["name"].casefold(): c["name"] for c in columns_by_table.get(t["id"], [])}
        for t in catalog
    }
    notes: list[str] = []
    seen_pairs: set[frozenset[str]] = set()
    for table in targets:
        mine = col_maps.get(table["id"], {})
        if not mine:
            continue
        matches: list[tuple[float, str, dict[str, Any], int, list[str], list[str]]] = []
        for other in catalog:
            if other["id"] == table["id"]:
                continue
            theirs = col_maps.get(other["id"], {})
            shared = mine.keys() & theirs.keys()
            if len(shared) < _MIN_SIMILAR_SHARED:
                continue
            jaccard = len(shared) / len(mine.keys() | theirs.keys())
            narrow, wide = sorted((len(mine), len(theirs)))
            contained = (
                len(shared) / narrow >= _MIN_SIMILAR_CONTAINMENT
                and wide <= _MAX_SIMILAR_WIDTH_RATIO * narrow
            )
            if jaccard < _MIN_SIMILAR_JACCARD and not contained:
                continue
            only_here = [mine[k] for k in mine if k not in shared]
            only_there = [theirs[k] for k in theirs if k not in shared]
            matches.append((jaccard, _label(other.get("schema_name"), other["name"]), other, len(shared), only_here, only_there))
        matches.sort(key=lambda m: (-m[0], m[1]))
        here_label = _label(table.get("schema_name"), table["name"])
        for _, there_label, other, shared_n, only_here, only_there in matches[:_SIMILAR_PER_TABLE]:
            pair = frozenset((table["id"], other["id"]))
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            notes.append(
                f"{_table_with_rows(table)} and {_table_with_rows(other)} share {shared_n} columns; "
                f"{_only_columns_note(here_label, only_here)}; "
                f"{_only_columns_note(there_label, only_there)} — check which copy fits the question."
            )
    return notes


def _table_family_notes(
    targets: list[dict[str, Any]],
    catalog: list[dict[str, Any]],
    columns_by_table: dict[str, list[dict[str, Any]]],
    edges: list[Any],
) -> list[str]:
    """Warn when a queried table belongs to a prefix family of parallel schema copies."""
    families = detect_table_families(catalog, columns_by_table, edges)
    if not families:
        return []
    by_id = {t["id"]: t for t in catalog}
    notes: list[str] = []
    seen: set[str] = set()
    for table in targets:
        tid = table["id"]
        if tid in seen:
            continue
        fam = families.family_of(tid)
        if fam is None:
            continue
        seen.add(tid)
        twins = families.twins_of(tid)
        if twins:
            twin_labels = [
                f"{_table_with_rows(by_id[other_id])} (family '{prefix}')"
                for prefix, other_id, _ in twins
                if other_id in by_id
            ]
            notes.append(
                f"{_table_with_rows(table)} belongs to prefix family '{fam.prefix}' "
                f"(twin of {', '.join(twin_labels)}); do not mix tables across prefix families in one query."
            )
        else:
            siblings = families.sibling_prefixes(tid)
            if siblings:
                notes.append(
                    f"{_table_with_rows(table)} belongs to prefix family '{fam.prefix}' "
                    f"(parallel prefix families in this schema: {', '.join(siblings)}); "
                    "do not mix tables across prefix families in one query."
                )
    return notes


def _nulled(tree: exp.Expression) -> exp.Expression:
    """*tree* with the "?" of a masked value as NULL, so a stored expression can be checked again."""
    return tree.transform(lambda n: exp.Null() if isinstance(n, exp.Placeholder) else n)


def _sql_attr_view(s: dict[str, Any]) -> dict[str, Any]:
    v = s.get("validation") or {}
    return {
        "name": s["name"],
        "kind": s["kind"],
        "status": s["status"],
        "description": s.get("description"),
        "expression": s["expression"],
        "validated": bool(v.get("ok")),
        **({"matching_rows": v["matching_rows"]} if "matching_rows" in v else {}),
    }


def _markdown_term(data: dict[str, Any]) -> str:
    lines = [f"# {data['name']} ({data['status']})", "", data.get("description") or "", ""]
    if data.get("synonyms"):
        lines.append(f"Synonyms: {', '.join(data['synonyms'])}")
    if data.get("table"):
        lines.append(f"Table: {data.get('table')}")
    lines.append("")
    lines.append("## Attributes")
    for a in data.get("attributes") or []:
        samples = a.get("all_values") or a.get("sample_values") or []
        lines.append(f"- {a['name']}: `{a['column']}` ({a.get('type')})" + (f" e.g. {', '.join(map(str, samples[:5]))}" if samples else ""))
    if data.get("sql_attributes"):
        lines += ["", "## SQL attributes"]
        for s in data["sql_attributes"]:
            lines.append(f"- {s['name']} [{s['kind']}, {s['status']}]: `{s['expression']}` — {s.get('description') or ''}")
    if data.get("body"):
        lines += ["", data["body"]]
    if data.get("relations"):
        lines += ["", "## Relations"]
        for r in data["relations"]:
            arrow = "→" if r["direction"] == "outgoing" else "←"
            lines.append(f"- {r['relation']} {arrow} {r['term']}")
    if data.get("sources"):
        lines += ["", "## Sources"]
        for src in data["sources"]:
            lines.append(f"- {src.get('title', src.get('id'))}" + (f" ({src['locator']})" if src.get("locator") else ""))
    if data.get("related_terms"):
        lines += ["", "## Related"]
        for r in data["related_terms"]:
            lines.append(f"- {', '.join(r['terms']) or '(unmodeled table)'} via {r['join']} ({r['multiplicity']})")
    return "\n".join(lines)
