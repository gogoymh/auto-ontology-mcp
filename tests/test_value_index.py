"""The local value index: filled by a scan, answered from, aged out, and kept clear of PII."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from auto_ontology_mcp.catalog import PiiPatterns
from auto_ontology_mcp.config import Settings
from auto_ontology_mcp.service import OntologyService


def _database(path) -> str:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE items (item_id INTEGER PRIMARY KEY, label TEXT, secret TEXT, n INTEGER)")
    rows = []
    for i in range(200):
        # label: 40 distinct values, the first five made common so they are the stored samples
        if i < 150:
            label = f"value {i % 5}"
        else:
            label = f"value {5 + (i - 150) % 35}"
        rows.append((i, label, f"secret {i % 5}", i % 7))
    con.executemany("INSERT INTO items VALUES (?, ?, ?, ?)", rows)
    con.commit()
    con.close()
    return f"sqlite:///{path}"


def _service(tmp_path, demo_db, **settings_kwargs) -> OntologyService:
    home = tmp_path / "home"
    settings = replace(
        Settings.from_env(), home=home, store_path=home / "ontology.db", token=None, vault=None,
        profile_sample_rows=200, **settings_kwargs,
    )
    svc = OntologyService(settings)
    svc.add_datasource("items", _database(demo_db))
    svc.save_table_terms(
        "items",
        [{
            "name": "Item",
            "description": "One item.",
            "columns": [
                {"column": "label", "display_name": "Label"},
                {"column": "secret", "display_name": "Secret"},
            ],
        }],
    )
    return svc


def _column(svc, name: str) -> dict:
    ds = svc.ds()
    table = next(t for t in svc.store.tables(ds["id"]) if t["name"] == "items")
    return next(c for c in svc.store.columns(table["id"]) if c["name"] == name)


def test_a_scan_indexes_the_values_of_a_small_text_column(tmp_path):
    svc = _service(tmp_path, tmp_path / "items.sqlite")
    svc.scan_datasource("items")

    label = _column(svc, "label")
    values = svc.store.column_values([label["id"]])
    assert label["value_index_complete"] == 1
    assert len(values[label["id"]]) == 40
    assert "value 39" in values[label["id"]]


def test_an_answerable_question_matches_an_indexed_value_without_a_remote_query(tmp_path, monkeypatch):
    svc = _service(tmp_path, tmp_path / "items.sqlite")
    svc.scan_datasource("items")

    def explode(*args, **kwargs):
        raise AssertionError("the local index should have answered this")

    monkeypatch.setattr(svc, "_run", explode)
    hits = svc._value_hits(svc.ds(), "value 39", [8])

    assert hits and hits[0]["column"] == "items.label"
    assert "value 39" in hits[0]["values"]


def test_a_catalog_past_its_age_falls_back_to_the_remote_probe(tmp_path, monkeypatch):
    svc = _service(tmp_path, tmp_path / "items.sqlite")
    svc.scan_datasource("items")
    ds = svc.ds()
    stale = (datetime.now(UTC) - timedelta(days=30)).replace(microsecond=0).isoformat()
    svc.store.update("datasource", ds["id"], {"scanned_at": stale})

    calls = []

    def fake_run(ds_arg, sql, max_rows=None):
        calls.append(sql)
        return [["value 39"]]

    monkeypatch.setattr(svc, "_run", fake_run)
    hits = svc._value_hits(svc.ds(), "value 39", [8])

    assert calls, "the stale index must not answer on its own"
    assert any(hit["column"] == "items.label" for hit in hits)


def test_a_pii_column_is_never_indexed(tmp_path):
    svc = _service(tmp_path, tmp_path / "items.sqlite")
    svc.scanner.scan(svc.ds(), pii=PiiPatterns.parse("items.secret"))

    secret = _column(svc, "secret")
    assert secret["pii"] == 1
    assert secret["value_index_complete"] == 0
    assert svc.store.column_values([secret["id"]]) == {}


def test_tagging_a_column_pii_later_deletes_its_indexed_values(tmp_path):
    svc = _service(tmp_path, tmp_path / "items.sqlite")
    svc.scan_datasource("items")
    secret = _column(svc, "secret")
    assert svc.store.column_values([secret["id"]]), "the scan indexed it before it was tagged"

    summary = svc.scanner.tag_pii(svc.ds(), PiiPatterns.parse("items.secret"))

    secret = _column(svc, "secret")
    assert summary["tagged"] and secret["pii"] == 1
    assert secret["value_index_complete"] == 0
    assert svc.store.column_values([secret["id"]]) == {}


def test_the_index_settings_are_read_and_clamped(monkeypatch):
    monkeypatch.setenv("AUTO_ONTOLOGY_VALUE_INDEX_MAX", "5000")
    monkeypatch.setenv("AUTO_ONTOLOGY_VALUE_INDEX_MAX_AGE_DAYS", "0")
    settings = Settings.from_env()
    assert settings.value_index_max == 1000
    assert settings.value_index_max_age_days == 1


def _service_with(tmp_path, path, create_sql, rows, term_columns, settings_kwargs=None):
    con = sqlite3.connect(path)
    con.execute(create_sql)
    marks = ", ".join("?" for _ in rows[0])
    con.executemany(f"INSERT INTO items VALUES ({marks})", rows)
    con.commit()
    con.close()
    home = tmp_path / "home"
    settings = replace(
        Settings.from_env(), home=home, store_path=home / "ontology.db", token=None, vault=None,
        profile_sample_rows=200, **(settings_kwargs or {}),
    )
    svc = OntologyService(settings)
    svc.add_datasource("items", f"sqlite:///{path}")
    svc.save_table_terms("items", [{
        "name": "Item", "description": "One item.",
        "columns": [{"column": c, "display_name": c} for c in term_columns],
    }])
    return svc


def test_a_lookup_tables_unique_name_column_is_indexed(modeled):
    """A small dimension table's name column is unique, and it is exactly what a question names."""
    ds = modeled.ds()
    tables = {t["name"]: t for t in modeled.store.tables(ds["id"])}
    columns = {c["name"]: c for c in modeled.store.columns(tables["cities"]["id"])}

    assert columns["city_name"]["is_unique"] == 1
    assert columns["city_name"]["value_index_complete"] == 1
    assert modeled.store.column_values([columns["city_name"]["id"]])


def test_the_demo_resolves_names_that_live_in_lookup_tables(modeled):
    result = modeled.check_answerable(
        "Sales of Cycling Gloves in Colorado and Seattle", ["Cycling Gloves", "Colorado", "Seattle"]
    )

    assert {e["entity"]: e["state"] for e in result["entities"]} == {
        "Cycling Gloves": "covered_by_value", "Colorado": "covered_by_value", "Seattle": "covered_by_value",
    }


def test_a_negative_lookup_sends_no_query_when_every_candidate_is_indexed(tmp_path, monkeypatch):
    svc = _service(tmp_path, tmp_path / "items.sqlite")
    svc.scan_datasource("items")

    calls = []

    def counting(*args, **kwargs):
        calls.append(args)
        return []

    monkeypatch.setattr(svc, "_run", counting)
    assert svc._value_hits(svc.ds(), "totally absent phrase", [8]) == []
    assert calls == []


def test_a_column_holding_a_too_long_value_is_not_indexed(tmp_path):
    long_value = "x" * 74
    svc = _service_with(
        tmp_path, tmp_path / "items.sqlite",
        "CREATE TABLE items (item_id INTEGER PRIMARY KEY, label TEXT)",
        [(i, long_value if i == 0 else f"value {i}") for i in range(5)],
        ["label"],
    )
    svc.scan_datasource("items")

    label = _column(svc, "label")
    assert label["value_index_complete"] == 0
    assert svc.store.column_values([label["id"]]) == {}


def test_a_column_of_oversized_values_is_not_indexed(tmp_path):
    big = "y" * 24_000
    svc = _service_with(
        tmp_path, tmp_path / "items.sqlite",
        "CREATE TABLE items (item_id INTEGER PRIMARY KEY, label TEXT)",
        [(i, f"{big}{i}") for i in range(30)],
        ["label"],
    )
    svc.scan_datasource("items")

    label = _column(svc, "label")
    assert label["value_index_complete"] == 0
    assert svc.store.column_values([label["id"]]) == {}


def test_columns_the_value_lookup_ignores_are_not_indexed(tmp_path):
    svc = _service_with(
        tmp_path, tmp_path / "items.sqlite",
        "CREATE TABLE items (item_id INTEGER PRIMARY KEY, hire_date TEXT, customer_id TEXT, empty TEXT)",
        [(i, f"2026-0{1 + i % 9}-01", f"c{i % 3}", None) for i in range(40)],
        ["hire_date", "customer_id", "empty"],
    )
    # add_datasource already scanned once: this is the first profile, where the catalog row's own
    # format column is still NULL and only the fresh stats know the column holds dates.
    for name in ("hire_date", "customer_id", "empty"):
        column = _column(svc, name)
        assert column["value_index_complete"] == 0, name
        assert svc.store.column_values([column["id"]]) == {}, name


def _age(modeled, days: int = 30) -> str:
    stale = (datetime.now(UTC) - timedelta(days=days)).replace(microsecond=0).isoformat()
    ds = modeled.ds()
    with modeled.store.tx() as con:
        con.execute("UPDATE catalog_table SET profiled_at = ? WHERE datasource_id = ?", (stale, ds["id"]))
    modeled.store.update("datasource", ds["id"], {"scanned_at": stale})
    return stale


def _counting(modeled, monkeypatch):
    calls = []

    def counting(ds, sql, max_rows=None):
        calls.append(sql)
        return []

    monkeypatch.setattr(modeled, "_run", counting)
    return calls


def test_a_stale_catalog_spends_one_budget_across_the_question(modeled, monkeypatch):
    """Six absent entities share the pre-index budget of 60 probes, not 60 each."""
    _age(modeled)
    calls = _counting(modeled, monkeypatch)

    result = modeled.check_answerable("Anything about " + " ".join(f"zzz{i}" for i in range(1, 7)),
                                      [f"zzz{i}" for i in range(1, 7)])

    assert result["entities"], "the entities were checked"
    assert 8 < len(calls) <= 60


def test_a_store_scanned_before_the_index_keeps_the_old_budget(modeled, monkeypatch):
    """An index that has never been built must answer exactly like main did."""
    ds = modeled.ds()
    with modeled.store.tx() as con:
        con.execute("UPDATE catalog_column SET value_index_complete = 0 WHERE table_id IN "
                    "(SELECT id FROM catalog_table WHERE datasource_id = ?)", (ds["id"],))
        con.execute("DELETE FROM catalog_column_value")

    result = modeled.check_answerable("Sales of Cycling Gloves in Colorado and Seattle",
                                      ["Cycling Gloves", "Colorado", "Seattle"])

    assert {e["entity"]: e["state"] for e in result["entities"]} == {
        "Cycling Gloves": "covered_by_value", "Colorado": "covered_by_value", "Seattle": "covered_by_value",
    }


def test_a_filtered_scan_does_not_make_the_other_tables_worse(modeled):
    """Re-reading one table leaves the rest past their age, so the question keeps the old budget."""
    _age(modeled)
    modeled.scan_datasource("demo", tables=["orders"])

    result = modeled.check_answerable("Sales of Cycling Gloves in Colorado and Seattle",
                                      ["Cycling Gloves", "Colorado", "Seattle"])

    assert {e["entity"]: e["state"] for e in result["entities"]} == {
        "Cycling Gloves": "covered_by_value", "Colorado": "covered_by_value", "Seattle": "covered_by_value",
    }
