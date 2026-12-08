"""Counterexamples to AOM-165's question requirements: shares, words ending in "top", unsplit numbers, compound units."""

from __future__ import annotations

import pytest
import sqlglot

from auto_ontology_mcp.structure import question_requirements, unmet_requirements


def kinds(question: str) -> dict[str, int | None]:
    return {r.kind: r.value for r in question_requirements(question)}


def unmet(question: str, sql: str) -> list[str]:
    return unmet_requirements(sqlglot.parse_one(sql, read="sqlite"), question)


@pytest.mark.parametrize(
    "question",
    [
        "Lines from 1,000 customers with a top 10% discount",
        "Lines with a top 5 percent discount",
        "상위 10% 고객의 주문 목록",
        "상위 20퍼센트 할인 주문",
        "상위 15프로 고객",
        "Orders for desktop 5 models",
        "Stop 3 shipments from leaving",
    ],
)
def test_shares_and_embedded_words_are_no_top_n(question):
    assert "top_n" not in kinds(question)


@pytest.mark.parametrize(
    ("question", "n"),
    [
        ("top 1000 customers", 1000),
        ("top 1,000 customers", 1000),
        ("상위 10개 고객", 10),
        ("탑5 상품", 5),
        ("top seventeen stores", 17),
        ("15위까지 보여 주세요", 15),
    ],
)
def test_whole_counts_are_read(question, n):
    assert kinds(question)["top_n"] == n


def test_top_1000_without_comma_matches_limit_1000():
    assert unmet("top 1000 customers by revenue", "SELECT c FROM t ORDER BY revenue DESC LIMIT 1000") == []


@pytest.mark.parametrize(
    ("question", "factor"),
    [
        ("매출을 십억 원 단위로", 10**9),
        ("매출을 백억 원 단위로", 10**10),
        ("매출을 천억 원 단위로", 10**11),
        ("매출을 억 원 단위로", 10**8),
        ("매출을 천만 원 단위로", 10**7),
        ("매출을 만 원 단위로", 10**4),
        ("매출을 조 원 단위로", 10**12),
    ],
)
def test_korean_compound_scale_units(question, factor):
    assert kinds(question)["scale"] == factor


def test_korean_compound_scale_unit_does_not_warn_for_smaller_unit():
    assert unmet("매출을 백억 원 단위로 보여 주세요", "SELECT SUM(total) / 10000000000 FROM sales") == []
    warned = unmet("매출을 백억 원 단위로 보여 주세요", "SELECT SUM(total) / 100000000 FROM sales")
    assert len(warned) == 1 and '"백억 원 단위"' in warned[0]
