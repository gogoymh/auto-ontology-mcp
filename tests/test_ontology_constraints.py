"""Ontology constraints survive the III -> I trip: saved once, exported by export_ontology unchanged.

Ontology Anything reads export_ontology back with `extract --schema`; a rule it extracted
(subclass_of, cardinality, ...) and this server dropped would be gone from the next extraction.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
import yaml
from fastmcp import Client
from fastmcp.exceptions import ToolError

from auto_ontology_mcp.errors import KnowledgeError
from auto_ontology_mcp.server import build_server
from auto_ontology_mcp.service import OntologyService

TYPE_RULES = {
    "subclass_of": "Agent",
    "disjoint_with": ["Organization", "Place"],
    "cardinality": {"min": 0, "max": None},
    "enum": ["Alice", "Bob"],
    "key": ["email"],
    "unit": "person",
    "constraints": [{"pattern": "^[^@]+@[^@]+$", "on": "email"}, "an email is unique"],
    "iri": "https://schema.org/Person",
    "same_as": ["http://xmlns.com/foaf/0.1/Person"],
}
COLUMN_RULES = {
    "subclass_of": "contactPoint",
    "disjoint_with": "name",
    "cardinality": {"min": 1, "max": 1},
    "enum": ["a@x.io", "b@x.io"],
    "key": True,
    "unit": "address",
    "constraints": {"pattern": "^[^@]+@[^@]+$"},
    "iri": "https://schema.org/email",
    "same_as": "http://xmlns.com/foaf/0.1/mbox",
}
RELATION_RULES = {
    "subclass_of": "affiliation",
    "disjoint_with": ["founder"],
    "cardinality": {"min": 0, "max": 3},
    "iri": "https://schema.org/worksFor",
    "same_as": ["http://www.w3.org/ns/org#memberOf"],
    "constraints": ["target must be an active company"],
}
CONCEPT_RULES = {
    "subclass_of": ["Measure"],
    "disjoint_with": ["Cost"],
    "cardinality": {"min": 1},
    "enum": ["monthly", "yearly"],
    "key": "period",
    "unit": "USD",
    "constraints": "never negative",
    "iri": "https://example.com/onto#Revenue",
    "same_as": ["https://www.wikidata.org/wiki/Q850210"],
}
ALL_KEYS = {"subclass_of", "disjoint_with", "cardinality", "enum", "key", "unit", "constraints", "iri", "same_as"}


def _model(svc: OntologyService) -> None:
    svc.knowledge.define_entity("Company", [{"name": "name", "type": "text"}], keys=["name"])
    svc.knowledge.define_entity(
        "Person",
        [
            {"name": "name", "type": "text", "required": True},
            {"name": "email", "type": "text", **COLUMN_RULES},
            {"name": "employer", "type": "ref:Company", **RELATION_RULES},
        ],
        description="A human being.",
        keys=["email"],
        ontology=TYPE_RULES,
    )
    svc.knowledge.save_concept("Revenue", "Money earned from sales.", ontology=CONCEPT_RULES)


def _terms(doc: dict) -> dict[str, dict]:
    return {t["name"]: t for t in doc["terms"]}


def _columns(term: dict) -> dict[str, dict]:
    return {c["name"]: c for c in term["spec"]["columns"]}


def _assert_lossless(doc: dict) -> None:
    terms = _terms(doc)
    assert terms["Person"]["ontology"] == TYPE_RULES
    assert terms["Revenue"]["ontology"] == CONCEPT_RULES
    cols = _columns(terms["Person"])
    assert {k: cols["email"][k] for k in ALL_KEYS} == COLUMN_RULES
    assert {k: cols["employer_id"][k] for k in RELATION_RULES} == RELATION_RULES
    assert cols["employer_id"]["ref"] == "Company"
    assert "ontology" not in terms["Company"], "a type without rules gets no empty block"


@pytest.mark.parametrize("fmt", ["yaml", "json"])
def test_every_rule_is_exported_unchanged(settings, fmt):
    svc = OntologyService(settings)
    _model(svc)
    out = svc.export_ontology("knowledge", fmt)
    doc = yaml.safe_load(out["document"]) if fmt == "yaml" else json.loads(out["document"])
    _assert_lossless(doc)


def test_rules_survive_a_restart_and_an_import_into_a_new_store(settings, tmp_path):
    _model(OntologyService(settings))
    reopened = OntologyService(settings)  # read back from disk, not from memory
    document = reopened.export_ontology("knowledge", "yaml")["document"]
    _assert_lossless(yaml.safe_load(document))

    other_home = tmp_path / "other"
    other = OntologyService(replace(settings, home=other_home, store_path=other_home / "ontology.db"))
    other.knowledge.ds()
    report = other.import_ontology(document, "knowledge")
    assert report["skipped"] == [], report
    again = yaml.safe_load(other.export_ontology("knowledge", "yaml")["document"])
    _assert_lossless(again)


def test_updates_merge_and_empty_values_remove_a_rule(settings):
    svc = OntologyService(settings)
    _model(svc)
    svc.knowledge.define_entity("Person", [{"name": "email", "unit": ""}], ontology={"unit": "", "iri": "https://example.com/Person"})
    svc.knowledge.save_concept("Revenue", append_body="More.", ontology={"enum": []})
    terms = _terms(yaml.safe_load(svc.export_ontology("knowledge")["document"]))
    assert "unit" not in terms["Person"]["ontology"]
    assert terms["Person"]["ontology"]["iri"] == "https://example.com/Person"
    assert terms["Person"]["ontology"]["subclass_of"] == "Agent", "a rule left out stays"
    assert "unit" not in _columns(terms["Person"])["email"]
    assert _columns(terms["Person"])["email"]["cardinality"] == {"min": 1, "max": 1}
    assert "enum" not in terms["Revenue"]["ontology"]
    # Calls without rules (every existing caller) change nothing.
    svc.knowledge.define_entity("Person", description="A human being, alive or not.")
    assert _terms(yaml.safe_load(svc.export_ontology("knowledge")["document"]))["Person"]["ontology"]["subclass_of"] == "Agent"


@pytest.mark.parametrize(
    "rules",
    [{"cardinality": {"min": 3, "max": 1}}, {"cardinality": {"min": -1}}, {"cardinality": {"least": 1}},
     {"subclass_of": 5}, {"enum": "a,b"}, {"key": 3}],
)
def test_bad_rules_are_refused_before_anything_is_written(settings, rules):
    svc = OntologyService(settings)
    with pytest.raises(KnowledgeError):
        svc.knowledge.define_entity("Thing", [{"name": "name"}], ontology=rules)
    with pytest.raises(KnowledgeError):
        svc.knowledge.define_entity("Thing", [{"name": "name", **rules}])
    with pytest.raises(KnowledgeError):
        svc.knowledge.save_concept("Idea", ontology=rules)
    assert svc.knowledge.ds() is None or not [t for t in svc.store.terms(svc.knowledge.ds()["id"]) if t["name"] in ("Thing", "Idea")]


async def test_rules_pass_through_the_mcp_tools(settings):
    async with Client(build_server(settings, OntologyService(settings))) as client:
        await client.call_tool("define_entity", {"name": "Company", "columns": [{"name": "name"}]})
        await client.call_tool("define_entity", {
            "name": "Person", "keys": ["email"], "ontology": TYPE_RULES, "description": "A human being.",
            "columns": [{"name": "name", "required": True}, {"name": "email", **COLUMN_RULES},
                        {"name": "employer", "type": "ref:Company", **RELATION_RULES}],
        })
        await client.call_tool("save_concept", {"name": "Revenue", "description": "Money earned from sales.", "ontology": CONCEPT_RULES})
        res = await client.call_tool("export_ontology", {"datasource": "knowledge", "format": "json"})
        _assert_lossless(json.loads(res.structured_content["document"]))
        with pytest.raises(ToolError, match="cardinality"):
            await client.call_tool("save_concept", {"name": "Bad", "ontology": {"cardinality": {"min": 2, "max": 1}}})


async def test_required_fields_of_existing_tools_are_unchanged(settings):
    async with Client(build_server(settings, OntologyService(settings))) as client:
        tools = {t.name: t.input_schema for t in await client.list_tools()}
    assert tools["define_entity"].get("required") == ["name"]
    assert tools["save_concept"].get("required") == ["name"]
    assert tools["export_ontology"].get("required", []) == []
    assert tools["import_ontology"].get("required") == ["document"]
    cols = tools["define_entity"]["properties"]["columns"]
    item = next(b for b in cols.get("anyOf", [cols]) if b.get("type") == "array")["items"]
    if "$ref" in item:
        item = tools["define_entity"]["$defs"][item["$ref"].rsplit("/", 1)[1]]
    assert item.get("required") == ["name"]
