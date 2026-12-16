"""check_answer catches an answer that cites a superseded or retracted fact, and names what replaced it.

AOM-225 warns when SQL reads retired rows; these checks cover the answer itself, written from a
query, from search results or from an earlier draft (issue #226). One seeded store serves the
read-only checks; a test that needs other settings seeds its own small store.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from fastmcp import Client

from auto_ontology_mcp.answers import quotes, retired_citations
from auto_ontology_mcp.config import Settings
from auto_ontology_mcp.errors import OntologyError
from auto_ontology_mcp.server import build_server
from auto_ontology_mcp.service import OntologyService

OLD_QUOTE = "The Acme contract renews every two years."
WITHDRAWN_QUOTE = "Beta may terminate with 30 days notice."
LIVE_QUOTE = "The Acme contract renews every year."


def _settings(home: Path, **kw) -> Settings:
    """Semantic search off: these checks are exact and the embedder only slows seeding."""
    base = Settings.from_env()
    return replace(base, home=home, store_path=home / "ontology.db", token=None, vault=None, semantic_search=False, **kw)


def _seed(svc: OntologyService) -> dict[str, int]:
    k = svc.knowledge
    k.define_entity(
        "Contract",
        columns=[{"name": "name", "type": "text", "required": True}, {"name": "amount", "type": "number"}],
        keys=["name"],
    )
    added = k.add_records(
        "Contract",
        [
            {"name": "Acme", "amount": 1000},  # superseded by a new version worth 1200
            {"name": "Beta", "amount": 3000},  # retracted
            {"name": "Gamma", "amount": 1000},  # live, the same value as Acme's old one
            {"name": "Delta", "amount": 7000},  # 7000 -> 7500 -> 7000 by update
            {"name": "Epsilon", "amount": 8000},  # 8000 -> 8800 by update
            {"name": "Zeta", "amount": 5000},  # 5000 -> 5200 -> 5000 by supersede
            {"name": "Theta", "amount": 2025},  # a year-like value, superseded
            {"name": "Iota", "amount": 7},  # a small count, retracted
        ],
        source={"title": "contract register"},
    )
    ids = dict(zip(("acme", "beta", "gamma", "delta", "epsilon", "zeta", "theta", "iota"), added["inserted"]))
    ids["acme_new"] = k.edit_records("Contract", "supersede", [ids["acme"]], values={"amount": 1200})["created_ids"][0]
    k.edit_records("Contract", "retract", [ids["beta"]], values={"retracted_reason": "signed in error"})
    k.edit_records("Contract", "update", [ids["delta"]], values={"amount": 7500})
    k.edit_records("Contract", "update", [ids["delta"]], values={"amount": 7000})
    k.edit_records("Contract", "update", [ids["epsilon"]], values={"amount": 8800})
    z1 = k.edit_records("Contract", "supersede", [ids["zeta"]], values={"amount": 5200})["created_ids"][0]
    k.edit_records("Contract", "supersede", [z1], values={"amount": 5000})
    k.edit_records("Contract", "supersede", [ids["theta"]], values={"amount": 2100})
    k.edit_records("Contract", "retract", [ids["iota"]], values={"retracted_reason": "typo"})
    k.save_passages(
        [
            {"text": OLD_QUOTE, "locator": "p. 3", "status": "superseded"},
            {"text": WITHDRAWN_QUOTE, "locator": "p. 4", "status": "retracted"},
            {"text": LIVE_QUOTE, "locator": "p. 9"},
        ],
        source={"title": "contract memo", "kind": "note", "uri": "file:///notes/contract-memo.md"},
    )
    return ids


@pytest.fixture(scope="module")
def kb(tmp_path_factory) -> tuple[OntologyService, dict[str, int]]:
    svc = OntologyService(_settings(tmp_path_factory.mktemp("retired")))
    return svc, _seed(svc)


def test_a_superseded_value_is_retired_and_the_current_one_passes(kb):
    svc, ids = kb
    out = svc.check_answer("The Acme contract is worth 1,000.")
    assert out["ok"] is False and out["verdict"] == "retired", out
    (item,) = out["retired"]
    assert item["figure"] == "1,000" and item["record_id"] == ids["acme"] and item["label"] == "Acme"
    assert item["status"] == "superseded" and item["current"] == 1200 and item["superseded_by"] == ids["acme_new"]
    assert "1,000" in out["message"] and "1200" in out["message"] and "superseded" in out["message"]
    assert out["query_id"] is None and out["row_verdict"] == "nothing_to_check"

    ok = svc.check_answer("The Acme contract is worth 1,200.")
    assert ok["ok"] is True and ok["verdict"] == "nothing_to_check" and "retired" not in ok


def test_a_retracted_value_carries_its_reason_and_no_replacement(kb):
    svc, ids = kb
    out = svc.check_answer("One contract was worth 3,000.")
    (item,) = out["retired"]
    assert out["verdict"] == "retired" and item["record_id"] == ids["beta"]
    assert item["status"] == "retracted" and item["retracted_reason"] == "signed in error" and "current" not in item
    assert "signed in error" in out["message"] and "current value" not in out["message"]


def test_another_records_live_value_named_by_its_label_is_not_flagged(kb):
    svc, _ = kb
    # Gamma holds 1000 now; Acme held it before.
    assert svc.check_answer("The Gamma contract is worth 1,000.")["ok"] is True
    # Without a label, a value some live record holds is not called old.
    assert svc.check_answer("A contract worth 1,000 is on file.")["ok"] is True
    # Naming both, the live holder wins.
    assert svc.check_answer("Acme is worth 1,200 and Gamma 1,000.")["ok"] is True


def test_a_value_that_came_back_is_not_flagged(kb):
    svc, ids = kb
    assert svc.check_answer("Delta is worth 7,000.")["ok"] is True  # 7000 -> 7500 -> 7000 by update
    assert svc.check_answer("Zeta is worth 5,000.")["ok"] is True  # 5000 -> 5200 -> 5000 by supersede
    # An old value of a live record is reported from its history, with the time it changed.
    out = svc.check_answer("Epsilon is worth 8,000.")
    (item,) = out["retired"]
    assert item["record_id"] == ids["epsilon"] and item["current"] == 8800 and item.get("changed_at")
    assert svc.check_answer("Delta was 7,500 for a while.")["retired"][0]["current"] == 7000


def test_years_small_counts_and_question_numbers_are_skipped(kb):
    svc, _ = kb
    out = svc.check_answer("In 2025 Theta and Iota had 7 contracts.")
    assert out["ok"] is True, out
    assert svc.check_answer("Yes, Acme is 1,000.", question="Is Acme worth 1000?")["ok"] is True


def test_a_quote_of_a_retired_passage_names_its_source(kb):
    svc, _ = kb
    out = svc.check_answer(f"The memo says “{OLD_QUOTE}”")
    (item,) = out["retired"]
    assert item["quote"] == OLD_QUOTE.rstrip(".") and item["status"] == "superseded" and item["table"] == "passages"
    assert item["source"]["title"] == "contract memo" and item["source"]["locator"] == "p. 3"
    assert item["source"]["uri"] == "file:///notes/contract-memo.md"
    withdrawn = svc.check_answer(f"「{WITHDRAWN_QUOTE}」")
    assert withdrawn["retired"][0]["status"] == "retracted" and "withdrawn" in withdrawn["message"]
    assert svc.check_answer(f"The memo says \"{LIVE_QUOTE}\"")["ok"] is True
    assert svc.check_answer("It says “short”.")["ok"] is True


def test_query_rows_back_a_figure_unless_the_answer_names_the_retired_record(kb):
    svc, ids = kb
    ran = svc.run_sql("SELECT name, amount FROM contract", datasource="knowledge")
    # The raw rows hold Acme's old 1000 and Beta's retracted 3000.
    named = svc.check_answer("Acme is worth 1,000.", ran["query_id"])
    assert named["verdict"] == "retired" and named["row_verdict"] == "backed" and named["query_id"] == ran["query_id"]
    assert named["retired"][0]["record_id"] == ids["acme"]
    assert svc.check_answer("One contract is worth 3,000.", ran["query_id"])["verdict"] == "backed"
    # stale keeps working, and retired comes first.
    stale = svc.check_answer("Gamma totals 9,999.", ran["query_id"], earlier="We guessed 9,999.")
    assert stale["verdict"] == "stale" and "retired" not in stale
    both = svc.check_answer("Acme is 1,000 and the total is 9,999.", ran["query_id"], earlier="We guessed 9,999.")
    assert both["verdict"] == "retired" and both["row_verdict"] == "stale" and both["flagged"] == ["9,999"]


def test_pure_check_needs_exact_values():
    facts = {"records": [{"table": "t", "record_id": 1, "label": "A", "field": "x", "value": 640.0, "status": "superseded", "current": 700}]}
    assert retired_citations("A is 634.", facts) == []
    assert retired_citations("A is 640.", facts)[0]["current"] == 700
    assert quotes("“a b c d e f g h”") == ["a b c d e f g h"]


def test_without_a_readable_knowledge_store_nothing_about_retired_facts_comes_back(tmp_path: Path):
    empty = OntologyService(_settings(tmp_path / "empty"))
    with pytest.raises(OntologyError, match="query_id") as no_store:
        empty.check_answer("The Acme contract is worth 1,000.")

    home = tmp_path / "guarded"
    home.mkdir()
    policy = home / "policy.json"
    policy.write_text(json.dumps({
        "default_deny": True,
        "users": {"alice": {"role": "viewer", "datasources": ["sales"]}, "bob": {"role": "admin", "datasources": ["*"]}},
    }), encoding="utf-8")
    svc = OntologyService(_settings(home, access_policy_path=policy, user="bob"))
    _seed(svc)
    assert svc.check_answer("The Acme contract is worth 1,000.", principal="bob")["verdict"] == "retired"
    with pytest.raises(OntologyError, match="query_id") as denied:
        svc.check_answer("The Acme contract is worth 1,000.", principal="alice")
    assert str(denied.value) == str(no_store.value)
    assert "Acme" not in str(denied.value) and "1200" not in str(denied.value)


def test_pii_columns_are_neither_matched_nor_shown(tmp_path: Path):
    svc = OntologyService(_settings(tmp_path))
    ids = _seed(svc)
    svc.scan_datasource("knowledge", pii_columns=["contract.name"])
    (item,) = svc.check_answer("One contract was worth 3,000.")["retired"]
    assert item["record_id"] == ids["beta"] and "label" not in item
    svc.scan_datasource("knowledge", pii_columns=["contract.amount"])
    out = svc.check_answer("One contract was worth 3,000.")
    assert out["ok"] is True and "retired" not in out


async def test_mcp_tool_returns_retired_without_a_query_id(kb):
    svc, _ = kb
    async with Client(build_server(svc.settings, svc)) as client:
        out = (await client.call_tool("check_answer", {"answer": "The Acme contract is worth 1,000."})).data
    assert out["ok"] is False and out["verdict"] == "retired"
    assert out["retired"][0]["current"] == 1200 and out["retired"][0]["table"] == "contract"
