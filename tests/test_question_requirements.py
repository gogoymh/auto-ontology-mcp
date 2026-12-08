"""Warnings for conditions the question states and the query drops (years, windows, top-N, order, shares)."""

from __future__ import annotations

import pytest
import sqlglot

from auto_ontology_mcp.structure import question_requirements, unmet_requirements


def kinds(question: str) -> dict[str, int | None]:
    return {r.kind: r.value for r in question_requirements(question)}


def unmet(question: str, sql: str) -> list[str]:
    return unmet_requirements(sqlglot.parse_one(sql, read="sqlite"), question)


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Which region had the highest revenue in 2016?", {"time": 2016, "top_one": 1}),
        ("Top five customers by sales in the last 3 months", {"top_n": 5, "relative_time": None}),
        ("List the 10 largest orders, sorted by date", {"top_n": 10, "order": None}),
        ("What percentage of orders shipped?", {"ratio": None}),
        ("Revenue in millions per region", {"scale": 1_000_000}),
        ("How many distinct customers ordered?", {"distinct": None}),
        ("2024년 매출 상위 3개 제품을 매출 순으로 보여 주세요", {"time": 2024, "top_n": 3, "order": None}),
        ("올해 반품 비율은 몇 퍼센트인가요?", {"relative_time": None, "ratio": None}),
        ("주문한 고유 고객 수를 억 원 단위 매출과 함께", {"distinct": None, "scale": 100_000_000}),
    ],
)
def test_reads_what_the_question_states(question, expected):
    assert kinds(question) == expected


@pytest.mark.parametrize(
    "question",
    [
        "Orders with a discount of at least 15 percent",  # a threshold, not a share or a year
        "Lines from 1,000 customers with a top 5% discount",  # 1,000 is a count, top 5% is no top-N
        "Revenue over 2016.5 dollars",  # a decimal is no year
        "Orders shipped in the last month",
    ],
)
def test_no_false_years_or_counts(question):
    found = kinds(question)
    assert "time" not in found and "top_n" not in found


def test_dropped_conditions_are_warned_one_by_one():
    q = "Which region had the highest revenue in 2016, sorted by name?"
    warned = unmet(q, "SELECT region, SUM(total) FROM sales GROUP BY region")
    assert len(warned) == 3
    assert any('"2016"' in w and "year 2016" in w for w in warned)
    assert any('"the highest"' in w for w in warned)
    assert any('"sorted by"' in w and "ORDER BY" in w for w in warned)


@pytest.mark.parametrize(
    ("question", "sql"),
    [
        ("revenue in 2016", "SELECT SUM(total) FROM sales WHERE sold_at >= '2016-01-01' AND sold_at < '2017-01-01'"),
        ("revenue in 2016", "SELECT SUM(total) FROM sales WHERE strftime('%Y', sold_at) = '2016'"),
        ("revenue in 2016", "SELECT SUM(total) FROM sales WHERE EXTRACT(YEAR FROM sold_at) = 2016"),
        ("top 5 products", "SELECT p FROM sales ORDER BY total DESC LIMIT 5"),
        ("top 5 products", "SELECT p FROM (SELECT p, RANK() OVER (ORDER BY total DESC) r FROM sales) WHERE r <= 5"),
        ("which product sold the most", "SELECT p FROM sales GROUP BY p ORDER BY SUM(qty) DESC LIMIT 1"),
        ("what is the highest price", "SELECT MAX(price) FROM products"),
        ("sales in the last 30 days", "SELECT SUM(total) FROM sales WHERE sold_at >= date('now', '-30 days')"),
        ("sales in the last 30 days", "SELECT SUM(total) FROM sales WHERE sold_at >= CURRENT_DATE - INTERVAL '30' DAY"),
        ("what percentage of orders shipped", "SELECT AVG(status = 'shipped') FROM orders"),
        ("what percentage of orders shipped", "SELECT 100.0 * SUM(status = 'shipped') / COUNT(*) FROM orders"),
        ("revenue in thousands", "SELECT SUM(total) / 1000.0 FROM sales"),
        ("how many unique customers", "SELECT COUNT(DISTINCT customer_id) FROM orders"),
        ("최근 3개월 매출", "SELECT SUM(total) FROM sales WHERE sold_at >= date('now', '-3 months')"),
    ],
)
def test_queries_that_show_the_condition_pass(question, sql):
    assert unmet(question, sql) == []


@pytest.mark.parametrize(
    ("question", "sql", "needle"),
    [
        ("top 5 products by revenue", "SELECT p, SUM(total) FROM sales GROUP BY p ORDER BY 2 DESC LIMIT 10", "no 5"),
        ("sales in the last 30 days", "SELECT SUM(total) FROM sales", "date function"),
        ("what percentage of orders shipped", "SELECT COUNT(*) FROM orders WHERE status = 'shipped'", "not a share"),
        ("revenue in millions", "SELECT SUM(total) FROM sales", "1,000,000"),
        ("how many distinct customers ordered", "SELECT COUNT(customer_id) FROM orders", "DISTINCT"),
        ("최근 3개월 매출", "SELECT SUM(total) FROM sales", "date function"),
    ],
)
def test_queries_missing_the_condition_are_warned(question, sql, needle):
    warned = unmet(question, sql)
    assert len(warned) == 1 and needle in warned[0]


def test_validate_and_run_sql_report_dropped_conditions(modeled):
    question = "How many orders were placed in 2023, sorted by status?"
    sql = "SELECT status, COUNT(*) FROM orders GROUP BY status"
    for out in (modeled.validate_sql(sql, question=question), modeled.run_sql(sql, question=question)):
        assert any("year 2023" in w for w in out["warnings"])
        assert any("ORDER BY" in w for w in out["warnings"])
    fixed = "SELECT status, COUNT(*) FROM orders WHERE order_date LIKE '2023%' GROUP BY status ORDER BY status"
    assert not any("The question states" in w for w in modeled.validate_sql(fixed, question=question)["warnings"])
    # Without the question nothing is checked.
    assert not any("The question states" in w for w in modeled.validate_sql(sql)["warnings"])
