import json
from dataclasses import replace

import pytest
from fastmcp import Client

from auto_ontology_mcp.config import Settings
from auto_ontology_mcp.server import build_server
from auto_ontology_mcp.service import OntologyService


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("overlap", [True, False])
async def test_recorded_versions(tmp_path, reverse, overlap):
    settings = replace(Settings.from_env(), home=tmp_path, store_path=tmp_path / "store.db", token=None, vault=None)
    svc = OntologyService(settings)
    async with Client(build_server(settings, svc)) as client:
        async def call(tool, **kwargs):
            return json.loads((await client.call_tool(tool, kwargs)).content[0].text)

        await call("define_entity", name="Contract", columns=[{"name": "name", "type": "text"}, {"name": "amount", "type": "integer"}], keys=["name"])
        rows = [dict(name="C7", amount=100, _recorded_at="2026-01-05T00:00:00Z",
                     _superseded_at=f"2026-02-{11 if overlap else 10}T09:00:00+09:00"),
                dict(name="C7", amount=120, _recorded_at="2026-02-10T00:00:00Z")]
        for row in (rows[::-1] if reverse else rows) * 2:
            n = row["amount"]
            await call("add_records", entity="Contract", records=[dict(row, _valid_from="2026-01-01", _locator=f"row {n}", _evidence=f"C7 {n}")], source={"title": f"source {n}"})
        for day, status, amounts in [("01-04", "no_evidence", []), ("01-31", "confirmed", [100]),
                                     ("02-10", "conflict" if overlap else "confirmed", [100, 120] if overlap else [120])]:
            result = await call("read_fact", entity="Contract", keys={"name": "C7"}, field="amount", valid_at="2026-01-15", known_at=f"2026-{day}T00:00:00Z")
            assert result["status"] == status
            assert sorted((f["value"], f["source"], f["locator"], f["evidence"]) for f in result["facts"]) == [(n, f"source {n}", f"row {n}", f"C7 {n}") for n in amounts]

        await call("add_records", entity="Contract", records=[{"name": "C7", "amount": 140, "_evidence": "undated"}])
        result = await call("read_fact", entity="Contract", keys={"name": "C7"}, field="amount", valid_at="2026-01-15", known_at="2026-01-31T00:00:00Z")
        assert result["status"] == "unknown" and result["unknown_history"]
        assert [f["evidence"] for f in result["facts"]] == ["C7 100"]


async def test_ontology_anything_record_time_ingest(settings):
    # Ontology Anything's contract 1.6 retains the CSV columns alongside row metadata.
    start = "2026-01-05T00:00:00Z"
    correction = "2026-02-10T00:00:00Z"
    first_quote = f"C7,100,2026-01-01,{start},{correction}"
    second_quote = f"C7,120,2026-01-01,{correction},"
    rows = [
        dict(name="C7", amount=100, recorded_at=start, _recorded_at=start,
             superseded_at=correction, _superseded_at=correction,
             _locator="row 2", _evidence=first_quote),
        dict(name="C7", amount=120, recorded_at=correction, _recorded_at=correction,
             _locator="row 3", _evidence=second_quote),
    ]
    columns = {"name": "text", "amount": "integer", "valid_from": "date",
               "recorded_at": "datetime", "superseded_at": "datetime"}
    payload = {
        "meta": {"contract": "auto-ontology-mcp", "contract_version": "1.6"},
        "source": {"title": "contracts.csv"},
        "entities": [{"name": "Contract", "keys": ["name"],
                      "columns": [{"name": k, "type": v} for k, v in columns.items()]}],
        "records": [{"entity": "Contract", "records": [
            dict(row, valid_from="2026-01-01", _valid_from="2026-01-01") for row in rows
        ]}],
    }
    async with Client(build_server(settings, OntologyService(settings))) as client:
        for _ in range(2):
            await client.call_tool("ingest_ontology_anything", {"payload": json.dumps(payload)})
        for stamp, expected in [
            ("2026-01-31T00:00:00Z", (100, "contracts.csv", "row 2", first_quote)),
            (correction, (120, "contracts.csv", "row 3", second_quote)),
        ]:
            response = await client.call_tool("read_fact", {
                "entity": "Contract", "keys": {"name": "C7"}, "field": "amount",
                "valid_at": "2026-01-15", "known_at": stamp,
            })
            result = json.loads(response.content[0].text)
            assert result["status"] == "confirmed"
            assert [(f["value"], f["source"], f["locator"], f["evidence"])
                    for f in result["facts"]] == [expected]
