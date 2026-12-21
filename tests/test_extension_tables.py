"""Extension tables: a table keyed by another table's entity references it, one way only (AOM-149).

``dim_customer``, ``customers_clean``, ``customer_profile`` or a view over ``customers`` hold the
same customer rows as ``customers``. Their key is a reference to the parent's key, not an entity of
their own: the reference runs from the extension to its parent and never back, and accepting it
removes the draft attributes the extension's key had.
"""

from __future__ import annotations

import sqlite3

from auto_ontology_mcp import inference
from auto_ontology_mcp.service import OntologyService


def _table(name, pk="id", schema="", **extra):
    return {"id": f"tbl_{schema}{name}", "name": name, "pk": [pk], "schema_name": schema, **extra}


def _parents(tables):
    by_id = {t["id"]: t["name"] for t in tables}
    return {by_id[child]: by_id[parent] for child, (parent, _) in inference.extension_parents(tables).items()}


def test_derived_names_views_and_staging_schemas_extend_their_base_table():
    tables = [
        _table("customers"),
        _table("dim_customer"),
        _table("customers_clean"),
        _table("CustomerDetails"),
        _table("customers", schema="staging"),
        _table("orders"),
        _table("order_items"),  # an entity of its own, not an extension of orders
        _table("fact_orders"),
    ]
    parents = _parents(tables)
    assert parents == {
        "dim_customer": "customers",
        "customers_clean": "customers",
        "CustomerDetails": "customers",
        "customers": "customers",  # staging.customers -> customers
        "fact_orders": "orders",
    }
    assert inference.extension_parents(tables)["tbl_stagingcustomers"][0] == "tbl_customers"


def test_two_base_tables_are_ambiguous_unless_a_view_names_its_source():
    tables = [
        _table("customer"),
        _table("customers", schema="crm"),
        _table("dim_customer"),
        _table("v_customer", table_type="view", view_sources=[["crm", "customers"]]),
    ]
    assert _parents(tables) == {"v_customer": "customers"}


def test_composite_keys_and_lone_derived_tables_are_left_alone():
    tables = [
        {"id": "tbl_a", "name": "customers", "pk": ["region", "id"], "schema_name": ""},
        _table("dim_customer"),
        _table("stg_product"),
    ]
    assert _parents(tables) == {}


def _schema(rows):
    tables, columns = [], {}
    for name, pk, cols in rows:
        table = _table(name, pk)
        tables.append(table)
        columns[table["id"]] = [
            {"id": f"col_{name}_{col}", "name": col, "data_type": "INTEGER", "table_id": table["id"]} for col in cols
        ]
    return tables, columns


def _pairs(tables, columns):
    candidates, _ = inference.candidate_pairs(tables, columns, set())
    return {(c.source["table"]["name"], c.target["table"]["name"]): c for c in candidates}


def test_bare_id_keys_of_an_extension_reference_the_parent_one_way():
    tables, columns = _schema([("customers", "id", ["id", "name"]), ("dim_customer", "id", ["id", "segment"])])
    pairs = _pairs(tables, columns)
    assert set(pairs) == {("dim_customer", "customers")}
    cand = pairs[("dim_customer", "customers")]
    assert cand.name_score == inference.EXTENSION_NAME_SCORE
    assert cand.extension_of == "customers"
    assert cand.reasons == ["dim_customer is a derived copy of customers (same entity key)"]


def test_same_named_keys_no_longer_accept_each_other():
    tables, columns = _schema(
        [
            ("customers", "customer_id", ["customer_id"]),
            ("customers_clean", "customer_id", ["customer_id"]),
            ("customer_scores", "customer_id", ["customer_id"]),
        ]
    )
    pairs = _pairs(tables, columns)
    # The extension points at its parent, and the parent never back at it.
    assert ("customers_clean", "customers") in pairs and ("customers", "customers_clean") not in pairs
    assert pairs[("customers_clean", "customers")].extension_of == "customers"
    # Two unrelated tables keyed by the same column stay proposals even with every value contained.
    for key in (("customers", "customer_scores"), ("customer_scores", "customers")):
        cand = pairs[key]
        cand.containment = 1.0
        assert cand.extension_of is None
        assert inference.decide(cand)[0] == "proposed"
    ext = pairs[("customers_clean", "customers")]
    ext.containment = 1.0
    assert inference.decide(ext)[0] == "accepted"


def _service(settings, tmp_path, *, orphan_profile: bool) -> OntologyService:
    db = tmp_path / "ext.sqlite"
    with sqlite3.connect(db) as con:
        con.executescript(
            """
            CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE dim_customer (id INTEGER PRIMARY KEY, segment TEXT);
            CREATE TABLE customer_profile (id INTEGER PRIMARY KEY, bio TEXT);
            """
        )
        con.executemany("INSERT INTO customers VALUES (?, ?)", [(i, f"c{i}") for i in range(1, 41)])
        con.executemany("INSERT INTO dim_customer VALUES (?, ?)", [(i, "smb" if i % 2 else "ent") for i in range(1, 41)])
        last = 61 if orphan_profile else 41
        con.executemany("INSERT INTO customer_profile VALUES (?, ?)", [(i, f"bio {i}") for i in range(1, last)])
    con.close()
    svc = OntologyService(settings)
    svc.add_datasource("ext", f"sqlite:///{db}", description="extension tables")
    return svc


def _rels(svc):
    return {(r["source"], r["target"]): r for r in svc.list_relationships(status="all")["relationships"]}


def test_a_scan_accepts_the_extension_key_and_keeps_the_parent_key_an_entity(settings, tmp_path):
    svc = _service(settings, tmp_path, orphan_profile=False)
    rels = _rels(svc)
    assert rels[("dim_customer.id", "customers.id")]["status"] == "accepted"
    assert rels[("customer_profile.id", "customers.id")]["status"] == "accepted"
    assert not any(source.startswith("customers.") for source, _ in rels)
    # The parent's key stays a modeling candidate; the extension's key is a reference.
    worklist = {t["table"]: t for t in svc.get_modeling_worklist(limit=10)["tables"]}
    assert "id" in [c["column"] for c in worklist["customers"]["candidate_columns"]]
    assert "id" not in [c["column"] for c in worklist["dim_customer"]["candidate_columns"]]


def test_accepting_an_extension_reference_removes_the_draft_key_attribute(settings, tmp_path):
    svc = _service(settings, tmp_path, orphan_profile=True)
    rel = _rels(svc)[("customer_profile.id", "customers.id")]
    assert rel["status"] == "proposed"  # 20 of 60 profile ids have no customer

    svc.save_table_terms(
        "customer_profile",
        [{"name": "Customer Profile", "description": "Profile text of a customer.", "columns": [
            {"column": "id", "display_name": "Profile ID"}, {"column": "bio", "display_name": "Bio"}]}],
    )
    out = svc.set_relationship("accept", source="customer_profile.id", target="customers.id")
    assert out["relationship"]["status"] == "accepted"
    assert out["removed_key_attributes"] == ["Profile ID"]
    names = [a["display_name"] for a in svc.store.attributes_for_datasource(svc.ds("ext")["id"])]
    assert "Profile ID" not in names and "Bio" in names


def test_a_certified_term_keeps_its_key_attribute(settings, tmp_path):
    svc = _service(settings, tmp_path, orphan_profile=True)
    svc.save_table_terms(
        "customer_profile",
        [{"name": "Customer Profile", "description": "Profile text of a customer.", "columns": [
            {"column": "id", "display_name": "Profile ID"}, {"column": "bio", "display_name": "Bio"}]}],
    )
    with svc.store.tx() as con:
        con.execute("UPDATE term SET status = 'certified' WHERE name = 'Customer Profile'")
    out = svc.set_relationship("accept", source="customer_profile.id", target="customers.id")
    assert "removed_key_attributes" not in out
    names = [a["display_name"] for a in svc.store.attributes_for_datasource(svc.ds("ext")["id"])]
    assert "Profile ID" in names


def test_a_key_naming_its_own_entity_is_not_an_extension():
    # order_details keyed by line_id holds order lines, not orders: its key names its own entity.
    assert _parents([_table("orders", "order_id"), _table("order_details", "line_id")]) == {}
    assert _parents([_table("orders", "order_id"), _table("order_details", "order_id")]) == {"order_details": "orders"}
    assert _parents([_table("dim_customer", "id"), _table("customers", "id")]) == {"dim_customer": "customers"}
    tables, columns = _schema([("orders", "order_id", ["order_id"]), ("order_details", "line_id", ["line_id", "order_id"])])
    assert all(c.extension_of is None for c in _pairs(tables, columns).values())
