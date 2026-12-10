"""Columns that hold no value are proven over the whole table and said so (Auto Ontology #966).

A column NULL in every row looks like one never profiled, so a model filtering on it with
IS NOT NULL gets no rows. The scan counts such columns over the whole table, when its sample did
not read every row, stores the mark, and table views say the column held no value when scanned.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import replace

from auto_ontology_mcp.service import EMPTY_COLUMN_NOTE, OntologyService, _column_line


def _service(settings, tmp_path, rows: int, *, filled_after: int | None = None, sample_rows: int = 10) -> OntologyService:
    db = tmp_path / "empty.sqlite"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, status TEXT, cancel_reason TEXT, legacy_code TEXT)")
        con.executemany(
            "INSERT INTO orders VALUES (?, ?, NULL, ?)",
            [(i, "open", "L1" if filled_after is not None and i > filled_after else None) for i in range(1, rows + 1)],
        )
    con.close()
    svc = OntologyService(replace(settings, profile_sample_rows=sample_rows))
    svc.add_datasource("shop", f"sqlite:///{db}", description="orders")
    return svc


def _columns(svc):
    return {c["column"]: c for c in svc.describe_table("orders")["columns"]}


def test_a_column_null_in_every_row_is_marked_after_a_full_table_count(settings, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="auto_ontology_mcp")
    svc = _service(settings, tmp_path, rows=50, filled_after=30)  # the 10-row sample sees no legacy_code
    cols = _columns(svc)
    assert cols["cancel_reason"]["no_values"] == EMPTY_COLUMN_NOTE
    assert "null_fraction" not in cols["cancel_reason"]
    # NULL in the whole sample but filled further down the table: not marked.
    assert "no_values" not in cols["legacy_code"]
    assert cols["legacy_code"]["null_fraction"] == 1.0
    assert "no_values" not in cols["status"]
    assert "Columns of orders with no value: cancel_reason" in caplog.text


def test_a_sample_that_read_the_whole_table_needs_no_count(settings, tmp_path):
    svc = _service(settings, tmp_path, rows=5, sample_rows=10)
    seen: list[str] = []
    run = svc.scanner._run

    def spy(ds, sql, max_rows=None):
        seen.append(sql)
        return run(ds, sql, max_rows)

    svc.scanner._run = spy
    svc.scan_datasource("shop")
    assert not any("COUNT(" in sql and "cancel_reason" in sql for sql in seen)
    assert any("COUNT(*)" in sql for sql in seen)  # the spy saw the scan's statements
    assert _columns(svc)["cancel_reason"]["no_values"] == EMPTY_COLUMN_NOTE


def test_the_mark_goes_once_the_column_is_filled_and_on_a_failed_count(settings, tmp_path):
    svc = _service(settings, tmp_path, rows=50)
    assert "no_values" in _columns(svc)["cancel_reason"]
    with sqlite3.connect(tmp_path / "empty.sqlite") as con:
        con.execute("UPDATE orders SET cancel_reason = 'late' WHERE id = 3")
    con.close()
    svc.scan_datasource("shop")
    assert "no_values" not in _columns(svc)["cancel_reason"]

    # A count that fails leaves the column unproven, never marked.
    run = svc.scanner._run

    def failing(ds, sql, max_rows=None):
        if "COUNT(" in sql and "legacy_code" in sql:
            raise RuntimeError("timeout")
        return run(ds, sql, max_rows)

    svc.scanner._run = failing
    svc.scan_datasource("shop")
    assert "no_values" not in _columns(svc)["legacy_code"]


def test_the_query_context_line_says_the_column_held_no_value():
    line = _column_line({"column": "cancel_reason", "type": "TEXT", "no_values": EMPTY_COLUMN_NOTE, "null_fraction": 1.0})
    assert line == f"cancel_reason (TEXT, {EMPTY_COLUMN_NOTE})"
    assert _column_line({"column": "legacy_code", "type": "TEXT", "null_fraction": 1.0}) == "legacy_code (TEXT, 100% null)"


def test_pii_columns_are_never_counted(settings, tmp_path):
    db = tmp_path / "pii.sqlite"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE people (id INTEGER PRIMARY KEY, email TEXT)")
        con.executemany("INSERT INTO people VALUES (?, NULL)", [(i,) for i in range(1, 51)])
    con.close()
    svc = OntologyService(replace(settings, profile_sample_rows=10))
    svc.add_datasource("crm", f"sqlite:///{db}")
    email = {c["column"]: c for c in svc.describe_table("people", "crm")["columns"]}["email"]
    assert "pii" in email and "no_values" not in email
