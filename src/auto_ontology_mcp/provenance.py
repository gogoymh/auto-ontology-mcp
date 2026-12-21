"""Saved-query provenance for validated and executed SQL statements.

Determines how a submitted query relates to saved SQL definitions (``kind="query"``
SQL attributes and verified example queries), inspired by Auto Ontology's
``retrieval/text_to_sql/react/provenance.py`` (Apache-2.0, NVIDIA):

- ``executed``: the submitted single statement equals the saved query after dialect-aware
  identifier and AST normalization, or embeds it verbatim as a subquery or live CTE.
- ``reference``: the submitted query reads at least one live physical table of the saved
  query and preserves all of the saved query's non-empty live ``WHERE``/``HAVING``
  conjuncts after resolving table aliases and stripping ``table__column`` prefixes.
- ``retrieved``: candidate was inspected, with neither execution nor filter preservation.

Dead CTEs (unreferenced by the outer query or reachable only from other dead CTEs) are
excluded from both ``executed`` and ``reference`` checks.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers

EXECUTED = "executed"
REFERENCE = "reference"
RETRIEVED = "retrieved"

_STAGE_PRIORITY = {EXECUTED: 0, REFERENCE: 1, RETRIEVED: 2}

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _QueryProfile:
    """Precomputed normalized views of a SQL text for provenance checks."""

    canonical: str | None
    live_selects: frozenset[str]
    physical_tables: frozenset[str]
    filters: frozenset[str]


def _parse_normalized(sql: str | None, dialect: str | None = None) -> list[exp.Expression]:
    """Parse *sql* and apply dialect identifier case-folding rules to every statement."""
    if not sql or not sql.strip():
        return []
    try:
        parsed = sqlglot.parse(sql, read=dialect)
    except sqlglot.errors.SqlglotError:
        return []
    out: list[exp.Expression] = []
    for stmt in parsed:
        if stmt is None:
            continue
        try:
            out.append(normalize_identifiers(stmt, dialect=dialect))
        except sqlglot.errors.SqlglotError:
            return []
    return out


def canonical_sql(sql: str | None, dialect: str | None = None) -> str | None:
    """Return canonical normalized SQL when *sql* parses to a single statement, else ``None``."""
    statements = _parse_normalized(sql, dialect)
    if len(statements) != 1:
        return None
    return statements[0].sql(dialect=dialect, normalize=True)


def fingerprint(sql: str, dialect: str | None = None, *, normalized: str | None = None) -> str:
    """Return the SHA-256 hex digest of *sql*'s canonical form (or whitespace-collapsed fallback)."""
    canon = normalized if normalized is not None else canonical_sql(sql, dialect)
    basis = canon if canon is not None else " ".join((sql or "").split())
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


def _enclosing_ctes(node: exp.Expression) -> list[exp.CTE]:
    """Return enclosing ``CTE`` nodes from innermost to outermost."""
    chain: list[exp.CTE] = []
    cursor = node.parent
    while cursor is not None:
        if isinstance(cursor, exp.CTE):
            chain.append(cursor)
        cursor = cursor.parent
    return chain


def _resolve_cte_target(table: exp.Table) -> exp.CTE | None:
    """Resolve *table* to the visible CTE definition in lexical SQL scope, or ``None`` if physical.

    Schema- or catalog-qualified table references always denote physical tables. Inside a
    non-recursive ``WITH`` clause, a CTE body only sees CTEs declared earlier in that clause.
    """
    if table.args.get("db") or table.args.get("catalog"):
        return None
    target = table.name
    if not target:
        return None
    enclosing = _enclosing_ctes(table)
    cursor = table.parent
    while cursor is not None:
        with_clause = cursor.args.get("with_") or cursor.args.get("with")
        if with_clause is not None:
            visible = list(with_clause.expressions)
            own_cte = next((cte for cte in enclosing if cte.parent is with_clause), None)
            if own_cte is not None and not with_clause.args.get("recursive"):
                visible = visible[: visible.index(own_cte)]
            for cte in visible:
                if cte.alias_or_name == target:
                    return cte
        cursor = cursor.parent
    return None


def _live_ctes(root: exp.Expression) -> set[int]:
    """Return object ``id``s of CTEs reachable from the main query outside ``WITH`` definitions."""
    live: set[int] = set()
    tables = [tbl for tbl in root.find_all(exp.Table) if tbl.name]
    while True:
        discovered: set[int] = set()
        for tbl in tables:
            if not _is_live(tbl, live):
                continue
            target_cte = _resolve_cte_target(tbl)
            if target_cte is not None and id(target_cte) not in live:
                discovered.add(id(target_cte))
        if not discovered:
            return live
        live |= discovered


def _is_live(node: exp.Expression, live: set[int]) -> bool:
    """Whether *node* is outside all CTE definitions or sits only inside live CTEs."""
    return all(id(cte) in live for cte in _enclosing_ctes(node))


def _select_sources(select: exp.Select) -> dict[str, str]:
    """Map qualifiers introduced in *select*'s own ``FROM``/``JOIN`` clauses to source names."""
    mapping: dict[str, str] = {}
    from_clause = select.args.get("from_") or select.args.get("from")
    relations = [from_clause.this] if from_clause is not None else []
    relations.extend(join.this for join in select.args.get("joins") or [])
    for rel in relations:
        if isinstance(rel, exp.Table) and rel.name:
            mapping[rel.alias_or_name] = rel.name
        elif isinstance(rel, exp.Subquery) and rel.alias:
            mapping[rel.alias] = rel.alias
    return mapping


def _column_owner(column: exp.Column) -> str | None:
    """Resolve the owning source name for *column*, walking outward for correlated subqueries."""
    qual = column.table or ""
    scope = column.find_ancestor(exp.Select)
    if qual:
        while scope is not None:
            sources = _select_sources(scope)
            if qual in sources:
                return sources[qual]
            scope = scope.find_ancestor(exp.Select)
        return qual
    if scope is not None:
        distinct_owners = set(_select_sources(scope).values())
        if len(distinct_owners) == 1:
            return next(iter(distinct_owners))
    return None


def _ident_preserving_case(name: str, dialect: str | None) -> exp.Identifier:
    """Create an identifier quoting *name* only when unquoted folding would alter its case."""
    folded = normalize_identifiers(exp.to_identifier(name), dialect=dialect).name
    return exp.to_identifier(name, quoted=(folded != name))


def _rewrite_owned_columns(statement: exp.Expression, dialect: str | None) -> exp.Expression:
    """Return a copy of *statement* with every column rewritten as ``owner.physical_col``."""
    rewritten = statement.copy()
    for col in list(rewritten.find_all(exp.Column)):
        owner = _column_owner(col)
        col_name = col.name.rsplit("__", 1)[-1]
        col.set("this", _ident_preserving_case(col_name, dialect))
        col.set("table", _ident_preserving_case(owner, dialect) if owner else None)
        col.set("db", None)
        col.set("catalog", None)
    return rewritten


def _split_conjuncts(predicate: exp.Expression) -> list[exp.Expression]:
    """Flatten top-level ``AND``-connected predicates while unwrapping outer parentheses."""
    if isinstance(predicate, exp.Paren):
        return _split_conjuncts(predicate.this)
    if isinstance(predicate, exp.And):
        return _split_conjuncts(predicate.left) + _split_conjuncts(predicate.right)
    return [predicate]


def _under_negation(node: exp.Expression) -> bool:
    """Whether *node* sits under ``NOT`` (``NOT EXISTS``, ``NOT IN (subquery)``, ``NOT (...)``) or an ``EXCEPT`` right side.

    A filter there selects the rows the query drops, so it never keeps a saved filter.
    """
    child, parent = node, node.parent
    while parent is not None:
        if isinstance(parent, exp.Not):
            return True
        if isinstance(parent, exp.Except) and child is parent.expression:
            return True
        child, parent = parent, parent.parent
    return False


def _without_dead_ctes(node: exp.Expression, live: set[int]) -> exp.Expression | None:
    """If *node* carries dead CTEs in its own ``WITH`` clause, return a copy with only live CTEs."""
    with_clause = node.args.get("with_") or node.args.get("with")
    if with_clause is None:
        return None
    kept = [cte for cte in with_clause.expressions if id(cte) in live]
    if len(kept) == len(with_clause.expressions):
        return None
    trimmed = node.copy()
    arg_key = "with_" if "with_" in trimmed.args else "with"
    if kept:
        new_with = trimmed.args[arg_key].copy()
        new_with.set("expressions", [cte.copy() for cte in kept])
        trimmed.set(arg_key, new_with)
    else:
        trimmed.set(arg_key, None)
    return trimmed


def _profile_query(sql: str | None, dialect: str | None = None) -> _QueryProfile:
    statements = _parse_normalized(sql, dialect)
    if not statements:
        return _QueryProfile(None, frozenset(), frozenset(), frozenset())

    canonical: str | None = None
    live_selects: set[str] = set()
    if len(statements) == 1:
        root = statements[0]
        canonical = root.sql(dialect=dialect, normalize=True)
        root_live = _live_ctes(root)
        live_selects.add(canonical)
        trimmed_root = _without_dead_ctes(root, root_live)
        if trimmed_root is not None:
            live_selects.add(trimmed_root.sql(dialect=dialect, normalize=True))
        for sub in root.find_all(exp.Select, exp.SetOperation):
            if _is_live(sub, root_live):
                live_selects.add(sub.sql(dialect=dialect, normalize=True))
                trimmed_sub = _without_dead_ctes(sub, root_live)
                if trimmed_sub is not None:
                    live_selects.add(trimmed_sub.sql(dialect=dialect, normalize=True))

    tables: set[str] = set()
    filters: set[str] = set()
    for stmt in statements:
        stmt_live = _live_ctes(stmt)
        for tbl in stmt.find_all(exp.Table):
            if tbl.name and _resolve_cte_target(tbl) is None and _is_live(tbl, stmt_live):
                tables.add(tbl.name)
        owned = _rewrite_owned_columns(stmt, dialect)
        owned_live = _live_ctes(owned)
        for clause in owned.find_all(exp.Where, exp.Having):
            if not _is_live(clause, owned_live):
                continue
            if _under_negation(clause):
                logger.debug("provenance: skipped a filter under a negation (NOT / EXCEPT): %s", clause.sql(dialect=dialect)[:200])
                continue
            for part in _split_conjuncts(clause.this):
                filters.add(part.sql(dialect=dialect, normalize=True))

    return _QueryProfile(
        canonical=canonical,
        live_selects=frozenset(live_selects),
        physical_tables=frozenset(tables),
        filters=frozenset(filters),
    )


def is_executed(
    saved_sql: str | None,
    submitted_sql: str | None,
    dialect: str | None = None,
    *,
    saved_normalized: str | None = None,
) -> bool:
    """Whether *submitted_sql* is a single statement that runs *saved_sql* whole or in a live subquery/CTE."""
    target = saved_normalized if saved_normalized is not None else canonical_sql(saved_sql, dialect)
    if target is None:
        return False
    submitted = _profile_query(submitted_sql, dialect)
    return target in submitted.live_selects


def is_referenced(
    saved_sql: str | None,
    submitted_sql: str | None,
    dialect: str | None = None,
) -> bool:
    """Whether *submitted_sql* shares a live physical table with *saved_sql* and keeps all its live filters."""
    saved = _profile_query(saved_sql, dialect)
    if not saved.physical_tables or not saved.filters:
        return False
    submitted = _profile_query(submitted_sql, dialect)
    return bool(saved.physical_tables & submitted.physical_tables) and saved.filters <= submitted.filters


def classify_saved_queries(
    submitted_sql: str | None,
    candidates: list[dict[str, Any]],
    dialect: str | None = None,
    *,
    include_retrieved: bool = False,
) -> list[dict[str, Any]]:
    """Classify each saved query candidate as ``executed``, ``reference``, or ``retrieved``.

    When *include_retrieved* is ``False`` (the default for catalog-wide SQL grounding),
    only ``executed`` and ``reference`` matches are returned, ordered ``executed`` first.
    """
    if not candidates:
        return []
    submitted = _profile_query(submitted_sql, dialect)
    matched: list[dict[str, Any]] = []
    for cand in candidates:
        cand_sql = cand.get("sql") or ""
        saved = _profile_query(cand_sql, dialect)
        if saved.canonical is not None and saved.canonical in submitted.live_selects:
            stage = EXECUTED
        elif (
            saved.physical_tables
            and saved.filters
            and (saved.physical_tables & submitted.physical_tables)
            and saved.filters <= submitted.filters
        ):
            stage = REFERENCE
        else:
            stage = RETRIEVED
            if not include_retrieved:
                continue

        entry: dict[str, Any] = {
            "id": cand.get("id", ""),
            "name": cand.get("name", ""),
            "stage": stage,
            "fingerprint": fingerprint(cand_sql, dialect, normalized=saved.canonical),
        }
        for opt_key in ("source", "term", "status"):
            if cand.get(opt_key) is not None:
                entry[opt_key] = cand[opt_key]
        matched.append(entry)

    if not include_retrieved:
        matched.sort(key=lambda item: _STAGE_PRIORITY[item["stage"]])
    return matched
