"""Silent mistakes in SQL over the knowledge store: FTS order, relation type and direction, bridge
fan-out and the approval status a "verified" question needs. Everything goes through
OntologyService.validate_sql on the knowledge datasource, as an agent calls it."""

from __future__ import annotations

import sqlite3
from dataclasses import replace

import pytest

from auto_ontology_mcp.config import Settings
from auto_ontology_mcp.service import OntologyService

KB = "knowledge"
RANK = "smaller for better matches"
RELATION = "names the relation"
DIRECTION = "walks the relation the wrong way"
FAN_OUT = "Fan-out:"
VERIFIED = "asks for verified"
OURS = (RANK, RELATION, DIRECTION, FAN_OUT, VERIFIED)


def _seed(home) -> OntologyService:
    """The store of test_textindex.kb, with Interleaving added as a second kind of Learning Technique
    that is also related_to Spaced Repetition, and one authorized passage."""
    settings = replace(Settings.from_env(), home=home, store_path=home / "ontology.db", token=None, vault=None,
                       semantic_search=False)
    svc = OntologyService(settings)
    k = svc.knowledge
    k.save_concept("Learning Technique", "A method for learning more effectively.")
    k.save_concept("Spaced Repetition", "Reviewing at increasing intervals.", synonyms=["간격 반복"],
                   relations=[{"relation": "is_a", "target": "Learning Technique", "status": "authorized"}])
    k.save_concept("Leitner System", "Flashcards in boxes reviewed less often as you get them right.",
                   relations=[{"relation": "is_a", "target": "Spaced Repetition"}])
    k.save_concept("Forgetting Curve", "Memory decays quickly without review.", synonyms=["망각 곡선"],
                   relations=[{"relation": "related_to", "target": "Spaced Repetition"}])
    k.save_concept("Interleaving", "Mixing topics in one study session.",
                   relations=[{"relation": "is_a", "target": "Learning Technique"},
                              {"relation": "related_to", "target": "Spaced Repetition"}])
    k.save_passages(
        [
            {"text": "에빙하우스의 망각 곡선은 시간이 지나면 기억이 빠르게 사라진다는 것을 보여 준다.",
             "heading": "망각 곡선", "terms": ["Forgetting Curve"]},
            {"text": "간격 반복은 망각곡선을 이용한 학습 기법이다.", "heading": "간격 반복",
             "terms": ["Spaced Repetition", "Learning Technique"], "status": "authorized"},
            {"text": "복습 간격을 점점 늘리는 것이 핵심이다.", "kind": "summary", "heading": "간격 반복", "terms": ["Spaced Repetition"]},
            {"text": "간격 반복 간격 반복 간격 반복: 간격을 두고 복습한다.", "heading": "간격", "terms": ["Interleaving"]},
        ],
        source={"title": "기억의 과학", "kind": "web", "uri": "https://example.com/memory"},
    )
    return svc


@pytest.fixture(scope="module")
def kb(tmp_path_factory) -> OntologyService:
    return _seed(tmp_path_factory.mktemp("kmut"))


def _check(kb: OntologyService, sql: str, question: str | None = None) -> dict:
    return kb.validate_sql(sql, datasource=KB, question=question)


def _ours(result: dict) -> list[str]:
    return [m for m in [*result["errors"], *result["warnings"]] if any(mark in m for mark in OURS)]


_WALK = """
    WITH RECURSIVE kinds(id, name, depth) AS (
        SELECT id, name, 0 FROM terms WHERE name = 'Learning Technique'
        UNION ALL
        SELECT r.from_term_id, r.from_term, kinds.depth + 1
        FROM term_relations r JOIN kinds ON r.to_term_id = kinds.id
        WHERE r.relation = 'is_a' AND kinds.depth < 3
    )
    SELECT name FROM kinds WHERE depth > 0
"""
_WALK_Q = "What are the kinds of Learning Technique (is_a), up to three levels down?"
_BRIDGE = """
    SELECT COUNT(*) FROM passages p
    JOIN passage_terms pt ON pt.passage_id = p.id
    JOIN terms t ON t.id = pt.term_id
    WHERE t.name IN ('Spaced Repetition', 'Learning Technique')
"""
_BRIDGE_Q = "How many passages are about Spaced Repetition or Learning Technique?"


# ------------------------------------------------------------------ mistakes the checks must name
def test_fts_rank_desc_with_limit_is_flagged(kb):
    sql = "SELECT passage_id FROM passages_fts WHERE passages_fts MATCH '\"간격\"*' ORDER BY rank DESC LIMIT 2"
    result = _check(kb, sql, "Which 2 passages best match 간격?")
    assert result["valid"] is False
    hits = [e for e in result["errors"] if RANK in e]
    assert len(hits) == 1 and "ORDER BY rank" in hits[0], result["errors"]


def test_bm25_desc_is_flagged(kb):
    sql = "SELECT passage_id FROM passages_fts WHERE passages_fts MATCH '\"간격\"*' ORDER BY bm25(passages_fts) DESC"
    result = _check(kb, sql)
    assert result["valid"] is True
    hits = [w for w in result["warnings"] if RANK in w]
    assert len(hits) == 1 and "bm25" in hits[0].casefold(), result["warnings"]


def test_relation_walk_without_the_named_relation_warns(kb):
    sql = _WALK.replace("r.relation = 'is_a' AND ", "")
    assert kb.run_sql(sql, datasource=KB)["row_count"] == 5  # Forgetting Curve and Interleaving's related_to leak in
    result = _check(kb, sql, _WALK_Q)
    hits = [w for w in result["warnings"] if RELATION in w]
    assert len(hits) == 1 and "is_a" in hits[0] and "r.relation" in hits[0], result["warnings"]

    korean = _check(kb, sql, "Learning Technique의 하위 종류를 세 단계까지 보여 줘.")
    assert any(RELATION in w for w in korean["warnings"]), korean["warnings"]


def test_bridge_count_star_fanout_warns(kb):
    assert kb.run_sql(_BRIDGE, datasource=KB)["rows"] == [[3]]  # the passage about both is counted twice
    result = _check(kb, _BRIDGE, _BRIDGE_Q)
    assert any(w.startswith(FAN_OUT) and "passage_terms" in w for w in result["warnings"]), result["warnings"]
    fixed = result.get("corrected_sql") or ""
    assert "COUNT(DISTINCT p.id)" in fixed, result
    assert kb.run_sql(fixed, datasource=KB)["rows"] == [[2]]


def test_verified_question_without_status_filter_warns(kb):
    for question in ("How many verified passages are there?", "검증된 구절은 몇 개인가요?", "승인된 구절은 몇 개인가요?"):
        result = _check(kb, "SELECT COUNT(*) FROM passages p", question)
        hits = [w for w in result["warnings"] if VERIFIED in w]
        assert len(hits) == 1 and "p.status = 'authorized'" in hits[0], (question, result["warnings"])
    loose = _check(kb, "SELECT COUNT(*) FROM passages p WHERE p.status <> 'retracted'", "How many verified passages are there?")
    assert any(VERIFIED in w for w in loose["warnings"]), loose["warnings"]


def test_relation_direction_flip_is_named(kb):
    sql = "SELECT r.to_term FROM term_relations r WHERE r.relation = 'is_a' AND r.from_term = 'Learning Technique'"
    result = _check(kb, sql, "What are the kinds of Learning Technique?")
    hits = [w for w in result["warnings"] if DIRECTION in w]
    assert len(hits) == 1 and "to_term" in hits[0], result["warnings"]


# ------------------------------------------------------------------ correct SQL stays quiet
_QUIET = (
    ("SELECT passage_id FROM passages_fts WHERE passages_fts MATCH '\"간격\"*' ORDER BY rank LIMIT 2", "Which 2 passages best match 간격?"),
    ("SELECT passage_id FROM passages_fts WHERE passages_fts MATCH '\"간격\"*' ORDER BY -rank DESC LIMIT 2", None),
    ("SELECT passage_id FROM passages_fts WHERE passages_fts MATCH '\"간격\"*' ORDER BY -bm25(passages_fts) DESC", None),
    ("SELECT passage_id, bm25(passages_fts) AS score FROM passages_fts WHERE passages_fts MATCH '\"간격\"*' ORDER BY score LIMIT 2", None),
    (_WALK, _WALK_Q),
    ("SELECT r.to_term FROM term_relations r WHERE r.relation = 'is_a' AND r.from_term = 'Spaced Repetition'",
     "What is Spaced Repetition a kind of?"),
    (_BRIDGE.replace("COUNT(*)", "COUNT(DISTINCT p.id)"), _BRIDGE_Q),
    ("SELECT t.name, COUNT(p.id) FROM terms t JOIN passage_terms pt ON pt.term_id = t.id JOIN passages p ON p.id = pt.passage_id GROUP BY t.name",
     "How many passages does each concept have?"),
    ("SELECT COUNT(*) FROM passages p JOIN passage_terms pt ON pt.passage_id = p.id JOIN terms t ON t.id = pt.term_id WHERE t.name = 'Spaced Repetition'",
     "How many passages are about Spaced Repetition?"),
    ("SELECT COUNT(*) FROM passages p WHERE p.status = 'authorized'", "How many verified passages are there?"),
    ("SELECT r.from_term FROM term_relations r WHERE r.relation = 'is_a' AND r.to_term = 'Learning Technique' AND r.status = 'authorized'",
     "검증된 Learning Technique의 하위 종류는?"),
    ("""
        WITH RECURSIVE kinds(id, depth) AS (
            SELECT id, 0 FROM terms WHERE name = 'Learning Technique'
            UNION ALL
            SELECT r.from_term_id, kinds.depth + 1 FROM term_relations r JOIN kinds ON r.to_term_id = kinds.id
            WHERE r.relation = 'is_a' AND kinds.depth < 3)
        SELECT p.id FROM passages_fts JOIN passages p ON p.id = passages_fts.passage_id
        WHERE passages_fts MATCH '"간격"*' AND p.id IN (
            SELECT pt.passage_id FROM passage_terms pt WHERE pt.term_id IN (SELECT id FROM kinds WHERE depth > 0))
        ORDER BY rank LIMIT 3
    """, "Which 3 passages about the kinds of Learning Technique best match 간격?"),
)


def test_correct_knowledge_queries_stay_quiet(kb):
    for sql, question in _QUIET:
        result = _check(kb, sql, question)
        assert result["valid"], (sql, result["errors"])
        assert result["warnings"] == [], (sql, result["warnings"])


# ------------------------------------------------------------------ only the knowledge store
_WRONG = (
    ("SELECT passage_id FROM passages_fts WHERE passages_fts MATCH 'spacing' ORDER BY rank DESC LIMIT 2", None),
    (_WALK.replace("r.relation = 'is_a' AND ", ""), _WALK_Q),
    (_BRIDGE, _BRIDGE_Q),
    ("SELECT COUNT(*) FROM passages p", "How many verified passages are there?"),
)


def test_knowledge_checks_are_silent_outside_the_knowledge_store(kb, tmp_path):
    path = tmp_path / "lookalike.sqlite"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE passages (id INTEGER PRIMARY KEY, text TEXT NOT NULL, status TEXT NOT NULL);
        CREATE TABLE terms (id TEXT PRIMARY KEY, name TEXT NOT NULL);
        CREATE TABLE passage_terms (passage_id INTEGER NOT NULL REFERENCES passages(id), term_id TEXT NOT NULL REFERENCES terms(id),
                                    PRIMARY KEY (passage_id, term_id));
        CREATE TABLE term_relations (id TEXT PRIMARY KEY, from_term_id TEXT REFERENCES terms(id), from_term TEXT,
                                     relation TEXT, to_term_id TEXT REFERENCES terms(id), to_term TEXT);
        CREATE VIRTUAL TABLE passages_fts USING fts5(passage_id UNINDEXED, text);
        INSERT INTO passages VALUES (1, 'spacing works', 'authorized'), (2, 'spacing again', 'unverified');
        INSERT INTO terms VALUES ('a', 'Spaced Repetition'), ('b', 'Learning Technique');
        INSERT INTO passage_terms VALUES (1, 'a'), (1, 'b'), (2, 'a');
        INSERT INTO term_relations VALUES ('r1', 'a', 'Spaced Repetition', 'is_a', 'b', 'Learning Technique');
        INSERT INTO passages_fts (passage_id, text) VALUES (1, 'spacing works'), (2, 'spacing again');
    """)
    con.commit()
    con.close()
    kb.add_datasource("lookalike", f"sqlite:///{path}")
    for sql, question in _WRONG:
        result = kb.validate_sql(sql, datasource="lookalike", question=question)
        assert not [m for m in [*result["errors"], *result["warnings"]] if any(k in m for k in (RANK, RELATION, DIRECTION, VERIFIED))], (
            sql, result)
        assert not any(RANK in e for e in result["errors"])
    # The same mistakes on the knowledge store are flagged, so the silence above is the datasource's.
    for sql, question in _WRONG:
        assert _ours(_check(kb, sql, question)), sql


# ------------------------------------------------------------------ verdicts keep under rewrites
_REWRITES = (
    # (original, rewritten): aliases, JOIN order and CTE names that change nothing the SQL means.
    ("SELECT p.id FROM passages_fts JOIN passages p ON p.id = passages_fts.passage_id WHERE passages_fts MATCH '\"간격\"*' "
     "ORDER BY rank DESC LIMIT 2",
     "SELECT x.id FROM passages AS x JOIN passages_fts ON passages_fts.passage_id = x.id WHERE passages_fts MATCH '\"간격\"*' "
     "ORDER BY passages_fts.rank DESC LIMIT 2", None),
    (_WALK.replace("r.relation = 'is_a' AND ", ""),
     _WALK.replace("r.relation = 'is_a' AND ", "").replace("kinds", "tree").replace(" r ", " rel ").replace("r.", "rel."), _WALK_Q),
    (_WALK, _WALK.replace("kinds", "sub"), _WALK_Q),
    (_BRIDGE,
     """SELECT COUNT(*) FROM passage_terms link JOIN terms c ON c.id = link.term_id JOIN passages x ON x.id = link.passage_id
        WHERE c.name IN ('Spaced Repetition', 'Learning Technique')""", _BRIDGE_Q),
    (_BRIDGE.replace("COUNT(*)", "COUNT(DISTINCT p.id)"),
     """SELECT COUNT(DISTINCT x.id) FROM terms c JOIN passage_terms link ON link.term_id = c.id JOIN passages x ON x.id = link.passage_id
        WHERE c.name IN ('Spaced Repetition', 'Learning Technique')""", _BRIDGE_Q),
    ("SELECT COUNT(*) FROM passages p", "SELECT COUNT(*) FROM passages AS q", "How many verified passages are there?"),
    ("SELECT COUNT(*) FROM passages p WHERE p.status = 'authorized'", "SELECT COUNT(*) FROM passages q WHERE 'authorized' = q.status",
     "How many verified passages are there?"),
)


def test_knowledge_verdicts_survive_alias_and_join_reordering(kb):
    expected = (True, True, False, True, False, True, False)  # flagged or not, written down for each pair
    for (first, second, question), flagged in zip(_REWRITES, expected, strict=True):
        a, b = _ours(_check(kb, first, question)), _ours(_check(kb, second, question))
        assert bool(a) is flagged and bool(b) is flagged, (first, a, second, b)
        assert len(a) == len(b), (a, b)
