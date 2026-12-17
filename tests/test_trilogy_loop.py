"""The trilogy loop as it ran on 2026-12-12: Ontology Anything output in, checked mappings in, known keys out.

The two `names_*.auto_ontology_mcp.json` files are Ontology Anything outputs (`-f auto_ontology_mcp`) of
two groups that name the same people `StaffMember` and `TeamMember`. They are loaded call by call as
an MCP client would, so a change that drops a camel-case entity, an enum or the known keys fails here.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from fastmcp import Client
from fastmcp.exceptions import ToolError

from auto_ontology_mcp.server import build_server
from auto_ontology_mcp.service import OntologyService

DATA = Path(__file__).parent / "data" / "trilogy"
OUTPUTS = [DATA / "names_a.auto_ontology_mcp.json", DATA / "names_b.auto_ontology_mcp.json"]
STORE_ERRORS = ("UNIQUE constraint", "IntegrityError", "sqlite3", "constraint failed", "FOREIGN KEY")


async def _call(client: Client, tool: str, args: dict) -> dict:
    res = await client.call_tool(tool, args)
    return res.data if res.data is not None else res.structured_content


async def _load(client: Client, path: Path) -> list[str]:
    """Every call an Ontology Anything output asks for; returns the refused ones."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    src = doc.get("source")
    refused = []
    for tool, items in (("define_entity", doc.get("entities", [])),
                        ("add_records", [{**b, "source": src} for b in doc.get("records", [])]),
                        ("save_concept", [{**x, "source": src} for x in doc.get("concepts", [])])):
        for args in items:
            try:
                await client.call_tool(tool, args)
            except ToolError as exc:
                refused.append(f"{tool} {args.get('name') or args.get('entity')}: {exc}")
    return refused


async def _count(client: Client, table: str) -> int:
    rows = (await _call(client, "run_sql", {"datasource": "knowledge", "sql": f"SELECT COUNT(*) AS n FROM {table}"}))["rows"]
    return rows[0][0]


async def test_ontology_anything_outputs_load_whole(settings):
    async with Client(build_server(settings, OntologyService(settings))) as client:
        refused = [r for p in OUTPUTS for r in await _load(client, p)]
        assert refused == [], "calls of the Ontology Anything outputs were refused:\n" + "\n".join(refused)
        assert await _count(client, "staff_members") == 3
        assert await _count(client, "team_members") == 3


@pytest.mark.parametrize("spelling", ["StaffMember", "staff_member", "Staff Member", "STAFFMEMBER"])
async def test_entity_is_found_by_any_spelling_of_its_name(settings, spelling):
    async with Client(build_server(settings, OntologyService(settings))) as client:
        await _call(client, "define_entity", {"name": "StaffMember", "table": "staff_members", "keys": ["name"],
                                               "columns": [{"name": "name", "type": "text", "required": True}]})
        await _call(client, "define_entity", {"name": "Desk", "table": "desks",
                                               "columns": [{"name": "name", "type": "text"}, {"name": "owner", "type": f"ref:{spelling}"}]})
        added = await _call(client, "add_records", {"entity": spelling, "records": [{"name": "Alex Chen"}]})
        assert added["inserted"], added
        ids = added["inserted"]
        edited = await _call(client, "edit_records", {"entity": spelling, "action": "update", "ids": ids, "values": {"_note": "seen"}})
        assert edited
        await _call(client, "add_records", {"entity": "Desk", "records": [{"name": "D1", "owner": "Alex Chen"}]})
        assert await _count(client, "staff_members") == 1


async def test_mapping_on_the_defined_name_attaches_to_the_entity(settings):
    async with Client(build_server(settings, OntologyService(settings))) as client:
        for p in OUTPUTS:
            await _load(client, p)
        before = await _call(client, "run_sql", {"datasource": "knowledge", "sql": "SELECT COUNT(*) FROM terms"})
        saved = await _call(client, "save_concept", {"name": "StaffMember", "relations": [{"relation": "same_as", "target": "TeamMember"}]})
        after = await _call(client, "run_sql", {"datasource": "knowledge", "sql": "SELECT COUNT(*) FROM terms"})
        rows = (await _call(client, "run_sql", {"datasource": "knowledge", "sql":
            "SELECT from_term, relation, to_term FROM term_relations WHERE relation = 'same_as'"}))["rows"]
    assert saved["created"] is False and saved["stub_concepts_created"] == []
    assert before["rows"] == after["rows"], "save_concept made a new Term instead of using the entity"
    assert [list(r) for r in rows] == [["Staff Member", "same_as", "Team Member"]]


async def test_store_errors_never_reach_the_caller(settings, monkeypatch):
    import sqlite3

    svc = OntologyService(settings)
    async with Client(build_server(settings, svc)) as client:
        await _call(client, "define_entity", {"name": "StaffMember", "table": "staff_members", "columns": [{"name": "name", "type": "text"}]})

        def clash(*a, **k):
            raise sqlite3.IntegrityError("UNIQUE constraint failed: term.datasource_id, term.name")

        monkeypatch.setattr(svc.knowledge, "save_concept", clash)
        with pytest.raises(ToolError) as err:
            await client.call_tool("save_concept", {"name": "x"})
    assert not any(s in str(err.value) for s in STORE_ERRORS), str(err.value)
    assert "Nothing was changed" in str(err.value)


ENUM_COLUMN = {"name": "language", "type": "text", "enum_values": ["Rust", "TypeScript", "Python", "Go"]}


async def test_enum_values_are_kept_and_exported(settings):
    async with Client(build_server(settings, OntologyService(settings))) as client:
        defined = await _call(client, "define_entity", {"name": "Product", "table": "products", "keys": ["name"],
                                                         "columns": [ENUM_COLUMN, {"name": "name", "type": "text", "required": True}]})
        # Values are not checked against the list.
        await _call(client, "add_records", {"entity": "Product", "records": [{"name": "Lint", "language": "Zig"}]})
        doc = yaml.safe_load((await _call(client, "export_ontology", {"datasource": "knowledge"}))["document"])
    assert next(c for c in defined["columns"] if c["name"] == "language")["enum_values"] == ENUM_COLUMN["enum_values"]
    spec = next(t["spec"] for t in doc["terms"] if t["name"] == "Product")
    assert next(c for c in spec["columns"] if c["name"] == "language")["enum_values"] == ENUM_COLUMN["enum_values"]


def _strip_time(doc: dict) -> dict:
    return {k: v for k, v in doc.items() if k != "exported_at"}


async def test_known_entities_export(settings):
    async with Client(build_server(settings, OntologyService(settings))) as client:
        for p in OUTPUTS:
            await _load(client, p)
        await _call(client, "save_concept", {"name": "Alex Chen", "synonyms": ["A. Chen"]})
        plain = await _call(client, "export_ontology", {"format": "json", "datasource": "knowledge"})
        asked = await _call(client, "export_ontology", {"format": "json", "datasource": "knowledge", "known_entities": True})
    plain_doc, asked_doc = json.loads(plain["document"]), json.loads(asked["document"])
    assert "known_entities" not in plain_doc and "known_entities" not in plain
    assert list(asked_doc)[0] == "known_entities"
    rest = {k: v for k, v in asked_doc.items() if k != "known_entities"}
    assert _strip_time(rest) == _strip_time(plain_doc), "asking for known_entities changed the rest of the document"
    known = asked_doc["known_entities"]
    assert all(k["type"] and k["name"] and isinstance(k["keys"], dict) for k in known)
    assert len(known) == 24 == asked["known_entities"]
    staff = [k for k in known if k["type"] == "StaffMember"]
    assert {k["name"] for k in staff} == {"Alex Chen", "Priya Natarajan", "Mateo Alvarez"}
    assert {"type": "StaffMember", "name": "Alex Chen", "aliases": ["A. Chen"], "keys": {"name": "Alex Chen"}} in staff
    assert {k["type"] for k in known} == {"StaffMember", "TeamMember", "Company", "Firm", "직원", "사원", "제품", "상품"}
    assert "known_entities_truncated" not in asked_doc


async def test_known_entities_cut_is_noted(settings):
    svc = OntologyService(settings)
    async with Client(build_server(settings, svc)) as client:
        await _load(client, OUTPUTS[0])
    out = svc.export_ontology("knowledge", "json", known_entities=True, known_entities_limit=4)
    doc = json.loads(out["document"])
    assert len(doc["known_entities"]) == 4
    assert doc["known_entities_truncated"] == {"limit": 4, "listed": 4, "total": 12}
    assert out["known_entities_truncated"]["total"] == 12


def test_known_entities_keep_their_shape_after_a_fact_is_superseded(settings):
    """Ontology Anything reads known_entities as current entities: a superseded version must not be
    listed beside its successor, and the item shape stays {type, name, aliases, keys} (issue #226)."""
    svc = OntologyService(settings)
    k = svc.knowledge
    k.define_entity("Company", [{"name": "name", "type": "text", "required": True}, {"name": "ceo", "type": "text"}], keys=["name"])
    old = k.add_records("Company", [{"name": "Acme", "ceo": "Alice"}])["inserted"][0]
    k.edit_records("Company", "supersede", [old], values={"ceo": "Bob"})
    doc = json.loads(svc.export_ontology("knowledge", "json", known_entities=True)["document"])
    assert doc["known_entities"] == [{"type": "Company", "name": "Acme", "aliases": [], "keys": {"name": "Acme"}}]
    assert [(e["name"], e["status"], e["superseded_by"]) for e in doc["retired_entities"]] == [
        ("Acme", "superseded", {"name": "Acme", "keys": {"name": "Acme"}})
    ]
    # Loading the same entity again keeps working once one of its facts has a newer version.
    assert k.add_records("Company", [{"name": "Acme", "ceo": "Bob"}])["unchanged"]


# Argument schemas as Meta Ontology Lean (save_concept, set_relationship) and Ontology Anything (its
# five tools) copy them into their contract tests, taken before known_entities and enum_values came in.
CONTRACT = json.loads((DATA / "contract_schemas.json").read_text(encoding="utf-8"))
FROZEN = ("set_relationship",)


def _extends(old, new, path="") -> list[str]:
    """Where ``new`` drops or changes something of ``old``; added keys and widened enums are allowed."""
    if isinstance(old, dict) and isinstance(new, dict):
        out = []
        for k, v in old.items():
            if k not in new:
                out.append(f"{path}/{k} removed")
            elif k == "required" and sorted(v) != sorted(new[k]):
                out.append(f"{path}/required {v} -> {new[k]}")
            elif k == "enum" and isinstance(v, list) and isinstance(new[k], list):
                missing = [x for x in v if x not in new[k]]
                if missing:
                    out.append(f"{path}/enum dropped {missing}")
            elif k == "description" and isinstance(v, str) and isinstance(new[k], str):
                continue
            else:
                out += _extends(v, new[k], f"{path}/{k}")
        return out
    if isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        return [d for i, (o, n) in enumerate(zip(old, new)) for d in _extends(o, n, f"{path}[{i}]")]
    return [] if old == new else [f"{path}: {old!r} -> {new!r}"]


async def test_contract_argument_schemas_only_grow(settings):
    async with Client(build_server(settings, OntologyService(settings))) as client:
        tools = {t.name: t.input_schema for t in await client.list_tools()}
    for name, old in CONTRACT.items():
        if name in FROZEN:
            assert tools[name] == old, f"{name}'s argument schema changed; Meta Ontology Lean's contract test copies it"
        else:
            assert _extends(old, tools[name]) == [], f"{name} changed an existing argument field"


# Exact `auto_ontology_mcp` contract 1.3 example from Ontology Anything's README.
UPSTREAM_README_EXAMPLE = {
    "meta": {
        "input_modality": "text",
        "schema_mode": "hybrid",
        "extraction_strategy": "grounded_v17",
        "cache_hit": False,
        "provider": "openrouter",
        "model_used": "google/gemini-2.5-flash-lite",
        "elapsed_ms": 380,
        "ai_calls": 1,
        "route": "small",
        "contract": "auto-ontology-mcp",
        "contract_version": "1.3",
    },
    "source": {
        "title": "Architecture Review Note",
        "kind": "text",
        "author": "Alex Chen",
    },
    "entities": [
        {
            "name": "Person",
            "table": "persons",
            "description": "Team member or stakeholder mentioned in the source",
            "keys": ["name"],
            "columns": [
                {"name": "name", "type": "text", "display_name": "Name", "required": True},
                {"name": "role", "type": "text", "display_name": "Role", "required": False},
            ],
        }
    ],
    "records": [
        {
            "entity": "Person",
            "on_conflict": "update",
            "create_missing_refs": True,
            "records": [
                {
                    "name": "Alex Chen",
                    "role": "CTO",
                    "_locator": "chars 0-165",
                    "_evidence": "Alex Chen (CTO) architected the Rust-based Ontology Engine v1.",
                }
            ],
        }
    ],
    "concepts": [
        {
            "name": "Alex Chen",
            "description": "Alex Chen (Person)",
            "locator": "chars 0-165",
            "evidence": "Alex Chen (CTO) architected the Rust-based Ontology Engine v1.",
            "relations": [
                {
                    "relation": "designs",
                    "target": "Ontology Engine",
                    "description": "designs -> Ontology Engine",
                }
            ],
        }
    ],
    "passages": [],
    "glossary": [],
}


async def _load_doc(client: Client, doc: dict) -> list[str]:
    """Load an in-memory `auto_ontology_mcp` payload across all five tools."""
    src = doc.get("source")
    refused = []
    for tool, items in (
        ("define_entity", doc.get("entities", [])),
        ("add_records", [{**b, "source": src} for b in doc.get("records", [])]),
        ("save_concept", [{**x, "source": src} for x in doc.get("concepts", [])]),
    ):
        for args in items:
            try:
                await client.call_tool(tool, args)
            except ToolError as exc:
                refused.append(f"{tool} {args.get('name') or args.get('entity')}: {exc}")
    if doc.get("passages"):
        try:
            await client.call_tool("save_passages", {"passages": doc["passages"], "source": src})
        except ToolError as exc:
            refused.append(f"save_passages: {exc}")
    if doc.get("glossary"):
        try:
            await client.call_tool("save_glossary", {"entries": doc["glossary"], "datasource": "knowledge"})
        except ToolError as exc:
            refused.append(f"save_glossary: {exc}")
    return refused


async def test_upstream_readme_example_loads(settings):
    async with Client(build_server(settings, OntologyService(settings))) as client:
        refused = await _load_doc(client, UPSTREAM_README_EXAMPLE)
        assert refused == [], refused
        rows = (await _call(client, "run_sql", {
            "datasource": "knowledge",
            "sql": "SELECT name, role, _source_locator, _evidence FROM persons",
        }))["rows"]
        rels = (await _call(client, "run_sql", {
            "datasource": "knowledge",
            "sql": "SELECT from_term, relation, to_term FROM term_relations WHERE relation = 'designs'",
        }))["rows"]
    assert [list(r) for r in rows] == [[
        "Alex Chen",
        "CTO",
        "chars 0-165",
        "Alex Chen (CTO) architected the Rust-based Ontology Engine v1.",
    ]]
    assert [list(r) for r in rels] == [["Alex Chen", "designs", "Ontology Engine"]]


async def test_contract_1_2_additions_load_and_export(settings):
    """Contract 1.1/1.2 fields: source.blake3/tags, record _note lineage, entity-Term type concepts
    (is_a, relation types, ## Ontology IRIs), relation properties, passages, and glossary."""
    doc = {
        "meta": {"contract": "auto-ontology-mcp", "contract_version": "1.2"},
        "source": {
            "title": "org_review.pdf",
            "kind": "pdf",
            "blake3": "a" * 64,
            "tags": {"team": "platform", "env": "prod"},
        },
        "entities": [
            {
                "name": "Person",
                "table": "persons",
                "description": "Team member",
                "keys": ["name"],
                "synonyms": [],
                "columns": [{"name": "name", "type": "text", "display_name": "Name", "required": True}],
            },
            {
                "name": "Organization",
                "table": "organizations",
                "description": "Company or team",
                "keys": ["name"],
                "synonyms": [],
                "columns": [{"name": "name", "type": "text", "display_name": "Name", "required": True}],
            },
        ],
        "records": [
            {
                "entity": "Person",
                "on_conflict": "update",
                "create_missing_refs": True,
                "records": [
                    {
                        "name": "Alex Chen",
                        "_locator": "page 1, image 1",
                        "_evidence": "Alex Chen leads Core Platform",
                        "_note": "lineage: accepted_by=exact_verifier; strategy=grounded_v17; models=gemini; source_blake3=" + "a" * 64,
                    }
                ],
            }
        ],
        "concepts": [
            {
                "name": "Person",
                "description": "Team member",
                "body": "## Ontology\n- IRI: https://example.org/Person\n- Same as: https://schema.org/Person",
                "relations": [
                    {"relation": "is_a", "target": "Agent", "description": "Person is a subtype of Agent"},
                    {
                        "relation": "works_at",
                        "target": "Organization",
                        "description": "Relation type WORKS_AT from Person to Organization",
                    },
                ],
            },
            {
                "name": "Alex Chen",
                "description": "Alex Chen (Person)",
                "body": "## Overview\nType: Person\n\n## Lineage\n- Accepted by: exact_verifier",
                "synonyms": ["A. Chen"],
                "locator": "page 1, image 1",
                "evidence": "Alex Chen leads Core Platform",
                "relations": [
                    {
                        "relation": "works_at",
                        "target": "Core Platform",
                        "description": "works_at -> Core Platform (lineage: accepted_by=exact_verifier)",
                        "evidence": "Alex Chen leads Core Platform",
                        "properties": {"role": "lead"},
                    }
                ],
            },
        ],
        "passages": [
            {
                "text": "Alex Chen leads Core Platform.",
                "kind": "quote",
                "heading": "Team",
                "locator": "page 1",
                "terms": ["Person"],
            }
        ],
        "glossary": [{"name": "IR", "definition": "Intermediate Representation"}],
    }
    async with Client(build_server(settings, OntologyService(settings))) as client:
        refused = await _load_doc(client, doc)
        assert refused == [], refused
        person_rows = (await _call(client, "run_sql", {
            "datasource": "knowledge",
            "sql": "SELECT name, _source_locator, _note FROM persons",
        }))["rows"]
        exported = json.loads((await _call(client, "export_ontology", {
            "datasource": "knowledge",
            "format": "json",
        }))["document"])
        hits = await _call(client, "search_text", {"query": "Core Platform"})
    assert person_rows[0][0] == "Alex Chen"
    assert person_rows[0][1] == "page 1, image 1"
    assert "lineage: accepted_by=exact_verifier" in person_rows[0][2]
    person_terms = [t for t in exported["terms"] if t["name"] == "Person"]
    assert len(person_terms) == 1, "type concept must attach to the existing Person entity Term"
    assert "## Ontology" in (person_terms[0].get("body") or "")
    rel_pairs = {(r["source"], r["relation"], r["target"]) for r in exported["term_relations"]}
    assert ("Person", "is_a", "Agent") in rel_pairs
    assert ("Person", "works_at", "Organization") in rel_pairs
    assert any(g["name"] == "IR" for g in exported["glossary"])
    assert hits["hits"]


async def test_upstream_readme_example_and_contract_1_3_ingest(settings):
    """Contract 1.3 single-call ingestion: README example, URI-only source without title,
    concept body preservation, and record batch on_conflict forwarding."""
    async with Client(build_server(settings, OntologyService(settings))) as client:
        res = await _call(client, "ingest_ontology_anything", {"payload": json.dumps(UPSTREAM_README_EXAMPLE)})
        assert res["entities_defined"] == ["Person"]
        assert res["records"]["Person"]["inserted"] == 1
        assert "Alex Chen" in res["concepts_saved"]

        uri_only_doc = {
            "meta": {"contract": "auto-ontology-mcp", "contract_version": "1.3"},
            "source": {
                "title": "",
                "kind": "text",
                "uri": "https://docs.example.com/architecture-review",
                "authority": "primary",
            },
            "entities": [
                {
                    "name": "Service",
                    "table": "services",
                    "keys": ["name"],
                    "columns": [
                        {"name": "name", "type": "text", "required": True},
                        {"name": "tier", "type": "text"},
                    ],
                }
            ],
            "records": [
                {
                    "entity": "Service",
                    "on_conflict": "skip",
                    "create_missing_refs": True,
                    "records": [{"name": "Engine", "tier": "core", "_locator": "p.1"}],
                }
            ],
            "concepts": [
                {
                    "name": "Service",
                    "description": "Backend service",
                    "body": "## Ontology\n- IRI: https://example.org/Service",
                    "relations": [{"relation": "is_a", "target": "System"}],
                }
            ],
            "passages": [
                {"text": "Engine is the core service.", "kind": "quote", "locator": "p.1", "terms": ["Service"]}
            ],
            "glossary": [{"name": "OA", "definition": "Ontology Anything"}],
        }
        first = await _call(client, "ingest_ontology_anything", {"payload": json.dumps(uri_only_doc)})
        assert first["source_id"] is not None
        assert first["document_status"] == "created"
        assert first["records"]["Service"]["inserted"] == 1

        # Re-ingesting the same URI-only payload deduplicates passages cleanly.
        second = await _call(client, "ingest_ontology_anything", {"payload": json.dumps(uri_only_doc)})
        assert second["source_id"] == first["source_id"]
        assert second["document_status"] == "unchanged"
        assert second["deduplicated"] is True

        # Batch on_conflict="skip" is honored on a changed record for the same key.
        updated_doc = {
            **uri_only_doc,
            "records": [
                {
                    "entity": "Service",
                    "on_conflict": "skip",
                    "create_missing_refs": True,
                    "records": [{"name": "Engine", "tier": "edge", "_locator": "p.2"}],
                }
            ],
        }
        await _call(client, "ingest_ontology_anything", {"payload": json.dumps(updated_doc)})
        rows = (await _call(client, "run_sql", {"datasource": "knowledge", "sql": "SELECT name, tier FROM services"}))["rows"]
        exported = json.loads((await _call(client, "export_ontology", {"datasource": "knowledge", "format": "json"}))["document"])

    assert [list(r) for r in rows] == [["Engine", "core"]]
    svc_term = next(t for t in exported["terms"] if t["name"] == "Service")
    assert "## Ontology" in (svc_term.get("body") or "")


async def test_contract_1_5_readme_example_versions_and_composite_key_ingest(settings):
    """Contract 1.5 (Ontology Anything OA-184, OA-189, OA-191): the README example as it now reads,
    each superseded or retracted version as its own row naming its successor by keys, a relation
    re-asserted as current with status "unverified", and a composite foreign key as a `foreign_key`
    rule in the source entity's `ontology.constraints`, which export_ontology hands back as given."""
    readme = {**UPSTREAM_README_EXAMPLE, "meta": {**UPSTREAM_README_EXAMPLE["meta"], "contract_version": "1.5"}}
    fk = {
        "kind": "foreign_key",
        "target": "Line",
        "params": {
            "relation": "REFERS_TO",
            "references": "Pair",
            "constraints": ["lines(a, b) → pairs(x, y)"],
            "key_columns": [["a", "x"], ["b", "y"]],
        },
    }
    doc = {
        "meta": {"contract": "auto-ontology-mcp", "contract_version": "1.5"},
        "source": {"title": "expenses.txt", "kind": "text"},
        "entities": [
            {"name": "Pair", "table": "pairs", "keys": ["x", "y"],
             "columns": [{"name": "x", "type": "text", "required": True}, {"name": "y", "type": "text", "required": True}]},
            {"name": "Line", "table": "lines", "keys": ["a", "b"], "ontology": {"constraints": [fk]},
             "columns": [{"name": "a", "type": "text", "required": True}, {"name": "b", "type": "text", "required": True}]},
            {"name": "Expense", "table": "expenses", "keys": ["name"],
             "columns": [{"name": "name", "type": "text", "required": True}, {"name": "amount", "type": "integer"}]},
        ],
        "records": [{
            "entity": "Expense", "on_conflict": "update", "create_missing_refs": True,
            "records": [
                # Current records first, then every retired version, as the 1.5 serializer orders them.
                {"name": "Rent", "amount": 1200, "_valid_from": "2026-11-15", "_locator": "line 2"},
                {"name": "rent ", "amount": 1000, "_status": "superseded", "_valid_from": "2026-11-01",
                 "_valid_until": "2026-11-15", "_superseded_by": {"keys": {"name": "Rent"}}, "_locator": "line 1"},
                {"name": "Taxi", "amount": 50, "_status": "retracted", "_retracted_reason": "refunded", "_locator": "line 3"},
            ],
        }],
        "concepts": [
            # Older versions of a Term come first; a triple they retired is current again only when said so.
            {"name": "Rent", "description": "Rent as first billed",
             "relations": [{"relation": "paid_to", "target": "Landlord A", "status": "superseded"}]},
            {"name": "Rent", "description": "Rent as corrected",
             "relations": [{"relation": "paid_to", "target": "Landlord A", "status": "unverified"}]},
        ],
        "passages": [],
        "glossary": [],
    }
    async with Client(build_server(settings, OntologyService(settings))) as client:
        assert await _load_doc(client, readme) == []
        res = await _call(client, "ingest_ontology_anything", {"payload": json.dumps(doc)})
        assert res["records"]["Expense"]["inserted"] == 3
        assert res["stale_facts"] == []
        rows = (await _call(client, "run_sql", {
            "datasource": "knowledge",
            "sql": "SELECT e.name, e.amount, e._status, s.name, e._retracted_reason FROM expenses e "
                   "LEFT JOIN expenses s ON s.id = e._superseded_by ORDER BY e.id",
        }))["rows"]
        total = (await _call(client, "run_sql", {
            "datasource": "knowledge", "sql": "SELECT SUM(amount) FROM expenses", "current": True,
        }))["rows"]
        rels = (await _call(client, "run_sql", {
            "datasource": "knowledge",
            "sql": "SELECT from_term, relation, to_term, status FROM term_relations WHERE relation = 'paid_to'",
        }))["rows"]
        exported = json.loads((await _call(client, "export_ontology", {"datasource": "knowledge", "format": "json"}))["document"])

    assert [list(r) for r in rows] == [
        ["Rent", 1200, "unverified", None, None],
        ["rent", 1000, "superseded", "Rent", None],
        ["Taxi", 50, "retracted", None, "refunded"],
    ]
    assert [list(r) for r in total] == [[1200]]
    assert [list(r) for r in rels] == [["Rent", "paid_to", "Landlord A", "unverified"]]
    line = next(t for t in exported["terms"] if t["name"] == "Line")
    assert line["ontology"]["constraints"] == [fk]
    assert any(r["rule"] == "constraints" and r["value"] == [fk] for r in res["rule_audit"]["stored_only_rules"])
