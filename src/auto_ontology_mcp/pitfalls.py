"""Mistakes that run without an error and answer wrongly.

Each check is one small function that reads the qualified query and the catalog profile and yields
:class:`Finding`. A mistake that is certain (``= NULL``, a condition that can never hold) is an
error; one that can be intended is a warning. A check speaks only with evidence: what the profile
recorded about a column (NULL share, duplicates, date notation, value range), what the query itself
says, or what the question asks. Without it the check stays silent, because a false alarm costs the
model a turn and teaches it to skip warnings.

``structure.py`` holds the checks ported from NVIDIA Auto Ontology; the ones here are this
project's own. ``benchmarks/sql_pitfalls.py`` measures both.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, Callable, Iterable, Iterator

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope

from .naming import is_arabic_word
from .profiling import is_text_type
from .sqlcheck import PhysicalColumn, _coarse_type, _trace
from .textindex import (
    PASSAGES,
    PASSAGES_FTS,
    SOURCES_FTS,
    TERM_RELATIONS,
    TERMS,
    TERMS_FTS,
    fts_query,
    query_words,
)
from .structure import (
    _conjuncts,
    _group_expressions,
    _in_primary_key,
    _is_single_key,
    _null_extended,
    _null_share,
    _own_aggregates,
    _percent,
    _rejects,
    _from_sources,
    _unparen,
)

logger = logging.getLogger(__name__)

Lookup = Callable[[PhysicalColumn], "dict[str, Any] | None"]
COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)
RANGES = (exp.GT, exp.GTE, exp.LT, exp.LTE)
RANKS = (exp.RowNumber, exp.Rank, exp.DenseRank)
MAX_DEPTH = 8


@dataclass(frozen=True)
class Finding:
    kind: str
    message: str
    certain: bool = False


@dataclass
class Query:
    """The qualified query and what is known about the columns it reads."""

    tree: exp.Expression
    dialect: str | None
    lookup: Lookup
    question: str = ""
    probe: Callable[[exp.Expression], list[list[Any]]] | None = None
    hint: Callable[[str, str], str | None] | None = None
    scopes: list[Scope] = field(default_factory=list)
    # The knowledge store's FactHistory of a table (retired row counts and history columns), or None.
    history: Callable[[str], Any] | None = None
    # The query as written, before qualification: suggested SQL is rendered from it.
    raw: exp.Expression | None = None

    def sql(self, node: exp.Expression) -> str:
        return node.sql(dialect=self.dialect)

    @cached_property
    def selects(self) -> list[tuple[Scope, exp.Select]]:
        return [(s, s.expression) for s in self.scopes if isinstance(s.expression, exp.Select)]

    @cached_property
    def scope_of(self) -> dict[int, Scope]:
        return {id(s.expression): s for s in self.scopes}

    def meta(self, scope: Scope, node: exp.Expression | None) -> dict[str, Any] | None:
        """The catalog row of the stored column *node* comes from, through CTEs and subqueries."""
        if not isinstance(node, exp.Column):
            return None
        phys = _trace(scope, node)
        return self.lookup(phys) if phys else None

    def own_scope(self, node: exp.Expression) -> Scope | None:
        return self.scope_of.get(id(node.find_ancestor(exp.Select)))


def check(query: Query) -> tuple[list[str], list[str]]:
    """Run every check. Returns ``(errors, warnings)``."""
    try:
        query.scopes = list(traverse_scope(query.tree))
    except Exception:  # noqa: BLE001 - an unusual query is left to the database
        return [], []
    findings: list[Finding] = []
    for run in CHECKS:
        try:
            findings += run(query)
        except Exception as exc:  # noqa: BLE001 - one check must not take the validation down
            logger.warning("sql pitfalls: check %s failed: %s", run.__name__, type(exc).__name__)
    findings = list(dict.fromkeys(findings))
    if findings:
        logger.info("sql pitfalls found: %s", ", ".join(sorted({f.kind for f in findings})))
    return [f.message for f in findings if f.certain], [f.message for f in findings if not f.certain]


# ------------------------------------------------------------------ shared helpers
def _own(select: exp.Select, *types: type[exp.Expression]) -> Iterator[Any]:
    """Nodes of *select* itself, not those of a subquery inside it."""
    for node in select.find_all(*types):
        if node.find_ancestor(exp.Select) is select:
            yield node


def _literal(node: exp.Expression | None) -> Any:
    """The number or string *node* spells out, else None."""
    node = _unparen(node) if node is not None else None
    sign = 1
    if isinstance(node, exp.Neg):
        sign, node = -1, node.this
    if not isinstance(node, exp.Literal):
        return None
    if node.is_string:
        return str(node.this) if sign == 1 else None
    try:
        return sign * float(node.this)
    except ValueError:
        return None


def _origin(scope: Scope, node: exp.Expression, depth: int = 0) -> tuple[Scope, exp.Expression] | None:
    """Follow a column through CTEs and subqueries to the stored column or expression behind it."""
    node = _unparen(node)
    if not isinstance(node, exp.Column):
        return scope, node
    if depth > MAX_DEPTH:
        return None
    if not node.table:  # ORDER BY names an output of its own SELECT
        outputs = scope.expression.expressions if isinstance(scope.expression, exp.Select) else []
        hit = next((p for p in outputs if isinstance(p, exp.Alias) and p.alias == node.name), None)
        return _origin(scope, hit.this, depth + 1) if hit is not None else None
    source = scope.sources.get(node.table)
    if isinstance(source, exp.Table):
        return scope, node
    if not isinstance(source, Scope) or not isinstance(source.expression, exp.Select):
        return None
    hit = next((p for p in source.expression.expressions if p.alias_or_name == node.name), None)
    return _origin(source, hit.unalias(), depth + 1) if hit is not None else None


def _name(col: dict[str, Any]) -> str:
    return f"{col['table_name']}.{col['name']}"


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _is_number_column(col: dict[str, Any] | None) -> bool:
    return bool(col) and _coarse_type(col.get("data_type")) in ("BIGINT", "DOUBLE")


def _predicates(select: exp.Select) -> Iterator[exp.Expression]:
    """Top-level AND-parts of WHERE and of every JOIN ... ON."""
    where = select.args.get("where")
    if where is not None:
        yield from _conjuncts(where.this)
    for join in select.args.get("joins") or []:
        if join.args.get("on") is not None:
            yield from _conjuncts(join.args["on"])


# ------------------------------------------------------------------ comparisons with NULL
def null_comparison(q: Query) -> Iterator[Finding]:
    """``x = NULL`` is never true, and neither is ``x <> NULL``."""
    for node in q.tree.find_all(*COMPARISONS):
        sides = [_unparen(node.left), _unparen(node.right)]
        if not any(isinstance(s, exp.Null) for s in sides):
            continue
        other = next((s for s in sides if not isinstance(s, exp.Null)), sides[0])
        fix = f"{q.sql(other)} IS NOT NULL" if isinstance(node, exp.NEQ) else f"{q.sql(other)} IS NULL"
        yield Finding(
            "null_comparison",
            f"{q.sql(node)} is never true: a comparison with NULL is unknown, so no row passes it. Write {fix}.",
            certain=True,
        )


# ------------------------------------------------------------------ conditions that cannot vary
@dataclass(frozen=True)
class _Atom:
    """One comparison of an expression with constants: ``op`` is in, not_in, low, high, null or not_null."""

    op: str
    values: tuple[Any, ...] = ()
    inclusive: bool = True


_ISO_DATE = re.compile(r"\d{4}-\d{2}(-\d{2})?([ T]\d{2}:\d{2}(:\d{2})?)?")
_NEGATED = {"in": "not_in", "not_in": "in", "null": "not_null", "not_null": "null", "low": "high", "high": "low"}
_VOLATILE = (exp.Rand, exp.Anonymous, exp.Subquery, exp.Select, exp.Window)


def _atoms(node: exp.Expression) -> tuple[exp.Expression, list[_Atom]] | None:
    """The expression a predicate tests and what it requires of it; None for anything else."""
    node = _unparen(node)
    negate = False
    while isinstance(node, exp.Not):
        node, negate = _unparen(node.this), not negate
    subject: exp.Expression
    if isinstance(node, exp.Is) and isinstance(node.expression, exp.Null):
        subject, atoms = node.this, [_Atom("null")]
    elif isinstance(node, exp.Between) and not node.args.get("symmetric"):
        low, high = _literal(node.args.get("low")), _literal(node.args.get("high"))
        if low is None or high is None or negate:
            return None
        subject, atoms = node.this, [_Atom("low", (low,)), _Atom("high", (high,))]
    elif isinstance(node, exp.In) and node.expressions and not node.args.get("query"):
        values = tuple(_literal(v) for v in node.expressions)
        if any(v is None for v in values):
            return None
        subject, atoms = node.this, [_Atom("in", values)]
    elif isinstance(node, COMPARISONS):
        left, right, flipped = node.left, node.right, False
        if _literal(left) is not None:
            left, right, flipped = right, left, True
        value = _literal(right)
        if value is None:
            return None
        subject = left
        if isinstance(node, exp.EQ):
            atoms = [_Atom("in", (value,))]
        elif isinstance(node, exp.NEQ):
            atoms = [_Atom("not_in", (value,))]
        else:
            lower = isinstance(node, (exp.GT, exp.GTE)) is not flipped
            atoms = [_Atom("low" if lower else "high", (value,), isinstance(node, (exp.GTE, exp.LTE)))]
    else:
        return None
    subject = _unparen(subject)
    if subject.find(exp.Column, exp.AggFunc) is None or (subject.find(*_VOLATILE) is not None):
        return None
    if negate:
        atoms = [_negation(a) for a in atoms]
    return subject, atoms


def _negation(atom: _Atom) -> _Atom:
    bound = atom.op in ("low", "high")
    return _Atom(_NEGATED[atom.op], atom.values, not atom.inclusive if bound else True)


def _above(value: Any, bound: _Atom) -> bool:
    limit = bound.values[0]
    if bound.op == "low":
        return value > limit or (bound.inclusive and value == limit)
    return value < limit or (bound.inclusive and value == limit)


def _impossible(atoms: list[_Atom]) -> bool:
    """Whether no value meets every atom. Says no whenever the answer depends on types or collation."""
    if any(a.op == "null" for a in atoms):
        return any(a.op != "null" for a in atoms)
    values = [v for a in atoms for v in a.values]
    text = all(isinstance(v, str) for v in values)
    if not text and any(isinstance(v, str) for v in values):
        return False
    allowed: set[Any] | None = None
    for a in atoms:
        if a.op == "in":
            # Case and trailing spaces may not tell values apart in this collation.
            here = {v.casefold().rstrip() if text else v for v in a.values}
            allowed = here if allowed is None else allowed & here
    if allowed is not None and not allowed:
        return True
    exact = {v for a in atoms if a.op == "in" for v in a.values}
    refused = {v for a in atoms if a.op == "not_in" for v in a.values}
    if exact and exact <= refused:
        return True
    bounds = [a for a in atoms if a.op in ("low", "high")]
    if text and not all(_ISO_DATE.fullmatch(v) for a in bounds for v in a.values):
        return False
    for low in (b for b in bounds if b.op == "low"):
        for high in (b for b in bounds if b.op == "high"):
            a, b = low.values[0], high.values[0]
            if a > b or (a == b and not (low.inclusive and high.inclusive)):
                return True
    if exact and bounds and (not text or all(_ISO_DATE.fullmatch(v) for v in exact)):
        return not any(all(_above(v, b) for b in bounds) for v in exact)
    return False


def _flat(node: exp.Expression, kind: type[exp.Connector]) -> list[exp.Expression]:
    node = _unparen(node)
    return _flat(node.left, kind) + _flat(node.right, kind) if isinstance(node, kind) else [node]


def _chains(tree: exp.Expression, kind: type[exp.Connector]) -> Iterator[list[exp.Expression]]:
    """The terms of every outermost AND (or OR) chain."""
    for node in tree.find_all(kind):
        parent = node.parent
        while isinstance(parent, exp.Paren):
            parent = parent.parent
        if not isinstance(parent, kind):
            yield _flat(node, kind)


def _by_subject(q: Query, terms: list[exp.Expression]) -> Iterator[tuple[exp.Expression, list[exp.Expression], list[list[_Atom]]]]:
    grouped: dict[str, tuple[exp.Expression, list[exp.Expression], list[list[_Atom]]]] = {}
    for term in terms:
        parsed = _atoms(term)
        if parsed is not None:
            entry = grouped.setdefault(q.sql(parsed[0]), (parsed[0], [], []))
            entry[1].append(term)
            entry[2].append(parsed[1])
    yield from grouped.values()


def _outcome(node: exp.Expression) -> str:
    """What a condition that is never true does to the rows, when it stands on its own in a WHERE."""
    if node.find_ancestor(exp.Not) is not None:
        return ", so its negation lets every row through"
    return ", so no row passes it"


def contradiction(q: Query) -> Iterator[Finding]:
    """AND-ed conditions on one expression that no value can meet together."""
    for node in q.tree.find_all(exp.Between):
        parsed = _atoms(node)
        if parsed is not None and _impossible(parsed[1]):
            low, high = q.sql(node.args["low"]), q.sql(node.args["high"])
            yield Finding(
                "contradiction",
                f"{q.sql(node)} is never true: BETWEEN takes the lower bound first. "
                f"Write {q.sql(node.this)} BETWEEN {high} AND {low}.",
                certain=True,
            )
    for terms in _chains(q.tree, exp.And):
        for subject, members, atoms in _by_subject(q, terms):
            if len(members) < 2 or not _impossible([a for group in atoms for a in group]):
                continue
            if any(_impossible(group) for group in atoms):
                continue  # a reversed BETWEEN, reported above
            name = q.sql(subject)
            equal = [v for group in atoms for a in group if a.op == "in" for v in a.values]
            literals = [q.sql(m.right) for m in members if isinstance(m, exp.EQ)]
            if len(equal) == len(members) == len(literals):
                fix = f"{name} IN ({', '.join(literals)})"
            else:
                fix = f"({' OR '.join(q.sql(m) for m in members)})"
            yield Finding(
                "contradiction",
                f"{' AND '.join(q.sql(m) for m in members)} is never true: no single value of {name} meets every "
                f"part{_outcome(members[0])}. If either may hold, write {fix}; otherwise drop the wrong part.",
                certain=True,
            )


def tautology(q: Query) -> Iterator[Finding]:
    """OR-ed conditions on one expression that every value meets: the filter filters nothing."""
    for terms in _chains(q.tree, exp.Or):
        for subject, members, atoms in _by_subject(q, terms):
            if len(members) < 2 or any(len(group) != 1 for group in atoms):
                continue
            if not _impossible([_negation(a) for group in atoms for a in group]):
                continue
            yield Finding(
                "tautology",
                f"{' OR '.join(q.sql(m) for m in members)} is true for every value of {q.sql(subject)}, so it filters "
                f"nothing. To require all parts, write {' AND '.join(q.sql(m) for m in members)}.",
                certain=True,
            )


def or_precedence(q: Query) -> Iterator[Finding]:
    """``a AND x = 1 OR x = 2``: AND binds first, so *a* does not apply to the second value.

    Only when the lone branch tests the same column as the last (or first) part of the AND, which is
    how a list of alternatives is written. Parentheses, or an AND on both sides, say it is meant.
    """
    for node in q.tree.find_all(exp.Or):
        for both, alone in ((node.left, node.right), (node.right, node.left)):
            if not isinstance(both, exp.And) or isinstance(alone, (exp.And, exp.Paren)):
                continue
            parts = _flat_unwrapped(both)
            nearest = parts[-1] if both is node.left else parts[0]
            lone = _atoms(alone.left if isinstance(alone, exp.Or) else alone)
            near = _atoms(nearest)
            if lone is None or near is None or q.sql(lone[0]) != q.sql(near[0]):
                continue
            if any(a.op not in ("in",) for a in [*lone[1], *near[1]]):
                continue
            rest = [p for p in parts if p is not nearest]
            if not rest:
                continue
            kept = " AND ".join(q.sql(p) for p in rest)
            pair = (nearest, alone) if both is node.left else (alone, nearest)
            choice = " OR ".join(q.sql(p) for p in pair)
            yield Finding(
                "or_precedence",
                f"AND binds tighter than OR, so in {q.sql(node)} the condition {kept} does not apply to "
                f"{q.sql(alone)}. If it should apply to both, write {kept} AND ({choice}); if not, put the AND part "
                f"in parentheses to say so.",
            )


def _flat_unwrapped(node: exp.Expression) -> list[exp.Expression]:
    if isinstance(node, exp.And):
        return _flat_unwrapped(node.left) + _flat_unwrapped(node.right)
    return [node]


# ------------------------------------------------------------------ dates and numbers as text
_DATE_LIKE = re.compile(r"\s*(?:\d{4}[-/.]\d{1,2}(?:[-/.]\d{1,2})?|\d{1,2}[-/.]\d{1,2}[-/.]\d{4}|\d{8})(?:[ T]\d{1,2}:.*)?\s*")
_LABEL_TOKENS = (("YYYY", r"\d{4}"), ("MM", r"\d{2}"), ("DD", r"\d{2}"), ("HH", r"\d{2}"), ("SS", r"\d{2}"))
_STRFTIME = {
    "Y": r"\d{4}", "m": r"\d{2}", "d": r"\d{2}", "H": r"\d{2}", "M": r"\d{2}", "S": r"\d{2}", "j": r"\d{3}",
    "y": r"\d{2}", "w": r"\d", "F": r"\d{4}-\d{2}-\d{2}", "%": "%",
}


def _prefixes(pieces: list[str]) -> re.Pattern[str]:
    """A pattern for the whole notation or any leading part of it ('2024', '2024-06')."""
    pattern = ""
    for piece in reversed(pieces):
        pattern = f"{piece}(?:{pattern})?" if pattern else piece
    return re.compile(pattern)


def _label_pieces(label: str) -> list[str]:
    text = re.sub(r"\.f$", "", label)
    pieces, current = [], ""
    while text:
        token = next(((t, p) for t, p in _LABEL_TOKENS if text.startswith(t)), None)
        if token is None:
            current += re.escape(text[0])
            text = text[1:]
            continue
        pieces.append(current + token[1])
        current, text = "", text[len(token[0]):]
    if label.endswith(".f"):
        pieces.append(r"\.\d+")
    return pieces


def _strftime_pieces(fmt: str) -> list[str] | None:
    """The pieces a strftime format prints, or None when it holds anything but fixed-width numbers."""
    pieces, current, i = [], "", 0
    while i < len(fmt):
        if fmt[i] != "%":
            current += re.escape(fmt[i])
            i += 1
            continue
        piece = _STRFTIME.get(fmt[i + 1 : i + 2])
        if piece is None:
            return None
        pieces.append(current + piece)
        current, i = "", i + 2
    if current and pieces:
        pieces[-1] += current
    return pieces or None


def _stored_as_text(q: Query, col: dict[str, Any]) -> bool:
    """SQLite has no date type: a DATE column holds the text that was written."""
    return q.dialect == "sqlite" or is_text_type(col.get("data_type"))


def _year_last(notation: str) -> bool:
    return not notation.startswith("YYYY") and "YYYY" in notation


def _compared(node: exp.Expression) -> Iterator[tuple[exp.Expression, list[str]]]:
    """``(expression, string literals)`` of a comparison, either way round."""
    if isinstance(node, exp.Between):
        sides = [(node.this, [node.args.get("low"), node.args.get("high")])]
    elif isinstance(node, exp.In):
        sides = [(node.this, list(node.expressions))]
    else:
        sides = [(node.left, [node.right]), (node.right, [node.left])]
    for subject, others in sides:
        texts = [v for v in map(_literal, others) if isinstance(v, str)]
        if texts and len(texts) == len(others):
            yield _unparen(subject), texts


def date_format(q: Query) -> Iterator[Finding]:
    """A date literal written unlike the text it is compared with: text order is then not date order.

    Equality with a stored column is left to the literal check, which looks the value up.
    """
    ranges = (*RANGES, exp.Between)
    for node in q.tree.find_all(*ranges, exp.EQ, exp.NEQ, exp.In):
        scope = q.own_scope(node)
        if scope is None:
            continue
        for subject, texts in _compared(node):
            if isinstance(subject, exp.TimeToStr):
                fmt = subject.args.get("format")
                pieces = _strftime_pieces(str(fmt.this)) if isinstance(fmt, exp.Literal) else None
                if pieces is None:
                    continue
                pattern = _prefixes(pieces) if isinstance(node, ranges) else re.compile("".join(pieces))
                bad = [t for t in texts if t[:1].isdigit() and not pattern.fullmatch(t)]
                if bad:
                    yield Finding(
                        "date_format",
                        f"{q.sql(subject)} prints text in the form '{fmt.this}' with zero-padded numbers, so it does not "
                        f"compare with '{bad[0]}'. Write the literal the same way, for example '{_padded(bad[0])}'.",
                    )
                continue
            if not isinstance(node, ranges):
                continue
            col = q.meta(scope, subject)
            notation = (col or {}).get("format")
            if not notation or not _stored_as_text(q, col):
                continue
            if _year_last(notation):
                yield _text_order(q, col, notation, q.sql(node), q.sql(subject))
                continue
            pattern = _prefixes(_label_pieces(notation))
            bad = [t for t in texts if _DATE_LIKE.fullmatch(t) and not pattern.fullmatch(t)
                   # A date with a time still sorts right among plain ISO dates.
                   and not (notation.startswith("YYYY-") and _ISO_DATE.fullmatch(t))]
            if bad:
                yield Finding(
                    "date_format",
                    f"{q.sql(node)} compares text: {_name(col)} stores dates as {notation}, but '{bad[0]}' is written "
                    f"differently, so the rows are picked by character order and not by date. "
                    f"Write the literal as {notation}, zero-padded.",
                )


def _text_order(q: Query, col: dict[str, Any], notation: str, where: str, column: str) -> Finding:
    cut = notation.index("YYYY") + 1
    month, day = notation.index("MM") + 1, notation.index("DD") + 1
    return Finding(
        "date_format",
        f"{where} orders {_name(col)} as text, but it stores dates as {notation}: the year comes last, so text order "
        f"is not date order. Rebuild a sortable date first, for example substr({column}, {cut}, 4) || '-' || "
        f"substr({column}, {month}, 2) || '-' || substr({column}, {day}, 2), and compare it with 'YYYY-MM-DD'.",
    )


def _padded(text: str) -> str:
    return re.sub(r"(?<!\d)\d(?!\d)", lambda m: "0" + m.group(0), text)


def _ordering(q: Query) -> Iterator[tuple[Scope, exp.Expression, exp.Expression]]:
    """``(scope, clause, expression)`` wherever the order of an expression's values decides the result."""
    for node in q.tree.find_all(exp.Ordered, exp.Max, exp.Min):
        scope = q.own_scope(node)
        if scope is None and isinstance(node.find_ancestor(exp.SetOperation), exp.SetOperation):
            continue
        if scope is not None:
            yield scope, node, node.this


def unsorted_dates(q: Query) -> Iterator[Finding]:
    """ORDER BY, MIN or MAX over dates stored with the year last."""
    for scope, node, value in _ordering(q):
        found = _origin(scope, value)
        col = q.meta(*found) if found else None
        if col and _year_last(col.get("format") or "") and _stored_as_text(q, col):
            where = f"ORDER BY {q.sql(value)}" if isinstance(node, exp.Ordered) else q.sql(node)
            yield _text_order(q, col, col["format"], where, q.sql(value))


def number_as_text(q: Query) -> Iterator[Finding]:
    """ORDER BY, MIN, MAX or a range over a number cast to text: '9' sorts after '10'."""
    places = list(_ordering(q))
    for node in q.tree.find_all(*RANGES):
        scope = q.own_scope(node)
        if scope is not None and any(isinstance(_literal(s), str) for s in (node.left, node.right)):
            places += [(scope, node, s) for s in (node.left, node.right) if _literal(s) is None]
    for scope, node, value in places:
        found = _origin(scope, value)
        if found is None or not isinstance(found[1], exp.Cast) or _coarse_type(found[1].to.sql()) != "TEXT":
            continue
        inner = _unparen(found[1].this)
        stored = _origin(found[0], inner)  # ORDER BY CAST(seats AS TEXT) may name an output column
        col = q.meta(*stored) if stored else None
        if col is not None:
            if not _is_number_column(col) or _same_width(col):
                continue
        elif not isinstance(inner, (exp.Sum, exp.Count, exp.Avg)):
            continue
        where = f"ORDER BY {q.sql(value)}" if isinstance(node, exp.Ordered) else q.sql(node)
        yield Finding(
            "number_as_text",
            f"{where} compares numbers as text, where '9' comes after '10'. Use the number itself: "
            f"{q.sql(inner)} instead of {q.sql(found[1])}.",
        )


def _same_width(col: dict[str, Any]) -> bool:
    """Whole numbers with equally many digits (years, 6-digit codes) sort the same either way."""
    low, high = str(col.get("min_value") or ""), str(col.get("max_value") or "")
    return low.isdigit() and high.isdigit() and len(low) == len(high)


# ------------------------------------------------------------------ fractions and percents
_PERCENT_NAME = re.compile(r"pct|percent|rate|ratio|discount|share", re.IGNORECASE)


def _factors(node: exp.Expression) -> list[exp.Expression]:
    node = _unparen(node)
    if isinstance(node, (exp.Sum, exp.Avg, exp.Max, exp.Min, exp.Coalesce, exp.Cast)):
        return _factors(node.this)
    return _factors(node.left) + _factors(node.right) if isinstance(node, exp.Mul) else [node]


def percent_scale(q: Query) -> Iterator[Finding]:
    """A 0-1 fraction divided by 100 again, or a percent subtracted from 1 as if it were a fraction."""
    for scope, select in q.selects:
        for node in _own(select, exp.Div, exp.Sub):
            if isinstance(node, exp.Div):
                if _literal(node.right) != 100:
                    continue
                parts = _factors(node.left)
                if any(_literal(p) == 100 for p in parts):
                    continue
                for part in parts:
                    col = q.meta(scope, part)
                    low, high = _number((col or {}).get("min_value")), _number((col or {}).get("max_value"))
                    if low is None or high is None or not (0 <= low and 0 < high <= 1):
                        continue
                    if _coarse_type(col.get("data_type")) != "DOUBLE" or (high == 1 and not _PERCENT_NAME.search(col["name"])):
                        continue
                    yield Finding(
                        "percent_scale",
                        f"{q.sql(node)} divides by 100, but {_name(col)} already holds fractions from {low:g} to {high:g}. "
                        f"Use {q.sql(part)} without / 100.",
                    )
            elif _literal(node.left) == 1:
                col = q.meta(scope, _unparen(node.right))
                high = _number((col or {}).get("max_value"))
                if high is not None and 1.5 < high <= 100 and _PERCENT_NAME.search(col["name"]):
                    yield Finding(
                        "percent_scale",
                        f"{q.sql(node)} treats {_name(col)} as a fraction, but it holds percents up to {high:g}. "
                        f"Write 1 - {q.sql(node.right)} / 100.0.",
                    )


# ------------------------------------------------------------------ rows that repeat
def _pins(q: Query, scope: Scope, name: str) -> list[exp.Column]:
    """Columns of source *name* this SELECT fixes to one literal."""
    if not isinstance(scope.expression, exp.Select):
        return []
    out = []
    for term in _predicates(scope.expression):
        if isinstance(term, exp.EQ):
            for side, other in ((term.left, term.right), (term.right, term.left)):
                if isinstance(side, exp.Column) and side.table == name and _literal(other) is not None:
                    out.append(side)
    return out


def _unique_on(q: Query, scope: Scope, name: str, columns: set[str], depth: int = 0) -> bool | None:
    """Whether source *name* holds at most one row per value of *columns*.

    True and False both need evidence: a key, a GROUP BY or DISTINCT for one, duplicates the profile
    saw for the other. None when neither is known.
    """
    source = scope.sources.get(name)
    if not columns or depth > MAX_DEPTH:
        return None
    pins = _pins(q, scope, name)
    if any((o := _origin(scope, p)) is not None and o[1].find(*RANKS) is not None for p in pins):
        return True  # rn = 1
    if isinstance(source, exp.Table):
        metas = [q.lookup(PhysicalColumn(source.db or "", source.name, c)) for c in sorted(columns)]
        if any(m is None for m in metas):
            return None
        if any(m.get("is_unique") or _is_single_key(m) for m in metas):
            return True
        fixed = [m for p in pins if (m := q.meta(scope, p)) is not None]
        if any(m.get("is_unique") for m in fixed):
            return True
        known = {m["name"].casefold() for m in [*metas, *fixed]}
        key = _key_columns(metas[0])
        if key and key <= known:
            return True
        return False if len(metas) == 1 and metas[0].get("is_unique") is not None else None
    if not isinstance(source, Scope) or not isinstance(source.expression, exp.Select):
        return None
    select = source.expression
    if _literal((select.args.get("limit") or exp.Limit()).expression) == 1:
        return True
    groups = _group_expressions(select)
    outputs = {p.alias_or_name: p.unalias() for p in select.expressions}
    if groups:
        chosen = {q.sql(outputs[c]) for c in columns if c in outputs}
        return True if {q.sql(g) for g in groups} <= chosen else None
    if _own_aggregates(select) and not any(a.find_ancestor(exp.Window) for a in _own_aggregates(select)):
        return True
    if select.args.get("distinct") is not None:
        return True if set(outputs) <= columns else None
    inner: dict[str, set[str]] = {}
    for c in columns:
        node = outputs.get(c)
        if not isinstance(node, exp.Column) or not node.table:
            return None
        inner.setdefault(node.table, set()).add(node.name)
    if len(inner) != 1:
        return None
    verdict = _unique_on(q, source, *next(iter(inner.items())), depth + 1)
    if verdict and len(source.selected_sources) > 1:
        return None  # a join inside may repeat what is unique in its table
    return verdict


def _key_columns(col: dict[str, Any]) -> set[str]:
    pk = col.get("table_pk")
    if isinstance(pk, str):
        try:
            pk = json.loads(pk)
        except ValueError:
            return set()
    return {str(k).casefold() for k in pk} if isinstance(pk, list) else set()


def _links(scope: Scope) -> dict[str, dict[str, set[str]]]:
    """``links[a][b]``: the columns of *b* that an equality ties to *a* in this SELECT."""
    out: dict[str, dict[str, set[str]]] = {}
    for term in _predicates(scope.expression):
        if isinstance(term, exp.EQ) and isinstance(term.left, exp.Column) and isinstance(term.right, exp.Column):
            a, b = term.left, term.right
            if a.table != b.table and {a.table, b.table} <= set(scope.sources):
                out.setdefault(a.table, {}).setdefault(b.table, set()).add(b.name)
                out.setdefault(b.table, {}).setdefault(a.table, set()).add(a.name)
    return out


def _repeated_by(q: Query, scope: Scope, name: str) -> str | None:
    """The source whose join repeats rows of source *name* in this SELECT."""
    links = _links(scope)
    seen, queue = {name}, [name]
    while queue:
        here = queue.pop(0)
        for other, columns in links.get(here, {}).items():
            if other in seen:
                continue
            seen.add(other)
            unique = _unique_on(q, scope, other, columns)
            if unique is False:
                return other
            if unique:
                queue.append(other)
    return None


def _source_name(scope: Scope, name: str) -> str:
    source = scope.sources.get(name)
    return source.name if isinstance(source, exp.Table) else name


def _value_columns(agg: exp.Expression) -> list[exp.Column]:
    """Columns whose values are aggregated; those that only decide a CASE branch do not count."""
    conditions = {id(c) for branch in agg.find_all(exp.If) for c in branch.this.find_all(exp.Column)}
    columns = [c for c in agg.find_all(exp.Column) if id(c) not in conditions]
    return columns or list(agg.find_all(exp.Column))


def nested_fan_out(q: Query) -> Iterator[Finding]:
    """An aggregate over rows that a join repeated inside a CTE or subquery, or a join with one.

    The plain case, stored tables joined and aggregated in one SELECT, is ``Validator._check_fanout``.
    """
    for scope, select in q.selects:
        groups = [g for g in _group_expressions(select) if isinstance(g, exp.Column)]
        for agg in _own(select, exp.Sum, exp.Avg, exp.Count):
            if isinstance(agg.this, (exp.Distinct, exp.Star)) or agg.find_ancestor(exp.Window):
                continue
            columns = _value_columns(agg)
            # One value computed from several sources (seats * fee) is a value per joined row.
            if not columns or len({c.table for c in columns}) != 1:
                continue
            at, column, depth = scope, columns[0], 0
            by: list[exp.Expression] = list(groups)
            while depth <= MAX_DEPTH and isinstance(column, exp.Column):
                source = at.sources.get(column.table)
                repeater = _repeated_by(q, at, column.table)
                plain = depth == 0 and isinstance(source, exp.Table) and isinstance(at.sources.get(repeater or ""), exp.Table)
                if repeater and not plain and not any(isinstance(g, exp.Column) and g.table == repeater for g in by):
                    many = _source_name(at, repeater)
                    one = _source_name(at, column.table)
                    inside = "" if at is scope else " inside the CTE or subquery it reads"
                    yield Finding(
                        "fan_out",
                        f"Fan-out: {q.sql(agg)} aggregates rows of {one}, but{inside} {one} is joined to {many}, which "
                        f"has several rows per {one} row, so each value is counted once per match. Aggregate {many} "
                        f"to one row per key before the join, or keep {one} alone and test the match with "
                        f"WHERE EXISTS (SELECT 1 FROM {many} ...).",
                    )
                    break
                if not isinstance(source, Scope) or not isinstance(source.expression, exp.Select):
                    break
                inner = source.expression
                if inner.args.get("group") is not None or inner.args.get("distinct") is not None:
                    break
                outputs = {p.alias_or_name: p.unalias() for p in inner.expressions}
                by = [outputs[g.name] for g in by if isinstance(g, exp.Column) and g.table == column.table and g.name in outputs]
                at, column, depth = source, outputs.get(column.name), depth + 1


def outer_join_count_star(q: Query) -> Iterator[Finding]:
    """COUNT(*) per row of the kept side: an unmatched row still counts as one."""
    for scope, select in q.selects:
        groups = _group_expressions(select)
        stars = [a for a in _own(select, exp.Count) if isinstance(a.this, (exp.Star, exp.Literal))]
        if not groups or not stars:
            continue
        where = select.args.get("where")
        sources = dict(scope.sources)
        links = _links(scope)
        for _kind, nulls in _null_extended(select, _from_sources(select)):
            if len(nulls) != 1:
                continue
            side = next(iter(nulls))
            if any(c.table == side for g in groups for c in g.find_all(exp.Column)):
                continue
            if where is not None and any(
                _rejects(t, side, select, sources, q.lookup) or any(c.table == side for c in t.find_all(exp.Column))
                for t in _conjuncts(where.this)
            ):
                continue  # an anti-join, or a filter the outer-join check reports
            keys = {c for other, linked in links.items() if other != side for c in linked.get(side, ())}
            if _unique_on(q, scope, side, keys) is not False:
                continue  # a lookup: one row per kept row, so COUNT(*) counts the kept rows
            column = sorted(keys)[0]
            source = scope.sources.get(side)
            if isinstance(source, exp.Table):
                meta = q.lookup(PhysicalColumn(source.db or "", source.name, column)) or {}
                pk = _key_columns(meta)
                column = next(iter(pk)) if len(pk) == 1 else column
            yield Finding(
                "outer_join_count_star",
                f"{q.sql(stars[0])} counts the joined row, and a row with no match in {_source_name(scope, side)} is "
                f"still one row, so it comes out as 1 and not 0. Write COUNT({side}.{column}).",
            )


def union_dedup(q: Query) -> Iterator[Finding]:
    """SUM or AVG over a UNION: equal rows of the parts are merged before they are added up."""
    for scope, select in q.selects:
        for name, (_node, source) in scope.selected_sources.items():
            if not isinstance(source, Scope) or not isinstance(source.expression, exp.Union):
                continue
            union = source.expression
            if not union.args.get("distinct"):
                continue
            aggs = [a for a in _own(select, exp.Sum, exp.Avg) if not isinstance(a.this, exp.Distinct)
                    and any(c.table == name for c in a.find_all(exp.Column))]
            if not aggs or _rows_told_apart(q, source):
                continue
            yield Finding(
                "union_dedup",
                f"UNION removes duplicate rows, so equal values are merged before {q.sql(aggs[0])} adds them up. "
                f"Use UNION ALL to keep every row.",
            )


def _union_parts(union: Scope) -> list[Scope]:
    """The SELECTs a chain of UNIONs combines."""
    out: list[Scope] = []
    for part in union.set_operation_scopes or []:
        out += _union_parts(part) if isinstance(part.expression, exp.SetOperation) else [part]
    return [p for p in out if isinstance(p.expression, exp.Select)]


def _rows_told_apart(q: Query, union: Scope) -> bool:
    """Whether a key in every part makes UNION drop only the same row selected twice."""
    parts = _union_parts(union)
    if not parts:
        return True  # not judged
    labels = [tuple(_literal(p.unalias()) for p in s.expression.expressions) for s in parts]
    labelled = any(all(row[i] is not None for row in labels) and len({row[i] for row in labels}) == len(labels)
                   for i in range(min(map(len, labels), default=0)))
    for s in parts:
        groups = _group_expressions(s.expression)
        outputs = [p.unalias() for p in s.expression.expressions]
        keyed = any((m := q.meta(s, o)) is not None and (m.get("is_unique") or _is_single_key(m)) for o in outputs)
        grouped = bool(groups) and {q.sql(g) for g in groups} <= {q.sql(o) for o in outputs}
        if not (keyed or (grouped and labelled)):
            return False
    return True


def distinct_measure(q: Query) -> Iterator[Finding]:
    """SUM(DISTINCT x) and AVG(DISTINCT x) drop equal values that belong to different rows."""
    if re.search(r"\b(?:distinct|unique|different)\b|고유|중복|서로\s*다른", q.question, re.IGNORECASE):
        return
    for scope, select in q.selects:
        for agg in _own(select, exp.Sum, exp.Avg):
            if not isinstance(agg.this, exp.Distinct):
                continue
            metas = [q.meta(scope, c) for c in agg.find_all(exp.Column)]
            if not metas or any(m is None or m.get("is_unique") is None or m["is_unique"] for m in metas):
                continue
            inner = ", ".join(q.sql(e) for e in agg.this.expressions)
            yield Finding(
                "distinct_measure",
                f"{q.sql(agg)} counts each distinct value once, but {_name(metas[0])} repeats across rows, so equal "
                f"amounts of different rows are dropped. Write {type(agg).__name__.upper()}({inner}); if a join "
                f"repeats rows, aggregate before joining instead.",
            )


# ------------------------------------------------------------------ grouping and ranking
_NAME_LIKE = re.compile(r"(?:^|_)(?:name|title|label)$|(?<=[a-z])Name$|이름|성명", re.IGNORECASE)
_PROFILED_ROWS = 1000


def group_by_label(q: Query) -> Iterator[Finding]:
    """GROUP BY a name that several rows share merges different people, products or places."""
    for scope, select in q.selects:
        groups = _group_expressions(select)
        if not _own_aggregates(select) or len(scope.selected_sources) < 2:
            continue
        metas = [m for g in groups if (m := q.meta(scope, g)) is not None]
        for node in groups:
            col = q.meta(scope, node)
            if col is None or not isinstance(node, exp.Column) or not _NAME_LIKE.search(col["name"]) or col.get("is_unique") is None:
                continue
            rows = min(col.get("table_rows") or 0, _PROFILED_ROWS)
            # A name mostly tells rows apart; a category (job title, plan name) repeats by design.
            if col["is_unique"] or not rows or (col.get("distinct_in_sample") or 0) < rows / 2:
                continue
            key = _key_columns(col)
            if len(key) != 1:
                continue
            same = {_linked_key(q, scope, g, col) for g in groups if isinstance(g, exp.Column)}
            if True in same or any(m["table_id"] == col["table_id"] and (m.get("is_unique") or _in_primary_key(m)) for m in metas):
                continue
            pk = next(iter(key))
            yield Finding(
                "group_by_label",
                f"GROUP BY {q.sql(node)} merges different {col['table_name']} rows that share a name: {_name(col)} is "
                f"not unique. Group by the key as well: GROUP BY {node.table}.{pk}, {q.sql(node)}.",
            )


def _linked_key(q: Query, scope: Scope, group: exp.Column, label: dict[str, Any]) -> bool:
    """Whether *group* is joined to the key of the label's table (orders.customer_id for a customer)."""
    key = _key_columns(label)
    for term in _predicates(scope.expression):
        if isinstance(term, exp.EQ) and isinstance(term.left, exp.Column) and isinstance(term.right, exp.Column):
            for mine, other in ((term.left, term.right), (term.right, term.left)):
                if q.sql(mine) != q.sql(group):
                    continue
                meta = q.meta(scope, other)
                if meta and meta["table_id"] == label["table_id"] and meta["name"].casefold() in key:
                    return True
    return False


_PER_GROUP = re.compile(r"\b(?:per|each|every)\b|별\s|별로|마다|각각|각\s", re.IGNORECASE)


def window_without_partition(q: Query) -> Iterator[Finding]:
    """A rank over the whole table, cut to its first rows, where the question wants them per group."""
    if not _PER_GROUP.search(q.question):
        return
    for node in q.tree.find_all(exp.EQ, exp.LTE, exp.LT):
        scope = q.own_scope(node)
        if scope is None or not isinstance(node.left, (exp.Column, exp.Window)) or not isinstance(_literal(node.right), float):
            continue
        found = _origin(scope, node.left)
        if found is None or not isinstance(found[1], exp.Window) or not isinstance(found[1].this, RANKS):
            continue
        inside, window = found
        select = inside.expression
        if window.args.get("partition_by") or select.args.get("group") is not None:
            continue
        if any(isinstance(s, Scope) and (not isinstance(s.expression, exp.Select) or s.expression.args.get("group") is not None)
               for _n, s in inside.selected_sources.values()):
            continue  # ranks groups, not rows
        order = window.args.get("order")
        phrase = _PER_GROUP.search(q.question).group(0).strip()
        yield Finding(
            "window_without_partition",
            f'The question asks for rows "{phrase}" group, but {q.sql(window)} numbers the whole result once, so '
            f"{q.sql(node)} keeps rows of one group only. Add PARTITION BY: {q.sql(window.this)} OVER "
            f"(PARTITION BY <the group's key>{' ' + q.sql(order).strip() if order is not None else ''}).",
        )


_AVERAGE = re.compile(r"\b(?:average|averages|avg|mean|means)\b|평균", re.IGNORECASE)
_EACH = re.compile(r"\b(?:each|every)\b|마다|각각|각\s", re.IGNORECASE)


def average_of_averages(q: Query) -> Iterator[Finding]:
    """AVG over per-group averages weighs a group of one row like a group of a thousand."""
    if len(_AVERAGE.findall(q.question)) != 1 or _EACH.search(q.question):
        return  # no question, or one that asks for an average of averages
    for scope, select in q.selects:
        for agg in _own(select, exp.Avg):
            found = _origin(scope, agg.this)
            if found is None or found[0] is scope or not isinstance(found[1], exp.Avg):
                continue
            if found[0].expression.args.get("group") is None:
                continue
            yield Finding(
                "average_of_averages",
                f"{q.sql(agg)} averages the per-group averages {q.sql(found[1])}, so small groups weigh as much as "
                f"large ones. For the average over all rows, write {q.sql(found[1])} without the GROUP BY, or "
                f"SUM(total) / SUM(count) over the groups.",
            )


# ------------------------------------------------------------------ what the question counts and ranks
_COUNTS = re.compile(r"\bhow\s+many\b|\bnumber\s+of\b|\bcount\b|몇\s*(?:명|개|건|곳|번)|(?:개|건|명)\s*수|수는|총\s*수", re.IGNORECASE)
_HAVING = re.compile(r"\b(?:with|without|have|has|having|had|filled|recorded|provided|known)\b|있는|없는|입력|등록된", re.IGNORECASE)


def count_skips_null(q: Query) -> Iterator[Finding]:
    """COUNT(column) leaves out the rows where the column is NULL."""
    if not _COUNTS.search(q.question) or _HAVING.search(q.question):
        return
    asked = q.question.casefold()
    for scope, select in q.selects:
        counts = list(_own(select, exp.Count))
        if any(isinstance(c.this, exp.Star) for c in counts):
            continue  # both counts side by side: the gap is the point
        order = _from_sources(select)
        nullable = {n for _, names in _null_extended(select, order) for n in names}
        tested = {q.sql(i.this) for i in _own(select, exp.Is)}
        for agg in counts:
            column = _unparen(agg.this) if agg.this is not None else None
            col = q.meta(scope, column)
            if col is None or column.table in nullable or q.sql(column) in tested:
                continue
            share = _null_share(col)
            # A PII column is never profiled; that it may hold NULL is all the catalog can say.
            unseen = share is None and bool(col.get("pii")) and col.get("is_nullable") not in (0, False)
            words = [w for w in re.split(r"[^0-9a-z가-힣]+", col["name"].casefold()) if len(w) > 2]
            if not (share or unseen) or any(w[:5] in asked for w in words):
                continue
            extent = f"({_percent(share)} of them)" if share else "(the column allows it)"
            yield Finding(
                "count_skips_null",
                f"{q.sql(agg)} skips the rows where {_name(col)} is NULL {extent}, and the question "
                f"does not mention that column. To count rows, write COUNT(*).",
            )


_SUPERLATIVE = re.compile(
    r"\b(?:top|bottom|most|least|fewest|highest|lowest|largest|smallest|biggest|best|worst|latest|newest|oldest|"
    r"earliest|cheapest|longest|shortest)\b|상위|하위|가장|최신|최대|최소|최고|최저",
    re.IGNORECASE,
)


def limit_without_order(q: Query) -> Iterator[Finding]:
    """LIMIT without ORDER BY returns any rows, not the top ones the question asks for."""
    asked = _SUPERLATIVE.search(q.question)
    if asked is None or q.tree.find(exp.Order, *RANKS) is not None:
        return
    for _scope, select in q.selects:
        limit = select.args.get("limit")
        if limit is None or (_own_aggregates(select) and select.args.get("group") is None):
            continue
        measure = next((p for p in select.expressions if p.find(exp.AggFunc) is not None), select.expressions[-1])
        yield Finding(
            "limit_without_order",
            f'The question asks for "{asked.group(0)}", but the query has a row limit and no ORDER BY, so it returns '
            f"arbitrary rows. Add ORDER BY {q.sql(measure.unalias())} DESC (or ASC for the lowest) before the limit.",
        )


# ------------------------------------------------------------------ subqueries
def _inner_names(select: exp.Expression) -> set[str]:
    return {t.alias_or_name for t in select.find_all(exp.Table, exp.Subquery) if t.alias_or_name}


def _outer_select(node: exp.Expression) -> exp.Select | None:
    select = node.find_ancestor(exp.Select)
    return select if select is not None and select.args.get("from_") is not None else None


def uncorrelated_exists(q: Query) -> Iterator[Finding]:
    """EXISTS whose subquery never refers to the outer row is the same for every row."""
    for node in q.tree.find_all(exp.Exists):
        outer, inner = _outer_select(node), node.this
        inner = inner.this if isinstance(inner, exp.Subquery) else inner
        if outer is None or not isinstance(inner, exp.Select) or inner.args.get("from_") is None:
            continue
        names = _inner_names(inner)
        if any(not c.table for c in inner.find_all(exp.Column)) and any(c.table not in names for c in inner.find_all(exp.Column)):
            continue
        if any(_mixes(c, names) for c in inner.find_all(exp.Condition)
               if not isinstance(c, (exp.Connector, exp.Not, exp.Paren, exp.Exists))):
            continue
        hint = None
        tables = {t.name: t for t in inner.find_all(exp.Table)}
        for source in _from_sources(outer):
            scope = q.scope_of.get(id(outer))
            table = scope.sources.get(source) if scope else None
            for other in tables.values():
                if hint is None and q.hint is not None and isinstance(table, exp.Table):
                    hint = q.hint(table.name, other.name)
        yield Finding(
            "uncorrelated_exists",
            f"The subquery in {'NOT ' if isinstance(node.parent, exp.Not) else ''}EXISTS does not refer to the outer "
            f"row, so it is true for every row or for none. Tie it to the outer query in its WHERE"
            f"{f', for example {hint}' if hint else ''}.",
        )


def _mixes(node: exp.Expression, inner: set[str]) -> bool:
    """Whether a condition reads both an inner and an outer column."""
    sides = {c.table in inner for c in node.find_all(exp.Column)}
    return len(sides) == 2


def outer_column_in_subquery(q: Query) -> Iterator[Finding]:
    """``x IN (SELECT x FROM t)`` where *t* has no *x*: SQL reads the outer *x*, so it always matches."""
    for node in q.tree.find_all(exp.In):
        query = node.args.get("query")
        inner = query.this if isinstance(query, exp.Subquery) else query
        if not isinstance(inner, exp.Select) or inner.args.get("from_") is None or len(inner.expressions) != 1:
            continue
        value = inner.expressions[0].unalias()
        names = _inner_names(inner)
        if not isinstance(value, exp.Column) or not value.table or value.table in names:
            continue
        tables = ", ".join(sorted({t.name for t in inner.find_all(exp.Table)}))
        yield Finding(
            "outer_column_in_subquery",
            f"{tables} has no column {value.name}: inside the IN subquery it is read from the outer {value.table}, so "
            f"every row matches itself. Select a column of {tables}, or read the table that holds {value.name}.",
            certain=True,
        )


def scalar_subquery_rows(q: Query) -> Iterator[Finding]:
    """A subquery used as one value that returns several rows: most databases refuse it when it runs,
    SQLite takes the first row. Proven by running it with a limit of two rows."""
    if q.probe is None:
        return
    for node in q.tree.find_all(exp.Subquery):
        parent = node.parent
        if not isinstance(parent, (*COMPARISONS, exp.Binary, exp.Alias, exp.Select)) or isinstance(parent, (exp.Connector, exp.Dot)):
            continue
        if isinstance(parent, exp.Alias) and not isinstance(parent.parent, exp.Select):
            continue
        inner = node.this
        if not isinstance(inner, exp.Select) or inner.args.get("from_") is None or inner.args.get("limit") is not None:
            continue
        if _own_aggregates(inner) and inner.args.get("group") is None:
            continue
        scope = q.scope_of.get(id(inner))
        names = _inner_names(inner)
        columns = list(inner.find_all(exp.Column))
        if scope is None or any(c.table not in names for c in columns):
            continue  # correlated: one value per outer row cannot be told from here
        if any(isinstance(s, Scope) for s in scope.sources.values()):
            continue  # reads a CTE that the probe would not have
        if any((m := q.meta(scope, c)) is None or m.get("pii") for c in columns):
            continue
        rows = q.probe(exp.select(exp.Star()).from_(inner.copy().subquery("aos")).limit(2))
        if len(rows) < 2:
            continue
        fix = "Use IN instead of =" if isinstance(parent, exp.EQ) else (
            "Use NOT IN instead of <>" if isinstance(parent, exp.NEQ) else "Aggregate it (MIN, MAX) or filter it to one key")
        yield Finding(
            "scalar_subquery_rows",
            f"{q.sql(node)} returns more than one row where one value is expected: SQLite silently takes the first, "
            f"other databases stop with an error. {fix}.",
            certain=True,
        )


# ------------------------------------------------------------------ knowledge FTS and relation walks
# Base columns search_text scans with LIKE after FTS. The stem is a quoted literal in its own
# statement: the probe runner does not bind parameters, and the user's SQL text is not extended.
_FTS_BASE: dict[str, tuple[str, tuple[str, ...]]] = {
    PASSAGES_FTS: (PASSAGES, ("text", "heading")),
    TERMS_FTS: (TERMS, ("name", "synonyms", "description", "body")),
    SOURCES_FTS: ("sources", ("title", "summary", "content")),
}
_FTS_CATALOG_COLUMN = {PASSAGES_FTS: "text", TERMS_FTS: "name", SOURCES_FTS: "title"}
_HANGUL_WORD = re.compile(r"^[가-힣]+$")
_FTS_OPS = frozenset({"AND", "OR", "NOT"})
_PATH_FUNCS = frozenset({"instr", "strpos", "position", "charindex", "locate", "str_position"})
_DEPTH_CMP = (exp.LT, exp.LTE, exp.GT, exp.GTE)


def _catalog_has(q: Query, table: str, column: str) -> bool:
    try:
        return q.lookup(PhysicalColumn("", table, column)) is not None
    except Exception:  # noqa: BLE001 - a lookup that cannot answer stays silent
        return False


def _match_table(q: Query, node: exp.Match) -> str | None:
    """The FTS table *node* searches, when the query reads it and the catalog has it."""
    target = node.this
    if not isinstance(target, exp.Column):
        return None
    select = node.find_ancestor(exp.Select)
    scope = q.scope_of.get(id(select)) if select is not None else None
    alias = target.table or target.name
    source = scope.sources.get(alias) if scope is not None else None
    if isinstance(source, exp.Table):
        table = source.name
    elif source is None and not target.table and target.name.casefold() in _FTS_BASE:
        table = target.name
    else:
        return None
    key = table.casefold()
    if key not in _FTS_BASE:
        return None
    if not _catalog_has(q, table, _FTS_CATALOG_COLUMN[key]):
        return None
    return table


def _match_tokens(text: str) -> tuple[list[tuple[str, bool]], bool]:
    """Words of an FTS5 MATCH literal, and whether OR joins them.

    Quotes, AND, OR, NOT and column filters (``text : ...``) are split off. Each word keeps
    whether a prefix ``*`` follows it.
    """
    source = text or ""
    size = len(source)
    index = 0
    words: list[tuple[str, bool]] = []
    saw_or = False

    def skip_space(at: int) -> int:
        while at < size and source[at].isspace():
            at += 1
        return at

    while index < size:
        index = skip_space(index)
        if index >= size:
            break
        char = source[index]
        if char in "()":
            index += 1
            continue
        if char in "+-^":
            index += 1
            continue
        if char == '"':
            cursor = index + 1
            buf: list[str] = []
            while cursor < size:
                if source[cursor] == '"':
                    if cursor + 1 < size and source[cursor + 1] == '"':
                        buf.append('"')
                        cursor += 2
                        continue
                    break
                buf.append(source[cursor])
                cursor += 1
            if cursor < size and source[cursor] == '"':
                cursor += 1
            starred = cursor < size and source[cursor] == "*"
            if starred:
                cursor += 1
            parts = re.findall(r"\w+", "".join(buf))
            for part_at, part in enumerate(parts):
                words.append((part, starred and part_at == len(parts) - 1))
            index = cursor
            continue
        end = index
        while end < size and not source[end].isspace() and source[end] not in '()"':
            end += 1
        raw = source[index:end]
        index = end
        after = skip_space(index)
        if raw and after < size and source[after] == ":" and re.fullmatch(r"[\w.]+", raw):
            index = after + 1
            continue
        if ":" in raw:
            left, _, right = raw.partition(":")
            if re.fullmatch(r"[\w.]+", left):
                raw = right
        if not raw:
            continue
        starred = raw.endswith("*")
        token = raw[:-1] if starred else raw
        if not token:
            continue
        if token.upper() == "OR":
            saw_or = True
            continue
        if token.upper() in _FTS_OPS:
            continue
        words.append((token, starred))
    return words, saw_or


def _needs_prefix(word: str, starred: bool) -> bool:
    """A Korean or Arabic word with no ``*``, or one ``query_words`` would shorten."""
    if not (_HANGUL_WORD.fullmatch(word) or is_arabic_word(word)):
        return False
    if not starred:
        return True
    return query_words(word) != [word]


def _fts_suggestion(words: list[str], any_word: bool) -> str:
    stems = query_words(" ".join(words))
    return fts_query(stems, any_word=any_word) if stems else ""


def _same_fts(literal: str, suggestion: str) -> bool:
    return " ".join(literal.split()) == " ".join(suggestion.split())


def _string_literal(node: exp.Expression) -> str | None:
    value = _unparen(node)
    if isinstance(value, exp.Literal) and value.is_string:
        return str(value.this)
    return None


def fts_match_prefix(q: Query) -> Iterator[Finding]:
    """``MATCH '간격을'`` misses the particle and the prefix. Warn; leave the SQL to run."""
    if not any(_catalog_has(q, table, column) for table, column in _FTS_CATALOG_COLUMN.items()):
        return
    for node in q.tree.find_all(exp.Match):
        table = _match_table(q, node)
        literal = _string_literal(node.expression) if table else None
        if table is None or literal is None:
            continue
        tokens, saw_or = _match_tokens(literal)
        if not tokens or not any(_needs_prefix(word, starred) for word, starred in tokens):
            continue
        words = [word for word, _starred in tokens]
        suggestion = _fts_suggestion(words, saw_or)
        if not suggestion or any(_same_fts(literal, _fts_suggestion(words, flag)) for flag in (False, True)):
            continue
        yield Finding(
            "fts_prefix",
            f"{q.sql(node)} matches whole tokens only, so a Korean particle or an Arabic prefix on the word is missed. "
            f"Write {table} MATCH '{suggestion}'.",
        )


def _probe_rows(q: Query, statement: exp.Expression) -> list[list[Any]] | None:
    if q.probe is None:
        return None
    try:
        return q.probe(statement)
    except Exception:  # noqa: BLE001 - an unreadable probe is not evidence
        return None


def _match_count(q: Query, table: str, node: exp.Match) -> list[list[Any]] | None:
    cloned = node.copy()
    cloned.set("this", exp.column(table))
    statement = (
        exp.select(exp.Literal.number(1))
        .from_(exp.table_(table))
        .where(cloned)
        .limit(1)
    )
    return _probe_rows(q, statement)


def _like_count(q: Query, base: str, columns: tuple[str, ...], stem: str) -> list[list[Any]] | None:
    """Whether *stem* occurs in *base*. The stem is its own literal, not appended to the user's SQL."""
    pattern = exp.Literal.string(f"%{stem}%")
    likes = [exp.Like(this=exp.column(column), expression=pattern.copy()) for column in columns]
    cond: exp.Expression = likes[0]
    for extra in likes[1:]:
        cond = exp.or_(cond, extra)
    statement = exp.select(exp.Literal.number(1)).from_(exp.table_(base)).where(cond).limit(1)
    return _probe_rows(q, statement)


def fts_compound_substring(q: Query) -> Iterator[Finding]:
    """MATCH returned nothing, but the stem sits inside a compound on the base table."""
    if q.probe is None or not any(_catalog_has(q, table, column) for table, column in _FTS_CATALOG_COLUMN.items()):
        return
    for node in q.tree.find_all(exp.Match):
        table = _match_table(q, node)
        literal = _string_literal(node.expression) if table else None
        if table is None or literal is None:
            continue
        tokens, _saw_or = _match_tokens(literal)
        stems = query_words(" ".join(word for word, _starred in tokens))
        if not stems:
            continue
        found = _match_count(q, table, node)
        if found is None or found:
            continue
        base, columns = _FTS_BASE[table.casefold()]
        hits = [stem for stem in stems if _like_count(q, base, columns, stem)]
        if not hits:
            continue
        listed = ", ".join(repr(stem) for stem in hits)
        fields = ", ".join(columns)
        yield Finding(
            "fts_compound",
            f"{q.sql(node)} returned no row, but {listed} occurs inside a compound in {base} ({fields}). "
            f"The full-text index keeps whole tokens, so it missed this word inside the compound. "
            f"Use LIKE '%{hits[0]}%' on {base}, or call search_text.",
        )


def _cte_name(cte: exp.CTE) -> str:
    return cte.alias_or_name or ""


def _filter_roots(select: exp.Expression) -> Iterator[exp.Expression]:
    if not isinstance(select, exp.Select):
        return
    where = select.args.get("where")
    if where is not None:
        yield where.this
    for join in select.args.get("joins") or []:
        if join.args.get("on") is not None:
            yield join.args["on"]


def _reads_table(node: exp.Expression, name: str, *, skip: str = "") -> bool:
    wanted = name.casefold()
    ignored = skip.casefold()
    return any(
        table.name.casefold() == wanted and table.name.casefold() != ignored
        for table in node.find_all(exp.Table)
    )


def _as_select(node: exp.Expression) -> exp.Expression:
    while isinstance(node, exp.Subquery):
        node = node.this
    return node


def _union_all_arms(body: exp.Expression, cte_name: str) -> list[exp.Expression]:
    """Recursive SELECT arms joined by UNION ALL that read the CTE again."""
    arms: list[exp.Expression] = []

    def walk(node: exp.Expression) -> None:
        if not isinstance(node, exp.Union):
            return
        all_rows = node.args.get("distinct") is False
        for side in (node.this, node.expression):
            side = _as_select(side)
            if isinstance(side, exp.Union):
                walk(side)
            elif all_rows and _reads_table(side, cte_name):
                arms.append(side)

    walk(body)
    return arms


def _has_depth_bound(select: exp.Expression) -> bool:
    """A column compared with a number, as in ``depth < 5``."""
    for root in _filter_roots(select):
        for cmp in root.find_all(*_DEPTH_CMP):
            left, right = _unparen(cmp.left), _unparen(cmp.right)
            if isinstance(left, exp.Column) and isinstance(_literal(right), float):
                return True
            if isinstance(right, exp.Column) and isinstance(_literal(left), float):
                return True
    return False


def _path_call(node: exp.Expression) -> bool:
    if isinstance(node, exp.StrPosition):
        return True
    return isinstance(node, exp.Anonymous) and str(node.this).casefold() in _PATH_FUNCS


def _excludes_visited(select: exp.Expression) -> bool:
    """``instr(path, id) = 0`` or ``path NOT LIKE ...`` drops a term already on the path."""
    for root in _filter_roots(select):
        for pattern in root.find_all(exp.Like, exp.ILike):
            if pattern.args.get("negate"):
                return True
        glob = getattr(exp, "Glob", None)
        if glob is not None:
            for pattern in root.find_all(glob):
                if pattern.args.get("negate"):
                    return True
        for cmp in root.find_all(exp.EQ, exp.LT, exp.LTE):
            call = next((side for side in (cmp.this, cmp.expression) if _path_call(side)), None)
            if call is None:
                continue
            other = cmp.expression if call is cmp.this else cmp.this
            if _literal(other) == 0:
                return True
    return False


def term_relation_cycle(q: Query) -> Iterator[Finding]:
    """A UNION ALL walk of term_relations with no depth bound and no visited-path exclusion."""
    if q.tree.find(exp.With) is None or not _catalog_has(q, TERM_RELATIONS, "relation"):
        return
    for cte in q.tree.find_all(exp.CTE):
        owner = cte.find_ancestor(exp.With)
        name = _cte_name(cte)
        body = cte.this
        if owner is None or not owner.args.get("recursive") or not name or body is None:
            continue
        if not _reads_table(body, TERM_RELATIONS, skip=name):
            continue
        arms = [arm for arm in _union_all_arms(body, name) if not _has_depth_bound(arm) and not _excludes_visited(arm)]
        if not arms:
            continue
        yield Finding(
            "term_relation_cycle",
            f"WITH RECURSIVE {name} reads {TERM_RELATIONS} and the recursive step joins {name} again, "
            f"with no depth bound compared to a number (depth < 5) and no condition that drops a term "
            f"already on the path. A cycle such as related_to runs until SQLite's recursion limit and can "
            f"error or return a truncated result. Add a depth comparison or exclude terms already visited.",
        )


# ------------------------------------------------------------------ superseded and retracted facts
_RETIRED = ("superseded", "retracted")
_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_DATE = re.compile(r"(?<!\d)((?:19|20)\d{2})-(\d{2})-(\d{2})(?!\d)")


@dataclass
class _Read:
    """One SELECT scope reading a knowledge fact table that keeps retired rows."""

    scope: Scope
    alias: str
    table: exp.Table
    info: Any
    index: int
    filtered: bool = False  # a <> or NOT IN on the status column drops some retired rows, not all
    kept: tuple[str, ...] = ()  # the retired statuses whose rows the read still returns


def _projected(column: exp.Column, select: exp.Expression) -> bool:
    node: exp.Expression = column
    if isinstance(node.parent, exp.Alias):
        node = node.parent
    return node.parent is select and node.arg_key == "expressions"


def _root_selects(q: Query) -> set[int]:
    """ids of the SELECTs whose projections are the query's output."""
    out: set[int] = set()

    def walk(node: exp.Expression) -> None:
        node = _as_select(node)
        if isinstance(node, exp.SetOperation):
            walk(node.this)
            walk(node.expression)
        elif isinstance(node, exp.Select):
            out.add(id(node))

    walk(q.tree)
    return out


def _raw_star(q: Query) -> bool:
    """The output was written as ``*``: its history columns were not asked for."""
    if q.raw is None:
        return False
    stack = [q.raw]
    while stack:
        node = _as_select(stack.pop())
        if isinstance(node, exp.SetOperation):
            stack += [node.this, node.expression]
        elif isinstance(node, exp.Select) and any(
            isinstance(p, exp.Star) or (isinstance(p, exp.Column) and isinstance(p.this, exp.Star))
            for p in node.expressions
        ):
            return True
    return False


def _excluded_statuses(columns: list[exp.Column], status: str) -> set[str] | None:
    """Statuses that ``<>`` and ``NOT IN`` conjuncts on the status column drop, when that is all the
    query does with it. None when the column is used any other way (the version was chosen)."""
    excluded: set[str] = set()
    for column in columns:
        if column.name.casefold() != status.casefold():
            return None
        parent = column.parent
        if isinstance(parent, exp.NEQ):
            value = _literal(parent.expression if parent.this is column else parent.this)
            if not isinstance(value, str):
                return None
            excluded.add(value)
            test: exp.Expression = parent
        elif isinstance(parent, exp.In) and parent.this is column and isinstance(parent.parent, exp.Not):
            values = [_literal(v) for v in parent.expressions]
            if not values or not all(isinstance(v, str) for v in values):
                return None
            excluded.update(values)
            test = parent.parent
        else:
            return None
        node = test.parent
        while isinstance(node, (exp.And, exp.Paren)):
            node = node.parent
        if not isinstance(node, (exp.Where, exp.Join)):
            return None
    return excluded


def _stale_reads(q: Query) -> list[_Read]:
    tables = list(q.tree.find_all(exp.Table))
    position = {id(t): i for i, t in enumerate(tables)}
    reads: list[_Read] = []
    for scope in q.scopes:
        if not isinstance(scope.expression, exp.Select):
            continue
        for alias, source in scope.sources.items():
            if not isinstance(source, exp.Table) or not source.name:
                continue
            info = q.history(source.name)
            if info is not None and info.retired:
                reads.append(_Read(scope, alias, source, info, position.get(id(source), -1)))
    if not reads:
        return []
    roots = _root_selects(q)
    star = _raw_star(q)
    by_read: dict[tuple[int, str], list[exp.Column]] = {}
    through: set[str] = set()  # tables whose history columns a CTE or subquery passes up to a filter
    watched = {r.info.table.casefold(): r.info for r in reads}
    for scope in q.scopes:
        select = scope.expression
        for column in scope.columns:
            if _projected(column, select) and (id(select) not in roots or star):
                continue
            phys = _trace(scope, column)
            info = watched.get(phys.table.casefold()) if phys else None
            if info is None or column.name.casefold() not in info.filters:
                continue
            if isinstance(scope.sources.get(column.table), exp.Table):
                by_read.setdefault((id(scope), column.table.casefold()), []).append(column)
            else:
                through.add(info.table.casefold())
    stale = []
    for read in reads:
        if read.info.table.casefold() in through:
            continue
        counts = {"superseded": read.info.superseded, "retracted": read.info.retracted}
        uses = by_read.get((id(read.scope), read.alias.casefold()), [])
        excluded = _excluded_statuses(uses, read.info.status) if uses else set()
        if excluded is None:
            continue
        read.kept = tuple(s for s in _RETIRED if counts[s] and s not in excluded)
        if not read.kept:
            continue
        read.filtered = bool(uses)
        stale.append(read)
    return stale


def _as_of(question: str) -> str | None:
    """The past moment the question names: a date, else the end of a year, as an ISO timestamp."""
    today = datetime.now(UTC).date().isoformat()
    for match in _DATE.finditer(question or ""):
        day = match.group(0)
        if day < today:
            return f"{day}T23:59:59"
    for match in _YEAR.finditer(question or ""):
        year = match.group(1)
        if year < today[:4]:
            return f"{year}-12-31T23:59:59"
    return None


def _current_condition(alias: str, info: Any, as_of: str | None, dialect: str | None) -> str:
    def col(name: str) -> str:
        return f"{exp.to_identifier(alias).sql(dialect=dialect)}.{exp.to_identifier(name).sql(dialect=dialect)}"

    status = col(info.status)
    if as_of is None or not (info.valid_from and info.valid_until and info.superseded_by):
        return f"{status} NOT IN ('superseded', 'retracted')"
    stamp = f"'{as_of}'"
    until, by = info.valid_until, info.superseded_by
    table = exp.to_identifier(info.table).sql(dialect=dialect)
    return (
        f"{status} <> 'retracted' AND ({col(info.valid_from)} IS NULL OR {col(info.valid_from)} <= {stamp}) "
        f"AND ({col(until)} IS NULL OR {col(until)} > {stamp}) "
        f"AND {col('id')} NOT IN (SELECT {by} FROM {table} WHERE {by} IS NOT NULL AND ({until} IS NULL OR {until} > {stamp}))"
    )


def _fixed_sql(q: Query, reads: list[_Read], as_of: str | None) -> str:
    """The query with each stale read limited to current facts (or to facts valid at *as_of*)."""
    # The written query reads more naturally; its tables line up with the qualified ones by position.
    tree = q.raw.copy() if q.raw is not None else q.tree.copy()
    tables = list(tree.find_all(exp.Table))
    if len(tables) != sum(1 for _ in q.tree.find_all(exp.Table)):
        tree = q.tree.copy()
        tables = list(tree.find_all(exp.Table))
    conditions: dict[str, str] = {}
    for n, read in enumerate(reads):
        if not 0 <= read.index < len(tables):
            continue
        table = tables[read.index]
        alias = table.alias_or_name
        marker = f"aoq_current_{n}_"
        conditions[marker] = _current_condition(alias, read.info, as_of, q.dialect)
        cond = exp.column(marker)
        join = table.parent if isinstance(table.parent, exp.Join) else None
        if join is not None and join.args.get("on") is not None:
            join.set("on", exp.and_(join.args["on"], cond))
            continue
        select = table.find_ancestor(exp.Select)
        if select is not None:
            select.where(cond, copy=False)
    sql = tree.sql(dialect=q.dialect)
    for marker, condition in conditions.items():
        sql = sql.replace(marker, condition)
    return sql


def stale_facts(q: Query) -> Iterator[Finding]:
    """A knowledge fact table keeps superseded and retracted rows, and the query reads them as current."""
    if q.history is None:
        return
    reads = _stale_reads(q)
    if not reads:
        return
    tables: dict[str, tuple[Any, set[str], bool]] = {}
    for read in reads:
        info, kept, filtered = tables.get(read.info.table, (read.info, set(), True))
        tables[read.info.table] = (info, kept | set(read.kept), filtered and read.filtered)
    as_of = _as_of(q.question)
    parts = []
    for info, kept, filtered in tables.values():
        counts = {"superseded": info.superseded, "retracted": info.retracted}
        rows = " and ".join(f"{counts[s]} {s} row{'' if counts[s] == 1 else 's'}" for s in _RETIRED if s in kept)
        if filtered:
            missed = " or ".join(f"'{s}'" for s in _RETIRED if s in kept)
            how = f"its {info.status} condition does not exclude {missed}"
        else:
            how = "it has no condition on " + " or ".join(c for c in (info.status, info.valid_until) if c)
        parts.append(f"{info.table} keeps {rows} next to the current ones, and this query reads them: {how}")
    logger.info("stale facts read without a current-fact filter: %s", ", ".join(sorted(tables)))
    when = (
        f"The question names a past date, so the SQL keeps the facts that were valid on {as_of[:10]}; "
        "drop that window to read today's. "
        if as_of
        else ""
    )
    yield Finding(
        "stale_facts",
        "; ".join(parts) + ", so sums, counts and lookups include old versions and withdrawn facts. "
        f"{when}Read current facts only: {_fixed_sql(q, reads, as_of)} (or pass current=true to run_sql).",
    )


CHECKS: tuple[Callable[[Query], Iterable[Finding]], ...] = (
    null_comparison,
    contradiction,
    tautology,
    or_precedence,
    date_format,
    unsorted_dates,
    number_as_text,
    percent_scale,
    nested_fan_out,
    outer_join_count_star,
    union_dedup,
    distinct_measure,
    group_by_label,
    window_without_partition,
    average_of_averages,
    count_skips_null,
    limit_without_order,
    uncorrelated_exists,
    outer_column_in_subquery,
    scalar_subquery_rows,
    fts_match_prefix,
    fts_compound_substring,
    term_relation_cycle,
    stale_facts,
)
