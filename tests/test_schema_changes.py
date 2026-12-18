"""The MCP rescan reports and remembers changes to the physical schema."""

import json
import sqlite3
from dataclasses import replace

import pytest
from fastmcp import Client

from auto_ontology_mcp.server import build_server
from auto_ontology_mcp.service import OntologyService


@pytest.fixture
def catalog(settings, tmp_path):
    db = tmp_path / "sales.sqlite"
    with sqlite3.connect(db) as con:
        con.executescript("""
            CREATE TABLE orders (id INTEGER, amount INTEGER, obsolete TEXT);
            CREATE TABLE regions (id INTEGER PRIMARY KEY);
            CREATE TABLE staging (id INTEGER);
            CREATE VIEW daily AS SELECT id FROM orders;
        """)
    service = OntologyService(settings)
    service.add_datasource("sales", f"sqlite:///{db}", scan=True)
    return db, build_server(settings, service)


async def test_rescan_records_changed_shape(catalog):
    db, server = catalog
    async with Client(server) as client:
        for table in ("orders", "regions"):
            await client.call_tool("register_report", {
                "datasource": "sales", "name": table, "sql": f"SELECT id FROM {table}",
            })
        with sqlite3.connect(db) as con:
            con.executescript("""
                DROP VIEW daily;
                DROP TABLE orders;
                CREATE TABLE orders (id INTEGER PRIMARY KEY, amount TEXT NOT NULL, obsolete TEXT);
                CREATE TABLE daily (id INTEGER);
            """)
        result = (await client.call_tool("scan_datasource", {"datasource": "sales", "profile": False})).data
        diff = result["schema_diff"]
        assert diff["changed_tables"] == [
            {"schema": "", "table": "daily", "changes": {"table_type": {"before": "view", "after": "table"}}},
            {"schema": "", "table": "orders", "changes": {"pk": {"before": [], "after": ["id"]}}},
        ]
        assert diff["changed_columns"] == [
            {"schema": "", "table": "orders", "column": "amount", "changes": {
                "data_type": {"before": "INTEGER", "after": "TEXT"},
                "is_nullable": {"before": True, "after": False},
            }},
        ]
        events = (await client.call_tool("list_change_events", {"kind": "schema_change"})).data["events"]
        assert len(events) == 1
        assert events[0]["id"] == result["change_event_id"]
        assert events[0]["diff"] == diff
        assert events[0]["impact"]["reports"] == 1


async def test_rescan_records_only_scanned_tables(catalog):
    db, server = catalog
    with sqlite3.connect(db) as con:
        con.executescript("""
            ALTER TABLE orders DROP COLUMN obsolete;
            ALTER TABLE orders ADD COLUMN placed TEXT;
            DROP TABLE staging;
            DROP TABLE regions;
            CREATE TABLE invoices (id INTEGER);
        """)
    async with Client(server) as client:
        result = (await client.call_tool("scan_datasource", {
            "datasource": "sales", "profile": False, "tables": ["orders", "staging", "invoices"],
        })).data
        diff = result["schema_diff"]
        assert diff["added_tables"] == [{"schema": "", "table": "invoices"}]
        assert diff["removed_tables"] == [{"schema": "", "table": "staging"}]
        assert diff["added_columns"] == [{"schema": "", "table": "orders", "column": "placed"}]
        assert diff["removed_columns"] == [{"schema": "", "table": "orders", "column": "obsolete"}]
        assert diff["changed_tables"] == diff["changed_columns"] == []
        kept = await client.call_tool("describe_table", {"datasource": "sales", "table": "regions"})
        assert kept.data["table"] == "regions"


async def test_rescan_does_not_repeat_schema_event(catalog):
    db, server = catalog
    async with Client(server) as client:
        args = {"datasource": "sales", "profile": False}
        with sqlite3.connect(db) as con:
            con.execute("ALTER TABLE orders ADD COLUMN channel TEXT")
        first = (await client.call_tool("scan_datasource", args)).data
        again = (await client.call_tool("scan_datasource", args)).data
        assert first["change_event_id"]
        assert again["change_event_id"] is None
        assert not any(again["schema_diff"].values())
        events = (await client.call_tool("list_change_events", {"kind": "schema_change"})).data["events"]
        assert [event["id"] for event in events] == [first["change_event_id"]]


async def test_change_events_respect_datasource_grants(settings, tmp_path):
    policy = tmp_path / "access.json"
    policy.write_text(json.dumps({"users": {
        "admin": {"role": "admin"},
        "reader": {"role": "viewer", "datasources": ["sales"]},
    }}))
    admin_settings = replace(settings, access_policy_path=policy, user="admin")
    service = OntologyService(admin_settings)
    for name in ("sales", "private"):
        db = tmp_path / f"{name}.sqlite"
        with sqlite3.connect(db) as con:
            con.execute("CREATE TABLE orders (id INTEGER)")
        service.add_datasource(name, f"sqlite:///{db}")
        with sqlite3.connect(db) as con:
            con.execute(f"ALTER TABLE orders ADD COLUMN {name}_amount INTEGER")
        service.scan_datasource(name, profile=False)

    reader_settings = replace(admin_settings, user="reader")
    async with Client(build_server(reader_settings)) as client:
        result = await client.call_tool("list_change_events", {"kind": "schema_change", "limit": 1})
        assert [event["target"] for event in result.data["events"]] == ["sales"]
