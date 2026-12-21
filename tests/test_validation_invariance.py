"""Rewrites that keep a query's meaning must keep validate_sql's verdict.

Every pair of every set in benchmarks/sql_pitfalls.json is rewritten in ways that change nothing the
question asks or the query answers: an unrelated phrase in the question, a condition that already
holds, renamed table aliases, another JOIN and WHERE order, other whitespace and keyword case, other
Korean particles. The wrong query must still get an error or a warning and the right query none.
A check that flips here keys on wording rather than on what the SQL does.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable

import pytest
import sqlglot
from sqlglot import exp

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "benchmarks"))
import sql_pitfalls as sp  # noqa: E402

SETS: dict[str, Any] = json.loads(sp.ITEMS_PATH.read_text(encoding="utf-8"))["sets"]


@pytest.fixture(scope="module")
def services(tmp_path_factory):
    opened: dict[str, Any] = {}

    def get(database: str):
        if database not in opened:
            opened[database] = sp.open_service(tmp_path_factory.mktemp(database), database)
        return opened[database]

    return get


def _findings(svc: Any, database: str, sql: str, question: str) -> list[str]:
    return sp.findings(svc.validate_sql(sql, datasource=database, question=question or None))


# ------------------------------------------------------------------ question rewrites
_HANGUL = re.compile(r"[가-힣]")
# Subject and object particles traded for the topic particle. The reverse is left out: 는 also ends
# verb forms ('없는', '있는') that are no particles.
_PARTICLE_SWAP = {"이": "은", "가": "는", "을": "은", "를": "는"}


def unrelated_phrase(question: str) -> str | None:
    if not question:
        return None
    if _HANGUL.search(question):
        return "주간 보고를 위해 재무팀이 묻습니다. " + question
    return question.rstrip("?. ") + ", asked by the finance team for the weekly review with the board?"


def korean_particles(question: str) -> str | None:
    """Subject, object and topic particles traded for one another, as people write them."""
    if not _HANGUL.search(question):
        return None
    changed = re.sub(r"(?<=[가-힣])([이가을를])(?=\s)", lambda m: _PARTICLE_SWAP[m.group(1)], question)
    return changed if changed != question else None


# ------------------------------------------------------------------ SQL rewrites
def _parse(sql: str) -> exp.Expression:
    return sqlglot.parse_one(sql, read="sqlite")


def _render(tree: exp.Expression) -> str:
    return tree.sql(dialect="sqlite")


def renamed_aliases(sql: str) -> str | None:
    tree = _parse(sql)
    names: dict[str, str] = {}
    ctes = {c.alias_or_name.casefold() for c in tree.find_all(exp.CTE)}
    for n, table in enumerate(tree.find_all(exp.Table)):
        if not table.name or table.name.casefold() in ctes:
            continue
        old = table.alias_or_name
        if old.casefold() in names:
            continue
        names[old.casefold()] = f"zz{n}"
        table.set("alias", exp.TableAlias(this=exp.to_identifier(f"zz{n}")))
    if not names:
        return None
    for column in tree.find_all(exp.Column):
        if column.table and column.table.casefold() in names:
            column.set("table", exp.to_identifier(names[column.table.casefold()]))
    return _render(tree)


def _primary_key(path: Path, table: str) -> str | None:
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as con:
        keys = [r[1] for r in con.execute(f'PRAGMA table_info("{table}")') if r[5]]
    return keys[0] if len(keys) == 1 else None


def _rows(path: Path, sql: str) -> list[tuple] | None:
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as con:
        try:
            return sorted(con.execute(sql).fetchall(), key=repr)
        except sqlite3.Error:
            return None


def true_condition_first(sql: str, key: Callable[[str], str | None]) -> str | None:
    """'<primary key> IS NOT NULL AND ...' in front of the outermost WHERE: it holds for every row."""
    tree = _parse(sql)
    if not isinstance(tree, exp.Select) or tree.args.get("from_") is None:
        return None
    first = tree.args["from_"].this
    if not isinstance(first, exp.Table):
        return None
    column = key(first.name)
    if column is None:
        return None
    held = exp.Not(this=exp.Is(this=exp.column(column, table=first.alias_or_name), expression=exp.Null()))
    where = tree.args.get("where")
    tree.set("where", exp.Where(this=exp.and_(held, where.this) if where else held))
    return _render(tree)


def reordered(sql: str) -> str | None:
    """WHERE conjuncts reversed, ON sides swapped, and FROM traded with the first inner join."""
    tree = _parse(sql)
    changed = False
    for select in tree.find_all(exp.Select):
        where = select.args.get("where")
        if where is not None and isinstance(where.this, exp.And):
            parts = list(where.this.flatten())
            select.set("where", exp.Where(this=exp.and_(*[p.copy() for p in reversed(parts)])))
            changed = True
        joins = select.args.get("joins") or []
        for join in joins:
            on = join.args.get("on")
            if isinstance(on, exp.EQ):
                join.set("on", exp.EQ(this=on.expression.copy(), expression=on.this.copy()))
                changed = True
        from_ = select.args.get("from_")
        if joins and from_ is not None and isinstance(from_.this, exp.Table) and isinstance(joins[0].this, exp.Table) \
                and not joins[0].side and not joins[0].args.get("kind") and joins[0].args.get("on") is not None:
            head, other = from_.this.copy(), joins[0].this.copy()
            from_.set("this", other)
            joins[0].set("this", head)
            changed = True
    return _render(tree) if changed else None


def whitespace_and_case(sql: str) -> str | None:
    if '"' in sql or "`" in sql:
        return None
    parts = re.split(r"('(?:[^']|'')*')", sql)
    out = []
    for i, part in enumerate(parts):
        if i % 2:
            out.append(part)
        else:
            out.append(re.sub(r"\s+", "\n   ", part.lower() if part != part.lower() else part.upper()))
    return "".join(out)


SQL_REWRITES: dict[str, Callable[..., str | None]] = {
    "renamed_aliases": renamed_aliases,
    "reordered": reordered,
    "whitespace_and_case": whitespace_and_case,
}


def _pairs():
    for name, spec in SETS.items():
        for pair in spec["pairs"]:
            yield name, spec["database"], pair


def _check(services, rewrite) -> list[str]:
    """Run *rewrite* over every pair; return the pairs whose verdict changed."""
    broken: list[str] = []
    for set_name, database, pair in _pairs():
        svc, path = services(database)
        made = rewrite(pair, path)
        if made is None:
            continue
        question, wrong, right = made
        for before, after in ((pair["wrong"], wrong), (pair["right"], right)):
            # The rewrite itself must keep the answer, or the test would judge another query.
            assert after is None or _rows(path, after) == _rows(path, before), f"{pair['id']}: {after}"
        if wrong is not None and not _findings(svc, database, wrong, question):
            broken.append(f"{set_name}/{pair['id']}: wrong query no longer flagged: {wrong} | {question}")
        if right is not None and (said := _findings(svc, database, right, question)):
            broken.append(f"{set_name}/{pair['id']}: right query now flagged: {right} | {question} | {said[0][:160]}")
    return broken


def _question_rewrite(change: Callable[[str], str | None]):
    def rewrite(pair, path):
        question = change(pair["question"])
        return None if question is None else (question, pair["wrong"], pair["right"])
    return rewrite


def _sql_rewrite(change: Callable[[str], str | None]):
    def rewrite(pair, path):
        wrong, right = change(pair["wrong"]), change(pair["right"])
        return None if wrong is None and right is None else (pair["question"], wrong, right)
    return rewrite


def test_an_unrelated_by_for_with_phrase_in_the_question_keeps_the_verdict(services):
    assert _check(services, _question_rewrite(unrelated_phrase)) == []


def test_other_korean_particles_keep_the_verdict(services):
    assert _check(services, _question_rewrite(korean_particles)) == []


@pytest.mark.parametrize("name", sorted(SQL_REWRITES))
def test_a_rewrite_that_keeps_the_meaning_keeps_the_verdict(services, name):
    assert _check(services, _sql_rewrite(SQL_REWRITES[name])) == []


def test_a_condition_that_already_holds_keeps_the_verdict(services):
    def rewrite(pair, path):
        key = lambda table: _primary_key(path, table)  # noqa: E731
        wrong, right = true_condition_first(pair["wrong"], key), true_condition_first(pair["right"], key)
        return None if wrong is None and right is None else (pair["question"], wrong, right)
    assert _check(services, rewrite) == []
