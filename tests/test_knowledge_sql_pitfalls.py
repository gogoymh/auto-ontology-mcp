"""Knowledge-store SQL keeps the search_text rules: prefix MATCH, compound LIKE, bounded walks."""

from __future__ import annotations

import sqlglot
import pytest

from auto_ontology_mcp import pitfalls
from auto_ontology_mcp.textindex import fts_query, query_words

import test_textindex


@pytest.fixture
def kb(settings):
    """The knowledge store from test_textindex.kb."""
    return test_textindex.kb.__wrapped__(settings)

_PREFIX = "Korean particle or an Arabic prefix"
_COMPOUND = "inside a compound"
_CYCLE = "recursion limit"

_BOUNDED = """
    WITH RECURSIVE kinds(id, name, depth) AS (
        SELECT id, name, 0 FROM terms WHERE name = 'Learning Technique'
        UNION ALL
        SELECT r.from_term_id, r.from_term, kinds.depth + 1
        FROM term_relations r JOIN kinds ON r.to_term_id = kinds.id
        WHERE r.relation = 'is_a' AND kinds.depth < 5
    )
    SELECT name, depth FROM kinds ORDER BY depth
"""

_UNBOUNDED = """
    WITH RECURSIVE walk(id, name) AS (
        SELECT id, name FROM terms WHERE name = 'Learning Technique'
        UNION ALL
        SELECT r.from_term_id, r.from_term
        FROM term_relations r JOIN walk ON r.to_term_id = walk.id
        WHERE r.relation = 'related_to'
    )
    SELECT name FROM walk
"""

_COMBINED = """
    SELECT p.id
    FROM passages_fts
    JOIN passages p ON p.id = passages_fts.passage_id
    JOIN passage_terms pt ON pt.passage_id = p.id
    JOIN terms t ON t.id = pt.term_id
    JOIN term_relations r ON r.from_term_id = t.id
    WHERE passages_fts MATCH '"간격"*' AND r.relation = 'is_a' AND r.to_term = 'Learning Technique'
"""


def _ours(result: dict) -> list[str]:
    return [w for w in result["warnings"] if _PREFIX in w or _COMPOUND in w or _CYCLE in w]


def test_prefixed_match_and_bounded_walk_stay_valid(kb):
    for sql in (
        "SELECT passage_id FROM passages_fts WHERE passages_fts MATCH '\"간격\"*'",
        _COMBINED,
        _BOUNDED,
        "SELECT from_term FROM term_relations WHERE relation = 'is_a'",
    ):
        check = kb.validate_sql(sql, datasource="knowledge")
        assert check["valid"], check
        assert _ours(check) == [], check["warnings"]


def test_bare_korean_match_suggests_the_fts_query(kb):
    suggested = fts_query(query_words("간격"))
    assert suggested == '"간격"*'
    for literal in ("간격", "간격을"):
        check = kb.validate_sql(
            f"SELECT passage_id FROM passages_fts WHERE passages_fts MATCH '{literal}'",
            datasource="knowledge",
        )
        assert check["valid"], check
        hits = [w for w in check["warnings"] if _PREFIX in w]
        assert len(hits) == 1 and suggested in hits[0], check["warnings"]
        assert not any(_COMPOUND in w for w in check["warnings"]), check["warnings"]


def test_column_filter_and_arabic_prefix_use_fts_query(kb):
    filtered = kb.validate_sql(
        "SELECT passage_id FROM passages_fts WHERE passages_fts MATCH 'text : 간격을'",
        datasource="knowledge",
    )
    assert filtered["valid"] and any('"간격"*' in w for w in filtered["warnings"]), filtered

    word = "الكتاب"
    suggested = fts_query(query_words(word))
    arabic = kb.validate_sql(
        f"SELECT term_id FROM terms_fts WHERE terms_fts MATCH '{word}'",
        datasource="knowledge",
    )
    assert arabic["valid"] and any(suggested in w for w in arabic["warnings"]), arabic

    stem = query_words(word)[0]
    already = kb.validate_sql(
        f"""SELECT term_id FROM terms_fts WHERE terms_fts MATCH '"{stem}"*'""",
        datasource="knowledge",
    )
    assert already["valid"] and not any(_PREFIX in w for w in already["warnings"]), already


def test_english_match_is_not_warned(kb):
    for literal in ('"returns"* OR "back"', "returns", '"stockout"* OR "delivery"*'):
        check = kb.validate_sql(
            f"SELECT passage_id FROM passages_fts WHERE passages_fts MATCH '{literal}'",
            datasource="knowledge",
        )
        assert check["valid"], check
        assert _ours(check) == [], check["warnings"]


def test_empty_match_of_a_compound_suggests_like(kb):
    kb.knowledge.save_passages(
        [{"text": "가나다라만있는복합어", "heading": "복합"}],
        source={"title": "compound only", "kind": "note"},
    )
    sql = """SELECT passage_id FROM passages_fts WHERE passages_fts MATCH '"나다"*'"""
    check = kb.validate_sql(sql, datasource="knowledge")
    assert check["valid"], check
    assert any(
        _COMPOUND in w and "in passages (text, heading)" in w and "search_text" in w and "LIKE" in w
        for w in check["warnings"]
    ), check["warnings"]
    assert not any(_PREFIX in w for w in check["warnings"])

    ran = kb.run_sql(sql, datasource="knowledge")
    assert ran["row_count"] == 0
    assert any(_COMPOUND in w for w in ran["warnings"]), ran["warnings"]

    # A MATCH that already returns rows does not add the compound warning.
    found = kb.validate_sql(
        """SELECT passage_id FROM passages_fts WHERE passages_fts MATCH '"간격"*'""",
        datasource="knowledge",
    )
    assert found["valid"] and not any(_COMPOUND in w for w in found["warnings"]), found["warnings"]


def test_compound_like_reads_term_and_source_text(kb):
    kb.knowledge.save_concept("Compound Term", body="사아자차만있는정의")
    kb.knowledge.save_passages(
        [{"text": "nothing about the source stem"}],
        source={"title": "source compound", "kind": "note", "content": "카타파하만있는본문"},
    )
    term = kb.validate_sql(
        """SELECT term_id FROM terms_fts WHERE terms_fts MATCH '"아자"*'""",
        datasource="knowledge",
    )
    assert any("in terms (name, synonyms, description, body)" in w for w in term["warnings"]), term["warnings"]
    source = kb.validate_sql(
        """SELECT source_id FROM sources_fts WHERE sources_fts MATCH '"타파"*'""",
        datasource="knowledge",
    )
    assert any("in sources (title, summary, content)" in w for w in source["warnings"]), source["warnings"]


def test_unbounded_relation_walk_warns_until_a_depth_bound(kb):
    open_walk = kb.validate_sql(_UNBOUNDED, datasource="knowledge")
    assert open_walk["valid"], open_walk
    assert any(_CYCLE in w for w in open_walk["warnings"]), open_walk["warnings"]

    bounded = kb.validate_sql(_BOUNDED, datasource="knowledge")
    assert bounded["valid"] and not any(_CYCLE in w for w in bounded["warnings"]), bounded["warnings"]

    visited = _UNBOUNDED.replace(
        "WHERE r.relation = 'related_to'",
        "WHERE r.relation = 'related_to' AND instr(walk.name, r.from_term) = 0",
    )
    guarded = kb.validate_sql(visited, datasource="knowledge")
    assert guarded["valid"] and not any(_CYCLE in w for w in guarded["warnings"]), guarded["warnings"]


def test_recursion_outside_the_knowledge_store_is_quiet(svc):
    sql = """
        WITH RECURSIVE c(x) AS (
            SELECT 1 UNION ALL SELECT x + 1 FROM c
        )
        SELECT x FROM c
    """
    check = svc.validate_sql(sql)
    assert check["valid"], check
    assert _ours(check) == [], check["warnings"]


def test_without_the_catalog_tables_the_checks_stay_silent():
    for sql in (
        "SELECT * FROM passages_fts WHERE passages_fts MATCH '간격을'",
        _UNBOUNDED,
    ):
        tree = sqlglot.parse_one(sql, read="sqlite")
        errors, warnings = pitfalls.check(pitfalls.Query(tree, "sqlite", lambda *_: None))
        assert errors == [] and warnings == [], (errors, warnings)
