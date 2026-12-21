#!/usr/bin/env python3
"""Does ``validate_sql`` catch mistakes it was never shown, on queries it was never tuned for?

``sql_pitfalls.json`` holds about 200 hand-written wrong queries, and each set reached 100% only after
checks were written for it. This benchmark makes its wrong queries by machine instead. It takes every
correct query of the eight schemas (the ``right`` side of each pair and every ``clean`` query) and
applies general mutation operators to its syntax tree:

* ``boundary_flip``      a bound the question states (its value appears in the question) turns strict <-> inclusive
* ``negative_state``     in a question that negates ("not", "without", "제외", ...) a negative condition is dropped or inverted
* ``sibling_fk``         a join through one foreign key is moved to a sibling key of the same table to the same target
* ``fan_out_join``       a one-to-many child table that the query never reads is joined in, multiplying rows
* ``not_in_nullable``    NOT EXISTS (correlated) becomes NOT IN over a column that holds NULLs
* ``date_column_swap``   a date filter the question names moves to another date column of the same table
* ``literal_case``       a string literal compared with a column changes case
* ``literal_scale``      a number the question states is compared at x100 or /100
* ``like_prefix_shrink`` a LIKE prefix the question states loses its last characters
* ``drop_named_value``   a filter on a value the question names is dropped

Each operator changes only what the question or the schema pins down, so the mutant is a mistake a
careful reader could see. Both the original and the mutant are run on the database; a mutant whose
result equals the original's is not a wrong query and is dropped. The operators and the order are
seeded, so every run makes the same mutants.

A mutant counts as caught when ``validate_sql`` returns an error or a warning for it. An original that
gets one is a false alarm. An exception from ``validate_sql`` is an error.

    uv run python benchmarks/sql_mutations.py
    uv run python benchmarks/sql_mutations.py --min-pairs 1000 --min-recall 0.8 --max-false-positives 0 --max-errors 0 --max-mean-ms 50
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sqlite3
import sys
import tempfile
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

import sqlglot
from sqlglot import exp

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sql_pitfalls as sp  # noqa: E402

FIRST_CONTACT = Path(__file__).resolve().parent / "sql_mutations_first_contact.json"
SEED = 314
STEP_LIMIT = 4_000_000  # sqlite VM steps before a query is given up as too slow
OPERATORS = (
    "boundary_flip",
    "negative_state",
    "sibling_fk",
    "fan_out_join",
    "not_in_nullable",
    "date_column_swap",
    "literal_case",
    "literal_scale",
    "like_prefix_shrink",
    "drop_named_value",
)
_NEGATION = re.compile(
    r"\b(?:not|never|without|except|excluding|exclude|other\s+than|un[a-z]+|non[a-z-]*|no)\b|n't|"
    r"제외|아닌|않은|않는|안\s|없는|미[가-힣]|빼고|말고",
    re.IGNORECASE,
)
_DATE_NAME = re.compile(r"(?:_on|_at|_date|date|_day|_time|_month)$", re.IGNORECASE)
_DATE_VALUE = re.compile(r"^\d{4}-\d{2}(-\d{2})?|^\d{2}/\d{2}/\d{4}")
_GENERIC = {"on", "at", "date", "day", "time", "id", "of", "the"}


# ------------------------------------------------------------------ schema
@dataclass
class Schema:
    columns: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)  # table -> column -> info
    fks: list[tuple[str, str, str, str]] = field(default_factory=list)  # (table, column, target table, target column)
    pks: dict[str, list[str]] = field(default_factory=dict)

    def fk(self, table: str, column: str) -> tuple[str, str] | None:
        for t, c, tt, tc in self.fks:
            if t == table and c == column:
                return tt, tc
        return None

    def children(self, table: str) -> list[tuple[str, str, str]]:
        """``(child table, child column, parent column)`` for each table that points at *table*."""
        return [(t, c, tc) for t, c, tt, tc in self.fks if tt == table and t != table]


def read_schema(con: sqlite3.Connection) -> Schema:
    schema = Schema()
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
    for table in tables:
        key = table.casefold()
        cols: dict[str, dict[str, Any]] = {}
        for _cid, name, dtype, notnull, _default, pk in con.execute(f'PRAGMA table_info("{table}")'):
            sample = con.execute(f'SELECT "{name}" FROM "{table}" WHERE "{name}" IS NOT NULL LIMIT 1').fetchone()
            nulls = con.execute(f'SELECT COUNT(*) FROM "{table}" WHERE "{name}" IS NULL').fetchone()[0]
            value = sample[0] if sample else None
            is_date = ("DATE" in (dtype or "").upper() or "TIME" in (dtype or "").upper()
                       or (isinstance(value, str) and bool(_DATE_VALUE.match(value)))) and bool(_DATE_NAME.search(name) or "DATE" in (dtype or "").upper())
            cols[name.casefold()] = {"name": name, "type": (dtype or "").upper(), "notnull": bool(notnull), "pk": pk,
                                     "nulls": nulls, "date": is_date, "text": isinstance(value, str)}
            if pk:
                schema.pks.setdefault(key, []).append(name.casefold())
        schema.columns[key] = cols
        for row in con.execute(f'PRAGMA foreign_key_list("{table}")'):
            target, column, to = row[2], row[3], row[4]
            target_pk = to or next((c for c, i in schema.columns.get(target.casefold(), {}).items() if i["pk"]), None)
            if target_pk is None:
                info = con.execute(f'PRAGMA table_info("{target}")').fetchall()
                target_pk = next((r[1] for r in info if r[5]), None)
            if target_pk:
                schema.fks.append((key, column.casefold(), target.casefold(), str(target_pk).casefold()))
    return schema


def add_reviewed_joins(schema: Schema, svc: Any, database: str) -> None:
    """Joins the ontology accepted beyond the declared keys (a reviewed role such as a delivery city)."""
    for rel in svc.list_relationships(datasource=database, status="accepted")["relationships"]:
        source, target = rel["source"].casefold().split("."), rel["target"].casefold().split(".")
        entry = (source[-2], source[-1], target[-2], target[-1])
        if entry not in schema.fks and source[-2] in schema.columns and target[-2] in schema.columns:
            schema.fks.append(entry)


# ------------------------------------------------------------------ helpers
def _aliases(select: exp.Expression) -> dict[str, str]:
    """alias -> table name for the tables read by *select* itself (not its subqueries)."""
    out: dict[str, str] = {}
    for table in select.find_all(exp.Table):
        if table.find_ancestor(exp.Select) is select:
            out[table.alias_or_name.casefold()] = table.name.casefold()
    return out


def _owner(column: exp.Column, schema: Schema) -> str | None:
    """The stored table a column reads, by its qualifier or by the only table of its SELECT that has it."""
    select = column.find_ancestor(exp.Select)
    if select is None:
        return None
    names = _aliases(select)
    outer = select.parent_select if hasattr(select, "parent_select") else None
    while outer is not None:  # correlated references
        for alias, table in _aliases(outer).items():
            names.setdefault(alias, table)
        outer = outer.find_ancestor(exp.Select)
    if column.table:
        return names.get(column.table.casefold())
    owners = {t for t in names.values() if column.name.casefold() in schema.columns.get(t, {})}
    return owners.pop() if len(owners) == 1 else None


def _literal_text(node: exp.Expression) -> str | None:
    return str(node.this) if isinstance(node, exp.Literal) else None


def _in_question(value: str, question: str) -> bool:
    if not question or not value:
        return False
    plain = question.replace(",", "")
    if _DATE_VALUE.match(value):
        # A period the question names ('in June 2024', '2024년 3월') pins its own start and end dates.
        return value[:10] in plain or re.search(rf"(?<!\d){value[:4]}(?!\d)", plain) is not None
    try:
        number = float(value)
    except ValueError:
        return value.casefold() in question.casefold()
    for found in re.findall(r"\d+(?:\.\d+)?", plain):
        if float(found) == number:
            return True
    return False


def _stems(text: str) -> set[str]:
    return {w[:4] for w in re.findall(r"[a-z]+", text.casefold()) if len(w) >= 3 and w not in _GENERIC}


def _conjunct_parent(node: exp.Expression) -> exp.Expression | None:
    """The WHERE clause *node* is a top-level AND conjunct of, if it is one."""
    parent = node.parent
    while isinstance(parent, (exp.And, exp.Paren)):
        parent = parent.parent
    return parent if isinstance(parent, exp.Where) else None


def _drop(tree: exp.Expression, node: exp.Expression) -> exp.Expression | None:
    """*tree* without the WHERE conjunct *node* (a copy; the original is untouched)."""
    if _conjunct_parent(node) is None:
        return None
    path = _path(tree, node)
    clone = tree.copy()
    target = _follow(clone, path)
    where = _conjunct_parent(target)
    if where.this is target or (isinstance(where.this, exp.Paren) and where.this.this is target):
        where.pop()
    else:
        parent = target.parent
        while isinstance(parent, exp.Paren):
            target, parent = parent, parent.parent
        other = parent.expression if parent.this is target else parent.this
        parent.replace(other)
    return clone


def _path(tree: exp.Expression, node: exp.Expression) -> list[int]:
    nodes = list(tree.walk())
    return [next(i for i, n in enumerate(nodes) if n is node)]


def _follow(tree: exp.Expression, path: list[int]) -> exp.Expression:
    return list(tree.walk())[path[0]]


def _swap(tree: exp.Expression, node: exp.Expression, make: Callable[[exp.Expression], exp.Expression]) -> exp.Expression:
    clone = tree.copy()
    target = _follow(clone, _path(tree, node))
    target.replace(make(target.copy()))
    return clone


# ------------------------------------------------------------------ operators
Op = Iterator[exp.Expression]
_STRICT = {exp.GT: exp.GTE, exp.GTE: exp.GT, exp.LT: exp.LTE, exp.LTE: exp.LT}


def boundary_flip(tree: exp.Expression, question: str, schema: Schema, rng: random.Random) -> Op:
    for node in list(tree.find_all(*_STRICT)):
        if any(_in_question(t, question) for side in (node.left, node.right) if (t := _literal_text(side)) is not None):
            yield _swap(tree, node, lambda n: _STRICT[type(n)](this=n.left, expression=n.right))


def negative_state(tree: exp.Expression, question: str, schema: Schema, rng: random.Random) -> Op:
    if not _NEGATION.search(question or ""):
        return
    for node in list(tree.find_all(exp.NEQ, exp.Not, exp.Is)):
        if isinstance(node, exp.Not) and not isinstance(node.this, (exp.In, exp.EQ, exp.Like, exp.Is)):
            continue
        if isinstance(node, exp.Is) and isinstance(node.parent, exp.Not):
            continue
        if _conjunct_parent(node) is None:
            continue
        dropped = _drop(tree, node)
        if dropped is not None:
            yield dropped
        if isinstance(node, exp.NEQ):
            yield _swap(tree, node, lambda n: exp.EQ(this=n.left, expression=n.right))
        elif isinstance(node, exp.Not):
            yield _swap(tree, node, lambda n: n.this)
        else:
            yield _swap(tree, node, lambda n: exp.Not(this=n))


def sibling_fk(tree: exp.Expression, question: str, schema: Schema, rng: random.Random) -> Op:
    for node in list(tree.find_all(exp.EQ)):
        if node.find_ancestor(exp.Join, exp.Where) is None:
            continue
        for fk_side, key_side in ((node.left, node.right), (node.right, node.left)):
            if not isinstance(fk_side, exp.Column) or not isinstance(key_side, exp.Column):
                continue
            table = _owner(fk_side, schema)
            target = _owner(key_side, schema)
            if table is None or target is None or schema.fk(table, fk_side.name.casefold()) != (target, key_side.name.casefold()):
                continue
            for t, c, tt, tc in schema.fks:
                if t == table and tt == target and tc == key_side.name.casefold() and c != fk_side.name.casefold():
                    name = schema.columns[t][c]["name"]
                    yield _swap(tree, fk_side, lambda n, name=name: exp.column(name, table=n.table or None))


def fan_out_join(tree: exp.Expression, question: str, schema: Schema, rng: random.Random) -> Op:
    if not isinstance(tree, exp.Select) or tree.args.get("with"):
        return
    read = {t.name.casefold() for t in tree.find_all(exp.Table)}
    if tree.args.get("distinct") is not None:
        return
    candidates = []
    for alias, table in _aliases(tree).items():
        pk = schema.pks.get(table, [])
        for child, column, parent_column in schema.children(table):
            if child in read or [parent_column] != pk:
                continue
            candidates.append((alias, child, column, parent_column))
    for n, (alias, child, column, parent_column) in enumerate(candidates):
        for side in (None, "LEFT"):
            name = f"mx{n}"
            on = exp.EQ(this=exp.column(schema.columns[child][column]["name"], table=name),
                        expression=exp.column(schema.columns[_aliases(tree)[alias]][parent_column]["name"], table=alias))
            yield tree.copy().join(exp.to_table(child).as_(name), on=on, join_type=side, copy=False)


def not_in_nullable(tree: exp.Expression, question: str, schema: Schema, rng: random.Random) -> Op:
    for node in list(tree.find_all(exp.Not)):
        exists = node.this
        if not isinstance(exists, exp.Exists) or not isinstance(exists.this, exp.Select):
            continue
        inner = exists.this
        where = inner.args.get("where")
        if where is None:
            continue
        inner_tables = _aliases(inner)
        for eq in where.find_all(exp.EQ):
            if _conjunct_parent(eq) is None or eq.find_ancestor(exp.Select) is not inner:
                continue
            sides = (eq.left, eq.right)
            if not all(isinstance(s, exp.Column) for s in sides):
                continue
            mine = [s for s in sides if s.table.casefold() in inner_tables or (not s.table and _owner(s, schema) in inner_tables.values())]
            theirs = [s for s in sides if s not in mine]
            if len(mine) != 1 or len(theirs) != 1:
                continue
            table = _owner(mine[0], schema)
            if table is None or not schema.columns[table][mine[0].name.casefold()]["nulls"]:
                continue

            def rewrite(n: exp.Expression, eq=eq, mine=mine[0], theirs=theirs[0]) -> exp.Expression:
                sub = n.this.this.copy()
                for e in sub.find_all(exp.EQ):
                    if e.sql() == eq.sql():
                        rest = _drop(sub, e)
                        sub = rest if rest is not None else sub
                        break
                sub.set("expressions", [mine.copy()])
                return exp.Not(this=exp.In(this=theirs.copy(), query=exp.Subquery(this=sub)))

            yield _swap(tree, node, rewrite)


def date_column_swap(tree: exp.Expression, question: str, schema: Schema, rng: random.Random) -> Op:
    words = _stems(question)
    if not words:
        return
    for column in list(tree.find_all(exp.Column)):
        if column.find_ancestor(exp.Where) is None:
            continue
        table = _owner(column, schema)
        info = schema.columns.get(table or "", {}).get(column.name.casefold())
        if not info or not info["date"]:
            continue
        own = _stems(column.name.replace("_", " ")) - _stems(table or "")
        if not own & words:
            continue  # the question does not name this date
        for other in schema.columns[table].values():
            if other["date"] and other["name"].casefold() != column.name.casefold():
                yield _swap(tree, column, lambda n, name=other["name"]: exp.column(name, table=n.table or None))


def _compared_literals(tree: exp.Expression, schema: Schema) -> Iterator[tuple[exp.Literal, str]]:
    for node in tree.find_all(exp.EQ, exp.NEQ, exp.In):
        if isinstance(node, exp.In):
            subject, literals = node.this, [e for e in node.expressions if isinstance(e, exp.Literal)]
        else:
            pair = [s for s in (node.left, node.right)]
            subject = next((s for s in pair if isinstance(s, exp.Column)), None)
            literals = [s for s in pair if isinstance(s, exp.Literal)]
        if isinstance(subject, exp.Column) and (table := _owner(subject, schema)):
            info = schema.columns[table].get(subject.name.casefold())
            if info and info["text"]:
                for literal in literals:
                    if literal.is_string:
                        yield literal, table


def literal_case(tree: exp.Expression, question: str, schema: Schema, rng: random.Random) -> Op:
    for literal, _table in list(_compared_literals(tree, schema)):
        text = str(literal.this)
        for changed in dict.fromkeys((text.upper(), text.capitalize() if text != text.capitalize() else text.lower())):
            if changed != text:
                yield _swap(tree, literal, lambda n, changed=changed: exp.Literal.string(changed))


def literal_scale(tree: exp.Expression, question: str, schema: Schema, rng: random.Random) -> Op:
    for node in list(tree.find_all(*_STRICT)):
        subject = next((s for s in (node.left, node.right) if isinstance(s, exp.Column)), None)
        table = _owner(subject, schema) if subject is not None else None
        info = schema.columns.get(table or "", {}).get(subject.name.casefold()) if subject is not None else None
        if info is None or info["pk"] or schema.fk(table, subject.name.casefold()):
            continue  # keys are not amounts
        for side in (node.left, node.right):
            if isinstance(side, exp.Literal) and not side.is_string and _in_question(str(side.this), question):
                value = float(side.this)
                if value == 0:
                    continue
                for factor in (100, 0.01):
                    scaled = value * factor
                    text = str(int(scaled)) if scaled == int(scaled) else repr(round(scaled, 6))
                    yield _swap(tree, side, lambda n, text=text: exp.Literal.number(text))


def like_prefix_shrink(tree: exp.Expression, question: str, schema: Schema, rng: random.Random) -> Op:
    for like in list(tree.find_all(exp.Like)):
        pattern = like.expression
        if not isinstance(pattern, exp.Literal) or not pattern.is_string:
            continue
        text = str(pattern.this)
        core = text.rstrip("%")
        if core == text or "%" in core or "_" in core or len(core) < 3 or not _in_question(core, question):
            continue
        shorter = core.split()[0] if " " in core else core[: max(2, len(core) - 2)]
        if shorter != core:
            yield _swap(tree, pattern, lambda n, shorter=shorter: exp.Literal.string(shorter + "%"))


def drop_named_value(tree: exp.Expression, question: str, schema: Schema, rng: random.Random) -> Op:
    for literal, _table in list(_compared_literals(tree, schema)):
        node = literal.parent
        if isinstance(node, exp.EQ) and _in_question(str(literal.this), question):
            dropped = _drop(tree, node)
            if dropped is not None:
                yield dropped


MUTATORS: dict[str, Callable[..., Op]] = {name: globals()[name] for name in OPERATORS}


# ------------------------------------------------------------------ run
@dataclass
class Base:
    id: str
    database: str
    question: str
    sql: str


@dataclass
class Mutant:
    base: Base
    operator: str
    sql: str


@dataclass
class Stats:
    generated: int = 0
    pairs: int = 0
    caught: int = 0
    missed: list[str] = field(default_factory=list)

    @property
    def recall(self) -> float:
        return self.caught / self.pairs if self.pairs else 0.0


@dataclass
class Report:
    operators: dict[str, Stats] = field(default_factory=lambda: {name: Stats() for name in OPERATORS})
    originals: int = 0
    false_alarms: list[tuple[str, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    validations: int = 0
    seconds: float = 0.0

    @property
    def pairs(self) -> int:
        return sum(s.pairs for s in self.operators.values())

    @property
    def caught(self) -> int:
        return sum(s.caught for s in self.operators.values())

    @property
    def recall(self) -> float:
        return self.caught / self.pairs if self.pairs else 0.0

    @property
    def mean_ms(self) -> float:
        return self.seconds * 1000 / self.validations if self.validations else 0.0


def bases(items: dict[str, Any]) -> dict[str, list[Base]]:
    """Every correct query of every set, by database, without repeats."""
    out: dict[str, list[Base]] = defaultdict(list)
    seen: set[tuple[str, str, str]] = set()
    for name in sp.SETS:
        spec = items[name]
        db = spec["database"]
        queries = [(p["id"], p["question"], p["right"]) for p in spec["pairs"]]
        queries += [(c["id"], c["question"], c["sql"]) for c in spec["clean"]]
        for qid, question, sql in queries:
            if (db, question, sql) not in seen:
                seen.add((db, question, sql))
                out[db].append(Base(qid, db, question or "", sql))
    return out


def _result(con: sqlite3.Connection, sql: str, ordered: bool) -> list[tuple] | None:
    steps = [0]

    def tick() -> int:
        steps[0] += 1
        return 1 if steps[0] * 1000 > STEP_LIMIT else 0

    con.set_progress_handler(tick, 1000)
    try:
        rows = con.execute(sql).fetchall()
    except sqlite3.Error:
        return None
    finally:
        con.set_progress_handler(None, 1000)
    rows = [tuple(round(v, 6) if isinstance(v, float) else v for v in r) for r in rows]
    return rows if ordered else sorted(rows, key=repr)


def mutants(base: Base, schema: Schema, rng: random.Random) -> Iterator[Mutant]:
    try:
        tree = sqlglot.parse_one(base.sql, read="sqlite")
    except sqlglot.errors.ParseError:
        return
    seen = {tree.sql(dialect="sqlite")}
    for name in OPERATORS:
        try:
            made = list(MUTATORS[name](tree, base.question, schema, rng))
        except Exception:  # noqa: BLE001 - an operator that cannot handle a query makes nothing for it
            made = []
        for mutated in made:
            sql = mutated.sql(dialect="sqlite")
            if sql not in seen:
                seen.add(sql)
                yield Mutant(base, name, sql)


def run(items: dict[str, Any], *, seed: int = SEED, verbose: bool = False) -> Report:
    report = Report()
    rng = random.Random(seed)
    for database, queries in sorted(bases(items).items()):
        with tempfile.TemporaryDirectory(prefix="aom-mutations-") as tmp:
            svc, path = sp.open_service(Path(tmp), database)
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            schema = read_schema(con)
            add_reviewed_joins(schema, svc, database)

            def judge(sql: str, question: str, label: str) -> list[str] | None:
                begun = time.perf_counter()
                try:
                    result = svc.validate_sql(sql, datasource=database, question=question or None)
                except Exception as exc:  # noqa: BLE001 - counted, not raised
                    report.errors.append(f"{label}: {type(exc).__name__}: {exc}")
                    return None
                finally:
                    report.seconds += time.perf_counter() - begun
                    report.validations += 1
                return sp.findings(result)

            svc.validate_sql("SELECT 1", datasource=database)
            for base in queries:
                ordered = "order by" in base.sql.casefold()
                original = _result(con, base.sql, ordered)
                if original is None:
                    continue
                kept = []
                for mutant in mutants(base, schema, rng):
                    stats = report.operators[mutant.operator]
                    stats.generated += 1
                    changed = _result(con, mutant.sql, ordered)
                    if changed is None or changed == original:
                        continue
                    kept.append(mutant)
                if not kept:
                    continue
                report.originals += 1
                found = judge(base.sql, base.question, base.id)
                for message in found or ():
                    report.false_alarms.append((f"{database}:{base.id}", message))
                for mutant in kept:
                    stats = report.operators[mutant.operator]
                    stats.pairs += 1
                    found = judge(mutant.sql, base.question, f"{base.id}/{mutant.operator}")
                    if found:
                        stats.caught += 1
                    elif found is not None:
                        stats.missed.append(f"{database}:{base.id}: {mutant.sql}")
                    if verbose:
                        print(f"  {'caught' if found else 'MISSED'} {base.id} [{mutant.operator}] {mutant.sql}")
            con.close()
    return report


def render(report: Report, *, show_missed: int = 0) -> str:
    lines = [f"{'operator':<20} {'made':>6} {'wrong':>6} {'caught':>7} {'recall':>7}"]
    for name, s in report.operators.items():
        lines.append(f"{name:<20} {s.generated:>6} {s.pairs:>6} {s.caught:>7} {s.recall:>7.1%}")
    lines.append(
        f"[mutations] caught {report.caught}/{report.pairs} wrong queries ({report.recall:.1%}), "
        f"{len({i for i, _ in report.false_alarms})} false alarm(s) on {report.originals} original queries, "
        f"{len(report.errors)} error(s), mean {report.mean_ms:.1f} ms per validation"
    )
    lines += [f"  false alarm: {item}: {message}" for item, message in report.false_alarms]
    lines += [f"  error: {e}" for e in report.errors]
    if show_missed:
        for name, s in report.operators.items():
            lines += [f"  missed [{name}] {m}" for m in s.missed[:show_missed]]
    return "\n".join(lines)


def summary(report: Report) -> dict[str, Any]:
    return {
        "pairs": report.pairs,
        "caught": report.caught,
        "recall": round(report.recall, 4),
        "false_alarms": len({i for i, _ in report.false_alarms}),
        "originals": report.originals,
        "errors": len(report.errors),
        "mean_ms": round(report.mean_ms, 1),
        "operators": {n: {"pairs": s.pairs, "caught": s.caught} for n, s in report.operators.items()},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--items", type=Path, default=sp.ITEMS_PATH)
    parser.add_argument("--min-pairs", type=int, help="fail below this number of wrong queries that differ from the original")
    parser.add_argument("--min-recall", type=float, help="fail below this share of wrong queries caught (0-1)")
    parser.add_argument("--max-false-positives", type=int, help="fail above this number of original queries flagged")
    parser.add_argument("--max-errors", type=int, help="fail above this number of validate_sql exceptions")
    parser.add_argument("--max-mean-ms", type=float, help="fail above this mean time per validation")
    parser.add_argument("--show-missed", type=int, default=0, help="print up to N missed mutants per operator")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--record-first-contact", action="store_true",
                        help=f"write the score to {FIRST_CONTACT.name} if it does not exist yet (it is never overwritten)")
    args = parser.parse_args(argv)
    items = json.loads(args.items.read_text(encoding="utf-8"))["sets"]
    report = run(items, seed=args.seed, verbose=args.verbose)
    print(render(report, show_missed=args.show_missed))
    if args.record_first_contact:
        if FIRST_CONTACT.exists():
            print(f"{FIRST_CONTACT.name} already holds the first score; left unchanged", file=sys.stderr)
        else:
            FIRST_CONTACT.write_text(json.dumps({"seed": args.seed, **summary(report)}, indent=2) + "\n", encoding="utf-8")
    problems = []
    alarms = len({i for i, _ in report.false_alarms})
    if args.min_pairs is not None and report.pairs < args.min_pairs:
        problems.append(f"{report.pairs} wrong queries, at least {args.min_pairs} required")
    if args.min_recall is not None and report.recall < args.min_recall:
        problems.append(f"recall {report.recall:.1%} is below {args.min_recall:.1%}")
    if args.max_false_positives is not None and alarms > args.max_false_positives:
        problems.append(f"{alarms} false alarm(s), at most {args.max_false_positives} allowed")
    if args.max_errors is not None and len(report.errors) > args.max_errors:
        problems.append(f"{len(report.errors)} error(s), at most {args.max_errors} allowed")
    if args.max_mean_ms is not None and report.mean_ms > args.max_mean_ms:
        problems.append(f"mean {report.mean_ms:.1f} ms per validation is above {args.max_mean_ms:g} ms")
    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
