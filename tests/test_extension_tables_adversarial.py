"""Counterexamples to extension-table linking found after AOM-170 (mission 131).

A real view has no declared key, a view can name its source by schema, and a warehouse schema
(``dw``) can hold the base table next to its derived copies.
"""

from __future__ import annotations

import sqlite3

from auto_ontology_mcp import inference
from auto_ontology_mcp.service import OntologyService


def _table(name, schema="", **extra):
    return {"id": f"tbl_{schema}_{name}", "name": name, "pk": ["id"], "schema_name": schema, **extra}


def test_real_sqlite_view_over_base_table_links_one_way_on_scan(settings, tmp_path):
    db = tmp_path / "view.sqlite"
    with sqlite3.connect(db) as con:
        con.executescript(
            "CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT);"
            "CREATE VIEW v_customer AS SELECT id, name FROM customers;"
        )
        con.executemany("INSERT INTO customers VALUES (?, ?)", [(i, f"c{i}") for i in range(1, 41)])
    con.close()
    svc = OntologyService(settings)
    svc.add_datasource("v", f"sqlite:///{db}")
    view = svc.describe_table("v_customer", "v")
    assert view["primary_key"] == ["id"] and view["primary_key_inferred"]
    rels = {(r["source"], r["target"]): r for r in svc.list_relationships(status="all")["relationships"]}
    assert rels[("v_customer.id", "customers.id")]["status"] == "accepted"
    assert not any(source.startswith("customers.") for source, _ in rels)


def test_a_stored_unique_flag_of_1_infers_a_primary_key():
    columns = [{"name": "id", "is_unique": 1, "null_fraction": 0.0}, {"name": "name", "is_unique": 0}]
    assert inference.infer_primary_key({"name": "v_customer"}, columns) == ["id"]
    assert inference.infer_primary_key({"name": "v_customer"}, [{"name": "id", "is_unique": 0}]) == []


def test_view_with_schema_qualified_source_disambiguates_same_named_base_tables():
    crm = _table("customers", "crm")
    sales = _table("customers", "sales")
    view = _table("v_customer", "analytics", table_type="view", view_sources=[["crm", "customers"]])
    parents = inference.extension_parents([crm, sales, view])
    assert parents[view["id"]][0] == crm["id"]
    # Without a schema in the reference both base tables match, which stays ambiguous.
    loose = _table("v_customer", "analytics", table_type="view", view_sources=[["", "customers"]])
    assert loose["id"] not in inference.extension_parents([crm, sales, loose])


def test_dim_table_and_base_table_in_same_dw_schema_still_link_one_way():
    base = _table("customers", "dw")
    dim = _table("dim_customer", "dw")
    parents = inference.extension_parents([base, dim])
    assert parents == {dim["id"]: (base["id"], "dim_customer is a derived copy of customers (same entity key)")}
    # A plain base table elsewhere still outranks the dw copy, which then extends it too.
    public = _table("customers")
    parents = inference.extension_parents([public, base, dim])
    assert parents[base["id"]][0] == public["id"] and parents[dim["id"]][0] == public["id"]
    assert public["id"] not in parents
