"""Trilogy ingest, Lean mappings, change impact, rule audit and source authority through an MCP client and the CLI (AOM-210)."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from test_grounded_and_impact import build_sales_service
from test_trilogy_integration import MOL_PAYLOAD, OA_PAYLOAD

from auto_ontology_mcp.__main__ import main
from auto_ontology_mcp.server import build_server
from auto_ontology_mcp.service import OntologyService

NEW_TOOLS = {
    "ingest_ontology_anything", "apply_lean_mappings", "analyze_impact", "list_change_events",
    "register_report", "revalidate_impacted", "audit_rules", "verify_source_authority",
}


def _revised(payload: dict) -> dict:
    rev = copy.deepcopy(payload)
    rev["source"]["original_text"] = "# Staff\nAda moved to Sales."
    rev["passages"] = [{"heading": "Staff", "locator": "p.1", "text": "Ada now leads Sales.", "terms": ["Person"]}]
    return rev


async def test_trilogy_impact_and_audit_through_mcp(settings, tmp_path: Path):
    svc = build_sales_service(settings, tmp_path)
    async with Client(build_server(settings, svc)) as client:
        tools = {t.name: t for t in await client.list_tools()}
        assert NEW_TOOLS <= set(tools)
        assert tools["analyze_impact"].annotations.read_only_hint is True
        assert tools["ingest_ontology_anything"].annotations.destructive_hint is True

        # Ontology Anything -> Auto Ontology MCP, then the same document again is deduplicated.
        first = (await client.call_tool("ingest_ontology_anything", {"payload": json.dumps(OA_PAYLOAD)})).data
        assert set(first["entities_defined"]) == {"Person", "Employee"}
        assert first["held_facts_count"] == 1
        again = (await client.call_tool("ingest_ontology_anything", {"payload": json.dumps(OA_PAYLOAD)})).data
        assert again["deduplicated"] is True and again["document_status"] == "unchanged"

        # A revised document: impact picks only the orders golden query and report, and only those re-run.
        rev = (await client.call_tool("ingest_ontology_anything", {"payload": json.dumps(_revised(OA_PAYLOAD))})).data
        assert rev["document_status"] == "updated" and rev["source_id"] == first["source_id"]
        change = {"source_id": rev["source_id"], "tables": ["orders"]}
        imp = (await client.call_tool("analyze_impact", change)).data
        assert [g["name"] for g in imp["golden_queries"]] == ["orders_total"]
        assert [r["name"] for r in imp["reports"]] == ["Monthly Orders Report"]
        assert any(f["kind"] == "passage" for f in imp["facts"])
        reval = (await client.call_tool("revalidate_impacted", change)).data
        assert reval["all_passed"] is True
        assert [g["name"] for g in reval["golden_queries"]] == ["orders_total"]
        assert [r["name"] for r in reval["reports"]] == ["Monthly Orders Report"]
        assert reval["skipped_unrelated"] == {"golden_queries": 1, "reports": 1}
        events = (await client.call_tool("list_change_events", {"kind": "document_revision"})).data["events"]
        assert events and all(e["kind"] == "document_revision" for e in events)

        reg = (await client.call_tool(
            "register_report", {"name": "Region Count", "sql": "SELECT COUNT(*) FROM regions", "datasource": "sales"}
        )).data
        assert reg["name"] == "Region Count"
        with pytest.raises(ToolError, match="Name what changed"):
            await client.call_tool("analyze_impact", {})

        # Meta Ontology Lean: mapping and live-data verification come back apart.
        lean = (await client.call_tool("apply_lean_mappings", {"mappings": json.dumps(MOL_PAYLOAD)})).data
        assert lean["mapping_verification"]["layer"] == "lean_mapping_verified"
        assert len(lean["mapping_verification"]["joins_applied"]) == 1
        assert lean["data_verification"]["layer"] == "runtime_data_check"
        assert lean["data_verification"]["checked_joins"][0]["data_verified"] is True

        audit = (await client.call_tool("audit_rules", {"entity": "Person"})).data
        assert [(v["column"], v["value"]) for v in audit["violating_rows"]] == [("tier", "bronze")]

        verified = (await client.call_tool(
            "verify_source_authority", {"source_id": first["source_id"], "authority": "secondary", "verified_by": "reviewer"}
        )).data
        assert verified["verified_authority"] == "secondary" and verified["authority_mismatch"] is True


@pytest.mark.parametrize(
    ("tool", "args", "match"),
    [
        ("ingest_ontology_anything", {"payload": "{not json"}, "not valid JSON"),
        ("ingest_ontology_anything", {"payload": ""}, "is empty"),
        ("ingest_ontology_anything", {"payload": "{}"}, "nothing to apply"),
        ("ingest_ontology_anything", {"payload": "[1]"}, "must be a JSON object"),
        ("ingest_ontology_anything", {"payload": json.dumps({"entities": [{"columns": []}]})}, r"entities\[0\] is missing name"),
        ("ingest_ontology_anything", {"payload": json.dumps({"entities": [{"name": "Person", "columns": "not-a-list"}]})}, r"entities\[0\]\.columns must be a list"),
        ("ingest_ontology_anything", {"payload": json.dumps({"glossary": "not-a-list"})}, "glossary must be a list"),
        ("ingest_ontology_anything", {"payload": json.dumps({"source": {"title": "Partial"}, "held": 123})}, "held must be a list"),
        ("ingest_ontology_anything", {"payload": json.dumps({"passages": [{"text": "x"}]})}, "passages need a source"),
        ("apply_lean_mappings", {"mappings": json.dumps({"relationships": [{"source": "a.b"}]})}, r"relationships\[0\] is missing target"),
        ("apply_lean_mappings", {"mappings": "null"}, "must be a JSON object"),
        ("analyze_impact", {"tables": ["   ", ""]}, "Name what changed"),
        ("revalidate_impacted", {"tables": ["   ", ""], "columns": [" "], "terms": [""]}, "Name what changed"),
        ("verify_source_authority", {"source_id": 9999, "authority": "official", "verified_by": "r"}, "knowledge store is empty|No source"),
    ],
)
async def test_bad_input_is_refused_with_a_fix(settings, tool, args, match):
    async with Client(build_server(settings)) as client:
        with pytest.raises(ToolError, match=match):
            await client.call_tool(tool, args)


async def test_invalid_held_does_not_partially_write_source(settings):
    svc = OntologyService(settings)
    async with Client(build_server(settings, svc)) as client:
        with pytest.raises(ToolError, match="held must be a list"):
            await client.call_tool(
                "ingest_ontology_anything",
                {"payload": json.dumps({"source": {"title": "Partial"}, "held": 123})},
            )
    assert svc.knowledge.ds(create=False) is None or not svc.knowledge.path.exists()


async def test_unknown_source_id_after_ingest(settings):
    svc = OntologyService(settings)
    async with Client(build_server(settings, svc)) as client:
        await client.call_tool("ingest_ontology_anything", {"payload": json.dumps(OA_PAYLOAD)})
        with pytest.raises(ToolError, match="No source with id 9999"):
            await client.call_tool("verify_source_authority", {"source_id": 9999, "authority": "official", "verified_by": "r"})


async def test_roles_and_answer_toolset(settings, tmp_path: Path):
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"default_deny": True, "users": {
        "vic": {"role": "viewer"}, "mo": {"role": "modeler"}, "ad": {"role": "admin"},
    }}), encoding="utf-8")

    viewer = replace(settings, access_policy_path=policy, user="vic")
    async with Client(build_server(viewer, OntologyService(viewer))) as client:
        for tool, args in [
            ("ingest_ontology_anything", {"payload": json.dumps(OA_PAYLOAD)}),
            ("apply_lean_mappings", {"mappings": json.dumps(MOL_PAYLOAD)}),
            ("revalidate_impacted", {"tables": ["orders"]}),
            ("register_report", {"name": "r", "sql": "SELECT 1"}),
            ("verify_source_authority", {"source_id": 1, "authority": "official", "verified_by": "vic"}),
        ]:
            with pytest.raises(ToolError, match=f"not permitted to use tool '{tool}'"):
                await client.call_tool(tool, args)
        assert (await client.call_tool("audit_rules", {})).data["violating_rows"] == []

    modeler = replace(settings, access_policy_path=policy, user="mo")
    async with Client(build_server(modeler, OntologyService(modeler))) as client:
        await client.call_tool("ingest_ontology_anything", {"payload": json.dumps(OA_PAYLOAD)})
        with pytest.raises(ToolError, match="not permitted to use tool 'verify_source_authority'"):
            await client.call_tool("verify_source_authority", {"source_id": 1, "authority": "official", "verified_by": "mo"})

    admin = replace(settings, access_policy_path=policy, user="ad")
    async with Client(build_server(admin, OntologyService(admin))) as client:
        ok = (await client.call_tool("verify_source_authority", {"source_id": 1, "authority": "official", "verified_by": "ad"})).data
        assert ok["verified_by"] == "ad"

    async with Client(build_server(replace(settings, toolsets=frozenset({"answer"})))) as client:
        assert not NEW_TOOLS & {t.name for t in await client.list_tools()}


def test_cli_trilogy_impact_audit_and_authority(settings, tmp_path: Path, monkeypatch, capsys):
    for var in ("AUTO_ONTOLOGY_VAULT", "AUTO_ONTOLOGY_MCP_TOKEN", "AUTO_ONTOLOGY_ACCESS_POLICY", "AUTO_ONTOLOGY_USER"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AUTO_ONTOLOGY_HOME", str(settings.home))
    monkeypatch.setenv("AUTO_ONTOLOGY_STORE", str(settings.store_path))
    build_sales_service(settings, tmp_path)

    def run(*argv: str) -> dict:
        capsys.readouterr()
        main(list(argv))
        return json.loads(capsys.readouterr().out)

    oa = tmp_path / "oa.json"
    oa.write_text(json.dumps(OA_PAYLOAD), encoding="utf-8")
    lean = tmp_path / "lean.json"
    lean.write_text(json.dumps(MOL_PAYLOAD), encoding="utf-8")

    ing = run("trilogy", "ingest", str(oa))
    assert set(ing["entities_defined"]) == {"Person", "Employee"}
    assert run("trilogy", "ingest", str(oa))["deduplicated"] is True
    assert run("trilogy", "apply-lean", str(lean))["data_verification"]["checked_joins"][0]["data_verified"] is True

    imp = run("impact", "--table", "orders")
    assert [g["name"] for g in imp["golden_queries"]] == ["orders_total"]
    reval = run("impact", "--table", "orders", "--revalidate")
    assert reval["all_passed"] is True and reval["skipped_unrelated"]["reports"] == 1

    assert run("audit-rules", "--entity", "Person")["violating_rows"][0]["value"] == "bronze"
    ver = run("verify-authority", str(ing["source_id"]), "official", "--by", "cli-reviewer")
    assert ver["verified_by"] == "cli-reviewer"

    bad = tmp_path / "bad.json"
    bad.write_text("{oops", encoding="utf-8")
    with pytest.raises(SystemExit, match="not valid JSON"):
        main(["trilogy", "ingest", str(bad)])
    with pytest.raises(SystemExit, match="Name what changed"):
        main(["impact"])


async def test_real_ontology_anything_output_ingests(settings):
    payload = (Path(__file__).parent / "data" / "trilogy" / "names_a.auto_ontology_mcp.json").read_text(encoding="utf-8")
    async with Client(build_server(settings)) as client:
        out = (await client.call_tool("ingest_ontology_anything", {"payload": payload})).data
        assert out["source_id"] and out["concepts_saved"]
        assert out["records"] and all(r["inserted"] for r in out["records"].values())
        # This export has no passages, so it is not hashed as a document; its records upsert instead of duplicating.
        again = (await client.call_tool("ingest_ontology_anything", {"payload": payload})).data
        assert again["source_id"] == out["source_id"]
        assert all(r["inserted"] == 0 for r in again["records"].values())
