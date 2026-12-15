"""Criteria 6 & 7 tests: claimed vs verified source authority, approval/conflict history, rule classification/violations, tool presets, demo comparison."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from fastmcp import Client

from auto_ontology_mcp.demo import build_demo_database, run_demo_comparison
from auto_ontology_mcp.server import build_server
from auto_ontology_mcp.service import OntologyService


def test_claimed_vs_verified_authority_and_conflict_history(settings):
    svc = OntologyService(settings)
    svc.knowledge.define_entity(
        "Policy",
        [{"name": "code", "type": "text"}, {"name": "discount_cap", "type": "integer"}],
        table="policies",
        keys=["code"],
    )
    # Source 1: Finance handbook (initially claims 'primary', then admin verifies as 'official').
    r1 = svc.knowledge.add_records(
        "Policy",
        [{"code": "PROMO-2024", "discount_cap": 15}],
        source={"title": "Finance Handbook", "authority": "primary"},
    )
    s1 = r1["source_id"]
    ver1 = svc.knowledge.verify_source_authority(s1, "official", verified_by="admin@corp")
    assert ver1["claimed_authority"] == "primary"
    assert ver1["verified_authority"] == "official"
    assert ver1["authority_mismatch"] is False

    # Source 2: Low-trust chat rumor claiming 'official' (spoofed claim!), admin verifies as 'rumor'.
    r2 = svc.knowledge.add_records(
        "Policy",
        [{"code": "PROMO-2024", "discount_cap": 50}],
        source={"title": "Unverified Chat Rumor", "authority": "official"},
        on_conflict="flag",
    )
    s2 = r2["source_id"]
    ver2 = svc.knowledge.verify_source_authority(s2, "rumor", verified_by="admin@corp", note="chat screenshot only")
    assert ver2["claimed_authority"] == "official"
    assert ver2["verified_authority"] == "rumor"
    assert ver2["authority_mismatch"] is True

    # Conflict resolution ranks verified 'official' above spoofed 'official' (verified 'rumor').
    cid = r2["conflict_ids"][0]
    resolved = svc.knowledge.resolve_conflict(
        conflict_id=cid,
        decision="policy",
        use_authority=True,
        require_verified_authority=True,
        resolved_by="admin@corp",
        authorize=True,
    )
    assert len(resolved["resolved"]) == 1
    assert resolved["resolved"][0]["resolution"] == "keep_existing"
    rows = svc.run_sql("SELECT code, discount_cap, _status FROM policies", datasource="knowledge", authorized=True)["rows"]
    assert rows == [["PROMO-2024", 15, "authorized"]]

    # Approval & conflict history tracks both source verification and conflict resolution.
    hist = svc.knowledge.approval_and_conflict_history(entity="Policy")
    assert len(hist["conflicts"]) == 1
    assert hist["conflicts"][0]["status"] == "resolved"
    assert hist["conflicts"][0]["incoming"]["authority_mismatch"] is True
    assert any(ev["entity_type"] == "source_authority" for ev in hist["audit_events"])


def test_rule_classification_enforced_stored_only_and_violating_rows(settings):
    svc = OntologyService(settings)
    svc.knowledge.define_entity(
        "Campaign",
        [
            {"name": "code", "type": "text", "required": True, "constraints": {"pattern": "^CMP-[0-9]{4}$"}},
            {"name": "channel", "type": "text", "enum": ["web", "store"], "unit": "channel_code"},
        ],
        table="campaigns",
        keys=["code"],
        ontology={"subclass_of": "MarketingEvent", "iri": "https://example.com/Campaign"},
    )
    svc.knowledge.add_records(
        "Campaign",
        [
            {"code": "CMP-2024", "channel": "web"},
            {"code": "BADCODE", "channel": "fax"},
        ],
        source={"title": "import_batch"},
    )

    audit = svc.knowledge.audit_rules("Campaign")
    enforced_kinds = {(r["column"], r["rule"]) for r in audit["enforced_rules"]}
    stored_kinds = {r["rule"] for r in audit["stored_only_rules"]}
    assert ("code", "required") in enforced_kinds
    assert ("code", "pattern") in enforced_kinds
    assert ("channel", "enum") in enforced_kinds
    assert {"subclass_of", "iri", "unit"} <= stored_kinds

    viol_rules = {(v["column"], v["rule"], v["value"]) for v in audit["violating_rows"]}
    assert ("code", "pattern", "BADCODE") in viol_rules
    assert ("channel", "enum", "fax") in viol_rules

    # Export and re-import reports enforced_rules, stored_only_rules, and violating_rows.
    doc = svc.export_ontology("knowledge", "json")["document"]
    imp = svc.import_ontology(doc, "knowledge")
    assert imp["enforced_rules"]
    assert imp["stored_only_rules"]
    assert len(imp["violating_rows"]) == 2


async def test_tool_presets_readonly_excludes_write_tools(settings):
    ro_settings = replace(settings, tool_preset="readonly")
    async with Client(build_server(ro_settings, OntologyService(ro_settings))) as client:
        ro_names = {t.name for t in await client.list_tools()}
    assert "run_sql" in ro_names
    assert "validate_sql" in ro_names
    assert "save_example_query" not in ro_names
    assert "add_records" not in ro_names
    assert "stage_changes" not in ro_names

    analyst_settings = replace(settings, tool_preset="analyst")
    async with Client(build_server(analyst_settings, OntologyService(analyst_settings))) as client:
        analyst_names = {t.name for t in await client.list_tools()}
    assert "save_example_query" in analyst_names
    assert "search_text" in analyst_names
    assert "stage_changes" not in analyst_names


def test_demo_error_correction_comparison_240_vs_3200(settings, tmp_path: Path):
    db_path = tmp_path / "demo_retail.sqlite"
    build_demo_database(db_path)
    svc = OntologyService(settings)
    svc.add_datasource("demo", f"sqlite:///{db_path}", scan=True)

    cmp = run_demo_comparison(svc, "demo")
    assert cmp["wrong_join"]["explore_count"] == 240
    assert cmp["wrong_join"]["verify_blocked"] is True
    assert cmp["wrong_join"]["report_blocked"] is True
    assert cmp["corrected_join"]["report_blocked"] is False
    assert cmp["corrected_join"]["report_count"] == 3200
    assert "240" in cmp["summary"] and "3,200" in cmp["summary"]


def test_audit_rules_keeps_unknown_unicode_property_as_stored_only(settings):
    svc = OntologyService(settings)
    svc.knowledge.define_entity(
        "Code",
        columns=[{"name": "code", "type": "text", "constraints": {"pattern": "^[a\\p{X}]+$"}}],
    )
    svc.knowledge.add_records("Code", [{"code": "b"}], source={"title": "codes", "kind": "note"})

    audit = svc.knowledge.audit_rules("Code")
    assert audit["enforced_rules"] == []
    assert audit["violating_rows"] == []
    assert any(
        r["column"] == "code" and r["rule"] == "pattern" and r.get("reason") == "pattern_not_supported"
        for r in audit["stored_only_rules"]
    )
