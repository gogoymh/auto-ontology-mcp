"""Rewrite a direct fan-out aggregate into SQL that aggregates each one-side row once.

``Validator._check_fanout`` warns when an aggregate reads a column of the one side of a
one-to-many join, so each one-side row counts once per matching many-side row. This module
builds the corrected query from a closed list of rules, on the qualified AST:

* ``count_distinct``: ``COUNT(o.c)`` where ``c`` is the one side's key or a unique column
  becomes ``COUNT(DISTINCT o.c)``.
* ``count_distinct_key``: any other ``COUNT(<expr over o>)`` with a single-column key ``k``
  becomes ``COUNT(DISTINCT CASE WHEN <expr> IS NOT NULL THEN o.k END)``. The two COUNT rules
  apply aggregate by aggregate, so COUNTs of different one-side tables in a join chain are
  each deduplicated by their own key.
* ``count_distinct_rows``: ``COUNT(*)`` that the check names as counting one side's rows
  (a knowledge table joined to a link table such as passage_terms) becomes ``COUNT(DISTINCT o.k)``.
* ``distinct_one_side_rows``: SUM, AVG, and COUNT under a composite key. The original FROM,
  JOIN and WHERE first pick the DISTINCT group values and one-side keys; the one-side table
  is joined back on its key and the SELECT aggregates those rows, with GROUP BY, HAVING,
  ORDER BY and LIMIT carried over. Used only when every aggregate of the SELECT reads the
  one side alone.

MIN and MAX are left alone: a repeated row does not change them. Any other shape (set
operations, window functions, SELECT DISTINCT, a fan-out inside a subquery, aggregates of
the many side next to a SUM or AVG fan-out, an aggregate other than COUNT, SUM, AVG, MIN and
MAX such as GROUP_CONCAT, a one side without a key that can never be NULL) gets no
rewrite. The caller re-validates the result and drops it unless it comes back clean.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable

from sqlglot import exp

log = logging.getLogger(__name__)

# The aggregates the rules know: any other one (GROUP_CONCAT, STRING_AGG, ...) would change
# its result over deduplicated rows, so a SELECT holding one gets no rewrite.
_RULE_AGGREGATES = (exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max)

# Clauses the rewrite knows how to carry; a SELECT with any other clause set is left alone.
_CARRIED = {"expressions", "from_", "joins", "where", "group", "having", "order", "limit", "offset", "with"}


def _pk(rows: list[dict[str, Any]]) -> list[str]:
    for c in rows:
        pk = c.get("table_pk")
        if isinstance(pk, str):
            try:
                pk = json.loads(pk)
            except ValueError:
                pk = None
        if isinstance(pk, list) and pk:
            return [str(k) for k in pk]
    return []


def _not_null(c: dict[str, Any]) -> bool:
    """Declared NOT NULL, or profiled with no NULL."""
    return c.get("is_nullable") in (0, False) or c.get("null_fraction") == 0


def _key(rows: list[dict[str, Any]], dialect: str | None = None) -> tuple[list[str], set[str]]:
    """The one side's row key (its primary key, else one non-null unique column) and the
    casefolded names of columns that identify a row on their own.

    The rewrites join or count by the key with ``=``, so a key column holding NULL loses rows.
    SQLite lets any primary-key column but a single INTEGER one (the rowid) hold NULL, so there a
    primary key counts only when its columns are NOT NULL or profiled without NULLs."""
    pk = _pk(rows)
    unique = {c["name"].casefold() for c in rows if c.get("is_unique")}
    if len(pk) == 1:
        unique.add(pk[0].casefold())
    if pk and (dialect or "sqlite").casefold() == "sqlite":
        by_name = {c["name"].casefold(): c for c in rows}
        rowid = len(pk) == 1 and str((by_name.get(pk[0].casefold()) or {}).get("data_type") or "").upper() == "INTEGER"
        unsafe = [k for k in pk if not rowid and not _not_null(by_name.get(k.casefold(), {}))]
        if unsafe:
            log.info("fanout_fix: primary key column(s) %s can hold NULL in SQLite; looking for another key", ", ".join(unsafe))
            pk = []
    if pk:
        return pk, unique
    for c in rows:
        if c.get("is_unique") and _not_null(c):
            return [c["name"]], unique
    return [], unique


def _sources(select: exp.Select) -> list[tuple[exp.Expression, exp.Join | None]]:
    from_ = select.args.get("from_")
    out: list[tuple[exp.Expression, exp.Join | None]] = [(from_.this, None)] if from_ is not None else []
    out += [(j.this, j) for j in select.args.get("joins") or []]
    return out


def _null_extended(select: exp.Select, alias: str) -> bool:
    """Whether an outer join can fill the *alias* source's columns with NULLs."""
    seen = False
    for source, join in _sources(select):
        side = (join.side or "").upper() if join is not None else ""
        if source.alias_or_name == alias:
            seen = True
            if side in ("LEFT", "FULL"):
                return True
        elif seen and side in ("RIGHT", "FULL"):
            return True
    return False


def _own(select: exp.Select, node: exp.Expression) -> bool:
    return node.find_ancestor(exp.Select) is select


def _fresh(tree: exp.Expression, base: str) -> str:
    taken = {n.casefold() for n in (t.alias_or_name for t in tree.find_all(exp.Table, exp.Subquery)) if n}
    name, i = base, 1
    while name.casefold() in taken:
        name, i = f"{base}{i}", i + 1
    return name


def correct(
    tree: exp.Expression,
    flagged: list[tuple[exp.Expression, tuple[str, str]]],
    columns_of: Callable[[str, str], list[dict[str, Any]]],
    dialect: str | None = None,
) -> tuple[exp.Expression, list[dict[str, str]]] | None:
    """The corrected query for the *flagged* fan-out aggregates of the qualified *tree*, with the
    rules applied, or None when no rule proves an equivalent rewrite.

    *flagged* holds each aggregate node the fan-out check warned about with its one-side table
    (schema, name); *columns_of* returns a table's catalog column rows.
    """
    unique: dict[int, tuple[exp.Expression, tuple[str, str]]] = {}
    for node, one in flagged:
        unique.setdefault(id(node), (node, one))
    flagged = list(unique.values())
    if not flagged or not isinstance(tree, exp.Select):
        return _skip("the query is not one SELECT")
    select = tree
    if select.args.get("distinct") is not None:
        return _skip("SELECT DISTINCT")
    if tree.find(exp.SetOperation) is not None or tree.find(exp.Window) is not None:
        return _skip("set operation or window function")
    if any(v not in (None, [], False) for k, v in select.args.items() if k not in _CARRIED):
        return _skip("a clause the rewrite does not carry")
    nodes = [n for n, _ in flagged]
    if any(not _own(select, n) for n in nodes):
        return _skip("a fan-out aggregate inside a subquery")
    if any(n.find(exp.Select) is not None for n in nodes):
        return _skip("a subquery inside the aggregate")
    for agg in select.find_all(exp.AggFunc):
        if _own(select, agg) and not isinstance(agg, _RULE_AGGREGATES):
            return _skip(f"{agg.sql(dialect=dialect)} is outside the closed rewrite rules")

    # Each flagged aggregate with the one-side table it reads directly, that table's key, and its alias.
    plans: list[tuple[exp.Expression, str, exp.Table, list[str], set[str]]] = []
    for node, (schema, table) in flagged:
        aliases = {c.table for c in node.find_all(exp.Column)}
        if not aliases and isinstance(node, exp.Count) and isinstance(node.this, exp.Star):
            # COUNT(*) counts the rows of the one side the fan-out check named.
            aliases = {s.alias_or_name for s, _ in _sources(select) if isinstance(s, exp.Table) and s.name.casefold() == table.casefold()}
        if len(aliases) != 1:
            return _skip("an aggregate reads several sources")
        alias = aliases.pop()
        source = next((s for s, _ in _sources(select) if s.alias_or_name == alias), None)
        if not isinstance(source, exp.Table) or source.name.casefold() != table.casefold():
            return _skip("the one side is not a table read directly")
        key, identifying = _key(columns_of(schema, table), dialect)
        if not key:
            return _skip(f"{table} has no primary key or non-null unique column")
        plans.append((node, alias, source, key, identifying))

    # COUNT under a single-column key is fixed aggregate by aggregate, so a chain of joins that
    # fans out two one-side tables gets each COUNT deduplicated by its own key.
    if all(isinstance(n, exp.Count) for n in nodes) and all(len(p[3]) == 1 for p in plans):
        done = _count_rules(select, [(n, alias, key[0], ident) for n, alias, _, key, ident in plans], dialect)
    else:
        if len({p[1] for p in plans}) != 1:
            return _skip("fan-out of several one-side tables")
        _, alias, source, key, _ = plans[0]
        done = _distinct_rows(select, alias, source, key, {id(n) for n in nodes}, dialect)
    if done is None:
        return None
    out, applied = done
    _drop_generated_aliases(out)
    seen: set[tuple[str, str]] = set()
    applied = [a for a in applied if (a["rule"], a["aggregate"]) not in seen and not seen.add((a["rule"], a["aggregate"]))]
    return out, applied


def _drop_generated_aliases(select: exp.Select) -> None:
    """Remove the ``_col_<n>`` output names qualification gave unnamed projections, unless the
    query refers to them (an ORDER BY position becomes such a name)."""
    used = {c.name for c in select.find_all(exp.Column) if not c.table}
    for i, e in enumerate(select.expressions):
        if isinstance(e, exp.Alias) and re.fullmatch(r"_col_\d+", e.alias) and e.alias not in used:
            select.expressions[i] = e.this


def _skip(reason: str) -> None:
    log.info("fanout_fix: no corrected SQL (%s)", reason)
    return None


def _count_rules(
    select: exp.Select, plans: list[tuple[exp.Expression, str, str, set[str]]], dialect: str | None
) -> tuple[exp.Expression, list[dict[str, str]]] | None:
    """Each (COUNT node, one-side alias, its single-column key, its identifying columns) rewritten on its own."""
    out = select.copy()
    copies = {id(a): b for a, b in zip(select.walk(), out.walk())}
    applied: list[dict[str, str]] = []
    for node, alias, key, identifying in plans:
        target = copies[id(node)]
        arg = target.this
        if isinstance(arg, exp.Star):
            new = exp.Count(this=exp.Distinct(expressions=[exp.column(key, table=alias)]))
            rule = "count_distinct_rows"
        elif arg is None or isinstance(arg, exp.Distinct):
            return _skip("COUNT() or COUNT(DISTINCT)")
        elif isinstance(arg, exp.Column) and arg.name.casefold() in identifying:
            new = exp.Count(this=exp.Distinct(expressions=[arg.copy()]))
            rule = "count_distinct"
        else:
            row = exp.column(key, table=alias)
            case = exp.Case().when(exp.Not(this=exp.Is(this=arg.copy(), expression=exp.Null())), row)
            new = exp.Count(this=exp.Distinct(expressions=[case]))
            rule = "count_distinct_key"
        applied.append({"rule": rule, "aggregate": node.sql(dialect=dialect)})
        target.replace(new)
    log.info("fanout_fix: rewrote %d COUNT aggregate(s)", len(applied))
    return out, applied


def _distinct_rows(
    select: exp.Select, alias: str, source: exp.Table, key: list[str], flagged: set[int], dialect: str | None
) -> tuple[exp.Expression, list[dict[str, str]]] | None:
    if _null_extended(select, alias):
        return _skip("the one side is null-extended by an outer join")
    clauses: list[exp.Expression] = list(select.expressions)
    for name in ("having", "order"):
        if select.args.get(name) is not None:
            clauses.append(select.args[name])
    if any(c.find(exp.Select) is not None for c in clauses):
        return _skip("a subquery outside FROM and WHERE")
    for agg in select.find_all(exp.AggFunc):
        if not _own(select, agg):
            continue
        cols = list(agg.find_all(exp.Column))
        if not cols or any(c.table != alias for c in cols):
            return _skip("another aggregate reads rows other than the one side")

    group = select.args.get("group")
    groups: list[exp.Expression] = []
    if group is not None:
        if any(group.args.get(k) for k in group.args if k != "expressions"):
            return _skip("a grouping extension such as ROLLUP")
        groups = list(group.expressions)
        if any(isinstance(g, exp.Literal) for g in groups):
            return _skip("GROUP BY position")

    derived = _fresh(select, "one_rows")
    keys = [f"k{i}" for i in range(len(key))]
    labels = [f"g{i}" for i in range(len(groups))]
    inner = exp.Select(
        expressions=[g.copy().as_(n) for g, n in zip(groups, labels)]
        + [exp.column(k, table=alias).as_(n) for k, n in zip(key, keys)],
        distinct=exp.Distinct(),
    )
    for name in ("from_", "joins", "where"):
        if select.args.get(name) is not None:
            inner.set(name, select.args[name].copy())

    by_group = {g: exp.column(n, table=derived) for g, n in zip(groups, labels)}

    def swap(node: exp.Expression) -> exp.Expression:
        hit = by_group.get(node)
        return hit.copy() if hit is not None else node

    out = select.copy()
    flagged_sql = [n.sql(dialect=dialect) for n in select.find_all(exp.AggFunc) if id(n) in flagged]
    for name in ("joins", "where", "group"):
        out.set(name, None)
    on = exp.and_(*[exp.column(k, table=alias).eq(exp.column(n, table=derived)) for k, n in zip(key, keys)])
    back = exp.Join(this=exp.table_(source.name, db=source.db or None, alias=alias), kind="", on=on)
    out.set("from_", exp.From(this=inner.subquery(derived)))
    out.set("joins", [back])
    out.set("expressions", [e.transform(swap) for e in out.expressions])
    for name in ("having", "order"):
        if out.args.get(name) is not None:
            out.set(name, out.args[name].transform(swap))
    if groups:
        out.set("group", exp.Group(expressions=[exp.column(n, table=derived) for n in labels]))

    outputs = {e.alias_or_name.casefold() for e in out.expressions if e.alias_or_name}
    rest: list[exp.Expression] = list(out.expressions)
    rest += [out.args[n] for n in ("having", "order") if out.args.get(n) is not None]
    for clause in rest:
        for col in clause.find_all(exp.Column):
            if col.table in (alias, derived) or (not col.table and col.name.casefold() in outputs):
                continue
            return _skip(f"{col.sql()} is neither grouped nor on the one side")
    log.info("fanout_fix: aggregated %d distinct one-side row aggregate(s)", len(flagged_sql))
    return out, [{"rule": "distinct_one_side_rows", "aggregate": s} for s in flagged_sql]
