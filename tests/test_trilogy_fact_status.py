"""Superseded and retracted facts survive the Ontology Trilogy round trip (issue #226, AOM-231).

Reloading an entity after one of its facts was superseded used to fail ("keys match several
records"); matching only the current row would instead let an older document write the old value
back. These tests pin the middle: keys find the current row, older values are reported as stale
instead of applied, and export_ontology(records=true) carries status and history to another store.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
from fastmcp import Client

from auto_ontology_mcp import trilogy
from auto_ontology_mcp.config import Settings
from auto_ontology_mcp.errors import KnowledgeError
from auto_ontology_mcp.server import build_server
from auto_ontology_mcp.service import OntologyService


def _service(home: Path) -> OntologyService:
    base = Settings.from_env()
    return OntologyService(replace(base, home=home, store_path=home / "ontology.db", token=None, vault=None, semantic_search=False))


@pytest.fixture()
def svc(tmp_path: Path) -> OntologyService:
    return _service(tmp_path / "a")


def _company(svc: OntologyService) -> None:
    svc.knowledge.define_entity(
        "Company",
        columns=[
            {"name": "name", "type": "text", "required": True},
            {"name": "ceo", "type": "text"},
            {"name": "headcount", "type": "integer"},
        ],
        keys=["name"],
    )


def _acme(svc: OntologyService) -> tuple[int, int]:
    """Acme with CEO Alice, superseded by a version with CEO Bob valid from 2025-01-01."""
    _company(svc)
    old = svc.knowledge.add_records("Company", [{"name": "Acme", "ceo": "Alice", "headcount": 1000}])["inserted"][0]
    new = svc.knowledge.edit_records("Company", "supersede", [old], values={"ceo": "Bob", "valid_from": "2025-01-01"})["created_ids"][0]
    return old, new


def _rows(svc: OntologyService, table: str = "company") -> list[dict]:
    con = sqlite3.connect(svc.knowledge.path)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f"SELECT * FROM {table} ORDER BY id")]
    finally:
        con.close()


def _ingest(svc: OntologyService, payload: dict) -> dict:
    return trilogy.ingest_ontology_anything(svc, trilogy.parse_payload(json.dumps(payload), "ontology_anything"))


def test_reload_with_current_values_is_unchanged(svc):
    old, new = _acme(svc)
    res = svc.knowledge.add_records("Company", [{"name": "Acme", "ceo": "Bob", "headcount": 1000}, {"name": "Acme"}])
    assert res["unchanged"] == [new, new] and not res["inserted"] and not res["updated"]
    assert "stale" not in res
    out = _ingest(svc, {"records": {"Company": [{"name": "Acme", "ceo": "Bob"}]}})
    assert out["records"]["Company"] == {"inserted": 0, "updated": 0, "unchanged": 1, "stale": 0}
    assert out["stale_facts"] == []
    assert [(r["id"], r["ceo"], r["_status"]) for r in _rows(svc)] == [(old, "Alice", "superseded"), (new, "Bob", "unverified")]


def test_old_value_is_reported_not_revived(svc):
    old, new = _acme(svc)
    before = _rows(svc)
    out = _ingest(svc, {"source": {"title": "Acme 2023 annual report"}, "records": {"Company": [{"name": "Acme", "ceo": "Alice"}]}})
    assert out["records"]["Company"] == {"inserted": 0, "updated": 0, "unchanged": 0, "stale": 1}
    assert out["stale_facts"] == [{
        "entity": "Company", "id": new, "field": "ceo", "incoming": "Alice", "current": "Bob",
        "retired_id": old, "retired_status": "superseded", "retracted_reason": None,
    }]
    after = _rows(svc)
    assert after == before, "a stale record must not touch the current row, its source or its status"


def test_old_value_beside_a_new_one_applies_only_the_new_one(svc):
    _, new = _acme(svc)
    res = svc.knowledge.add_records("Company", [{"name": "Acme", "ceo": "Alice", "headcount": 1100}])
    assert res["updated"] == [new]
    assert [s["field"] for s in res["stale"]] == ["ceo"]
    row = _rows(svc)[-1]
    assert (row["ceo"], row["headcount"]) == ("Bob", 1100)


def test_previous_value_in_history_is_stale_until_a_later_valid_from(svc):
    _company(svc)
    rid = svc.knowledge.add_records("Company", [{"name": "Beta", "headcount": 1000}])["inserted"][0]
    svc.knowledge.add_records("Company", [{"name": "Beta", "headcount": 1200}])
    blocked = svc.knowledge.add_records("Company", [{"name": "Beta", "headcount": 1000}])
    assert blocked["stale"][0] | {} == {
        "entity": "Company", "id": rid, "field": "headcount", "incoming": 1000, "current": 1200,
        "retired_id": None, "retired_status": None, "retracted_reason": None,
    }
    assert _rows(svc)[0]["headcount"] == 1200
    # A legitimate return to an older figure (1000 -> 1200 -> 1000) names when it became true.
    back = svc.knowledge.add_records("Company", [{"name": "Beta", "headcount": 1000, "_valid_from": "2099-01-01"}])
    assert back["updated"] == [rid] and "stale" not in back
    assert _rows(svc)[0]["headcount"] == 1000


def test_later_valid_from_or_explicit_status_applies(svc):
    old, new = _acme(svc)
    early = svc.knowledge.add_records("Company", [{"name": "Acme", "ceo": "Alice", "_valid_from": "2024-06-01"}])
    assert early["stale"] and _rows(svc)[-1]["ceo"] == "Bob"
    later = svc.knowledge.add_records("Company", [{"name": "Acme", "ceo": "Alice", "_valid_from": "2026-06-01"}])
    assert later["updated"] == [new] and "stale" not in later
    assert _rows(svc)[-1]["ceo"] == "Alice"
    svc.knowledge.edit_records("Company", "update", [new], values={"ceo": "Bob"})
    stated = svc.knowledge.add_records("Company", [{"name": "Acme", "ceo": "Alice", "_status": "authorized"}])
    assert stated["updated"] == [new] and "stale" not in stated
    row = _rows(svc)[-1]
    assert (row["ceo"], row["_status"]) == ("Alice", "authorized")
    assert _rows(svc)[0]["_status"] == "superseded", "the old version keeps its status"


def test_retracted_entity_stays_retracted(svc):
    _company(svc)
    rid = svc.knowledge.add_records("Company", [{"name": "Gamma", "ceo": "Carol"}])["inserted"][0]
    svc.knowledge.edit_records("Company", "retract", [rid], values={"reason": "the filing named the wrong company"})
    before = _rows(svc)
    out = _ingest(svc, {"records": {"Company": [{"name": "Gamma", "ceo": "Carol"}]}})
    assert out["records"]["Company"]["stale"] == 1
    assert out["stale_facts"] == [{
        "entity": "Company", "id": None, "field": "ceo", "incoming": "Carol", "current": None,
        "retired_id": rid, "retired_status": "retracted", "retracted_reason": "the filing named the wrong company",
    }]
    assert _rows(svc) == before
    # A record that states its status is a deliberate new fact: a new current row, the retracted one kept.
    res = svc.knowledge.add_records("Company", [{"name": "Gamma", "ceo": "Dan", "_status": "unverified"}])
    assert len(res["inserted"]) == 1
    assert [(r["ceo"], r["_status"]) for r in _rows(svc)] == [("Carol", "retracted"), ("Dan", "unverified")]


def test_reference_to_superseded_entity_links_the_current_row(svc):
    _, new = _acme(svc)
    svc.knowledge.define_entity(
        "Person",
        columns=[{"name": "name", "type": "text", "required": True}, {"name": "employer", "type": "ref", "ref": "Company"}],
        keys=["name"],
    )
    res = svc.knowledge.add_records("Person", [{"name": "Dana", "employer": "Acme"}, {"name": "Eve", "employer": {"name": "Acme"}}])
    assert len(res["inserted"]) == 2 and not res["created_references"]
    assert {r["employer_id"] for r in _rows(svc, "person")} == {new}


def test_two_current_rows_with_the_same_keys_still_fail(svc):
    old, _ = _acme(svc)
    con = sqlite3.connect(svc.knowledge.path)
    con.execute("UPDATE company SET _status = 'unverified' WHERE id = ?", (old,))
    con.commit()
    con.close()
    before = _rows(svc)
    with pytest.raises(KnowledgeError, match="match several current Company records"):
        svc.knowledge.add_records("Company", [{"name": "Zeta"}, {"name": "Acme", "ceo": "Carl"}])
    assert _rows(svc) == before


def test_superseded_chain_leads_to_the_current_row(svc):
    old, new = _acme(svc)
    newest = svc.knowledge.edit_records("Company", "supersede", [new], values={"ceo": "Cleo", "name": "Acme Holdings"})["created_ids"][0]
    # Only retired rows are still called "Acme": the chain leads to the renamed current row, and the
    # old name stays a retired value instead of renaming it back.
    res = svc.knowledge.add_records("Company", [{"name": "Acme", "headcount": 1000}])
    assert not res["inserted"] and not res["updated"]
    assert [(s["id"], s["field"], s["current"], s["retired_id"]) for s in res["stale"]] == [(newest, "name", "Acme Holdings", new)]
    assert _rows(svc)[-1]["name"] == "Acme Holdings"


def test_known_entities_list_current_rows_and_retired_apart(svc):
    old, _ = _acme(svc)
    rid = svc.knowledge.add_records("Company", [{"name": "Gamma"}])["inserted"][0]
    svc.knowledge.edit_records("Company", "retract", [rid], values={"reason": "duplicate", "valid_until": "2026-01-31"})
    out = svc.export_ontology("knowledge", "json", known_entities=True)
    doc = json.loads(out["document"])
    assert doc["known_entities"] == [{"type": "Company", "name": "Acme", "aliases": [], "keys": {"name": "Acme"}}]
    assert all(set(item) == {"type", "name", "aliases", "keys"} for item in doc["known_entities"])
    valid_until = _rows(svc)[old - 1]["_valid_until"]
    assert doc["retired_entities"] == [
        {"type": "Company", "name": "Acme", "keys": {"name": "Acme"}, "status": "superseded",
         "superseded_by": {"name": "Acme", "keys": {"name": "Acme"}}, "retracted_reason": None, "valid_until": valid_until},
        {"type": "Company", "name": "Gamma", "keys": {"name": "Gamma"}, "status": "retracted",
         "superseded_by": None, "retracted_reason": "duplicate", "valid_until": "2026-01-31"},
    ]
    assert (out["known_entities"], out["retired_entities"]) == (1, 2)
    assert "known_entities_truncated" not in doc


def _populate(svc: OntologyService) -> None:
    _acme(svc)
    k = svc.knowledge
    gamma = k.add_records("Company", [{"name": "Gamma", "ceo": "Carol"}])["inserted"][0]
    k.edit_records("Company", "retract", [gamma], values={"reason": "wrong filing"})
    delta = k.add_records("Company", [{"name": "Delta", "headcount": 10}])["inserted"][0]
    k.add_records("Company", [{"name": "Delta", "headcount": 12}])
    k.edit_records("Company", "authorize", [delta], values={"authorized_by": "auditor"})
    k.define_entity(
        "Person",
        columns=[{"name": "name", "type": "text", "required": True}, {"name": "employer", "type": "ref", "ref": "Company"}],
        keys=["name"],
    )
    k.add_records("Person", [{"name": "Dana", "employer": "Acme"}])


def _fresh_store(svc_a: OntologyService, tmp_path: Path) -> OntologyService:
    svc_b = _service(tmp_path / "b")
    plain = svc_a.export_ontology("knowledge", "json")["document"]
    svc_b.knowledge.ds()
    svc_b.import_ontology(plain, "knowledge")
    # Ids differ from the first store, so a portable _superseded_by cannot lean on them.
    svc_b.knowledge.add_records("Company", [{"name": "Padding"}])
    return svc_b


def test_records_export_round_trips_status_and_history(svc, tmp_path):
    _populate(svc)
    out = svc.export_ontology("knowledge", "json", records=True)
    doc = json.loads(out["document"])
    rows = doc["records"]["Company"]
    assert out["records"] == 5 and len(rows) == 4
    alice = next(r for r in rows if r.get("ceo") == "Alice")
    assert alice["_status"] == "superseded" and alice["_superseded_by"] == {"keys": {"name": "Acme"}}
    assert "id" not in alice and alice["_value_history"][0]["action"] == "supersede"
    assert doc["records"]["Person"] == [{"name": "Dana", "employer_id": {"name": "Acme"}, "_status": "unverified"}]

    svc_b = _fresh_store(svc, tmp_path)
    first = _ingest(svc_b, {"records": doc["records"]})
    assert first["records"]["Company"]["inserted"] == 4 and first["stale_facts"] == []

    by = {(r["name"], r["ceo"]): r for r in _rows(svc_b)}
    a_alice, a_bob = by[("Acme", "Alice")], by[("Acme", "Bob")]
    assert a_alice["_status"] == "superseded" and a_alice["_superseded_by"] == a_bob["id"] != _rows(svc)[1]["id"]
    assert a_bob["_valid_from"] == "2025-01-01"
    gamma = by[("Gamma", "Carol")]
    assert (gamma["_status"], gamma["_retracted_reason"]) == ("retracted", "wrong filing")
    delta = by[("Delta", None)]
    assert (delta["_status"], delta["_authorized_by"], delta["headcount"]) == ("authorized", "auditor", 12)
    a_delta = next(r for r in _rows(svc) if r["name"] == "Delta")
    assert json.loads(delta["_value_history"]) == json.loads(a_delta["_value_history"])
    assert [r["employer_id"] for r in _rows(svc_b, "person")] == [a_bob["id"]]

    second = _ingest(svc_b, {"records": doc["records"]})
    assert second["records"] == {
        "Company": {"inserted": 0, "updated": 0, "unchanged": 4, "stale": 0},
        "Person": {"inserted": 0, "updated": 0, "unchanged": 1, "stale": 0},
    }
    again = json.loads(svc_b.export_ontology("knowledge", "json", records=True)["document"])["records"]
    assert [r for r in again["Company"] if r["name"] != "Padding"] == rows


def test_records_export_withholds_pii_columns(svc):
    _populate(svc)
    svc.scan_datasource("knowledge", pii_columns=["company.ceo"])
    doc = json.loads(svc.export_ontology("knowledge", "json", records=True)["document"])
    rows = doc["records"]["Company"]
    assert all("ceo" not in r for r in rows)
    history = [e for r in rows for e in r.get("_value_history", [])]
    assert history and all("ceo" not in (e.get("previous_values") or {}) for e in history)


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ({"_value_history": [{"action": "update"}]}, "_value_history must be a list of objects, each with 'at' and 'action'"),
        ({"_value_history": "not json"}, "_value_history must be a list"),
        ({"_superseded_by": {"keys": {"name": "Nowhere"}}}, "matches no Company record"),
        ({"_superseded_by": 999}, "no Company record has that id"),
        ({"_superseded_by": True}, "_superseded_by must name the newer Company record"),
    ],
)
def test_bad_status_payload_saves_nothing(svc, bad, message):
    _company(svc)
    payload = {"records": {"Company": [{"name": "Kappa", "ceo": "Kim"}, {"name": "Lambda", "_status": "superseded", **bad}]}}
    with pytest.raises(Exception, match=message):
        _ingest(svc, payload)
    assert _rows(svc) == []


async def test_mcp_export_records_option(svc):
    _acme(svc)
    async with Client(build_server(svc.settings, svc)) as client:
        res = await client.call_tool("export_ontology", {"format": "json", "datasource": "knowledge", "records": True, "known_entities": True})
    out = json.loads(res.content[0].text)
    doc = json.loads(out["document"])
    assert (out["records"], out["known_entities"], out["retired_entities"]) == (2, 1, 1)
    assert [r["ceo"] for r in doc["records"]["Company"]] == ["Alice", "Bob"]


def test_cli_export_records_feeds_trilogy_ingest(tmp_path, monkeypatch, capsys):
    from auto_ontology_mcp.__main__ import main

    for var in ("AUTO_ONTOLOGY_VAULT", "AUTO_ONTOLOGY_MCP_TOKEN", "AUTO_ONTOLOGY_ACCESS_POLICY", "AUTO_ONTOLOGY_USER"):
        monkeypatch.delenv(var, raising=False)
    home = tmp_path / "cli"
    monkeypatch.setenv("AUTO_ONTOLOGY_HOME", str(home))
    monkeypatch.setenv("AUTO_ONTOLOGY_STORE", str(home / "ontology.db"))
    _acme(_service(home))
    out = tmp_path / "store.json"
    main(["export", "knowledge", "--format", "json", "--records", "-o", str(out)])
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert [r["_status"] for r in doc["records"]["Company"]] == ["superseded", "unverified"]
    capsys.readouterr()
    main(["trilogy", "ingest", str(out)])
    res = json.loads(capsys.readouterr().out)
    assert res["records"]["Company"] == {"inserted": 0, "updated": 0, "unchanged": 2, "stale": 0}
