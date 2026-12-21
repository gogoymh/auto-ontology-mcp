"""Ontology Anything's auto_ontology_mcp output, contract 1.6, loaded through the real tool (AOM-256, AOM-308).

The payloads have the shape of outputs made with ontology-anything b2eeefa3: the example in its
docs/output-formats.md, notes of an Obsidian vault (`--vault-root`), a partitioned SQL dump, a
schema with relation rules and relation_type entries, plural tables with inferred date and
datetime columns, and the store-loss lines it writes to meta.warnings.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client

from auto_ontology_mcp.impact import ingest_document_revision
from auto_ontology_mcp.knowledge import KnowledgeError
from auto_ontology_mcp.server import build_server
from auto_ontology_mcp.service import OntologyService
from auto_ontology_mcp.trilogy import ingest_ontology_anything, parse_payload

ROOT = Path(__file__).resolve().parents[1]

# The auto_ontology_mcp example of ontology-anything's docs/output-formats.md.
DOCUMENTED = {
    "meta": {
        "input_modality": "text", "schema_mode": "hybrid", "extraction_strategy": "grounded_v17", "cache_hit": False,
        "provider": "openrouter", "model_used": "google/gemini-2.5-flash-lite", "elapsed_ms": 380, "ai_calls": 1,
        "route": "small", "contract": "auto-ontology-mcp", "contract_version": "1.6",
    },
    "source": {"title": "Architecture Review Note", "kind": "text", "author": "Alex Chen"},
    "entities": [{
        "name": "Person", "table": "persons", "description": "Team member or stakeholder mentioned in the source",
        "keys": ["name"],
        "columns": [
            {"name": "name", "type": "text", "display_name": "Name", "required": True},
            {"name": "role", "type": "text", "display_name": "Role", "required": False},
        ],
    }],
    "records": [{
        "entity": "Person", "on_conflict": "update", "create_missing_refs": True,
        "records": [{
            "name": "Alex Chen", "role": "CTO", "_locator": "chars 0-165",
            "_evidence": "Alex Chen (CTO) architected the Rust-based Ontology Engine v1.",
        }],
    }],
    "concepts": [{
        "name": "Alex Chen", "description": "Alex Chen (Person)", "locator": "chars 0-165",
        "evidence": "Alex Chen (CTO) architected the Rust-based Ontology Engine v1.",
        "relations": [{"relation": "designs", "target": "Ontology Engine", "description": "designs -> Ontology Engine"}],
    }],
    "passages": [],
    "glossary": [],
}


def note_payload(path: str, *texts: str, linked: bool = True) -> dict[str, Any]:
    """What `extract <vault>/<path> --offline -f auto_ontology_mcp --vault-root <vault>` prints for a note."""
    name = Path(path).stem
    return {
        "meta": {"contract": "auto-ontology-mcp", "contract_version": "1.6", "extraction_strategy": "grounded_v17"},
        "source": {"blake3": "0" * 64, "kind": "note", "title": name, **({"original": path} if linked else {})},
        "entities": [{
            "name": "Note", "table": "notes", "description": "A Markdown note of an Obsidian vault, named after its file",
            "keys": ["name"], "synonyms": [],
            "columns": [
                {"name": "name", "type": "text", "display_name": "Name", "required": False, "key": True},
                {"name": "path", "type": "text", "display_name": "Path", "required": False},
            ],
        }],
        "records": [{"entity": "Note", "on_conflict": "update", "create_missing_refs": True,
                     "records": [{"name": name, "path": path, "_locator": f"{path}, line 1", "_evidence": f"# {name}"}]}],
        "concepts": [{"name": name, "description": f"{name} (Note)", "synonyms": [], "locator": f"{path}, line 1",
                      "evidence": f"# {name}", "relations": []}],
        "passages": [{"heading": name, "kind": "quote", "locator": f"line {i}", "terms": [name], "text": t}
                     for i, t in enumerate(texts, 2)],
        "glossary": [], "held": [],
    }


@pytest.fixture()
def vault_svc(settings, tmp_path):
    vault = tmp_path / "vault"
    (vault / "Archive").mkdir(parents=True)
    (vault / "Meeting.md").write_text("# Meeting\nRoot meeting notes.\n", encoding="utf-8")
    (vault / "Archive" / "Meeting.md").write_text("# Meeting\nOld meeting notes.\n", encoding="utf-8")
    return OntologyService(replace(settings, vault=vault)), vault


def ingest(svc: OntologyService, payload: dict[str, Any]) -> dict[str, Any]:
    return ingest_ontology_anything(svc, parse_payload(json.dumps(payload), "ontology_anything"))


def stored(svc: OntologyService) -> dict[tuple[str, str | None], list[str]]:
    """Passage texts of every source, by its kind and vault path."""
    with sqlite3.connect(svc.knowledge.path) as con:
        out: dict[tuple[str, str | None], list[str]] = {}
        for sid, kind, original in con.execute("SELECT id, kind, original FROM sources"):
            texts = [r[0] for r in con.execute("SELECT text FROM passages WHERE source_id = ? ORDER BY id", (sid,))]
            out[(kind, original)] = texts
        return out


async def test_documented_example_is_stored_by_the_tool(settings):
    svc = OntologyService(settings)
    async with Client(build_server(settings, svc)) as client:
        out = (await client.call_tool("ingest_ontology_anything", {"payload": json.dumps(DOCUMENTED)})).data
        assert out["records"]["Person"]["inserted"] == 1 and "warnings" not in out
        rows = (await client.call_tool("run_sql", {
            "sql": "SELECT name, role, _source_locator FROM persons", "datasource": "knowledge",
        })).data
    assert "CTO" in str(rows) and "chars 0-165" in str(rows)
    with sqlite3.connect(svc.knowledge.path) as con:
        assert con.execute("SELECT title, kind, author FROM sources").fetchall() == [("Architecture Review Note", "text", "Alex Chen")]


def test_ingested_note_is_already_modeled_for_index_vault(vault_svc):
    svc, _ = vault_svc
    out = ingest(svc, note_payload("Meeting.md", "Root meeting notes."))
    assert "warnings" not in out
    indexed = svc.knowledge.index_vault()
    assert indexed["already_modeled"] == ["Meeting.md"] and indexed["added"] == 1
    assert stored(svc) == {
        ("note", "Meeting.md"): ["Root meeting notes."],
        ("vault_note", "Archive/Meeting.md"): ["Old meeting notes."],
    }


def test_same_name_notes_keep_their_own_passages(vault_svc):
    svc, _ = vault_svc
    first = ingest(svc, note_payload("Meeting.md", "Root meeting notes."))
    second = ingest(svc, note_payload("Archive/Meeting.md", "Old meeting notes."))
    assert second["document_status"] == "created" and second["source_id"] != first["source_id"]
    want = {("note", "Meeting.md"): ["Root meeting notes."], ("note", "Archive/Meeting.md"): ["Old meeting notes."]}
    assert stored(svc) == want
    # Each one is still recognized when it comes again, and a revision replaces only its own passages.
    assert ingest(svc, note_payload("Archive/Meeting.md", "Old meeting notes."))["document_status"] == "unchanged"
    revised = ingest(svc, note_payload("Meeting.md", "Root notes, edited."))
    assert revised["document_status"] == "updated" and revised["source_id"] == first["source_id"]
    assert stored(svc) == {**want, ("note", "Meeting.md"): ["Root notes, edited."]}


@pytest.mark.parametrize("linked", [True, False])
def test_same_name_note_leaves_the_indexed_one_alone(vault_svc, linked):
    """index_vault skips a note whose hash it knows, so passages deleted here would never come back."""
    svc, _ = vault_svc
    svc.knowledge.index_vault()
    ingest(svc, note_payload("Meeting.md", "Root meeting notes.", linked=linked))
    svc.knowledge.index_vault()
    after = stored(svc)
    assert after[("vault_note", "Archive/Meeting.md")] == ["Old meeting notes."]
    assert sum(texts.count("Root meeting notes.") for texts in after.values()) == (1 if linked else 2)


def test_missing_note_is_saved_without_its_link_and_says_so(vault_svc):
    svc, vault = vault_svc
    payload = note_payload("Elsewhere/Plan.md", "Ship in May.")
    out = ingest(svc, payload)
    assert out["records"]["Note"]["inserted"] == 1
    assert len(out["warnings"]) == 1
    assert "Elsewhere/Plan.md" in out["warnings"][0] and "AUTO_ONTOLOGY_VAULT" in out["warnings"][0]
    assert stored(svc) == {("note", None): ["Ship in May."]}

    # Once the vault has the note, sending the same output again links it, though its text did not change.
    (vault / "Elsewhere").mkdir()
    (vault / "Elsewhere" / "Plan.md").write_text("# Plan\nShip in May.\n", encoding="utf-8")
    again = ingest(svc, payload)
    assert again["document_status"] == "unchanged" and "warnings" not in again
    assert stored(svc) == {("note", "Elsewhere/Plan.md"): ["Ship in May."]}


def test_moved_note_keeps_its_source(vault_svc):
    svc, vault = vault_svc
    first = ingest(svc, note_payload("Meeting.md", "Root meeting notes."))
    (vault / "2026").mkdir()
    (vault / "Meeting.md").rename(vault / "2026" / "Meeting.md")
    moved = ingest(svc, note_payload("2026/Meeting.md", "Root meeting notes."))
    assert moved["source_id"] == first["source_id"]
    assert stored(svc) == {("note", "2026/Meeting.md"): ["Root meeting notes."]}


def test_long_note_is_saved_in_several_calls(vault_svc):
    svc, _ = vault_svc
    texts = [f"Part {i}." for i in range(250)]
    assert ingest(svc, note_payload("Meeting.md", *texts))["passages_count"] == 250
    assert stored(svc)[("note", "Meeting.md")] == texts
    assert ingest(svc, note_payload("Meeting.md", *texts[:205]))["document_status"] == "updated"
    assert stored(svc)[("note", "Meeting.md")] == texts[:205]


def test_refused_revision_of_a_long_note_keeps_the_earlier_passages(vault_svc):
    svc, _ = vault_svc
    source = {"title": "Handbook", "kind": "text"}
    ingest_document_revision(svc, source, [{"text": "Version one."}])
    with pytest.raises(KnowledgeError, match="5000"):
        ingest_document_revision(svc, source, [{"text": "x" * 5001}])
    assert stored(svc) == {("text", None): ["Version one."]}


def _typed(name: str, constraints: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "source": {"title": f"{name}.sql", "kind": "structured"},
        "entities": [{
            "name": name, "table": f"{name.lower()}s", "keys": ["name"],
            "columns": [{"name": "name", "type": "text", "key": True}, {"name": "created_at", "type": "text"}],
            "ontology": {"constraints": constraints},
        }],
        "records": [{"entity": name, "records": [{"name": "a", "created_at": "2024-03-01"}]}],
    }


def test_partition_key_is_kept_but_not_audited_as_a_rule(settings):
    svc = OntologyService(settings)
    key = {"kind": "partition_key", "target": "Event", "params": {"properties": ["created_at"]}}
    count = {"kind": "relation_count", "target": "Event", "params": {"relation": "HAS_CUSTOMER", "min": 1}}
    assert ingest(svc, _typed("Event", [key]))["rule_audit"]["stored_only_rules"] == []
    audit = ingest(svc, _typed("Event", [count, key]))["rule_audit"]
    assert [r["value"] for r in audit["stored_only_rules"]] == [[count]]
    # The export still hands it back to `extract --schema`.
    doc = json.loads(svc.export_ontology("knowledge", "json")["document"])
    event = next(t for t in doc["terms"] if t["name"] == "Event")
    assert event["ontology"]["constraints"] == [count, key]


def test_relation_rules_survive_ingest_and_export(settings):
    svc = OntologyService(settings)
    rules = [
        {"kind": "inverse_of", "target": "CHILD_OF", "params": {"relation": "PARENT_OF"}},
        {"kind": "symmetric", "target": "KNOWS"},
        {"kind": "transitive", "target": "ANCESTOR_OF"},
    ]
    audit = ingest(svc, _typed("Person", rules))["rule_audit"]
    assert [r["value"] for r in audit["stored_only_rules"]] == [rules]
    doc = json.loads(svc.export_ontology("knowledge", "json")["document"])
    assert next(t for t in doc["terms"] if t["name"] == "Person")["ontology"]["constraints"] == rules


def test_readme_names_the_new_inputs_and_the_note_command():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    pair = readme[readme.index("**Pair it with [Ontology Anything]"):readme.index("**Connect groups with [Meta Ontology Lean]")]
    for name in ("Parquet", "Avro", "Arrow", "dBase", "Shapefile", "SPSS", "Stata", "GraphML", "GEXF", "TriG", "server logs", "Obsidian notes"):
        assert name in pair, name
    assert "--offline -f auto_ontology_mcp --vault-root ~/vault" in pair
    assert "https://github.com/gogoymh/ontology-anything/blob/main/docs/inputs.md" in pair


async def test_store_loss_warnings_reach_the_ingest_reply(settings):
    loss = [
        "auto_ontology_mcp: the store keeps no constraints (1): asymmetric LOCATED_IN",
        "auto_ontology_mcp: the store keeps no saved queries (1): Order.large_orders (sql_attribute) 9f2c41d0",
    ]
    payload = {**DOCUMENTED, "meta": {**DOCUMENTED["meta"], "warnings": [loss[0], "jsonl: 2 broken or cut-off lines skipped (line 3, 9)", loss[1]]}}
    svc = OntologyService(settings)
    async with Client(build_server(settings, svc)) as client:
        out = (await client.call_tool("ingest_ontology_anything", {"payload": json.dumps(payload)})).data
        assert out["warnings"] == loss
        odd = {**DOCUMENTED, "meta": "not an object", "source": {"title": "Other note", "kind": "text"}}
        out = (await client.call_tool("ingest_ontology_anything", {"payload": json.dumps(odd)})).data
        assert "warnings" not in out and out["records"]["Person"]


def test_new_relation_rules_survive_ingest_and_export(settings):
    svc = OntologyService(settings)
    rules = [
        {"kind": "reflexive", "target": "SAME_AS_SELF"},
        {"kind": "irreflexive", "target": "PARENT_OF"},
        {"kind": "asymmetric", "target": "MANAGES"},
        {"kind": "property_chain", "target": "GRANDPARENT_OF", "params": {"chain": ["PARENT_OF", "PARENT_OF"]}},
        {"kind": "relation_type", "target": "PARENT_OF", "params": {
            "iri": "http://example.org/parentOf", "same_as": ["http://schema.org/parent"],
            "subclass_of": ["RELATED_TO"], "disjoint_with": ["CHILD_OF"],
        }},
    ]
    audit = ingest(svc, _typed("Person", rules))["rule_audit"]
    assert [r["value"] for r in audit["stored_only_rules"]] == [rules]
    doc = json.loads(svc.export_ontology("knowledge", "json")["document"])
    assert next(t for t in doc["terms"] if t["name"] == "Person")["ontology"]["constraints"] == rules


async def test_plural_tables_and_inferred_temporal_columns_load_through_the_tool(settings):
    payload = {
        "source": {"title": "library.csv", "kind": "structured"},
        "entities": [
            {"name": "Branch", "table": "branches", "keys": ["name"],
             "columns": [{"name": "name", "type": "text", "key": True}]},
            {"name": "Copy", "table": "copies", "keys": ["code"],
             "columns": [{"name": "code", "type": "text", "key": True}, {"name": "branch_id", "type": "ref:Branch"}]},
            {"name": "Loan", "table": "loans", "keys": ["code"],
             "columns": [
                 {"name": "code", "type": "text", "key": True}, {"name": "copy_id", "type": "ref:Copy"},
                 {"name": "loan_date", "type": "date"}, {"name": "checked_at", "type": "datetime"},
             ]},
        ],
        "records": [
            {"entity": "Branch", "records": [{"name": "Main"}]},
            {"entity": "Copy", "records": [{"code": "C1", "branch_id": "Main"}]},
            {"entity": "Loan", "records": [
                {"code": "L1", "copy_id": "C1", "loan_date": "2026-03-15", "checked_at": "2026-03-15T09:30:00Z"},
                {"code": "L2", "copy_id": "C1", "loan_date": "2026-03-16", "checked_at": "2026-03-16 14:05"},
                {"code": "L3", "copy_id": "C1", "loan_date": "2026-03-17", "checked_at": "2026-03-17T08:00:00.250+09:00"},
                {"code": "L4", "copy_id": "C1", "loan_date": "2026-03-15", "checked_at": "2026-03-15"},
            ]},
        ],
    }
    svc = OntologyService(settings)
    async with Client(build_server(settings, svc)) as client:
        out = (await client.call_tool("ingest_ontology_anything", {"payload": json.dumps(payload)})).data
        assert {e: s["inserted"] for e, s in out["records"].items()} == {"Branch": 1, "Copy": 1, "Loan": 4}
        rows = (await client.call_tool("run_sql", {
            "sql": "SELECT l.code, l.loan_date, l.checked_at, c.code FROM loans l JOIN copies c ON c.id = l.copy_id "
                   "JOIN branches b ON b.id = c.branch_id WHERE b.name = 'Main' ORDER BY l.code",
            "datasource": "knowledge",
        })).data
    # A datetime column (times mixed with bare dates) stores a bare date as midnight; a date column keeps it.
    assert rows["rows"] == [
        ["L1", "2026-03-15", "2026-03-15T09:30:00+00:00", "C1"],
        ["L2", "2026-03-16", "2026-03-16T14:05:00", "C1"],
        ["L3", "2026-03-17", "2026-03-17T08:00:00+09:00", "C1"],
        ["L4", "2026-03-15", "2026-03-15T00:00:00", "C1"],
    ]


def test_trilogy_guide_names_the_new_relation_rules_and_warnings():
    guide = (ROOT / "docs" / "trilogy" / "README.md").read_text(encoding="utf-8")
    for word in ("reflexive", "irreflexive", "asymmetric", "property_chain", "relation_type", "the store keeps no"):
        assert word in guide, word
