"""What get_query_context, get_term and validate_sql tell the model about columns, and tool groups."""

from __future__ import annotations

import sqlite3
from dataclasses import replace

from fastmcp import Client

from auto_ontology_mcp import guidance
from auto_ontology_mcp.profiling import infer_list_separator
from auto_ontology_mcp.server import TOOL_GROUPS, build_server
from auto_ontology_mcp.service import OntologyService


def test_list_separator_needs_items_that_also_stand_alone():
    assert infer_list_separator(["SLE", "RA", "SLE, RA", "RA, PSS", "PSS", "SLE"]) == ","
    # Commas in free text (addresses, names) do not make a list column: the pieces never occur alone.
    assert infer_list_separator(["12 Main St, Springfield", "4 Elm Rd, Shelbyville", "PO Box 9", "1 Oak Ave, Ogden"]) is None
    assert infer_list_separator(["a", "b"]) is None


def _clinic(tmp_path):
    path = tmp_path / "clinic.sqlite"
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE patient (id INTEGER PRIMARY KEY, diagnosis TEXT, address TEXT, ward_code TEXT);
        CREATE TABLE visit (id INTEGER PRIMARY KEY, patient_id INTEGER REFERENCES patient(id), ward TEXT);
        """
    )
    diagnoses = ["SLE", "RA", "SLE, RA", "PSS", "RA, PSS", "SLE", "MCTD", "SLE, MCTD"]
    wards = ["North", "South", "East"]
    for i in range(1, 41):
        con.execute(
            "INSERT INTO patient VALUES (?, ?, ?, ?)",
            (i, diagnoses[i % len(diagnoses)], f"{i} Main St, Springfield", wards[i % 3]),
        )
        con.execute("INSERT INTO visit VALUES (?, ?, ?)", (i, i, wards[(i + 1) % 3]))
    con.commit()
    con.close()
    return path


def _modeled_clinic(settings, tmp_path) -> OntologyService:
    svc = OntologyService(settings)
    svc.add_datasource("clinic", f"sqlite:///{_clinic(tmp_path)}")
    svc.save_table_terms("patient", [{"name": "Patient", "description": "One row per patient.", "columns": [
        {"column": "id", "display_name": "Patient ID"}, {"column": "diagnosis", "display_name": "Diagnosis"},
        {"column": "address", "display_name": "Address"}, {"column": "ward_code", "display_name": "Home Ward"}]}],
        datasource="clinic")
    svc.save_table_terms("visit", [{"name": "Visit", "description": "One row per visit.", "columns": [
        {"column": "id", "display_name": "Visit ID"}, {"column": "ward", "display_name": "Visit Ward"}]}],
        datasource="clinic")
    return svc


def test_list_columns_are_shown_and_checked(settings, tmp_path):
    svc = _modeled_clinic(settings, tmp_path)
    attrs = {a["column"]: a for a in svc.get_term("Patient", datasource="clinic")["attributes"]}
    assert "holds_lists" in attrs["diagnosis"]
    assert "holds_lists" not in attrs["address"]

    warnings = svc.validate_sql("SELECT COUNT(*) FROM patient WHERE diagnosis = 'SLE'", datasource="clinic")["warnings"]
    assert any("only matches rows whose whole list is 'SLE'" in w for w in warnings)
    ok = svc.validate_sql(
        "SELECT COUNT(*) FROM patient WHERE instr(',' || replace(diagnosis, ' ', '') || ',', ',SLE,') > 0", datasource="clinic"
    )
    assert not any("whole list" in w for w in ok["warnings"])
    # run_sql carries the same warning without a separate validate_sql call.
    assert any("whole list" in w for w in svc.run_sql("SELECT COUNT(*) FROM patient WHERE diagnosis = 'SLE'", datasource="clinic")["warnings"])


def test_same_field_in_two_tables_is_pointed_out(settings, tmp_path):
    svc = _modeled_clinic(settings, tmp_path)
    ctx = svc.get_query_context(["Patient", "Visit"], datasource="clinic")
    notes = ctx["same_attribute_in_several_tables"]
    assert len(notes) == 1 and "patient.ward_code" in notes[0] and "visit.ward" in notes[0]


def test_complete_value_sets_are_marked_complete(modeled):
    attrs = {a["column"]: a for a in modeled.get_term("Order")["attributes"]}
    assert set(attrs["status"]["all_values"]) == {"Delivered", "Shipped", "Placed", "Cancelled", "Returned"}
    assert "sample_values" not in attrs["status"]
    assert len(attrs["order_date"]["sample_values"]) <= 3
    assert "unique_in_sample" not in attrs["order_date"]


async def test_toolsets_limit_tools_and_instructions(settings, svc):
    answer_only = build_server(replace(settings, toolsets=frozenset({"answer"})), svc)
    full = build_server(settings, svc)
    async with Client(answer_only) as client:
        names = {t.name for t in await client.list_tools()}
    assert names and all(TOOL_GROUPS[n] == "answer" for n in names)
    assert {"get_query_context", "run_sql", "validate_sql", "lookup_values"} <= names
    assert "Keeping personal knowledge" not in answer_only.instructions
    assert "Keeping personal knowledge" in full.instructions
    async with Client(full) as client:
        assert len(await client.list_tools()) > len(names)


def test_single_primary_key_marked_and_composite_left_unmarked(settings, tmp_path):
    path = tmp_path / "keys.sqlite"
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE student (id INTEGER PRIMARY KEY, name TEXT, major TEXT);
        CREATE TABLE enrollment (
            student_id INTEGER,
            course_id INTEGER,
            grade TEXT,
            PRIMARY KEY (student_id, course_id)
        );
        """
    )
    con.execute("INSERT INTO student VALUES (1, 'Ada', 'CS'), (2, 'Alan', 'Math')")
    con.execute("INSERT INTO enrollment VALUES (1, 101, 'A'), (1, 102, 'B'), (2, 101, 'A')")
    con.commit()
    con.close()

    svc = OntologyService(settings)
    svc.add_datasource("school", f"sqlite:///{path}")
    svc.save_table_terms(
        "student",
        [{"name": "Student", "description": "One row per student.", "columns": [
            {"column": "id", "display_name": "Student ID"},
            {"column": "name", "display_name": "Name"},
            {"column": "major", "display_name": "Major"},
        ]}],
        datasource="school",
    )
    svc.save_table_terms(
        "enrollment",
        [{"name": "Enrollment", "description": "One row per student-course pair.", "columns": [
            {"column": "student_id", "display_name": "Student ID"},
            {"column": "course_id", "display_name": "Course ID"},
            {"column": "grade", "display_name": "Grade"},
        ]}],
        datasource="school",
    )

    student_attrs = {a["column"]: a for a in svc.get_term("Student", datasource="school")["attributes"]}
    assert student_attrs["id"].get("primary_key") is True
    assert "primary_key" not in student_attrs["name"]
    assert "primary_key" not in student_attrs["major"]

    enrollment_attrs = {a["column"]: a for a in svc.get_term("Enrollment", datasource="school")["attributes"]}
    assert all("primary_key" not in a for a in enrollment_attrs.values())

    ctx = svc.get_query_context(["Student", "Enrollment"], datasource="school")
    by_term = {t["name"]: t["columns"] for t in ctx["terms"]}
    id_line = next(line for line in by_term["Student"] if line.startswith("id "))
    name_line = next(line for line in by_term["Student"] if line.startswith("name "))
    assert "PRIMARY KEY" in id_line
    assert "PRIMARY KEY" not in name_line
    assert all("PRIMARY KEY" not in line for line in by_term["Enrollment"])


def test_sql_rules_include_count_distinct_and_primary_key(modeled):
    rules = guidance.SQL_RULES
    assert "COUNT(DISTINCT" in rules
    assert "COUNT(*)" in rules
    assert "PRIMARY KEY" in rules
    ctx = modeled.get_query_context(["Order"])
    assert "COUNT(DISTINCT" in ctx["sql_rules"]
    assert "PRIMARY KEY" in ctx["sql_rules"]


def test_similar_tables_warns_on_near_copies_only(settings, tmp_path):
    path = tmp_path / "warehouse.sqlite"
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER, order_date TEXT, total_amount REAL, status TEXT);
        CREATE TABLE orders_archive (id INTEGER PRIMARY KEY, customer_id INTEGER, order_date TEXT, total_amount REAL, archived_at TEXT);
        CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT, email TEXT, city TEXT);
        """
    )
    for i in range(1, 6):
        con.execute("INSERT INTO orders VALUES (?, ?, '2026-01-01', 100.0, 'open')", (i, i))
    for i in range(1, 13):
        con.execute("INSERT INTO orders_archive VALUES (?, ?, '2025-01-01', 80.0, '2026-01-01')", (i, i))
    for i in range(1, 4):
        con.execute("INSERT INTO customers VALUES (?, 'C', 'c@example.com', 'Seoul')", (i,))
    con.commit()
    con.close()

    svc = OntologyService(settings)
    svc.add_datasource("wh", f"sqlite:///{path}")
    svc.save_table_terms(
        "orders",
        [{"name": "Order", "description": "Active orders.", "columns": [
            {"column": "id", "display_name": "Order ID"},
            {"column": "customer_id", "display_name": "Customer ID"},
            {"column": "order_date", "display_name": "Order Date"},
            {"column": "total_amount", "display_name": "Total Amount"},
            {"column": "status", "display_name": "Status"},
        ]}],
        datasource="wh",
    )
    svc.save_table_terms(
        "orders_archive",
        [{"name": "Archived Order", "description": "Archived orders.", "columns": [
            {"column": "id", "display_name": "Order ID"},
            {"column": "customer_id", "display_name": "Customer ID"},
            {"column": "order_date", "display_name": "Order Date"},
            {"column": "total_amount", "display_name": "Total Amount"},
            {"column": "archived_at", "display_name": "Archived At"},
        ]}],
        datasource="wh",
    )
    svc.save_table_terms(
        "customers",
        [{"name": "Customer", "description": "Customers.", "columns": [
            {"column": "id", "display_name": "Customer ID"},
            {"column": "name", "display_name": "Name"},
            {"column": "email", "display_name": "Email"},
            {"column": "city", "display_name": "City"},
        ]}],
        datasource="wh",
    )

    order_ctx = svc.get_query_context(["Order"], datasource="wh")
    similar = order_ctx["similar_tables"]
    assert len(similar) == 1
    assert "orders (5 rows)" in similar[0]
    assert "orders_archive (12 rows)" in similar[0]
    assert "4 columns" in similar[0]
    assert "only orders has status" in similar[0]
    assert "only orders_archive has archived_at" in similar[0]
    assert "customers" not in similar[0]

    # Unrelated tables get no similar_tables key.
    customer_ctx = svc.get_query_context(["Customer"], datasource="wh")
    assert "similar_tables" not in customer_ctx

    # When both copies are requested together, the pair is reported once.
    both_ctx = svc.get_query_context(["Order", "Archived Order"], datasource="wh")
    assert len(both_ctx["similar_tables"]) == 1
