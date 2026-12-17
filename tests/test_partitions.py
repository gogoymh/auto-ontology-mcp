"""Partition keys and folded partitions (idea from NVIDIA Auto Ontology #964).

The scan reads which columns partition a table and folds the partitions PostgreSQL lists as tables
into their parent. A real PostgreSQL run is in test_postgres.py; these tests drive the same scan
through a SQLite database with the reader replaced, and the readers through recorded rows.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from auto_ontology_mcp import partitions
from auto_ontology_mcp.partitions import Partitions
from auto_ontology_mcp.service import OntologyError, OntologyService


def test_key_parts_names_plain_columns_and_keeps_expressions():
    assert partitions.key_parts("`region`,`event_day`", "mysql") == ["region", "event_day"]
    (expr,) = partitions.key_parts("YEAR(`created_at`)", "mysql")
    assert "created_at" in expr and expr.upper().startswith("YEAR(")
    (pg,) = partitions.key_parts("date_trunc('month'::text, created_at)", "postgres")
    assert "created_at" in pg and "month" in pg
    assert partitions.key_parts(None, "mysql") == [] and partitions.key_parts("  ", "mysql") == []
    assert partitions.key_parts("a ))(", "mysql") == ["a ))("]  # unparsable: shown as written


def test_postgres_reader_folds_nested_partitions_into_the_top_table():
    seen: list[str] = []

    def run(sql: str) -> list[list]:
        seen.append(sql)
        if "pg_partitioned_table" in sql:
            return [["s", "events", ["event_day"], None], ["s", "events_2025", ["region"], None],
                    ["s", "logs", [], "date_trunc('month'::text, created_at)"]]
        return [["s", "events_2024", "s", "events"], ["s", "events_2025_eu", "s", "events_2025"],
                ["s", "events_2025", "s", "events"], ["s", "logs_2024", "s", "logs"]]

    found = partitions.read("postgresql", run, ["s", "o'k"])
    assert found is not None
    assert found.keys[("s", "events")] == ["event_day"]
    assert len(found.keys[("s", "logs")]) == 1 and "created_at" in found.keys[("s", "logs")][0]
    assert found.children == {
        ("s", "events_2024"): ("s", "events"), ("s", "events_2025"): ("s", "events"),
        ("s", "events_2025_eu"): ("s", "events"), ("s", "logs_2024"): ("s", "logs"),
    }
    assert all("IN ('s', 'o''k')" in sql for sql in seen)  # schema names quoted, not interpolated raw


def test_oracle_and_mysql_readers_and_unsupported_backends():
    oracle = partitions.read(
        "oracle", lambda sql: [["APP", "SALES", "REGION"], ["APP", "SALES", "SOLD_ON"]], ["APP"]
    )
    assert oracle is not None and oracle.keys == {("APP", "SALES"): ["REGION", "SOLD_ON"]} and not oracle.children
    mysql = partitions.read("mysql", lambda sql: [["shop", "orders", "`order_day`"]], ["shop"])
    assert mysql is not None and mysql.keys == {("shop", "orders"): ["order_day"]}
    assert partitions.read("sqlite", lambda sql: [], ["main"]) is None
    assert partitions.read("duckdb", lambda sql: [], ["main"]) is None

    def broken(sql: str) -> list[list]:
        raise RuntimeError("permission denied for pg_partitioned_table")

    assert partitions.read("postgresql", broken, ["public"]) is None  # a hint never stops the scan


@pytest.fixture()
def events_db(tmp_path: Path) -> Path:
    path = tmp_path / "events.sqlite"
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE events (event_id INTEGER PRIMARY KEY, event_day TEXT, region TEXT, amount REAL);
        CREATE TABLE events_2024 (event_id INTEGER PRIMARY KEY, event_day TEXT, region TEXT, amount REAL);
        CREATE TABLE plain (id INTEGER PRIMARY KEY, note TEXT);
        CREATE VIEW recent_events AS SELECT event_id, event_day FROM events;
        INSERT INTO events VALUES (1, '2024-03-01', 'eu', 10), (2, '2025-03-01', 'us', 20);
        INSERT INTO events_2024 VALUES (1, '2024-03-01', 'eu', 10);
        INSERT INTO plain VALUES (1, 'x');
        """
    )
    con.commit()
    con.close()
    return path


def test_scan_folds_partitions_and_context_names_the_partition_key(settings, events_db, monkeypatch):
    calls: list[tuple[str, list[str]]] = []
    answer: dict[str, Partitions | None] = {
        "now": Partitions(keys={("main", "events"): ["event_day"]}, children={("main", "events_2024"): ("main", "events")})
    }

    def fake_read(backend, run, schemas):
        calls.append((backend, schemas))
        return answer["now"]

    monkeypatch.setattr(partitions, "read", fake_read)
    svc = OntologyService(settings)
    scan = svc.add_datasource("ev", f"sqlite:///{events_db}")["scan"]
    assert calls == [("sqlite", ["main"])]
    assert scan["partitions_folded"] == 1 and scan["partitioned_tables"] == 1
    tables = {t["name"]: t for t in svc.store.tables(svc.ds("ev")["id"])}
    assert set(tables) == {"events", "plain", "recent_events"}
    assert tables["plain"]["partition_key"] == [] and tables["recent_events"]["partition_key"] is None
    with pytest.raises(OntologyError):
        svc.describe_table("events_2024")

    described = svc.describe_table("events")
    assert described["partition_key"] == ["event_day"]
    assert described["partition_note"].startswith("Partitioned by event_day:")
    assert [c["column"] for c in described["columns"] if c.get("partition_key")] == ["event_day"]
    assert "partition_key" not in svc.describe_table("plain")

    svc.save_table_terms("events", [{"name": "Event", "description": "One event.", "columns": [
        {"column": "event_id", "display_name": "Event ID"}, {"column": "event_day", "display_name": "Event Day"}]}])
    (view,) = svc.get_query_context(["Event"])["terms"]
    assert view["partitioned_by"].startswith("Partitioned by event_day:")
    day_line = next(line for line in view["columns"] if line.startswith("event_day"))
    assert "partition key" in day_line
    assert not any("partition key" in line for line in view["columns"] if line.startswith("event_id"))


def test_rescan_keeps_unread_keys_and_clears_keys_a_read_drops(settings, events_db, monkeypatch):
    answer: dict[str, Partitions | None] = {"now": Partitions(keys={("main", "events"): ["event_day"]})}
    monkeypatch.setattr(partitions, "read", lambda backend, run, schemas: answer["now"])
    svc = OntologyService(settings)
    svc.add_datasource("ev", f"sqlite:///{events_db}")
    assert svc.describe_table("events")["partition_key"] == ["event_day"]

    answer["now"] = None  # the read failed or the backend declares none: what was stored stays
    assert "partitions_folded" not in svc.scan_datasource("ev")
    assert svc.describe_table("events")["partition_key"] == ["event_day"]

    answer["now"] = Partitions()  # read, and no longer partitioned
    svc.scan_datasource("ev")
    assert "partition_key" not in svc.describe_table("events")
    assert {t["name"] for t in svc.store.tables(svc.ds("ev")["id"])} >= {"events", "events_2024"}
