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
