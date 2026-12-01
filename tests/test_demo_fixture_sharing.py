"""The demo fixtures build the database and the modeled store once per session and copy them per test (AOM-125)."""

from __future__ import annotations

import sqlite3

import pytest

from conftest import DEMO_TERMS


@pytest.mark.parametrize("round_", [1, 2, 3])
def test_modeled_store_is_built_once(modeled, demo_templates, round_):
    # Every round (and every other modeled test in the session) reuses the one template.
    assert demo_templates.builds["modeled"] == 1 and demo_templates.builds["demo"] == 1, demo_templates.builds
    assert {t["name"] for t in modeled.list_terms(datasource="demo")["terms"]} >= {
        terms[0]["name"] for terms in DEMO_TERMS.values()
    }


def test_svc_and_modeled_reuse_one_demo_database(svc, demo_templates):
    assert demo_templates.builds["demo"] == 1 and demo_templates.builds["svc"] == 1


def _mutate(modeled, demo_path):
    modeled.save_table_terms("tags", [{"name": "Label", "description": "changed by one test", "columns": [
        {"column": "tag_id", "display_name": "Tag ID"}]}])
    with sqlite3.connect(demo_path) as con:
        con.execute("DELETE FROM tags")
    con.close()


@pytest.mark.parametrize("round_", [1, 2])
def test_each_test_gets_an_isolated_copy(modeled, demo_path, tmp_path, round_):
    url = modeled.store.datasource_by_name("demo")["url"]
    assert str(demo_path) in url and demo_path.parent == tmp_path
    assert modeled.settings.store_path.parent == tmp_path
    names = {t["name"] for t in modeled.list_terms(datasource="demo")["terms"]}
    assert "Tag" in names and "Label" not in names  # the other round's change did not leak
    with sqlite3.connect(demo_path) as con:
        assert con.execute("SELECT COUNT(*) FROM tags").fetchone()[0] > 0
    con.close()
    rows = modeled.run_sql("SELECT COUNT(*) AS n FROM tags", datasource="demo")
    assert rows["rows"][0][0] > 0 if isinstance(rows["rows"][0], list) else rows["rows"][0]["n"] > 0
    _mutate(modeled, demo_path)
