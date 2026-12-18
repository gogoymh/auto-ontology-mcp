"""A closed list value the question names, checked on a kiln schema the benchmark does not use."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace

import pytest

from auto_ontology_mcp.config import Settings
from auto_ontology_mcp.service import OntologyService

SCHEMA = """
CREATE TABLE batches (
    batch_id INTEGER PRIMARY KEY,
    glaze TEXT NOT NULL,
    kiln TEXT NOT NULL,
    potter TEXT NOT NULL
);
"""

POTTERS = (
    "Lina Berg",
    "Otto Kranz",
    "Mara Silva",
    "Jules Perrin",
    "Nia Okonkwo",
    "Hugo Pell",
    "Erin Walsh",
    "Theo March",
    "Cara Nguyen",
    "Felix Brun",
    "Yuna Sato",
    "Marko Ilic",
    "Pablo Ruiz",
    "Hyejin Moon",
    "Victor Lang",
)


def _rows():
    glazes = ["celadon"] * 6 + ["tenmoku"] * 4 + ["ashgrey"] * 3 + ["crackle"] * 3 + ["fired"] * 2 + ["ox"]
    kilns = ["downdraft"] * 6 + ["updraft"] * 5 + ["raku"] * 4 + ["soda"] * 4
    assert len(glazes) == len(kilns) == 19
    return [
        (i + 1, glazes[i], kilns[i], POTTERS[i % len(POTTERS)])
        for i in range(len(glazes))
    ]


def _strings(column):
    values = column.get("sample_values") or []
    if isinstance(values, str):
        values = json.loads(values)
    return {value.casefold() for value in values if isinstance(value, str)}


@pytest.fixture()
def kiln(tmp_path):
    path = tmp_path / "kiln.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.executemany("INSERT INTO batches VALUES (?,?,?,?)", _rows())
    conn.commit()
    conn.close()
    settings = replace(
        Settings.from_env(),
        home=tmp_path,
        store_path=tmp_path / "ontology.db",
        token=None,
        vault=None,
        semantic_search=False,
        scan_tables=(),
        pii_columns=(),
    )
    service = OntologyService(settings)
    service.add_datasource("kiln", f"sqlite:///{path}")
    return service


def _column(service, name):
    source = service.store.datasource_by_name("kiln")
    for column in service.store.columns_for_datasource(source["id"]):
        if column["table_name"] == "batches" and column["name"] == name:
            return column
    raise AssertionError(f"missing column {name}")


def test_the_profile_marks_short_closed_lists_and_leaves_names_long(kiln):
    glaze = _column(kiln, "glaze")
    kiln_col = _column(kiln, "kiln")
    potter = _column(kiln, "potter")
    assert glaze["value_set_complete"] and kiln_col["value_set_complete"]
    assert 1 <= len(_strings(glaze)) <= 12 and "celadon" in _strings(glaze)
    assert 1 <= len(_strings(kiln_col)) <= 12 and "downdraft" in _strings(kiln_col)
    assert potter["value_set_complete"] and len(_strings(potter)) > 12


def _messages(service, sql, question):
    result = service.validate_sql(sql, datasource="kiln", question=question)
    return result["errors"] + result["warnings"]


def test_a_named_list_value_the_sql_never_uses_warns(kiln):
    messages = _messages(kiln, "SELECT COUNT(*) AS n FROM batches", "유약이 celadon인 번은 몇 건인가?")
    assert len(messages) == 1, messages
    assert "glaze" in messages[0] and "celadon" in messages[0] and "never uses" in messages[0]


def test_an_english_column_name_beside_the_value_warns_when_the_column_is_unused(kiln):
    messages = _messages(kiln, "SELECT COUNT(*) AS n FROM batches", "How many batches have glaze celadon?")
    assert len(messages) == 1, messages
    assert "never uses" in messages[0] and "celadon" in messages[0]


def test_a_different_list_value_warns(kiln):
    messages = _messages(
        kiln,
        "SELECT COUNT(*) AS n FROM batches WHERE glaze = 'tenmoku'",
        "유약이 celadon인 번은 몇 건인가?",
    )
    assert len(messages) == 1, messages
    assert "tenmoku" in messages[0] and "celadon" in messages[0]


def test_an_extra_list_value_in_or_or_in_warns(kiln):
    question = "가마가 downdraft인 번은 몇 건인가?"
    for sql in (
        "SELECT COUNT(*) AS n FROM batches WHERE kiln = 'downdraft' OR kiln = 'updraft'",
        "SELECT COUNT(*) AS n FROM batches WHERE kiln IN ('downdraft', 'updraft')",
    ):
        messages = _messages(kiln, sql, question)
        assert len(messages) == 1, messages
        assert "updraft" in messages[0] and "downdraft" in messages[0]


def test_the_same_value_does_not_warn_even_when_the_case_differs(kiln):
    assert _messages(
        kiln,
        "SELECT COUNT(*) AS n FROM batches WHERE glaze = 'celadon'",
        "유약이 Celadon인 번은 몇 건인가?",
    ) == []


def test_an_or_of_two_values_the_question_names_does_not_warn(kiln):
    assert _messages(
        kiln,
        "SELECT COUNT(*) AS n FROM batches WHERE kiln = 'downdraft' OR kiln = 'updraft'",
        "가마가 downdraft이거나 updraft인 번은 몇 건인가?",
    ) == []


def test_a_partial_name_match_does_not_warn(kiln):
    assert _messages(
        kiln,
        "SELECT COUNT(*) AS n FROM batches WHERE potter LIKE 'Lina%'",
        "도공 Lina Berg를 찾아라.",
    ) == []


def test_a_bare_english_word_a_longer_word_and_a_short_value_do_not_warn(kiln):
    assert _messages(kiln, "SELECT COUNT(*) AS n FROM batches", "How many batches were fired?") == []
    assert _messages(kiln, "SELECT COUNT(*) AS n FROM batches", "Count the ashgreyish notes.") == []
    assert _messages(kiln, "SELECT COUNT(*) AS n FROM batches", "유약이 ox인 번은 몇 건인가?") == []


def test_a_quoted_value_warns_when_the_column_is_unused(kiln):
    messages = _messages(kiln, "SELECT COUNT(*) AS n FROM batches", "유약 'celadon' 건수를 구하라.")
    assert len(messages) == 1, messages
    assert "never uses" in messages[0]


def test_the_older_filter_warning_is_not_repeated(kiln):
    messages = _messages(
        kiln,
        "SELECT COUNT(*) AS n FROM batches",
        "How many celadon batches have glaze celadon?",
    )
    assert len(messages) == 1, messages
    assert "never filters" in messages[0]
    assert "never uses" not in messages[0]
