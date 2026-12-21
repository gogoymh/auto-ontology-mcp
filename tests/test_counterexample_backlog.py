"""Counterexamples adversarial reviews found after merges, kept as regression tests.

Each group names its ticket. The original adversarial test files did not survive, so every case is
rebuilt from the review's description; each one failed on the commit before AOM-314.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastmcp import Client

from auto_ontology_mcp.provenance import is_referenced
from auto_ontology_mcp.server import build_server
from auto_ontology_mcp.service import OntologyService
from auto_ontology_mcp.validation import Validator
from test_general_sql_mistakes import said, venues  # noqa: F401 - the shared venue fixture

# ------------------------------------------------------------------ #295 (AOM-290): general mistake checks
BOOKINGS_BY_STAFF_VENUE = (
    "SELECT COUNT(*) FROM bookings b JOIN rooms r ON r.room_id = b.room_id JOIN staff s ON s.staff_id = b.staff_id "
    "JOIN venues v ON v.venue_id = s.venue_id WHERE v.name = 'Central'"
)


def test_boundary_operator_second_bound_missed_after_valid_first_bound(venues):  # noqa: F811
    found = said(
        venues,
        "SELECT COUNT(*) FROM bookings WHERE requested_on >= '2024-03-01' AND attendees >= 50",
        "How many bookings requested on or after 2024-03-01 had more than 50 attendees?",
    )
    assert any("attendees > 50" in m for m in found), found


def test_boundary_operator_preposition_by_swallows_subsequent_bound(venues):  # noqa: F811
    found = said(
        venues,
        "SELECT COUNT(*) FROM bookings WHERE attendees >= 50",
        "How many bookings made by staff had more than 50 attendees?",
    )
    assert any("attendees > 50" in m for m in found), found


def test_join_path_wrong_fk_missed_when_target_table_already_joined(venues):  # noqa: F811
    found = said(venues, BOOKINGS_BY_STAFF_VENUE, "How many bookings used a room at the Central venue?")
    assert any("rooms.venue_id" in m and "staff.venue_id" in m for m in found), found


def test_join_path_through_the_named_table_is_left_alone_when_both_are_joined(venues):  # noqa: F811
    sql = BOOKINGS_BY_STAFF_VENUE.replace("v.venue_id = s.venue_id", "v.venue_id = r.venue_id")
    assert said(venues, sql, "How many bookings used a room at the Central venue?") == []


def test_name_prefix_possessive_suffix_breaks_matching_and_suggestion(venues):  # noqa: F811
    found = said(
        venues,
        "SELECT COUNT(*) FROM invites i JOIN guests g ON g.guest_id = i.guest_id WHERE g.first_name LIKE 'Omar%'",
        "How many invites went to Omar Diaz's party?",
    )
    assert any("first_name = 'Omar'" in m and "last_name = 'Diaz'" in m for m in found), found
    assert not any("Diaz's" in m for m in found), found
    # Only one Noel exists, so the prefix answers right and the possessive must not hide that.
    assert said(
        venues,
        "SELECT COUNT(*) FROM bookings b JOIN staff s ON s.staff_id = b.staff_id WHERE s.full_name LIKE 'Noel%'",
        "How many bookings did Noel Grant's team make?",
    ) == []


def test_name_prefix_unrelated_including_disables_check(venues):  # noqa: F811
    found = said(
        venues,
        "SELECT COUNT(*) FROM bookings b JOIN staff s ON s.staff_id = b.staff_id WHERE s.full_name LIKE 'Mia%'",
        "Including cancelled ones, how many bookings did Mia Lopez make?",
    )
    assert any("= 'Mia Lopez'" in m for m in found), found


def test_name_prefix_sentence_initial_verb_pollutes_split_name_suggestion(venues):  # noqa: F811
    found = said(
        venues,
        "SELECT COUNT(*) FROM invites i JOIN guests g ON g.guest_id = i.guest_id WHERE g.first_name LIKE 'Omar%'",
        "Did Omar Diaz get any invites?",
    )
    assert any("first_name = 'Omar'" in m and "last_name = 'Diaz'" in m for m in found), found
    assert not any("Did Omar" in m for m in found), found


@pytest.mark.parametrize("question", [
    "How many staff have a name that starts with Mia?",
    "How many staff are named like 'Mia' including every Mia?",
])
def test_name_prefix_the_question_asks_for_stays_silent(venues, question):  # noqa: F811
    assert said(venues, "SELECT COUNT(*) FROM staff WHERE full_name LIKE 'Mia%'", question) == []


# ------------------------------------------------------------------ #287 (AOM-281) and #306 (AOM-303): grounding, copies, fan-out correction
def _sqlite(path: Path, script: str) -> None:
    con = sqlite3.connect(path)
    try:
        con.executescript(script)
        con.commit()
    finally:
        con.close()


def _fanout(result) -> list[str]:
    return [w for w in result["warnings"] if w.startswith("Fan-out")]


# ------------------------------------------------------------------ Group A (#287, cross-source)
def test_sql_measure_grounding_does_not_cross_same_named_tables(settings, tmp_path: Path):
    forecast, baseline = tmp_path / "forecast.sqlite", tmp_path / "baseline.sqlite"
    for path in (forecast, baseline):
        _sqlite(
            path,
            "CREATE TABLE ledger (id INTEGER PRIMARY KEY, amount INTEGER NOT NULL);"
            "INSERT INTO ledger VALUES (1, 10), (2, 20);",
        )
    svc = OntologyService(settings)
    svc.add_datasource("forecast", f"sqlite:///{forecast}")
    svc.add_datasource("baseline", f"sqlite:///{baseline}")
    svc.save_table_terms(
        "ledger",
        [{"name": "Posted Entry", "description": "A posted ledger entry.", "columns": [{"column": "id", "display_name": "Entry ID"}]}],
        datasource="baseline",
    )
    svc.update_term("Posted Entry", status="certified", datasource="baseline")
    svc.save_sql_attribute(
        "Posted Entry", "Posted Total", "SUM(ledger.amount)", description="Sum of posted amounts.",
        kind="measure", status="certified", datasource="baseline",
    )
    # Only forecast.ledger.amount is summed; baseline.ledger is read for its id alone.
    result = svc.validate_sql(
        "SELECT SUM(f.amount) FROM forecast.ledger f JOIN baseline.ledger b ON b.id = f.id", datasource="forecast"
    )
    assert result["valid"], result["errors"]
    names = {s["name"] for s in result["grounding"]["sql_attributes"]}
    assert "Posted Total" not in names, result["grounding"]["sql_attributes"]

    # The same measure is still grounded when the query really sums baseline.ledger.amount.
    own = svc.validate_sql(
        "SELECT SUM(b.amount) FROM forecast.ledger f JOIN baseline.ledger b ON b.id = f.id", datasource="forecast"
    )
    assert "Posted Total" in {s["name"] for s in own["grounding"]["sql_attributes"]}, own["grounding"]


def test_current_copy_preserves_natural_join_keys(settings, tmp_path: Path):
    hr = tmp_path / "hr.sqlite"
    _sqlite(hr, "CREATE TABLE departments (dept TEXT PRIMARY KEY, floor INTEGER NOT NULL);"
                "INSERT INTO departments VALUES ('Engineering', 3);")
    svc = OntologyService(settings)
    svc.add_datasource("hr", f"sqlite:///{hr}")
    svc.knowledge.define_entity(
        "DeptBudget",
        [{"name": "dept", "type": "text", "required": True}, {"name": "budget", "type": "integer", "required": True}],
        table="dept_budgets",
        keys=["dept"],
    )
    svc.knowledge.add_records("DeptBudget", [{"dept": "Engineering", "budget": 10}, {"dept": "HR", "budget": 20}])
    # NATURAL JOIN matches on dept: only Engineering (budget 10) has a department row.
    sql = "SELECT b.budget FROM hr.departments d NATURAL JOIN knowledge.dept_budgets b ORDER BY b.budget"
    plain = svc.run_sql(sql, datasource="hr")
    current = svc.run_sql(sql, datasource="hr", current=True)
    assert plain["rows"] == [[10]], plain
    assert current["rows"] == plain["rows"], current


def test_same_named_terms_keep_independent_review_status(settings, tmp_path: Path):
    ledger, planning = tmp_path / "ledger.sqlite", tmp_path / "planning.sqlite"
    _sqlite(ledger, "CREATE TABLE entries (id INTEGER PRIMARY KEY, amount INTEGER NOT NULL);"
                    "INSERT INTO entries VALUES (1, 10);")
    _sqlite(planning, "CREATE TABLE plan_entries (id INTEGER PRIMARY KEY, target INTEGER NOT NULL);"
                      "INSERT INTO plan_entries VALUES (1, 15);")
    svc = OntologyService(settings)
    svc.add_datasource("ledger", f"sqlite:///{ledger}")
    svc.add_datasource("planning", f"sqlite:///{planning}")
    svc.save_table_terms(
        "entries",
        [{"name": "Ledger Entry", "description": "A booked entry.", "columns": [{"column": "amount", "display_name": "Amount"}]}],
        datasource="ledger",
    )
    svc.update_term("Ledger Entry", status="certified", datasource="ledger")
    svc.save_table_terms(
        "plan_entries",
        [{"name": "Ledger Entry", "description": "A planned entry.", "columns": [{"column": "target", "display_name": "Target"}]}],
        datasource="planning",
    )
    result = svc.validate_sql(
        "SELECT e.amount, p.target FROM ledger.entries e JOIN planning.plan_entries p ON p.id = e.id", datasource="ledger"
    )
    statuses = {t["status"] for t in result["term_review_status"] if t["term"] == "Ledger Entry"}
    assert statuses == {"certified", "draft"}, result["term_review_status"]
    assert "Ledger Entry" in result["grounding"]["draft_terms"]


# ------------------------------------------------------------------ Group B (#306, fan-out correction)
def _col(table, name, *, unique=False, pk=None, dtype="INTEGER", nullable=True):
    return {
        "id": f".{table}.{name}", "table_id": f".{table}", "table_name": table, "schema_name": "",
        "name": name, "data_type": dtype, "is_unique": unique, "table_pk": pk, "is_nullable": nullable,
    }


def _rel(source, column, target, target_column):
    return {
        "source_column_id": f".{source}.{column}", "target_column_id": f".{target}.{target_column}",
        "source_table_id": f".{source}", "target_table_id": f".{target}", "source_schema": "", "target_schema": "",
        "source_table": source, "source_column": column, "target_table": target, "target_column": target_column,
        "status": "accepted", "cardinality": "many_to_one",
    }


def _validator(con: sqlite3.Connection, columns, rels) -> Validator:
    return Validator(
        dialect="sqlite", catalog_columns=columns, relationships=rels, attributes=[], sql_attributes=[],
        run=lambda q: con.execute(q).fetchall(),
    )


def test_nullable_sqlite_composite_key_does_not_drop_matching_order():
    pk = ["org", "num"]
    columns = [
        _col("invoices", "org", pk=pk, dtype="TEXT"),  # SQLite lets a TEXT primary-key column hold NULL
        _col("invoices", "num", pk=pk, nullable=False),
        _col("invoices", "amount", pk=pk),
        _col("lines", "line_id", unique=True, pk=["line_id"], nullable=False),
        _col("lines", "num", pk=["line_id"]),
    ]
    con = sqlite3.connect(":memory:")
    con.executescript(
        "CREATE TABLE invoices (org TEXT, num INTEGER NOT NULL, amount INTEGER, PRIMARY KEY (org, num));"
        "CREATE TABLE lines (line_id INTEGER PRIMARY KEY, num INTEGER);"
        "INSERT INTO invoices VALUES (NULL, 1, 10), ('x', 2, 20);"
        "INSERT INTO lines VALUES (1, 1), (2, 1), (3, 2), (4, 2);"
    )
    # The WHERE reads lines, so the query is not also an unused-join fan-out.
    sql = "SELECT SUM(i.amount) FROM invoices i JOIN lines l ON l.num = i.num WHERE l.line_id > 0"
    # Each joined invoice once: 10 + 20 = 30; the fanned query gives 60.
    assert con.execute(sql).fetchone()[0] == 60
    result = _validator(con, columns, [_rel("lines", "num", "invoices", "num")]).validate(sql)
    assert _fanout(result), result["warnings"]
    fixed = result.get("corrected_sql")
    assert fixed is None or con.execute(fixed).fetchone()[0] == 30, fixed
    assert fixed is None, f"a NULL key column makes the re-join drop rows: {fixed}"


def test_group_concat_is_outside_closed_rewrite_rules():
    columns = [
        _col("orders", "order_id", unique=True, pk=["order_id"], nullable=False),
        _col("orders", "code", pk=["order_id"], dtype="TEXT"),
        _col("orders", "amount", pk=["order_id"]),
        _col("items", "item_id", unique=True, pk=["item_id"], nullable=False),
        _col("items", "order_id", pk=["item_id"]),
    ]
    con = sqlite3.connect(":memory:")
    con.executescript(
        "CREATE TABLE orders (order_id INTEGER PRIMARY KEY, code TEXT, amount INTEGER);"
        "CREATE TABLE items (item_id INTEGER PRIMARY KEY, order_id INTEGER);"
        "INSERT INTO orders VALUES (1, 'A', 10);"
        "INSERT INTO items VALUES (1, 1), (2, 1);"
    )
    sql = (
        "SELECT SUM(o.amount), GROUP_CONCAT(o.code) FROM orders o JOIN items i ON i.order_id = o.order_id "
        "WHERE i.item_id > 0"
    )
    assert con.execute(sql).fetchone() == (20, "A,A")
    result = _validator(con, columns, [_rel("items", "order_id", "orders", "order_id")]).validate(sql)
    assert _fanout(result), result["warnings"]
    assert "corrected_sql" not in result and "corrections" not in result, result.get("corrected_sql")


def test_scalar_counts_can_deduplicate_two_independent_keys_in_a_chain():
    columns = [
        _col("customers", "cust_id", unique=True, pk=["cust_id"], nullable=False),
        _col("customers", "name", pk=["cust_id"], dtype="TEXT"),
        _col("orders", "order_id", unique=True, pk=["order_id"], nullable=False),
        _col("orders", "cust_id", pk=["order_id"]),
        _col("orders", "amount", pk=["order_id"]),
        _col("items", "item_id", unique=True, pk=["item_id"], nullable=False),
        _col("items", "order_id", pk=["item_id"]),
    ]
    rels = [_rel("orders", "cust_id", "customers", "cust_id"), _rel("items", "order_id", "orders", "order_id")]
    con = sqlite3.connect(":memory:")
    con.executescript(
        "CREATE TABLE customers (cust_id INTEGER PRIMARY KEY, name TEXT);"
        "CREATE TABLE orders (order_id INTEGER PRIMARY KEY, cust_id INTEGER, amount INTEGER);"
        "CREATE TABLE items (item_id INTEGER PRIMARY KEY, order_id INTEGER);"
        "INSERT INTO customers VALUES (1, 'Ann');"
        "INSERT INTO orders VALUES (1, 1, 10), (2, 1, 20);"
        "INSERT INTO items VALUES (1, 1), (2, 1), (3, 2), (4, 2);"
    )
    sql = (
        "SELECT COUNT(c.name), COUNT(o.amount) FROM customers c "
        "JOIN orders o ON o.cust_id = c.cust_id JOIN items i ON i.order_id = o.order_id WHERE i.item_id > 0"
    )
    # One customer and two orders, each read four times by the chain.
    assert con.execute(sql).fetchone() == (4, 4)
    v = _validator(con, columns, rels)
    result = v.validate(sql)
    assert _fanout(result), result["warnings"]
    fixed = result.get("corrected_sql")
    assert fixed, result["warnings"]
    assert con.execute(fixed).fetchone() == (1, 2), fixed
    again = v.validate(fixed)
    assert again["valid"] and not again["errors"] and not _fanout(again), (fixed, again["errors"], again["warnings"])


# ------------------------------------------------------------------ #301 (AOM-299) provenance and mission 206 (AOM-308) ingest warnings
SAVED = "SELECT COUNT(*) FROM orders WHERE status = 'completed'"


def test_negated_not_exists_filter_is_not_reference():
    submitted = (
        "SELECT COUNT(*) FROM orders o WHERE NOT EXISTS "
        "(SELECT 1 FROM orders o2 WHERE o2.order_id = o.order_id AND o2.status = 'completed')"
    )
    assert is_referenced(SAVED, submitted) is False


def test_negated_not_in_subquery_filter_is_not_reference():
    submitted = "SELECT COUNT(*) FROM orders WHERE order_id NOT IN (SELECT order_id FROM orders WHERE status = 'completed')"
    assert is_referenced(SAVED, submitted) is False


def test_negated_parenthesized_exists_filter_is_not_reference():
    submitted = (
        "SELECT COUNT(*) FROM orders o WHERE NOT (EXISTS "
        "(SELECT 1 FROM orders o2 WHERE o2.order_id = o.order_id AND o2.status = 'completed'))"
    )
    assert is_referenced(SAVED, submitted) is False


def test_except_right_side_filter_is_not_reference():
    submitted = "SELECT order_id FROM orders EXCEPT SELECT order_id FROM orders WHERE status = 'completed'"
    assert is_referenced(SAVED, submitted) is False


def test_positive_exists_filter_still_references():
    submitted = (
        "SELECT COUNT(*) FROM orders o WHERE EXISTS "
        "(SELECT 1 FROM orders o2 WHERE o2.order_id = o.order_id AND o2.status = 'completed')"
    )
    assert is_referenced(SAVED, submitted) is True
    assert is_referenced(SAVED, "SELECT COUNT(*) FROM orders WHERE status = 'completed' AND NOT (amount > 10)") is True


def _payload(warnings: list[str]) -> dict:
    return {
        "meta": {"contract": "auto-ontology-mcp", "contract_version": "1.6", "warnings": warnings},
        "source": {"title": "Backlog note", "kind": "text"},
        "entities": [{"name": "Person", "table": "persons", "keys": ["name"],
                      "columns": [{"name": "name", "type": "text", "key": True}]}],
        "records": [{"entity": "Person", "records": [{"name": "Alex Chen"}]}],
    }


async def _ingest(settings, warnings: list[str]) -> dict:
    svc = OntologyService(settings)
    async with Client(build_server(settings, svc)) as client:
        return (await client.call_tool("ingest_ontology_anything", {"payload": json.dumps(_payload(warnings))})).data


async def test_store_loss_warnings_exclude_other_serializer_notes(settings):
    loss = "auto_ontology_mcp: the store keeps no constraints (1): asymmetric LOCATED_IN"
    out = await _ingest(settings, [loss, "auto_ontology_mcp: omitted 1 blank glossary entry(ies)"])
    assert out["warnings"] == [loss]


async def test_store_loss_warning_keeps_every_saved_query_name(settings):
    names = [f"Invoice.find_unpaid_by_customer_region_{i:02d} (sql_attribute) 9f2c41d{i % 10}" for i in range(12)]
    loss = f"auto_ontology_mcp: the store keeps no saved queries ({len(names)}): " + ", ".join(names)
    assert len(loss) > 500
    out = await _ingest(settings, [loss])
    assert out["warnings"] == [loss]
    assert "Invoice.find_unpaid_by_customer_region_11" in out["warnings"][0]
