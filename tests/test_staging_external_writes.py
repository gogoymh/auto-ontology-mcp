"""A rollback undoes the staging's own writes and nothing else (AOM-257).

Two services on one home stand for two sessions: A stages, B saves through the usual tools meanwhile.
The journal sits under every write path, so the last test walks the registered write tools and fails
when one is added without a call here.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from auto_ontology_mcp import journal
from auto_ontology_mcp.errors import OntologyError
from auto_ontology_mcp.security import REQUEST_PRINCIPAL, AccessPolicy
from auto_ontology_mcp.server import build_server
from auto_ontology_mcp.service import OntologyService
from auto_ontology_mcp.staging import Staging

# Moves with every call, follows the clock, or is worked out again by every scan.
LOGS = {"meta", "changelog", "query_log", "catalog_column_value"}
CLOCK = {
    "profiled_at", "scanned_at", "updated_at", "cardinality", "row_count", "distinct_in_sample", "null_fraction",
    "is_unique", "holds_no_value", "sample_values", "value_set_complete", "min_value", "max_value", "format",
    "value_index_complete",
}


@pytest.fixture()
def home(settings, demo_path, tmp_path: Path):
    quiet = replace(settings, semantic_search=False, scan_tables=(), pii_columns=())
    a = OntologyService(quiet)
    a.add_datasource("demo", f"sqlite:///{demo_path}")
    a.knowledge.define_entity(
        "Ledger", [{"name": "entry_key", "type": "text"}, {"name": "amount", "type": "integer"}], table="ledger", keys=["entry_key"]
    )
    a.knowledge.add_records("Ledger", [{"entry_key": "base", "amount": 100}, {"entry_key": "old", "amount": 7}], source={"title": "seed"})
    return quiet


def _sql(svc: OntologyService, sql: str) -> list[list[Any]]:
    return svc.run_sql(sql, datasource="knowledge")["rows"]


def _dump(svc: OntologyService) -> dict[str, Any]:
    """Every row of both stores, without logs and clock columns, and without the journal."""
    out: dict[str, Any] = {}
    for path in (svc.store.path, svc.knowledge.path):
        con = sqlite3.connect(path)
        con.row_factory = sqlite3.Row
        names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        virtual = tuple(f"{n}_" for n in names if n.endswith("_fts"))
        for n in names:
            if n in LOGS or n in journal.JOURNAL_TABLES or n.startswith("sqlite_") or n.startswith(virtual):
                continue
            rows = [{k: r[k] for k in r.keys() if k not in CLOCK} for r in con.execute(f'SELECT * FROM "{n}"')]
            out[f"{path.name}:{n}"] = sorted(json.dumps(r, sort_keys=True, default=str) for r in rows)
        out[f"{path.name}:objects"] = sorted(
            r[0] for r in con.execute("SELECT name FROM sqlite_master") if "_aom_staging" not in r[0] and "autoindex__aom" not in r[0]
        )
        con.close()
    return out


def _journal_left(svc: OntologyService) -> list[str]:
    left = []
    for path in (svc.store.path, svc.knowledge.path):
        with sqlite3.connect(path) as con:
            left += [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE name LIKE '%aom_staging%'")]
        con.close()
    return left


def test_rollback_keeps_every_kind_of_foreign_write(home):
    a, b = OntologyService(home), OntologyService(home)
    a.staging.begin("A", owner="alice")
    a.knowledge.add_records("Ledger", [{"entry_key": "from_a", "amount": 1}])
    b.knowledge.save_concept("Churn Risk", "How likely a customer is to leave.")
    b.knowledge.save_passages([{"text": "The zebra clause ends in May.", "heading": "Terms"}], source={"title": "contract"})
    b.knowledge.add_records("Ledger", [{"entry_key": "from_b", "amount": 900}], source={"title": "b"})
    b.knowledge.edit_records("Ledger", "update", [1], values={"amount": 555})
    b.knowledge.define_entity("Gadget", [{"name": "gname", "type": "text"}], table="gadgets", keys=["gname"])
    b.save_glossary([{"name": "MRR", "definition": "monthly recurring revenue"}], datasource="demo")
    b.save_example_query("how many orders", "SELECT COUNT(*) FROM orders", datasource="demo")
    b.set_relationship("add", source="orders.sales_rep_id", target="employees.employee_id", role="sales rep", datasource="demo")

    out = a.staging.rollback("try again", owner="alice")
    assert out["rolled_back"] is True
    assert out["conflicts"] == []
    assert out["preserved_external_writes"] >= 8

    c = OntologyService(home)
    assert "Churn Risk" in {t["name"] for t in c.list_terms("knowledge")["terms"]}
    hits = c.knowledge.search_text("zebra")["hits"]
    assert len(hits) == 1 and "zebra" in json.dumps(hits[0], ensure_ascii=False)
    assert _sql(c, "SELECT entry_key, amount FROM ledger ORDER BY id") == [["base", 555], ["old", 7], ["from_b", 900]]
    assert _sql(c, "SELECT s.title FROM ledger l JOIN sources s ON s.id = l._source_id WHERE l.entry_key = 'from_b'") == [["b"]]
    c.knowledge.add_records("Gadget", [{"gname": "works"}])
    assert _sql(c, "SELECT gname FROM gadgets") == [["works"]]
    assert c.store.scalar("SELECT definition FROM glossary WHERE name = 'MRR'") == "monthly recurring revenue"
    assert c.store.scalar("SELECT COUNT(*) FROM example_query WHERE question = 'how many orders'") == 1
    assert c.store.scalar("SELECT COUNT(*) FROM relationship WHERE role = 'sales rep' AND status = 'accepted'") == 1
    assert _journal_left(c) == []


def test_foreign_delete_and_update_survive_rollback(home):
    a, b = OntologyService(home), OntologyService(home)
    b.save_glossary([{"name": "ARR", "definition": "annual recurring revenue"}], datasource="demo")
    a.staging.begin("A", owner="alice")
    b.knowledge.edit_records("Ledger", "delete", [2])
    b.save_glossary(delete=["ARR"], datasource="demo")
    b.knowledge.edit_records("Ledger", "update", [1], values={"amount": 1})
    b.knowledge.edit_records("Ledger", "update", [1], values={"amount": 2})
    b.knowledge.define_entity("Ledger", [{"name": "memo", "type": "text"}])
    b.knowledge.edit_records("Ledger", "update", [1], values={"memo": "checked"})
    out = a.staging.rollback(owner="alice")
    assert out["conflicts"] == []
    c = OntologyService(home)
    assert _sql(c, "SELECT id, entry_key, amount, memo FROM ledger") == [[1, "base", 2, "checked"]]
    assert c.store.scalar("SELECT COUNT(*) FROM glossary WHERE name = 'ARR'") == 0


def test_stagers_own_writes_are_undone(home):
    a, b = OntologyService(home), OntologyService(home)
    before = _dump(a)
    a.staging.begin("A", owner="alice")
    a.knowledge.save_concept("Draft Idea", "Not ready.")
    a.knowledge.define_entity("Widget", [{"name": "wname", "type": "text"}], table="widgets")
    a.knowledge.add_records("Widget", [{"wname": "w"}], source={"title": "a"})
    a.knowledge.edit_records("Ledger", "delete", [1])
    a.save_glossary([{"name": "TMP", "definition": "x"}], datasource="demo")
    assert _dump(a) != before
    out = a.staging.rollback(owner="alice")
    assert out["preserved_external_writes"] == 0 and out["conflicts"] == []
    assert out["changes_undone"] >= 5
    assert _dump(a) == before

    # The same with another session writing: only its row is added.
    a.staging.begin("A", owner="alice")
    a.knowledge.edit_records("Ledger", "update", [2], values={"amount": 70})
    a.knowledge.add_records("Ledger", [{"entry_key": "from_a", "amount": 1}])
    b.knowledge.add_records("Ledger", [{"entry_key": "from_b", "amount": 900}])
    a.staging.rollback(owner="alice")
    assert _sql(b, "SELECT id, entry_key, amount FROM ledger") == [[1, "base", 100], [2, "old", 7], [4, "from_b", 900]]

    # A commit keeps both and leaves no journal behind.
    a.staging.begin("A", owner="alice")
    b.knowledge.save_concept("Kept", "By B.")
    a.staging.commit(force=True, owner="alice")
    assert "Kept" in {t["name"] for t in a.list_terms("knowledge")["terms"]}
    assert _journal_left(a) == []


def test_conflicting_row_is_reported(home):
    a, b = OntologyService(home), OntologyService(home)
    a.staging.begin("A", owner="alice")
    a.knowledge.edit_records("Ledger", "update", [1], values={"amount": 1})
    b.knowledge.edit_records("Ledger", "update", [1], values={"amount": 555})
    a.knowledge.edit_records("Ledger", "update", [1], values={"amount": 2})  # the stager wrote last: B's value still wins
    out = a.staging.rollback(owner="alice")
    rows = [c for c in out["conflicts"] if c["table"] == "ledger"]
    assert [c["id"] for c in rows] == [1] and "amount" in rows[0]["columns"]
    assert _sql(b, "SELECT amount FROM ledger WHERE id = 1") == [[555]]


def test_foreign_rows_that_need_a_staged_row_keep_it(home):
    a, b = OntologyService(home), OntologyService(home)
    a.staging.begin("A", owner="alice")
    a.knowledge.define_entity("Shop", [{"name": "sname", "type": "text"}], table="shops", keys=["sname"])
    a.knowledge.add_records("Shop", [{"sname": "only A"}])
    a.knowledge.save_concept("Base Idea", "By A.")
    b.knowledge.add_records("Shop", [{"sname": "by B"}], source={"title": "b"})
    b.knowledge.save_concept("Next Idea", "By B.", relations=[{"relation": "depends_on", "target": "Base Idea"}])
    out = a.staging.rollback(owner="alice")
    assert _sql(b, "SELECT sname FROM shops") == [["by B"]]
    assert {c["table"] for c in out["conflicts"]} >= {"shops", "term"}
    assert _sql(b, "SELECT from_term, relation, to_term FROM term_relations") == [["Next Idea", "depends_on", "Base Idea"]]
    OntologyService(home).knowledge.add_records("Shop", [{"sname": "later"}])


def test_reused_id_gets_a_free_one_and_keeps_its_references(home):
    a, b = OntologyService(home), OntologyService(home)
    a.knowledge.define_entity("Line", [{"name": "what", "type": "text"}, {"name": "ledger", "type": "ref:Ledger"}], table="lines", keys=["what"])
    a.staging.begin("A", owner="alice")
    a.knowledge.edit_records("Ledger", "delete", [2])
    b.knowledge.add_records("Ledger", [{"entry_key": "from_b", "amount": 900}])  # SQLite hands out id 2 again
    b.knowledge.add_records("Line", [{"what": "x", "ledger": "from_b"}])
    out = a.staging.rollback(owner="alice")
    assert _sql(b, "SELECT id, entry_key FROM ledger") == [[1, "base"], [2, "old"], [3, "from_b"]]
    assert _sql(b, "SELECT l.entry_key FROM lines x JOIN ledger l ON l.id = x.ledger_id") == [["from_b"]]
    assert [c.get("new_id") for c in out["conflicts"] if c["table"] == "ledger"] == [3]


def test_name_the_staging_freed_is_kept_by_the_other_session(home):
    a, b = OntologyService(home), OntologyService(home)
    b.save_glossary([{"name": "ARR", "definition": "old"}], datasource="demo")
    a.staging.begin("A", owner="alice")
    a.save_glossary(delete=["ARR"], datasource="demo")
    b.save_glossary([{"name": "ARR", "definition": "by B"}], datasource="demo")
    out = a.staging.rollback(owner="alice")
    assert b.store.all("SELECT definition FROM glossary WHERE name = 'ARR'") == [{"definition": "by B"}]
    assert any(c["table"] == "glossary" for c in out["conflicts"])


def test_knowledge_store_created_by_another_session_survives(settings):
    quiet = replace(settings, semantic_search=False)
    a, b = OntologyService(quiet), OntologyService(quiet)
    a.staging.begin("first", owner="alice")
    assert not a.knowledge.path.exists()
    b.knowledge.define_entity("Note", [{"name": "title", "type": "text"}], table="notes", keys=["title"])
    b.knowledge.add_records("Note", [{"title": "by B"}], source={"title": "b"})
    a.knowledge.add_records("Note", [{"title": "by A"}], source={"title": "a"})
    a.staging.rollback(owner="alice")
    assert _sql(OntologyService(quiet), "SELECT title FROM notes") == [["by B"]]


def test_failed_replay_keeps_journal(home, monkeypatch):
    a, b = OntologyService(home), OntologyService(home)
    a.staging.begin("A", owner="alice")
    a.knowledge.add_records("Ledger", [{"entry_key": "from_a", "amount": 1}])
    b.knowledge.add_records("Ledger", [{"entry_key": "from_b", "amount": 900}])
    live = _dump(b)

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    swap = Staging._swap
    done: list[int] = []

    def second_swap_fails(src, dst):
        if done:
            broken()
        done.append(1)
        swap(src, dst)

    for where in ("replay", "swap"):
        with monkeypatch.context() as m:
            if where == "replay":
                m.setattr(journal.Replay, "_apply", broken)
            else:
                m.setattr(Staging, "_swap", staticmethod(second_swap_fails))
            with pytest.raises(OntologyError, match="nothing was undone") as err:
                a.staging.rollback(owner="alice")
        assert str(a.staging.dir) in str(err.value) and journal.JOURNAL in str(err.value)
        assert _dump(b) == live, where
        assert (a.staging.dir / "knowledge.sqlite").exists() and (a.staging.dir / "pre_rollback" / "knowledge.sqlite").exists()
        assert _journal_left(a), "the journal must still say whose rows are whose"
        assert a.staging.status()["open"] is True

    a.staging.rollback(owner="alice")  # the cause is gone: the same staging still rolls back
    assert _sql(b, "SELECT entry_key FROM ledger ORDER BY id") == [["base"], ["old"], ["from_b"]]


def test_two_authenticated_users_of_one_server_are_two_sessions(home):
    svc = OntologyService(home)
    svc._access_policy = AccessPolicy.from_dict({"users": {"alice": {"role": "modeler"}, "bob": {"role": "modeler"}}})

    def as_user(name: str, call):
        token = REQUEST_PRINCIPAL.set(name)
        try:
            return call()
        finally:
            REQUEST_PRINCIPAL.reset(token)

    begun = as_user("alice", lambda: svc.staging.begin("A"))
    assert begun["owner"] == "alice" and "'alice'" in begun["sessions"]
    as_user("alice", lambda: svc.knowledge.add_records("Ledger", [{"entry_key": "from_a", "amount": 1}]))
    as_user("bob", lambda: svc.knowledge.add_records("Ledger", [{"entry_key": "from_b", "amount": 2}]))
    with pytest.raises(OntologyError, match="owned by alice"):
        as_user("bob", lambda: svc.staging.rollback(owner="alice"))  # naming the owner is not being the owner
    as_user("alice", lambda: svc.staging.rollback())
    assert svc.store.datasource_by_name("knowledge")
    con = sqlite3.connect(svc.knowledge.path)
    assert [r[0] for r in con.execute("SELECT entry_key FROM ledger ORDER BY id")] == ["base", "old", "from_b"]
    con.close()

    # Clients behind one shared token cannot be told apart, and begin says so.
    svc.serves_http = True
    note = svc.staging.begin("shared")["sessions"]
    assert "cannot be told apart" in note
    svc.staging.rollback()


# ------------------------------------------------------------------------------- every write tool
OA = {
    "source": {"title": "staff.md", "kind": "note", "original_text": "# Staff\nAda leads Research."},
    "entities": [{"name": "Person", "table": "persons", "columns": [{"name": "name", "type": "text"}], "keys": ["name"]}],
    "records": [{"entity": "Person", "rows": [{"name": "Ada"}]}],
    "concepts": [{"name": "Research", "description": "A department."}],
    "passages": [{"heading": "Staff", "text": "Ada leads Research.", "terms": ["Research"]}],
    "glossary": [], "held": [],
}
LEAN = {
    "term_relations": [{"name": "Ledger", "relation": "related_to", "target": "Balance", "description": "checked"}],
    "relationships": [{"source": "ledger.entry_key", "target": "sources.title", "description": "checked"}],
    "skipped": [],
}


def _write_calls(svc: OntologyService, tmp: Path) -> dict[str, dict[str, Any]]:
    """One call of every registered write tool, as another session would make it."""
    (tmp / "targets.csv").write_text("state,target\nOhio,1\n", encoding="utf-8")
    vault = svc.knowledge.vault_root / "notes"
    vault.mkdir(parents=True)
    (vault / "Idea.md").write_text("# Idea\nLinks to [[Other]].\n", encoding="utf-8")
    term = {"name": "Sales Region", "description": "A region.", "columns": [
        {"column": "region_id", "display_name": "ID"}, {"column": "region_name", "display_name": "Name"}]}
    return {
        "add_datasource": {"name": "targets", "url": str(tmp / "targets.csv")},
        "scan_datasource": {"datasource": "demo", "pii_columns": ["customers.customer_name"]},
        "save_table_terms": {"table": "states", "terms": [{**term, "name": "State", "columns": [
            {"column": c, "display_name": c} for c in ("state_id", "state_name", "state_code")]}], "datasource": "demo"},
        "set_relationship": {"action": "add", "source": "orders.sales_rep_id", "target": "employees.employee_id", "role": "rep", "datasource": "demo"},
        "save_sql_attribute": {"term": "Region", "name": "Regions", "expression": "COUNT(*)", "description": "n", "datasource": "demo"},
        "update_term": {"term": "Region", "description": "A sales region of B.", "datasource": "demo"},
        "save_glossary": {"entries": [{"name": "MRR", "definition": "monthly"}], "datasource": "demo"},
        "define_entity": {"name": "Gadget", "table": "gadgets", "columns": [{"name": "gname"}]},
        "add_records": {"entity": "Ledger", "records": [{"entry_key": "b", "amount": 9}], "source": {"title": "b"}},
        "edit_records": {"entity": "Ledger", "action": "update", "ids": [1], "values": {"amount": 5}},
        "resolve_conflict": {"conflict_id": 1, "decision": "accept_incoming"},
        "save_concept": {"name": "Churn", "description": "Leaving.", "relations": [{"relation": "related_to", "target": "Ledger"}]},
        "save_passages": {"passages": [{"text": "A quote.", "terms": ["Quote Term"]}], "source": {"title": "doc"}},
        "index_vault": {"path": "notes"},
        "export_wiki": {"datasource": "knowledge"},
        "save_example_query": {"question": "orders?", "sql": "SELECT COUNT(*) FROM orders", "datasource": "demo"},
        "import_ontology": {"document": svc.export_ontology("demo")["document"].replace("A sales region", "An imported region"), "datasource": "demo"},
        "save_golden_query": {"name": "g", "sql": "SELECT 1 AS n", "datasource": "demo"},
        "revalidate_impacted": {"tables": ["orders"], "datasource": "demo"},
        "register_report": {"name": "r2", "sql": "SELECT COUNT(*) FROM orders", "datasource": "demo"},
        "verify_source_authority": {"source_id": 1, "authority": "official", "verified_by": "rev"},
        "ingest_ontology_anything": {"payload": json.dumps(OA)},
        "apply_lean_mappings": {"mappings": json.dumps(LEAN)},
    }


@pytest.fixture()
def shared(home, tmp_path):
    """A home with a Term, a report and an open conflict for the write tools to work on."""
    svc = OntologyService(home)
    svc.save_table_terms("regions", [{"name": "Region", "description": "A sales region.", "columns": [
        {"column": "region_id", "display_name": "ID"}, {"column": "region_name", "display_name": "Name"}]}], datasource="demo")
    from auto_ontology_mcp import impact

    impact.register_report(svc, "r1", "SELECT COUNT(*) FROM orders", datasource="demo")
    svc.knowledge.add_records("Ledger", [{"entry_key": "base", "amount": 3}], source={"title": "rumor"}, on_conflict="flag")
    return home, _write_calls(svc, tmp_path)


async def _write_tools(settings) -> set[str]:
    async with Client(build_server(settings, OntologyService(settings))) as client:
        return {t.name for t in await client.list_tools() if not t.annotations.read_only_hint} - {"stage_changes"}


async def test_every_write_tool_is_covered(shared):
    """Whatever a write tool of another session saves is still there after the rollback, row for row."""
    settings, calls = shared
    tools = await _write_tools(settings)
    assert tools == set(calls), f"add a call for {sorted(tools - set(calls))}; drop {sorted(set(calls) - tools)}"
    a, b = OntologyService(settings), OntologyService(settings)
    async with Client(build_server(settings, b)) as client:
        for name in sorted(calls):
            before = _dump(b)
            a.staging.begin(name, owner="alice")
            await client.call_tool(name, calls[name])
            live = _dump(b)
            if name not in ("export_wiki",):  # writes files only
                assert live != before, f"{name} wrote nothing: give it a call that does"
            out = a.staging.rollback(owner="alice")
            assert out["conflicts"] == [], name
            after = _dump(b)
            assert after.keys() == live.keys(), name
            differing = {k: (sorted(set(live[k]) - set(v)), sorted(set(v) - set(live[k]))) for k, v in after.items() if live[k] != v}
            assert differing == {}, f"{name} (lost, gained): {differing}"


async def test_exclusive_blocks_every_write_tool(shared):
    settings, calls = shared
    a, b = OntologyService(settings), OntologyService(settings)
    a.staging.begin("alone", owner="alice", exclusive=True)
    before = _dump(b)
    async with Client(build_server(settings, b)) as client:
        for name in sorted(await _write_tools(settings)):
            with pytest.raises(ToolError, match="exclusively locked"):
                await client.call_tool(name, calls.get(name, {}))
            assert _dump(b) == before, name
        # Reading goes on, its query log included.
        rows = (await client.call_tool("run_sql", {"sql": "SELECT entry_key FROM ledger ORDER BY id", "datasource": "knowledge"})).data["rows"]
        assert rows == [["base"], ["old"]]
    # The stores refuse as well, for callers that go around the tools.
    with pytest.raises(OntologyError, match="exclusively locked"):
        b.save_glossary([{"name": "MRR", "definition": "x"}], datasource="demo")
    with pytest.raises(OntologyError, match="exclusively locked"):
        with b.knowledge._write() as con:
            con.execute("CREATE TABLE sneaky (id INTEGER PRIMARY KEY)")
    assert _dump(b) == before
    a.save_glossary([{"name": "MRR", "definition": "the stager may write"}], datasource="demo")
    a.staging.rollback(owner="alice")
    b.save_glossary([{"name": "MRR", "definition": "after"}], datasource="demo")


def test_backup_taken_during_a_staging_does_not_carry_the_journal(home, tmp_path):
    from auto_ontology_mcp.backup import create_backup, restore_backup

    a = OntologyService(home)
    a.staging.begin("A")
    create_backup(a, tmp_path / "bak")
    with pytest.raises(OntologyError, match="staging is open"):
        restore_backup(a, tmp_path / "bak")
    a.staging.rollback()
    for name in ("ontology.db", "knowledge.sqlite"):
        con = sqlite3.connect(tmp_path / "bak" / name)
        assert not journal.installed(con)
        con.close()
