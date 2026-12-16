from __future__ import annotations

from decimal import Decimal

import pytest
import sqlglot

from auto_ontology_mcp import structure


# ------------------------------------------------ grouped_aggregate_only (unit)
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) FROM orders GROUP BY customer_id HAVING COUNT(*) > 10",
        "SELECT COUNT(*) AS n, SUM(line_total) FROM order_lines GROUP BY order_id",
        "SELECT COUNT(*) FILTER (WHERE status = 'Delivered') FROM orders GROUP BY customer_id",
        "SELECT COALESCE(SUM(quantity), 0) FROM order_lines GROUP BY product_id",
    ],
)
def test_grouped_aggregate_only_warns_on_grouped_aggregates(sql):
    tree = sqlglot.parse_one(sql, read="sqlite")
    warning = structure.grouped_aggregate_only(tree, "sqlite")
    assert warning is not None
    assert "0 rows" in warning
    assert "subquery" in warning


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT customer_id, COUNT(*) FROM orders GROUP BY customer_id",
        "SELECT COUNT(*) FROM orders",
        "SELECT COUNT(*) OVER () FROM orders GROUP BY customer_id",
        "SELECT 1, COUNT(*) FROM orders GROUP BY customer_id",
        "SELECT COUNT(*) + (SELECT 1) FROM orders GROUP BY customer_id",
        "SELECT status, SUM(line_total) FROM orders o JOIN order_lines l ON l.order_id = o.order_id GROUP BY status",
    ],
)
def test_grouped_aggregate_only_ignores_non_matching_shapes(sql):
    tree = sqlglot.parse_one(sql, read="sqlite")
    assert structure.grouped_aggregate_only(tree, "sqlite") is None


def test_grouped_aggregate_only_in_validate_and_run_sql(svc):
    sql = (
        "SELECT COUNT(*) AS n FROM orders o "
        "GROUP BY o.customer_id HAVING COUNT(o.order_id) > 99999"
    )
    checked = svc.validate_sql(sql)
    assert checked["valid"] is True
    assert any("GROUP BY" in w and "0 rows" in w for w in checked["warnings"])

    ran = svc.run_sql(sql)
    assert ran["row_count"] == 0
    assert any("GROUP BY" in w and "0 rows" in w for w in ran["warnings"])


# -------------------------------------------- is_aggregate_over_nothing (unit)
@pytest.mark.parametrize(
    "sql,rows",
    [
        ("SELECT COUNT(*) FROM orders WHERE status = 'Shiped'", [[0]]),
        ("SELECT COUNT(DISTINCT customer_id) FROM orders WHERE status = 'Shiped'", [[0]]),
        ("SELECT COUNT(*) FILTER (WHERE channel = 'Web') FROM orders WHERE status = 'Shiped'", [[0]]),
        ("SELECT SUM(line_total) FROM order_lines WHERE quantity < 0", [[None]]),
        ("SELECT COUNT(*), SUM(line_total) FROM order_lines WHERE quantity < 0", [[0, None]]),
        ("SELECT COUNT(*) FROM orders WHERE status = 'Shiped'", [[Decimal(0)]]),
    ],
)
def test_aggregate_over_nothing_detects_empty_aggregates(sql, rows):
    tree = sqlglot.parse_one(sql, read="sqlite")
    assert structure.is_aggregate_over_nothing(tree, rows) is True


@pytest.mark.parametrize(
    "sql,rows",
    [
        ("SELECT COUNT(*) FROM orders WHERE status = 'Delivered'", [[5]]),
        ("SELECT SUM(line_total) FROM order_lines WHERE quantity = 0", [[0]]),
        ("SELECT COALESCE(SUM(line_total), 0) FROM order_lines WHERE quantity < 0", [[0]]),
        ("SELECT COUNT(*) FROM orders WHERE status = 'Shiped' GROUP BY customer_id", [[0]]),
        ("SELECT COUNT(*) FROM orders WHERE status = 'Shiped'", []),
        ("SELECT COUNT(*) FROM orders WHERE status = 'Shiped'", [[0], [0]]),
        ("SELECT status, COUNT(*) FROM orders WHERE status = 'Shiped'", [[None, 0]]),
        ("SELECT COUNT(*) OVER () FROM orders WHERE status = 'Shiped'", [[0]]),
    ],
)
def test_aggregate_over_nothing_ignores_non_empty_or_other_shapes(sql, rows):
    tree = sqlglot.parse_one(sql, read="sqlite")
    assert structure.is_aggregate_over_nothing(tree, rows) is False


# ----------------------------------------- aggregate_over_nothing (integration)
def test_aggregate_over_nothing_probes_where_literals_on_zero_count(svc):
    ran = svc.run_sql("SELECT COUNT(*) AS n FROM orders WHERE status = 'Shiped'")
    assert ran["rows"] == [[0]]
    assert any("Shiped" in w and "Shipped" in w for w in ran["warnings"])


def test_aggregate_over_nothing_probes_where_literals_on_null_sum(svc):
    ran = svc.run_sql(
        "SELECT SUM(l.line_total) AS rev "
        "FROM orders o JOIN order_lines l ON l.order_id = o.order_id "
        "WHERE o.status = 'Shiped'"
    )
    assert ran["rows"] == [[None]]
    assert any("Shiped" in w and "Shipped" in w for w in ran["warnings"])


def test_aggregate_over_nothing_no_warning_when_each_filter_matches_alone(svc):
    # Both filters match orders on their own, so neither is a misspelled literal; no order meets both.
    order_id = svc.run_sql("SELECT MIN(order_id) FROM orders WHERE status = 'Shipped'")["rows"][0][0]
    ran = svc.run_sql(f"SELECT COUNT(*) AS n FROM orders WHERE status = 'Delivered' AND order_id = {order_id}")
    assert ran["rows"] == [[0]]
    assert ran["warnings"] == []


def test_aggregate_over_nothing_skips_probe_when_count_is_nonzero(svc, monkeypatch):
    calls: list[bool] = []
    real_validator = svc._validator

    def spy_validator(ds):
        v = real_validator(ds)
        real_validate = v.validate

        def wrapped(sql, *, probe=True, scale=False, question=None, current=False):
            calls.append(probe)
            return real_validate(sql, probe=probe, scale=scale, question=question, current=current)

        v.validate = wrapped
        return v

    monkeypatch.setattr(svc, "_validator", spy_validator)
    ran = svc.run_sql("SELECT COUNT(*) AS n FROM orders WHERE status = 'Delivered'")
    assert ran["rows"][0][0] > 0
    assert calls == [False]


# ------------------------------------ empty-result filter probing (integration)
def test_empty_result_probes_date_range_filter_on_zero_aggregate(svc):
    ran = svc.run_sql("SELECT COUNT(*) AS n FROM orders WHERE order_date >= '2029-01-01'")
    assert ran["rows"] == [[0]]
    assert any(
        "order_date >= '2029-01-01'" in w and "Stored range:" in w
        for w in ran["warnings"]
    )


def test_empty_result_probes_date_between_filter_on_zero_rows(svc):
    ran = svc.run_sql(
        "SELECT order_id FROM orders WHERE order_date BETWEEN '2029-01-01' AND '2029-12-31'"
    )
    assert ran["row_count"] == 0
    assert any("Stored range:" in w for w in ran["warnings"])


def test_empty_result_probes_numeric_equality_and_in_filters(svc):
    ran_eq = svc.run_sql("SELECT COUNT(*) AS n FROM orders WHERE customer_id = 99999")
    assert ran_eq["rows"] == [[0]]
    assert any(
        "customer_id = 99999" in w and "Stored values:" in w
        for w in ran_eq["warnings"]
    )

    ran_in = svc.run_sql("SELECT order_id FROM orders WHERE customer_id IN (99998, 99999)")
    assert ran_in["row_count"] == 0
    assert any("Stored values:" in w for w in ran_in["warnings"])


def test_empty_result_probes_expression_wrapped_filter_with_alias(svc):
    ran = svc.run_sql(
        "SELECT COUNT(*) AS n FROM orders o WHERE strftime('%Y', o.order_date) = '2029'"
    )
    assert ran["rows"] == [[0]]
    assert any(
        "o.order_date" in w and "'2029'" in w and "Stored values:" in w
        for w in ran["warnings"]
    )


def test_empty_result_reports_each_filter_matches_alone_for_zero_row_select(svc):
    order_id = svc.run_sql("SELECT MIN(order_id) FROM orders WHERE status = 'Shipped'")["rows"][0][0]
    ran = svc.run_sql(f"SELECT order_id FROM orders WHERE status = 'Delivered' AND order_id = {order_id}")
    assert ran["row_count"] == 0
    assert any(
        "Each filter matches rows on its own" in w and "filters or joins meet" in w
        for w in ran["warnings"]
    )


def test_empty_result_type_mismatch_hints_for_numbers_and_text(svc, tmp_path):
    import sqlite3

    db_path = tmp_path / "types.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE items (site_id, code TEXT)")
    conn.executemany(
        "INSERT INTO items (site_id, code) VALUES (?, ?)",
        [(1, "101 "), (2, "202 "), (3, "303 ")],
    )
    conn.commit()
    conn.close()

    svc.add_datasource("types", f"sqlite:///{db_path}")
    svc.scan_datasource("types")

    # String literal against untyped column storing integer 1 -> 0 rows + numeric hint.
    str_vs_num = svc.run_sql("SELECT * FROM items WHERE site_id = '1'", datasource="types")
    assert str_vs_num["row_count"] == 0
    assert any("stored as numbers: compare without quotes" in w for w in str_vs_num["warnings"])

    # Numeric literal against text column storing '101 ' -> 0 rows + text hint.
    num_vs_str = svc.run_sql("SELECT * FROM items WHERE code = 101", datasource="types")
    assert num_vs_str["row_count"] == 0
    assert any("stored as text: quote the value" in w for w in num_vs_str["warnings"])


def test_empty_result_skips_pii_columns_in_filter_probes(svc):
    # customers.email is tagged PII during scan; empty-result diagnostics must never probe or leak values.
    for sql in (
        "SELECT COUNT(*) AS n FROM customers WHERE email = 'nobody@example.com'",
        "SELECT COUNT(*) AS n FROM customers WHERE LOWER(email) = 'nobody@example.com'",
        "SELECT customer_id FROM customers WHERE email >= 'zzzz@example.com'",
    ):
        ran = svc.run_sql(sql)
        assert not any("Stored values:" in w or "Stored range:" in w for w in ran["warnings"])


def test_empty_result_skips_negated_and_output_alias_predicates(svc):
    ran_neg = svc.run_sql(
        "SELECT COUNT(*) AS n FROM orders WHERE NOT (order_date >= '2000-01-01')"
    )
    assert ran_neg["rows"] == [[0]]
    assert not any("Stored range:" in w for w in ran_neg["warnings"])

    ran_having = svc.run_sql(
        "SELECT customer_id, COUNT(*) AS cnt FROM orders GROUP BY customer_id HAVING cnt > 99999"
    )
    assert ran_having["row_count"] == 0
    assert not any("cnt > 99999" in w and "Stored range:" in w for w in ran_having["warnings"])
