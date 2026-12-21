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
from datetime import UTC, datetime, timedelta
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
    TRUNCATING_DIALECTS,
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
    _wrapped,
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
    # Every catalog column of the datasource and its relationships, for checks that look past the
    # columns the query names (a line table's own price, a category tree, a status the question names).
    columns: list[dict[str, Any]] = field(default_factory=list)
    relations: list[dict[str, Any]] = field(default_factory=list)
    # The datasource is the knowledge store: its FTS, relation and approval checks apply only there.
    knowledge: bool = False

    @cached_property
    def nodes(self) -> dict[type, list[exp.Expression]]:
        """Every node of the tree by its type: one walk serves every check."""
        out: dict[type, list[exp.Expression]] = {}
        for node in self.tree.walk():
            out.setdefault(type(node), []).append(node)
        return out

    def find(self, *types: type[exp.Expression]) -> Iterator[Any]:
        for kind, found in self.nodes.items():
            if issubclass(kind, types):
                yield from found

    @cached_property
    def tables(self) -> dict[str, dict[str, dict[str, Any]]]:
        out: dict[str, dict[str, dict[str, Any]]] = {}
        for c in self.columns:
            out.setdefault(c["table_name"].casefold(), {})[c["name"].casefold()] = c
        return out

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


def _semi_join(select: exp.Select) -> bool:
    """*select* only tests for rows (EXISTS, IN): repeated rows change nothing there."""
    parent = select.parent
    while isinstance(parent, (exp.Subquery, exp.Paren)):
        parent = parent.parent
    return isinstance(parent, (exp.Exists, exp.In))


def _multiplies(agg: exp.Expression) -> bool:
    """An aggregate whose value changes when its rows repeat."""
    if isinstance(agg, (exp.Min, exp.Max)) or agg.find_ancestor(exp.Window) is not None:
        return False
    return not isinstance(agg.this, exp.Distinct)


def _one_row_per_group(q: Query, scope: Scope, select: exp.Select, alias: str) -> bool:
    """Every table of *select* but *alias* is pinned to one row by a key the GROUP BY holds."""
    groups = [g for g in _group_expressions(select) if isinstance(g, exp.Column)]
    if not groups:
        return False
    rest = [t for t in _own(select, exp.Table) if t.alias_or_name.casefold() != alias]
    for table in rest:
        name = table.alias_or_name.casefold()
        if not any(g.table.casefold() == name and (m := q.meta(scope, g)) and (m.get("is_unique") or _is_single_key(m))
                   for g in groups):
            return False
    return bool(rest)


def unused_join_fan_out(q: Query) -> Iterator[Finding]:
    """A child table joined in but never read: rows repeat once per match, or drop without one.

    The join adds nothing the question asks for. When the joined column is not unique, COUNT and SUM
    grow and listed rows repeat; an inner join also drops every row without a match, which changes
    the answer even when the match is one to one. Cardinality comes from the catalog: the joined
    column meets a key. A table the question names is left alone, since counting its rows or keeping
    only rows that have one can be the point; without a question the check stays silent.
    """
    if not q.question:
        return
    named = _named_tables(q)
    for scope, select in q.selects:
        if _semi_join(select) or (isinstance(select.parent, exp.Union) and select.parent.args.get("distinct")):
            continue
        if any(isinstance(p, exp.Star) or (isinstance(p, exp.Column) and isinstance(p.this, exp.Star)) for p in select.expressions):
            continue
        aggregates = _own_aggregates(select)
        repeats = select.args.get("distinct") is None and (not aggregates or any(_multiplies(a) for a in aggregates))
        for join in select.args.get("joins") or []:
            table, on = join.this, join.args.get("on")
            if not isinstance(table, exp.Table) or on is None or join.args.get("kind") in ("CROSS", "SEMI", "ANTI"):
                continue
            alias = table.alias_or_name.casefold()
            if table.name.casefold() in named:
                continue
            if any(c.table.casefold() == alias and c.find_ancestor(exp.Join) is not join for c in select.find_all(exp.Column)):
                continue
            inner = join.side not in ("LEFT", "RIGHT", "FULL")
            if aggregates and _one_row_per_group(q, scope, select, alias):
                continue  # without the join every group is one row: the joined rows are what is counted
            for eq in _conjuncts(on):
                sides = [_unparen(eq.left), _unparen(eq.right)] if isinstance(eq, exp.EQ) else []
                mine = [c for c in sides if isinstance(c, exp.Column) and c.table.casefold() == alias]
                other = [c for c in sides if isinstance(c, exp.Column) and c.table.casefold() != alias]
                if len(mine) != 1 or len(other) != 1:
                    continue
                child, parent = q.meta(scope, mine[0]), q.meta(scope, other[0])
                if child is None or parent is None or not (parent.get("is_unique") or _is_single_key(parent)):
                    continue
                if _is_single_key(child):
                    continue  # a table keyed by the same value is an extension, not a child
                fans = repeats and not child.get("is_unique")
                if not fans and not inner:
                    continue
                if fans:
                    effect = "COUNT and SUM count each row once per match" if aggregates else "each row is listed once per match"
                    effect += f", and rows without a {table.name} row drop out" if inner else ""
                else:
                    effect = f"rows without a {table.name} row drop out of the answer"
                logger.info("sql pitfalls: unused_join_fan_out: %s joined on %s but never read (fans=%s)", table.name, child["name"], fans)
                yield Finding(
                    "fan_out" if fans else "unused_join",
                    f"{'Fan-out: t' if fans else 'T'}he query joins {table.name} on {q.sql(eq)} but reads none of its "
                    f"columns. {table.name} holds rows per {parent['table_name']} row, so {effect}. Remove the join, or "
                    f"test the match with WHERE EXISTS (SELECT 1 FROM {table.name} ...) if the question asks for it.",
                )
                break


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
    counted = _COUNTS.search(q.question)
    if not counted:
        return
    # 'with', 'have' and the like narrow what is counted only in the clause that counts: an aside
    # after a comma ('..., asked by the team with the board') does not.
    start = q.question.rfind(",", 0, counted.start()) + 1
    end = q.question.find(",", counted.end())
    if _HAVING.search(q.question[start: end if end >= 0 else None]):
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
        rows = _probe_rows(q, exp.select(exp.Star()).from_(inner.copy().subquery("aos")).limit(2)) or []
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


# FTS5 orders matches by rank (bm25 by default): the smaller the value, the better the match.
_RANK_LIMITED = "so the LIMIT keeps the least relevant rows"


def _fts_source(scope: Scope, name: str) -> bool:
    source = scope.sources.get(name)
    return isinstance(source, exp.Table) and source.name.casefold() in _FTS_BASE


def _fts_score(q: Query, scope: Scope, node: exp.Expression, depth: int = 0) -> tuple[str, bool] | None:
    """``('rank' | 'bm25', negated)`` when *node* is FTS5's rank column or a bm25() call, through a
    minus sign, a column alias of the same SELECT and a CTE or subquery column. None otherwise."""
    if depth > MAX_DEPTH:
        return None
    node = _unparen(node)
    if isinstance(node, exp.Neg):
        found = _fts_score(q, scope, node.this, depth + 1)
        return (found[0], not found[1]) if found else None
    if isinstance(node, exp.Anonymous) and str(node.this).casefold() == "bm25":
        first = node.expressions[0] if node.expressions else None
        if isinstance(first, exp.Column) and (_fts_source(scope, first.table or first.name) or (
                not first.table and first.name.casefold() in _FTS_BASE)):
            return ("bm25", False)
        return None
    if not isinstance(node, exp.Column):
        return None
    name = node.name.casefold()
    select = scope.expression
    if node.table:
        source = scope.sources.get(node.table)
        if isinstance(source, exp.Table):
            return ("rank", False) if name == "rank" and source.name.casefold() in _FTS_BASE else None
        if isinstance(source, Scope) and isinstance(source.expression, exp.Select):
            inner = next((p for p in source.expression.expressions if p.alias_or_name.casefold() == name), None)
            if inner is not None:
                return _fts_score(q, source, inner.this if isinstance(inner, exp.Alias) else inner, depth + 1)
        return None
    if isinstance(select, exp.Select):  # ORDER BY score, where score is a projection of the same SELECT
        alias = next((p for p in select.expressions if isinstance(p, exp.Alias) and p.alias.casefold() == name), None)
        if alias is not None:
            return _fts_score(q, scope, alias.this, depth + 1)
    if name == "rank" and any(_fts_source(scope, a) for a in scope.sources):
        return ("rank", False)
    return None


def fts_rank_order(q: Query) -> Iterator[Finding]:
    """``ORDER BY rank DESC`` after MATCH puts the worst matches first."""
    if not q.knowledge or not any(True for _ in q.find(exp.Match)):
        return
    written = list(q.raw.find_all(exp.Ordered)) if q.raw is not None else []
    qualified = list(q.find(exp.Ordered))
    shown = dict(zip(map(id, qualified), written)) if len(written) == len(qualified) else {}
    for ordered in qualified:
        select = ordered.find_ancestor(exp.Select)
        scope = q.scope_of.get(id(select)) if select is not None else None
        found = _fts_score(q, scope, ordered.this) if scope is not None else None
        if found is None:
            continue
        kind, negated = found
        if bool(ordered.args.get("desc")) == negated:
            continue  # rank ASC, or -rank DESC: best match first
        window = ordered.find_ancestor(exp.Window)
        limited = window is None and isinstance(ordered.parent, exp.Order) and ordered.parent.parent is select and (
            select.args.get("limit") is not None)
        written_as = shown.get(id(ordered), ordered)
        score = q.sql(written_as.this)
        what = "rank" if kind == "rank" else "bm25()"
        logger.info("sql pitfalls: fts_rank_order: %s ordered worst first (limit=%s)", kind, limited)
        yield Finding(
            "fts_rank_order",
            f"ORDER BY {score}{' DESC' if ordered.args.get('desc') else ''} lists the worst matches first: FTS5 {what} "
            f"is smaller for better matches{', ' + _RANK_LIMITED if limited else ''}. "
            f"Write ORDER BY {score}{'' if ordered.args.get('desc') else ' DESC'}.",
            certain=limited,
        )


# Words people use for the relation types of term_relations. The stored value itself (is_a, and is a)
# always counts; these add the common English and Korean ways of saying the usual ones.
_RELATION_WORDS: dict[str, tuple[str, ...]] = {
    "is_a": (r"\b(?:kinds?|types?|sorts?|subtypes?|subclass(?:es)?|subcategor(?:y|ies))\b", r"종류|하위|일종|상위|유형"),
    "part_of": (r"\b(?:parts?|components?|pieces?)\b", r"일부|구성|부분"),
    "depends_on": (r"\b(?:depends?|depending|depended|rel(?:y|ies|ying))\s+on\b", r"의존"),
    "related_to": (r"\brelated\s+to\b", r"관련된|연관된"),
    "causes": (r"\b(?:causes?|caused)\b", r"원인|유발"),
    "produces": (r"\b(?:produces?|produced)\b", r"생성하|생산하"),
    "used_for": (r"\bused\s+for\b", r"용도"),
}


def _relation_values(q: Query) -> list[str]:
    statement = exp.select(exp.column("relation")).distinct().from_(exp.table_(TERM_RELATIONS)).limit(64)
    rows = _probe_rows(q, statement) or []
    return [str(r[0]) for r in rows if r and r[0]]


def _says_relation(question: str, relation: str) -> bool:
    text = question.casefold()
    plain = relation.casefold()
    if re.search(rf"(?<![a-z]){re.escape(plain)}(?![a-z])", text) or re.search(
            rf"(?<![a-z]){re.escape(plain.replace('_', ' '))}(?![a-z])", text):
        return True
    return any(re.search(pattern, text) for pattern in _RELATION_WORDS.get(plain, ()))


def _relation_reads(q: Query) -> Iterator[tuple[Scope, exp.Select, str]]:
    """Each SELECT that reads term_relations itself, with the alias it reads it under."""
    for scope, select in q.selects:
        for alias, source in scope.sources.items():
            if isinstance(source, exp.Table) and source.name.casefold() == TERM_RELATIONS:
                yield scope, select, alias


def _own_filter_columns(select: exp.Select) -> Iterator[exp.Column]:
    roots = list(_filter_roots(select))
    having = select.args.get("having")
    if having is not None:
        roots.append(having.this)
    for root in roots:
        for column in root.find_all(exp.Column):
            if column.find_ancestor(exp.Select) is select:
                yield column


def _uses_column(select: exp.Select, alias: str, column: str, *, projected: bool = True) -> bool:
    """*alias.column* in a filter of *select*, its GROUP BY or (with *projected*) its output."""
    def hit(c: exp.Column) -> bool:
        return c.table.casefold() == alias.casefold() and c.name.casefold() == column

    if any(hit(c) for c in _own_filter_columns(select)):
        return True
    parts = [select.args.get("group")] + (list(select.expressions) if projected else [])
    return any(hit(c) for part in parts if part is not None for c in part.find_all(exp.Column))


def relation_type_missing(q: Query) -> Iterator[Finding]:
    """The question names a relation type (is_a, part of, 하위 종류) and a read of term_relations follows every type."""
    if not q.knowledge or not q.question or not _catalog_has(q, TERM_RELATIONS, "relation"):
        return
    reads = [(scope, select, alias) for scope, select, alias in _relation_reads(q) if not _uses_column(select, alias, "relation")]
    if not reads:
        return
    values = _relation_values(q)
    named = [v for v in values if _says_relation(q.question, v)]
    if len(named) != 1:
        return  # none named, or several: which one each read needs is not clear
    relation = named[0]
    others = ", ".join(v for v in values if v != relation)[:80]
    for _scope, _select, alias in reads[:1]:
        logger.info("sql pitfalls: relation_type_missing: %s read without relation = %s", alias, relation)
        yield Finding(
            "relation_type_missing",
            f"The question names the relation {relation}, but this read of {TERM_RELATIONS} {alias} has no condition on "
            f"{alias}.relation, so it also follows {others or 'every other relation'}; add {alias}.relation = '{relation}'.",
        )


# Where the question puts a concept X: on the to side ('kinds of X', 'X의 하위', 'depends on X'), so the
# answer rows are from_term, or on the from side ('X is a kind of', 'X가 의존하는', 'what does X produce').
_TO_BEFORE = re.compile(
    r"\b(?:kinds?|types?|sorts?|subtypes?|subclass(?:es)?|children|descendants?|members?|parts?|components?|pieces?)\s+"
    r"(?:of|under|in)\s+(?:the\s+)?$|\b(?:depends?|depending|rel(?:y|ies|ying))\s+on\s+(?:the\s+)?$|"
    r"\b(?:what|which)\s+(?:\w+\s+){0,2}(?:produces?|causes?)\s+$",
    re.IGNORECASE,
)
_TO_AFTER = re.compile(r"^\s*(?:의\s*)?(?:직접\s*)?(?:하위|종류|구성|부분|자식)|^\s*에\s*(?:속하는|의존하는)|^\s*(?:을|를)\s*(?:만드는|생성하는|일으키는)")
_FROM_BEFORE = re.compile(
    r"\b(?:ancestors?|parents?|supertypes?|broader\s+terms?)\s+of\s+(?:the\s+)?$|\bstart(?:s|ing)?\s+(?:at|from)\s+$", re.IGNORECASE)
_FROM_AFTER = re.compile(
    r"^\s+(?:is|are)\s+(?:a\s+|an\s+)?(?:kind|type|sort|subtype|part|member|component)s?\s+of\b|"
    r"^\s+(?:a\s+|an\s+)?(?:kind|type|sort|part)s?\s+of\b|^\s+(?:depends?|depend|relies|rely)\s+on\b|"
    r"^\s+(?:produces?|causes?)\b|^\s+(?:is|are)\s+related\s+to\b|"
    r"^\s*(?:은|는|이|가)\s*(?:무엇|어떤\s*것)\s*(?:의|에)\s*(?:종류|일종|일부|의존)|^\s*(?:이|가)\s*(?:의존하는|만드는|생성하는|속한)|"
    r"^\s*(?:의\s*)?(?:바로\s*)?(?:위\s*)?상위",
    re.IGNORECASE,
)


def _asked_side(question: str, names: list[str]) -> str | None:
    """'from' or 'to': where the question puts the concept called any of *names*; None when unsure."""
    sides = set()
    text = question or ""
    for name in names:
        if not name:
            continue
        for match in re.finditer(re.escape(name), text, re.IGNORECASE):
            before, after = text[: match.start()], text[match.end():]
            if _TO_BEFORE.search(before) or _TO_AFTER.search(after):
                sides.add("to")
            if _FROM_BEFORE.search(before) or _FROM_AFTER.search(after):
                sides.add("from")
    return sides.pop() if len(sides) == 1 else None


def _side_of(column: exp.Column) -> tuple[str, bool] | None:
    """``('from' | 'to', is_id)`` for from_term, from_term_id, to_term and to_term_id."""
    match = re.fullmatch(r"(from|to)_term(_id)?", column.name.casefold())
    return (match.group(1), bool(match.group(2))) if match else None


def _literal_names(select: exp.Expression, alias: str | None = None) -> list[str]:
    """String literals *select* compares a name column with (``t.name = 'X'``), of *alias* when given."""
    names = []
    scope_aliases = {alias.casefold()} if alias else set()
    for node in select.find_all(exp.EQ):
        if node.find_ancestor(exp.Select) is not select:
            continue
        column = next((s for s in (node.left, node.right) if isinstance(s, exp.Column)), None)
        value = next((_string_literal(s) for s in (node.left, node.right) if _string_literal(s) is not None), None)
        if column is None or value is None or column.name.casefold() != "name":
            continue
        if not scope_aliases or column.table.casefold() in scope_aliases:
            names.append(value)
    return names


def _bound_anchor(q: Query, scope: Scope, select: exp.Select, alias: str) -> tuple[str, str] | None:
    """``(concept name, side)`` that the read *alias* of term_relations pins to one concept."""
    for node in select.find_all(exp.EQ):
        if node.find_ancestor(exp.Select) is not select or node.find_ancestor(exp.Where, exp.Join) is None:
            continue
        left, right = _unparen(node.left), _unparen(node.right)
        for mine, other in ((left, right), (right, left)):
            if not isinstance(mine, exp.Column) or mine.table.casefold() != alias.casefold():
                continue
            side = _side_of(mine)
            if side is None:
                continue
            if not side[1] and (value := _string_literal(other)) is not None:
                return value, side[0]
            if not side[1] or not isinstance(other, exp.Column):
                continue
            source = scope.sources.get(other.table)
            if isinstance(source, exp.Table) and source.name.casefold() == TERMS and other.name.casefold() == "id":
                names = _literal_names(select, other.table)
                if len(names) == 1:
                    return names[0], side[0]
            elif isinstance(source, Scope):
                cte = select.find_ancestor(exp.CTE)
                if cte is None or cte.this is None:
                    continue
                anchors = [arm for arm in _union_arms(cte.this) if not _reads_table(arm, _cte_name(cte)) and _reads_table(arm, TERMS)]
                names = [n for arm in anchors for n in _literal_names(arm)]
                if len(names) == 1:
                    return names[0], side[0]
    return None


def _union_arms(body: exp.Expression) -> list[exp.Expression]:
    body = _as_select(body)
    if isinstance(body, exp.Union):
        return _union_arms(body.this) + _union_arms(body.expression)
    return [body]


def _other_names(q: Query, name: str) -> list[str]:
    """The concept's synonyms (comma separated in terms.synonyms), so a question in another language finds it."""
    statement = exp.select(exp.column("synonyms")).from_(exp.table_(TERMS)).where(
        exp.EQ(this=exp.column("name"), expression=exp.Literal.string(name))).limit(1)
    rows = _probe_rows(q, statement) or []
    text = str(rows[0][0]) if rows and rows[0] and rows[0][0] else ""
    return [s.strip() for s in re.split(r"[,;\n]", text) if len(s.strip()) >= 2]


def relation_direction(q: Query) -> Iterator[Finding]:
    """'kinds of X' read with X as from_term: the walk goes up instead of down."""
    if not q.knowledge or not q.question or not _catalog_has(q, TERM_RELATIONS, "from_term"):
        return
    for scope, select, alias in _relation_reads(q):
        bound = _bound_anchor(q, scope, select, alias)
        if bound is None:
            continue
        name, side = bound
        asked = _asked_side(q.question, [name, *_other_names(q, name)])
        if asked is None or asked == side:
            continue
        test = exp.EQ(this=exp.column(f"{asked}_term"), expression=exp.Literal.string(name))
        relation = next((v for c in _own_filter_columns(select) if c.table.casefold() == alias.casefold()
                         and c.name.casefold() == "relation" and isinstance(c.parent, exp.EQ)
                         for v in [_string_literal(c.parent.expression if c.parent.this is c else c.parent.this)] if v), None)
        if relation:
            test = exp.and_(test, exp.EQ(this=exp.column("relation"), expression=exp.Literal.string(relation)))
        statement = exp.select(exp.Literal.number(1)).from_(exp.table_(TERM_RELATIONS)).where(test).limit(1)
        if not _probe_rows(q, statement):
            continue  # nothing on the side the question asks for either: no evidence
        logger.info("sql pitfalls: relation_direction: %s bound to %s_term, question asks %s_term", name, side, asked)
        yield Finding(
            "relation_direction",
            f"The question puts {name} on the {asked}_term side of {TERM_RELATIONS}, but this query binds it to "
            f"{alias}.{side}_term (or {side}_term_id), so it walks the relation the wrong way; swap from_term and "
            f"to_term (and their _id columns).",
        )
        return


# Words that ask for reviewed facts only, and the status values that mean a reviewer approved one.
_VERIFIED_Q = re.compile(
    r"\b(?:verified|approved|confirmed|authori[sz]ed|certified|validated|vetted)\b|검증(?:된|받은|\s*된)|승인(?:된|받은)|확인된|인증된|공인된",
    re.IGNORECASE,
)
_APPROVED = ("authorized", "certified", "verified", "approved", "confirmed", "validated", "accepted")
_STATUS_COLUMNS = ("status", "_status")


def _approved_values(q: Query, table: str, column: str) -> list[str]:
    statement = exp.select(exp.column(column)).distinct().from_(exp.table_(table)).limit(32)
    rows = _probe_rows(q, statement) or []
    return [str(r[0]) for r in rows if r and isinstance(r[0], str) and r[0].casefold() in _APPROVED]


def _keeps_only(node: exp.Expression, values: set[str]) -> bool:
    """A status test that keeps rows with one of *values* only (``= 'authorized'``, ``IN ('authorized')``)."""
    if isinstance(node, exp.EQ):
        literal = next((_string_literal(s) for s in (node.left, node.right) if _string_literal(s) is not None), None)
        return literal is not None and literal.casefold() in values
    if isinstance(node, exp.In) and not isinstance(node.parent, exp.Not):
        literals = [_string_literal(v) for v in node.expressions]
        return bool(literals) and all(v is not None and v.casefold() in values for v in literals)
    return False


def unverified_rows(q: Query) -> Iterator[Finding]:
    """The question asks for verified (검증된, 승인된) facts and no condition keeps approved rows only."""
    if not q.knowledge or not q.question or not _VERIFIED_Q.search(q.question):
        return
    approved = {v.casefold() for v in _APPROVED}
    for column in q.find(exp.Column):
        if column.name.casefold() in _STATUS_COLUMNS and isinstance(column.parent, (exp.EQ, exp.In)) and (
                column.find_ancestor(exp.Where, exp.Join, exp.Having) is not None) and _keeps_only(column.parent, approved):
            return  # some status condition already keeps approved rows: the question's 'verified' is met
    for scope, _select in q.selects:
        for alias, source in scope.sources.items():
            if not isinstance(source, exp.Table):
                continue
            table = source.name
            column = next((c for c in _STATUS_COLUMNS if _catalog_has(q, table, c)), None)
            values = _approved_values(q, table, column) if column else []
            if not values:
                continue
            logger.info("sql pitfalls: unverified_rows: %s read without %s = %s", table, column, values[0])
            yield Finding(
                "unverified_rows",
                f"The question asks for verified rows, but no condition keeps {alias}.{column} = '{values[0]}', so "
                f"unverified and disputed {table} rows count too; add {alias}.{column} = '{values[0]}'.",
            )
            return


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
            ref = f"{source.db}.{source.name}" if source.db else source.name
            info = q.history(ref)
            if info is not None and info.retired:
                reads.append(_Read(scope, alias, source, info, position.get(id(source), -1)))
    if not reads:
        return []
    roots = _root_selects(q)
    star = _raw_star(q)
    by_read: dict[tuple[int, str], list[exp.Column]] = {}
    through: set[tuple[str, str]] = set()  # tables whose history columns a CTE or subquery passes up to a filter
    watched = {((r.table.db or "").casefold(), r.info.table.casefold()): r.info for r in reads}
    for scope in q.scopes:
        select = scope.expression
        for column in scope.columns:
            if _projected(column, select) and (id(select) not in roots or star):
                continue
            phys = _trace(scope, column)
            if phys is None:
                continue
            phys_key = ((phys.schema or "").casefold(), phys.table.casefold())
            info = watched.get(phys_key) or (watched.get(("", phys.table.casefold())) if not phys.schema else None)
            if info is None or column.name.casefold() not in info.filters:
                continue
            if isinstance(scope.sources.get(column.table), exp.Table):
                by_read.setdefault((id(scope), column.table.casefold()), []).append(column)
            else:
                through.add(phys_key)
    stale = []
    for read in reads:
        read_key = ((read.table.db or "").casefold(), read.info.table.casefold())
        if read_key in through or ("", read.info.table.casefold()) in through:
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


def _current_condition(alias: str, info: Any, as_of: str | None, dialect: str | None, schema: str = "") -> str:
    def col(name: str) -> str:
        return f"{exp.to_identifier(alias).sql(dialect=dialect)}.{exp.to_identifier(name).sql(dialect=dialect)}"

    status = col(info.status)
    if as_of is None or not (info.valid_from and info.valid_until and info.superseded_by):
        return f"{status} NOT IN ('superseded', 'retracted')"
    stamp = f"'{as_of}'"
    until, by = info.valid_until, info.superseded_by
    table = exp.to_identifier(info.table).sql(dialect=dialect)
    if schema:
        table = f"{exp.to_identifier(schema).sql(dialect=dialect)}.{table}"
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
        conditions[marker] = _current_condition(alias, read.info, as_of, q.dialect, schema=read.table.db or "")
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


# ------------------------------------------------------------------ what the catalog knows about tables
def _forms(table: str) -> tuple[str, str]:
    """``(singular, plural)`` of the thing a table holds, from the last word of its name."""
    word = re.split(r"[^0-9a-z가-힣]+", table.casefold().strip("_"))[-1] or table.casefold()
    if word.endswith("ies") and len(word) > 4:
        one = word[:-3] + "y"
    elif word.endswith(("sses", "xes", "ches", "shes")):
        one = word[:-2]
    elif word.endswith("s") and not word.endswith("ss"):
        one = word[:-1]
    else:
        one = word
    if one.endswith("y") and one[-2:-1] not in ("a", "e", "i", "o", "u"):
        many = one[:-1] + "ies"
    elif one.endswith(("s", "x", "ch", "sh")):
        many = one + "es"
    else:
        many = one + "s"
    return one, many


def _names_thing(text: str, table: str) -> re.Match[str] | None:
    one, many = _forms(table)
    return re.search(rf"\b(?:{re.escape(one)}|{re.escape(many)})\b", text, re.IGNORECASE)


def _table_columns(q: Query, table: str) -> dict[str, dict[str, Any]]:
    return q.tables.get(table.casefold(), {})


def _parents(q: Query, table: str) -> list[tuple[str, str, str]]:
    """``(column, parent table, parent key)`` for each many-to-one link out of *table*."""
    return [
        (r["source_column"], r["target_table"], r["target_column"])
        for r in q.relations
        if r["source_table"].casefold() == table.casefold() and r["target_table"].casefold() != table.casefold()
    ]


def _self_link(q: Query, table: str) -> tuple[str, str] | None:
    """``(parent column, key)`` when *table* points at itself (a category tree, a manager chain)."""
    for r in q.relations:
        if r["source_table"].casefold() == table.casefold() == r["target_table"].casefold():
            return r["source_column"], r["target_column"]
    return None


def _column_meta(q: Query, node: exp.Expression) -> dict[str, Any] | None:
    """The stored column behind *node* in its own SELECT, through CTEs and subqueries."""
    scope = q.own_scope(node)
    if scope is None or not isinstance(node, exp.Column):
        return None
    found = _origin(scope, node)
    return q.meta(*found) if found else None


def _has_nulls(col: dict[str, Any]) -> float | None:
    """The NULL share a column showed, or 0.0 for an unprofiled (PII) column that allows NULL."""
    share = _null_share(col)
    if share:
        return share
    if share is None and col.get("pii") and col.get("is_nullable") not in (0, False):
        return 0.0
    return None


def _is_fraction(col: dict[str, Any] | None) -> bool:
    low, high = _number((col or {}).get("min_value")), _number((col or {}).get("max_value"))
    return low is not None and high is not None and 0 <= low and 0 < high <= 1 and _coarse_type(col.get("data_type")) == "DOUBLE"


def _date_notation(col: dict[str, Any] | None) -> str:
    notation = (col or {}).get("format") or ""
    return notation if "YYYY" in notation and "MM" in notation else ""


# ------------------------------------------------------------------ text and numbers in SQLite
_TEXT_WIDTH = {"Y": 4, "m": 2, "d": 2, "H": 2, "M": 2, "S": 2, "j": 3, "w": 1, "y": 2}


def _text_width(subject: exp.Expression) -> int | None:
    """How many characters a text function prints, when the SQL fixes it."""
    if isinstance(subject, exp.TimeToStr):
        fmt = subject.args.get("format")
        codes = re.fullmatch(r"%([A-Za-z])", str(fmt.this)) if isinstance(fmt, exp.Literal) else None
        return _TEXT_WIDTH.get(codes.group(1)) if codes else None
    length = _literal(subject.args.get("length"))
    return int(length) if isinstance(length, float) else None


def text_vs_number(q: Query) -> Iterator[Finding]:
    """SQLite never finds the text that strftime or substr returns equal to a number."""
    if (q.dialect or "").lower() != "sqlite":
        return
    for node in q.find(exp.EQ, exp.NEQ, *RANGES, exp.In):
        pairs = [(node.this, list(node.expressions))] if isinstance(node, exp.In) else [
            (node.left, [node.right]), (node.right, [node.left])]
        for subject, others in pairs:
            subject = _unparen(subject)
            if not isinstance(subject, (exp.TimeToStr, exp.Substring)):
                continue
            numbers = [o for o in others if isinstance(_literal(o), float)]
            if not numbers:
                continue
            value = _literal(numbers[0])
            width = _text_width(subject) or 1
            text = str(int(value)).zfill(width) if value == int(value) else str(value)
            yield Finding(
                "text_vs_number",
                f"{q.sql(subject)} returns text, and SQLite never finds text equal to the number "
                f"{q.sql(numbers[0])}, so {q.sql(node)} keeps no row (or every row). Compare with the text "
                f"'{text}' instead, or CAST({q.sql(subject)} AS INTEGER).",
            )


def date_function_on_text(q: Query) -> Iterator[Finding]:
    """SQLite's date functions read only ISO dates: on MM/DD/YYYY text they return NULL."""
    if (q.dialect or "").lower() != "sqlite":
        return
    seen: set[str] = set()
    for node in q.find(exp.TimeToStr, exp.Date, exp.TsOrDsToDate, exp.TsOrDsToTimestamp, exp.Anonymous):
        if isinstance(node, exp.Anonymous):
            if str(node.this).casefold() not in ("date", "datetime", "julianday", "strftime", "unixepoch", "time"):
                continue
            args = list(node.expressions)
            subject = _unparen(args[1] if str(node.this).casefold() == "strftime" and len(args) > 1 else args[0]) if args else None
        else:
            subject = _unparen(node.this)
            while isinstance(subject, (exp.TsOrDsToTimestamp, exp.TsOrDsToDate)):
                subject = _unparen(subject.this)
        if not isinstance(subject, exp.Column) or q.sql(subject) in seen:
            continue
        col = _column_meta(q, subject)
        notation = _date_notation(col)
        if not notation or notation.startswith("YYYY-MM") or not _stored_as_text(q, col):
            continue
        seen.add(q.sql(subject))
        outer = node
        while isinstance(outer.parent, (exp.TimeToStr, exp.Date, exp.TsOrDsToDate, exp.TsOrDsToTimestamp)):
            outer = outer.parent
        yield Finding(
            "date_function_on_text",
            f"{q.sql(outer)} is NULL on every row: {_name(col)} stores dates as {notation}, which SQLite's date "
            f"functions do not read. Rebuild an ISO date first, {_iso_rebuild(q.sql(subject), notation)}, and apply "
            f"the function to that.",
        )


def _iso_rebuild(column: str, notation: str) -> str:
    parts = [f"substr({column}, {notation.index(token) + 1}, {len(token)})" for token in ("YYYY", "MM", "DD") if token in notation]
    return " || '-' || ".join(parts)


def text_date_arithmetic(q: Query) -> Iterator[Finding]:
    """Subtracting dates stored as text subtracts their leading numbers: the years."""
    for node in q.find(exp.Sub):
        sides = [_unparen(node.left), _unparen(node.right)]
        metas = [_column_meta(q, s) if isinstance(s, exp.Column) else None for s in sides]
        dated = [m for m, s in zip(metas, sides) if m and _date_notation(m) and _stored_as_text(q, m)]
        dated += [s for s in sides if isinstance(_literal(s), str) and _ISO_DATE.fullmatch(_literal(s))]
        if len(dated) < 2:
            continue
        left, right = (q.sql(s) for s in sides)
        yield Finding(
            "text_date_arithmetic",
            f"{q.sql(node)} subtracts dates stored as text, which reads only their leading years, so the result is "
            f"a whole number of years. For days, write julianday({left}) - julianday({right}).",
        )


_WEEKDAYS = ("sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday")


def weekday_code(q: Query) -> Iterator[Finding]:
    """strftime('%w') counts from Sunday = 0."""
    named = [i for i, day in enumerate(_WEEKDAYS) if re.search(rf"\b{day}s?\b", q.question, re.IGNORECASE)]
    if len(named) != 1 or (q.dialect or "").lower() != "sqlite":
        return
    for node in q.find(exp.EQ):
        for subject, other in ((node.left, node.right), (node.right, node.left)):
            subject = _unparen(subject)
            fmt = subject.args.get("format") if isinstance(subject, exp.TimeToStr) else None
            value = _literal(other)
            if not isinstance(fmt, exp.Literal) or str(fmt.this) != "%w" or value is None:
                continue
            if str(value).split(".")[0] != str(named[0]):
                day = _WEEKDAYS[named[0]].capitalize()
                yield Finding(
                    "weekday_code",
                    f"{q.sql(subject)} numbers the days from Sunday = '0' to Saturday = '6', so {day} is "
                    f"'{named[0]}', not {q.sql(other)}. Write {q.sql(subject)} = '{named[0]}'.",
                )


# ------------------------------------------------------------------ grouping and NULLs
def bare_column(q: Query) -> Iterator[Finding]:
    """A column neither grouped nor aggregated takes its value from any row of the group."""
    for scope, select in q.selects:
        groups = _group_expressions(select)
        if not groups or not _own_aggregates(select):
            continue
        extremes = [a for a in _own_aggregates(select) if isinstance(a, (exp.Max, exp.Min))]
        if (q.dialect or "").lower() == "sqlite" and len(extremes) == 1:
            continue  # SQLite takes the other columns from the row that holds the MIN or MAX
        grouped = {q.sql(g) for g in groups}
        keyed: dict[str, set[str]] = {}
        for g in groups:
            if isinstance(g, exp.Column):
                keyed.setdefault(g.table, set()).add(g.name.casefold())
        for term in _predicates(select):  # a.k = b.k: grouping by one groups by the other
            if isinstance(term, exp.EQ) and isinstance(term.left, exp.Column) and isinstance(term.right, exp.Column):
                for one, other in ((term.left, term.right), (term.right, term.left)):
                    if q.sql(one) in grouped:
                        keyed.setdefault(other.table, set()).add(other.name.casefold())
        for projection in select.expressions:
            column = _unparen(projection.unalias())
            if not isinstance(column, exp.Column) or q.sql(column) in grouped:
                continue
            col = q.meta(scope, column)
            if col is None:
                continue
            mine = keyed.get(column.table, set())
            key = _key_columns(col)
            unique = {c.casefold() for c in mine if (m := _table_columns(q, col["table_name"]).get(c)) and m.get("is_unique")}
            if (key and key <= mine) or unique:
                continue
            yield Finding(
                "bare_column",
                f"{q.sql(column)} is neither in GROUP BY nor inside an aggregate, so each group shows it from an "
                f"arbitrary row. Aggregate it, for example MIN({q.sql(column)}), or add it to GROUP BY.",
            )


_CONCAT_NULL = frozenset({"sqlite", "postgres", "duckdb", "snowflake", "trino", "presto", "redshift", "bigquery"})


def null_concatenation(q: Query) -> Iterator[Finding]:
    """``a || b`` is NULL as soon as one part is NULL."""
    if (q.dialect or "").lower() not in _CONCAT_NULL:
        return
    seen: set[str] = set()
    for node in q.find(exp.DPipe):
        if isinstance(node.parent, exp.DPipe):
            continue
        select = node.find_ancestor(exp.Select)
        tested = {q.sql(i.this) for i in select.find_all(exp.Is)} if select is not None else set()
        for part in node.find_all(exp.Column):
            holder = part.parent.parent if isinstance(part.parent, exp.Paren) else part.parent
            if not isinstance(holder, exp.DPipe) or q.sql(part) in seen or q.sql(part) in tested:
                continue  # COALESCE(x, '') and other wrappers decide what a NULL becomes
            col = _column_meta(q, part)
            share = _has_nulls(col) if col else None
            if share is None:
                continue
            seen.add(q.sql(part))
            extent = f"in {_percent(share)} of the rows" if share else "(the column allows it)"
            yield Finding(
                "null_concatenation",
                f"{_name(col)} is NULL {extent}, and || with a NULL turns the whole text into NULL. Wrap it: "
                f"COALESCE({q.sql(part)}, '').",
            )


def average_null_as_zero(q: Query) -> Iterator[Finding]:
    """AVG(COALESCE(x, 0)) counts every missing value as a zero."""
    if re.search(r"\bas\s+(?:0|zero)\b|\bzero\b|\bmissing\b|\bunrated\b|\bincluding\b", q.question, re.IGNORECASE):
        return
    for agg in q.find(exp.Avg):
        inner = _unparen(agg.this)
        if not isinstance(inner, exp.Coalesce) or not isinstance(_unparen(inner.this), exp.Column):
            continue
        if not any(_literal(e) == 0 for e in inner.expressions):
            continue
        col = _column_meta(q, _unparen(inner.this))
        share = _has_nulls(col) if col else None
        if not share:
            continue
        yield Finding(
            "average_null_as_zero",
            f"{q.sql(agg)} counts the {_percent(share)} of rows where {_name(col)} is NULL as 0, which pulls the "
            f"average down. Write AVG({q.sql(inner.this)}): AVG skips NULLs.",
        )


def count_case_else(q: Query) -> Iterator[Finding]:
    """COUNT(CASE ... ELSE 0 END) counts the ELSE rows too: COUNT skips NULL only."""
    for agg in q.find(exp.Count):
        inner = _unparen(agg.this)
        other = inner.args.get("default") if isinstance(inner, exp.Case) else inner.args.get("false") if isinstance(inner, exp.If) else None
        if other is None or isinstance(_unparen(other), exp.Null) or agg.args.get("distinct"):
            continue
        yield Finding(
            "count_case_else",
            f"{q.sql(agg)} counts every row, because COUNT skips only NULL and {q.sql(other)} is not NULL. Drop the "
            f"ELSE so the other rows give NULL, or write SUM(CASE WHEN ... THEN 1 ELSE 0 END).",
        )


def per_row_rounding(q: Query) -> Iterator[Finding]:
    """SUM(ROUND(x)) rounds every row to a whole number before adding."""
    for agg in q.find(exp.Sum):
        inner = _unparen(agg.this)
        if not isinstance(inner, exp.Round) or _literal(inner.args.get("decimals")) not in (None, 0):
            continue
        fractional = isinstance(_unparen(inner.this), (exp.Mul, exp.Div)) or any(
            _coarse_type((_column_meta(q, c) or {}).get("data_type")) == "DOUBLE" for c in inner.find_all(exp.Column))
        if fractional:
            yield Finding(
                "per_row_rounding",
                f"{q.sql(agg)} rounds every row to a whole number before adding, so the rounding errors pile up. "
                f"Round the total once: ROUND(SUM({q.sql(inner.this)}), 2).",
            )


# ------------------------------------------------------------------ date ranges
def _iso_day(value: Any) -> datetime | None:
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return datetime.strptime(value, "%Y-%m-%d")
        except ValueError:
            return None
    return None


def _month_end(day: datetime) -> datetime:
    following = day.replace(day=28) + timedelta(days=4)
    return following - timedelta(days=following.day)


def _bounds(select: exp.Select) -> dict[str, dict[str, list[tuple[exp.Expression, exp.Expression, bool]]]]:
    """Per column: ``low``/``high`` ``(condition, literal, inclusive)`` of the top-level AND of WHERE and ON."""
    out: dict[str, dict[str, list[tuple[exp.Expression, exp.Expression, bool]]]] = {}
    for term in _predicates(select):
        found: list[tuple[exp.Expression, str, exp.Expression, bool]] = []
        if isinstance(term, exp.Between):
            found = [(term.this, "low", term.args["low"], True), (term.this, "high", term.args["high"], True)]
        elif isinstance(term, RANGES):
            left, right = _unparen(term.left), _unparen(term.right)
            flip = _literal(left) is not None and _literal(right) is None
            subject, value = (right, left) if flip else (left, right)
            upward = isinstance(term, (exp.GT, exp.GTE)) != flip
            found = [(subject, "low" if upward else "high", value, isinstance(term, (exp.GTE, exp.LTE)))]
        for subject, side, value, inclusive in found:
            subject = _unparen(subject)
            if isinstance(subject, exp.Column) and isinstance(_literal(value), str):
                out.setdefault(subject.sql(), {}).setdefault(side, []).append((term, value, inclusive))
    return out


def month_end_cut_off(q: Query) -> Iterator[Finding]:
    """A range meant to cover whole months that stops a day short, or at midnight of a timestamp."""
    for scope, select in q.selects:
        for subject, sides in _bounds(select).items():
            column = next((c for c in _own(select, exp.Column) if c.sql() == subject), None)
            col = q.meta(scope, column) if column is not None else None
            notation = _date_notation(col)
            if not notation.startswith("YYYY-MM-DD"):
                continue
            lows = [d for _t, v, _i in sides.get("low", []) if (d := _iso_day(_literal(v)))]
            starts_a_month = any(d.day == 1 for d in lows)
            for term, value, inclusive in sides.get("high", []):
                day = _iso_day(_literal(value))
                if day is None:
                    continue
                end, cond = _month_end(day), q.sql(term)
                following = (end + timedelta(days=1)).strftime("%Y-%m-%d")
                if inclusive and "HH" in notation:
                    yield Finding(
                        "month_end_cut_off",
                        f"{_name(col)} holds times ({notation}), so {cond} stops at midnight of "
                        f"{day:%Y-%m-%d} and drops the rest of that day. Write {q.sql(column)} < "
                        f"'{(day + timedelta(days=1)):%Y-%m-%d}' instead.",
                    )
                elif not starts_a_month:
                    continue
                elif not inclusive and day == end:
                    yield Finding(
                        "month_end_cut_off",
                        f"{cond} leaves out {day:%Y-%m-%d}, the last day of the month. For the whole month write "
                        f"{q.sql(column)} < '{following}'.",
                    )
                elif inclusive and 28 <= day.day < end.day:
                    yield Finding(
                        "month_end_cut_off",
                        f"{cond} stops at {day:%Y-%m-%d}, but that month ends on {end:%Y-%m-%d}. For the whole month "
                        f"write {q.sql(column)} < '{following}'.",
                    )


def _stem(name: str) -> str:
    return re.split(r"[^0-9a-z]+", name.casefold().strip("_"))[0][:5]


def range_across_columns(q: Query) -> Iterator[Finding]:
    """A range that starts on one date column and ends on another keeps rows by neither."""
    asked = {w[:5] for w in re.findall(r"[a-z]+", q.question.casefold()) if len(w) > 3}
    if not asked:
        return
    for scope, select in q.selects:
        bounds = _bounds(select)
        lows = [s for s, sides in bounds.items() if "low" in sides and "high" not in sides]
        highs = [s for s, sides in bounds.items() if "high" in sides and "low" not in sides]
        if len(lows) != 1 or len(highs) != 1:
            continue
        columns = {c.sql(): c for c in _own(select, exp.Column)}
        low, high = columns.get(lows[0]), columns.get(highs[0])
        metas = [q.meta(scope, c) for c in (low, high)]
        if None in metas or not all(_date_notation(m) for m in metas) or metas[0]["table_id"] != metas[1]["table_id"]:
            continue
        if _stem(low.name) not in asked or _stem(high.name) in asked:
            continue
        start = q.sql(bounds[lows[0]]["low"][0][1])
        end = q.sql(bounds[highs[0]]["high"][0][1])
        yield Finding(
            "range_across_columns",
            f"The range starts on {q.sql(low)} but ends on {q.sql(high)}, two different dates, and the question asks "
            f"about {low.name} only. Bound one column on both sides: {q.sql(low)} >= {start} AND {q.sql(low)} < {end}.",
        )


_ZONES = {
    "kst": 9, "seoul": 9, "korea": 9, "korean": 9, "jst": 9, "tokyo": 9, "japan": 9, "sgt": 8, "singapore": 8,
    "cst": 8, "beijing": 8, "shanghai": 8, "ist": 5.5, "india": 5.5, "cet": 1, "berlin": 1, "paris": 1,
    "cest": 2, "est": -5, "edt": -4, "new york": -5, "eastern": -5, "pst": -8, "pdt": -7, "pacific": -8,
    "los angeles": -8, "aest": 10, "sydney": 10,
}
_ZONE = re.compile(
    r"\b(?:utc|gmt)\s*([+-]\s*\d{1,2}(?:[:.]\d{2})?)|\b(" + "|".join(sorted(_ZONES, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)
_SHIFTED = re.compile(r"[+-]\s*\d+(?:\.\d+)?\s*(?:hours?|minutes?)|localtime|utc", re.IGNORECASE)


def time_zone_day(q: Query) -> Iterator[Finding]:
    """The question asks for days in a time zone, and the SQL cuts them in the stored time."""
    asked = _ZONE.search(q.question)
    if asked is None:
        return
    if asked.group(1):
        sign, number = asked.group(1).replace(" ", "")[0], asked.group(1).replace(" ", "")[1:].replace(":", ".")
        hours = float(number) * (-1 if sign == "-" else 1)
        zone = asked.group(0)
    else:
        name = asked.group(2).casefold()
        abbreviation = asked.group(2).isupper() and len(name) <= 4
        if not abbreviation and not re.search(r"\btime\b|시간|시각", q.question, re.IGNORECASE):
            return  # 'Korean customers' names a place, 'Seoul time' a zone
        hours, zone = _ZONES[name], asked.group(2)
    if not hours or any(True for _ in q.find(exp.AtTimeZone, exp.ConvertTimezone)):
        return
    if any(_SHIFTED.search(str(lit.this)) for lit in q.find(exp.Literal) if lit.is_string):
        return
    for column in q.find(exp.Column):
        col = _column_meta(q, column)
        if "HH" not in _date_notation(col):
            continue
        shift = f"{'+' if hours > 0 else '-'}{abs(hours):g} hours"
        yield Finding(
            "time_zone_day",
            f"The question asks for {zone} time, but the SQL cuts days by the time stored in {_name(col)}, with no "
            f"shift. Shift it first, for example date({q.sql(column)}, '{shift}') in SQLite or AT TIME ZONE elsewhere.",
        )
        return


# ------------------------------------------------------------------ joins
def inner_after_outer_join(q: Query) -> Iterator[Finding]:
    """``a LEFT JOIN b ... JOIN c ON c.x = b.y`` drops again the rows the LEFT JOIN kept."""
    for scope, select in q.selects:
        kept: set[str] = set()
        first = _from_sources(select)[:1]
        for join in select.args.get("joins") or []:
            side, kind = (join.side or "").upper(), (join.kind or "").upper()
            name = join.this.alias_or_name
            on = join.args.get("on")
            if side == "LEFT":
                kept.add(name)
                continue
            if side or kind in ("CROSS", "OUTER") or on is None or not kept:
                continue
            hits = [c for c in on.find_all(exp.Column) if c.table in kept and not _wrapped(c, on)]
            if hits:
                base = _source_name(scope, first[0]) if first else "first table's"
                yield Finding(
                    "inner_after_outer_join",
                    f"The inner JOIN {_source_name(scope, name)} matches on {q.sql(hits[0])}, which is NULL for the "
                    f"{base} rows the LEFT JOIN {_source_name(scope, hits[0].table)} kept without a match, so those rows "
                    f"are dropped again. Make it a LEFT JOIN as well.",
                )


_KEEPS_EMPTY = re.compile(
    r"\b(?:includ\w*|even|also|incl\.?)\b[^.?]*\b(?:none|no|zero|without|never|empty)\b|\bwith\s+(?:none|no\s+\w+|zero)\b",
    re.IGNORECASE,
)


def inner_join_drops_rows(q: Query) -> Iterator[Finding]:
    """The question keeps rows with nothing matched, and an inner join drops them."""
    if not _KEEPS_EMPTY.search(q.question):
        return
    if any((j.side or "") for j in q.find(exp.Join)) or next(q.find(exp.Exists, exp.SetOperation), None) is not None:
        return
    for scope, select in q.selects:
        joins = [j for j in select.args.get("joins") or [] if j.args.get("on") is not None]
        sources = _from_sources(select)
        if not joins or not sources or not _own_aggregates(select):
            continue
        base = scope.sources.get(sources[0])
        if not isinstance(base, exp.Table) or not _names_thing(q.question, base.name):
            continue
        other = _source_name(scope, joins[0].this.alias_or_name)
        yield Finding(
            "inner_join_drops_rows",
            f"The question keeps the {base.name} with nothing matched, but the inner JOIN {other} drops every "
            f"{base.name} row without a match. Write {base.name} LEFT JOIN {other}, and count a column of {other} "
            f"instead of *.",
        )
        return


def self_join_pairs(q: Query) -> Iterator[Finding]:
    """``a.id <> b.id`` in a self-join keeps every pair twice, once in each order."""
    for scope, select in q.selects:
        tables = {n: s for n, s in scope.sources.items() if isinstance(s, exp.Table)}
        counted = any(isinstance(a, exp.Count) and not a.args.get("distinct") and not isinstance(a.this, exp.Distinct)
                      for a in _own_aggregates(select))
        if not (counted or re.search(r"\bpairs?\b", q.question, re.IGNORECASE)):
            continue
        for term in _predicates(select):
            if not isinstance(term, exp.NEQ) or not all(isinstance(s, exp.Column) for s in (term.left, term.right)):
                continue
            a, b = term.left, term.right
            ta, tb = tables.get(a.table), tables.get(b.table)
            if ta is None or tb is None or a.table == b.table or ta.name != tb.name or a.name != b.name:
                continue
            col = q.meta(scope, a)
            if col is None or not (_is_single_key(col) or col.get("is_unique")):
                continue
            yield Finding(
                "self_join_pairs",
                f"{q.sql(term)} keeps both ({a.table}, {b.table}) and ({b.table}, {a.table}), so every pair appears "
                f"twice. Write {q.sql(a)} < {q.sql(b)} to keep each pair once.",
            )


def union_column_order(q: Query) -> Iterator[Finding]:
    """A UNION whose SELECTs list a number and a text in the same position."""
    for union in q.find(exp.SetOperation):
        if isinstance(union.parent, exp.SetOperation):
            continue
        leaves = [s for s in union.find_all(exp.Select) if isinstance(s.parent, exp.SetOperation)]
        kinds: list[list[tuple[str, dict[str, Any]] | None]] = []
        for leaf in leaves:
            scope = q.scope_of.get(id(leaf))
            row = []
            for projection in leaf.expressions:
                col = q.meta(scope, _unparen(projection.unalias())) if scope is not None else None
                kind = _coarse_type(col.get("data_type")) if col else None
                row.append((("number" if kind in ("BIGINT", "DOUBLE") else "text" if kind == "TEXT" else ""), col) if col else None)
            kinds.append(row)
        for i in range(min((len(r) for r in kinds), default=0)):
            seen = {r[i][0]: r[i][1] for r in kinds if r[i] and r[i][0]}
            if {"number", "text"} <= set(seen):
                yield Finding(
                    "union_column_order",
                    f"Column {i + 1} of the UNION is {_name(seen['number'])}, a number, in one SELECT and "
                    f"{_name(seen['text'])}, a text, in another: the SELECTs list their columns in different orders. "
                    f"List the columns in the same order in every SELECT.",
                )
                break


# ------------------------------------------------------------------ hierarchies
_SUBTREE = re.compile(r"\b(?:includ\w*|sub\w*|under|below|beneath|within|descendants?|children|child|nested|tree|all\s+levels|indirect\w*)\b|하위|포함", re.IGNORECASE)
_INDIRECT = re.compile(r"\b(?:indirect\w*|descendants?|all\s+levels|whole\s+(?:tree|chain|team)|recursive\w*|transitive\w*)\b|하위\s*전체|간접", re.IGNORECASE)


def subtree_filter(q: Query) -> Iterator[Finding]:
    """``x.category_id = 1`` reads one node of a tree, not the subcategories below it."""
    if q.probe is None:
        return
    for node in q.find(exp.EQ):
        column, value = _unparen(node.left), _unparen(node.right)
        if not isinstance(column, exp.Column):
            column, value = value, column
        literal = _literal(value)
        col = _column_meta(q, column) if isinstance(column, exp.Column) else None
        if col is None or literal is None:
            continue
        link = _self_link(q, col["table_name"])
        if link and link[0].casefold() == col["name"].casefold() and _INDIRECT.search(q.question):
            table, up, key = col["table_name"], link[0], link[1]
            shown = q.sql(value)
            yield Finding(
                "subtree_filter",
                f"{q.sql(node)} finds the rows one level below {shown} only, and the question asks for every level. "
                f"Walk the tree: WITH RECURSIVE sub(id) AS (SELECT {key} FROM {table} WHERE {up} = {shown} UNION ALL "
                f"SELECT {table}.{key} FROM {table} JOIN sub ON {table}.{up} = sub.id) SELECT ... FROM sub.",
            )
            continue
        for source, parent, key in _parents(q, col["table_name"]):
            if source.casefold() != col["name"].casefold():
                continue
            link = _self_link(q, parent)
            if link is None:
                continue
            up = link[0]
            children = _probe_rows(q, exp.select(exp.column(key)).from_(exp.table_(parent)).where(
                exp.EQ(this=exp.column(up), expression=value.copy())).limit(3))
            if not children:
                continue
            direct = None if _SUBTREE.search(q.question) else _probe_rows(q, exp.select(exp.Literal.number(1)).from_(
                exp.table_(col["table_name"])).where(exp.EQ(this=exp.column(col["name"]), expression=value.copy())).limit(1))
            if direct:
                continue
            shown = q.sql(value)
            yield Finding(
                "subtree_filter",
                f"{parent} row {shown} has children through {parent}.{up}, and {q.sql(node)} reads only the rows "
                f"attached to {shown} itself. Include the subtree: WITH RECURSIVE sub(id) AS (SELECT {shown} UNION ALL "
                f"SELECT {parent}.{key} FROM {parent} JOIN sub ON {parent}.{up} = sub.id) ... WHERE "
                f"{q.sql(column)} IN (SELECT id FROM sub).",
            )


# ------------------------------------------------------------------ columns that already hold the answer
_DERIVED: dict[tuple[str, Any], list[tuple[str, tuple[str, str], str | None]]] = {}
_DERIVED_ROWS = 200


def _derived(q: Query, table: str) -> list[tuple[str, tuple[str, str], str | None]]:
    """``(total, (factor, factor), discount or None)``: a column equal to a product of others in every sampled row."""
    columns = [
        m for m in _table_columns(q, table).values()
        if _coarse_type(m.get("data_type")) in ("BIGINT", "DOUBLE") and not _in_primary_key(m)
        and not re.search(r"(?:^|_)id$", m["name"], re.IGNORECASE)
    ]
    if len(columns) < 3 or len(columns) > 8 or q.probe is None:
        return []
    key = (columns[0]["table_id"], columns[0].get("table_rows"))
    if key in _DERIVED:
        return _DERIVED[key]
    names = [m["name"] for m in columns]
    rows = _probe_rows(q, exp.select(*[exp.column(n) for n in names]).from_(exp.table_(table)).limit(_DERIVED_ROWS)) or []
    rows = [r for r in rows if all(isinstance(v, (int, float)) for v in r)]
    found: list[tuple[str, tuple[str, str], str | None]] = []
    if len(rows) >= 20:
        fractions = [i for i, m in enumerate(columns) if _is_fraction(m)]
        for t in range(len(names)):
            if not any(r[t] for r in rows):
                continue
            others = [i for i in range(len(names)) if i != t]
            for x in others:
                for y in others:
                    if y <= x:
                        continue
                    for d in [None, *[f for f in fractions if f not in (t, x, y)]]:
                        if all(abs(r[t] - r[x] * r[y] * (1 - (r[d] if d is not None else 0))) <= 0.011 + 1e-6 * abs(r[t]) for r in rows):
                            found.append((names[t], (names[x], names[y]), names[d] if d is not None else None))
    if len(_DERIVED) > 256:
        _DERIVED.clear()
    _DERIVED[key] = found
    if found:
        logger.info("derived columns of %s: %s", table, ", ".join(f[0] for f in found))
    return found


def _mul_factors(node: exp.Expression) -> list[exp.Expression]:
    node = _unparen(node)
    return _mul_factors(node.left) + _mul_factors(node.right) if isinstance(node, exp.Mul) else [node]


def derived_column(q: Query) -> Iterator[Finding]:
    """A total the table already computes, multiplied again by one of its parts; or a catalog price
    multiplied where the row keeps its own."""
    for node in q.find(exp.Mul):
        if isinstance(node.parent, exp.Mul) or (isinstance(node.parent, exp.Paren) and isinstance(node.parent.parent, exp.Mul)):
            continue
        factors = _mul_factors(node)
        metas = [(f, _column_meta(q, f) if isinstance(f, exp.Column) else None) for f in factors]
        named = [(f, m) for f, m in metas if m]
        tables = {m["table_name"].casefold() for _f, m in named}
        for f, m in named:
            for total, parts, discount in _derived(q, m["table_name"]):
                if m["name"].casefold() != total.casefold():
                    continue
                used = {o["name"].casefold() for g, o in named if g is not f and o["table_id"] == m["table_id"]}
                used |= {c.name.casefold() for g in factors if not isinstance(g, exp.Column) for c in g.find_all(exp.Column)}
                again = used & {p.casefold() for p in (*parts, discount) if p}
                if again:
                    formula = " × ".join(parts) + (f" × (1 − {discount})" if discount else "")
                    yield Finding(
                        "derived_column",
                        f"{_name(m)} already equals {formula} in every sampled row, so {q.sql(node)} applies "
                        f"{sorted(again)[0]} a second time. Use {q.sql(f)} as it is.",
                    )
        if len(tables) < 2:
            continue
        for f, m in named:
            for g, other in named:
                if other["table_id"] == m["table_id"]:
                    continue
                own = _table_columns(q, other["table_name"]).get(m["name"].casefold())
                if own is None or not _is_number_column(own):
                    continue
                total = next((t for t, parts, _d in _derived(q, other["table_name"]) if m["name"].casefold() in
                              {p.casefold() for p in parts}), None)
                instead = f"{g.table}.{own['name']}" + (f", or {g.table}.{total} for the amount after discount" if total else "")
                yield Finding(
                    "catalog_price",
                    f"{q.sql(node)} takes {_name(m)} from {m['table_name']}, but {other['table_name']} keeps its own "
                    f"{own['name']} on each row, the value that applied there. Use {instead}.",
                )
                return


# ------------------------------------------------------------------ what the question asks for
def _first_count_noun(question: str) -> list[str]:
    hit = re.search(r"\b(?:how\s+many|number\s+of|count\s+(?:of\s+)?(?:the\s+)?)((?:\s*[a-z]+){1,3})", question, re.IGNORECASE)
    words = re.findall(r"[a-z]+", hit.group(1).casefold()) if hit else []
    return [w for w in words if w not in ("distinct", "unique", "different", "separate", "individual")][:1]


def count_without_distinct(q: Query) -> Iterator[Finding]:
    """'How many customers' counted as COUNT(customer_id) over orders counts orders."""
    nouns = _first_count_noun(q.question)
    if not nouns or re.search(r"\b(?:times|rows|records|entries|lines)\b", " ".join(nouns)):
        return
    for _scope, select in q.selects:
        for agg in _own(select, exp.Count):
            column = _unparen(agg.this) if agg.this is not None else None
            if agg.args.get("distinct") or isinstance(column, exp.Distinct) or not isinstance(column, exp.Column):
                continue
            col = _column_meta(q, column)
            if col is None or col.get("is_unique") or _in_primary_key(col):
                continue
            parents = [p for s, p, _k in _parents(q, col["table_name"]) if s.casefold() == col["name"].casefold()]
            if not any(_forms(p)[0] in nouns or _forms(p)[1] in nouns for p in parents):
                continue
            if _forms(col["table_name"])[0] in nouns or _forms(col["table_name"])[1] in nouns:
                continue
            yield Finding(
                "count_without_distinct",
                f"The question counts {parents[0]}, but {q.sql(agg)} counts {col['table_name']} rows, so one "
                f"{_forms(parents[0])[0]} with several of them counts once per row. Write COUNT(DISTINCT {q.sql(column)}).",
            )


def _read_tables(q: Query) -> set[str]:
    return {t.name.casefold() for t in q.find(exp.Table) if t.name}


_NEGATING = re.compile(r"\b(?:exclud\w*|except|without|not|non|other\s+than|besides)\s+(?:the\s+|any\s+)?$", re.IGNORECASE)


def missing_filter(q: Query) -> Iterator[Finding]:
    """The question names a value of a column ('delivered orders') that the SQL never filters on."""
    if not q.question or not q.columns:
        return
    tables = _read_tables(q)
    near = set(tables)
    for r in q.relations:
        if r["source_table"].casefold() in tables:
            near.add(r["target_table"].casefold())
    literals = {str(lit.this).casefold() for lit in q.find(exp.Literal) if lit.is_string}
    read = {(m["table_name"].casefold(), m["name"].casefold()) for c in q.find(exp.Column) if (m := _column_meta(q, c))}
    stems = {_stem(name) for _t, name in read}
    for table in sorted(near):
        for col in _table_columns(q, table).values():
            if not col.get("value_set_complete") or not is_text_type(col.get("data_type")) or col.get("pii"):
                continue
            if (table, col["name"].casefold()) in read:
                continue
            values = col.get("sample_values") or []
            if isinstance(values, str):
                try:
                    values = json.loads(values)
                except ValueError:
                    continue
            one, many = _forms(col["table_name"])
            for value in values:
                if not isinstance(value, str) or len(value) < 3 or value.casefold() in literals:
                    continue
                hit = re.search(rf"\b{re.escape(value)}\s+(?:{one}|{many})\b(?!\s*#?\d)", q.question, re.IGNORECASE)
                if hit is None or value.casefold()[:5] in stems:
                    continue  # 'cancelled' answered through cancelled_on
                if re.search(r"\b(?:who|that|which|has|have|had|was|were|is|are)\s+$", q.question[: hit.start()], re.IGNORECASE):
                    continue  # 'who placed order 5': a verb, not a status
                negated = _NEGATING.search(q.question[: hit.start()]) is not None
                test = f"{col['name']} {'<>' if negated else '='} '{value}'"
                yield Finding(
                    "missing_filter",
                    f"The question asks about {hit.group(0).lower()}, and '{value}' is a value of {_name(col)}, but the "
                    f"SQL never filters on that column. Add {test}"
                    + (f", joining {col['table_name']}." if table not in tables else "."),
                )
                return


_LIST_CAP = 12
_LIST_MIN = 3
_QUOTED = {"'", '"', "‘", "’", "“", "”"}
_MISSING_COLUMN = re.compile(r"is a value of ([^,]+),")


def _hangul_syllable(char: str) -> bool:
    code = ord(char)
    return 0xAC00 <= code <= 0xD7A3 or 0x1100 <= code <= 0x11FF or 0x3130 <= code <= 0x318F


def _question_names_column(question: str, column: str) -> bool:
    """The column's own words appear as a phrase, not one piece of a longer name."""
    raw = [part for part in re.split(r"[^0-9A-Za-z가-힣]+", column) if part]
    parts = [part for part in raw if len(part) >= _LIST_MIN]
    if not parts or (len(raw) > 1 and len(parts) == 1):
        return False
    phrase = r"(?<![A-Za-z0-9])" + r"[\s_]+".join(re.escape(part) for part in parts) + r"(?![A-Za-z0-9])"
    return re.search(phrase, question, re.IGNORECASE) is not None


def _stated_value(question: str, spelling: str, column: str) -> bool:
    """A whole token the question uses for this column: a particle, quotes, or the column's name."""
    pattern = rf"(?<![A-Za-z0-9]){re.escape(spelling)}(?![A-Za-z0-9])"
    matches = list(re.finditer(pattern, question, re.IGNORECASE))
    if not matches:
        return False
    if _question_names_column(question, column):
        return True
    for match in matches:
        after = question[match.end()] if match.end() < len(question) else ""
        before = question[match.start() - 1] if match.start() else ""
        if after and _hangul_syllable(after):
            return True
        # 'summer 시즌으로': a stored word set inside a Korean sentence, spaced or not.
        following = question[match.end():].lstrip()[:1]
        if following and _hangul_syllable(following) and _hangul_syllable(question[: match.start()].rstrip()[-1:] or "가"):
            return True
        if before in _QUOTED and after in _QUOTED:
            return True
        # 'depots in Busan': a capitalized stored spelling mid-sentence is a proper name, not a common word.
        if spelling[:1].isupper() and match.group() == spelling and match.start() > 0 \
                and not re.search(r"[.!?]\s*$", question[: match.start()]):
            return True
    return False


def _compared_literals(q: Query) -> dict[tuple[str, str], set[str]]:
    """String literals a column is positively compared to, ignoring negation, ranges and patterns."""
    found: dict[tuple[str, str], set[str]] = {}

    def add(node: exp.Expression, column: exp.Expression, text: str) -> None:
        if node.find_ancestor(exp.Not) is not None:
            return
        meta = _column_meta(q, column)
        if meta is None:
            return
        key = (meta["table_name"].casefold(), meta["name"].casefold())
        found.setdefault(key, set()).add(text.casefold())

    for node in q.find(exp.EQ):
        left, right = _unparen(node.left), _unparen(node.right)
        if isinstance(right, exp.Column) and isinstance(left, exp.Literal) and left.is_string:
            left, right = right, left
        if isinstance(left, exp.Column) and isinstance(right, exp.Literal) and right.is_string:
            add(node, left, str(right.this))
    for node in q.find(exp.In):
        target = _unparen(node.this)
        if not isinstance(target, exp.Column):
            continue
        texts: list[str] = []
        for expr in node.expressions or []:
            lit = _unparen(expr)
            if not isinstance(lit, exp.Literal) or not lit.is_string:
                texts = []
                break
            texts.append(str(lit.this))
        for text in texts:
            add(node, target, text)
    return found


def _referenced_columns(q: Query) -> set[tuple[str, str]]:
    found = set()
    for column in q.find(exp.Column):
        meta = _column_meta(q, column)
        if meta is not None:
            found.add((meta["table_name"].casefold(), meta["name"].casefold()))
    return found


def _already_missing(q: Query) -> set[tuple[str, str]]:
    named = set()
    for finding in missing_filter(q):
        match = _MISSING_COLUMN.search(finding.message)
        if match is None:
            continue
        table, sep, column = match.group(1).rpartition(".")
        if sep:
            named.add((table.casefold(), column.casefold()))
    return named


def _closed_strings(col: dict[str, Any]) -> dict[str, str] | None:
    if not col.get("value_set_complete") or col.get("pii") or not is_text_type(col.get("data_type")):
        return None
    found: dict[str, str] = {}
    for value in _sample_list(col):
        if isinstance(value, str) and value.strip():
            found.setdefault(value.strip().casefold(), value.strip())
    if not found or len(found) > _LIST_CAP:
        return None
    return found


def _shown(closed: dict[str, str], keys: Iterable[str]) -> str:
    return ", ".join(f"'{closed[key]}'" for key in keys)


def stated_list_value(q: Query) -> Iterator[Finding]:
    """A short closed list lost, replaced, or grew a value the question did not name."""
    if not q.question:
        return
    used = _referenced_columns(q)
    compared = _compared_literals(q)
    spoken = _already_missing(q)
    stems = {_stem(name) for _table, name in used}
    for table in sorted(_read_tables(q)):
        for col in _table_columns(q, table).values():
            closed = _closed_strings(col)
            if closed is None:
                continue
            key = (col["table_name"].casefold(), col["name"].casefold())
            if key in spoken:
                continue
            stated = sorted(
                token
                for token, spelling in closed.items()
                if len(spelling) >= _LIST_MIN and _stated_value(q.question, spelling, col["name"])
            )
            if not stated:
                continue
            if key not in used:
                # A column the query does use can already carry this word (a date named for the value).
                live = [token for token in stated if closed[token].casefold()[:5] not in stems]
                if not live:
                    continue
                named = _shown(closed, live)
                fix = f"{_name(col)} = {named}" if len(live) == 1 else f"{_name(col)} IN ({named})"
                kind = "a value" if len(live) == 1 else "values"
                yield Finding(
                    "stated_value_missing",
                    f"The question names {named}, {kind} of {_name(col)}, but the SQL never uses that column. "
                    f"Filter with {fix}.",
                )
                continue
            got = compared.get(key)
            if not got or not got <= set(closed):
                continue
            if got.isdisjoint(stated):
                named = _shown(closed, stated)
                kind = "a value" if len(stated) == 1 else "values"
                fix = f"{_name(col)} = {named}" if len(stated) == 1 else f"{_name(col)} IN ({named})"
                yield Finding(
                    "stated_value_swapped",
                    f"The question names {named}, {kind} of {_name(col)}, but the SQL compares that column only to "
                    f"{_shown(closed, sorted(got))}. Filter with {fix}.",
                )
            elif got - set(stated):
                yield Finding(
                    "stated_value_added",
                    f"The question names {_shown(closed, stated)} for {_name(col)}, but the SQL also keeps "
                    f"{_shown(closed, sorted(got - set(stated)))}, which the question does not name. "
                    f"Keep {_name(col)} to the named values only.",
                )


_PER_WORD = re.compile(r"\b(?:per|each|every|in\s+each|for\s+each)\s+([a-z]+)", re.IGNORECASE)


def per_group_limit(q: Query) -> Iterator[Finding]:
    """'Top product per category' answered with one LIMIT over the whole result."""
    asked = _PER_WORD.search(q.question)
    if asked is None or not _SUPERLATIVE.search(q.question) or next(q.find(exp.Window), None) is not None:
        return
    stem = _forms(asked.group(1))[0][:6]
    for scope, select in q.selects:
        limit, order = select.args.get("limit"), select.args.get("order")
        if limit is None or order is None or select.args.get("group") is not None:
            continue
        group = next((p.unalias() for p in select.expressions if isinstance(p.unalias(), exp.Column)
                      and p.unalias().name.casefold().startswith(stem)), None)
        if group is None:
            continue
        n = q.sql(limit.expression) if limit.expression is not None else "N"
        yield Finding(
            "per_group_limit",
            f'The question asks for the top rows per {asked.group(1)}, but {q.sql(order).strip()} LIMIT {n} keeps {n} '
            f"row(s) of the whole result. Rank within each group: ROW_NUMBER() OVER (PARTITION BY {q.sql(group)} "
            f"{q.sql(order).strip()}) AS rn, and keep rn <= {n}.",
        )


_GRAIN_WORDS = r"(?:value|size|amount|total|revenue|spend|spent|price|cost|worth|basket)"


def order_grain_average(q: Query) -> Iterator[Finding]:
    """AVG over line rows where the question asks for an average per order."""
    if not _AVERAGE.search(q.question):
        return
    for scope, select in q.selects:
        for agg in _own(select, exp.Avg):
            column = _unparen(agg.this)
            found = _origin(scope, column) if isinstance(column, exp.Column) else None
            if found is None or found[0] is not scope:
                continue
            col = q.meta(*found)
            if col is None or _names_thing(q.question, col["table_name"]):
                continue
            for source, parent, _key in _parents(q, col["table_name"]):
                one, many = _forms(parent)
                if not re.search(rf"\b(?:{one}|{many})\s+{_GRAIN_WORDS}\b|\bper\s+(?:{one}|{many})\b", q.question, re.IGNORECASE):
                    continue
                yield Finding(
                    "order_grain_average",
                    f"{q.sql(agg)} averages {col['table_name']} rows, but the question asks for an average per {one}, "
                    f"and one {one} with several {col['table_name']} rows counts once per row. Write "
                    f"SUM({q.sql(column)}) * 1.0 / COUNT(DISTINCT {source}).",
                )
                return


_OVERALL = re.compile(r"\b(?:overall|total|share|proportion|ratio|rate|percentage|percent)\b", re.IGNORECASE)


def ratio_average(q: Query) -> Iterator[Finding]:
    """AVG(a / b) weighs every row's ratio the same; the overall ratio is SUM(a) / SUM(b)."""
    if not _OVERALL.search(q.question) or _AVERAGE.search(q.question):
        return
    for agg in q.find(exp.Avg):
        inner = _unparen(agg.this)
        if not isinstance(inner, exp.Div):
            continue
        top, bottom = _unparen(inner.left), _unparen(inner.right)
        if top.find(exp.Column) is None or bottom.find(exp.Column) is None:
            continue
        yield Finding(
            "ratio_average",
            f"{q.sql(agg)} averages one ratio per row, so a small {q.sql(bottom)} weighs as much as a large one. For "
            f"the overall ratio, divide the sums: SUM({q.sql(top)}) / SUM({q.sql(bottom)}).",
        )


def rate_added_to_amount(q: Query) -> Iterator[Finding]:
    """``amount + tax_rate`` adds a fraction to an amount."""
    for node in q.find(exp.Add, exp.Sub):
        sides = [_unparen(node.left), _unparen(node.right)]
        if not all(isinstance(s, exp.Column) for s in sides):
            continue
        metas = [_column_meta(q, s) for s in sides]
        if None in metas:
            continue
        rate = next((i for i, m in enumerate(metas) if _is_fraction(m) and _PERCENT_NAME.search(m["name"])), None)
        if rate is None:
            continue
        amount = metas[1 - rate]
        high = _number(amount.get("max_value"))
        if not _is_number_column(amount) or high is None or high <= 1 or _PERCENT_NAME.search(amount["name"]):
            continue
        sign = "+" if isinstance(node, exp.Add) else "-"
        yield Finding(
            "rate_added_to_amount",
            f"{q.sql(node)} adds {_name(metas[rate])}, a fraction up to {metas[rate]['max_value']}, to "
            f"{_name(amount)}, an amount, which mixes units. Apply the rate instead: {q.sql(sides[1 - rate])} * "
            f"(1 {sign} {q.sql(sides[rate])}).",
        )


def distinct_before_sum(q: Query) -> Iterator[Finding]:
    """SUM over SELECT DISTINCT merges different rows that share the selected values."""
    for scope, select in q.selects:
        for agg in _own(select, exp.Sum, exp.Avg):
            column = _unparen(agg.this)
            found = _origin(scope, column) if isinstance(column, exp.Column) else None
            if found is None or found[0] is scope:
                continue
            inner = found[0].expression
            if not isinstance(inner, exp.Select) or not inner.args.get("distinct") or inner.args.get("group") is not None:
                continue
            metas = [q.meta(found[0], _unparen(p.unalias())) for p in inner.expressions]
            if any(m is None for m in metas) or any(m.get("is_unique") or _is_single_key(m) for m in metas):
                continue
            measured = q.meta(*found)
            if measured is None:
                continue
            yield Finding(
                "distinct_before_sum",
                f"{q.sql(agg)} adds up the rows of a SELECT DISTINCT, which merges different {measured['table_name']} "
                f"rows that happen to share these values. Drop the DISTINCT, or keep the row's key in it.",
            )


def window_range_frame(q: Query) -> Iterator[Finding]:
    """SUM(x) OVER (ORDER BY d) uses a RANGE frame: rows with the same d share one total."""
    for window in q.find(exp.Window):
        if not isinstance(window.this, (exp.Sum, exp.Count, exp.Avg)) or window.args.get("spec") is not None:
            continue
        order = window.args.get("order")
        keys = [_unparen(o.this) for o in order.expressions] if order is not None else []
        if not keys or not all(isinstance(k, exp.Column) for k in keys):
            continue
        metas = [_column_meta(q, k) for k in keys]
        if any(m is None for m in metas) or any(m.get("is_unique") or _is_single_key(m) for m in metas):
            continue
        if not any(m.get("is_unique") in (0, False) for m in metas):
            continue
        scope = q.own_scope(window)
        if scope is None or any(_unique_on(q, scope, k.table, {k.name}) for k in keys):
            continue  # one row per day, after a GROUP BY day
        pk = next(iter(_key_columns(metas[0])), None) or "<a unique key>"
        yield Finding(
            "window_range_frame",
            f"{q.sql(window)} uses the default RANGE frame, so rows with the same {q.sql(keys[-1])} share one "
            f"running value. Add a unique tie-breaker and a row frame: OVER ({q.sql(order).strip()}, {pk} "
            f"ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW).",
        )


def _count_value(node: exp.Expression, n: int) -> float | None:
    """The value of an OFFSET expression when COUNT(*) is *n*, with integer division as SQL does it."""
    node = _unparen(node)
    if isinstance(node, exp.Subquery):
        node = node.this
    if isinstance(node, exp.Select):
        return _count_value(node.expressions[0].unalias(), n) if len(node.expressions) == 1 else None
    if isinstance(node, exp.Count):
        return n
    value = _literal(node)
    if isinstance(value, float):
        return value
    if isinstance(node, (exp.Add, exp.Sub, exp.Mul, exp.Div)):
        a, b = _count_value(node.left, n), _count_value(node.right, n)
        if a is None or b is None:
            return None
        if isinstance(node, exp.Div):
            return a // b if b and a == int(a) and b == int(b) else (a / b if b else None)
        return a + b if isinstance(node, exp.Add) else a - b if isinstance(node, exp.Sub) else a * b
    return None


def middle_row_offset(q: Query) -> Iterator[Finding]:
    """OFFSET counts from 0: the middle of n sorted rows is OFFSET (n - 1) / 2."""
    if not re.search(r"\b(?:median|middle)\b|중앙값", q.question, re.IGNORECASE):
        return
    for offset in q.find(exp.Offset):
        expression = offset.expression
        if expression is None or expression.find(exp.Count) is None:
            continue
        got = [_count_value(expression, n) for n in (5, 7, 9)]
        if None in got or all(g == (n - 1) // 2 for g, n in zip(got, (5, 7, 9))):
            continue
        yield Finding(
            "middle_row_offset",
            f"OFFSET {q.sql(expression)} misses the middle row: OFFSET counts from 0, so the middle of n sorted rows "
            f"is OFFSET (COUNT(*) - 1) / 2 (and an even n needs the mean of the two middle rows).",
        )


def average_skips_empty_groups(q: Query) -> Iterator[Finding]:
    """AVG over per-parent counts leaves out the parents with no rows at all."""
    if not _AVERAGE.search(q.question) or re.search(
            r"\b(?:that|who|which)\s+(?:have|has|had)\b|\bwith\s+(?:at\s+least|any)\b|\bhaving\b", q.question, re.IGNORECASE):
        return
    for scope, select in q.selects:
        for agg in _own(select, exp.Avg):
            column = _unparen(agg.this)
            found = _origin(scope, column) if isinstance(column, exp.Column) else None
            if found is None or found[0] is scope or not isinstance(found[1], (exp.Count, exp.Sum)):
                continue
            inner = found[0].expression
            groups = _group_expressions(inner) if isinstance(inner, exp.Select) else []
            if len(groups) != 1 or not isinstance(groups[0], exp.Column):
                continue
            col = q.meta(found[0], groups[0])
            if col is None:
                continue
            link = next(((p, k) for s, p, k in _parents(q, col["table_name"]) if s.casefold() == col["name"].casefold()), None)
            if link is None:
                continue
            parent, key = link
            one, many = _forms(parent)
            everyone = rf"\b(?:all|every|each\s+of\s+the)\s+(?:the\s+)?(?:{one}|{many})\b"
            if not (re.search(everyone, q.question, re.IGNORECASE) or (_names_thing(q.question, parent) and _KEEPS_EMPTY.search(q.question))):
                continue  # 'per account' alone may mean the accounts that have some
            children = exp.select(exp.column(col["name"])).from_(exp.table_(col["table_name"])).where(
                exp.column(col["name"]).is_(exp.null()).not_())
            orphans = _probe_rows(q, exp.select(exp.Literal.number(1)).from_(exp.table_(parent)).where(
                exp.column(key).isin(query=children).not_()).limit(1))
            if not orphans:
                continue
            yield Finding(
                "average_skips_empty_groups",
                f"{q.sql(agg)} averages only the {parent} that appear in {col['table_name']}; {parent} with no "
                f"{col['table_name']} rows are left out instead of counting as 0. Divide by all of them: "
                f"COUNT(*) * 1.0 / (SELECT COUNT(*) FROM {parent}), or start from {parent} LEFT JOIN "
                f"{col['table_name']}.",
            )


# ------------------------------------------------------- measures that change meaning
_DISCRIMINATOR = re.compile(r"^(?:currency|unit|uom|currency_code)$|_(?:currency|unit|uom)$", re.IGNORECASE)
_LEVEL = re.compile(r"^(?:headcount|balance|seats|stock|stock_on_hand|inventory|on_hand)$", re.IGNORECASE)
_PERIOD = re.compile(r"^(?:month|term|period|year_month|as_of_month)$", re.IGNORECASE)
_REVERSING = re.compile(r"refund|reversal|chargeback|환불", re.IGNORECASE)
_KIND_COL = re.compile(r"^(?:kind|entry_kind|txn_kind|record_kind)$", re.IGNORECASE)
_BOTH_Q = re.compile(r"\bboth\b|모두")
_NEVER_Q = re.compile(r"\bnever\b|\bwithout\b|없는|않은", re.IGNORECASE)
_SHARE_Q = re.compile(r"\b(?:percentage|proportion|ratio|fraction|share|percent)\b|비율|비중|퍼센트", re.IGNORECASE)
_TREND_Q = re.compile(r"\btrend\b|month to month|across years|추이|추세", re.IGNORECASE)
_FIRST_Q = re.compile(
    r"\bfirst\s+(?:visit|order|time|purchase|event|enrollment|registration)\b|처음|최초",
    re.IGNORECASE,
)
_EVENT_DATE = re.compile(r"(?:_on|_at|_date|date|_in)$", re.IGNORECASE)
_WANTS_LIST = re.compile(r"before\s+discount|list\s+price|\bgross\b|정가|할인\s*전", re.IGNORECASE)
_EXCLUDE = re.compile(r"제외|빼고|뺀|말고|except|exclud|without|other\s+than", re.IGNORECASE)
_CURRENT_Q = re.compile(r"\bcurrently\b|\bemployed\b|재직", re.IGNORECASE)
_END_COL = re.compile(r"^(?:left_on|end_date|ended_on|ends_on|valid_to|closed_on|retired_on)$", re.IGNORECASE)
_GROWTH_Q = re.compile(r"\bgrowth\b|증가율|증가", re.IGNORECASE)
_QTY_COL = re.compile(r"^(?:qty|quantity|units)$", re.IGNORECASE)
_DATE_COL = re.compile(r"(?:_on|_at|_date|date)$", re.IGNORECASE)
_YEAR_IN = re.compile(r"(?:19|20)\d{2}")
_KO_ENTITY = {"환자": "patient", "학생": "student", "고객": "customer", "의사": "doctor", "교사": "teacher"}
_DROP_WORD = (
    (re.compile(r"포기|dropped|withdrawn|중도", re.IGNORECASE), ("dropped", "withdrawn")),
    (re.compile(r"취소|cancel+ed", re.IGNORECASE), ("cancelled", "canceled")),
    (re.compile(r"\bvoid\b", re.IGNORECASE), ("void",)),
)
_DATE_STEM = (
    (re.compile(r"received|입금|수납|현금", re.IGNORECASE), ("received", "paid")),
    (re.compile(r"billed|청구", re.IGNORECASE), ("billed",)),
)
_FLAG_WORD = (
    ("is_primary", re.compile(r"\bprimary\b", re.IGNORECASE), re.compile(r"primary\s+key", re.IGNORECASE)),
    ("is_for_credit", re.compile(r"for\s+credit|학점", re.IGNORECASE), None),
)


def _sample_list(col: dict[str, Any]) -> list[Any]:
    values = col.get("sample_values") or []
    if isinstance(values, str):
        try:
            values = json.loads(values)
        except ValueError:
            return []
    return list(values) if isinstance(values, list) else []


def _many_distinct(col: dict[str, Any]) -> bool:
    counted = col.get("distinct_in_sample")
    if isinstance(counted, int) and counted > 1:
        return True
    return len({str(v) for v in _sample_list(col) if v is not None}) > 1


def _used_names(q: Query) -> set[str]:
    return {c.name.casefold() for c in q.find(exp.Column) if c.name}


def _grouped_names(select: exp.Select) -> set[str]:
    group = select.args.get("group")
    if group is None:
        return set()
    names: set[str] = set()
    for expr in group.expressions or []:
        names.update(c.name.casefold() for c in expr.find_all(exp.Column) if c.name)
    return names


def _grain_table(select: exp.Select) -> str | None:
    """The real table name of the first FROM item, ignoring its alias."""
    from_ = select.args.get("from_")
    node = from_.this if from_ is not None else None
    return node.name.casefold() if isinstance(node, exp.Table) and node.name else None


def _row_tables(q: Query, scope: Scope, select: exp.Select) -> set[str]:
    """Tables whose rows the SELECT returns or counts, whatever order FROM and JOIN name them in.

    The tables its output columns read; for COUNT(*) alone, the tables no join reaches by their key
    (the finest rows of the join).
    """
    out = {m["table_name"].casefold() for p in select.expressions for c in p.find_all(exp.Column)
           if c.find_ancestor(exp.Select) is select and (m := q.meta(scope, c))}
    if out:
        return out
    tables = {t.name.casefold() for t in _own(select, exp.Table)}
    keyed = set()
    for eq in _own(select, exp.EQ):
        for side in (eq.left, eq.right):
            m = q.meta(scope, _unparen(side)) if isinstance(_unparen(side), exp.Column) else None
            if m and (m.get("is_unique") or _is_single_key(m)):
                keyed.add(m["table_name"].casefold())
    return (tables - keyed) or tables


def _held_to_one_value(tree: exp.Expression, name: str) -> bool:
    """True when *name* is pinned with ``=`` or a one-value IN, not a pattern or a range."""
    for node in tree.find_all(exp.EQ):
        sides = (node.left, node.right)
        if any(isinstance(s, exp.Column) and s.name.casefold() == name for s in sides) and any(
            isinstance(s, exp.Literal) for s in sides
        ):
            return True
    for node in tree.find_all(exp.In):
        if isinstance(node.this, exp.Column) and node.this.name.casefold() == name and len(node.expressions or []) == 1:
            return True
    return False


def _agg_column(agg: exp.Expression) -> exp.Column | None:
    arg = _unparen(agg.this) if agg.this is not None else None
    return arg if isinstance(arg, exp.Column) else None


def mixed_measure(q: Query) -> Iterator[Finding]:
    """SUM/AVG of a measure while a currency or unit column on the same table still has several values."""
    for scope, select in q.selects:
        grouped = _grouped_names(select)
        for agg in _own(select, exp.Sum, exp.Avg):
            column = _agg_column(agg)
            col = _column_meta(q, column) if column is not None else None
            if col is None:
                continue
            for other in _table_columns(q, col["table_name"]).values():
                if other["name"].casefold() == col["name"].casefold() or not _DISCRIMINATOR.search(other["name"]):
                    continue
                if not _many_distinct(other):
                    continue
                key = other["name"].casefold()
                if key in grouped or _held_to_one_value(select, key):
                    continue
                yield Finding(
                    "mixed_measure",
                    f"{q.sql(agg)} adds up {_name(col)} while {_name(other)} still has more than one value, so the "
                    f"numbers are not in one unit. Group by {_name(other)} or keep a single value of it.",
                )
                return


def signed_kind(q: Query) -> Iterator[Finding]:
    """A refund, reversal or 환불 added by SUM as if it were money coming in."""
    for _scope, select in q.selects:
        for agg in _own(select, exp.Sum):
            column = _agg_column(agg)
            col = _column_meta(q, column) if column is not None else None
            if col is None:
                continue
            for other in _table_columns(q, col["table_name"]).values():
                if not _KIND_COL.search(other["name"]):
                    continue
                reversing = [str(v) for v in _sample_list(other) if isinstance(v, str) and _REVERSING.search(v)]
                if not reversing or _reversal_handled(select, other["name"], reversing):
                    continue
                shown = reversing[0]
                yield Finding(
                    "signed_kind",
                    f"{q.sql(agg)} adds {_name(col)} while {_name(other)} contains {shown!r}, which reverses the sign, "
                    f"so those rows increase the total. Negate them (CASE WHEN {_name(other)} = '{shown}' THEN "
                    f"-{_name(col)} ELSE {_name(col)} END) or filter them out.",
                )
                return


def _reversal_handled(tree: exp.Expression, kind: str, reversing: list[str]) -> bool:
    lows = {v.casefold() for v in reversing}
    name = kind.casefold()
    for node in tree.find_all(exp.EQ, exp.NEQ):
        sides = (node.left, node.right)
        col = next((s for s in sides if isinstance(s, exp.Column) and s.name.casefold() == name), None)
        lit = next((s for s in sides if isinstance(s, exp.Literal) and s.is_string), None)
        if col is None or lit is None:
            continue
        text = str(lit.this).casefold()
        if isinstance(node, exp.NEQ) and text in lows:
            return True
        if isinstance(node, exp.EQ) and text not in lows:
            return True
    for case in tree.find_all(exp.Case):
        mentioned = any(c.name.casefold() == name for c in case.find_all(exp.Column))
        negated = any(isinstance(n, (exp.Neg, exp.Sub)) for n in case.walk())
        if mentioned and negated and any(v.casefold() in case.sql().casefold() for v in reversing):
            return True
    return False


def integer_share(q: Query) -> Iterator[Finding]:
    """A share asked for with integer division, including SUM of a yes/no comparison."""
    if (q.dialect or "").lower() not in TRUNCATING_DIALECTS or not _SHARE_Q.search(q.question or ""):
        return
    for div in q.find(exp.Div):
        if isinstance(div.parent, exp.Div) and div.parent.left is div:
            continue
        if not (_share_side_is_int(q, div.left) and _share_side_is_int(q, div.right)):
            continue
        yield Finding(
            "integer_share",
            f"The question asks for a share, but both sides of {q.sql(div)} are whole numbers, so the fraction is "
            f"dropped. Multiply one side by 1.0 or cast it to REAL.",
        )
        return


def _share_side_is_int(q: Query, node: exp.Expression | None) -> bool:
    node = _unparen(node) if node is not None else None
    if isinstance(node, exp.Neg):
        return _share_side_is_int(q, node.this)
    if isinstance(node, exp.Mul):
        factors = _mul_factors(node)
        if any(isinstance(f, exp.Literal) and not f.is_string and any(c in f.this for c in ".eE") for f in factors):
            return False
        return all(_share_side_is_int(q, f) for f in factors)
    if isinstance(node, exp.Literal):
        return not node.is_string and not any(c in node.this for c in ".eE")
    if isinstance(node, exp.Count):
        return True
    if isinstance(node, exp.Sum):
        arg = _unparen(node.this)
        if isinstance(arg, COMPARISONS):
            return True
        return _share_side_is_int(q, arg)
    if isinstance(node, exp.Cast):
        return _coarse_type(node.to.sql()) == "BIGINT"
    if isinstance(node, exp.Column):
        col = _column_meta(q, node)
        return bool(col) and _coarse_type(col.get("data_type")) == "BIGINT"
    return False


def both_values(q: Query) -> Iterator[Finding]:
    """'Both A and B' answered with IN or OR, which keeps a row that has only one of them."""
    if not _BOTH_Q.search(q.question or "") or q.tree.find(exp.Having) is not None:
        return
    exists = list(q.find(exp.Exists))
    if len(exists) >= 2:
        return
    question = q.question.casefold()
    for node in q.find(exp.In):
        lits = [str(e.this) for e in node.expressions or [] if isinstance(e, exp.Literal) and e.is_string]
        if len(lits) >= 2 and all(lit.casefold() in question for lit in lits):
            shown = ", ".join(repr(lit) for lit in lits[:4])
            yield Finding(
                "both_values",
                f"The question wants both of {shown}, but {q.sql(node)} keeps a row that has only one of them. "
                f"Group by the entity and keep HAVING COUNT(DISTINCT {q.sql(node.this)}) = {len(lits)}.",
            )
            return


def never_through_join(q: Query) -> Iterator[Finding]:
    """'Never X' answered with <> X on a table joined one-to-many, which still keeps the other rows."""
    if not _NEVER_Q.search(q.question or ""):
        return
    question = q.question.casefold()
    for scope, select in q.selects:
        if not select.args.get("joins"):
            continue
        grain = _row_tables(q, scope, select)
        for node in _own(select, exp.NEQ):
            sides = (_unparen(node.left), _unparen(node.right))
            column = next((s for s in sides if isinstance(s, exp.Column)), None)
            lit = next((s for s in sides if isinstance(s, exp.Literal) and s.is_string), None)
            col = _column_meta(q, column) if column is not None else None
            if col is None or lit is None or str(lit.this).casefold() not in question:
                continue
            if col["table_name"].casefold() in grain:
                continue  # a status filter on the row itself, not on its children
            yield Finding(
                "never_through_join",
                f"The question says never {lit.this!r}, but {q.sql(node)} only drops the matching child rows, so an "
                f"entity that also has another row still remains. Keep the entity with NOT EXISTS "
                f"(... AND {q.sql(column)} = '{lit.this}').",
            )
            return


def snapshot_level(q: Query) -> Iterator[Finding]:
    """A headcount, balance or seat count summed across the periods that each row already snapshots."""
    for _scope, select in q.selects:
        grouped = _grouped_names(select)
        for agg in _own(select, exp.Sum):
            column = _agg_column(agg)
            col = _column_meta(q, column) if column is not None else None
            if col is None or not _LEVEL.search(col["name"]):
                continue
            for other in _table_columns(q, col["table_name"]).values():
                if not _PERIOD.search(other["name"]):
                    continue
                key = other["name"].casefold()
                if key in grouped or _held_to_one_value(select, key):
                    continue
                yield Finding(
                    "snapshot_level",
                    f"{q.sql(agg)} adds {_name(col)} across more than one {_name(other)}, and each row is already the "
                    f"level for that period, so periods are piled on each other. Filter to one period, average the "
                    f"level, or group by {_name(other)}.",
                )
                return


def month_trend(q: Query) -> Iterator[Finding]:
    """A trend grouped by the month or weekday number alone, which stacks different years together."""
    if not _TREND_Q.search(q.question or ""):
        return
    for _scope, select in q.selects:
        group = select.args.get("group")
        if group is None:
            continue
        for expr in group.expressions or []:
            text = expr.sql(dialect=q.dialect).casefold()
            if "%m" not in text and "%w" not in text and "%d" not in text:
                continue
            if "%y" in text:
                continue
            yield Finding(
                "month_trend",
                f"The question asks for a trend, but {expr.sql(dialect=q.dialect)} groups by a month or weekday number "
                f"and stacks different years into one bucket. Group by the year and the month together, for example "
                f"strftime('%Y-%m', <date>).",
            )
            return


def first_without_min(q: Query) -> Iterator[Finding]:
    """'First' or '처음' answered with a date filter, which also keeps entities that started earlier."""
    if not _FIRST_Q.search(q.question or "") or q.tree.find(exp.Min) is not None:
        return
    for scope, select in q.selects:
        dates = []
        for node in select.find_all(exp.Column):
            if node.find_ancestor(exp.Select) is not select:
                continue
            col = q.meta(scope, node) if scope is not None else _column_meta(q, node)
            if col and _EVENT_DATE.search(col["name"]) and node.find_ancestor(exp.Where, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Like):
                dates.append(col)
        if not dates:
            continue
        yield Finding(
            "first_without_min",
            f"The question asks for the first time, but the filter on {_name(dates[0])} also keeps rows of an entity "
            f"that started earlier. Keep the entity whose MIN({_name(dates[0])}) falls in the window.",
        )
        return


def current_without_end(q: Query) -> Iterator[Finding]:
    """'Currently' or '재직' while a left_on or end_date column, NULL for current rows, is unused."""
    if not _CURRENT_Q.search(q.question or ""):
        return
    used = _used_names(q)
    for table in _read_tables(q):
        for col in _table_columns(q, table).values():
            if not _END_COL.search(col["name"]) or col["name"].casefold() in used:
                continue
            yield Finding(
                "current_without_end",
                f"The question asks who is current, and {_name(col)} is NULL for those rows, but the query never "
                f"uses it. Add {_name(col)} IS NULL.",
            )
            return


def wrong_date_column(q: Query) -> Iterator[Finding]:
    """The question names one date (received, 입금) and the filter uses a different date column."""
    if not q.question:
        return
    used = _used_names(q)
    compared = set()
    for node in q.find(exp.Column):
        if node.find_ancestor(exp.Where, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Like, exp.Between) is not None:
            compared.add(node.name.casefold())
    for pattern, fragments in _DATE_STEM:
        if pattern.search(q.question) is None:
            continue
        preferred = []
        for table in _read_tables(q):
            for col in _table_columns(q, table).values():
                lname = col["name"].casefold()
                if _DATE_COL.search(col["name"]) and any(part in lname for part in fragments):
                    preferred.append(col)
        if not preferred or any(c["name"].casefold() in used for c in preferred):
            continue
        if not compared or any(c["name"].casefold() in compared for c in preferred):
            continue
        other = next((n for n in compared if _DATE_COL.search(n)), None)
        if other is None:
            continue
        named = pattern.search(q.question)
        yield Finding(
            "wrong_date_column",
            f"The question is about {named.group(0) if named else 'that date'}, but the filter uses {other} and never "
            f"{_name(preferred[0])}. Filter on {_name(preferred[0])}.",
        )
        return


# Match the negated event in the question separately from the completed event in the catalog.
_STATE_EVENTS = (
    ("returned", "반납", "returned"),
    ("completed|finished", "완료", "completed|finished|completion"),
    ("approved", "승인", "approved|approval"),
    ("waived", "면제", "waived|waiver"),
    ("applied", "적용", "applied|application"),
    ("paid", "결제|지급", "paid|payment"),
    ("processed", "처리", "processed"),
    ("shipped", "배송|발송", "shipped|shipment"),
)
_STATE_PATTERNS = [
    (re.compile(rf"\b(?:un|not\s+(?:(?:yet|been)\s+)*)(?:{event})\b|"
                rf"미\s*(?:{ko})|(?:{ko})(?:되지|하지|받지)\s*않[가-힣]*", re.I),
     re.compile(rf"\b(?:{terms})\b|(?:{ko})", re.I))
    for event, ko, terms in _STATE_EVENTS
]


def _state_filter(col: dict[str, Any], concept: re.Pattern) -> str | None:
    if col.get("pii"):
        return None
    dtype = str(col.get("data_type", "")).upper()
    wording = (col["name"] + " " + (col.get("description") or "")).replace("_", " ").lower()
    if re.search(r"\b(?:not|never|expected|scheduled|planned|due|deadline|required)\b|예정|기한", wording):
        return None
    if "BOOL" in dtype:
        return "= FALSE"
    values = {str(v) for v in _sample_list(col) if v is not None}
    name = col["name"].lower().replace("_", " ")
    flag_name = re.sub(r"^(?:is|was|has been) | (?:flag|yn)$", "", name)
    flag = concept.fullmatch(flag_name) or re.search(r"\b(?:flag|boolean)\b", col.get("description") or "", re.I)
    if flag and _coarse_type(dtype) == "BIGINT" and values == {"0", "1"} and (
        _number(col.get("min_value")) == 0 and _number(col.get("max_value")) == 1
    ):
        return "= 0"
    if (_null_share(col) or 0) > 0 and (
        "DATE" in dtype or "TIME" in dtype or
        (is_text_type(dtype) and values and all(_iso_day(v) for v in values))
    ):
        return "IS NULL"
    return None


def _opposite_state(term: exp.Expression, column: exp.Column, predicate: str) -> bool:
    """Recognize only direct tests of the positive state. Other uses need interpretation."""
    if predicate == "IS NULL":
        inner = _unparen(term.this) if isinstance(term, exp.Not) else None
        return isinstance(inner, exp.Is) and inner.this is column and isinstance(inner.expression, exp.Null)
    if term is column:
        return True
    if isinstance(term, (exp.EQ, exp.Is, exp.NEQ)):
        value = term.expression if term.this is column else term.this if term.expression is column else None
        if isinstance(value, (exp.Boolean, exp.Literal)) and not value.is_string:
            return str(value.this).lower() in ({"0", "false"} if isinstance(term, exp.NEQ) else {"1", "true"})
    return False


def negative_state(q: Query) -> Iterator[Finding]:
    matches = [(m, catalog) for question, catalog in _STATE_PATTERNS if (m := question.search(q.question))]
    if len(matches) != 1:
        return
    phrase, concept = matches[0]
    # Follow the actual FROM chain. Sibling scalar queries and unused CTEs do not select these rows.
    chain = []
    tables: list[exp.Table] = []
    scope = q.scope_of.get(id(q.tree))
    while scope and isinstance(scope.expression, exp.Select) and len(chain) <= MAX_DEPTH:
        select = scope.expression
        sources = _from_sources(select)
        chain.append(select)
        if len(sources) > 1:
            # Joined stored tables: the state column is looked for in each of them.
            tables = [t for name in sources if isinstance(t := scope.sources.get(name), exp.Table)]
            if len(tables) != len(sources):
                return
            break
        source = scope.sources.get(sources[0]) if sources else None
        if isinstance(source, exp.Table):
            tables = [source]
            break
        scope = source if isinstance(source, Scope) else None
    else:
        return
    candidates = [c for t in dict.fromkeys(t.name for t in tables) for c in _table_columns(q, t).values()
                  if concept.search(c["name"].replace("_", " ")) or concept.search(c.get("description") or "")]
    if len(candidates) > 1:
        # Several joined tables hold the state: the one whose rows the question names decides.
        named = _named_tables(q)
        candidates = [c for c in candidates if c["table_name"].casefold() in named]
    if len(candidates) != 1:
        return
    col = candidates[0]
    predicate = _state_filter(col, concept)
    if not predicate:
        return
    for select in chain:
        where = select.args.get("where")
        for term in _conjuncts(where.this) if where else ():
            for node in term.find_all(exp.Column):
                if node.find_ancestor(exp.Select) is not select:
                    continue
                meta = _column_meta(q, node)
                if meta and _name(meta) == _name(col) and not _opposite_state(term, node, predicate):
                    return
        # Conditional aggregates may already count just the requested rows.
        for agg in _own(select, exp.AggFunc, exp.Filter):
            if not isinstance(agg, exp.Filter) and not agg.find(exp.If, exp.Case):
                continue
            if any(_name(meta) == _name(col) for node in agg.find_all(exp.Column)
                   if node.find_ancestor(exp.Select) is select and (meta := _column_meta(q, node))):
                return
    logger.info("sql pitfalls: negative_state: %r has no filter on %s", phrase.group(), _name(col))
    yield Finding("negative_state", f"The question asks for '{phrase.group()}'. Filter rows with {_name(col)} {predicate}.")


def named_flag(q: Query) -> Iterator[Finding]:
    """A flag the question names (primary, for credit, 학점) that the query never reads."""
    if not q.question:
        return
    used = _used_names(q)
    for column, pattern, block in _FLAG_WORD:
        if pattern.search(q.question) is None or (block is not None and block.search(q.question)):
            continue
        for table in _read_tables(q):
            col = _table_columns(q, table).get(column)
            if col is None or col["name"].casefold() in used:
                continue
            yield Finding(
                "named_flag",
                f"The question names {column.replace('_', ' ')}, and {_name(col)} is on {table}, but the query never "
                f"reads it. Filter with {_name(col)} = 1.",
            )
            return


def dropped_status(q: Query) -> Iterator[Finding]:
    """The question sets aside dropped or cancelled rows and the status column is never filtered."""
    if not q.question or _EXCLUDE.search(q.question) is None:
        return
    used = _used_names(q)
    for pattern, values in _DROP_WORD:
        if pattern.search(q.question) is None:
            continue
        wanted = {v.casefold() for v in values}
        for table in _read_tables(q):
            for col in _table_columns(q, table).values():
                if col["name"].casefold() in used or not re.search(r"status|state|kind", col["name"], re.IGNORECASE):
                    continue
                found = [str(v) for v in _sample_list(col) if str(v).casefold() in wanted]
                if not found:
                    continue
                yield Finding(
                    "dropped_status",
                    f"The question sets aside {found[0]!r} rows, and that is a value of {_name(col)}, but the query "
                    f"never filters it. Add {_name(col)} <> '{found[0]}'.",
                )
                return


def age_from_year(q: Query) -> Iterator[Finding]:
    """Age from subtracting birth years, which is wrong for a birthday later in the year."""
    if not re.search(r"\bage[ds]?\b|나이|만\s*\d|세\s*이상|or\s+older", q.question or "", re.IGNORECASE):
        return
    for node in q.find(exp.Sub):
        text = node.sql(dialect=q.dialect).casefold()
        if "substr" not in text and "substring" not in text:
            continue
        cols = [c for c in node.find_all(exp.Column)]
        if not cols:
            continue
        yield Finding(
            "age_from_year",
            f"{q.sql(node)} subtracts only the year of {_name(_column_meta(q, cols[0]) or {'table_name': cols[0].table, 'name': cols[0].name})}, "
            f"so a birthday later in the year is a year off. Compare the full date with the as-of date minus the age.",
        )
        return


def duration_from_part(q: Query) -> Iterator[Finding]:
    """A duration taken from the hour or day number instead of the two full timestamps."""
    if not re.search(r"\b(?:hours?|duration|length of stay)\b|시간|체류", q.question or "", re.IGNORECASE):
        return
    for node in q.find(exp.Sub):
        parts = [s for s in node.walk() if isinstance(s, exp.TimeToStr) or (
            isinstance(s, exp.Anonymous) and str(s.name).casefold() == "strftime"
        )]
        formats = {
            str(lit.this).casefold()
            for part in parts
            for lit in part.find_all(exp.Literal)
            if lit.is_string
        }
        if not formats & {"%h", "%d", "%j"}:
            continue
        yield Finding(
            "duration_from_part",
            f"{q.sql(node)} subtracts the hour or day number, so a stay that crosses noon or midnight has the wrong "
            f"length. Subtract the full timestamps and scale, for example (julianday(end) - julianday(start)) * 24.",
        )
        return


def growth_on_new_period(q: Query) -> Iterator[Finding]:
    """Percent growth divided by the later period instead of the earlier one."""
    if not _GROWTH_Q.search(q.question or ""):
        return
    for div in q.find(exp.Div):
        if isinstance(div.parent, exp.Div) and div.parent.left is div:
            continue
        left, right = _YEAR_IN.findall(div.left.sql(dialect=q.dialect)), _YEAR_IN.findall(div.right.sql(dialect=q.dialect))
        if len(set(left)) < 2 or not right:
            continue
        if max(right) >= max(left) and min(left) < max(left):
            earlier = min(set(left))
            yield Finding(
                "growth_on_new_period",
                f"The question asks for growth, but {q.sql(div)} divides by the later period. Divide by the earlier "
                f"period ({earlier}) so the rate is the change from where it started.",
            )
            return


def unit_in_name(q: Query) -> Iterator[Finding]:
    """A centimetre column used as metres because the formula forgot the scale the name states."""
    for div in q.find(exp.Div):
        denom = _unparen(div.right)
        factors = _mul_factors(denom) if isinstance(denom, exp.Mul) else [denom]
        cols = [f for f in factors if isinstance(f, exp.Column)]
        if len(cols) < 2 or len({c.name.casefold() for c in cols}) != 1:
            continue
        col = _column_meta(q, cols[0])
        if col is None or not re.search(r"_cm$|_mm$", col["name"], re.IGNORECASE):
            continue
        if any(isinstance(n, exp.Div) for n in denom.find_all(exp.Div)):
            continue
        scale = 100 if col["name"].casefold().endswith("_cm") else 1000
        yield Finding(
            "unit_in_name",
            f"{_name(col)} is in {col['name'].rsplit('_', 1)[-1]} by its name, but {q.sql(div)} uses it as the base "
            f"unit. Divide {_name(col)} by {scale} before squaring it.",
        )
        return


def count_entities_ko(q: Query) -> Iterator[Finding]:
    """'환자 수' or '학생 수' counted as child rows instead of distinct entities."""
    if not q.question:
        return
    stem = next((en for ko, en in _KO_ENTITY.items() if re.search(rf"{ko}\s*수", q.question)), None)
    if stem is None:
        return
    for scope, select in q.selects:
        for agg in _own(select, exp.Count):
            if agg.args.get("distinct") or isinstance(_unparen(agg.this) if agg.this is not None else None, exp.Distinct):
                continue
            column = _unparen(agg.this) if agg.this is not None else None
            tables = []
            if isinstance(column, exp.Column):
                meta = _column_meta(q, column)
                if meta:
                    tables.append(meta["table_name"])
            else:
                grain = _grain_table(select)
                if grain:
                    tables.append(grain)
            for table in tables:
                if table.casefold().startswith(stem):
                    continue  # one row per entity already
                chosen = None
                for col in _table_columns(q, table).values():
                    lname = col["name"].casefold()
                    if not lname.startswith(stem) or col.get("is_unique") or _in_primary_key(col):
                        continue
                    if chosen is None or lname.endswith("_id"):
                        chosen = col
                        if lname.endswith("_id"):
                            break
                if chosen is None:
                    continue
                yield Finding(
                    "count_entities",
                    f"The question counts {stem}s, but {q.sql(agg)} counts rows, so one {stem} in several rows "
                    f"counts more than once. Write COUNT(DISTINCT {chosen['table_name']}.{chosen['name']}).",
                )
                return


def per_group_top_ko(q: Query) -> Iterator[Finding]:
    """'X별 상위 N' answered with one LIMIT over the whole result."""
    hit = re.search(r"별[^\n]{0,24}상위\s*(\d+)", q.question or "")
    if hit is None or q.tree.find(exp.Window) is not None:
        return
    for _scope, select in q.selects:
        limit = select.args.get("limit")
        if limit is None:
            continue
        n = hit.group(1)
        yield Finding(
            "per_group_top",
            f"The question asks for the top {n} in each group, but LIMIT {n} keeps {n} rows of the whole result. "
            f"Rank inside the group: ROW_NUMBER() OVER (PARTITION BY the group ORDER BY the measure DESC) and keep "
            f"the rank <= {n}.",
        )
        return


def line_amount(q: Query) -> Iterator[Finding]:
    """Quantity times a column that already is the line total, or times a list price the line does not charge."""
    if q.probe is None:
        return
    for node in q.find(exp.Mul):
        if isinstance(node.parent, exp.Mul) or (isinstance(node.parent, exp.Paren) and isinstance(node.parent.parent, exp.Mul)):
            continue
        factors = _mul_factors(node)
        if len(factors) != 2:
            continue  # a discount term is part of the formula, not a second charge of the line
        metas = [(f, _column_meta(q, f)) for f in factors if isinstance(f, exp.Column)]
        qty = next(((f, m) for f, m in metas if m and _QTY_COL.search(m["name"])), None)
        if qty is None:
            continue
        qty_expr, qty_meta = qty
        others = [(f, m) for f, m in metas if m and m is not qty_meta]
        if len(others) != 1:
            continue
        price_expr, price_meta = others[0]
        rows = _paired_rows(q, qty_expr, price_expr)
        if rows is None:
            continue
        qx = [r[0] for r in rows]
        px = [r[1] for r in rows]
        if _median(qx) is not None and _median(qx) > 1 and _correlates(qx, px):
            yield Finding(
                "line_amount",
                f"{_name(price_meta)} already moves with {_name(qty_meta)}, so {q.sql(node)} counts the quantity twice. "
                f"Sum {_name(price_meta)} as it is.",
            )
            return
        if _WANTS_LIST.search(q.question or ""):
            continue
        charge = _stored_charge(q, qty_meta, price_meta, qty_expr, price_expr)
        if charge is not None:
            yield Finding(
                "line_amount",
                f"{q.sql(node)} rebuilds the amount from {_name(price_meta)}, but {_name(charge)} on the line is the "
                f"amount actually charged and it differs. Sum {_name(charge)}.",
            )
            return


def _paired_rows(q: Query, left: exp.Column, right: exp.Column) -> list[tuple[float, float]] | None:
    select = left.find_ancestor(exp.Select)
    if not isinstance(select, exp.Select):
        return None
    probed = _probe_select(q, select, [left, right])
    if not probed:
        return None
    rows = []
    for row in probed:
        if len(row) < 2:
            continue
        a, b = _number(row[0]), _number(row[1])
        if a is None or b is None:
            continue
        rows.append((a, b))
    return rows or None


def _probe_select(q: Query, select: exp.Select, columns: list[exp.Column]) -> list[list[Any]] | None:
    cloned = select.copy()
    cloned.set("expressions", [c.copy() for c in columns])
    for key in ("group", "order", "having", "limit", "qualify"):
        cloned.set(key, None)
    cloned.set("limit", exp.Limit(expression=exp.Literal.number(200)))
    return _probe_rows(q, cloned)


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


def _correlates(xs: list[float], ys: list[float]) -> bool:
    n = len(xs)
    if n < 12 or len(ys) != n:
        return False
    mx, my = sum(xs) / n, sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = sum((x - mx) ** 2 for x in xs) ** 0.5
    dy = sum((y - my) ** 2 for y in ys) ** 0.5
    if dx == 0 or dy == 0:
        return False
    return num / (dx * dy) >= 0.5


def _stored_charge(
    q: Query, qty: dict[str, Any], price: dict[str, Any], qty_expr: exp.Column, price_expr: exp.Column
) -> dict[str, Any] | None:
    """A numeric column on the quantity's table that is not qty × price on the sampled rows."""
    if price["table_id"] != qty["table_id"]:
        return _foreign_price_charge(q, qty, qty_expr)
    select = qty_expr.find_ancestor(exp.Select)
    if not isinstance(select, exp.Select):
        return None
    for col in _table_columns(q, qty["table_name"]).values():
        if col["name"].casefold() in (qty["name"].casefold(), price["name"].casefold()):
            continue
        if not _is_number_column(col) or re.search(r"(?:^|_)id$", col["name"], re.IGNORECASE):
            continue
        charge = exp.column(col["name"], qty_expr.table or None)
        probed = _probe_select(q, select, [qty_expr, price_expr, charge])
        if not probed:
            continue
        pairs = []
        for row in probed:
            if len(row) < 3:
                continue
            a, b, c = _number(row[0]), _number(row[1]), _number(row[2])
            if a is None or b is None or c is None:
                continue
            pairs.append((a * b, c))
        quantities = [a for a, _prod in pairs]
        charges = [c for _prod, c in pairs]
        if len(pairs) >= 12 and any(abs(prod - got) > 0.02 + 1e-6 * abs(got) for prod, got in pairs) and _correlates(quantities, charges):
            return col
    return None


def _foreign_price_charge(q: Query, qty: dict[str, Any], qty_expr: exp.Column) -> dict[str, Any] | None:
    select = qty_expr.find_ancestor(exp.Select)
    if not isinstance(select, exp.Select):
        return None
    for col in _table_columns(q, qty["table_name"]).values():
        if col["name"].casefold() == qty["name"].casefold() or not _is_number_column(col):
            continue
        if re.search(r"(?:^|_)id$", col["name"], re.IGNORECASE):
            continue
        charge = exp.column(col["name"], qty_expr.table or None)
        probed = _probe_select(q, select, [qty_expr, charge])
        if not probed:
            continue
        xs, ys = [], []
        for row in probed:
            if len(row) < 2:
                continue
            a, b = _number(row[0]), _number(row[1])
            if a is None or b is None:
                continue
            xs.append(a)
            ys.append(b)
        if _median(xs) is not None and _median(xs) > 1 and _correlates(xs, ys):
            return col
    return None


# ------------------------------------------------------------------ the question's words read against the query
# Korean words for things and dates people ask about, as the English stems table and column names use.
# Only general business words: a word added because one schema uses it would teach the check that schema.
_KO_THING: dict[str, tuple[str, ...]] = {
    "책": ("book",), "도서": ("book",), "회원": ("member",), "저자": ("author",), "작가": ("author",),
    "대출": ("loan",), "예약": ("booking", "reservation", "hold"), "주문": ("order",), "고객": ("customer",),
    "직원": ("employee", "staff"), "사원": ("employee",), "제품": ("product",), "상품": ("product",),
    "결제": ("payment",), "납부": ("payment",), "벌금": ("fine",), "지점": ("branch",), "분관": ("branch",),
    "사본": ("copy",), "환자": ("patient",), "의사": ("doctor",), "학생": ("student",), "교사": ("teacher",),
    "강좌": ("course",), "과목": ("course",), "송장": ("invoice",), "청구서": ("invoice",), "티켓": ("ticket",),
    "부서": ("department",), "매장": ("store",), "공급업체": ("supplier",), "계정": ("account",), "구독": ("subscription",),
    "방문": ("visit",), "처방": ("prescription",), "수강": ("enrollment",), "배송": ("shipment",), "리뷰": ("review",),
    "운행": ("trip",), "주행": ("trip",), "차량": ("vehicle",), "운전자": ("driver",), "기사": ("driver",),
    "차고지": ("depot",), "차고": ("depot",), "주유": ("fuel",), "정비사": ("mechanic",), "정비": ("maintenance",),
    "작업": ("job",), "수리": ("repair",), "허가": ("permit",), "진단": ("diagnosis",), "수납": ("receipt",),
    "영수증": ("receipt",), "청구": ("bill",), "약품": ("drug",),
}
_KO_DATE: dict[str, tuple[str, ...]] = {
    "준비": ("ready",), "반납": ("return",), "마감": ("due", "deadline"), "기한": ("due", "deadline"), "만기": ("due",),
    "예정": ("due", "scheduled", "planned", "expected"), "배송": ("ship", "deliver"), "발송": ("ship",), "출고": ("ship",),
    "주문": ("order",), "결제": ("paid", "payment"), "지급": ("paid",), "납부": ("paid",), "가입": ("join", "signup"),
    "입사": ("hire",), "채용": ("hire",), "퇴사": ("left", "leave"), "생성": ("create",), "등록": ("register", "enrol"),
    "수정": ("update", "modif"), "갱신": ("renew", "update"), "시작": ("start", "begin"), "종료": ("end", "close", "finish"),
    "완료": ("complete", "finish", "close"), "취소": ("cancel",), "출발": ("depart",), "도착": ("arrive",),
    "요청": ("request",), "접수": ("receive", "request"), "승인": ("approve",), "개설": ("open",), "개업": ("open",),
    "구매": ("purchase",), "구입": ("purchase",), "발행": ("issue",), "청구": ("bill",), "대출": ("borrow",),
    "생년": ("birth",), "출생": ("birth",), "만료": ("expire",), "해지": ("cancel",), "입금": ("receive", "paid"),
}
_GENERIC_TOKENS = frozenset({"on", "at", "date", "dt", "time", "ts", "timestamp", "datetime", "day", "utc", "local", "id", "of"})


def _word_stem(word: str) -> str:
    w = word.casefold()
    for suffix in ("ing", "ed", "es", "al", "ure", "s", "e"):
        if w.endswith(suffix) and len(w) - len(suffix) >= 3:
            return w[: -len(suffix)]
    return w


def _same_stem(a: str, b: str) -> bool:
    return a == b or (min(len(a), len(b)) >= 4 and (a.startswith(b) or b.startswith(a)))


def _question_stems(question: str, lexicon: dict[str, tuple[str, ...]]) -> set[str]:
    """Stems of the question's English words, and of the English words its Korean words stand for."""
    stems = {_word_stem(w) for w in re.findall(r"[a-z]+", question.casefold())}
    for ko, words in lexicon.items():
        if ko in question:
            stems.update(_word_stem(w) for w in words)
    return stems


def _name_tokens(name: str, *, drop: Iterable[str] = ()) -> set[str]:
    words = re.findall(r"[a-z]+", re.sub(r"(?<=[a-z])(?=[A-Z])", "_", name).casefold())
    dropped = {_word_stem(d) for d in drop}
    return {_word_stem(w) for w in words if w not in _GENERIC_TOKENS} - dropped


def _mentions(stems: set[str], tokens: set[str]) -> bool:
    return any(_same_stem(s, t) for s in stems for t in tokens)


def _table_for(q: Query, word: str) -> str | None:
    """The catalog table whose name holds things called *word* (singular or plural), if one does."""
    word = word.casefold()
    for table in q.tables:
        if word in _forms(table):
            return table
    # 'fuel' or 'maintenance' names fuel_logs or maintenance_jobs when only one table starts with it.
    starts = [t for t in q.tables if "_" in t.strip("_") and word in _forms(t.strip("_").split("_")[0])]
    return starts[0] if len(starts) == 1 else None


def _ko_table(q: Query, word: str) -> str | None:
    for ko, english in _KO_THING.items():
        if word == ko or word.endswith(ko):
            for name in english:
                if (table := _table_for(q, name)) is not None:
                    return table
    return None


def _named_tables(q: Query) -> set[str]:
    """Tables the question names, in English or through the Korean words above."""
    found = {t for w in re.findall(r"[a-z]+", q.question.casefold()) if (t := _table_for(q, w))}
    for ko in _KO_THING:
        if ko in q.question and (table := _ko_table(q, ko)):
            found.add(table)
    return found


# Strict and inclusive bounds. Inclusive phrases come first so 'no more than' is not read as 'more than'.
_BOUND_BEFORE = re.compile(
    r"\b(?:(?P<inc>at\s+least|at\s+most|no\s+(?:more|less|fewer|later|earlier)\s+than|not\s+(?:more|less|fewer)\s+than|"
    r"up\s+to|on\s+or\s+(?:after|before)|by)|"
    r"(?P<strict>(?:more|greater|higher|larger|longer|later|earlier|less|fewer|lower|smaller|shorter)\s+than|"
    r"over|above|under|below|exceed(?:s|ed|ing)?|after|before|beyond))\s+(?=(?P<rest>[^,.;?!]{1,60}))",
    re.IGNORECASE,
)
_BOUND_AFTER = re.compile(
    r"(?P<value>\d[\d,]*(?:\.\d+)?)\s*[A-Za-z%]{0,8}\s+(?P<inc>or\s+(?:more|less|fewer|above|below|greater|higher|lower|later|earlier)|"
    r"and\s+(?:above|up|over|below|under))\b",
    re.IGNORECASE,
)
_BOUND_KO = re.compile(
    r"(?P<value>\d{4}-\d{2}-\d{2}|\d[\d,]*(?:\.\d+)?)\s*(?:[A-Za-z%]{1,8}|[가-힣]{1,3})?\s*(?:을|를|이|가|은|는)?\s*"
    r"(?:(?P<inc>이상|이하|까지)|(?P<strict>초과|미만|넘[는은게긴어]|지난))"
)
_BOUND_KO_WORD = re.compile(r"(?P<word>[가-힣]+?)(?:일|날짜|시각|시간)?(?:을|를|보다)\s*(?P<strict>지난|넘긴|넘은|초과한|늦은|늦게)")
_VALUE = re.compile(r"(?:the\s+|a\s+|an\s+)?[$€£₩]?\s*(\d{4}-\d{2}-\d{2}(?:[ T][\d:]+)?|\d[\d,]*(?:\.\d+)?)(?![\d-])")
_FLIPPED = {exp.GT: exp.GTE, exp.GTE: exp.GT, exp.LT: exp.LTE, exp.LTE: exp.LT}
_MIRRORED = {exp.GT: exp.LT, exp.GTE: exp.LTE, exp.LT: exp.GT, exp.LTE: exp.GTE}
_SYMBOL = {exp.GT: ">", exp.GTE: ">=", exp.LT: "<", exp.LTE: "<="}


def _bounds_asked(question: str) -> list[tuple[str, bool, str | None, set[str]]]:
    """``(phrase, strict, value, word stems)`` for each bound the question states."""
    out: list[tuple[str, bool, str | None, set[str]]] = []
    for m in _BOUND_BEFORE.finditer(question):
        if re.search(r"\b(?:not|never|no)\s+$", question[: m.start()], re.IGNORECASE):
            continue  # 'not after' turns the bound around
        rest = m.group("rest")
        value = _VALUE.match(rest)
        phrase = m.group(0).strip()
        if value:
            out.append((phrase, m.group("strict") is not None, value.group(1).replace(",", ""), set()))
        elif m.group("inc") is None or not phrase.casefold().startswith("by"):
            words = re.findall(r"[a-z]+", rest.casefold())[:4]
            words = [w for w in words if w not in ("the", "their", "its", "his", "her", "a", "an", "scheduled", "planned")][:2] \
                if words[:1] != ["scheduled"] else words[:2]
            out.append((phrase, m.group("strict") is not None, None, {_word_stem(w) for w in words}))
    for m in _BOUND_AFTER.finditer(question):
        out.append((m.group(0), False, m.group("value").replace(",", ""), set()))
    for m in _BOUND_KO.finditer(question):
        out.append((m.group(0), m.group("strict") is not None, m.group("value").replace(",", ""), set()))
    for m in _BOUND_KO_WORD.finditer(question):
        stems = {_word_stem(w) for ko, words in _KO_DATE.items() if ko in m.group("word") for w in words}
        if stems:
            out.append((m.group(0), True, None, stems))
    return out


def _same_value(node: exp.Expression, value: str) -> bool:
    if not isinstance(node, exp.Literal):
        return False
    text = str(node.this)
    if text == value or text.startswith(value + " ") or text.startswith(value + "T"):
        return True
    a, b = _number(text), _number(value)
    return a is not None and b is not None and a == b


def _recursion_guard(node: exp.Expression) -> bool:
    """A comparison of the recursive CTE's own column inside its recursive step (``walk.depth < 2``):
    it stops the step that would emit the next row, so the bound it writes is reached, not cut."""
    cte = node.find_ancestor(exp.CTE)
    owner = cte.find_ancestor(exp.With) if cte is not None else None
    if owner is None or not owner.args.get("recursive"):
        return False
    name = _cte_name(cte).casefold()
    return any(isinstance(side, exp.Column) and side.table.casefold() == name for side in (_unparen(node.left), _unparen(node.right)))


def boundary_operator(q: Query) -> Iterator[Finding]:
    """'More than 50' written as >= 50, or 'at least 50' as > 50: the rows on the boundary go the wrong way."""
    if not q.question:
        return
    asked = _bounds_asked(q.question)
    if not asked:
        return
    for node in q.find(*RANGES):
        left, right = _unparen(node.left), _unparen(node.right)
        if _recursion_guard(node):
            continue  # depth < 2 in the recursive step still emits the rows at depth 2
        for phrase, strict, value, stems in asked:
            if value is not None:
                hit = _same_value(left, value) or _same_value(right, value)
            else:
                hit = any(isinstance(s, exp.Column) and _mentions(stems, _name_tokens(s.name)) for s in (left, right))
            if not hit:
                continue
            if strict == isinstance(node, (exp.GT, exp.LT)):
                break  # this comparison says what the question says; the next one may not
            kind = _FLIPPED[type(node)]
            a, b = node.left, node.right
            if isinstance(left, exp.Literal) and not isinstance(right, exp.Literal):
                kind, a, b = _MIRRORED[kind], b, a  # 50 < x reads x > 50
            fixed = kind(this=a.copy(), expression=b.copy())
            kind = "a strict" if strict else "an inclusive"
            logger.info("sql pitfalls: boundary_operator: %r read as %s bound", phrase, "strict" if strict else "inclusive")
            yield Finding(
                "boundary_operator",
                f"The question says '{phrase}', {kind} bound, but {q.sql(node)} uses the {_SYMBOL[type(node)]} operator, "
                f"so rows equal to the bound are {'kept' if strict else 'dropped'}. Write {q.sql(fixed)}.",
            )
            break


def _is_date_column(col: dict[str, Any]) -> bool:
    dtype = str(col.get("data_type") or "").upper()
    return bool(_date_notation(col)) or "DATE" in dtype or "TIME" in dtype


def date_column_choice(q: Query) -> Iterator[Finding]:
    """The question names one date of a table with several ('ready date') and the query filters on another."""
    if not q.question:
        return
    stems = _question_stems(q.question, _KO_DATE)
    used: dict[str, dict[str, dict[str, Any]]] = {}
    referenced: set[tuple[str, str]] = set()
    for node in q.find(exp.Column):
        meta = _column_meta(q, node)
        if meta is None:
            continue
        key = (meta["table_name"].casefold(), meta["name"].casefold())
        referenced.add(key)
        if _is_date_column(meta) and node.find_ancestor(exp.Where, exp.Having) is not None:
            used.setdefault(key[0], {})[key[1]] = meta
    for table, cols in used.items():
        if len(cols) != 1:
            continue
        chosen = next(iter(cols.values()))
        drop = _forms(table)
        if _mentions(stems, _name_tokens(chosen["name"], drop=drop)):
            continue
        scored: dict[int, list[dict[str, Any]]] = {}
        for c in _table_columns(q, table).values():
            if not _is_date_column(c) or (table, c["name"].casefold()) in referenced:
                continue
            tokens = _name_tokens(c["name"], drop=drop) | _name_tokens(c.get("description") or "", drop=drop)
            hits = sum(1 for t in tokens if _mentions(stems, {t}))
            if hits:
                scored.setdefault(hits, []).append(c)
        # 'scheduled arrival' names scheduled_arrival on two words and arrive_at on one: the closer one wins.
        better = scored[max(scored)] if scored else []
        if len(better) != 1:
            continue
        logger.info("sql pitfalls: date_column_choice: %s.%s used, question names %s", table, chosen["name"], better[0]["name"])
        yield Finding(
            "date_column_choice",
            f"The question names the date in {better[0]['name']}, but the query filters on {_name(chosen)}, another "
            f"date column of {table}. Filter on {_name(better[0])} instead.",
        )
        return


_COUNT_KO = re.compile(r"([가-힣]+?)(?:은|는|이|가|을|를|도)?\s*(?:모두\s*|총\s*)?몇\s*(?:명|권|개|건|대|곳|가지|번|회)")
_WITHOUT_EN = re.compile(r"\b(?:without|with\s+no|ha(?:ve|s|d)\s+no|ha(?:ve|s|d)\s+never\s+had)\s+(?:any\s+|a\s+|an\s+)?([a-z]+)", re.IGNORECASE)
_WITHOUT_KO = re.compile(r"([가-힣]+?)\s*(?:기록|내역|이력)?(?:이|가|은|는|도)?\s*(?:한\s*(?:건|번|개|권|명|회)도\s*)?(?:없는|없었던)")


def _counted_table(q: Query) -> str | None:
    hit = re.search(r"\b(?:how\s+many|number\s+of)\s+((?:[a-z]+\s*){1,3})", q.question, re.IGNORECASE)
    if hit:
        for word in re.findall(r"[a-z]+", hit.group(1).casefold()):
            if (table := _table_for(q, word)) is not None:
                return table
        return None
    ko = _COUNT_KO.search(q.question)
    return _ko_table(q, ko.group(1)) if ko else None


def _anti_tables(q: Query) -> set[str]:
    """Tables a NOT EXISTS, NOT IN or LEFT JOIN ... IS NULL tests for missing rows."""
    out: set[str] = set()
    for node in q.find(exp.Not):
        inner = _unparen(node.this)
        if isinstance(inner, exp.Exists) or (isinstance(inner, exp.In) and inner.args.get("query") is not None):
            out |= {t.name.casefold() for t in inner.find_all(exp.Table)}
    for _scope, select in q.selects:
        where = select.args.get("where")
        nulls = {c.table.casefold() for t in (_conjuncts(where.this) if where else ())
                 if isinstance(t, exp.Is) and isinstance(t.expression, exp.Null) and isinstance(c := _unparen(t.this), exp.Column)}
        for join in select.args.get("joins") or []:
            if join.side == "LEFT" and isinstance(join.this, exp.Table) and join.this.alias_or_name.casefold() in nulls:
                out.add(join.this.name.casefold())
    return out


def target_table(q: Query) -> Iterator[Finding]:
    """'How many books' counted on authors, or 'members without loans' tested against holds."""
    if not q.question:
        return
    read = _read_tables(q)
    counted = _counted_table(q)
    if counted and counted not in read and q.find(exp.Count):
        for count in q.find(exp.Count):
            arg = _unparen(count.this) if count.this is not None else None
            arg = _unparen(arg.this) if isinstance(arg, exp.Distinct) and arg.expressions == [] else arg
            if isinstance(arg, exp.Distinct):
                arg = arg.expressions[0] if arg.expressions else None
            meta = _column_meta(q, arg) if isinstance(arg, exp.Column) else None
            if meta and any(p.casefold() == counted for s, p, _k in _parents(q, meta["table_name"]) if s.casefold() == meta["name"].casefold()):
                return  # COUNT(DISTINCT customer_id) on orders counts customers
            if meta and _forms(counted)[0] in meta["name"].casefold():
                return
        grain = sorted(read)[0] if len(read) == 1 else ", ".join(sorted(read))
        yield Finding(
            "target_table",
            f"The question counts {_forms(counted)[1]}, but the query never reads the {counted} table; it counts rows "
            f"of {grain}. Count {counted} rows, joining {counted} to the tables that hold the condition.",
        )
        return
    anti = _anti_tables(q)
    if not anti:
        return
    wanted = None
    for m in _WITHOUT_EN.finditer(q.question):
        wanted = wanted or _table_for(q, m.group(1))
    for m in _WITHOUT_KO.finditer(q.question):
        wanted = wanted or _ko_table(q, m.group(1))
    if wanted and wanted not in read:
        yield Finding(
            "target_table",
            f"The question asks for rows without {_forms(wanted)[1]}, but the query tests for missing rows in "
            f"{', '.join(sorted(anti))}, not in the {wanted} table. Test {wanted} instead: NOT EXISTS (SELECT 1 FROM "
            f"{wanted} WHERE ...).",
        )


def join_path(q: Query) -> Iterator[Finding]:
    """A dimension reached through another table than the one the question ties it to."""
    if not q.question or not q.relations:
        return
    named = _named_tables(q)
    if not named:
        return
    stems = _question_stems(q.question, {})
    read = _read_tables(q)
    into: dict[str, list[tuple[str, str]]] = {}
    for r in q.relations:
        if r["source_table"].casefold() != r["target_table"].casefold():
            into.setdefault(r["target_table"].casefold(), []).append((r["source_table"].casefold(), r["source_column"]))
    joins: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for node in q.find(exp.EQ):
        if node.find_ancestor(exp.Join, exp.Where) is None:
            continue
        sides = [_column_meta(q, s) if isinstance(s := _unparen(x), exp.Column) else None for x in (node.left, node.right)]
        if None not in sides:
            joins += [(sides[0], sides[1]), (sides[1], sides[0])]
    # Foreign keys the query already follows into each table: a table joined through the named path
    # as well is not reached through the wrong one only.
    followed = {(k["table_name"].casefold(), f["table_name"].casefold(), f["name"].casefold()) for f, k in joins}
    for fk, key in joins:
        dim = key["table_name"].casefold()
        via = fk["table_name"].casefold()
        if (via, fk["name"]) not in [(s, c) for s, c in into.get(dim, [])] or via == dim:
            continue
        others = [(s, c) for s, c in into.get(dim, []) if s not in (via, dim) and s in named
                  and (dim, s, c.casefold()) not in followed]
        if not others or via in named or _mentions(stems, _name_tokens(fk["name"], drop=_forms(dim))):
            continue
        linked = {r["target_table"].casefold() for r in q.relations if r["source_table"].casefold() in read} | {
            r["source_table"].casefold() for r in q.relations if r["target_table"].casefold() in read}
        other, column = next(((s, c) for s, c in others if s in linked), (None, None))
        if other is None:
            continue
        logger.info("sql pitfalls: join_path: %s reached through %s.%s, question names %s", dim, via, fk["name"], other)
        yield Finding(
            "join_path",
            f"The query reaches {dim} through {via}.{fk['name']}, but the question speaks of the {_forms(other)[0]}'s "
            f"{_forms(dim)[0]}. Join {other} and use {other}.{column} = {dim}.{key['name']} instead.",
        )
        return


_PROPER_NAME = re.compile(r"(?<![A-Za-z])([A-Z][a-z]+(?:[-'][A-Za-z]+)?(?:\s+[A-Z][a-z]+(?:[-'][A-Za-z]+)?)+)")
_PREFIX_ASKED = re.compile(r"\b(?:start|begin|end)(?:s|ing|ning)?\s+with\b|\bcontain|\binclud|\bprefix|\bsuffix|"
                           r"(?:으로|로)\s*(?:시작|끝)|포함|들어가", re.IGNORECASE)
_QUESTION_WORDS = frozenset({
    "how", "what", "which", "who", "whom", "whose", "when", "where", "why", "list", "show", "find", "return", "give",
    "count", "for", "the", "in", "of", "did", "does", "do", "is", "are", "was", "were", "has", "have", "had", "can",
    "could", "will", "would", "should", "tell", "get", "name", "including", "excluding",
})
_POSSESSIVE = re.compile(r"(?:'s|’s|')$")


def _prefix_asked(question: str, core: str) -> bool:
    """The question asks for a prefix, suffix or substring of *core* itself ('names starting with Mia').

    The phrase counts only next to the text the pattern holds: 'including cancelled ones' elsewhere in
    the question says nothing about how a name is matched.
    """
    folded, word = question.casefold(), core.strip().casefold()
    for m in _PREFIX_ASKED.finditer(question):
        after = " ".join(re.findall(r"[^\s'\"‘’“”]+", folded[m.end():])[:4])
        before = folded[max(0, m.start() - len(word) - 6): m.start()]
        if word and (word in after or word in before):
            return True
    return False


def _name_span(words: list[str], part: list[str], pattern: str) -> list[str] | None:
    """The words of the named value the LIKE pattern cuts: from the part on for 'X%', up to it for '%X'."""
    folded = [w.casefold() for w in words]
    for i in range(len(words) - len(part) + 1):
        if folded[i:i + len(part)] != part:
            continue
        if not pattern.startswith("%"):
            span = words[i:]
        elif not pattern.endswith("%"):
            span = words[: i + len(part)]
        else:
            span = words
        return span if len(span) > len(part) else None
    return None


def _split_partner(q: Query, col: dict[str, Any]) -> dict[str, Any] | None:
    """The last-name column beside a first-name column, or the reverse."""
    name = col["name"].casefold()
    first = re.search(r"first|given|fore", name)
    last = re.search(r"last|sur|family", name)
    if not first and not last:
        return None
    pattern = r"last|sur|family" if first else r"first|given|fore"
    stem = re.sub(r"first|given|fore|last|sur|family", "", name)
    for other in _table_columns(q, col["table_name"]).values():
        lname = other["name"].casefold()
        if re.search(pattern, lname) and re.sub(pattern, "", lname) == stem:
            return other
    return None


def name_prefix(q: Query) -> Iterator[Finding]:
    """'Alice Nguyen' matched with LIKE 'Alice%', which also matches every other Alice."""
    if not q.question:
        return
    names = []
    for m in _PROPER_NAME.finditer(q.question.replace("’", "'")):
        words = [_POSSESSIVE.sub("", w) for w in m.group(1).split()]
        while words and words[0].casefold() in _QUESTION_WORDS:
            words = words[1:]
        if len(words) >= 2:
            names.append(words)
    if not names:
        return
    for like in q.find(exp.Like, exp.ILike):
        column, pattern = _unparen(like.this), _unparen(like.expression)
        if not isinstance(column, exp.Column) or not isinstance(pattern, exp.Literal) or not pattern.is_string:
            continue
        text = str(pattern.this)
        core = text.strip("%")
        if core == text or "%" in core or "_" in core or not core.strip():
            continue
        if _prefix_asked(q.question, core):
            continue
        part = core.strip().casefold().split()
        full = next((span for n in names if (span := _name_span(n, part, text)) is not None), None)
        if full is None:
            continue
        logger.info("sql pitfalls: name_prefix: %d-word name matched by %d word(s)", len(full), len(part))
        meta = _column_meta(q, column)
        whole = " ".join(full)
        partner = _split_partner(q, meta) if meta else None
        if partner is not None and len(full) == 2:
            first_col, last_col = (meta, partner) if re.search(r"first|given|fore", meta["name"], re.I) else (partner, meta)
            prefix = column.table + "." if column.table else ""
            fix = f"{prefix}{first_col['name']} = '{full[0]}' AND {prefix}{last_col['name']} = '{full[1]}'"
        else:
            fix = f"{q.sql(column)} = '{whole}'"
        evidence = ""
        if meta and not meta.get("pii"):
            shown = [meta, partner] if partner is not None and not partner.get("pii") else [meta]
            table = exp.table_(meta["table_name"], db=meta.get("schema_name") or None)
            inner = exp.select(*(exp.column(c["name"]) for c in shown)).distinct().from_(table).where(
                exp.Like(this=exp.column(meta["name"]), expression=exp.Literal.string(text))).limit(50)
            rows = _probe_rows(q, inner)
            if rows is not None and len(rows) == 1 and sorted(str(v).casefold() for v in rows[0]) == sorted(
                w.casefold() for w in (full if len(shown) == 2 else [whole])
            ):
                continue  # the pattern matches only the named value in this data
            if rows and len(rows) >= 2:
                evidence = f" In the data it matches {len(rows)} different values of {', '.join(_name(c) for c in shown)}."
        yield Finding(
            "name_prefix",
            f"The question names '{whole}', but {q.sql(like)} matches only part of that name, so other values that share "
            f"that part match too.{evidence} Write {fix}.",
        )
        return


_PERIOD_START = re.compile(r"(\d{4})-(\d{2})-01")


def _range_sides(node: exp.Expression) -> tuple[exp.Expression, type, exp.Literal] | None:
    """``(subject, operator, literal)`` with the subject on the left: '2024-06-01' < d reads d > '2024-06-01'."""
    left, right = _unparen(node.left), _unparen(node.right)
    if isinstance(right, exp.Literal) and not isinstance(left, exp.Literal):
        return left, type(node), right
    if isinstance(left, exp.Literal) and not isinstance(right, exp.Literal):
        return right, _MIRRORED[type(node)], left
    return None


def period_edge(q: Query) -> Iterator[Finding]:
    """A month or year range cut with the wrong operator at a period edge.

    'In June 2024' written as d > '2024-06-01' drops June 1, and d <= '2024-07-01' adds July 1. It
    speaks only for a range (both ends bound the same column), a literal on the first day of a month,
    and a question that names the period's year but not that exact day.
    """
    if not q.question:
        return
    for _scope, select in q.selects:
        where = select.args.get("where")
        if where is None:
            continue
        ranges: dict[str, list[tuple[exp.Expression, type, exp.Literal]]] = {}
        for term in _conjuncts(where.this):
            if isinstance(term, RANGES) and (sides := _range_sides(term)):
                ranges.setdefault(q.sql(sides[0]), []).append((term, sides[1], sides[2]))
        for bounds in ranges.values():
            if not any(op in (exp.GT, exp.GTE) for _t, op, _l in bounds) or not any(op in (exp.LT, exp.LTE) for _t, op, _l in bounds):
                continue
            for term, op, lit in bounds:
                text = str(lit.this)
                m = _PERIOD_START.fullmatch(text)
                if not lit.is_string or not m or text in q.question or not re.search(rf"(?<!\d){m.group(1)}(?!\d)", q.question):
                    continue
                if op is exp.GT:
                    effect, fix = f"drops {text}, the first day of the period", ">="
                elif op is exp.LTE:
                    effect, fix = f"adds {text}, the first day of the next period", "<"
                else:
                    continue
                logger.info("sql pitfalls: period_edge: %s", q.sql(term))
                yield Finding(
                    "period_edge",
                    f"{q.sql(term)} {effect}: a period runs from its first day (>=) up to the first day of the next "
                    f"one (<). Use {fix} with {text}.",
                )


def rank_cut(q: Query) -> Iterator[Finding]:
    """'Top 3' kept with ROW_NUMBER() < 3, which keeps two rows per group."""
    if not q.question:
        return
    stated = {_number(n) for n in re.findall(r"(?<![\d-])(\d+)(?![\d-])", q.question)}
    for scope, select in q.selects:
        ranked: dict[str, exp.Expression] = {}
        for source in scope.sources.values():
            inner = source.expression if isinstance(source, Scope) else None
            for p in inner.expressions if isinstance(inner, exp.Select) else ():
                if isinstance(p, exp.Alias) and isinstance(p.this, exp.Window) and isinstance(p.this.this, RANKS):
                    ranked[p.alias.casefold()] = p
        where = select.args.get("where")
        for term in _conjuncts(where.this) if where is not None and ranked else ():
            sides = _range_sides(term) if isinstance(term, RANGES) else None
            if not sides or not isinstance(sides[0], exp.Column) or sides[0].name.casefold() not in ranked:
                continue
            subject, op, lit = sides
            n = _number(lit.this)
            if op is exp.LT and n in stated and n and n > 1:
                logger.info("sql pitfalls: rank_cut: %s", q.sql(term))
                yield Finding(
                    "rank_cut",
                    f"The question asks for {int(n)} per group, but {q.sql(term)} keeps rank {int(n) - 1} and above "
                    f"only, {int(n) - 1} rows. Write {subject.sql(dialect=q.dialect)} <= {int(n)}.",
                )


def self_comparison(q: Query) -> Iterator[Finding]:
    """A column compared with itself: x > x never holds and x = x holds for every non-NULL row."""
    for node in q.find(*COMPARISONS):
        left, right = _unparen(node.left), _unparen(node.right)
        if isinstance(left, exp.Column) and isinstance(right, exp.Column) and q.sql(left) == q.sql(right) \
                and left.table and not node.find_ancestor(exp.Join):
            logger.info("sql pitfalls: self_comparison: %s", q.sql(node))
            yield Finding(
                "self_comparison",
                f"{q.sql(node)} compares a column with itself, so it is the same for every row. Compare with the "
                f"other column the question names.",
                certain=True,
            )
            return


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
    unused_join_fan_out,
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
    fts_rank_order,
    relation_type_missing,
    relation_direction,
    unverified_rows,
    stale_facts,
    text_vs_number,
    date_function_on_text,
    text_date_arithmetic,
    weekday_code,
    bare_column,
    null_concatenation,
    average_null_as_zero,
    count_case_else,
    per_row_rounding,
    month_end_cut_off,
    range_across_columns,
    time_zone_day,
    inner_after_outer_join,
    inner_join_drops_rows,
    self_join_pairs,
    union_column_order,
    subtree_filter,
    derived_column,
    count_without_distinct,
    missing_filter,
    stated_list_value,
    per_group_limit,
    order_grain_average,
    ratio_average,
    rate_added_to_amount,
    distinct_before_sum,
    window_range_frame,
    middle_row_offset,
    average_skips_empty_groups,
    mixed_measure,
    signed_kind,
    integer_share,
    both_values,
    never_through_join,
    snapshot_level,
    month_trend,
    first_without_min,
    current_without_end,
    wrong_date_column,
    negative_state,
    named_flag,
    dropped_status,
    age_from_year,
    duration_from_part,
    growth_on_new_period,
    unit_in_name,
    count_entities_ko,
    per_group_top_ko,
    line_amount,
    boundary_operator,
    date_column_choice,
    target_table,
    join_path,
    name_prefix,
    period_edge,
    rank_cut,
    self_comparison,
)
