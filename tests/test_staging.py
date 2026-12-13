"""Staging: an AI's batch of writes is kept only when the golden queries still hold.

Each test compares a full dump of both stores before begin and after rollback, so "rolled back"
means byte-for-byte the same rows, not just the same counts.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from auto_ontology_mcp.errors import OntologyError
from auto_ontology_mcp.server import build_server
from auto_ontology_mcp.service import OntologyService

# Rows that move with every call by design: the write counter, the change log and the query log.
VOLATILE = {"meta", "changelog", "query_log"}


def _dump(path: Path, skip: set[str] = frozenset()) -> dict[str, list]:
    if not path.exists():
        return {}
    con = sqlite3.connect(path)
    try:
        names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        out = {}
        for n in names:
            if n in skip or n.endswith(("_data", "_idx", "_docsize", "_config", "_content")):
                continue  # FTS shadow tables follow their content table
            out[n] = sorted(map(repr, con.execute(f'SELECT * FROM "{n}"').fetchall()))
        out["__schema__"] = sorted(r[0] or "" for r in con.execute("SELECT sql FROM sqlite_master"))
        return out
    finally:
        con.close()


def _state(svc: OntologyService) -> tuple[dict, dict]:
    return _dump(svc.store.path, VOLATILE), _dump(svc.knowledge.path)


def _seed(svc: OntologyService) -> None:
    k = svc.knowledge
    k.define_entity("Company", [{"name": "name"}, {"name": "city"}], table="companies", keys=["name"])
    k.add_records("Company", [{"name": "Acme", "city": "Seoul"}, {"name": "Globex", "city": "Busan"}], source={"title": "seed.txt"})
    svc.staging.save_golden_query("companies", "SELECT name FROM companies", expect_rows=2, datasource="knowledge")
    svc.staging.save_golden_query("acme is in seoul", "SELECT 1 FROM companies WHERE name = 'Acme' AND city = 'Seoul'", min_rows=1, datasource="knowledge")


def _rows(svc: OntologyService, sql: str) -> list:
    return svc.run_sql(sql, datasource="knowledge")["rows"]


def test_passing_verify_commits_and_keeps_the_changes(settings):
    svc = OntologyService(settings)
    _seed(svc)
    svc.staging.begin("add people")
    svc.knowledge.define_entity("Person", [{"name": "name"}, {"name": "employer", "type": "ref:Company"}], table="people", keys=["name"])
    svc.knowledge.add_records("Person", [{"name": "Kim", "employer": "Acme"}], source={"title": "minutes.pdf"})
    out = svc.staging.finish()
    assert out["passed"] and out["committed"], out
    assert all(g["passed"] for g in out["golden"])
    assert _rows(svc, "SELECT name FROM people") == [["Kim"]]
    assert not svc.staging.dir.exists(), "the snapshot is dropped on commit"
    assert svc.staging.status()["open"] is False


def test_sql_error_rolls_both_stores_back_to_begin(settings):
    svc = OntologyService(settings)
    _seed(svc)
    before = _state(svc)
    svc.staging.begin("bad remodel")
    svc.knowledge.define_entity("Person", [{"name": "name"}])
    svc.knowledge.add_records("Person", [{"name": "Lee"}])
    svc.knowledge.save_concept("Merger", "Two companies becoming one.", ontology={"subclass_of": "Event"})
    svc.knowledge.define_entity("Company", delete=True, force=True)  # breaks every golden query
    assert _state(svc) != before
    out = svc.staging.finish()
    assert out["passed"] is False and out["rolled_back"] is True
    assert any("companies" in p for p in out["problems"]), out["problems"]
    assert _state(svc) == before
    assert _rows(svc, "SELECT name FROM companies ORDER BY name") == [["Acme"], ["Globex"]]
    names = {t["name"] for t in svc.store.terms(svc.knowledge.ds()["id"])}
    assert {"Person", "Merger"}.isdisjoint(names) and "Company" in names


def test_row_count_violation_blocks_commit_and_rollback_restores(settings):
    svc = OntologyService(settings)
    _seed(svc)
    before = _state(svc)
    svc.staging.begin()
    svc.knowledge.add_records("Company", [{"name": "Initech", "city": "Daegu"}])  # companies now has 3 rows
    report = svc.staging.verify()
    assert report["passed"] is False
    assert report["problems"] == ["golden query 'companies' (knowledge): expected 2 rows, got 3"]
    with pytest.raises(OntologyError, match="verify failed"):
        svc.staging.commit()
    out = svc.staging.rollback()
    assert out["rolled_back"] and out["changes_undone"] >= 1
    assert _state(svc) == before
    assert len(_rows(svc, "SELECT * FROM companies")) == 2


def test_disputed_surge_fails_verify(settings):
    svc = OntologyService(settings)
    _seed(svc)
    before = _state(svc)
    svc.staging.begin()
    svc.knowledge.add_records(
        "Company", [{"name": "Acme", "city": "Incheon"}, {"name": "Globex", "city": "Ulsan"}],
        source={"title": "rumor.txt"}, on_conflict="flag",
    )
    report = svc.staging.verify(max_disputed_increase=1)
    assert report["disputed"]["rise"] == 2
    assert report["passed"] is False and "disputed facts rose by 2" in report["problems"][-1]
    assert svc.staging.verify(max_disputed_increase=2)["passed"] is True, "within the allowed rise it passes"
    svc.staging.rollback()
    assert _state(svc) == before
    assert svc.staging.disputed() == 0


def test_mapping_changes_on_a_database_roll_back(svc):
    """Term mappings of a registered database are staged too (the database itself is never written)."""
    svc.save_table_terms("regions", [{"name": "Region", "description": "A sales region.", "columns": [{"column": "region_name", "display_name": "Region Name"}]}])
    svc.staging.save_golden_query("regions", "SELECT region_id FROM regions", min_rows=1)
    before = _dump(svc.store.path, VOLATILE)
    svc.staging.begin("remodel regions")
    svc.save_table_terms("regions", [{"name": "Sales Area", "description": "Renamed.", "columns": [{"column": "region_name", "display_name": "Area"}]}])
    svc.save_glossary([{"name": "SA", "definition": "Sales Area"}])
    assert _dump(svc.store.path, VOLATILE) != before
    svc.staging.rollback("reviewer disliked the rename")
    assert _dump(svc.store.path, VOLATILE) == before
    assert svc.get_term("Region")["name"] == "Region"


def test_commit_needs_a_fresh_passing_verify(settings):
    svc = OntologyService(settings)
    _seed(svc)
    svc.staging.begin()
    with pytest.raises(OntologyError, match="Verify the staging first"):
        svc.staging.commit()
    assert svc.staging.verify()["passed"]
    svc.knowledge.add_records("Company", [{"name": "Initech"}])
    with pytest.raises(OntologyError, match="changed after the last verify"):
        svc.staging.commit()
    with pytest.raises(OntologyError, match="already open"):
        svc.staging.begin()
    assert svc.staging.commit(force=True)["committed"]
    with pytest.raises(OntologyError, match="No staging is open"):
        svc.staging.rollback()


def test_staging_survives_a_restart_and_rollback_removes_a_new_knowledge_store(settings):
    svc = OntologyService(settings)
    svc.staging.begin("first knowledge ever")
    assert not svc.knowledge.path.exists()
    svc.knowledge.define_entity("Note", [{"name": "title"}])
    restarted = OntologyService(settings)
    assert restarted.staging.status()["open"] is True
    restarted.staging.rollback()
    assert not restarted.knowledge.path.exists()
    assert restarted.store.datasource_by_name("knowledge") is None


def test_golden_query_validation(settings):
    svc = OntologyService(settings)
    _seed(svc)
    with pytest.raises(OntologyError):
        svc.staging.save_golden_query("wipe", "DELETE FROM companies", datasource="knowledge")
    with pytest.raises(OntologyError, match="min_rows"):
        svc.staging.save_golden_query("bad", "SELECT 1", min_rows=3, max_rows=1, datasource="knowledge")
    out = svc.staging.save_golden_query("companies", "SELECT name FROM companies", expect_rows=5, datasource="knowledge")
    assert out["golden_queries"] == 2, "the same name updates in place"
    assert svc.staging.save_golden_query("companies", delete=True, datasource="knowledge")["golden_queries"] == 1


async def test_tools_run_the_whole_loop(settings):
    svc = OntologyService(settings)
    _seed(svc)
    before = _state(svc)
    async with Client(build_server(settings, svc)) as client:
        await client.call_tool("save_golden_query", {"name": "no empty names", "sql": "SELECT id FROM companies WHERE name = ''", "max_rows": 0, "datasource": "knowledge"})
        begun = (await client.call_tool("stage_changes", {"action": "begin", "label": "bad batch"})).structured_content
        assert begun["golden_queries"] == 3
        await client.call_tool("add_records", {"entity": "Company", "records": [{"name": "Hooli"}]})
        done = (await client.call_tool("stage_changes", {"action": "finish"})).structured_content
        assert done["rolled_back"] is True
        assert _state(svc)[1] == before[1]
        await client.call_tool("stage_changes", {"action": "begin"})
        await client.call_tool("save_concept", {"name": "Market", "description": "Where companies sell."})
        done = (await client.call_tool("stage_changes", {"action": "finish"})).structured_content
        assert done["committed"] is True
        assert (await client.call_tool("stage_changes", {"action": "status"})).structured_content["open"] is False
        with pytest.raises(ToolError, match="No staging is open"):
            await client.call_tool("stage_changes", {"action": "verify"})


def test_disputed_term_relation_not_double_counted(settings):
    """Adding 1 disputed term_relation must increase disputed count by 1, not 2."""
    svc = OntologyService(settings)
    svc.knowledge.define_entity("Company", [{"name": "name"}], table="companies", keys=["name"])
    assert svc.staging.disputed() == 0

    svc.staging.begin("add one disputed relation")
    svc.knowledge.save_concept(
        "Revenue",
        "Gross income.",
        relations=[{"relation": "same_as", "target": "Sales", "status": "disputed"}],
    )

    report = svc.staging.verify(max_disputed_increase=1)
    assert report["disputed"]["at_begin"] == 0
    assert report["disputed"]["now"] == 1
    assert report["disputed"]["rise"] == 1
    assert report["passed"] is True
    svc.staging.rollback()
