"""Tests for cross-source conflict storage, temporal supersession lineage, and fact-level approval."""

from __future__ import annotations

import json
import sqlite3

from fastmcp import Client

from auto_ontology_mcp.server import build_server


def _seed_company_entity(svc):
    svc.knowledge.define_entity(
        "Company",
        columns=[
            {"name": "name", "type": "text", "required": True},
            {"name": "ceo", "type": "text"},
            {"name": "headcount", "type": "integer"},
        ],
        keys=["name"],
    )


def test_conflict_sources_tags_and_authority(svc):
    _seed_company_entity(svc)
    res = svc.knowledge.add_records(
        "Company",
        [{"name": "Acme", "ceo": "Alice", "_locator": "p. 2", "_evidence": "CEO: Alice"}],
        source={
            "title": "Acme 2026 Annual Filing",
            "kind": "pdf",
            "tags": ["official", "filing", "Official"],
            "authority": "official",
        },
    )
    sid = res["source_id"]
    assert sid is not None

    # Raw SQLite column stores JSON array.
    con = sqlite3.connect(svc.knowledge.path)
    row = con.execute("SELECT tags, authority FROM sources WHERE id = ?", (sid,)).fetchone()
    con.close()
    assert json.loads(row[0]) == ["official", "filing"]
    assert row[1] == "official"

    # get_source returns decoded tags list and authority.
    src_view = svc.knowledge.get_source(sid)
    assert src_view["source"]["tags"] == ["official", "filing"]
    assert src_view["source"]["authority"] == "official"


def test_conflict_on_conflict_flag_preserves_both_sides(svc):
    _seed_company_entity(svc)
    svc.knowledge.add_records(
        "Company",
        [{"name": "Acme", "ceo": "Alice", "headcount": 120, "_locator": "p. 4", "_evidence": "Alice is CEO"}],
        source={"title": "Official Filing", "tags": ["official"], "authority": "official"},
    )

    # Flag mode preserves existing values, records both sides in conflicts, and marks record disputed.
    flagged = svc.knowledge.add_records(
        "Company",
        [{"name": "Acme", "ceo": "Bob", "headcount": 120, "_locator": "para 3", "_evidence": "Bob leads Acme"}],
        source={"title": "Rumor Blog", "tags": ["blog"], "authority": "low"},
        on_conflict="flag",
    )
    assert flagged["flagged"] == [1]
    assert len(flagged["conflict_ids"]) == 1
    assert flagged["updated"] == []

    # Existing record value is NOT overwritten, and status is disputed.
    rows = svc.run_sql("SELECT id, name, ceo, _status FROM company", datasource="knowledge")["rows"]
    assert rows == [[1, "Acme", "Alice", "disputed"]]

    # Conflict row captures both sides' values, sources, locators, and evidence.
    listed = svc.knowledge.list_conflicts(entity="Company", status="open")
    assert listed["open_count"] == 1
    c = listed["conflicts"][0]
    assert c["record_id"] == 1
    assert c["fields"] == ["ceo"]
    assert c["existing"]["values"] == {"ceo": "Alice"}
    assert c["incoming"]["values"] == {"ceo": "Bob"}
    assert c["existing"]["locator"] == "p. 4"
    assert c["incoming"]["locator"] == "para 3"
    assert c["existing"]["evidence"] == "Alice is CEO"
    assert c["incoming"]["evidence"] == "Bob leads Acme"
    assert c["existing"]["source_tags"] == ["official"]
    assert c["incoming"]["source_tags"] == ["blog"]

    # Existing skip/update/error modes remain compatible.
    skipped = svc.knowledge.add_records(
        "Company",
        [{"name": "Acme", "ceo": "Charlie"}],
        on_conflict="skip",
    )
    assert skipped["skipped"] == [1]


def test_conflict_resolve_by_source_tag_priority_and_authority(svc):
    _seed_company_entity(svc)
    svc.knowledge.add_records(
        "Company",
        [{"name": "Acme", "ceo": "BlogBob", "_locator": "l1", "_evidence": "blog says Bob"}],
        source={"title": "Tech Blog", "tags": ["blog"], "authority": "secondary"},
    )
    flagged = svc.knowledge.add_records(
        "Company",
        [{"name": "Acme", "ceo": "FilingAlice", "_locator": "p. 1", "_evidence": "filing says Alice"}],
        source={"title": "SEC Filing", "tags": ["official", "filing"], "authority": "official"},
        on_conflict="flag",
    )
    cid = flagged["conflict_ids"][0]

    # Resolve using tag_priority: official > blog -> accepts incoming.
    res = svc.knowledge.resolve_conflict(
        conflict_id=cid,
        decision="policy",
        tag_priority=["official", "blog"],
        authorize=True,
        resolved_by="policy:official-first",
    )
    assert res["resolved_count"] == 1
    assert res["resolved"][0]["resolution"] == "accept_incoming"
    assert res["resolved"][0]["record_status"] == "authorized"

    rows = svc.run_sql(
        "SELECT ceo, _status, _authorized_by, _value_history FROM company WHERE id = 1",
        datasource="knowledge",
    )["rows"]
    assert rows[0][0] == "FilingAlice"
    assert rows[0][1] == "authorized"
    assert rows[0][2] == "policy:official-first"
    history = json.loads(rows[0][3])
    assert any(h["action"] == "resolve_conflict" and h["previous_values"] == {"ceo": "BlogBob"} for h in history)

    # Tie between equal-priority sources stays open for manual review.
    svc.knowledge.add_records(
        "Company",
        [{"name": "Beta", "ceo": "X"}],
        source={"title": "Source A", "tags": ["press"], "authority": "secondary"},
    )
    tie_flag = svc.knowledge.add_records(
        "Company",
        [{"name": "Beta", "ceo": "Y"}],
        source={"title": "Source B", "tags": ["press"], "authority": "secondary"},
        on_conflict="flag",
    )
    tie_res = svc.knowledge.resolve_conflict(
        conflict_id=tie_flag["conflict_ids"][0],
        decision="policy",
        tag_priority=["press"],
    )
    assert tie_res["resolved_count"] == 0
    assert len(tie_res["unresolved_ties"]) == 1
    assert svc.knowledge.list_conflicts(entity="Company", status="open")["open_count"] == 1


def test_conflict_resolve_by_manual_review_and_authorize(svc):
    _seed_company_entity(svc)
    svc.knowledge.add_records(
        "Company",
        [{"name": "Acme", "ceo": "Alice", "headcount": 100}],
        source={"title": "S1"},
    )
    flagged = svc.knowledge.add_records(
        "Company",
        [{"name": "Acme", "ceo": "Bob", "headcount": 150}],
        source={"title": "S2"},
        on_conflict="flag",
    )
    cid = flagged["conflict_ids"][0]

    # Manual review with custom values + authorize=True.
    res = svc.knowledge.resolve_conflict(
        conflict_id=cid,
        decision="custom",
        custom_values={"ceo": "Alice", "headcount": 125},
        resolved_by="human:reviewer",
        authorize=True,
        note="Verified against HR export",
    )
    assert res["resolved_count"] == 1
    assert res["resolved"][0]["record_status"] == "authorized"

    rows = svc.run_sql(
        "SELECT ceo, headcount, _status, _authorized_by, _authorized_at FROM company WHERE id = 1",
        datasource="knowledge",
    )["rows"]
    assert rows[0][0] == "Alice"
    assert rows[0][1] == 125
    assert rows[0][2] == "authorized"
    assert rows[0][3] == "human:reviewer"
    assert rows[0][4] is not None


def test_temporal_validity_and_record_supersession_lineage(svc):
    _seed_company_entity(svc)
    ins = svc.knowledge.add_records(
        "Company",
        [{"name": "Acme", "ceo": "Alice", "_valid_from": "2024-01-01", "_status": "authorized", "_authorized_by": "admin"}],
        source={"title": "2024 Filing"},
    )
    old_id = ins["inserted"][0]

    # Supersede record with new CEO effective 2026-01-01.
    sup = svc.knowledge.edit_records(
        "Company",
        "supersede",
        [old_id],
        values={"ceo": "Bob", "_valid_from": "2026-01-01", "_status": "authorized", "_authorized_by": "admin"},
        source={"title": "2026 Filing"},
    )
    new_id = sup["created_ids"][0]
    assert sup["superseded"] == [old_id]

    # Read temporal validity and supersession chain via SQL.
    rows = svc.run_sql(
        "SELECT id, ceo, _status, _valid_from, _valid_until, _superseded_by, _value_history FROM company ORDER BY id",
        datasource="knowledge",
    )["rows"]
    assert len(rows) == 2
    old_row, new_row = rows[0], rows[1]
    assert old_row[0] == old_id
    assert old_row[1] == "Alice"
    assert old_row[2] == "superseded"
    assert old_row[3] == "2024-01-01"
    assert old_row[4] == "2026-01-01"
    assert old_row[5] == new_id
    old_hist = json.loads(old_row[6])
    assert old_hist[-1]["action"] == "supersede"
    assert old_hist[-1]["superseded_by"] == new_id

    assert new_row[0] == new_id
    assert new_row[1] == "Bob"
    assert new_row[2] == "authorized"
    assert new_row[3] == "2026-01-01"
    assert new_row[4] is None

    # Point-in-time query for 2025 returns Alice; for 2026-06-01 returns Bob.
    in_2025 = svc.run_sql(
        "SELECT ceo FROM company WHERE _valid_from <= '2025-06-01' AND (_valid_until IS NULL OR _valid_until > '2025-06-01')",
        datasource="knowledge",
    )["rows"]
    assert in_2025 == [["Alice"]]
    in_2026 = svc.run_sql(
        "SELECT ceo FROM company WHERE _valid_from <= '2026-06-01' AND (_valid_until IS NULL OR _valid_until > '2026-06-01')",
        datasource="knowledge",
    )["rows"]
    assert in_2026 == [["Bob"]]


def test_lineage_record_retraction_and_value_history(svc):
    _seed_company_entity(svc)
    ins = svc.knowledge.add_records(
        "Company",
        [{"name": "GhostCorp", "ceo": "Nobody", "headcount": 10}],
        source={"title": "Unverified Memo"},
    )
    rid = ins["inserted"][0]

    # Update records previous value in _value_history.
    svc.knowledge.edit_records("Company", "update", [rid], values={"headcount": 20})
    # Retract records reason and preserves full history.
    ret = svc.knowledge.edit_records(
        "Company",
        "retract",
        [rid],
        values={"retracted_reason": "Fabricated shell entry", "_valid_until": "2026-03-01"},
    )
    assert ret["retracted"] == [rid]

    row = svc.run_sql(
        "SELECT _status, _retracted_reason, _valid_until, _value_history FROM company WHERE id = 1",
        datasource="knowledge",
    )["rows"][0]
    assert row[0] == "retracted"
    assert row[1] == "Fabricated shell entry"
    assert row[2] == "2026-03-01"
    hist = json.loads(row[3])
    assert [h["action"] for h in hist] == ["update", "retract"]
    assert hist[0]["previous_values"] == {"headcount": 10}
    assert hist[1]["reason"] == "Fabricated shell entry"


def test_temporal_and_lineage_concept_relations(svc):
    svc.knowledge.save_concept(
        "Alice",
        description="Executive",
        relations=[
            {
                "relation": "leads",
                "target": "OldCorp",
                "valid_from": "2020-01-01",
                "status": "authorized",
                "authorized_by": "editor",
            }
        ],
        source={"title": "Bio 2020"},
    )
    svc.knowledge.save_concept(
        "Alice",
        relations=[
            {
                "relation": "leads",
                "target": "NewCorp",
                "valid_from": "2025-01-01",
                "status": "authorized",
                "authorized_by": "editor",
            }
        ],
        source={"title": "Bio 2025"},
    )
    term_view = svc.get_term("Alice", datasource="knowledge")
    new_rel = next(r for r in term_view["relations"] if r["term"] == "New Corp")

    # Supersede the Old Corp relation and preserve value history.
    svc.knowledge.save_concept(
        "Alice",
        relations=[
            {
                "relation": "leads",
                "target": "Old Corp",
                "valid_until": "2025-01-01",
                "superseded_by": new_rel["id"],
                "status": "superseded",
            }
        ],
    )
    # Also add and retract a wrong relation.
    svc.knowledge.save_concept(
        "Alice",
        relations=[{"relation": "founded", "target": "Rumor Corp", "status": "disputed"}],
    )
    svc.knowledge.save_concept(
        "Alice",
        relations=[{"relation": "founded", "target": "Rumor Corp", "status": "retracted", "retracted_reason": "Wrong person"}],
    )

    updated_view = svc.get_term("Alice", datasource="knowledge")
    old_rel = next(r for r in updated_view["relations"] if r["term"] == "Old Corp")
    assert old_rel["status"] == "superseded"
    assert old_rel["valid_from"] == "2020-01-01"
    assert old_rel["valid_until"] == "2025-01-01"
    assert old_rel["superseded_by"] == new_rel["id"]
    assert len(old_rel["value_history"]) == 1

    retracted_rel = next(r for r in updated_view["relations"] if r["term"] == "Rumor Corp")
    assert retracted_rel["status"] == "retracted"
    assert retracted_rel["retracted_reason"] == "Wrong person"

    # Mirrored term_relations table exposes temporal & lineage fields in SQL.
    sql_rows = svc.run_sql(
        "SELECT to_term, status, valid_from, valid_until, superseded_by, retracted_reason FROM term_relations WHERE from_term = 'Alice' ORDER BY to_term",
        datasource="knowledge",
    )["rows"]
    by_target = {r[0]: r for r in sql_rows}
    assert by_target["New Corp"][1] == "authorized"
    assert by_target["Old Corp"][1] == "superseded"
    assert by_target["Old Corp"][4] == new_rel["id"]
    assert by_target["Rumor Corp"][1] == "retracted"
    assert by_target["Rumor Corp"][5] == "Wrong person"


def test_approval_disputed_warnings_and_authorized_filter_in_read_tools(svc):
    _seed_company_entity(svc)
    # Insert 3 companies: 1 authorized, 1 unverified, 1 disputed.
    svc.knowledge.add_records(
        "Company",
        [
            {"name": "AuthCo", "ceo": "VerifiedCEO", "_status": "authorized", "_authorized_by": "auditor"},
            {"name": "DraftCo", "ceo": "DraftCEO"},
            {"name": "DisputedCo", "ceo": "OldCEO"},
        ],
        source={"title": "Primary Report", "tags": ["primary"], "authority": "primary"},
    )
    svc.knowledge.add_records(
        "Company",
        [{"name": "DisputedCo", "ceo": "NewCEO"}],
        source={"title": "Blog Post", "tags": ["blog"], "authority": "low"},
        on_conflict="flag",
    )

    # 1. run_sql: default returns all 3 rows + disputed warning.
    unfiltered = svc.run_sql("SELECT name, _status FROM company ORDER BY name", datasource="knowledge")
    assert len(unfiltered["rows"]) == 3
    assert any("disputed" in w.lower() for w in unfiltered["warnings"])
    assert unfiltered.get("disputed_warnings")

    # run_sql with authorized=True returns only AuthCo and no disputed warning.
    filtered = svc.run_sql("SELECT name, _status FROM company ORDER BY name", datasource="knowledge", authorized=True)
    assert filtered["rows"] == [["AuthCo", "authorized"]]
    assert filtered["authorized_only"] is True
    assert not filtered.get("disputed_warnings")

    # 2. get_query_context: returns disputed warnings and filters relations when authorized=True.
    svc.knowledge.save_concept(
        "Market",
        description="Industry overview",
        relations=[
            {"relation": "includes", "target": "AuthCo", "status": "authorized", "authorized_by": "auditor"},
            {"relation": "includes", "target": "DisputedCo", "status": "disputed"},
        ],
    )
    ctx = svc.get_query_context(["Company", "Market"], datasource="knowledge")
    assert any("disputed" in w.lower() for w in ctx.get("warnings", []))
    comp_view = next(t for t in ctx["terms"] if t["name"] == "Company")
    assert comp_view["disputed_records"] == 1
    assert comp_view["open_conflicts"] == 1

    ctx_auth = svc.get_query_context(["Company", "Market"], datasource="knowledge", authorized=True)
    assert ctx_auth["authorized_only"] is True
    market_view = next(t for t in ctx_auth["terms"] if t["name"] == "Market")
    assert [r["term"] for r in market_view["relations"]] == ["Auth Co"]

    # 3. search_text: warns on disputed passages/sources and filters with authorized=True.
    svc.knowledge.save_passages(
        passages=[
            {"text": "AuthCo quarterly revenue verified by auditor.", "status": "authorized", "authorized_by": "auditor"},
            {"text": "DisputedCo quarterly revenue rumor from blog.", "status": "disputed"},
        ],
        source={"title": "Quarterly Digest"},
    )
    st_all = svc.knowledge.search_text("quarterly revenue", kinds=["passage"])
    assert len(st_all["hits"]) == 2
    assert any(h.get("disputed") for h in st_all["hits"])
    assert any("disputed" in w.lower() for w in st_all.get("warnings", []))

    st_auth = svc.knowledge.search_text("quarterly revenue", kinds=["passage"], authorized=True)
    assert len(st_auth["hits"]) == 1
    assert "AuthCo" in st_auth["hits"][0]["text"]
    assert st_auth["authorized_only"] is True
    assert not st_auth.get("warnings")


async def test_conflict_and_governance_mcp_compatibility(settings, svc):
    mcp = build_server(settings, svc)
    async with Client(mcp) as client:
        tools = {t.name: t for t in await client.list_tools()}
        assert "list_conflicts" in tools
        assert "resolve_conflict" in tools

        # Verify existing tools did not add any new required fields.
        assert set(tools["add_records"].input_schema.get("required") or []) == {"entity", "records"}
        assert set(tools["edit_records"].input_schema.get("required") or []) == {"entity", "action", "ids"}
        assert set(tools["save_concept"].input_schema.get("required") or []) == {"name"}
        assert set(tools["search_text"].input_schema.get("required") or []) == {"query"}
        assert set(tools["get_query_context"].input_schema.get("required") or []) == {"terms"}
        assert set(tools["run_sql"].input_schema.get("required") or []) == {"sql"}

        # End-to-end conflict flow over MCP.
        await client.call_tool(
            "define_entity",
            {"name": "Product", "columns": [{"name": "sku", "type": "text"}, {"name": "price", "type": "integer"}], "keys": ["sku"]},
        )
        await client.call_tool(
            "add_records",
            {
                "entity": "Product",
                "records": [{"sku": "P1", "price": 100, "_locator": "row 1", "_evidence": "Price 100"}],
                "source": {"title": "Catalog", "tags": ["official"], "authority": "official"},
            },
        )
        res = await client.call_tool(
            "add_records",
            {
                "entity": "Product",
                "records": [{"sku": "P1", "price": 120, "_locator": "msg 2", "_evidence": "Price 120"}],
                "source": {"title": "Chat", "tags": ["chat"], "authority": "low"},
                "on_conflict": "flag",
            },
        )
        payload = json.loads(res.content[0].text)
        assert payload["flagged"] == [1]

        listed = json.loads((await client.call_tool("list_conflicts", {"entity": "Product"})).content[0].text)
        assert listed["open_count"] == 1

        resolved = json.loads(
            (
                await client.call_tool(
                    "resolve_conflict",
                    {"conflict_id": listed["conflicts"][0]["id"], "decision": "policy", "tag_priority": ["official", "chat"], "authorize": True},
                )
            ).content[0].text
        )
        assert resolved["resolved_count"] == 1
        assert resolved["resolved"][0]["resolution"] == "keep_existing"
        assert resolved["resolved"][0]["record_status"] == "authorized"
