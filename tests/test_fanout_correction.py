"""validate_sql returns corrected_sql for a direct fan-out, and the rewrite gives the one-side answer.

Expected values come from Python over the same rows: the set of one-side rows that satisfy the join
and the WHERE clause (per group), aggregated once each.
"""

from __future__ import annotations

import random
import sqlite3
from dataclasses import replace

import pytest
import sqlglot

from auto_ontology_mcp.validation import Validator


def _col(table, name, *, unique=False, pk=None, dtype="INTEGER", schema="", nullable=True):
    return {
        "id": f"{schema}.{table}.{name}", "table_id": f"{schema}.{table}", "table_name": table, "schema_name": schema,
        "name": name, "data_type": dtype, "is_unique": unique, "table_pk": pk, "is_nullable": nullable,
    }


def _rel(source, column, target, target_column, schema=("", "")):
    return {
        "source_column_id": f"{schema[0]}.{source}.{column}", "target_column_id": f"{schema[1]}.{target}.{target_column}",
        "source_table_id": f"{schema[0]}.{source}", "target_table_id": f"{schema[1]}.{target}",
        "source_schema": schema[0], "target_schema": schema[1],
        "source_table": source, "source_column": column, "target_table": target, "target_column": target_column,
        "status": "accepted", "cardinality": "many_to_one",
    }


ACCOUNT_PK = ["org", "num"]
COLUMNS = [
    _col("orders", "order_id", unique=True, pk=["order_id"], nullable=False),
    _col("orders", "region", pk=["order_id"], dtype="TEXT"),
    _col("orders", "code", unique=True, pk=["order_id"], dtype="TEXT"),
    _col("orders", "amount", pk=["order_id"]),
    _col("order_items", "item_id", unique=True, pk=["item_id"], nullable=False),
    _col("order_items", "order_id", pk=["item_id"]),
    _col("order_items", "qty", pk=["item_id"]),
    _col("order_tags", "order_id", pk=["order_id", "tag"]),
    _col("order_tags", "tag", pk=["order_id", "tag"], dtype="TEXT"),
    _col("accounts", "org", pk=ACCOUNT_PK, dtype="TEXT", nullable=False),
    _col("accounts", "num", pk=ACCOUNT_PK, nullable=False),
    _col("accounts", "balance", pk=ACCOUNT_PK),
    _col("entries", "entry_id", unique=True, pk=["entry_id"], nullable=False),
    _col("entries", "org", pk=["entry_id"], dtype="TEXT"),
    _col("entries", "num", pk=["entry_id"]),
    _col("plans", "code", dtype="TEXT"),
    _col("plans", "price"),
    _col("subs", "sub_id", unique=True, pk=["sub_id"], nullable=False),
    _col("subs", "plan_code", pk=["sub_id"], dtype="TEXT"),
]
RELS = [
    _rel("order_items", "order_id", "orders", "order_id"),
    _rel("order_tags", "order_id", "orders", "order_id"),
    _rel("entries", "org", "accounts", "org"),
    _rel("entries", "num", "accounts", "num"),
    _rel("subs", "plan_code", "plans", "code"),
]
SCHEMA = """
CREATE TABLE orders (order_id INTEGER PRIMARY KEY, region TEXT, code TEXT UNIQUE, amount INTEGER);
CREATE TABLE order_items (item_id INTEGER PRIMARY KEY, order_id INTEGER, qty INTEGER);
CREATE TABLE order_tags (order_id INTEGER, tag TEXT, PRIMARY KEY (order_id, tag));
CREATE TABLE accounts (org TEXT, num INTEGER, balance INTEGER, PRIMARY KEY (org, num));
CREATE TABLE entries (entry_id INTEGER PRIMARY KEY, org TEXT, num INTEGER);
CREATE TABLE plans (code TEXT, price INTEGER);
CREATE TABLE subs (sub_id INTEGER PRIMARY KEY, plan_code TEXT);
"""
JOIN = "FROM orders o JOIN order_items i ON i.order_id = o.order_id"


def _db(orders, items, accounts=(), entries=()) -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.executescript(SCHEMA)
    con.executemany("INSERT INTO orders VALUES (?,?,?,?)", orders)
    con.executemany("INSERT INTO order_items VALUES (?,?,?)", items)
    con.executemany("INSERT INTO accounts VALUES (?,?,?)", accounts)
    con.executemany("INSERT INTO entries VALUES (?,?,?)", entries)
    return con


def _validator(con: sqlite3.Connection | None = None, dialect: str = "sqlite", **kw) -> Validator:
    return Validator(
        dialect=dialect, catalog_columns=kw.pop("columns", COLUMNS), relationships=kw.pop("rels", RELS),
        attributes=[], sql_attributes=[], run=(lambda q: con.execute(q).fetchall()) if con else (lambda q: []), **kw,
    )


def _fanout(result) -> list[str]:
    return [w for w in result["warnings"] if w.startswith("Fan-out")]


ORDERS = [(1, "east", "A1", 10), (2, "east", "A2", 20), (3, "west", "B1", None), (4, "west", "B2", 40), (5, "east", None, 7)]
ITEMS = [(1, 1, 1), (2, 1, 3), (3, 2, 5), (4, 3, 1), (5, 3, 2), (6, 3, 3), (7, 5, 2), (8, 5, 2)]
ACCOUNTS = [("x", 1, 100), ("x", 2, 50), ("y", 1, None)]
ENTRIES = [(1, "x", 1), (2, "x", 1), (3, "x", 2), (4, "y", 1), (5, "y", 1), (6, "y", 1)]


def _rows(rows, items, where=None, group=None):
    """Per group, the one-side rows joined to at least one item that satisfies *where*."""
    by_id = {r[0]: r for r in rows}
    out: dict = {}
    for item in items:
        order = by_id.get(item[1])
        if order is None or (where and not where(order, item)):
            continue
        out.setdefault(group(order, item) if group else None, {})[order[0]] = order
    return out


def _agg(fn, values):
    present = [v for v in values if v is not None]
    if fn == "COUNT":
        return len(present)
    if not present:
        return None
    return sum(present) if fn == "SUM" else sum(present) / len(present)


def _corrected(v: Validator, sql: str, probe: bool = True) -> str:
    result = v.validate(sql, probe=probe)
    assert _fanout(result), sql
    assert "corrected_sql" in result, (sql, result)
    assert result["corrections"] and all({"rule", "aggregate"} <= set(c) for c in result["corrections"])
    return result["corrected_sql"]


def test_count_correction_matches_one_side_truth():
    con = _db(ORDERS, ITEMS, ACCOUNTS, ENTRIES)
    v = _validator(con)
    truth = _rows(ORDERS, ITEMS)[None]
    cases = {
        f"SELECT COUNT(o.amount) {JOIN}": _agg("COUNT", [o[3] for o in truth.values()]),
        f"SELECT COUNT(o.order_id) {JOIN}": len(truth),
        f"SELECT COUNT(o.code) {JOIN}": _agg("COUNT", [o[2] for o in truth.values()]),
        f"SELECT COUNT(CASE WHEN o.region = 'east' THEN 1 END) {JOIN}": sum(o[1] == "east" for o in truth.values()),
        # A composite key: the accounts joined to their entries, each counted once.
        "SELECT COUNT(a.balance) FROM accounts a JOIN entries e ON e.org = a.org AND e.num = a.num": 2,
    }
    rules = set()
    for sql, expected in cases.items():
        fixed = _corrected(v, sql)
        assert con.execute(sql).fetchone()[0] != expected, f"the case does not fan out: {sql}"
        assert con.execute(fixed).fetchone()[0] == expected, (sql, fixed)
        rules |= {c["rule"] for c in v.validate(sql)["corrections"]}
    assert rules == {"count_distinct", "count_distinct_key", "distinct_one_side_rows"}


def test_sum_avg_correction_matches_one_side_truth():
    con = _db(ORDERS, ITEMS, ACCOUNTS, ENTRIES)
    v = _validator(con)
    total = _rows(ORDERS, ITEMS)[None]
    fixed = _corrected(v, f"SELECT SUM(o.amount), AVG(o.amount) {JOIN}")
    assert con.execute(fixed).fetchone() == pytest.approx(
        (_agg("SUM", [o[3] for o in total.values()]), _agg("AVG", [o[3] for o in total.values()]))
    )

    sql = (
        f"SELECT o.region AS region, SUM(o.amount) AS total, AVG(o.amount) AS mean {JOIN} WHERE i.qty >= 2 "
        "GROUP BY o.region HAVING SUM(o.amount) > 5 ORDER BY total DESC LIMIT 1"
    )
    groups = _rows(ORDERS, ITEMS, where=lambda o, i: i[2] >= 2, group=lambda o, i: o[1])
    expected = sorted(
        ((g, _agg("SUM", [o[3] for o in rs.values()]), _agg("AVG", [o[3] for o in rs.values()])) for g, rs in groups.items()),
        key=lambda r: -(r[1] or 0),
    )
    expected = [r for r in expected if (r[1] or 0) > 5][:1]
    fixed = _corrected(v, sql)
    assert con.execute(fixed).fetchall() == expected
    assert con.execute(sql).fetchall() != expected

    # Grouped by a many-side column: each order counts once per qty it has an item of.
    sql = f"SELECT i.qty, SUM(o.amount), AVG(o.amount) {JOIN} GROUP BY i.qty ORDER BY i.qty"
    groups = _rows(ORDERS, ITEMS, group=lambda o, i: i[2])
    expected = [
        (g, _agg("SUM", [o[3] for o in rs.values()]), _agg("AVG", [o[3] for o in rs.values()])) for g, rs in sorted(groups.items())
    ]
    assert con.execute(_corrected(v, sql)).fetchall() == expected

    sql = "SELECT SUM(a.balance), AVG(a.balance) FROM accounts a JOIN entries e ON e.org = a.org AND e.num = a.num"
    assert con.execute(_corrected(v, sql)).fetchone() == (150, 75.0)


AGGREGATES = ["COUNT", "SUM", "AVG"]
WHERES = {
    None: None,
    "i.qty > 1": lambda o, i: i[2] > 1,
    "o.region = 'east'": lambda o, i: o[1] == "east",
}
GROUPS = {None: None, "o.region": lambda o, i: o[1], "i.qty": lambda o, i: i[2]}


def _shapes() -> list[tuple[str, str, str | None, str | None]]:
    out = []
    for fn in AGGREGATES:
        for where in WHERES:
            for group in GROUPS:
                select = f"{group}, " if group else ""
                sql = f"SELECT {select}{fn}(o.amount) {JOIN}"
                if where:
                    sql += f" WHERE {where}"
                if group:
                    sql += f" GROUP BY {group}"
                out.append((sql, fn, where, group))
    return out


def test_random_differential():
    v = _validator()
    shapes = [(sql, _corrected(v, sql, probe=False), fn, where, group) for sql, fn, where, group in _shapes()]
    rng = random.Random(20261221)
    datasets = 240
    compared = 0
    for n in range(datasets):
        single = n % 4 == 0  # exactly one item per order: the original query is right too
        orders = [
            (k, rng.choice(["east", "west"]), None, rng.choice([None, *range(-5, 30)])) for k in range(1, rng.randint(1, 7))
        ]
        items, item_id = [], 0
        for order in orders:
            for _ in range(1 if single else rng.randint(0, 4)):
                item_id += 1
                items.append((item_id, order[0], rng.randint(0, 3)))
        con = _db(orders, items)
        for sql, fixed, fn, where, group in shapes:
            groups = _rows(orders, items, where=WHERES[where], group=GROUPS[group])
            truth = {g: _agg(fn, [o[3] for o in rs.values()]) for g, rs in groups.items()}
            if group is None:
                truth = truth or {None: _agg(fn, [])}
                got = {None: con.execute(fixed).fetchone()[0]}
            else:
                got = dict(con.execute(fixed).fetchall())
            assert got == pytest.approx(truth), (n, sql, fixed, orders, items)
            if single:
                original = {None: con.execute(sql).fetchone()[0]} if group is None else dict(con.execute(sql).fetchall())
                assert original == pytest.approx(truth), (n, sql)
            compared += 1
        con.close()
    assert compared == datasets * len(shapes) and datasets >= 200


def test_corrected_sql_revalidates_clean():
    con = _db(ORDERS, ITEMS, ACCOUNTS, ENTRIES)
    v = _validator(con)
    sqls = [sql for sql, *_ in _shapes()] + [
        f"SELECT COUNT(o.order_id) {JOIN}",
        "SELECT COUNT(a.balance) FROM accounts a JOIN entries e ON e.org = a.org AND e.num = a.num",
        f"SELECT o.region AS r, SUM(o.amount) AS t {JOIN} GROUP BY o.region HAVING SUM(o.amount) > 1 ORDER BY t LIMIT 3",
    ]
    for sql in sqls:
        fixed = _corrected(v, sql)
        again = v.validate(fixed)
        assert again["valid"], (fixed, again["errors"])
        assert not again["errors"] and not _fanout(again), (fixed, again["warnings"])
        assert "corrected_sql" not in again and "corrections" not in again


CROSS_COLUMNS = [
    _col("orders", "order_id", unique=True, pk=["order_id"], schema="sales", nullable=False),
    _col("orders", "amount", pk=["order_id"], schema="sales"),
    _col("order_items", "item_id", unique=True, pk=["item_id"], schema="ops"),
    _col("order_items", "order_id", pk=["item_id"], schema="ops"),
]


@pytest.mark.parametrize(
    "sql",
    [
        # Set operation, window function, SELECT DISTINCT.
        f"SELECT SUM(o.amount) {JOIN} UNION ALL SELECT SUM(o.amount) {JOIN}",
        f"SELECT SUM(o.amount), ROW_NUMBER() OVER (ORDER BY 1) {JOIN}",
        f"SELECT DISTINCT SUM(o.amount) {JOIN}",
        # A many-side aggregate next to a SUM / AVG fan-out.
        f"SELECT SUM(o.amount), SUM(i.qty) {JOIN}",
        f"SELECT AVG(o.amount), COUNT(*) {JOIN}",
        # A sibling-branch warning next to a direct one.
        f"SELECT COUNT(o.amount), SUM(i.qty) {JOIN} JOIN order_tags t ON t.order_id = o.order_id",
        # A fan-out inside a subquery (the nested check).
        f"SELECT SUM(x.amount) FROM (SELECT o.amount {JOIN}) x",
        # One side with neither a primary key nor a unique column.
        "SELECT SUM(p.price) FROM plans p JOIN subs s ON s.plan_code = p.code",
        "SELECT COUNT(p.price) FROM plans p JOIN subs s ON s.plan_code = p.code",
        # Shapes the rules cannot prove equivalent: an outer join that can drop the one side, a
        # column that is neither grouped nor on the one side, a correlated subquery in the list.
        "SELECT SUM(o.amount) FROM order_items i LEFT JOIN orders o ON i.order_id = o.order_id",
        f"SELECT o.region, i.qty, SUM(o.amount) {JOIN} GROUP BY o.region",
        f"SELECT SUM(o.amount), (SELECT MAX(qty) FROM order_items) {JOIN}",
    ],
)
def test_out_of_scope_keeps_warning_only(sql):
    con = _db(ORDERS, ITEMS, ACCOUNTS, ENTRIES)
    result = _validator(con).validate(sql)
    assert _fanout(result), sql
    assert "corrected_sql" not in result and "corrections" not in result, result.get("corrected_sql")


def test_out_of_scope_cross_source_and_clean_queries():
    v = _validator(columns=CROSS_COLUMNS, rels=[], cross_source=True)
    result = v.validate("SELECT COUNT(o.amount) FROM sales.orders o JOIN ops.order_items i ON i.order_id = o.order_id", probe=False)
    assert _fanout(result) and "corrected_sql" not in result

    con = _db(ORDERS, ITEMS)
    for sql in (
        f"SELECT SUM(i.qty) {JOIN}",
        "SELECT SUM(amount), COUNT(region) FROM orders",
        f"SELECT MIN(o.amount), MAX(o.amount) {JOIN}",
        f"SELECT COUNT(DISTINCT o.order_id) {JOIN}",
    ):
        result = _validator(con).validate(sql)
        assert not _fanout(result) and "corrected_sql" not in result and "corrections" not in result, sql


@pytest.mark.parametrize("dialect", ["postgres", "mysql", "duckdb"])
def test_other_dialects_parse(dialect):
    v = _validator(dialect=dialect)
    for sql, expected in [
        (f"SELECT COUNT(o.amount) {JOIN}", "count_distinct_key"),
        (f"SELECT o.region, SUM(o.amount), AVG(o.amount) {JOIN} WHERE i.qty > 1 GROUP BY o.region "
         "HAVING SUM(o.amount) > 1 ORDER BY o.region LIMIT 5", "distinct_one_side_rows"),
        ("SELECT COUNT(a.balance) FROM accounts a JOIN entries e ON e.org = a.org AND e.num = a.num", "distinct_one_side_rows"),
    ]:
        result = v.validate(sql, probe=False)
        assert result.get("corrected_sql"), (dialect, sql, result["warnings"])
        assert {c["rule"] for c in result["corrections"]} == {expected}
        parsed = sqlglot.parse_one(result["corrected_sql"], read=dialect)
        assert isinstance(parsed, sqlglot.exp.Select)
        assert parsed.find(sqlglot.exp.Distinct) is not None


def test_validate_sql_next_step_points_to_corrected_sql(tmp_path):
    from auto_ontology_mcp.config import Settings
    from auto_ontology_mcp.service import OntologyService

    path = tmp_path / "shop.sqlite"
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE orders (order_id INTEGER PRIMARY KEY, region TEXT NOT NULL, amount INTEGER);"
        "CREATE TABLE order_items (item_id INTEGER PRIMARY KEY, "
        "order_id INTEGER NOT NULL REFERENCES orders(order_id), qty INTEGER NOT NULL);"
    )
    con.executemany("INSERT INTO orders VALUES (?,?,?)", [(1, "east", 10), (2, "west", 20), (3, "east", None)])
    con.executemany("INSERT INTO order_items VALUES (?,?,?)", [(1, 1, 1), (2, 1, 2), (3, 2, 1), (4, 3, 1)])
    con.commit()
    settings = replace(Settings.from_env(), home=tmp_path, store_path=tmp_path / "ontology.db", token=None, vault=None,
                       semantic_search=False, scan_tables=(), pii_columns=())
    svc = OntologyService(settings)
    svc.add_datasource("shop", f"sqlite:///{path}")

    result = svc.validate_sql(f"SELECT COUNT(o.amount), SUM(o.amount) {JOIN}", datasource="shop")
    assert result["valid"] and _fanout(result)
    fixed = result["corrected_sql"]
    assert "corrected_sql" in result["next_step"] and "run_sql" in result["next_step"]
    assert con.execute(fixed).fetchone() == (2, 30)
    ran = svc.run_sql(fixed, datasource="shop")
    assert ran["rows"] == [[2, 30]] or ran["rows"] == [(2, 30)]

    clean = svc.validate_sql("SELECT SUM(amount) FROM orders", datasource="shop")
    assert "corrected_sql" not in clean and "corrected_sql" not in clean["next_step"]
    con.close()
