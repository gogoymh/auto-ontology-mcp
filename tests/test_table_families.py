"""Prefix table families: parallel schema copies (OLD_*/NEW_*, V1_*/V2_*) (AOM-212).

Ported from NVIDIA Auto Ontology's ``auto_ontology/semantic/term_families.py``:
detects parallel prefixed schema copies by twin column similarity and mirrored edges,
keeps FK and extension-table inference from crossing families, and warns in
``get_query_context`` when a queried table belongs to a prefix family.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest

from auto_ontology_mcp import inference
from auto_ontology_mcp.service import OntologyService


def _build_catalog(spec: list[tuple[str, str, list[str], str]]):
    """Build (tables, columns_by_table, col_ids) from [(name, pk, cols, schema), ...]."""
    tables = []
    columns_by_table: dict[str, list[dict[str, object]]] = {}
    col_ids: dict[tuple[str, str], str] = {}
    for name, pk, cols, schema in spec:
        tid = f"tbl_{schema}_{name}"
        tables.append({"id": tid, "name": name, "pk": [pk], "schema_name": schema})
        col_rows = []
        for col in cols:
            cid = f"col_{schema}_{name}_{col}"
            col_rows.append({"id": cid, "name": col, "data_type": "INTEGER", "table_id": tid})
            col_ids[(name, col)] = cid
        columns_by_table[tid] = col_rows
    return tables, columns_by_table, col_ids


def test_detect_table_families_by_twins_and_mirrored_edges():
    tables, cols, cids = _build_catalog(
        [
            ("OLD_ROOMS", "old_room_id", ["old_room_id", "old_building_id", "capacity", "floor"], "public"),
            ("OLD_BUILDINGS", "old_building_id", ["old_building_id", "name", "address"], "public"),
            ("OLD_BOOKINGS", "old_booking_id", ["old_booking_id", "old_room_id", "guest_name"], "public"),
            ("NEW_ROOMS", "new_room_id", ["new_room_id", "new_building_id", "capacity", "floor"], "public"),
            ("NEW_BUILDINGS", "new_building_id", ["new_building_id", "name", "address"], "public"),
            ("NEW_BOOKINGS", "new_booking_id", ["new_booking_id", "new_room_id", "guest_name"], "public"),
        ]
    )
    edges = [
        (cids[("OLD_ROOMS", "old_building_id")], cids[("OLD_BUILDINGS", "old_building_id")]),
        (cids[("NEW_ROOMS", "new_building_id")], cids[("NEW_BUILDINGS", "new_building_id")]),
    ]
    families = inference.detect_table_families(tables, cols, edges)
    assert len(families.families) == 2
    by_prefix = {f.prefix: f for f in families.families}
    assert set(by_prefix) == {"OLD", "NEW"}
    assert by_prefix["OLD"].twins == 3
    assert by_prefix["OLD"].mirrored_edges == 1
    assert families.are_twins("tbl_public_OLD_ROOMS", "tbl_public_NEW_ROOMS")
    assert not families.are_twins("tbl_public_OLD_ROOMS", "tbl_public_OLD_BUILDINGS")
    assert families.twins_of("tbl_public_OLD_ROOMS") == [("NEW", "tbl_public_NEW_ROOMS", "NEW_ROOMS")]


def test_detect_table_families_requires_minimum_evidence_and_uses_edge_jaccard():
    # Two twin tables with 0 mirrored edges -> evidence = 2 < 3 -> not confirmed.
    tables, cols, cids = _build_catalog(
        [
            ("V1_ROOMS", "id", ["id", "building_id", "capacity", "legacy_flag"], ""),
            ("V1_BUILDINGS", "id", ["id", "name", "city", "old_code"], ""),
            ("V2_ROOMS", "id", ["id", "building_id", "capacity", "modern_flag"], ""),
            ("V2_BUILDINGS", "id", ["id", "name", "city", "new_code"], ""),
        ]
    )
    assert not inference.detect_table_families(tables, cols, [])

    # Adding a mirrored edge raises evidence to 2 twins + 1 mirrored edge = 3
    # and lowers the Jaccard threshold from 0.8 to 0.5 for edge endpoints (3/5 = 0.6).
    edges = [
        (cids[("V1_ROOMS", "building_id")], cids[("V1_BUILDINGS", "id")]),
        (cids[("V2_ROOMS", "building_id")], cids[("V2_BUILDINGS", "id")]),
    ]
    families = inference.detect_table_families(tables, cols, edges)
    assert {f.prefix for f in families.families} == {"V1", "V2"}


def test_expand_includes_history_and_same_prefix_only():
    tables, cols, cids = _build_catalog(
        [
            ("OLD_ROOMS", "id", ["id", "name", "capacity"], ""),
            ("OLD_BUILDINGS", "id", ["id", "name", "city"], ""),
            ("OLD_BOOKINGS", "id", ["id", "room_id", "date_id"], ""),
            ("OLD_ROOMS_HIST", "id", ["id", "room_id", "changed_at"], ""),
            ("NEW_ROOMS", "id", ["id", "name", "capacity"], ""),
            ("NEW_BUILDINGS", "id", ["id", "name", "city"], ""),
            ("NEW_BOOKINGS", "id", ["id", "room_id", "date_id"], ""),
            ("NEW_ROOMS_HIST", "id", ["id", "room_id", "changed_at"], ""),
            ("DIM_DATE", "id", ["id", "day", "month"], ""),
        ]
    )
    # History tables alone cannot confirm a family, even if there are 3 pairs of them.
    hist_only_tables = [t for t in tables if t["name"].endswith("_HIST")]
    assert not inference.detect_table_families(hist_only_tables, cols, [])

    edges = [
        (cids[("OLD_ROOMS_HIST", "room_id")], cids[("OLD_ROOMS", "id")]),
        (cids[("OLD_BOOKINGS", "date_id")], cids[("DIM_DATE", "id")]),
        (cids[("NEW_BOOKINGS", "date_id")], cids[("DIM_DATE", "id")]),
    ]
    families = inference.detect_table_families(tables, cols, edges)
    old_fam = next(f for f in families.families if f.prefix == "OLD")
    new_fam = next(f for f in families.families if f.prefix == "NEW")

    # OLD_ROOMS_HIST enters OLD by same-prefix edge expansion; NEW_ROOMS_HIST has no edge so stays out.
    assert "tbl__OLD_ROOMS_HIST" in old_fam.members
    assert old_fam.expanded == 1
    assert "tbl__NEW_ROOMS_HIST" not in new_fam.members
    # Shared DIM_DATE never joins either family.
    assert families.family_of("tbl__DIM_DATE") is None


def test_detect_three_way_families():
    tables, cols, _ = _build_catalog(
        [
            ("V1_A", "id", ["id", "x", "y"], ""),
            ("V1_B", "id", ["id", "x", "y"], ""),
            ("V1_C", "id", ["id", "x", "y"], ""),
            ("V2_A", "id", ["id", "x", "y"], ""),
            ("V2_B", "id", ["id", "x", "y"], ""),
            ("V2_C", "id", ["id", "x", "y"], ""),
            ("V3_A", "id", ["id", "x", "y"], ""),
            ("V3_B", "id", ["id", "x", "y"], ""),
            ("V3_C", "id", ["id", "x", "y"], ""),
        ]
    )
    families = inference.detect_table_families(tables, cols)
    assert [f.prefix for f in families.families] == ["V1", "V2", "V3"]
    assert [p for p, _, _ in families.twins_of("tbl__V1_A")] == ["V2", "V3"]


def test_candidate_pairs_refuses_cross_family_fk_copies_but_allows_shared_targets():
    tables, cols, _ = _build_catalog(
        [
            ("OLD_ROOMS", "room_id", ["room_id", "name", "capacity"], ""),
            ("OLD_BUILDINGS", "building_id", ["building_id", "name", "city"], ""),
            ("OLD_BOOKINGS", "booking_id", ["booking_id", "room_id", "date_id"], ""),
            ("NEW_ROOMS", "room_id", ["room_id", "name", "capacity"], ""),
            ("NEW_BUILDINGS", "building_id", ["building_id", "name", "city"], ""),
            ("NEW_BOOKINGS", "booking_id", ["booking_id", "room_id", "date_id"], ""),
            ("DIM_DATE", "date_id", ["date_id", "day", "month"], ""),
        ]
    )
    candidates, _ = inference.candidate_pairs(tables, cols, set())
    pairs = {(c.source["table"]["name"], c.source["name"], c.target["table"]["name"]) for c in candidates}

    # OLD_BOOKINGS.room_id only targets OLD_ROOMS (not NEW_ROOMS), and NEW_BOOKINGS.room_id only targets NEW_ROOMS.
    assert ("OLD_BOOKINGS", "room_id", "OLD_ROOMS") in pairs
    assert ("OLD_BOOKINGS", "room_id", "NEW_ROOMS") not in pairs
    assert ("NEW_BOOKINGS", "room_id", "NEW_ROOMS") in pairs
    assert ("NEW_BOOKINGS", "room_id", "OLD_ROOMS") not in pairs

    # Shared non-family table DIM_DATE is still allowed from both families.
    assert ("OLD_BOOKINGS", "date_id", "DIM_DATE") in pairs
    assert ("NEW_BOOKINGS", "date_id", "DIM_DATE") in pairs


def test_extension_parents_skips_cross_family_twins():
    # "stg" is a derived token in extension_parents; when stg_* and v1_* are confirmed parallel
    # prefix families, stg_rooms must NOT be treated as an extension table of v1_rooms.
    tables, cols, _ = _build_catalog(
        [
            ("v1_rooms", "id", ["id", "name", "capacity"], ""),
            ("v1_buildings", "id", ["id", "name", "city"], ""),
            ("v1_bookings", "id", ["id", "room_id", "guest"], ""),
            ("stg_rooms", "id", ["id", "name", "capacity"], ""),
            ("stg_buildings", "id", ["id", "name", "city"], ""),
            ("stg_bookings", "id", ["id", "room_id", "guest"], ""),
            ("customers", "id", ["id", "name"], ""),
            ("dim_customer", "id", ["id", "segment"], ""),
        ]
    )
    families = inference.detect_table_families(tables, cols)
    assert families.are_twins("tbl__v1_rooms", "tbl__stg_rooms")

    parents = inference.extension_parents(tables, families=families)
    assert "tbl__stg_rooms" not in parents
    assert "tbl__stg_buildings" not in parents
    assert "tbl__stg_bookings" not in parents
    # Non-family derived extension tables still work as expected.
    assert parents["tbl__dim_customer"][0] == "tbl__customers"


def test_query_context_reports_table_families_for_parallel_copies(settings, tmp_path):
    path = tmp_path / "migrated.sqlite"
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE old_rooms (id INTEGER PRIMARY KEY, name TEXT, capacity INTEGER);
        CREATE TABLE old_buildings (id INTEGER PRIMARY KEY, name TEXT, city TEXT);
        CREATE TABLE old_bookings (id INTEGER PRIMARY KEY, room_id INTEGER, guest TEXT);
        CREATE TABLE new_rooms (id INTEGER PRIMARY KEY, name TEXT, capacity INTEGER);
        CREATE TABLE new_buildings (id INTEGER PRIMARY KEY, name TEXT, city TEXT);
        CREATE TABLE new_bookings (id INTEGER PRIMARY KEY, room_id INTEGER, guest TEXT);
        CREATE TABLE countries (id INTEGER PRIMARY KEY, code TEXT, title TEXT);
        INSERT INTO old_rooms VALUES (1, 'A1', 10);
        INSERT INTO new_rooms VALUES (1, 'A1', 10), (2, 'B2', 20);
        INSERT INTO countries VALUES (1, 'KR', 'Korea');
        """
    )
    con.close()

    svc = OntologyService(settings)
    svc.add_datasource("migrated", f"sqlite:///{path}")
    svc.save_table_terms(
        "old_rooms",
        [{"name": "Old Room", "description": "Legacy rooms.", "columns": [{"column": "id", "display_name": "Room ID"}]}],
        datasource="migrated",
    )
    svc.save_table_terms(
        "new_rooms",
        [{"name": "New Room", "description": "Current rooms.", "columns": [{"column": "id", "display_name": "Room ID"}]}],
        datasource="migrated",
    )
    svc.save_table_terms(
        "countries",
        [{"name": "Country", "description": "Countries.", "columns": [{"column": "id", "display_name": "Country ID"}]}],
        datasource="migrated",
    )

    old_ctx = svc.get_query_context(["Old Room"], datasource="migrated")
    assert "table_families" in old_ctx
    note = old_ctx["table_families"][0]
    assert "old_rooms (1 rows)" in note
    assert "prefix family 'OLD'" in note
    assert "new_rooms (2 rows) (family 'NEW')" in note
    assert "do not mix tables across prefix families" in note

    # Unrelated table gets no table_families warning.
    country_ctx = svc.get_query_context(["Country"], datasource="migrated")
    assert "table_families" not in country_ctx


def test_query_context_reports_expanded_history_member_family(settings, tmp_path):
    path = tmp_path / "migrated_hist.sqlite"
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE old_rooms (id INTEGER PRIMARY KEY, name TEXT, capacity INTEGER);
        CREATE TABLE old_buildings (id INTEGER PRIMARY KEY, name TEXT, city TEXT);
        CREATE TABLE old_bookings (id INTEGER PRIMARY KEY, room_id INTEGER, guest TEXT);
        CREATE TABLE old_rooms_hist (
            id INTEGER PRIMARY KEY,
            room_id INTEGER REFERENCES old_rooms(id),
            changed_at TEXT
        );
        CREATE TABLE new_rooms (id INTEGER PRIMARY KEY, name TEXT, capacity INTEGER);
        CREATE TABLE new_buildings (id INTEGER PRIMARY KEY, name TEXT, city TEXT);
        CREATE TABLE new_bookings (id INTEGER PRIMARY KEY, room_id INTEGER, guest TEXT);
        INSERT INTO old_rooms VALUES (1, 'A1', 10);
        INSERT INTO old_rooms_hist VALUES (1, 1, '2026-01-01');
        INSERT INTO new_rooms VALUES (1, 'A1', 10);
        """
    )
    con.close()

    svc = OntologyService(settings)
    svc.add_datasource("migrated_hist", f"sqlite:///{path}")
    svc.save_table_terms(
        "old_rooms_hist",
        [{"name": "Old Room History", "description": "Legacy room history.", "columns": [{"column": "id", "display_name": "History ID"}]}],
        datasource="migrated_hist",
    )

    hist_ctx = svc.get_query_context(["Old Room History"], datasource="migrated_hist")
    assert "table_families" in hist_ctx
    note = hist_ctx["table_families"][0]
    assert "old_rooms_hist (1 rows)" in note
    assert "prefix family 'OLD'" in note
    assert "NEW" in note
    assert "do not mix tables across prefix families" in note


def test_upstream_state_records_term_families_and_reviewed_head():
    state_path = Path(__file__).resolve().parents[1] / "scripts" / "upstream_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    ported = state["ported"]
    assert "auto_ontology/semantic/term_families.py" in ported
    entry = ported["auto_ontology/semantic/term_families.py"]
    assert "inference.py" in entry["local"]
    assert "service.py" in entry["local"]
    assert len(entry["synced"]) == 40
    # Any full commit id: each later upstream review moves it, and pinning one broke every such review.
    assert re.fullmatch(r"[0-9a-f]{40}", state["reviewed"])


# -------------------------------------------------- lookup tables are no migration copies (#214)
def _lookup_spec(columns: list[str]):
    lookups = [(f"{p}_{b}", "id", columns, "") for p in ("CUSTOMER", "PRODUCT") for b in ("TYPE", "STATUS", "CATEGORY")]
    return [*lookups, ("CUSTOMER_ORDERS", "id", ["id", "customer_type_id", "product_type_id", "amount"], "")]


@pytest.mark.parametrize("columns", [
    ["id", "code", "name"],
    ["id", "code", "name", "description", "sort_order", "is_active", "created_at", "updated_at"],
    # house columns no list of common names can foresee
    ["id", "code", "name", "parent_id", "level"],
    ["id", "code", "name", "use_yn", "reg_dt"],
    ["id", "code", "name_en", "name_ko", "color", "tenant_id"],
])
def test_lookup_tables_sharing_suffix_are_not_a_migration_family(columns):
    tables, cols, cids = _build_catalog(_lookup_spec(columns))
    declared = {(cids[("CUSTOMER_ORDERS", "customer_type_id")], cids[("CUSTOMER_TYPE", "id")])}
    assert not inference.detect_table_families(tables, cols, declared)
    candidates, _ = inference.candidate_pairs(tables, cols, declared)
    pairs = {(c.source["table"]["name"], c.source["name"], c.target["table"]["name"]) for c in candidates}
    assert ("CUSTOMER_ORDERS", "product_type_id", "PRODUCT_TYPE") in pairs


def test_lookup_tables_join_a_family_that_other_tables_confirm():
    shared = {"ROOMS": ["id", "name", "capacity"], "BOOKINGS": ["id", "room_id", "guest"], "SITES": ["id", "city"],
              "TYPE": ["id", "code", "name"]}
    tables, cols, _ = _build_catalog([(f"{p}_{b}", "id", c, "") for p in ("OLD", "NEW") for b, c in shared.items()])
    families = inference.detect_table_families(tables, cols)
    assert families.are_twins("tbl__OLD_TYPE", "tbl__NEW_TYPE")


def test_query_context_does_not_warn_about_lookup_tables(settings, tmp_path):
    db = tmp_path / "lookups.sqlite"
    con = sqlite3.connect(db)
    for prefix in ("CUSTOMER", "PRODUCT"):
        for i, base in enumerate(("TYPE", "STATUS", "CATEGORY")):
            con.execute(f"CREATE TABLE {prefix}_{base} (id INTEGER PRIMARY KEY, code TEXT, name TEXT)")
            con.executemany(f"INSERT INTO {prefix}_{base} VALUES (?, ?, ?)",
                            [(n, f"{prefix[0]}{i}{n}", f"{prefix} {base} {n}") for n in range(1, 6)])
    con.execute("CREATE TABLE CUSTOMER_ORDERS (id INTEGER PRIMARY KEY, customer_type_id INTEGER REFERENCES CUSTOMER_TYPE(id), "
                "product_type_id INTEGER, amount REAL)")
    con.executemany("INSERT INTO CUSTOMER_ORDERS VALUES (?, ?, ?, ?)", [(n, n % 5 + 1, n % 5 + 1, n * 1.5) for n in range(1, 60)])
    con.commit()
    con.close()
    svc = OntologyService(settings)
    svc.add_datasource("lookups", f"sqlite:///{db}")
    found = {(r["source"], r["target"]) for r in svc.list_relationships("lookups", status="all")["relationships"]}
    assert ("CUSTOMER_ORDERS.product_type_id", "PRODUCT_TYPE.id") in found
    for table in ("CUSTOMER_TYPE", "PRODUCT_TYPE", "CUSTOMER_ORDERS"):
        svc.save_table_terms(table, [{"name": table.title().replace("_", " "), "description": "x", "columns": [
            {"column": c["column"], "display_name": c["column"]} for c in svc.describe_table(table)["columns"] if not c["column"].endswith("_id")]}])
    context = svc.get_query_context(["Customer Type", "Product Type", "Customer Orders"])
    assert "famil" not in json.dumps(context).lower()


def test_copies_under_business_prefixes_are_still_a_family():
    content = {"ROOMS": ["id", "tenant_id", "capacity", "floor"], "BOOKINGS": ["id", "tenant_id", "room_id", "guest"],
               "SITES": ["id", "tenant_id", "city", "address"]}
    tables, cols, _ = _build_catalog([(f"{p}_{b}", "id", c, "") for p in ("SEOUL", "BUSAN") for b, c in content.items()])
    assert {f.prefix for f in inference.detect_table_families(tables, cols).families} == {"SEOUL", "BUSAN"}


def test_lookup_tables_alone_are_a_family_when_the_prefix_says_copy():
    tables, cols, _ = _build_catalog(
        [(f"{p}_{b}", "id", ["id", "code", "name"], "") for p in ("OLD", "NEW") for b in ("TYPE", "STATUS", "CATEGORY")])
    assert {f.prefix for f in inference.detect_table_families(tables, cols).families} == {"OLD", "NEW"}


def test_a_column_that_names_the_other_family_keeps_its_candidate():
    content = {"ROOMS": ["id", "capacity"], "BOOKINGS": ["id", "room_id", "guest", "nights", "paid"], "SITES": ["id", "city"]}
    spec = [(f"{p}_{b}", "id", c, "") for p in ("OLD", "NEW") for b, c in content.items()]
    spec[1] = ("OLD_BOOKINGS", "id", ["id", "room_id", "guest", "nights", "paid", "new_rooms_id"], "")
    tables, cols, _ = _build_catalog(spec)
    assert inference.detect_table_families(tables, cols)
    candidates, _ = inference.candidate_pairs(tables, cols, set())
    pairs = {(c.source["table"]["name"], c.source["name"], c.target["table"]["name"]) for c in candidates}
    assert ("OLD_BOOKINGS", "new_rooms_id", "NEW_ROOMS") in pairs
    assert ("OLD_BOOKINGS", "room_id", "NEW_ROOMS") not in pairs
