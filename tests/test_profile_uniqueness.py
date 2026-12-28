from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from auto_ontology_mcp.datasources import QueryResult
from auto_ontology_mcp.service import OntologyService


@pytest.fixture
def source(settings, tmp_path):
    db = tmp_path / "source.sqlite"
    service = OntologyService(replace(settings, profile_sample_rows=10))
    return db, service


def _items(db: Path, last_id: int | None) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE items (id INTEGER)")
        conn.executemany("INSERT INTO items VALUES (?)", [(i,) for i in range(1, 11)] + [(last_id,)])


@pytest.mark.parametrize(("last_id", "expected"), [(1, []), (None, []), (11, ["id"])])
def test_inferred_key_checks_rows_beyond_sample(source, last_id, expected):
    db, service = source
    _items(db, last_id)
    service.add_datasource("source", f"sqlite:///{db}", scan=False)
    service.scan_datasource("source")
    table = service.describe_table("items")
    assert table["primary_key"] == expected
    assert table["columns"][0]["unique_in_sample"]


def test_rescan_retracts_only_invalid_inferred_key(source):
    db, service = source
    _items(db, 11)
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """
            CREATE TABLE other_items AS SELECT id FROM items;
            CREATE TABLE line_items (id INTEGER PRIMARY KEY, item_id INTEGER);
            INSERT INTO line_items SELECT id, id FROM items;
            """
        )
    service.add_datasource("source", f"sqlite:///{db}")
    assert service.describe_table("items")["primary_key_inferred"]
    assert service.describe_table("other_items")["primary_key_inferred"]

    def joins_to_items():
        return {r["source"] for r in service.describe_table("items")["relationships"] if r["target"] == "items.id"}

    assert "line_items.item_id" in joins_to_items()
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO items VALUES (1)")
        conn.execute("INSERT INTO other_items VALUES (1)")
    service.scan_datasource("source", tables=["items", "line_items"])

    items = service.describe_table("items")
    assert items["primary_key"] == []
    assert not items["primary_key_inferred"]
    assert not joins_to_items()
    declared = service.describe_table("line_items")
    assert declared["primary_key"] == ["id"]
    assert not declared["primary_key_inferred"]
    assert service.describe_table("other_items")["primary_key"] == ["id"]
    assert service.describe_table("other_items")["primary_key_inferred"]


@pytest.mark.parametrize("failure", ["database_error", "incomplete_result"])
def test_unverified_key_is_not_inferred(source, monkeypatch, failure):
    db, service = source
    _items(db, 11)
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """
            ALTER TABLE items ADD COLUMN item_code INTEGER;
            UPDATE items SET item_code = id;
            CREATE TABLE others AS SELECT id FROM items;
            """
        )
    service.add_datasource("source", f"sqlite:///{db}")
    assert service.describe_table("items")["primary_key"] == ["id"]
    run = service.connections.run_readonly
    probes = []

    def run_readonly(datasource, sql, **kwargs):
        if 'COUNT(DISTINCT "id")' in sql and 'FROM "items"' in sql:
            probes.append(sql)
            if failure == "database_error":
                raise sqlite3.OperationalError("cannot compare id")
            result = run(datasource, sql, **kwargs)
            row = result.rows[0].copy()
            row[2] = None  # the driver returned no distinct count for id
            return QueryResult(result.columns, [row], truncated=False)
        return run(datasource, sql, **kwargs)

    monkeypatch.setattr(service.connections, "run_readonly", run_readonly)
    service.scan_datasource("source")

    assert service.describe_table("items")["primary_key"] == ["item_code"]
    assert service.describe_table("others")["primary_key"] == ["id"]
    assert 'COUNT(DISTINCT "item_code")' in probes[0]


def test_uniqueness_probe_skips_pii_and_complete_samples(source, monkeypatch):
    db, service = source
    _items(db, 11)
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """
            ALTER TABLE items ADD COLUMN email TEXT;
            ALTER TABLE items ADD COLUMN document BLOB;
            UPDATE items SET email = id || '@example.test', document = CAST(id AS BLOB);
            CREATE TABLE complete AS SELECT id FROM items WHERE id <= 10;
            CREATE TABLE singleton AS SELECT id FROM items WHERE id = 1;
            """
        )
    service.add_datasource("source", f"sqlite:///{db}", scan=False, pii_columns=["items.email"])
    run = service.connections.run_readonly
    probes = []

    def run_readonly(datasource, sql, **kwargs):
        if "COUNT(DISTINCT" in sql:
            probes.append(sql)
        return run(datasource, sql, **kwargs)

    monkeypatch.setattr(service.connections, "run_readonly", run_readonly)
    service.scan_datasource("source")

    assert len(probes) == 1
    assert 'FROM "items"' in probes[0]
    assert 'COUNT(DISTINCT "id")' in probes[0]
    assert '"email"' not in probes[0]
    assert '"document"' not in probes[0]
    for table in ("items", "complete", "singleton"):
        assert service.describe_table(table)["primary_key"] == ["id"]
