"""export_ontology's document has a shipped JSON Schema, and every export passes it (AOM-304).

The document (format auto-ontology-mcp/v1) is the contract between the Ontology Trilogy
repositories. These tests check the committed schema file itself with the jsonschema package, not
the Pydantic definition it was generated from, so what ships is what is tested.
"""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from importlib import resources
from pathlib import Path
from typing import Any, Callable

import jsonschema
import pytest
import yaml

from auto_ontology_mcp import export_format
from auto_ontology_mcp.errors import OntologyError
from auto_ontology_mcp.service import OntologyService

REPO = Path(__file__).resolve().parents[1]
SCHEMA_PATH = REPO / "src" / "auto_ontology_mcp" / "schemas" / "export_ontology.v1.schema.json"
FIXTURES = REPO / "tests" / "data" / "trilogy"


def _schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _validator() -> jsonschema.Draft202012Validator:
    schema = _schema()
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


def _load(text: str, fmt: str) -> dict[str, Any]:
    return yaml.safe_load(text) if fmt == "yaml" else json.loads(text)


def _service(home: Path) -> OntologyService:
    from auto_ontology_mcp.config import Settings

    base = Settings.from_env()
    return OntologyService(replace(base, home=home, store_path=home / "ontology.db", token=None, vault=None, semantic_search=False))


# ------------------------------------------------------------------ store states
def _relational(svc: OntologyService) -> None:
    """Modeled demo plus SQL attributes, a glossary, an example query and every relationship status."""
    svc.save_sql_attribute("Order Line", "Total Revenue", "SUM(order_lines.line_total)", "All line revenue.", "measure", status="certified")
    svc.save_sql_attribute("Order", "Online Orders", "orders.channel = 'online'", None, "filter")
    svc.update_term("Order Line", status="certified", column_updates=[{"column": "quantity", "add_synonyms": ["Units"]}])
    svc.save_glossary([{"name": "AOV", "definition": "Average order value: revenue divided by orders."}])
    svc.save_example_query("How many orders are there?", "SELECT COUNT(*) FROM orders", "A plain count.")
    svc.set_relationship("add", source="customers.billing_city_id", target="cities.city_id", role="billing", description="Billing address.")
    svc.set_relationship("reject", source="product_tags.tag_id", target="tags.tag_id")


def _knowledge(svc: OntologyService) -> None:
    """Entities with spec and ontology rules, a concept with body and relations, current and retired rows."""
    k = svc.knowledge
    k.define_entity("Company", [{"name": "name", "type": "text", "required": True}, {"name": "ceo", "type": "text"}], keys=["name"])
    k.define_entity(
        "Person",
        [
            {"name": "name", "type": "text", "required": True},
            {"name": "email", "type": "text", "unit": "address", "cardinality": {"min": 1, "max": 1}, "enum_values": ["a@x.io"]},
            {"name": "employer", "type": "ref:Company", "same_as": "http://www.w3.org/ns/org#memberOf"},
        ],
        description="A human being.",
        keys=["email"],
        ontology={"subclass_of": "Agent", "key": ["email"], "constraints": ["an email is unique"]},
    )
    k.save_concept("Revenue", "Money earned from sales.", body="## Notes\nCounted when paid.", synonyms=["Sales"],
                   relations=[{"relation": "part_of", "target": "Income", "description": "Revenue adds to income."}],
                   ontology={"unit": "USD", "cardinality": {"min": 0}})
    old = k.add_records("Company", [{"name": "Acme", "ceo": "Alice"}])["inserted"][0]
    k.edit_records("Company", "supersede", [old], values={"ceo": "Bob", "valid_from": "2025-01-01"})
    gamma = k.add_records("Company", [{"name": "Gamma"}])["inserted"][0]
    k.edit_records("Company", "retract", [gamma], values={"reason": "duplicate", "valid_until": "2026-01-31"})
    k.add_records("Person", [{"name": "Dana", "email": "a@x.io", "employer": "Acme"}])


# (label, datasource, export keyword arguments)
EXPORTS: list[tuple[str, str, dict[str, Any]]] = [
    ("relational", "demo", {}),
    ("knowledge", "knowledge", {}),
    ("known-entities", "knowledge", {"known_entities": True}),
    ("known-entities-truncated", "knowledge", {"known_entities": True, "known_entities_limit": 1}),
    ("records", "knowledge", {"records": True}),
    ("records-and-known", "knowledge", {"records": True, "known_entities": True}),
]


@pytest.fixture()
def populated(modeled: OntologyService) -> OntologyService:
    _relational(modeled)
    _knowledge(modeled)
    return modeled


# ------------------------------------------------------------------ tests
def test_committed_schema_is_up_to_date():
    assert SCHEMA_PATH.read_text(encoding="utf-8") == export_format.render_schema(), (
        "the committed schema is stale; run: uv run python scripts/gen_export_schema.py"
    )
    schema = _schema()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["$id"] and schema["title"]


@pytest.mark.parametrize("fmt", ["yaml", "json"])
def test_every_export_passes_the_schema(populated, fmt, tmp_path):
    validator = _validator()
    seen: dict[str, dict[str, Any]] = {}
    for label, ds, kwargs in EXPORTS:
        doc = _load(populated.export_ontology(ds, fmt, **kwargs)["document"], fmt)
        errors = [f"{'/'.join(map(str, e.absolute_path))}: {e.message}" for e in validator.iter_errors(doc)]
        assert not errors, (label, errors[:5])
        seen[label] = doc
    # An empty store's export passes too.
    empty = _service(tmp_path / "empty")
    empty.knowledge.ds()
    validator.validate(_load(empty.export_ontology("knowledge", fmt)["document"], fmt))

    # The states really cover what the schema describes, so a pass is not vacuous.
    rel = seen["relational"]
    assert rel["tables"] and rel["glossary"] and rel["example_queries"]
    assert {r["status"] for r in rel["relationships"]} >= {"accepted", "rejected"}
    assert any(t["sql_attributes"] for t in rel["terms"])
    assert any(c.get("synonyms") for t in rel["terms"] for c in t["columns"])
    know = {t["name"]: t for t in seen["knowledge"]["terms"]}
    assert know["Person"]["spec"]["columns"] and know["Person"]["ontology"]
    assert know["Revenue"]["kind"] == "concept" and know["Revenue"]["body"]
    assert seen["knowledge"]["term_relations"]
    assert seen["known-entities"]["known_entities"] and seen["known-entities"]["retired_entities"]
    assert seen["known-entities-truncated"]["known_entities_truncated"]["total"] > 1
    assert seen["records"]["records"]["Company"]
    assert "records" not in seen["knowledge"] and "known_entities" not in seen["knowledge"]


def _fixture_documents() -> list[Path]:
    out = []
    for path in sorted([*REPO.glob("tests/**/*.json"), *REPO.glob("tests/**/*.yaml"), *REPO.glob("docs/**/*.json"),
                        *REPO.glob("docs/**/*.yaml"), *REPO.glob("benchmarks/**/*.json")]):
        text = path.read_text(encoding="utf-8", errors="replace")
        if export_format.FORMAT in text:
            doc = _load(text, "json" if path.suffix == ".json" else "yaml")
            if isinstance(doc, dict) and doc.get("format") == export_format.FORMAT:
                out.append(path)
    return out


def test_existing_fixture_documents_pass():
    paths = _fixture_documents()
    names = {p.name for p in paths}
    assert {"export_ontology.v1.relational.json", "export_ontology.v1.knowledge.yaml"} <= names, names
    validator = _validator()
    for path in paths:
        doc = _load(path.read_text(encoding="utf-8"), "json" if path.suffix == ".json" else "yaml")
        errors = [f"{'/'.join(map(str, e.absolute_path))}: {e.message}" for e in validator.iter_errors(doc)]
        assert not errors, (path.name, errors[:5])


# Each mutation breaks one top-level section: a missing required key or a wrong type. In a path,
# "sql" and "spec" after "terms" stand for a term that has SQL attributes, or a spec with rules.
def _parent(doc: dict, path: tuple[Any, ...]) -> Any:
    node: Any = doc
    for i, p in enumerate(path[:-1]):
        if i == 1 and path[0] == "terms" and p in ("sql", "spec"):
            p = next(j for j, t in enumerate(doc["terms"]) if (t["sql_attributes"] if p == "sql" else t.get("spec") and t.get("ontology")))
        node = node[p]
    return node


def _drop(*path: Any) -> Callable[[dict], None]:
    return lambda doc: _parent(doc, path).__delitem__(path[-1])


def _set(value: Any, *path: Any) -> Callable[[dict], None]:
    return lambda doc: _parent(doc, path).__setitem__(path[-1], value)


BROKEN: dict[str, Callable[[dict], None]] = {
    "format missing": _drop("format"),
    "format wrong version": _set("auto-ontology-mcp/v2", "format"),
    "exported_at a number": _set(20261221, "exported_at"),
    "datasource missing": _drop("datasource"),
    "datasource name missing": _drop("datasource", "name"),
    "tables an object": _set({}, "tables"),
    "table without table": _drop("tables", 0, "table"),
    "table primary_key text": _set("id", "tables", 0, "primary_key"),
    "relationships missing": _drop("relationships"),
    "relationship without source": _drop("relationships", 0, "source"),
    "relationship status unknown": _set("maybe", "relationships", 0, "status"),
    "relationship is_default text": _set("yes", "relationships", 0, "is_default"),
    "terms missing": _drop("terms"),
    "term without name": _drop("terms", 0, "name"),
    "term status unknown": _set("approved", "terms", 0, "status"),
    "term synonyms text": _set("Sales Rep", "terms", 0, "synonyms"),
    "term column without column": _drop("terms", 0, "columns", 0, "column"),
    "sql_attribute without expression": _drop("terms", "sql", "sql_attributes", 0, "expression"),
    "sql_attribute kind unknown": _set("metric", "terms", "sql", "sql_attributes", 0, "kind"),
    "spec without table": _drop("terms", "spec", "spec", "table"),
    "spec column without type": _drop("terms", "spec", "spec", "columns", 0, "type"),
    "ontology cardinality text": _set("one", "terms", "spec", "ontology", "cardinality"),
    "body a list": _set(["x"], "terms", "spec", "body"),
    "glossary missing": _drop("glossary"),
    "glossary without definition": _drop("glossary", 0, "definition"),
    "example_queries missing": _drop("example_queries"),
    "example without sql": _drop("example_queries", 0, "sql"),
    "term_relations missing": _drop("term_relations"),
    "term_relation without target": _drop("term_relations", 0, "target"),
    "known_entities an object": _set({}, "known_entities"),
    "known entity without type": _drop("known_entities", 0, "type"),
    "retired entity status unknown": _set("deleted", "retired_entities", 0, "status"),
    "known_entities_truncated without total": _drop("known_entities_truncated", "total"),
    "records a list": _set([], "records"),
    "record without _status": _drop("records", "Company", 0, "_status"),
    "records_truncated limit text": _set("ten", "records_truncated", "limit"),
}


def _full_document() -> dict[str, Any]:
    """The committed fixtures merged into one document that has every optional section."""
    rel = json.loads((FIXTURES / "export_ontology.v1.relational.json").read_text(encoding="utf-8"))
    know = yaml.safe_load((FIXTURES / "export_ontology.v1.knowledge.yaml").read_text(encoding="utf-8"))
    doc = copy.deepcopy(rel)
    doc["terms"] = rel["terms"] + know["terms"]
    doc["term_relations"] = know["term_relations"]
    for key in ("known_entities", "retired_entities", "records"):
        doc[key] = know[key]
    doc["known_entities_truncated"] = {"limit": 1, "listed": 1, "total": 3}
    doc["records_truncated"] = {"limit": 1, "listed": 1, "total": 3}
    return doc


@pytest.mark.parametrize("case", list(BROKEN))
def test_schema_rejects_broken_documents(case):
    validator = _validator()
    doc = _full_document()
    validator.validate(doc)  # the unbroken document passes
    BROKEN[case](doc)
    assert not validator.is_valid(doc), case
    assert export_format.problems(doc), case  # the import-side validator agrees


def test_schema_rejects_each_top_level_section():
    """Every top-level key of the document has at least one broken variant above."""
    keys = set(_schema()["properties"])
    covered = {k for k in keys if any(case.startswith(k) or case.split()[0] in _ALIASES.get(k, ()) for case in BROKEN)}
    assert covered == keys, keys - covered


_ALIASES = {
    "relationships": ("relationship",), "terms": ("term", "sql_attribute", "spec", "ontology", "body"),
    "example_queries": ("example",), "term_relations": ("term_relation",), "known_entities": ("known",),
    "retired_entities": ("retired",), "records": ("record",), "tables": ("table",),
}


def test_import_reports_the_path_of_a_broken_document(modeled, tmp_path):
    doc = json.loads(modeled.export_ontology("demo", "json")["document"])
    i = next(i for i, t in enumerate(doc["terms"]) if t["name"] == "Order")
    del doc["relationships"][0]["source"]
    doc["terms"][i]["columns"] = "order_id"
    with pytest.raises(OntologyError) as caught:
        modeled.import_ontology(json.dumps(doc), "demo")
    assert not isinstance(caught.value, KeyError)
    message = str(caught.value)
    assert "relationships[0].source: Field required" in message
    assert f"terms[{i}].columns" in message

    know = _service(tmp_path / "k")
    know.knowledge.ds()
    broken = {"format": export_format.FORMAT, "exported_at": "2026-01-01T00:00:00+00:00",
              "datasource": {"name": "knowledge", "dialect": "sqlite", "url": None, "description": None},
              "tables": [], "relationships": [], "glossary": [], "example_queries": [], "term_relations": [{"source": "A"}],
              "terms": [{"name": "Thing", "table": None, "status": "draft", "description": None, "synonyms": [],
                         "columns": [], "sql_attributes": [], "spec": {"columns": []}}]}
    for text in (yaml.safe_dump(broken), json.dumps(broken)):
        with pytest.raises(OntologyError, match=r"terms\[0\]\.spec\.table: Field required") as caught:
            know.import_ontology(text, "knowledge")
        assert "term_relations[0].relation" in str(caught.value)
    assert "Thing" not in {t["name"] for t in know.store.terms(know.ds("knowledge")["id"])}, "nothing is imported from a broken document"


def _comparable(doc: dict) -> dict[str, Any]:
    terms = {
        t["name"]: {k: t.get(k) for k in ("table", "status", "description", "synonyms", "columns", "kind", "body", "spec", "ontology")}
        for t in doc["terms"]
    }
    sql_attributes = {t["name"]: t["sql_attributes"] for t in doc["terms"]}
    relationships = sorted(
        (r["source"], r["target"], r["status"], r.get("role"), r["is_default"], r.get("description")) for r in doc["relationships"]
    )
    return {"terms": terms, "sql_attributes": sql_attributes, "relationships": relationships,
            "term_relations": doc["term_relations"], "glossary": doc["glossary"], "example_queries": doc["example_queries"]}


def test_export_import_round_trip_still_works(populated, settings, demo_path, demo_templates, tmp_path):
    validator = _validator()
    # Relational: into a freshly scanned store with no Terms yet.
    exported = populated.export_ontology("demo", "yaml")["document"]
    validator.validate(yaml.safe_load(exported))
    fresh = demo_templates.open_store("svc", replace(settings, home=tmp_path / "fresh", store_path=tmp_path / "fresh" / "o.db"), demo_path)
    assert not fresh.store.terms(fresh.ds("demo")["id"])
    report = fresh.import_ontology(exported, "demo")
    assert not report["skipped"], report
    again = fresh.export_ontology("demo", "yaml")["document"]
    validator.validate(yaml.safe_load(again))
    before, after = _comparable(yaml.safe_load(exported)), _comparable(yaml.safe_load(again))
    assert after == before
    assert any(before["sql_attributes"].values()) and before["relationships"]

    # Knowledge: into an empty store.
    exported = populated.export_ontology("knowledge", "json")["document"]
    validator.validate(json.loads(exported))
    other = _service(tmp_path / "other")
    other.knowledge.ds()
    report = other.import_ontology(exported, "knowledge")
    assert not report["skipped"], report
    again = other.export_ontology("knowledge", "json")["document"]
    validator.validate(json.loads(again))
    assert _comparable(json.loads(again)) == _comparable(json.loads(exported))


def test_schema_ships_in_the_package():
    text = resources.files("auto_ontology_mcp").joinpath("schemas", "export_ontology.v1.schema.json").read_text(encoding="utf-8")
    shipped = json.loads(text)
    assert shipped == _schema() == export_format.shipped_schema()
    assert shipped["$id"] == export_format.SCHEMA_ID
    jsonschema.Draft202012Validator.check_schema(shipped)


# ------------------------------------------------------- import keeps reading older, sparse v1 documents
def test_sparse_v1_document_still_imports(tmp_path):
    """A v1 document with only the keys import_ontology reads imported before the schema; it still does."""
    know = _service(tmp_path / "k")
    know.knowledge.ds()
    sparse = {"format": export_format.FORMAT, "terms": [{"name": "Thing", "description": "Anything at all."}]}
    out = know.import_ontology(json.dumps(sparse), "knowledge")
    assert out["imported"]["terms"] == 1 and out["skipped"] == []
    assert "Thing" in {t["name"] for t in know.store.terms(know.ds("knowledge")["id"])}
    # The shipped schema still describes a full export: the same document does not pass it.
    assert not _validator().is_valid(sparse)


def test_ref_without_target_reports_column_path(tmp_path):
    know = _service(tmp_path / "k")
    know.knowledge.ds()
    doc = {"format": export_format.FORMAT, "terms": [{
        "name": "Loan", "spec": {"table": "loans", "columns": [{"name": "code", "type": "text"}, {"name": "copy", "type": "ref"}]},
    }]}
    with pytest.raises(OntologyError, match=r"terms\[0\]\.spec\.columns\[1\]\.ref: ") as caught:
        know.import_ontology(json.dumps(doc), "knowledge")
    assert not isinstance(caught.value, KeyError)


def test_schema_rejects_non_array_record_history():
    doc = _full_document()
    rec = next(r for r in doc["records"]["Company"] if r.get("_value_history"))
    rec["_value_history"] = json.dumps(rec["_value_history"])
    assert not _validator().is_valid(doc)
    assert export_format.problems(doc)
