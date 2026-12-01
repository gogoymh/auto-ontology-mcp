"""Fan-out is not reported when a condition fixes the many side to one row per join key."""

from __future__ import annotations

import pytest

from auto_ontology_mcp.validation import Validator


def _col(table: str, name: str, *, unique: bool = False, pk: list[str] | None = None, dtype: str = "INTEGER"):
    return {
        "id": f"{table}.{name}",
        "table_id": table,
        "table_name": table,
        "schema_name": "",
        "name": name,
        "data_type": dtype,
        "is_unique": unique,
        "table_pk": pk,
    }


ITEMS_PK = ["order_id", "line_no"]
COLUMNS = [
    _col("orders", "order_id", unique=True, pk=["order_id"]),
    _col("orders", "amount", pk=["order_id"], dtype="REAL"),
    _col("order_items", "item_id", unique=True, pk=ITEMS_PK),
    _col("order_items", "order_id", pk=ITEMS_PK),
    _col("order_items", "line_no", pk=ITEMS_PK),
    _col("order_items", "qty", pk=ITEMS_PK),
    _col("order_tags", "order_id", pk=["order_id", "tag"]),
    _col("order_tags", "tag", pk=["order_id", "tag"], dtype="TEXT"),
]
RELS = [
    {
        "source_column_id": "order_items.order_id", "target_column_id": "orders.order_id",
        "source_table_id": "order_items", "target_table_id": "orders",
        "source_table": "order_items", "source_column": "order_id",
        "target_table": "orders", "target_column": "order_id",
        "status": "accepted", "cardinality": "many_to_one",
    },
    {
        "source_column_id": "order_tags.order_id", "target_column_id": "orders.order_id",
        "source_table_id": "order_tags", "target_table_id": "orders",
        "source_table": "order_tags", "source_column": "order_id",
        "target_table": "orders", "target_column": "order_id",
        "status": "accepted", "cardinality": "many_to_one",
    },
]


def _fanout(sql: str) -> list[str]:
    v = Validator(
        dialect="sqlite", catalog_columns=COLUMNS, relationships=RELS, attributes=[], sql_attributes=[],
        run=lambda q: [],
    )
    result = v.validate(sql, probe=False)
    return [w for w in result["warnings"] if w.startswith("Fan-out")]


BASE = "SELECT SUM(o.amount) FROM orders o JOIN order_items i ON i.order_id = o.order_id"


@pytest.mark.parametrize(
    "sql",
    [
        BASE + " WHERE i.line_no = 1",
        BASE + " WHERE 1 = i.line_no AND o.amount > 0",
        BASE + " WHERE i.line_no IN (1)",
        "SELECT SUM(o.amount) FROM orders o JOIN order_items i ON i.order_id = o.order_id AND i.line_no = 1",
        "SELECT SUM(o.amount) FROM orders o LEFT JOIN order_items i ON i.order_id = o.order_id AND i.line_no = 1",
    ],
)
def test_composite_pin_drops_the_warning(sql):
    assert _fanout(sql) == []


def test_unique_pin_drops_the_warning():
    assert _fanout(BASE + " WHERE i.item_id = 7") == []


@pytest.mark.parametrize(
    "sql",
    [
        BASE,
        BASE + " WHERE i.line_no > 1",
        BASE + " WHERE i.line_no IN (1, 2)",
        BASE + " WHERE i.line_no BETWEEN 1 AND 1",
        BASE + " WHERE i.line_no = 1 OR o.amount > 0",
        BASE + " WHERE NOT i.line_no = 1",
        BASE + " WHERE i.qty = 1",
        BASE + " WHERE i.line_no = o.order_id",
        BASE + " WHERE i.order_id IN (SELECT order_id FROM order_items WHERE line_no = 1)",
    ],
)
def test_still_warns_without_a_one_row_pin(sql):
    assert _fanout(sql), sql


def test_still_warns_when_the_pin_is_in_another_scope():
    sql = (
        "SELECT (SELECT SUM(o.amount) FROM orders o JOIN order_items i ON i.order_id = o.order_id) AS total, "
        "(SELECT COUNT(*) FROM order_items i2 WHERE i2.line_no = 1) AS firsts"
    )
    assert _fanout(sql)


BRANCH = (
    "SELECT o.order_id, SUM(i.qty) FROM orders o JOIN order_items i ON i.order_id = o.order_id "
    "JOIN order_tags t ON t.order_id = o.order_id"
)


def test_branch_pinned_sibling_is_not_reported():
    assert _fanout(BRANCH + " WHERE t.tag = 'gift' GROUP BY o.order_id") == []


def test_branch_unpinned_sibling_still_warns():
    warnings = _fanout(BRANCH + " WHERE t.tag LIKE 'g%' GROUP BY o.order_id")
    assert any("related only through orders" in w for w in warnings), warnings
