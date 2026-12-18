"""Checks on the shape of a query that need no probe: only the parsed SQL and the catalog.

Ported from NVIDIA Auto Ontology (Apache-2.0), where they run between SQL generation and
execution: ``retrieval/text_to_sql/db_probe/literal_check.py`` (integer division) and
``retrieval/text_to_sql/agents/sql_parse_validation.py`` (placeholder queries, a GROUP BY that
cannot group, a many-side column selected next to an aggregate, and unquoted mixed-case
identifiers). Auto Ontology rewrites the SQL itself where it can; here the model wrote the SQL,
so each finding is returned to it with the corrected spelling.
"""

from __future__ import annotations

import json
import logging
import numbers
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope

from .sqlcheck import PhysicalColumn, _coarse_type, _trace

# Dialects where integer / integer drops the fraction. MySQL, DuckDB, Snowflake, BigQuery,
# ClickHouse and Oracle return a fractional result.
TRUNCATING_DIALECTS = {"sqlite", "postgres", "redshift", "tsql", "trino", "presto"}
# Dialects that fold an unquoted identifier to lowercase and compare quoted ones exactly.
# Snowflake and Oracle fold to uppercase, but SQLAlchemy reports their case-insensitive names
# in lowercase, so the stored spelling cannot be told from the catalog and they are left alone.
FOLDS_LOWER = {"postgres", "redshift"}

Lookup = Callable[[PhysicalColumn], dict[str, Any] | None]
logger = logging.getLogger(__name__)


def _scopes(tree: exp.Expression) -> list[Scope]:
    try:
        return list(traverse_scope(tree))
    except Exception:  # noqa: BLE001
        return []


# ----------------------------------------------------------- integer division
def _is_integer(node: exp.Expression | None, scope: Scope, lookup: Lookup) -> bool:
    """Whether *node* is known to be an integer. Anything not recognized counts as not known."""
    if node is None:
        return False
    if isinstance(node, (exp.Paren, exp.Neg)):
        return _is_integer(node.this, scope, lookup)
    if isinstance(node, exp.Literal):
        return not node.is_string and not any(c in node.this for c in ".eE")
    if isinstance(node, exp.Count):
        return True
    if isinstance(node, (exp.Sum, exp.Min, exp.Max, exp.Abs)):
        arg = node.this.expressions[0] if isinstance(node.this, exp.Distinct) and node.this.expressions else node.this
        return _is_integer(arg, scope, lookup)
    if isinstance(node, (exp.Add, exp.Sub, exp.Mul, exp.Mod, exp.Div, exp.IntDiv)):
        return _is_integer(node.left, scope, lookup) and _is_integer(node.right, scope, lookup)
    if isinstance(node, exp.Cast):
        return _coarse_type(node.to.sql()) == "BIGINT"
    if isinstance(node, exp.Coalesce):
        return all(_is_integer(e, scope, lookup) for e in [node.this, *node.expressions])
    if isinstance(node, exp.Case):
        results = [i.args.get("true") for i in node.args.get("ifs") or []]
        if node.args.get("default") is not None:
            results.append(node.args["default"])
        return bool(results) and all(_is_integer(r, scope, lookup) for r in results)
    if isinstance(node, exp.Column):
        phys = _trace(scope, node)
        col = lookup(phys) if phys else None
        return bool(col) and _coarse_type(col.get("data_type")) == "BIGINT"
    return False


def integer_divisions(tree: exp.Expression, dialect: str | None, lookup: Lookup) -> list[str]:
    """``a / b`` where both sides are integers and nothing casts either one: the fraction is dropped."""
    if (dialect or "").lower() not in TRUNCATING_DIALECTS:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for scope in _scopes(tree):
        for div in scope.find_all(exp.Div):
            if isinstance(div.parent, exp.Div) and div.parent.left is div:
                continue  # a / b / c: reported once, at the outer division
            if div.find_ancestor(exp.Limit, exp.Offset) is not None:
                continue  # a row position is a whole number on purpose
            if not (_is_integer(div.left, scope, lookup) and _is_integer(div.right, scope, lookup)):
                continue
            text = div.sql(dialect=dialect)
            if text in seen:
                continue
            seen.add(text)
            out.append(
                f"Integer division: both sides of {text} are integers, so the result is truncated to a whole "
                f"number (7 / 2 = 3). If the question wants a fraction, ratio, percentage or average, cast one "
                f"side: CAST({div.left.sql(dialect=dialect)} AS REAL) / {div.right.sql(dialect=dialect)}."
            )
    return out


# --------------------------------------------------------- placeholder queries
def _always_false(node: exp.Expression | None) -> bool:
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.Boolean):
        return node.this is False
    if isinstance(node, exp.Literal) and not node.is_string:
        return node.this in ("0", "0.0")
    if isinstance(node, (exp.EQ, exp.NEQ)) and isinstance(node.left, exp.Literal) and isinstance(node.right, exp.Literal):
        same = node.left.this == node.right.this and node.left.is_string == node.right.is_string
        return (not same) if isinstance(node, exp.EQ) else same
    if isinstance(node, exp.And):
        return _always_false(node.left) or _always_false(node.right)
    return False


def degenerate(tree: exp.Expression) -> str | None:
    """A query that cannot return an answer: a constant-false WHERE, or nothing but NULLs selected."""
    select = tree
    while isinstance(select, exp.Subquery):
        select = select.this
    if not isinstance(select, exp.Select):
        return None
    where = select.args.get("where")
    if where is not None and _always_false(where.this):
        return (
            f"WHERE {where.this.sql()} is never true, so this query returns no rows whatever the data holds. "
            "If the data cannot answer the question, say so instead of running a placeholder."
        )
    projections = [p.this if isinstance(p, exp.Alias) else p for p in select.expressions]
    if projections and all(isinstance(p, exp.Null) for p in projections):
        return (
            "Every selected value is the constant NULL, so this query does not read the data. If the data "
            "cannot answer the question, say so instead of running a placeholder."
        )
    return None


# ------------------------------------------------------------------- grouping
def _group_expressions(select: exp.Select) -> list[exp.Expression]:
    group = select.args.get("group")
    if group is None:
        return []
    out = []
    for g in group.expressions:
        if isinstance(g, exp.Literal) and not g.is_string and g.this.isdigit():
            index = int(g.this) - 1
            if 0 <= index < len(select.expressions):
                p = select.expressions[index]
                out.append(p.this if isinstance(p, exp.Alias) else p)
            continue
        out.append(g)
    return out


def _own_aggregates(select: exp.Select) -> list[exp.Expression]:
    return [a for a in select.find_all(exp.AggFunc) if a.find_ancestor(exp.Select) is select]


def _is_single_key(col: dict[str, Any]) -> bool:
    """Whether *col* alone is its table's primary key. Uniqueness seen while profiling does not
    count: a date column of a small table is unique by accident."""
    pk = col.get("table_pk")
    if isinstance(pk, str):
        try:
            pk = json.loads(pk)
        except ValueError:
            return False
    return isinstance(pk, list) and len(pk) == 1 and str(pk[0]).casefold() == col["name"].casefold()


def vacuous_group_by(tree: exp.Expression, dialect: str | None, lookup: Lookup) -> list[str]:
    """GROUP BY the primary key of the only table read: every group holds one row, so the
    aggregates aggregate nothing."""
    out: list[str] = []
    for scope in _scopes(tree):
        select = scope.expression
        if not isinstance(select, exp.Select) or select.args.get("joins"):
            continue
        sources = list(scope.sources.values())
        if len(sources) != 1 or not isinstance(sources[0], exp.Table):
            continue
        aggregates = _own_aggregates(select)
        if not aggregates:
            continue
        for g in _group_expressions(select):
            if not isinstance(g, exp.Column):
                continue
            phys = _trace(scope, g)
            col = lookup(phys) if phys else None
            if col and _is_single_key(col):
                out.append(
                    f"GROUP BY {phys.table}.{phys.column} groups by the primary key of {phys.table}, so "
                    f"every group is a single row and {aggregates[0].sql(dialect=dialect)} aggregates one value. "
                    f"Group by what the question asks to break down by, or join the table whose rows are to be "
                    f"counted or summed per {phys.table} row."
                )
                break
    return out


def missing_aggregation(
    tree: exp.Expression, dialect: str | None, one_to_many: set[tuple[str, str]]
) -> list[str]:
    """A column of the many side selected bare next to a GROUP BY on the one side: each group has
    several values for it, and the database returns one of them (or refuses the query).

    *one_to_many* holds ``(one_table, many_table)`` name pairs, casefolded, for the joins in the query.
    """
    if not one_to_many:
        return []
    out: list[str] = []
    for scope in _scopes(tree):
        select = scope.expression
        if not isinstance(select, exp.Select):
            continue
        groups = _group_expressions(select)
        if not groups:
            continue
        group_sql = {g.sql(dialect=dialect) for g in groups}
        group_tables = {
            p.table.casefold() for g in groups for c in g.find_all(exp.Column) if (p := _trace(scope, c)) is not None
        }
        reported: set[str] = set()
        for projection in select.expressions:
            inner = projection.this if isinstance(projection, exp.Alias) else projection
            if inner.sql(dialect=dialect) in group_sql:
                continue
            for column in inner.find_all(exp.Column):
                if column.find_ancestor(exp.Select) is not select:
                    continue
                ancestor, covered = column.parent, False
                while ancestor is not None and ancestor is not select:
                    if isinstance(ancestor, (exp.AggFunc, exp.Window)) or ancestor.sql(dialect=dialect) in group_sql:
                        covered = True
                        break
                    ancestor = ancestor.parent
                if covered or column.sql(dialect=dialect) in group_sql:
                    continue
                phys = _trace(scope, column)
                if phys is None or phys.table.casefold() in group_tables:
                    continue
                parents = sorted(one for one, many in one_to_many if many == phys.table.casefold() and one in group_tables)
                name = f"{phys.table}.{phys.column}"
                if parents and name not in reported:
                    reported.add(name)
                    out.append(
                        f"{name} is selected without an aggregate, but the query groups by {parents[0]} and "
                        f"{phys.table} has several rows per {parents[0]} row, so one arbitrary value is returned "
                        f"(or the database rejects the query). Aggregate it (MIN, MAX, COUNT, a list) or add it "
                        f"to GROUP BY."
                    )
    return out


# ------------------------------------------------------------ cartesian product
class _Groups:
    """Union-find over the sources of one scope, keyed by the name the query uses for each."""

    def __init__(self, keys: list[str]) -> None:
        self._parent = {key: key for key in keys}

    def find(self, key: str) -> str:
        while self._parent[key] != key:
            self._parent[key] = self._parent[self._parent[key]]
            key = self._parent[key]
        return key

    def union(self, first: str, second: str) -> None:
        left, right = self.find(first), self.find(second)
        if left != right:
            self._parent[right] = left

    def groups(self) -> list[list[str]]:
        out: dict[str, list[str]] = {}
        for key in self._parent:
            out.setdefault(self.find(key), []).append(key)
        return list(out.values())


def _is_table(source: Any) -> bool:
    """A physical table: not a CTE or derived table, and not a table-valued function."""
    return isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier)


def _source_tables(scope: Scope) -> dict[str, exp.Table]:
    """The physical tables the scope reads, keyed by the name the query gives them.

    Two aliases of one table are two entries: ``orders o1 JOIN orders o2`` reads the table twice
    and pairs both halves.
    """
    return {name: source for name, source in scope.sources.items() if _is_table(source)}


def _source_label(name: str, table: exp.Table) -> str:
    """How a warning names a source: the table, and the alias when the query gives it one."""
    qualified = f"{table.db}.{table.name}" if table.db else table.name
    return qualified if name.casefold() == table.name.casefold() else f"{qualified} AS {name}"


def _alias_of(column: exp.Column, sources: dict[str, Any], lookup: Lookup | None) -> str | None:
    """The source a column comes from, when this scope can tell without guessing."""
    if column.table:
        folded = column.table.casefold()
        return next((name for name in sources if name.casefold() == folded), None)
    if len(sources) == 1:
        return next(iter(sources))
    if lookup is None:
        return None
    owners = [
        name
        for name, source in sources.items()
        if _is_table(source) and lookup(PhysicalColumn(source.db or "", source.name, column.name))
    ]
    return owners[0] if len(owners) == 1 else None


def _side_owner(node: exp.Expression | None, select: exp.Select, sources: dict[str, Any], lookup: Lookup | None) -> str | None:
    """The one source every column in *node* comes from; None when it has none or mixes sources."""
    if node is None:
        return None
    columns = [node] if isinstance(node, exp.Column) else node.find_all(exp.Column)
    owners: set[str] = set()
    for column in columns:
        if column.find_ancestor(exp.Select) is not select:
            continue  # a subquery of this scope has its own sources
        owner = _alias_of(column, sources, lookup)
        if owner is None:
            return None
        owners.add(owner)
    return owners.pop() if len(owners) == 1 else None


def _conjuncts(node: exp.Expression):
    """The AND-separated parts of a predicate: each one states how some rows relate."""
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        yield from _conjuncts(node.left)
        yield from _conjuncts(node.right)
    else:
        yield node


def cartesian_products(tree: exp.Expression, lookup: Lookup | None = None, hint: Callable[[str, str], str | None] | None = None) -> list[str]:
    """Sources read side by side that no predicate ties together.

    A CROSS JOIN, a JOIN with no ON and a comma in FROM pair every row of one source with every row
    of the other. The join checks and the containment probe do not see it when the two value ranges
    overlap, so the query answers with a multiplied count or an inflated sum. *hint* returns a known
    join between two tables, used as the example condition in the message.
    """
    out: list[str] = []
    for scope in _scopes(tree):
        select = scope.expression
        if not isinstance(select, exp.Select):
            continue
        # Every source of the scope: physical tables, CTEs and derived tables. A CTE or a derived
        # table carries a link between the tables it is joined to, so they all take part.
        sources: dict[str, Any] = dict(scope.sources)
        physical = _source_tables(scope)
        if len(sources) < 2:
            continue
        groups = _Groups(list(sources))

        def union_all(names: list[str]) -> None:
            unique = list(dict.fromkeys(names))
            for other in unique[1:]:
                groups.union(unique[0], other)

        def sources_in(node: exp.Expression) -> list[str]:
            names: list[str] = []
            for column in node.find_all(exp.Column):
                if column.find_ancestor(exp.Select) is not select:
                    continue  # a subquery of this scope has its own sources
                name = _alias_of(column, sources, lookup)
                if name is not None:
                    names.append(name)
            return names

        predicates: list[exp.Expression] = []
        where = select.args.get("where")
        if where is not None:
            predicates.extend(_conjuncts(where.this))
        joins = list(select.args.get("joins") or [])
        for join in joins:
            on = join.args.get("on")
            if on is not None:
                predicates.extend(_conjuncts(on))
        # Any operator or function counts. A conjunct that names two sources ties them, whether it
        # is `=`, `LIKE`, `IS NOT DISTINCT FROM`, a comparison of a function's result, or an
        # arithmetic expression with one table's columns on one side.
        for predicate in predicates:
            names = sources_in(predicate)
            if len(set(names)) >= 2:
                union_all(names)
        for join in joins:
            key = next((name for name in sources if name.casefold() == join.this.alias_or_name.casefold()), None)
            if key is None or not isinstance(join.this, exp.Table):
                continue
            # USING and NATURAL tie the joined table to the tables on its left. The columns of an
            # ON predicate were traced above. Either way the table is not left on its own.
            if join.args.get("using") or str(join.args.get("method") or "").upper() == "NATURAL":
                union_all([key, *[name for name in sources if name != key]])
        # Only physical tables are reported: a CTE or a derived table answers for itself in its own
        # scope, and a bridge through one shows up here as the tables it connects.
        components = [[name for name in component if name in physical] for component in groups.groups()]
        components = [component for component in components if component]
        if len(components) <= 1:
            continue
        labels = {name: _source_label(name, table) for name, table in physical.items()}

        def example(name: str) -> str | None:
            """A known join from *name* to another source, if the caller knows one."""
            if hint is None:
                return None
            for other, table in physical.items():
                if other == name:
                    continue
                found = hint(physical[name].name, table.name)
                if found:
                    return found
            return None

        lonely = [name for component in components if len(component) == 1 for name in component]
        if lonely and len(lonely) == len(physical):
            message = (
                f"Tables {', '.join(labels[name] for name in lonely)} are read in the same FROM/JOIN list with no "
                f"predicate linking them, so every row of one pairs with every row of the other (cartesian product): "
                f"counts come back multiplied and sums inflated."
            )
        elif lonely:
            if len(lonely) == 1:
                subject = f"Table {labels[lonely[0]]} appears in the FROM/JOIN list"
                pronoun, those = "it", "that table"
            else:
                subject = f"Tables {', '.join(labels[name] for name in lonely)} appear in the FROM/JOIN list"
                pronoun, those = "them", "those tables"
            message = (
                f"{subject} but no predicate links {pronoun} to the rest, so every row of {those} pairs with every "
                f"row of the others (cartesian product): counts come back multiplied and sums inflated."
            )
        else:
            names = [labels[component[0]] for component in components]
            message = (
                f"The tables {', '.join(names)} are read in groups with no predicate between the groups, so every "
                f"row of one group pairs with every row of the others (cartesian product): counts come back "
                f"multiplied and sums inflated."
            )
        details: list[str] = []
        for join in joins:
            on = join.args.get("on")
            key = next((name for name in sources if name.casefold() == join.this.alias_or_name.casefold()), None)
            if on is None or key not in lonely:
                continue
            owner = _side_owner(on, select, sources, lookup)
            if owner is not None and owner != key:
                # owner can be a CTE or a derived table, which has a name but no table label.
                details.append(f"The ON clause {on.sql()} compares only columns of {labels.get(owner, owner)}.")
        if lonely:
            suggestion = example(lonely[0])
            if suggestion:
                message += f" Add a condition that ties the tables together, for example {suggestion}."
            else:
                message += " Add a condition that ties the tables together, or remove the unlinked table from the query."
        else:
            message += " Add a condition that ties the groups together."
        if details:
            message += " " + " ".join(details[:2])
        out.append(message)
    return out


# --------------------------------------------------------------- NULL semantics
# Two ways SQL that runs fine loses rows to NULL: NOT IN over a subquery that returns a NULL is
# never true, and a negative filter (<>, NOT IN, NOT LIKE) is not true for a NULL. Judged from the
# stored profile (null_fraction, holds_no_value), the declared nullability and the primary key: no
# probe. (Outer-join WHERE filters are handled by outer_join_filters below.)
_NULL_TOLERANT = (exp.Is, exp.Coalesce, exp.NullSafeEQ, exp.NullSafeNEQ, exp.Case, exp.If)


def _unparen(node: exp.Expression) -> exp.Expression:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _negated(node: exp.Expression) -> tuple[exp.Expression, bool]:
    """*node* without parentheses and a leading NOT, and whether a NOT (or NOT LIKE) was there."""
    node = _unparen(node)
    if isinstance(node, exp.Not):
        return _unparen(node.this), True
    return node, bool(node.args.get("negate"))


def _null_share(col: dict[str, Any]) -> float | None:
    """The profiled NULL share of a column: 1.0 when it held no value at all, None when never profiled."""
    if col.get("holds_no_value"):
        return 1.0
    share = col.get("null_fraction")
    return float(share) if share is not None else None


def _percent(share: float) -> str:
    return "under 1%" if 0 < share < 0.01 else f"{share:.0%}"


def _in_primary_key(col: dict[str, Any]) -> bool:
    pk = col.get("table_pk")
    if isinstance(pk, str):
        try:
            pk = json.loads(pk)
        except ValueError:
            return False
    return isinstance(pk, list) and any(str(k).casefold() == col["name"].casefold() for k in pk)


def _own_columns(node: exp.Expression, select: exp.Select) -> list[exp.Column]:
    """Columns of *node* that this SELECT reads itself, not those of a subquery inside it."""
    columns = [node] if isinstance(node, exp.Column) else list(node.find_all(exp.Column))
    return [c for c in columns if c.find_ancestor(exp.Select) is select]


def _guarded(select: exp.Select, scope: Scope) -> set[PhysicalColumn]:
    """Columns this SELECT's WHERE, ON or HAVING tests with IS NULL or IS NOT NULL. A test in the
    SELECT list only labels the rows that are left."""
    out: set[PhysicalColumn] = set()
    for node in select.find_all(exp.Is):
        if node.find_ancestor(exp.Select) is select and isinstance(node.this, exp.Column):
            if node.find_ancestor(exp.Where, exp.Having, exp.Join) is None:
                continue
            if (phys := _trace(scope, node.this)) is not None:
                out.add(phys)
    return out


def _subquery_rejects_nulls(select: exp.Select, scope: Scope, phys: PhysicalColumn) -> bool:
    """Whether the subquery's WHERE keeps NULLs of *phys* out: IS NOT NULL, or any comparison on it."""
    where = select.args.get("where")
    if where is None:
        return False
    for conjunct in _conjuncts(where.this):
        inner, negated = _negated(conjunct)
        if isinstance(inner, exp.Is):
            if negated and isinstance(inner.this, exp.Column) and _trace(scope, inner.this) == phys:
                return True
            continue
        if conjunct.find(*_NULL_TOLERANT) is not None or isinstance(inner, exp.Or):
            continue
        if negated and isinstance(inner, exp.And):
            continue  # NOT (x = 1 AND y = 2) is true for a NULL x wherever y differs
        if any(_trace(scope, c) == phys for c in _own_columns(conjunct, select)):
            return True
    return False


def _where_conjunct(node: exp.Expression) -> exp.Select | None:
    """The SELECT whose WHERE holds *node* as a top-level AND-part, or None."""
    where = node.find_ancestor(exp.Where)
    if where is None or not any(c is node for c in _conjuncts(where.this)):
        return None
    return where.parent if isinstance(where.parent, exp.Select) else None


def null_semantics(tree: exp.Expression, dialect: str | None, lookup: Lookup) -> tuple[list[str], list[str]]:
    """Filters that lose rows to NULL without an error. Returns ``(errors, warnings)``."""
    errors: list[str] = []
    warnings: list[str] = []
    scopes = _scopes(tree)
    by_select = {id(s.expression): s for s in scopes}
    seen: set[str] = set()

    def sql(node: exp.Expression) -> str:
        return node.sql(dialect=dialect)

    def report(bucket: list[str], kind: str, message: str) -> None:
        if message in seen:
            return
        seen.add(message)
        bucket.append(message)
        logger.debug("null semantics: %s: %s", kind, message)

    for scope in scopes:
        select = scope.expression
        if not isinstance(select, exp.Select):
            continue
        sources: dict[str, Any] = dict(scope.sources)
        guarded = _guarded(select, scope)

        # 1. NOT IN (subquery) over a column that holds NULLs, and NOT IN (..., NULL).
        for node in list(select.find_all(exp.In)):
            if node.find_ancestor(exp.Select) is not select:
                continue
            outer = node.parent
            while isinstance(outer, exp.Paren):
                outer = outer.parent
            if not (isinstance(outer, exp.Not) or node.args.get("negate")):
                continue
            whole = outer if isinstance(outer, exp.Not) else node
            if whole.find_ancestor(exp.Where, exp.Having, exp.Join) is None:
                continue  # NOT IN in a SELECT list yields NULL for a row, it drops none
            outcome = "this query returns no rows" if _where_conjunct(whole) is select else "this condition is never true"
            if any(isinstance(e, exp.Null) for e in node.expressions):
                report(
                    errors, "NOT IN with NULL",
                    f"{sql(whole)} lists NULL, and x NOT IN (..., NULL) is never true, so {outcome}. Drop NULL from "
                    f"the list; to keep rows where {sql(node.this)} is NULL, add OR {sql(node.this)} IS NULL.",
                )
                continue
            query = node.args.get("query")
            inner = _unwrap_select(query) if query is not None else None
            sub = by_select.get(id(inner)) if inner is not None else None
            if sub is None or len(inner.expressions) != 1:
                continue
            projection = inner.expressions[0].unalias()
            if not isinstance(projection, exp.Column):
                continue
            phys = _trace(sub, projection)
            col = lookup(phys) if phys else None
            if col is None or _in_primary_key(col) or col.get("is_nullable") in (0, False):
                continue
            share = _null_share(col)
            if share == 0 or _subquery_rejects_nulls(inner, sub, phys):
                continue
            name = f"{phys.table}.{phys.column}"
            source = sub.sources.get(projection.table)
            if isinstance(source, exp.Table):
                origin = f"{source.db}.{source.name}" if source.db else source.name
            elif isinstance(source, Scope) and projection.table in {c.alias_or_name for c in tree.find_all(exp.CTE)}:
                origin = projection.table
            else:
                origin = None
            fix = (
                f"NOT EXISTS (SELECT 1 FROM {origin} AS s WHERE s.{projection.name} = {sql(node.this)}) "
                f"(keep the subquery's other conditions)"
                if origin else "NOT EXISTS with the subquery correlated on the compared column"
            )
            fix += f", or add WHERE {sql(projection)} IS NOT NULL to the subquery"
            if share is None:
                report(
                    warnings, "NOT IN over a nullable column",
                    f"{sql(node.this)} NOT IN (SELECT {sql(projection)} ...): {name} is declared nullable, and once "
                    f"the subquery returns a single NULL, NOT IN is never true and {outcome}. Write {fix}.",
                )
            else:
                report(
                    errors, "NOT IN over a column holding NULLs",
                    f"{sql(node.this)} NOT IN (SELECT {sql(projection)} ...): {_percent(share)} of {name} is NULL, "
                    f"so the subquery returns a NULL, NOT IN is never true and {outcome}. Write {fix}.",
                )

        where = select.args.get("where")
        if where is None:
            continue
        conjuncts = list(_conjuncts(where.this))

        # 2. Skip sources whose outer-join WHERE filter is already flagged by outer_join_filters,
        #    so negative filters on that side do not emit a second warning.
        order = _from_sources(select)
        turned = {
            owner
            for _, nulls in _null_extended(select, order)
            for conjunct in conjuncts
            for owner in nulls
            if _rejects(conjunct, owner, select, sources, lookup)
        }

        # 3. Negative filters that are not true for NULL: <>, !=, NOT IN (list), NOT LIKE.
        for conjunct in conjuncts:
            inner, negated = _negated(conjunct)
            if isinstance(inner, exp.NEQ):
                operand = next((side for side in (inner.left, inner.right) if isinstance(side, exp.Column)), None)
                other = inner.right if operand is inner.left else inner.left
                if operand is None or isinstance(other, (exp.Column, exp.Null)) or other.find(exp.Column) is not None:
                    continue  # x <> NULL is an error of its own (pitfalls.null_comparison)
            elif negated and isinstance(inner, exp.In) and not inner.args.get("query"):
                operand = inner.this
                if any(isinstance(e, exp.Null) for e in inner.expressions):
                    continue  # reported by check 1
            elif negated and isinstance(inner, (exp.Like, exp.ILike)):
                operand = inner.this
            else:
                continue
            if not isinstance(operand, exp.Column) or _alias_of(operand, sources, lookup) in turned:
                continue
            phys = _trace(scope, operand)
            col = lookup(phys) if phys else None
            share = _null_share(col) if col else None
            if not share or phys in guarded:
                continue
            name = f"{phys.table}.{phys.column}"
            report(
                warnings, "negative filter drops NULL rows",
                f"{_percent(share)} of {name} is NULL and those rows are excluded by {sql(conjunct)}, because a "
                f"comparison with NULL is not true. If rows with no value should count, write "
                f"({sql(conjunct)} OR {sql(operand)} IS NULL) or compare COALESCE({sql(operand)}, '') instead; "
                f"if excluding them is intended, add {sql(operand)} IS NOT NULL to say so.",
            )
    return errors, warnings


# ------------------------------------------------ empty-result & aggregate shape
def _from_sources(select: exp.Select) -> list[str]:
    """The sources of one scope in the order SQL associates them: FROM, then each join."""
    names: list[str] = []
    from_ = select.args.get("from_")
    if from_ is not None:
        names.append(from_.this.alias_or_name)
        for extra in from_.expressions or []:
            names.append(extra.alias_or_name)
    for join in select.args.get("joins") or []:
        names.append(join.this.alias_or_name)
    return names


def _null_extended(select: exp.Select, order: list[str]) -> list[tuple[str, set[str]]]:
    """``(kind, sources)`` for each outer join: the sources its NULLs stand in for.

    In ``a LEFT JOIN b`` the unmatched ``a`` rows carry NULLs for ``b``; ``a RIGHT JOIN b`` does the
    opposite, and ``FULL`` both. The left operand of a RIGHT join is everything to its left, in the
    order the query writes it.
    """
    joins = list(select.args.get("joins") or [])
    base = len(order) - len(joins)  # the FROM sources come first, however many a comma lists
    out: list[tuple[str, set[str]]] = []
    for index, join in enumerate(joins):
        kind = (join.side or "").upper()
        target = order[base + index] if base + index < len(order) else join.this.alias_or_name
        if kind == "LEFT":
            out.append(("LEFT", {target}))
        elif kind == "RIGHT":
            out.append(("RIGHT", set(order[: base + index])))
        elif kind == "FULL":
            out.append(("FULL", set(order[: base + index + 1])))
    return out


# Nodes that pass a NULL through, or decide what one means: a condition through one of them does
# not turn the unmatched rows away by itself. IF and IIF parse as If; IFNULL and NVL as Coalesce.
_NULL_PASSING = (exp.Coalesce, exp.Case, exp.If, exp.Nvl2, exp.Is, exp.NullSafeEQ, exp.NullSafeNEQ)


def _wrapped(column: exp.Column, stop: exp.Expression) -> bool:
    """Whether one of those nodes sits between *column* and *stop*, the condition being read."""
    node = column.parent
    while node is not None and node is not stop:
        if isinstance(node, _NULL_PASSING):
            return True
        node = node.parent
    return False


def _rejects(
    node: exp.Expression,
    owner: str,
    select: exp.Select,
    sources: dict[str, Any],
    lookup: Lookup | None,
) -> bool:
    """Whether *node* is never TRUE when the columns of *owner* are NULL.

    AND rejects when either side does, OR only when both do (an unmatched row can still survive
    through a branch that does not read the outer join), and NOT keeps a NULL a NULL, so the
    condition under it decides. A NULL-passing wrapper does not reject by itself.
    """
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.Or):
        return _rejects(node.left, owner, select, sources, lookup) and _rejects(
            node.right, owner, select, sources, lookup
        )
    if isinstance(node, exp.And):
        return _rejects(node.left, owner, select, sources, lookup) or _rejects(
            node.right, owner, select, sources, lookup
        )
    if isinstance(node, exp.Not):
        return _rejects(node.this, owner, select, sources, lookup)
    if isinstance(node, _NULL_PASSING):
        return False
    for column in node.find_all(exp.Column):
        if column.find_ancestor(exp.Select) is not select:
            continue  # a subquery of this scope has its own sources
        if _wrapped(column, node):
            continue
        if _alias_of(column, sources, lookup) == owner:
            return True
    return False


def outer_join_filters(
    tree: exp.Expression, lookup: Lookup | None = None, dialect: str | None = None
) -> list[str]:
    """A WHERE condition on the null-extended side of an outer join drops its unmatched rows.

    ``a LEFT JOIN b`` keeps every ``a`` row, with NULLs for ``b`` where nothing matched. A WHERE
    comparison on a ``b`` column is UNKNOWN for those rows, so they go: the query answers as an
    inner join, which is usually not what a LEFT JOIN was written for. A condition in the ON clause
    does not do this (it decides what matches), ``IS NULL`` is the anti-join idiom and is left
    alone, and so is a column inside COALESCE, CASE or IF, or in a subquery of its own. An OR is
    reported only when every branch reads the null side, because otherwise an unmatched row can
    still survive through the other branch. One warning per join lists every condition that does.
    """
    out: list[str] = []
    for scope in _scopes(tree):
        select = scope.expression
        if not isinstance(select, exp.Select):
            continue
        where = select.args.get("where")
        joins = list(select.args.get("joins") or [])
        if where is None or not joins:
            continue
        order = _from_sources(select)
        sources: dict[str, Any] = dict(scope.sources)
        physical = _source_tables(scope)

        def label(name: str) -> str:
            table = physical.get(name)
            return _source_label(name, table) if table is not None else name

        for kind, nulls in _null_extended(select, order):
            if not nulls:
                continue
            conditions: list[str] = []
            tested: list[str] = []
            for conjunct in _conjuncts(where.this):
                hits = [
                    owner for owner in sorted(nulls) if _rejects(conjunct, owner, select, sources, lookup)
                ]
                if not hits:
                    continue
                condition = conjunct.sql(dialect=dialect) if dialect else conjunct.sql()
                if condition not in conditions:
                    conditions.append(condition)
                for owner in hits:
                    if owner not in tested:
                        tested.append(owner)
            if not conditions:
                continue
            side = {"LEFT": "right", "RIGHT": "left"}.get(kind)
            origin = f"the {side} side of an outer join" if side else "an outer join"
            nulled = f" ({label(tested[0])} NULL)" if len(tested) == 1 else ""
            out.append(
                f"{' and '.join(conditions)} in WHERE tests "
                f"{', '.join(label(name) for name in tested)} from {origin}, so the rows with no match"
                f"{nulled} are dropped and the join answers as an inner one. Move the condition into "
                "ON to keep those rows, or make the join INNER to say it."
            )
    return out


def _unwrap_select(tree: exp.Expression) -> exp.Select | None:
    node = tree
    while isinstance(node, exp.Subquery):
        node = node.this
    return node if isinstance(node, exp.Select) else None


def _is_number(value: Any) -> bool:
    return isinstance(value, numbers.Number) and not isinstance(value, bool)


def _bare_aggregate(output: exp.Expression) -> exp.Expression:
    """*output* without alias or parentheses, and the aggregate inside ``AGG(...) FILTER (...)``."""
    expr = output.unalias().unnest()
    return expr.this.unnest() if isinstance(expr, exp.Filter) else expr


def _aggregates_only(output: exp.Expression) -> bool:
    """Whether *output* reads columns only through aggregates of this SELECT."""
    expr = output.unalias()
    if expr.find(exp.Window, exp.Subquery, exp.Select) is not None:
        return False
    return expr.find(exp.AggFunc) is not None and all(
        # An aggregate's FILTER (WHERE ...) sits beside it under exp.Filter.
        col.find_ancestor(exp.AggFunc, exp.Filter) is not None
        for col in expr.find_all(exp.Column)
    )


def grouped_aggregate_only(tree: exp.Expression, dialect: str | None = None) -> str | None:
    """Warn when a query has GROUP BY and selects only aggregates.

    Such a query returns one row per qualifying group, so 0 rows when no group qualifies
    rather than a single row holding 0.
    """
    select = _unwrap_select(tree)
    if select is None:
        return None
    group = select.args.get("group")
    if group is None:
        return None
    outputs = list(select.expressions)
    if not outputs or not all(_aggregates_only(o) for o in outputs):
        return None
    keys = ", ".join(key.sql(dialect=dialect) for key in group.expressions)
    return (
        f"GROUP BY {keys} with only aggregates in SELECT returns one row per qualifying group, "
        "and 0 rows when no group qualifies (not a single row holding 0). If you want one summary "
        "number over the groups, aggregate outside a subquery (for example, SELECT COUNT(*) FROM "
        "(<this query>) AS g)."
    )


def is_aggregate_over_nothing(tree: exp.Expression, rows: list[list[Any]]) -> bool:
    """Whether an ungrouped all-aggregate query returned what it produces over 0 rows.

    That is exactly one row where every value is NULL or the 0 of a bare ``COUNT``.
    A 0 from SUM/MIN/MAX can come from real rows and does not qualify.
    """
    select = _unwrap_select(tree)
    if select is None or select.args.get("group") is not None:
        return False
    outputs = list(select.expressions)
    if not outputs or not all(_aggregates_only(o) for o in outputs):
        return False
    if len(rows) != 1 or len(rows[0]) != len(outputs):
        return False
    return all(
        value is None
        or (isinstance(_bare_aggregate(output), exp.Count) and _is_number(value) and value == 0)
        for output, value in zip(outputs, rows[0])
    )


# ------------------------------------------------- what the question states
# Adapted from NVIDIA Auto Ontology's react/requirements.py (#831), which reads a question's
# requirements with one LLM call and checks each against the final SQL. Here the host model
# wrote the SQL and no LLM is called: the requirements are read from the question with
# patterns (English and Korean), and the check stays lenient because a false alarm costs the
# model a turn. Showing a requirement is not meeting it; this catches a query that cannot.

_YEAR = re.compile(r"(?<![\d.])(?<!\d,)(?:19|20)\d{2}(?!\d|[.,]\d|\s*(?:%|percent\b|퍼센트))", re.IGNORECASE)
_DATE_TEXT = re.compile(r"\d{4}-\d{2}")
_NUMBER_WORDS = {
    w: i
    for i, w in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
        "fifteen sixteen seventeen eighteen nineteen twenty".split()
    )
}
# A whole number: never part of a longer number ("10%" gives no 1, "1000" no 100), digits grouped
# by commas or not; or a number word standing on its own.
_N = r"(?<![\d.,])(\d+(?:,\d{3})*(?![\d.]|,\d)|(?:" + "|".join(sorted(_NUMBER_WORDS, key=len, reverse=True)) + r")\b)"
# What turns "top 5" into a share or a window: "top 5%", "top 5 percent", "상위 20퍼센트", "first 3 days".
_NOT_COUNT = r"(?!\s*(?:%|percent\b|per\s*cent\b|pct\b|퍼센트|프로|days?\b|weeks?\b|months?\b|quarters?\b|years?\b|hours?\b|일|주|개월|달|분기|년))"
# "top 5", "bottom three", "first 10", "5 largest", "상위 5개", "하위 3", "5위까지". "top 5%" is a share.
_TOP_N = re.compile(
    rf"\b(?:top|bottom|first|last|highest|lowest|largest|smallest|biggest)\s+{_N}{_NOT_COUNT}"
    rf"|{_N}\s+(?:most|least|highest|lowest|largest|smallest|biggest|best|worst|top)\b"
    rf"|(?:상위|하위|탑|(?<![a-z])top)\s*{_N}{_NOT_COUNT}|{_N}\s*위까지",
    re.IGNORECASE,
)
# A single extreme with no count: "which region has the highest revenue", "가장 많이 팔린".
_TOP_ONE = re.compile(
    r"\bthe\s+(?:highest|lowest|most|least|largest|smallest|biggest|best|worst|top|maximum|minimum)\b"
    r"|가장\s*(?:많|높|큰|적|낮|작|비싼|싼|긴|짧|오래|최근)|최대|최소|최고|최저",
    re.IGNORECASE,
)
_RELATIVE = re.compile(
    r"\b(?:last|past|previous|recent|next)\s+(?:\d+|" + "|".join(_NUMBER_WORDS) + r"|few|several)?\s*"
    r"(?:days?|weeks?|months?|quarters?|years?)\b"
    r"|\b(?:this|current)\s+(?:week|month|quarter|year)\b|\byesterday\b|\btoday\b"
    r"|\byear[- ]to[- ]date\b|\bytd\b|\bmonth[- ]to[- ]date\b"
    # "최근 주문" is a recent order, not a recent week.
    r"|최근\s*\d*\s*(?:일|주(?!문|소)|개월|달|분기|년|해)|지난\s*\d*\s*(?:일|주(?!문|소)|개월|달|분기|년|해)"
    r"|올해|금년|작년|지난해|전년|이번\s*(?:주|달|분기)|이달|어제|오늘|금일",
    re.IGNORECASE,
)
_ORDER = re.compile(
    # "customers who ordered by phone" names a channel, not a sort order.
    r"(?<!\bwho )(?<!\bthat )\b(?:sort(?:ed)?|order(?:ed)?|rank(?:ed)?|list(?:ed)?)\s+(?:them\s+|it\s+)?by\b"
    r"|\bin\s+(?:descending|ascending|alphabetical|chronological|reverse)\s+order\b"
    r"|\bfrom\s+(?:highest|lowest|largest|smallest|most|least|newest|oldest)\s+to\b"
    r"|정렬|내림차순|오름차순|순으로|순서대로",
    re.IGNORECASE,
)
_RATIO = re.compile(
    r"\b(?:percentage|proportion|ratio|fraction\s+of|share\s+of|what\s+percent|how\s+many\s+percent)\b"
    r"|(?<![\d.\s])\s*\bpercent\s+of\b|비율|비중|점유율|몇\s*(?:퍼센트|%|프로)",
    re.IGNORECASE,
)
# Korean units compose ("백억" is 10^10, not 억): the longest unit before 단위 is the one stated.
_KO_SCALE = {"천": 10**3, "만": 10**4, "십만": 10**5, "백만": 10**6, "천만": 10**7, "억": 10**8,
             "십억": 10**9, "백억": 10**10, "천억": 10**11, "조": 10**12}
_SCALE = re.compile(
    r"\bin\s+(thousands|millions|billions)\b|(?<![가-힣])("
    + "|".join(sorted(_KO_SCALE, key=len, reverse=True))
    + r")\s*(?:원\s*|달러\s*)?단위",
    re.IGNORECASE,
)
_SCALE_FACTORS = {"thousands": 1_000, "millions": 1_000_000, "billions": 1_000_000_000, **_KO_SCALE}
_DISTINCT = re.compile(
    r"\b(?:distinct|unique)\b|\bhow\s+many\s+different\b|고유|중복\s*(?:없|을?\s*제외|\s*제거)|서로\s*다른",
    re.IGNORECASE,
)
_DATE_NODE = re.compile(r"Date|Time|Interval|Current|Now", re.IGNORECASE)
_DATE_FUNCTIONS = {"now", "date", "datetime", "julianday", "strftime", "getdate", "sysdate", "today"}
_RANK_FUNCTIONS = (exp.RowNumber, exp.Rank, exp.DenseRank)


@dataclass(frozen=True)
class Requirement:
    """One thing the question states the answer must respect: kind, the question's words, a value."""

    kind: str
    phrase: str
    value: int | None = None


def _count(text: str) -> int | None:
    text = text.strip().casefold().replace(",", "")
    return int(text) if text.isdigit() else _NUMBER_WORDS.get(text)


def question_requirements(question: str | None) -> list[Requirement]:
    """The requirements *question* states in words the patterns know, each with its phrase."""
    q = " ".join((question or "").split())
    if not q:
        return []
    out: list[Requirement] = []
    for m in dict.fromkeys(m.group(0) for m in _YEAR.finditer(q)):
        out.append(Requirement("time", m, int(m)))
    top = next(_TOP_N.finditer(q), None)
    if top:
        n = _count(next(g for g in top.groups() if g))
        if n:
            out.append(Requirement("top_n", top.group(0), n))
    elif (one := _TOP_ONE.search(q)) is not None:
        out.append(Requirement("top_one", one.group(0), 1))
    for kind, pattern in (("relative_time", _RELATIVE), ("order", _ORDER), ("ratio", _RATIO), ("distinct", _DISTINCT)):
        if (m := pattern.search(q)) is not None:
            out.append(Requirement(kind, m.group(0).strip()))
    if (m := _SCALE.search(q)) is not None:
        out.append(Requirement("scale", m.group(0), _SCALE_FACTORS[(m.group(1) or m.group(2)).casefold()]))
    return out


def _literals(tree: exp.Expression) -> tuple[list[str], list[Decimal]]:
    strings: list[str] = []
    values: list[Decimal] = []
    for lit in tree.find_all(exp.Literal):
        text = str(lit.this)
        if lit.is_string:
            strings.append(text)
            continue
        try:
            value = Decimal(text)
        except InvalidOperation:
            continue
        values.append(-value if isinstance(lit.parent, exp.Neg) else value)
    return strings, values


def _computes_dates(tree: exp.Expression, strings: list[str], values: list[Decimal]) -> bool:
    """Whether *tree* can bound a time window: a date function, an interval, a date or year literal."""
    if any(_DATE_TEXT.search(s) or _YEAR.fullmatch(s.strip()) for s in strings):
        return True
    if any(v == v.to_integral_value() and 1900 <= v <= 2099 for v in values):
        return True
    for node in tree.walk():
        if isinstance(node, exp.Interval):
            return True
        if isinstance(node, exp.Anonymous):
            if str(node.name).casefold() in _DATE_FUNCTIONS:
                return True
        elif isinstance(node, exp.Func) and _DATE_NODE.search(type(node).__name__):
            return True
    return False


def _unmet(req: Requirement, tree: exp.Expression, strings: list[str], values: list[Decimal]) -> str | None:
    """Why *tree* cannot meet *req*, or None."""
    kind = req.kind
    if kind == "time":
        year = str(req.value)
        if any(year in s for s in strings) or any(str(v).startswith(year) for v in values):
            return None
        return f"no literal in the query holds the year {year}"
    if kind == "top_n":
        if Decimal(req.value or 0) in values:
            return None
        return f"the query has no {req.value}, as a LIMIT or a rank cutoff"
    if kind == "top_one":
        if tree.find(exp.Max, exp.Min, exp.Limit, exp.Fetch, exp.Order, *_RANK_FUNCTIONS) is not None or Decimal(1) in values:
            return None
        return "the query has no ORDER BY with LIMIT, no MAX or MIN and no rank, so it does not pick the extreme row"
    if kind == "relative_time":
        if _computes_dates(tree, strings, values):
            return None
        return "the query has no date function, interval, current date or date literal to bound the window"
    if kind == "order":
        if tree.find(exp.Order) is not None:
            return None
        return "the query has no ORDER BY"
    if kind == "ratio":
        if tree.find(exp.Div, exp.Avg, exp.CumeDist, exp.PercentRank) is not None or any(
            str(n.name).casefold() == "ratio_to_report" for n in tree.find_all(exp.Anonymous)
        ):
            return None
        return "the query divides nothing and averages nothing, so it returns a quantity, not a share"
    if kind == "scale":
        if Decimal(req.value or 0) in values or tree.find(exp.Pow) is not None:
            return None
        return f"the query has no {req.value:,} to scale the figure by"
    if kind == "distinct":
        if tree.find(exp.Distinct, exp.Group) is not None:
            return None
        return "the query has no DISTINCT and no GROUP BY"
    return None


_AGE_N = re.compile(
    r"\baged?\s+(\d{1,3})\b|\b(\d{1,3})\s*(?:or\s+older|years?\s+old)\b|만\s*(\d{1,3})\s*세|(\d{1,3})\s*세\s*이상",
    re.IGNORECASE,
)
_AS_OF_DATE = re.compile(r"((?:19|20)\d{2})-(\d{2})-(\d{2})")


def _age_cutoff_meets(question: str | None, strings: list[str], year: int | None) -> bool:
    """A birth-date cutoff of as-of minus N years already states the year the question names.

    Same month and day, with the year reduced by the age, meets that year without writing it again.
    """
    if year is None:
        return False
    ages = [int(g) for m in _AGE_N.finditer(question or "") for g in m.groups() if g]
    if not ages:
        return False
    dates = [s.strip()[:10] for s in strings]
    for as_year, month, day in _AS_OF_DATE.findall(question or ""):
        if int(as_year) != year:
            continue
        for age in ages:
            cutoff = f"{int(as_year) - age:04d}-{month}-{day}"
            if cutoff in dates:
                return True
    return False


def unmet_requirements(tree: exp.Expression, question: str | None) -> list[str]:
    """One warning for each requirement *question* states that *tree* shows no sign of meeting."""
    reqs = question_requirements(question)
    if not reqs:
        return []
    strings, values = _literals(tree)
    out = []
    for req in reqs:
        why = _unmet(req, tree, strings, values)
        if why and req.kind == "time" and _age_cutoff_meets(question, strings, req.value):
            why = None
        if why:
            out.append(
                f'The question states "{req.phrase}", but {why}. Fix the query if it drops this; '
                "if it meets it another way, ignore this warning."
            )
    if out:
        logger.info("question requirements unmet: %s of %s (%s)", len(out), len(reqs), ", ".join(r.kind for r in reqs))
    return out


# ------------------------------------------------------- mixed-case identifiers
def quote_mixed_case(
    tree: exp.Expression, dialect: str | None, catalog_columns: list[dict[str, Any]]
) -> tuple[exp.Expression, list[str]]:
    """Quote unquoted table and column names whose stored spelling the dialect would fold away.

    PostgreSQL lowercases an unquoted ``OrderDate``, so the name no longer matches the stored one. Returns the corrected tree and the names it quoted; the tree
    is returned unchanged when nothing needed quoting.
    """
    if (dialect or "").lower() not in FOLDS_LOWER:
        return tree, []
    fold = str.lower

    def spellings(names: list[str]) -> dict[str, str]:
        by_fold: dict[str, set[str]] = {}
        for n in names:
            by_fold.setdefault(n.casefold(), set()).add(n)
        # Only names with one stored spelling that folding would change.
        return {k: next(iter(v)) for k, v in by_fold.items() if len(v) == 1 and fold(next(iter(v))) != next(iter(v))}

    columns = spellings([c["name"] for c in catalog_columns])
    tables = spellings([c["table_name"] for c in catalog_columns])
    if not columns and not tables:
        return tree, []

    defined = {cte.alias.casefold() for cte in tree.find_all(exp.CTE) if cte.alias}
    aliases = {a.alias.casefold() for a in tree.find_all(exp.Alias) if a.alias}
    table_aliases = {t.alias.casefold() for t in tree.find_all(exp.Table, exp.Subquery) if t.alias}
    fixed = tree.copy()
    quoted: list[str] = []

    def fix(identifier: exp.Expression | None, known: dict[str, str]) -> None:
        if not isinstance(identifier, exp.Identifier) or identifier.args.get("quoted"):
            return
        stored = known.get(identifier.name.casefold())
        if stored is None:
            return
        identifier.set("this", stored)
        identifier.set("quoted", True)
        if stored not in quoted:
            quoted.append(stored)

    for table in fixed.find_all(exp.Table):
        if table.name.casefold() not in defined:
            fix(table.this, tables)
    for column in fixed.find_all(exp.Column):
        if not column.table and column.name.casefold() in aliases:
            continue  # ORDER BY total: an output alias of this query, not a stored column
        fix(column.this, columns)
        qualifier = column.args.get("table")
        if qualifier is not None and qualifier.name.casefold() not in table_aliases | defined:
            fix(qualifier, tables)  # Orders.OrderDate, with the table used under its own name
    return (fixed, quoted) if quoted else (tree, [])
