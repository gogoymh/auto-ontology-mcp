"""The two calls that receive Meta Ontology Lean's checked mappings.

Meta Ontology Lean (https://github.com/gogoymh/meta-ontology-lean) checks mappings between groups'
ontologies in Lean and exports the checked ones as this server's tool arguments: term relations
through `save_concept` `relations`, joins through `set_relationship` with `action: "add"`.
These tests pin that contract so a change on this side fails here first.
"""

from __future__ import annotations

import json

import pytest
from fastmcp import Client

from auto_ontology_mcp.server import build_server
from auto_ontology_mcp.service import OntologyService

MAPPING_RELATIONS = ("same_as", "is_a", "overlaps", "disjoint_with")
JOIN = "SELECT p.name FROM persons p JOIN employees e ON e.name = p.name"
NOT_IN_ONTOLOGY = "is not a relationship in the ontology"


async def _groups(client: Client) -> None:
    """Two groups' entities sharing names, as two Ontology Anything outputs would load them."""
    for entity, table in (("Person", "persons"), ("Employee", "employees")):
        await client.call_tool("define_entity", {"name": entity, "table": table, "columns": [{"name": "name", "type": "text"}]})
    await client.call_tool("add_records", {"entity": "Person", "records": [{"name": "Ada"}, {"name": "Grace"}],
                                           "source": {"title": "group A", "kind": "note"}})
    await client.call_tool("add_records", {"entity": "Employee", "records": [{"name": "Ada"}, {"name": "Grace"}, {"name": "Linus"}],
                                           "source": {"title": "group B", "kind": "note"}})


def _warnings(result) -> list[str]:
    return [str(w) for w in (result.data or {}).get("warnings") or []]


@pytest.mark.parametrize("relation", MAPPING_RELATIONS)
async def test_each_mapping_relation_is_stored(settings, relation):
    async with Client(build_server(settings, OntologyService(settings))) as client:
        saved = await client.call_tool("save_concept", {"name": "Person", "relations": [
            {"relation": relation, "target": "Employee", "description": "checked mapping"}]})
        assert not saved.is_error, f"save_concept refused the mapping relation {relation!r}"
        rows = (await client.call_tool("run_sql", {"datasource": "knowledge", "sql":
            f"SELECT from_term, relation, to_term FROM term_relations WHERE relation = '{relation}'"})).data["rows"]
    assert len(rows) == 1, f"{relation!r} was not kept in term_relations: {rows}"
    assert list(rows[0]) == ["Person", relation, "Employee"]


async def test_all_mapping_relations_in_one_call(settings):
    async with Client(build_server(settings, OntologyService(settings))) as client:
        await client.call_tool("save_concept", {"name": "Person", "relations": [
            {"relation": r, "target": f"Target {r}"} for r in MAPPING_RELATIONS]})
        rows = (await client.call_tool("run_sql", {"datasource": "knowledge", "sql":
            "SELECT relation FROM term_relations WHERE from_term = 'Person'"})).data["rows"]
    assert sorted(r[0] for r in rows) == sorted(MAPPING_RELATIONS)


async def test_added_join_clears_the_ontology_warning(settings):
    async with Client(build_server(settings, OntologyService(settings))) as client:
        await _groups(client)
        before = await client.call_tool("validate_sql", {"datasource": "knowledge", "sql": JOIN})
        assert any(NOT_IN_ONTOLOGY in w for w in _warnings(before)), _warnings(before)

        added = await client.call_tool("set_relationship", {"datasource": "knowledge", "action": "add",
                                                            "source": "persons.name", "target": "employees.name",
                                                            "description": "Person same_as Employee (checked mapping)"})
        assert added.data["relationship"]["containment"] == 1.0

        after = await client.call_tool("validate_sql", {"datasource": "knowledge", "sql": JOIN})
        assert not any(NOT_IN_ONTOLOGY in w for w in _warnings(after)), _warnings(after)


async def test_mapping_argument_shapes(settings):
    """The argument fields the exported JSON fills stay where it puts them."""
    async with Client(build_server(settings, OntologyService(settings))) as client:
        tools = {t.name: t.input_schema for t in await client.list_tools()}
    concept = tools["save_concept"]
    assert "relations" in concept["properties"]
    rel = tools["set_relationship"]
    assert {"action", "source", "target", "datasource"} <= set(rel["properties"])
    assert "add" in str(rel["properties"]["action"])
    apply_tool = tools["apply_lean_mappings"]
    assert {"mappings", "datasource"} <= set(apply_tool["properties"])
    assert apply_tool["required"] == ["mappings"]
    assert apply_tool["properties"]["datasource"].get("default") == "knowledge"


async def test_apply_lean_mappings_accepts_full_export_aom_idempotently(settings):
    """Full exportAom output (MOL-66) applies term_relations (with evidence/proof_id) and relationships idempotently."""
    export_aom = {
        "skipped": [],
        "save_concept": [
            {
                "name": "Person",
                "relations": [
                    {
                        "relation": "same_as",
                        "target": "Employee",
                        "description": "Checked by meta-ontology 0.4.0: proved, level core, safe, theorem check_sound.",
                        "evidence": "Person and Employee refer to the same staff members.",
                    }
                ],
            }
        ],
        "set_relationship": [
            {
                "action": "add",
                "source": "persons.name",
                "target": "employees.name",
                "description": "Same things: Person and Employee.",
            }
        ],
        "term_relations": [
            {
                "name": "Person",
                "relation": "same_as",
                "target": "Employee",
                "description": "Checked by meta-ontology 0.4.0: proved, level core, safe, theorem check_sound.",
                "evidence": "Person and Employee refer to the same staff members.",
                "proof_id": "check_sound",
            }
        ],
        "relationships": [
            {
                "source": "persons.name",
                "target": "employees.name",
                "description": "Same things: Person and Employee.",
                "proof_id": "check_sound",
            }
        ],
        "fact_conflicts": [],
    }
    payload = json.dumps(export_aom)
    async with Client(build_server(settings, OntologyService(settings))) as client:
        await _groups(client)
        before = await client.call_tool("validate_sql", {"datasource": "knowledge", "sql": JOIN})
        assert any(NOT_IN_ONTOLOGY in w for w in _warnings(before)), _warnings(before)

        res = None
        for _ in range(2):
            res = (await client.call_tool("apply_lean_mappings", {"mappings": payload, "datasource": "knowledge"})).data
            assert res["stage"] == "meta_ontology_lean_apply"

        mv = res["mapping_verification"]
        assert mv["layer"] == "lean_mapping_verified"
        assert len(mv["relations_applied"]) == 1
        assert mv["relations_applied"][0]["proof_id"] == "check_sound"
        assert mv["relations_applied"][0]["verification_layer"] == "lean_mapping_verified"
        assert len(mv["joins_applied"]) == 1
        assert mv["joins_applied"][0]["proof_id"] == "check_sound"
        assert mv["joins_applied"][0]["verification_layer"] == "lean_mapping_verified"

        dv = res["data_verification"]
        assert dv["layer"] == "runtime_data_check"
        assert len(dv["checked_joins"]) == 1
        assert dv["checked_joins"][0]["containment"] == 1.0
        assert dv["checked_joins"][0]["data_verified"] is True

        rows = (
            await client.call_tool(
                "run_sql",
                {
                    "datasource": "knowledge",
                    "sql": "SELECT from_term, relation, to_term, evidence FROM term_relations WHERE relation = 'same_as'",
                },
            )
        ).data["rows"]
        assert rows == [["Person", "same_as", "Employee", "Person and Employee refer to the same staff members."]]

        exported = json.loads(
            (await client.call_tool("export_ontology", {"datasource": "knowledge", "format": "json"})).data["document"]
        )
        joins = [(r["source"], r["target"]) for r in exported["relationships"]]
        assert joins.count(("persons.name", "employees.name")) == 1

        after = await client.call_tool("validate_sql", {"datasource": "knowledge", "sql": JOIN})
        assert not any(NOT_IN_ONTOLOGY in w for w in _warnings(after)), _warnings(after)


@pytest.mark.parametrize("relation", MAPPING_RELATIONS)
async def test_a_rejected_relation_fails_the_save(settings, monkeypatch, relation):
    """If the server ever refuses one of the four names, the save above raises instead of passing."""
    import re

    from fastmcp.exceptions import ToolError

    from auto_ontology_mcp import knowledge

    monkeypatch.setattr(knowledge, "_RELATION", re.compile(rf"^(?!{relation}$)[a-z][a-z0-9_]{{1,40}}$"))
    async with Client(build_server(settings, OntologyService(settings))) as client:
        with pytest.raises(ToolError):
            await client.call_tool("save_concept", {"name": "Person", "relations": [{"relation": relation, "target": "Employee"}]})
