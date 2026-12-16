"""Superseded and retracted facts stay in the knowledge tables: a plain read must hear about them.

The frozen benchmark below labels each query warn or no-warn over one seeded store. The checks are
scored as precision and recall, and both must stay at 100%.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, replace

import pytest

from auto_ontology_mcp.config import Settings
from auto_ontology_mcp.service import OntologyService

KB = "knowledge"
MARK = "Read current facts only"
CURRENT_TOTAL = 1700.0  # rent 1200 (the new version) + food 500; taxi is retracted
RAW_TOTAL = 2750.0  # rent 1000 + rent 1200 + food 500 + taxi 50


def _seed(home) -> OntologyService:
    """Expense with one superseded and one retracted row, Vendor and Budget without history,
    Payment with a superseded row only, relations and passages with retired rows. Semantic search is
    off: these checks are lexical and the embedder only slows the seeding down."""
    settings = replace(
        Settings.from_env(), home=home, store_path=home / "ontology.db", token=None, vault=None, semantic_search=False
    )
    svc = OntologyService(settings)
    k = svc.knowledge
    k.define_entity("Vendor", columns=[{"name": "name", "type": "text", "required": True}], keys=["name"])
    k.define_entity(
        "Expense",
        columns=[
            {"name": "item", "type": "text", "required": True},
            {"name": "amount", "type": "number"},
            {"name": "spent_on", "type": "date"},
            {"name": "vendor", "type": "ref", "ref": "Vendor"},
        ],
        keys=["item"],
    )
    k.define_entity(
        "Payment",
        columns=[{"name": "ref", "type": "text", "required": True}, {"name": "amount", "type": "number"}],
        keys=["ref"],
    )
    k.define_entity(
        "Budget",
        columns=[{"name": "month", "type": "text", "required": True}, {"name": "amount", "type": "number"}],
        keys=["month"],
    )
    k.add_records("Vendor", [{"name": "Acme"}, {"name": "Beta"}], source={"title": "vendors"})
    added = k.add_records(
        "Expense",
        [
            {"item": "rent", "amount": 1000, "spent_on": "2025-01-01", "vendor": "Acme"},
            {"item": "food", "amount": 500, "spent_on": "2025-01-02", "vendor": "Beta"},
            {"item": "taxi", "amount": 50, "spent_on": "2025-01-03", "vendor": "Acme"},
        ],
        source={"title": "ledger"},
    )
    rent, _food, taxi = added["inserted"]
    k.edit_records("Expense", "supersede", [rent], values={"amount": 1200})
    k.edit_records("Expense", "retract", [taxi], values={"retracted_reason": "duplicate"})
    paid = k.add_records("Payment", [{"ref": "p1", "amount": 10}, {"ref": "p2", "amount": 20}], source={"title": "bank"})
    k.edit_records("Payment", "supersede", [paid["inserted"][0]], values={"amount": 15})
    k.add_records("Budget", [{"month": "2025-01", "amount": 2000}], source={"title": "plan"})

    k.save_concept("Learning Technique", "A method for learning more effectively.")
    k.save_concept("Spaced Repetition", "Reviewing at increasing intervals.",
                   relations=[{"relation": "is_a", "target": "Learning Technique"}])
    k.save_concept("Cramming", "Studying all at once.",
                   relations=[{"relation": "is_a", "target": "Learning Technique", "status": "retracted",
                               "retracted_reason": "not a technique"}])
    k.save_passages(
        [
            {"text": "Spacing reviews over days beats cramming.", "heading": "spacing"},
            {"text": "Spacing works only for vocabulary.", "heading": "spacing", "status": "superseded"},
            {"text": "Spacing was invented in 2020.", "heading": "spacing", "status": "retracted"},
        ],
        source={"title": "notes", "kind": "note"},
    )
    return svc


@pytest.fixture(scope="module")
def kb(tmp_path_factory) -> OntologyService:
    """One seeded store for the read-only tests; a test that writes seeds its own."""
    return _seed(tmp_path_factory.mktemp("stale"))


_WALK = """
    WITH RECURSIVE kinds(id, name, depth) AS (
        SELECT id, name, 0 FROM terms WHERE name = 'Learning Technique'
        UNION ALL
        SELECT r.from_term_id, r.from_term, kinds.depth + 1
        FROM term_relations r JOIN kinds ON r.to_term_id = kinds.id
        WHERE r.relation = 'is_a' AND kinds.depth < 5{extra}
    )
    SELECT name, depth FROM kinds ORDER BY depth
"""

_FTS = """
    SELECT p.id, p.text
    FROM passages_fts JOIN passages p ON p.id = passages_fts.passage_id
    WHERE passages_fts MATCH '"spacing"*'{extra}
"""


@dataclass(frozen=True)
class Case:
    id: str
    sql: str
    warn: bool
    question: str | None = None


CASES: tuple[Case, ...] = (
    # ---- warn: a plain read of a table that keeps superseded or retracted rows
    Case("sum", "SELECT SUM(amount) FROM expense", True),
    Case("count", "SELECT COUNT(*) FROM expense", True),
    Case("avg", "SELECT AVG(amount) AS mean FROM expense", True),
    Case("lookup_by_key", "SELECT item, amount FROM expense WHERE item = 'rent'", True),
    Case("star_lookup", "SELECT * FROM expense WHERE item = 'rent'", True),
    Case(
        "join_other_entity",
        "SELECT v.name, SUM(e.amount) FROM expense e JOIN vendor v ON v.id = e.vendor_id GROUP BY v.name",
        True,
    ),
    Case("cte", "WITH t AS (SELECT item, amount FROM expense) SELECT SUM(amount) FROM t", True),
    Case("cte_star", "WITH t AS (SELECT * FROM expense) SELECT SUM(amount) FROM t", True),
    Case("subquery", "SELECT SUM(s.amount) FROM (SELECT amount FROM expense WHERE amount > 10) AS s", True),
    Case("recursive_relations", _WALK.format(extra=""), True),
    Case("fts_passages", _FTS.format(extra=""), True),
    Case("korean_question", "SELECT SUM(amount) FROM expense", True, "이번 달 지출 합계는 얼마야?"),
    Case("past_year_question", "SELECT SUM(amount) FROM expense", True, "How much did I spend in 2025?"),
    Case("not_superseded_with_retracted", "SELECT SUM(amount) FROM expense WHERE _status <> 'superseded'", True),
    # ---- no-warn: the query already says which version it wants, or there is no history
    Case("authorized_only", "SELECT SUM(amount) FROM expense WHERE _status = 'authorized'", False),
    Case(
        "not_in_retired",
        "SELECT SUM(amount) FROM expense WHERE _status NOT IN ('superseded', 'retracted')",
        False,
    ),
    Case("not_superseded_no_retracted", "SELECT SUM(amount) FROM payment WHERE _status <> 'superseded'", False),
    Case("valid_until_null", "SELECT SUM(amount) FROM expense WHERE _valid_until IS NULL", False),
    Case(
        "valid_time_window",
        "SELECT SUM(amount) FROM expense WHERE _valid_from <= '2025-06-01' "
        "AND (_valid_until IS NULL OR _valid_until > '2025-06-01')",
        False,
    ),
    Case("reads_status", "SELECT item, amount, _status FROM expense", False),
    Case("reads_superseded_by", "SELECT item, amount, _superseded_by FROM expense WHERE item = 'rent'", False),
    Case("reads_retracted_reason", "SELECT item, _retracted_reason FROM expense", False),
    Case("reads_value_history", "SELECT item, _value_history FROM expense", False),
    Case("no_history_table", "SELECT SUM(amount) FROM budget", False),
    Case("no_history_vendor", "SELECT COUNT(*) FROM vendor", False),
    Case(
        "cte_filtered_outside",
        "WITH t AS (SELECT * FROM expense) SELECT SUM(amount) FROM t WHERE _status NOT IN ('superseded', 'retracted')",
        False,
    ),
    Case(
        "join_filtered_in_on",
        "SELECT v.name, SUM(e.amount) FROM vendor v "
        "JOIN expense e ON v.id = e.vendor_id AND e._status NOT IN ('superseded', 'retracted') GROUP BY v.name",
        False,
    ),
    Case(
        "recursive_filtered",
        _WALK.format(extra=" AND r.status NOT IN ('superseded', 'retracted')"),
        False,
    ),
    Case("fts_filtered", _FTS.format(extra=" AND p.status NOT IN ('superseded', 'retracted')"), False),
)


def _flagged(result: dict) -> list[str]:
    return [w for w in result["warnings"] if MARK in w]


def _score(predicted: dict[str, bool]) -> tuple[float, float, list[str]]:
    expected = {c.id: c.warn for c in CASES}
    tp = sum(1 for k, v in predicted.items() if v and expected[k])
    fp = [k for k, v in predicted.items() if v and not expected[k]]
    fn = [k for k, v in predicted.items() if not v and expected[k]]
    precision = tp / (tp + len(fp)) if tp + len(fp) else 1.0
    recall = tp / (tp + len(fn)) if tp + len(fn) else 1.0
    return precision, recall, fp + fn


def test_the_frozen_set_is_as_large_as_promised():
    assert len(CASES) >= 16
    assert len({c.id for c in CASES}) == len(CASES)
    assert sum(c.warn for c in CASES) >= 8 and sum(not c.warn for c in CASES) >= 8


def test_validate_sql_scores_full_precision_and_recall(kb):
    predicted = {}
    for case in CASES:
        result = kb.validate_sql(case.sql, datasource=KB, question=case.question)
        assert result["valid"], (case.id, result["errors"])
        predicted[case.id] = bool(_flagged(result))
    precision, recall, wrong = _score(predicted)
    assert (precision, recall) == (1.0, 1.0), wrong


def test_run_sql_scores_full_precision_and_recall(kb):
    predicted = {}
    for case in CASES:
        result = kb.run_sql(case.sql, question=case.question, datasource=KB)
        predicted[case.id] = bool(_flagged(result))
    precision, recall, wrong = _score(predicted)
    assert (precision, recall) == (1.0, 1.0), wrong


def test_the_warning_counts_rows_and_its_sql_answers_with_current_facts(kb):
    result = kb.validate_sql("SELECT SUM(amount) FROM expense", datasource=KB)
    [warning] = _flagged(result)
    assert "expense" in warning and "1 superseded" in warning and "1 retracted" in warning
    assert "current=true" in warning
    fixed = warning.split(MARK + ": ", 1)[1].split(" (or pass", 1)[0]
    assert "NOT IN ('superseded', 'retracted')" in fixed
    assert kb.run_sql(fixed, datasource=KB)["rows"] == [[CURRENT_TOTAL]]
    assert not _flagged(kb.validate_sql(fixed, datasource=KB))


def test_a_question_about_a_past_year_gets_the_point_in_time_form(kb):
    result = kb.validate_sql("SELECT SUM(amount) FROM expense", datasource=KB, question="How much did I spend in 2025?")
    [warning] = _flagged(result)
    fixed = warning.split(MARK + ": ", 1)[1].split(" (or pass", 1)[0]
    assert "_valid_until" in fixed and "2025-12-31" in fixed and "'retracted'" in fixed
    # The old rent row was valid until it was superseded today, so at the end of 2025 it was the fact,
    # and the row that replaced it was not yet; the retracted taxi never was.
    assert kb.run_sql(fixed, datasource=KB)["rows"] == [[1500.0]]


def test_relations_and_passages_name_their_status_column(kb):
    walk = _flagged(kb.validate_sql(_WALK.format(extra=""), datasource=KB))
    assert len(walk) == 1 and "term_relations" in walk[0] and "r.status NOT IN" in walk[0]
    fts = _flagged(kb.validate_sql(_FTS.format(extra=""), datasource=KB))
    assert len(fts) == 1 and "passages" in fts[0] and "1 superseded" in fts[0] and "p.status NOT IN" in fts[0]


def test_one_warning_per_table_and_one_probe_per_table(kb, monkeypatch):
    calls: list[str] = []
    original = kb.knowledge.history_counts

    def counting(ds, tables):
        calls.extend(tables)
        return original(ds, tables)

    monkeypatch.setattr(kb.knowledge, "history_counts", counting)
    sql = (
        "SELECT (SELECT SUM(amount) FROM expense) AS total, "
        "(SELECT COUNT(*) FROM expense) AS n, (SELECT COUNT(*) FROM vendor) AS v"
    )
    result = kb.validate_sql(sql, datasource=KB)
    assert len(_flagged(result)) == 1
    assert sorted(calls) == ["expense", "vendor"]


def test_run_sql_current_answers_with_current_facts(kb):
    plain = kb.run_sql("SELECT SUM(amount) FROM expense", datasource=KB)
    assert plain["rows"] == [[RAW_TOTAL]] and "current_only" not in plain
    current = kb.run_sql("SELECT SUM(amount) FROM expense", datasource=KB, current=True)
    assert current["rows"] == [[CURRENT_TOTAL]] and current["current_only"] is True
    assert not _flagged(current)
    lookup = kb.run_sql("SELECT e.item, e.amount FROM expense e WHERE e.item = 'rent'", datasource=KB, current=True)
    assert lookup["rows"] == [["rent", 1200.0]]
    walk = kb.run_sql(_WALK.format(extra=""), datasource=KB, current=True)
    assert [r[0] for r in walk["rows"]] == ["Learning Technique", "Spaced Repetition"]
    fts = kb.run_sql(_FTS.format(extra=""), datasource=KB, current=True)
    assert [r[1] for r in fts["rows"]] == ["Spacing reviews over days beats cramming."]
    joined = kb.run_sql(
        "SELECT v.name, SUM(e.amount) FROM expense e JOIN vendor v ON v.id = e.vendor_id GROUP BY v.name ORDER BY v.name",
        datasource=KB, current=True,
    )
    assert joined["rows"] == [["Acme", 1200.0], ["Beta", 500.0]]


def test_current_keeps_disputed_rows_and_authorized_keeps_its_meaning(tmp_path):
    kb = _seed(tmp_path)
    k = kb.knowledge
    k.add_records("Budget", [{"month": "2025-01", "amount": 2500}], source={"title": "memo"}, on_conflict="flag")
    current = kb.run_sql("SELECT COUNT(*) FROM budget", datasource=KB, current=True)
    assert current["rows"] == [[1]] and current["disputed_warnings"]
    authorized = kb.run_sql("SELECT SUM(amount) FROM expense", datasource=KB, authorized=True)
    assert authorized["rows"] == [[None]] and authorized["authorized_only"] is True
    assert not _flagged(authorized)


def test_query_context_counts_retired_records(kb):
    ctx = kb.get_query_context(["Expense", "Vendor"], datasource=KB)
    views = {v["name"]: v for v in ctx["terms"]}
    assert views["Expense"]["superseded_records"] == 1 and views["Expense"]["retracted_records"] == 1
    assert "superseded_records" not in views["Vendor"]
    retired = [w for w in ctx["warnings"] if "superseded" in w]
    assert len(retired) == 1 and "current=true" in retired[0] and "expense" in retired[0]


def test_a_structured_datasource_is_left_alone(settings, tmp_path):
    path = tmp_path / "ledger.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE ledger (id INTEGER PRIMARY KEY, amount REAL, _status TEXT)")
    con.executemany("INSERT INTO ledger (amount, _status) VALUES (?, ?)", [(1, "superseded"), (2, "retracted"), (3, "ok")])
    con.commit()
    con.close()
    svc = OntologyService(settings)
    svc.add_datasource("ledger", f"sqlite:///{path}")
    result = svc.validate_sql("SELECT SUM(amount) FROM ledger", datasource="ledger")
    assert result["valid"] and not _flagged(result)
    ran = svc.run_sql("SELECT SUM(amount) FROM ledger", datasource="ledger", current=True)
    assert ran["rows"] == [[6.0]] and "current_only" not in ran and not _flagged(ran)


def test_the_tables_that_triggered_it_are_logged(kb, caplog):
    import logging

    with caplog.at_level(logging.INFO, logger="auto_ontology_mcp"):
        kb.validate_sql("SELECT SUM(amount) FROM expense", datasource=KB)
    assert "stale facts read without a current-fact filter: expense" in caplog.text
