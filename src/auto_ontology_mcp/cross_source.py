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

from . import files
from .datasources import json_value
from .errors import OntologyError
from .functions import is_safe
from .knowledge import RETIRED_STATUSES
from .sqlcheck import SqlGuardError, _coarse_type, guard_readonly, mask_pii_literals, parse_one
from .store import new_id, now

logger = logging.getLogger(__name__)

_EMPTY_GROUNDING = {"terms": [], "draft_terms": [], "sql_attributes": [], "unmodeled_columns": []}
_COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Like)
_NAME_DOT = re.compile(r"(?<![A-Za-z0-9_])(?:\"|`|\[)?{name}(?:\"|`|\])?\s*\.", re.IGNORECASE)


@dataclass
class Route:
    """How a statement that mentions a datasource name should run."""

    kind: str
    sql: str
    original: str
    notes: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    anchor: str = ""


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


def validate(svc: Any, route: Route, question: str | None = None) -> dict[str, Any]:
    """Check a cross-source statement without copying rows from a non-SQLite source."""
    notes = ["The combined query runs in SQLite.", *route.notes]
    warnings: list[str] = []
    errors: list[str] = []
    try:
        tree = guard_readonly(route.sql, "sqlite")
    except SqlGuardError as exc:
        _dialect_warning(route.original, svc, route, warnings)
        return {"valid": False, "errors": [str(exc)], "warnings": warnings, "notes": notes, "grounding": dict(_EMPTY_GROUNDING)}
    _dialect_warning(route.original, svc, route, warnings)
    by_source = _catalogs(svc, route)
    errors += _unknown_objects(tree, by_source)
    warnings += _literal_warnings(tree, by_source)
    warnings += _join_warnings(tree, by_source)
    if not errors:
        explain_error = _explain(svc, route, by_source)
        if explain_error:
            errors.append(explain_error)
    if question:
        from . import structure

        warnings += structure.unmet_requirements(tree, question)
    logger.info(
        "cross-source validate %s: errors=%d warnings=%d sources=%s",
        route.anchor, len(errors), len(warnings), ", ".join(route.sources),
    )
    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "notes": notes,
        "grounding": dict(_EMPTY_GROUNDING),
    }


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
    if any(svc.knowledge.is_knowledge(svc.ds(name)) for name in route.sources):
        svc.knowledge.index.sync()
    static = validate(svc, route, question)
    qid = new_id("q")
    columns = _all_columns(svc, route)
    masked = mask_pii_literals(route.original, columns, "sqlite")
    from .sqlcheck import mask_text

    logged_question = mask_text(question, masked.values)
    if masked.columns:
        logger.info("Masked PII values in the logged cross-source query %s: %s", qid, ", ".join(masked.columns))
    logger.info("cross-source query %s reads %s", qid, ", ".join(route.sources))
    if policy in ("verify", "report") and not static.get("valid"):
        svc.store.insert(
            "query_log",
            {
                "id": qid, "datasource_id": anchor["id"], "question": logged_question, "sql": masked.sql,
                "status": "blocked", "error": "; ".join(static["errors"]), "executed_at": now(),
            },
        )
        return _result(qid, anchor, policy, blocked=True, static=static, columns=[], rows=[], truncated=False)
    try:
        guard_readonly(route.original, "sqlite")
    except SqlGuardError as exc:
        raise OntologyError(str(exc)) from exc
    cap = max(1, min(int(max_rows or 100), svc.settings.max_rows))
    try:
        ran = _run_combined(svc, route, authorized=authorized, current=current, cap=cap)
    except OntologyError:
        raise
    except Exception as exc:  # noqa: BLE001
        from .datasources import short_error

        raise OntologyError(f"The database returned an error: {short_error(exc)}. Call validate_sql for details.") from exc
    rows = ran["rows"]
    pii_mode = getattr(svc.settings, "pii_result_mode", "allow")
    pii_masked: list[str] = []
    if pii_mode in ("mask", "redact", "block") and rows:
        catalog_columns: list[dict[str, Any]] = []
        for name in route.sources:
            catalog_columns.extend(svc._query_columns(svc.ds(name)))
        rows, pii_masked = svc._protect_pii_rows(
            anchor, route.sql, ran["columns"], rows, "sqlite", mode=pii_mode, catalog_columns=catalog_columns,
        )
    warnings = list(static["errors"]) + list(static["warnings"])
    warnings += _disputed(svc, route, authorized)
    for name in route.sources:
        ds = svc.ds(name)
        stale = svc.connections.copies.stale(ds["id"], ds["url"])
        if stale:
            warnings.append(stale)
    notes = list(static["notes"])
    if ran["truncated"]:
        notes.append(f"Only the first {cap} rows are shown; do not present them as a complete list or total.")
    svc.store.insert(
        "query_log",
        {
            "id": qid, "datasource_id": anchor["id"], "question": logged_question, "sql": masked.sql,
            "status": "ok", "row_count": len(rows), "truncated": ran["truncated"], "executed_at": now(),
        },
    )
    out = _result(
        qid, anchor, policy, blocked=False, static=static, columns=ran["columns"], rows=rows,
        truncated=ran["truncated"], warnings=warnings, notes=notes,
    )
    if pii_masked:
        out["pii_masked_columns"] = pii_masked
    if authorized:
        out["authorized_only"] = True
    if current:
        out["current_only"] = True
    svc._remember_result(qid, anchor, route.original, question, rows, ran["truncated"], dialect="sqlite")
    return out


def _result(
    qid: str, anchor: dict[str, Any], policy: str, *, blocked: bool, static: dict[str, Any],
    columns: list[str], rows: list[list[Any]], truncated: bool,
    warnings: list[str] | None = None, notes: list[str] | None = None,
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
        "applied_joins": [],
        "term_review_status": [],
        "verification_questions": [],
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


def _catalogs(svc: Any, route: Route) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for name in route.sources:
        ds = svc.ds(name)
        out[name] = svc.store.columns_for_datasource(ds["id"])
    return out


def _all_columns(svc: Any, route: Route) -> list[dict[str, Any]]:
    columns: list[dict[str, Any]] = []
    for name in route.sources:
        columns += svc.store.columns_for_datasource(svc.ds(name)["id"])
    return columns


def _unknown_objects(tree: exp.Expression, by_source: dict[str, list[dict[str, Any]]]) -> list[str]:
    import difflib

    errors = []
    known_tables: dict[str, set[str]] = {}
    known_columns: dict[tuple[str, str], set[str]] = {}
    for source, cols in by_source.items():
        for col in cols:
            known_tables.setdefault(source.casefold(), set()).add(col["table_name"].casefold())
            known_columns.setdefault((source.casefold(), col["table_name"].casefold()), set()).add(col["name"].casefold())
    for table in tree.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier) or not table.name:
            continue
        source = _qualifier(table)
        if not source:
            continue
        tables = known_tables.get(source.casefold(), set())
        if table.name.casefold() in tables:
            continue
        close = difflib.get_close_matches(table.name, sorted(tables), n=3, cutoff=0.6)
        hint = f" Did you mean: {', '.join(close)}?" if close else ""
        errors.append(f"Table {source}.{table.name} is not in the catalog of datasource {source}.{hint}")
    for column in tree.find_all(exp.Column):
        if not column.name or not column.table:
            continue
        source_table = _column_home(column, tree)
        if source_table is None:
            continue
        source, table_name = source_table
        names = known_columns.get((source.casefold(), table_name.casefold()))
        if names is None or column.name.casefold() in names:
            continue
        close = difflib.get_close_matches(column.name, sorted(names), n=3, cutoff=0.6)
        hint = f" Did you mean: {', '.join(close)}?" if close else ""
        errors.append(f"Column {column.name} is not in {source}.{table_name}.{hint}")
    return errors


def _column_home(column: exp.Column, tree: exp.Expression) -> tuple[str, str] | None:
    """(datasource, table) for a column qualified by a table alias or by datasource.table."""
    alias = column.table
    if not alias:
        return None
    for table in tree.find_all(exp.Table):
        if not table.name:
            continue
        source = _qualifier(table)
        if not source:
            continue
        if (table.alias_or_name or "").casefold() == alias.casefold() or table.name.casefold() == alias.casefold():
            return source, table.name
    return None


def _literal_warnings(tree: exp.Expression, by_source: dict[str, list[dict[str, Any]]]) -> list[str]:
    warnings = []
    for compare in tree.find_all(*_COMPARISONS):
        column, literal = _column_and_literal(compare)
        if column is None or literal is None or not getattr(literal, "is_string", False):
            continue
        home = _column_home(column, tree)
        if home is None:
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
    for col in by_source.get(source, []):
        if col["table_name"].casefold() == table.casefold() and col["name"].casefold() == name.casefold():
            return col
    return None


def _join_warnings(tree: exp.Expression, by_source: dict[str, list[dict[str, Any]]]) -> list[str]:
    warnings: list[str] = []
    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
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
        pairs.append((a, b))
        _key_warning(a, b, warnings)
    _fanout_warning(tree, pairs, warnings)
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


def _is_unique(col: dict[str, Any]) -> bool:
    if col.get("is_unique"):
        return True
    pk = col.get("table_pk") or []
    if isinstance(pk, str):
        return False
    return len(pk) == 1 and str(pk[0]).casefold() == col["name"].casefold()


def _fanout_warning(
    tree: exp.Expression, pairs: list[tuple[dict[str, Any], dict[str, Any]]], warnings: list[str]
) -> None:
    summed: set[str] = set()
    for agg in tree.find_all(exp.Sum, exp.Avg):
        arg = agg.this
        while isinstance(arg, exp.Paren):
            arg = arg.this
        if not isinstance(arg, exp.Column):
            continue
        home = _column_home(arg, tree)
        if home is not None:
            summed.add(home[1].casefold())
    if not summed:
        return
    for a, b in pairs:
        a_unique, b_unique = _is_unique(a), _is_unique(b)
        if a_unique == b_unique:
            continue
        unique, many = (a, b) if a_unique else (b, a)
        if unique["table_name"].casefold() not in summed:
            continue
        warnings.append(
            f"{unique['table_name']} rows repeat for each {many['table_name']} row under this join. "
            f"Aggregate {many['table_name']} first, then join."
        )
        return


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


def _explain(svc: Any, route: Route, by_source: dict[str, list[dict[str, Any]]]) -> str | None:
    with tempfile.TemporaryDirectory(prefix="aom-cross-") as tmp:
        con = _open_sqlite(Path(tmp) / "explain.sqlite")
        try:
            for name in route.sources:
                ds = svc.ds(name)
                path = _sqlite_file(svc, ds)
                if path is not None and not _must_copy(svc, ds, authorized=False, current=False):
                    _attach(con, path, name)
                else:
                    shell = Path(tmp) / f"{name}.sqlite"
                    _empty_shell(shell, by_source.get(name, []))
                    _attach(con, shell, name)
            con.execute("EXPLAIN " + route.sql)
            return None
        except sqlite3.Error as exc:
            return f"SQLite could not explain the combined query: {exc}"
        finally:
            con.close()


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
                    path = _sqlite_file(svc, ds)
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
    return _sqlite_file(svc, ds) is None


def _sqlite_file(svc: Any, ds: dict[str, Any]) -> Path | None:
    if svc.knowledge.is_knowledge(ds):
        path = svc.knowledge.path
        return path if path.exists() else None
    url = ds.get("url") or ""
    if files.is_file_url(url):
        path = svc.connections.copies.path(ds["id"])
        return path if path.exists() else None
    if url.startswith("sqlite:///"):
        path = Path(url[len("sqlite:///"):])
        return path if path.exists() else None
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
            cols = grouped.get(table, [])
            names = _needed_columns(tree, ds["name"], table, cols)
            where = _pushdown(tree, ds["name"], table, dialect)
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
                f"{_quote(n)} {_sqlite_type(next((c.get('data_type') for c in cols if c['name'] == n), None))}"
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
    if any(isinstance(node, exp.Star) for node in tree.find_all(exp.Star)):
        return [c["name"] for c in cols]
    used: list[str] = []
    for column in tree.find_all(exp.Column):
        home = _column_home(column, tree)
        if home is None or home[0].casefold() != source.casefold() or home[1].casefold() != table.casefold():
            continue
        if column.name not in used:
            used.append(column.name)
    return used or [c["name"] for c in cols]


def _pushdown(tree: exp.Expression, source: str, table: str, dialect: str | None) -> str | None:
    parts: list[str] = []
    for select in tree.find_all(exp.Select):
        where = select.args.get("where")
        if where is None:
            continue
        if not any(
            t.name and t.name.casefold() == table.casefold() and _qualifier(t).casefold() == source.casefold()
            for t in select.find_all(exp.Table)
        ):
            continue
        for conjunct in _and_parts(where.this):
            if _pushable(conjunct, source, table, select):
                bare = conjunct.copy()
                for column in bare.find_all(exp.Column):
                    column.set("table", None)
                parts.append(bare.sql(dialect=dialect or "sqlite"))
    if not parts:
        return None
    return " AND ".join(parts)


def _and_parts(expr: exp.Expression) -> list[exp.Expression]:
    if isinstance(expr, exp.And):
        return _and_parts(expr.left) + _and_parts(expr.right)
    return [expr]


def _pushable(expr: exp.Expression, source: str, table: str, select: exp.Select) -> bool:
    node = expr.this if isinstance(expr, exp.Paren) else expr
    if isinstance(node, exp.In) and node.args.get("query") is not None:
        return False
    if not isinstance(node, (*_COMPARISONS, exp.In, exp.Is)):
        return False
    if node.find(exp.Subquery, exp.Select, exp.Or):
        return False
    columns = list(node.find_all(exp.Column))
    if len(columns) != 1:
        return False
    column = columns[0]
    home = _column_home(column, select)
    if home is None or home[0].casefold() != source.casefold() or home[1].casefold() != table.casefold():
        return False
    if isinstance(node, exp.Is):
        return isinstance(node.expression, exp.Null)
    if isinstance(node, exp.In):
        return bool(node.expressions) and all(isinstance(e, exp.Literal) for e in node.expressions)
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
