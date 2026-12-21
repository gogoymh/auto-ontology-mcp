"""One read-only query over several registered datasources.

SQLite sources are attached read-only. Other engines are copied, with a single-table filter pushed
down only when it is certainly the same predicate, into a private database that is deleted afterwards.
The combined statement runs in SQLite. A query that never qualifies a table with a datasource name
does not reach this module.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import tempfile
import threading
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlglot import exp

from . import files, structure
from .datasources import error_kind, json_value, short_error
from .errors import OntologyError
from .functions import is_safe
from .knowledge import RETIRED_STATUSES
from .sqlcheck import (
    SqlGuardError,
    _coarse_type,
    guard_readonly,
    guard_sources,
    mask_pii_literals,
    mask_text,
    parse_one,
    pii_reads,
    refuse_executable_comments,
)
from .store import new_id, now
from .validation import Validator

logger = logging.getLogger(__name__)

_EMPTY_GROUNDING = {"terms": [], "draft_terms": [], "sql_attributes": [], "saved_queries": [], "unmodeled_columns": []}
_COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Like)
_PUSHDOWN_COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)
_NAME_DOT = re.compile(r"(?<![A-Za-z0-9_])(?:\"|`|\[)?{name}(?:\"|`|\])?\s*\.", re.IGNORECASE)


class _SkipRemoteProbeError(RuntimeError):
    """Raised internally to skip data probes that touch an unattached non-SQLite shell table."""


@dataclass
class Route:
    """How a statement that mentions a datasource name should run."""

    kind: str
    sql: str
    original: str
    notes: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    anchor: str = ""


@dataclass
class _VirtualCatalog:
    all_columns: list[dict[str, Any]]
    relationships: list[dict[str, Any]]
    attributes: list[dict[str, Any]]
    sql_attributes: list[dict[str, Any]]
    catalog_tables: list[tuple[str, str]]
    query_tables: list[dict[str, Any]]
    by_source: dict[str, list[dict[str, Any]]]
    history_cb: Any
    example_queries: list[dict[str, Any]] = field(default_factory=list)


def mentions(sql: str, names: list[str]) -> bool:
    """Whether *sql* writes a registered datasource name immediately before a dot.

    A string scan only. The caller does not parse when this is false.
    """
    if not sql or not names:
        return False
    for name in names:
        if name and _NAME_DOT.pattern and re.search(_NAME_DOT.pattern.format(name=re.escape(name)), sql):
            return True
    return False


def decide(svc: Any, sql: str, anchor: dict[str, Any]) -> Route:
    """Tell a cross-source query from one that only looks qualified.

    A schema of *anchor* wins over a datasource of the same name. A query that only touches *anchor*,
    qualified with *anchor*'s own name, drops that qualifier and stays on today's path. Neither case
    reads another datasource.
    """
    registered = {d["name"].casefold(): d["name"] for d in svc.store.datasources()}
    schemas = {
        (t.get("schema_name") or "").casefold()
        for t in svc.store.tables(anchor["id"])
        if t.get("schema_name")
    }
    anchor_name = anchor["name"]
    anchor_key = anchor_name.casefold()
    try:
        tree = _parse_any(sql, svc.dialect(anchor))
    except SqlGuardError:
        return Route(kind="stay", sql=sql, original=sql, anchor=anchor_name)
    foreign: list[str] = []
    schema_notes: list[str] = []
    strip = False
    for table in tree.find_all(exp.Table):
        qual = _qualifier(table)
        if not qual:
            continue
        key = qual.casefold()
        is_schema = key in schemas
        is_source = key in registered
        if is_schema and (is_source or key == anchor_key):
            if is_source and key != anchor_key:
                schema_notes.append(
                    f"{qual} is a schema of {anchor_name}, so the query reads that schema and not the datasource {registered[key]}."
                )
            elif key == anchor_key:
                schema_notes.append(
                    f"{qual} is a schema of {anchor_name}, so the qualifier names that schema."
                )
            continue
        if is_schema:
            continue
        if key == anchor_key:
            strip = True
            continue
        if is_source:
            foreign.append(registered[key])
    if foreign:
        rewritten, sources = _rewrite(tree, anchor_name, registered, schemas)
        return Route(
            kind="cross", sql=rewritten, original=sql, notes=schema_notes,
            sources=sources, anchor=anchor_name,
        )
    if strip:
        _strip_anchor(tree, anchor_key)
        return Route(kind="stay", sql=tree.sql(dialect=svc.dialect(anchor)), original=sql, notes=schema_notes, anchor=anchor_name)
    return Route(kind="stay", sql=sql, original=sql, notes=schema_notes, anchor=anchor_name)


def _virtual_catalog(svc: Any, route: Route) -> _VirtualCatalog:
    all_columns: list[dict[str, Any]] = []
    relationships: list[dict[str, Any]] = []
    attributes: list[dict[str, Any]] = []
    sql_attributes: list[dict[str, Any]] = []
    example_queries: list[dict[str, Any]] = []
    catalog_tables: list[tuple[str, str]] = []
    query_tables: list[dict[str, Any]] = []
    by_source: dict[str, list[dict[str, Any]]] = {}
    history_cb = None

    for name in route.sources:
        ds = svc.ds(name)
        if svc.knowledge.is_knowledge(ds):
            svc.knowledge.index.sync()
        ds_name = ds["name"]
        cols, rels, attrs, sql_attrs, examples = svc._validator_inputs(ds)
        scoped_cols: list[dict[str, Any]] = []
        for col in cols:
            if str(col.get("id") or "").startswith("builtin:"):
                continue
            copied = {**col, "schema_name": ds_name, "datasource_name": ds_name}
            scoped_cols.append(copied)
            all_columns.append(copied)
            catalog_tables.append((ds_name, col["table_name"]))
        by_source[name] = scoped_cols

        for tbl in svc.store.tables(ds["id"]):
            catalog_tables.append((ds_name, tbl["name"]))
            vs = tbl.get("view_sources")
            scoped_vs = [[ds_name, vname] for _s, vname in vs] if isinstance(vs, list) else vs
            query_tables.append({**tbl, "schema_name": ds_name, "view_sources": scoped_vs})

        for rel in rels:
            relationships.append({**rel, "source_schema": ds_name, "target_schema": ds_name})
        for attr in attrs:
            attributes.append({**attr, "schema_name": ds_name})
        for sa in sql_attrs:
            sql_attributes.append({**sa, "schema_name": ds_name})
        example_queries.extend(examples)

        if history_cb is None and svc.knowledge.is_knowledge(ds):
            raw_probe = svc.knowledge.history_probe(ds)
            if raw_probe is not None:
                kname_cf = ds_name.casefold()

                def _history(ref: str, _probe: Any = raw_probe, _kcf: str = kname_cf) -> Any:
                    if "." in ref:
                        sch, tbl = ref.split(".", 1)
                        if sch.casefold() != _kcf:
                            return None
                        return _probe(tbl)
                    return _probe(ref)

                history_cb = _history

    return _VirtualCatalog(
        all_columns=all_columns,
        relationships=relationships,
        attributes=attributes,
        sql_attributes=sql_attributes,
        catalog_tables=list(dict.fromkeys(catalog_tables)),
        query_tables=query_tables,
        by_source=by_source,
        history_cb=history_cb,
        example_queries=example_queries,
    )


def _guard_cross_route(route: Route, catalog_tables: list[tuple[str, str]]) -> exp.Expression:
    # The combined SQL is checked as SQLite, but its filters may reach a remote MySQL source.
    refuse_executable_comments(route.original)
    guard_readonly(route.original, "sqlite")
    tree = guard_readonly(route.sql, "sqlite")
    guard_sources(tree, catalog_tables)
    return tree


def _review_status(grounding: dict[str, Any]) -> list[dict[str, Any]]:
    """Each grounded Term's review status; same-named Terms of two datasources stay separate entries."""
    return [
        {"term": t["term"], "status": t.get("status", "draft"), **({"datasource": t["datasource"]} if t.get("datasource") else {})}
        for t in grounding.get("terms", [])
    ]


def _append_unique(target: list[str], extra: list[str]) -> None:
    for item in extra:
        if item and item not in target:
            target.append(item)


def _validate_with_catalog(
    svc: Any,
    route: Route,
    *,
    vc: _VirtualCatalog,
    question: str | None = None,
    current: bool = False,
    probe: bool = True,
) -> dict[str, Any]:
    notes = ["The combined query runs in SQLite.", *route.notes]
    warnings: list[str] = []
    anchor_ds = svc.ds(route.anchor)
    try:
        tree = _guard_cross_route(route, vc.catalog_tables)
    except SqlGuardError as exc:
        _dialect_warning(route.original, svc, route, warnings)
        return {
            "valid": False,
            "errors": [str(exc)],
            "warnings": warnings,
            "notes": notes,
            "grounding": dict(_EMPTY_GROUNDING),
            "applied_joins": [],
            "term_review_status": [],
            "verification_questions": [],
        }

    _dialect_warning(route.original, svc, route, warnings)
    applied_joins = svc._extract_applied_joins(tree)

    with tempfile.TemporaryDirectory(prefix="aom-cross-") as tmp:
        con, shell_sources = _open_probe_connection(svc, route, vc.by_source, Path(tmp))
        try:
            def _run_probe(probe_sql: str) -> list[list[Any]]:
                is_dry_run = probe_sql.rstrip().upper().endswith("LIMIT 0")
                if not is_dry_run and shell_sources:
                    try:
                        p_tree = parse_one(probe_sql, "sqlite")
                    except Exception as exc:  # noqa: BLE001
                        raise _SkipRemoteProbeError() from exc
                    if any((t.db or "").casefold() in shell_sources for t in p_tree.find_all(exp.Table)):
                        raise _SkipRemoteProbeError()
                timer = threading.Timer(svc.settings.query_timeout_s, con.interrupt)
                timer.daemon = True
                timer.start()
                try:
                    cur = con.execute(probe_sql)
                    return [[json_value(v) for v in row] for row in cur.fetchmany(1000)]
                finally:
                    timer.cancel()

            validator = Validator(
                dialect="sqlite",
                catalog_columns=vc.all_columns,
                relationships=vc.relationships,
                attributes=vc.attributes,
                sql_attributes=vc.sql_attributes,
                example_queries=vc.example_queries,
                run=_run_probe,
                history=vc.history_cb,
                cross_source=True,
            )
            res = validator.validate(route.sql, probe=probe, scale=True, question=question, current=current)
        finally:
            con.close()

    errors = list(res["errors"])
    merged_warnings = list(warnings)
    _append_unique(merged_warnings, res["warnings"])
    # Catalog-backed literal checks only for remote shell sources where live probes were skipped.
    if shell_sources:
        _append_unique(merged_warnings, _literal_warnings(tree, vc.by_source, only_sources=shell_sources))
    _append_unique(merged_warnings, _join_key_warnings(tree, vc.by_source))

    merged_notes = list(notes)
    _append_unique(merged_notes, res["notes"])

    grounding = res.get("grounding") or dict(_EMPTY_GROUNDING)
    for k, default in _EMPTY_GROUNDING.items():
        grounding.setdefault(k, list(default))
    term_review_status = _review_status(grounding)
    verification_questions = svc._verification_questions(anchor_ds, grounding, merged_warnings, [])

    logger.info(
        "cross-source validate %s: errors=%d warnings=%d sources=%s",
        route.anchor, len(errors), len(merged_warnings), ", ".join(route.sources),
    )
    return {
        "valid": not errors,
        "errors": errors,
        "warnings": merged_warnings,
        "notes": merged_notes,
        "grounding": grounding,
        "applied_joins": applied_joins,
        "term_review_status": term_review_status,
        "verification_questions": verification_questions,
    }


def validate(svc: Any, route: Route, question: str | None = None) -> dict[str, Any]:
    """Check a cross-source statement without copying rows from a non-SQLite source."""
    vc = _virtual_catalog(svc, route)
    return _validate_with_catalog(svc, route, vc=vc, question=question, current=False, probe=True)


def execute(
    svc: Any,
    route: Route,
    *,
    question: str | None = None,
    max_rows: int = 100,
    authorized: bool = False,
    policy: str = "explore",
    principal: str | None = None,
    current: bool = False,
) -> dict[str, Any]:
    """Run *route* and return the same shape as ``OntologyService.run_sql``."""
    for name in route.sources:
        svc._check_access(principal=principal, datasource=name, tool="run_sql")
    anchor = svc.ds(route.anchor)
    has_knowledge = any(svc.knowledge.is_knowledge(svc.ds(name)) for name in route.sources)
    if has_knowledge:
        svc.knowledge.index.sync()
        if policy == "report":
            authorized = True

    vc = _virtual_catalog(svc, route)
    try:
        tree = _guard_cross_route(route, vc.catalog_tables)
    except SqlGuardError as exc:
        raise OntologyError(str(exc)) from exc

    eff_current = bool(current) and has_knowledge
    settled = eff_current or (bool(authorized) and has_knowledge)
    static = _validate_with_catalog(
        svc,
        route,
        vc=vc,
        question=question,
        current=settled,
        probe=(policy in ("verify", "report")),
    )

    qid = new_id("q")
    masked = mask_pii_literals(route.sql, vc.all_columns, "sqlite")
    logged_sql = masked.sql if masked.columns else route.original
    logged_question = mask_text(question, masked.values)
    if masked.columns:
        logger.info("Masked PII values in the logged cross-source query %s: %s", qid, ", ".join(masked.columns))
    logger.info("cross-source query %s reads %s", qid, ", ".join(route.sources))

    term_review_status = static.get("term_review_status") or _review_status(static["grounding"])
    terms_used = [t["term"] for t in term_review_status]

    if policy in ("verify", "report") and not static.get("valid"):
        svc.store.insert(
            "query_log",
            {
                "id": qid,
                "datasource_id": anchor["id"],
                "question": logged_question,
                "sql": logged_sql,
                "status": "blocked",
                "error": "; ".join(static["errors"]),
                "terms": terms_used,
                "executed_at": now(),
            },
        )
        return _result(
            qid, anchor, policy, blocked=True, static=static, columns=[], rows=[], truncated=False,
        )

    cap = max(1, min(int(max_rows or 100), svc.settings.max_rows))
    try:
        ran = _run_combined(svc, route, authorized=authorized, current=eff_current, cap=cap)
    except Exception as exc:  # noqa: BLE001
        err = str(exc) if isinstance(exc, OntologyError) else short_error(exc)
        read = pii_reads(route.sql, vc.query_tables, vc.all_columns, "sqlite")
        if read:
            logger.info("Withheld the database error of the logged cross-source query %s: it reads %s", qid, ", ".join(read))
        logged_error = f"{error_kind(exc)}: [pii]" if read else mask_text(err, masked.values)
        svc.store.insert(
            "query_log",
            {
                "id": qid,
                "datasource_id": anchor["id"],
                "question": logged_question,
                "sql": logged_sql,
                "status": "error",
                "error": logged_error,
                "terms": terms_used,
                "executed_at": now(),
            },
        )
        if isinstance(exc, OntologyError):
            raise
        raise OntologyError(f"The database returned an error: {err}. Call validate_sql for details.") from exc

    raw_rows = ran["rows"]
    warnings = list(static["errors"]) + list(static["warnings"])
    disputed_warnings = _disputed(svc, route, authorized)
    _append_unique(warnings, disputed_warnings)
    for name in route.sources:
        ds = svc.ds(name)
        resolved_url = _resolve_datasource_url(svc, ds, raise_on_missing=False)
        stale = svc.connections.copies.stale(ds["id"], resolved_url)
        if stale and stale not in warnings:
            warnings.append(stale)

    is_empty = not raw_rows
    is_empty_agg = (
        not is_empty
        and tree.find(exp.Where) is not None
        and structure.is_aggregate_over_nothing(tree, raw_rows)
    )
    if static.get("valid") and (is_empty or is_empty_agg):
        extra_empty = _diagnose_empty_cross_source(
            svc,
            route,
            vc=vc,
            tree=tree,
            is_empty_agg=is_empty_agg,
            settled=settled,
            question=question,
            existing_warnings=warnings,
        )
        _append_unique(warnings, extra_empty)

    rows = raw_rows
    pii_mode = getattr(svc.settings, "pii_result_mode", "allow")
    pii_masked: list[str] = []
    if pii_mode in ("mask", "redact", "block") and rows:
        rows, pii_masked = svc._protect_pii_rows(
            anchor, route.sql, ran["columns"], rows, "sqlite", mode=pii_mode, catalog_columns=vc.all_columns,
        )

    notes = list(static["notes"])
    if ran["truncated"]:
        notes.append(f"Only the first {cap} rows are shown; do not present them as a complete list or total.")
    svc.store.insert(
        "query_log",
        {
            "id": qid,
            "datasource_id": anchor["id"],
            "question": logged_question,
            "sql": logged_sql,
            "status": "ok",
            "row_count": len(rows),
            "truncated": ran["truncated"],
            "terms": terms_used,
            "executed_at": now(),
        },
    )
    verification_questions = svc._verification_questions(
        anchor, static["grounding"], warnings, disputed_warnings
    )
    out = _result(
        qid,
        anchor,
        policy,
        blocked=False,
        static=static,
        columns=ran["columns"],
        rows=rows,
        truncated=ran["truncated"],
        warnings=warnings,
        notes=notes,
        verification_questions=verification_questions,
    )
    if pii_masked:
        out["pii_masked_columns"] = pii_masked
    if authorized:
        out["authorized_only"] = True
    if current:
        out["current_only"] = True
    if disputed_warnings:
        out["disputed_warnings"] = disputed_warnings
    svc._remember_result(
        qid,
        anchor,
        route.original,
        question,
        rows,
        ran["truncated"],
        dialect="sqlite",
        datasources=list(route.sources),
        principal=principal,
    )
    return out


def _diagnose_empty_cross_source(
    svc: Any,
    route: Route,
    *,
    vc: _VirtualCatalog,
    tree: exp.Expression,
    is_empty_agg: bool,
    settled: bool,
    question: str | None,
    existing_warnings: list[str],
) -> list[str]:
    added: list[str] = []
    with tempfile.TemporaryDirectory(prefix="aom-cross-") as tmp:
        con, shell_sources = _open_probe_connection(svc, route, vc.by_source, Path(tmp))
        try:
            def _run_probe(probe_sql: str) -> list[list[Any]]:
                is_dry_run = probe_sql.rstrip().upper().endswith("LIMIT 0")
                if not is_dry_run and shell_sources:
                    try:
                        p_tree = parse_one(probe_sql, "sqlite")
                    except Exception as exc:  # noqa: BLE001
                        raise _SkipRemoteProbeError() from exc
                    if any((t.db or "").casefold() in shell_sources for t in p_tree.find_all(exp.Table)):
                        raise _SkipRemoteProbeError()
                cur = con.execute(probe_sql)
                return [[json_value(v) for v in row] for row in cur.fetchmany(1000)]

            validator = Validator(
                dialect="sqlite",
                catalog_columns=vc.all_columns,
                relationships=vc.relationships,
                attributes=vc.attributes,
                sql_attributes=vc.sql_attributes,
                example_queries=vc.example_queries,
                run=_run_probe,
                history=vc.history_cb,
                cross_source=True,
            )
            literal_check = validator.validate(route.sql, probe=True, question=question, current=settled)
            _append_unique(added, [w for w in literal_check["warnings"] if w not in existing_warnings])
            if is_empty_agg or tree.find(exp.Where, exp.Having) is not None:
                prior = [*existing_warnings, *added]
                empty_warnings = validator.diagnose_empty_result(
                    tree,
                    aggregate=is_empty_agg,
                    existing_warnings=prior,
                )
                _append_unique(added, [w for w in empty_warnings if w not in prior])
        finally:
            con.close()
    return added


def _result(
    qid: str,
    anchor: dict[str, Any],
    policy: str,
    *,
    blocked: bool,
    static: dict[str, Any],
    columns: list[str],
    rows: list[list[Any]],
    truncated: bool,
    warnings: list[str] | None = None,
    notes: list[str] | None = None,
    verification_questions: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "query_id": qid,
        "datasource": anchor["name"],
        "policy": policy,
        "blocked": blocked,
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "truncated": truncated,
        "warnings": warnings if warnings is not None else list(static["warnings"]),
        "notes": notes if notes is not None else list(static["notes"]),
        "grounding": static["grounding"],
        "applied_joins": list(static.get("applied_joins") or []),
        "term_review_status": list(static.get("term_review_status") or []),
        "verification_questions": (
            verification_questions
            if verification_questions is not None
            else list(static.get("verification_questions") or [])
        ),
        **({"errors": list(static["errors"])} if blocked else {}),
    }


def _parse_any(sql: str, dialect: str | None) -> exp.Expression:
    try:
        return parse_one(sql, dialect)
    except Exception as first:  # noqa: BLE001
        try:
            return parse_one(sql, "sqlite")
        except Exception:
            raise SqlGuardError(str(first).splitlines()[0]) from first


def _qualifier(table: exp.Table) -> str:
    catalog = table.args.get("catalog")
    db = table.args.get("db")
    if catalog is not None and getattr(catalog, "name", None):
        return str(catalog.name)
    if db is not None and getattr(db, "name", None):
        return str(db.name)
    return ""


def _rewrite(
    tree: exp.Expression, anchor: str, registered: dict[str, str], schemas: set[str]
) -> tuple[str, list[str]]:
    cloned = tree.copy()
    ctes = {c.alias_or_name.casefold() for c in cloned.find_all(exp.CTE) if c.alias_or_name}
    sources: list[str] = []

    def add(name: str) -> None:
        if name not in sources:
            sources.append(name)

    for table in list(cloned.find_all(exp.Table)):
        if not isinstance(table.this, exp.Identifier) or not table.name:
            continue
        if table.args.get("catalog") is not None and table.args.get("db") is not None:
            # Leave 3-part catalog.schema.table intact so guard_sources rejects it.
            continue
        if table.name.casefold() in ctes and not _qualifier(table):
            continue
        qual = _qualifier(table)
        key = qual.casefold()
        if not qual or key == anchor.casefold() or key in schemas:
            attach = anchor
        elif key in registered:
            attach = registered[key]
        else:
            continue
        add(attach)
        table.set("catalog", None)
        table.set("db", exp.to_identifier(attach))
    if anchor not in sources and _reads_unqualified(cloned, ctes):
        add(anchor)
    return cloned.sql(dialect="sqlite"), sources


def _reads_unqualified(tree: exp.Expression, ctes: set[str]) -> bool:
    for table in tree.find_all(exp.Table):
        if isinstance(table.this, exp.Identifier) and table.name and table.name.casefold() not in ctes and not _qualifier(table):
            return True
    return False


def _strip_anchor(tree: exp.Expression, anchor_key: str) -> None:
    for table in tree.find_all(exp.Table):
        if _qualifier(table).casefold() == anchor_key:
            table.set("catalog", None)
            table.set("db", None)


def _column_home(column: exp.Column, tree: exp.Expression) -> tuple[str, str] | None:
    """(datasource, table) for a column qualified by a table alias or by datasource.table."""
    alias = column.table
    if not alias:
        return None
    scope = column.find_ancestor(exp.Select) or tree
    for table in scope.find_all(exp.Table):
        if not table.name:
            continue
        source = _qualifier(table)
        if not source:
            continue
        if (table.alias_or_name or "").casefold() == alias.casefold() or table.name.casefold() == alias.casefold():
            return source, table.name
    for table in tree.find_all(exp.Table):
        if not table.name:
            continue
        source = _qualifier(table)
        if not source:
            continue
        if (table.alias_or_name or "").casefold() == alias.casefold() or table.name.casefold() == alias.casefold():
            return source, table.name
    return None


def _literal_warnings(
    tree: exp.Expression,
    by_source: dict[str, list[dict[str, Any]]],
    *,
    only_sources: set[str] | None = None,
) -> list[str]:
    warnings = []
    for compare in tree.find_all(*_COMPARISONS):
        column, literal = _column_and_literal(compare)
        if column is None or literal is None or not getattr(literal, "is_string", False):
            continue
        home = _column_home(column, tree)
        if home is None:
            continue
        if only_sources is not None and home[0].casefold() not in only_sources:
            continue
        col = _find_column(by_source, home[0], home[1], column.name)
        if col is None or not col.get("value_set_complete"):
            continue
        samples = [str(v) for v in (col.get("sample_values") or [])]
        if samples and str(literal.this) not in samples:
            shown = ", ".join(repr(s) for s in samples[:5])
            warnings.append(
                f"{home[0]}.{home[1]}.{col['name']} holds {shown}, and {literal.this!r} is not one of them. "
                f"Filter on one of those values."
            )
    return warnings


def _column_and_literal(node: exp.Expression) -> tuple[exp.Column | None, exp.Literal | None]:
    left, right = node.args.get("this"), node.args.get("expression")
    if isinstance(left, exp.Column) and isinstance(right, exp.Literal):
        return left, right
    if isinstance(right, exp.Column) and isinstance(left, exp.Literal):
        return right, left
    return None, None


def _find_column(by_source: dict[str, list[dict[str, Any]]], source: str, table: str, name: str) -> dict[str, Any] | None:
    source_cols = next((cols for s, cols in by_source.items() if s.casefold() == source.casefold()), [])
    for col in source_cols:
        if col["table_name"].casefold() == table.casefold() and col["name"].casefold() == name.casefold():
            return col
    return None


def _join_key_warnings(tree: exp.Expression, by_source: dict[str, list[dict[str, Any]]]) -> list[str]:
    warnings: list[str] = []
    for eq in tree.find_all(exp.EQ):
        left, right = eq.left, eq.right
        if not isinstance(left, exp.Column) or not isinstance(right, exp.Column):
            continue
        a_home, b_home = _column_home(left, tree), _column_home(right, tree)
        if a_home is None or b_home is None or a_home[0].casefold() == b_home[0].casefold():
            continue
        a = _find_column(by_source, *a_home, left.name)
        b = _find_column(by_source, *b_home, right.name)
        if a is None or b is None:
            continue
        _key_warning(a, b, warnings)
    return warnings


def _key_warning(a: dict[str, Any], b: dict[str, Any], warnings: list[str]) -> None:
    a_num, b_num = _is_number(a.get("data_type")), _is_number(b.get("data_type"))
    left, right = f"{a['table_name']}.{a['name']}", f"{b['table_name']}.{b['name']}"
    if a_num != b_num:
        warnings.append(
            f"Key format differs: {left} is {a.get('data_type') or 'unknown'} and {right} is "
            f"{b.get('data_type') or 'unknown'}, so 00123 and 123, or values that differ by case or spaces, "
            f"may not match. Cast both sides to the same text form before joining."
        )
        return
    a_samples, b_samples = _sample_set(a), _sample_set(b)
    if not a_samples or not b_samples:
        return
    shared = a_samples & b_samples
    ratio = len(shared) / min(len(a_samples), len(b_samples))
    if ratio < 0.05:
        warnings.append(
            f"Values of {left} and {right} barely overlap ({len(shared)} of {min(len(a_samples), len(b_samples))} "
            f"sampled values). Confirm they are the same kind of code, or the join drops rows."
        )


def _is_number(data_type: str | None) -> bool:
    return _coarse_type(data_type) in ("BIGINT", "DOUBLE", "BOOLEAN")


def _sample_set(col: dict[str, Any]) -> set[str]:
    values = col.get("sample_values") or []
    if not isinstance(values, list):
        return set()
    return {str(v).strip().casefold() for v in values if v is not None}


def _dialect_warning(sql: str, svc: Any, route: Route, warnings: list[str]) -> None:
    try:
        tree = parse_one(sql, "sqlite")
    except Exception:  # noqa: BLE001
        tree = None
    anchor = svc.ds(route.anchor)
    source_dialect = svc.dialect(anchor)
    if tree is None:
        return
    for node in tree.walk():
        if not isinstance(node, exp.Anonymous):
            continue
        name = str(node.name).split(".")[-1].strip('"`[]').casefold()
        if name and not is_safe(name, "sqlite") and is_safe(name, source_dialect):
            warnings.append(
                f"The combined query runs in SQLite, and {name} is a function of the {source_dialect} dialect. "
                f"Rewrite it with a SQLite function."
            )
            return


def _open_probe_connection(
    svc: Any, route: Route, by_source: dict[str, list[dict[str, Any]]], tmp_dir: Path
) -> tuple[sqlite3.Connection, set[str]]:
    """Open a read-only SQLite connection attaching local SQLite/file/knowledge files and empty shells for remote sources."""
    con = _open_sqlite(tmp_dir / "probe.sqlite")
    shell_sources: set[str] = set()
    try:
        for name in route.sources:
            ds = svc.ds(name)
            path = _sqlite_file(svc, ds, raise_on_missing_cred=False)
            if path is not None:
                _attach(con, path, name)
            else:
                shell_sources.add(name.casefold())
                shell = tmp_dir / f"{name}.sqlite"
                _empty_shell(shell, by_source.get(name, []))
                _attach(con, shell, name)
    except Exception:
        con.close()
        raise
    return con, shell_sources


def _run_combined(
    svc: Any, route: Route, *, authorized: bool, current: bool, cap: int
) -> dict[str, Any]:
    copy_cap = svc.settings.cross_source_rows
    with tempfile.TemporaryDirectory(prefix="aom-cross-") as tmp:
        con = _open_sqlite(Path(tmp) / "run.sqlite")
        try:
            for name in route.sources:
                ds = svc.ds(name)
                if _must_copy(svc, ds, authorized=authorized, current=current):
                    copied = Path(tmp) / f"{name}.sqlite"
                    _copy_source(svc, ds, copied, route, authorized=authorized, current=current, cap=copy_cap)
                    _attach(con, copied, name)
                else:
                    path = _sqlite_file(svc, ds, raise_on_missing_cred=True)
                    if path is None:
                        raise OntologyError(f"Datasource {name} has no SQLite file to attach and is not a copy source.")
                    _attach(con, path, name)
            timer = threading.Timer(svc.settings.query_timeout_s, con.interrupt)
            timer.daemon = True
            timer.start()
            try:
                cur = con.execute(route.sql)
                description = cur.description or []
                columns = [d[0] for d in description]
                fetched = cur.fetchmany(cap + 1)
            finally:
                timer.cancel()
            truncated = len(fetched) > cap
            rows = [[json_value(v) for v in row] for row in fetched[:cap]]
            return {"columns": columns, "rows": rows, "truncated": truncated}
        finally:
            con.close()


def _must_copy(svc: Any, ds: dict[str, Any], *, authorized: bool, current: bool) -> bool:
    if svc.knowledge.is_knowledge(ds) and (authorized or current):
        return True
    return _sqlite_file(svc, ds, raise_on_missing_cred=True) is None


def _resolve_datasource_url(svc: Any, ds: dict[str, Any], *, raise_on_missing: bool = True) -> str:
    raw = ds.get("url") or ""
    if not raw:
        return ""
    from .security import is_cred_ref, resolve_url

    if not is_cred_ref(raw):
        return raw
    try:
        resolver = getattr(svc.connections, "url_resolver", None)
        if callable(resolver):
            return str(resolver(raw))
        return resolve_url(raw, getattr(svc, "credentials", None))
    except OntologyError:
        if raise_on_missing:
            raise
        return ""


def _sqlite_file(svc: Any, ds: dict[str, Any], *, raise_on_missing_cred: bool = True) -> Path | None:
    if svc.knowledge.is_knowledge(ds):
        path = svc.knowledge.path
        return path if path.exists() else None
    url = _resolve_datasource_url(svc, ds, raise_on_missing=raise_on_missing_cred)
    if not url:
        return None
    if files.is_file_url(url):
        path = svc.connections.copies.path(ds["id"])
        return path if path.exists() else None
    if url.startswith("sqlite:///"):
        raw_path = url[len("sqlite:///"):]
        if raw_path and raw_path != ":memory:" and not raw_path.startswith("file:"):
            if "#" in raw_path or "?" in raw_path:
                return None
            path = Path(raw_path).expanduser()
            return path if path.exists() else None
    try:
        from sqlalchemy.engine import make_url

        parsed = make_url(url)
        if parsed.get_backend_name() == "sqlite" and parsed.database and parsed.database != ":memory:":
            db = parsed.database
            if db.startswith("file:"):
                db = urllib.parse.unquote(db[5:].split("?", 1)[0])
            if "#" in db or "?" in db:
                return None
            path = Path(db).expanduser()
            return path if path.exists() else None
    except Exception:  # noqa: BLE001
        return None
    return None


def _open_sqlite(path: Path) -> sqlite3.Connection:
    """Open *path* with URI support so ATTACH can take a read-only URI."""
    uri = "file:" + urllib.parse.quote(str(path), safe="/:")
    return sqlite3.connect(uri, uri=True)


def _attach(con: sqlite3.Connection, path: Path, name: str) -> None:
    # The connection must have been opened with URI support (see _open_sqlite).
    uri = "file:" + urllib.parse.quote(str(path), safe="/:") + "?mode=ro"
    con.execute(f"ATTACH DATABASE ? AS {_quote(name)}", (uri,))


def _empty_shell(path: Path, columns: list[dict[str, Any]]) -> None:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for col in columns:
        if col.get("pseudo"):
            continue
        grouped.setdefault(col["table_name"], []).append(col)
    con = sqlite3.connect(path)
    try:
        if not grouped:
            return
        for table, cols in grouped.items():
            body = ", ".join(f"{_quote(c['name'])} {_sqlite_type(c.get('data_type'))}" for c in cols)
            con.execute(f"CREATE TABLE {_quote(table)} ({body})")
        con.commit()
    finally:
        con.close()


def _copy_source(
    svc: Any, ds: dict[str, Any], dest: Path, route: Route, *, authorized: bool, current: bool, cap: int
) -> None:
    columns = svc.store.columns_for_datasource(ds["id"])
    grouped: dict[str, list[dict[str, Any]]] = {}
    for col in columns:
        grouped.setdefault(col["table_name"], []).append(col)
    tree = parse_one(route.sql, "sqlite")
    wanted = _tables_of(tree, ds["name"])
    if not wanted:
        wanted = set(grouped)
    fact_tables = svc.knowledge.fact_tables(ds) if svc.knowledge.is_knowledge(ds) else {}
    dialect = svc.dialect(ds)
    con = sqlite3.connect(dest)
    try:
        for table in wanted:
            cols = next((v for k, v in grouped.items() if k.casefold() == table.casefold()), [])
            names = _needed_columns(tree, ds["name"], table, cols)
            where = _pushdown(tree, ds["name"], table, dialect, cols=cols)
            status = _status_filter(fact_tables, table, authorized=authorized, current=current)
            if status and where:
                where = f"({where}) AND ({status})"
            elif status:
                where = status
            selected = ", ".join(_quote(n) for n in names) if names else "*"
            statement = f"SELECT {selected} FROM {_quote(table)}"
            if where:
                statement += f" WHERE {where}"
            result = svc.connections.run_readonly(ds, statement, max_rows=cap)
            if result.truncated:
                raise OntologyError(
                    f"Table {ds['name']}.{table} has more than {cap} rows, so the cross-source query was refused "
                    f"rather than run on a part. Filter or aggregate {table}, or raise AUTO_ONTOLOGY_CROSS_SOURCE_ROWS."
                )
            out_names = names or list(result.columns)
            if not out_names:
                out_names = ["_empty"]
            body = ", ".join(
                f"{_quote(n)} {_sqlite_type(next((c.get('data_type') for c in cols if c['name'].casefold() == n.casefold()), None))}"
                for n in out_names
            )
            con.execute(f"CREATE TABLE {_quote(table)} ({body})")
            if result.rows:
                placeholders = ", ".join("?" for _ in out_names)
                con.executemany(
                    f"INSERT INTO {_quote(table)} VALUES ({placeholders})",
                    [tuple(_bind(v) for v in row) for row in result.rows],
                )
        con.commit()
    finally:
        con.close()


def _tables_of(tree: exp.Expression, source: str) -> set[str]:
    found = set()
    for table in tree.find_all(exp.Table):
        if table.name and _qualifier(table).casefold() == source.casefold():
            found.add(table.name)
    return found


def _needed_columns(tree: exp.Expression, source: str, table: str, cols: list[dict[str, Any]]) -> list[str]:
    if not cols:
        return []
    if any(isinstance(node, exp.Star) for node in tree.find_all(exp.Star)):
        return [c["name"] for c in cols]
    # A NATURAL JOIN matches on every shared column name without naming any of them: dropping an
    # unreferenced column from the copy would turn it into a cross join.
    if any(str(j.args.get("method") or "").upper() == "NATURAL" for j in tree.find_all(exp.Join)):
        logger.info("cross-source copy of %s.%s keeps every column for a NATURAL JOIN", source, table)
        return [c["name"] for c in cols]
    referenced = {c.name.casefold() for c in tree.find_all(exp.Column) if c.name}
    for join in tree.find_all(exp.Join):
        for u in join.args.get("using") or []:
            uname = getattr(u, "name", None)
            if uname:
                referenced.add(str(uname).casefold())
    used = [c["name"] for c in cols if c["name"].casefold() in referenced]
    return used or [c["name"] for c in cols]


def _pushdown(
    tree: exp.Expression,
    source: str,
    table: str,
    dialect: str | None,
    *,
    cols: list[dict[str, Any]] | None = None,
) -> str | None:
    """Push down top-level AND WHERE predicates on *(source, table)* only when semantically identical.

    Pushdown is permitted only when ALL of the following hold:
    1. *(source, table)* appears exactly once in the entire query AST (no self-joins, no multi-branch
       UNION/INTERSECT/EXCEPT reads, no outer + subquery double references).
    2. The enclosing SELECT does not sit inside a SetOperation, NOT, OR, EXISTS, IN, or another SELECT.
    3. The table is not on the nullable side of any LEFT, RIGHT, or FULL OUTER JOIN.
    4. Each pushed conjunct is a top-level AND comparison against literals over the table's single alias
       and contains no OR, NOT, IS NULL, or subquery.
    """
    matches = [
        t
        for t in tree.find_all(exp.Table)
        if isinstance(t.this, exp.Identifier)
        and t.name
        and t.name.casefold() == table.casefold()
        and _qualifier(t).casefold() == source.casefold()
    ]
    if len(matches) != 1:
        return None
    target = matches[0]
    select = target.find_ancestor(exp.Select)
    if select is None:
        return None

    anc = select.parent
    while anc is not None:
        if isinstance(anc, (exp.SetOperation, exp.Not, exp.Or, exp.Exists, exp.In, exp.Where, exp.Having, exp.Join)):
            return None
        if isinstance(anc, exp.Select):
            return None
        anc = anc.parent

    from_ = select.args.get("from_") or select.args.get("from")
    joins = list(select.args.get("joins") or [])
    from_this = from_.this if from_ is not None else None
    all_sources = ([from_this] if from_this is not None else []) + [j.this for j in joins]

    if target is from_this:
        target_join_idx = -1
    else:
        idxs = [i for i, j in enumerate(joins) if j.this is target]
        if len(idxs) != 1:
            return None
        target_join_idx = idxs[0]
        own_join = joins[target_join_idx]
        own_side = (own_join.side or "").upper()
        own_kind = (own_join.kind or "").upper()
        if own_side in ("LEFT", "FULL") or ("OUTER" in own_kind and own_side != "RIGHT"):
            return None
        if str(own_join.args.get("method") or "").upper() == "NATURAL":
            return None

    later_joins = joins if target_join_idx == -1 else joins[target_join_idx + 1 :]
    for j in later_joins:
        if (j.side or "").upper() in ("RIGHT", "FULL"):
            return None

    where = select.args.get("where")
    if where is None or where.this is None:
        return None

    target_alias = (target.alias or target.name).casefold()
    other_aliases = {
        (s.alias_or_name or "").casefold()
        for s in all_sources
        if s is not None and s is not target and hasattr(s, "alias_or_name")
    }
    if target_alias in other_aliases:
        return None
    single_table_select = len(all_sources) == 1
    known_col_names = {c["name"].casefold() for c in cols} if cols else None

    parts: list[str] = []
    for conjunct in _and_parts(where.this):
        if _pushable(
            conjunct,
            target_alias=target_alias,
            table_name=table.casefold(),
            single_table_select=single_table_select,
            known_col_names=known_col_names,
        ):
            bare = conjunct.copy()
            for column in bare.find_all(exp.Column):
                column.set("table", None)
                column.set("db", None)
            parts.append(bare.sql(dialect=dialect or "sqlite"))
    if not parts:
        return None
    return " AND ".join(parts)


def _and_parts(expr: exp.Expression) -> list[exp.Expression]:
    expr = _unwrap(expr) or expr
    if isinstance(expr, exp.And):
        return _and_parts(expr.left) + _and_parts(expr.right)
    return [expr]


def _pushable(
    expr: exp.Expression,
    *,
    target_alias: str,
    table_name: str,
    single_table_select: bool,
    known_col_names: set[str] | None,
) -> bool:
    node = _unwrap(expr)
    if node is None:
        return False
    if any(isinstance(n, (exp.Or, exp.Not, exp.Subquery, exp.Select, exp.Exists, exp.Is)) or n.args.get("negate") for n in node.walk()):
        return False
    if isinstance(node, exp.In) and node.args.get("query") is not None:
        return False
    if not isinstance(node, (*_PUSHDOWN_COMPARISONS, exp.In)):
        return False
    columns = list(node.find_all(exp.Column))
    if len(columns) != 1:
        return False
    column = columns[0]
    if not column.name:
        return False
    if known_col_names is not None and column.name.casefold() not in known_col_names:
        return False
    if column.table:
        qual_cf = column.table.casefold()
        if qual_cf != target_alias and not (single_table_select and qual_cf == table_name):
            return False
    elif not single_table_select:
        return False
    if isinstance(node, exp.In):
        return bool(node.expressions) and all(isinstance(_unwrap(e), exp.Literal) for e in node.expressions)
    other = node.right if node.left is column or _unwrap(node.left) is column else node.left
    return isinstance(_unwrap(other), exp.Literal)


def _unwrap(node: exp.Expression | None) -> exp.Expression | None:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _status_filter(fact_tables: dict[str, str], table: str, *, authorized: bool, current: bool) -> str | None:
    column = None
    for name, status in fact_tables.items():
        if name.casefold() == table.casefold():
            column = status
            break
    if column is None or not (authorized or current):
        return None
    quoted = _quote(column)
    if authorized:
        return f"{quoted} = 'authorized'"
    listed = ", ".join(repr(s) for s in RETIRED_STATUSES)
    return f"{quoted} NOT IN ({listed})"


def _sqlite_type(data_type: str | None) -> str:
    text = (data_type or "").upper()
    if "INT" in text:
        return "INTEGER"
    if any(part in text for part in ("REAL", "NUM", "DEC", "FLOAT", "DOUBLE")):
        return "REAL"
    if "BOOL" in text:
        return "INTEGER"
    return "TEXT"


def _quote(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _bind(value: Any) -> Any:
    if isinstance(value, bool):
        return int(value)
    return value


def _disputed(svc: Any, route: Route, authorized: bool) -> list[str]:
    if authorized:
        return []
    warnings = []
    for name in route.sources:
        ds = svc.ds(name)
        if not svc.knowledge.is_knowledge(ds):
            continue
        tables = _tables_of(parse_one(route.sql, "sqlite"), name)
        for item in svc.knowledge.disputed_summary(ds, tables):
            warnings.append(
                f"Table '{item['table']}' ({item['entity']}) has {item['disputed_count']} disputed record(s) "
                f"({item['open_conflicts']} open conflict(s)); review with list_conflicts or pass authorized=true "
                f"to return only authorized facts."
            )
    return warnings
