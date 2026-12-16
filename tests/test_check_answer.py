"""check_answer: the figures of a written answer held against the rows of its query (AOM-221).

Ported idea: NVIDIA Auto Ontology answer_numbers.py (#252). The upstream cases come first, then the
Korean units and counters this server adds, then the MCP tool over a real run_sql result.
"""

from __future__ import annotations

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from auto_ontology_mcp.answers import check_answer_numbers, figures, sql_numbers
from auto_ontology_mcp.errors import OntologyError
from auto_ontology_mcp.profiling import is_binary, profile_rows
from auto_ontology_mcp.server import build_server

YEARS = [[2013, 583], [2014, 612], [2015, 634], [2016, 512]]


def test_answer_of_a_different_query_is_contradicted():
    # Upstream's Kestrel case: the prose names a figure the rows do not hold.
    out = check_answer_numbers("Kestrel shipped 1 ASN with a total of 587 units.", [["Kestrel", 17999, 9550743]])
    assert out["ok"] is False and out["verdict"] == "contradicted" and out["flagged"] == ["587"]
    # Upstream's Wide World Importers case: four yearly figures, none from the rows.
    out = check_answer_numbers("Backorders by year: 1,872 / 2,174 / 2,488 / 1,004 customers.", YEARS)
    assert out["verdict"] == "contradicted" and out["flagged"] == ["1,872", "2,174", "2,488", "1,004"]


def test_figures_the_rows_backed_pass():
    rows = [["Kestrel", 17999, 9550743]]
    out = check_answer_numbers("Kestrel shipped 17,999 ASNs, about 9.55 million units.", rows)
    assert out == {"ok": True, "verdict": "backed", "backed": ["17,999", "9.55 million"], "unbacked": []}
    # A column total, a mean, a share and a change between two rows are all things the rows support.
    total = check_answer_numbers("2,341 customers in all, 585.25 a year on average; 2015 had 27.1% of them.", YEARS)
    assert total["ok"] and total["verdict"] == "backed", total
    change = check_answer_numbers("2014 grew 5.0% over 2013, then 2016 fell by 122.", YEARS)
    assert change["ok"] and change["verdict"] == "backed", change


def test_korean_units_counters_and_dates():
    found = [(f.text, f.readings[0][0], f.skip) for f in figures("2024년 3월 5일 기준 매출 1억 2천만 원, 주문 1,234건, 상위 10개 중 3위")]
    assert found == [
        ("2024", 2024.0, True),
        ("3", 3.0, True),
        ("5", 5.0, True),
        ("1억 2천만", 120_000_000.0, False),
        ("1,234", 1234.0, False),
        ("10", 10.0, True),
        ("3", 3.0, True),
    ]
    out = check_answer_numbers("2014년 고객은 612명으로 2013년보다 5.0% 늘었습니다.", YEARS)
    assert out["ok"] and out["backed"] == ["612", "5.0%"]
    bad = check_answer_numbers("2014년 고객은 1,872명입니다.", YEARS)
    assert bad["verdict"] == "contradicted" and bad["flagged"] == ["1,872"]
    assert check_answer_numbers("매출은 1.2억 원입니다.", [[120_000_000]])["verdict"] == "backed"


def test_question_sql_identifiers_and_small_counts_are_not_checked():
    rows = [["Kestrel", 17999]]
    # 500 comes from the question, 1,000 from the SQL, 321 sits in an identifier, 3 is a small count.
    out = check_answer_numbers(
        "Of the 3 suppliers above 500 units, WWI-321-A shipped 17,999 (threshold 1,000).",
        rows,
        question="Which suppliers shipped more than 500 units?",
        sql="SELECT name, units FROM s WHERE units > 500 AND units < 1000",
    )
    assert out["ok"] and out["backed"] == ["17,999"] and out["unbacked"] == []
    assert sql_numbers("SELECT * FROM t WHERE balance < -100 AND x - 5 > 2 LIMIT 10") == {-100.0, 5.0, 2.0, 10.0}
    assert check_answer_numbers("Nothing to compare here.", rows)["verdict"] == "nothing_to_check"


def test_stale_figure_from_an_earlier_draft_and_empty_result():
    # 640 is within 1% of 634, yet it is the earlier draft's figure: flagged, and not listed as backed.
    out = check_answer_numbers("2015 had 640 customers and 2014 had 612.", YEARS, earlier="I expect about 640 customers in 2015.")
    assert out["verdict"] == "stale" and out["flagged"] == ["640"] and out["backed"] == ["612"]
    empty = check_answer_numbers("We found 1,250 orders.", [])
    assert empty["ok"] is False and empty["verdict"] == "empty_result" and empty["flagged"] == ["1,250"]


def test_answer_citing_its_own_rows_plus_own_arithmetic_is_only_noted():
    out = check_answer_numbers("2014 had 612 customers; at that pace 2020 reaches 7,777.", YEARS)
    assert out["ok"] is True and out["verdict"] == "partly_backed" and out["unbacked"] == ["7,777"]


def test_truncated_result_is_not_a_total():
    rows = [[100], [200]]
    assert check_answer_numbers("300 in total", rows)["verdict"] == "backed"
    assert check_answer_numbers("300 in total", rows, truncated=True)["verdict"] == "contradicted"


def test_service_checks_by_query_id_and_by_sql(modeled):
    sql = "SELECT status, COUNT(*) AS n FROM orders GROUP BY status ORDER BY n DESC"
    ran = modeled.run_sql(sql, "How many orders per status?")
    counts = [row[1] for row in ran["rows"]]
    good = f"{ran['rows'][0][0]} leads with {counts[0]:,} orders out of {sum(counts):,}."
    out = modeled.check_answer(good, ran["query_id"])
    assert out["ok"] and out["verdict"] == "backed" and out["query_id"] == ran["query_id"], out
    bad = modeled.check_answer(f"{ran['rows'][0][0]} leads with 98,765 orders.", ran["query_id"])
    assert bad["ok"] is False and bad["verdict"] == "contradicted" and "98,765" in bad["message"]
    # A query_id the server no longer keeps runs the SQL again when it is given.
    again = modeled.check_answer(good, "q_gone", sql=sql)
    assert again["ok"] and again["query_id"] != "q_gone"
    with pytest.raises(OntologyError, match="pass sql"):
        modeled.check_answer(good, "q_gone")
    with pytest.raises(OntologyError, match="answer is required"):
        modeled.check_answer("  ", ran["query_id"])


def test_recent_results_are_bounded(modeled, monkeypatch):
    monkeypatch.setattr(type(modeled), "RECENT_RESULTS", 2)
    ids = [modeled.run_sql(f"SELECT {n} AS v")["query_id"] for n in (1001, 1002, 1003)]
    assert list(modeled._recent) == ids[1:]


async def test_mcp_tool_flags_a_wrong_answer(settings, modeled):
    mcp = build_server(settings, modeled)
    async with Client(mcp) as client:
        tool = {t.name: t for t in await client.list_tools()}["check_answer"]
        assert tool.annotations.read_only_hint is True
        ran = (await client.call_tool("run_sql", {"sql": "SELECT COUNT(*) AS n FROM customers"})).data
        n = ran["rows"][0][0]
        ok = (await client.call_tool("check_answer", {"answer": f"There are {n:,} customers.", "query_id": ran["query_id"]})).data
        assert ok["ok"] is True
        wrong = (await client.call_tool("check_answer", {"answer": "There are 4,321 customers.", "query_id": ran["query_id"]})).data
        assert wrong["ok"] is False and wrong["flagged"] == ["4,321"]
        with pytest.raises(ToolError, match="query_id"):
            await client.call_tool("check_answer", {"answer": "There are 4,321 customers."})


def test_binary_values_are_not_samples():
    # A DuckDB GEOMETRY point read as text keeps its WKB bytes, NUL included (upstream #804).
    wkb = "\x01\x01\x00\x00\x00\x00\x00\x00\x00"
    assert is_binary(wkb) and is_binary(b"\x01") and is_binary(memoryview(b"x")) and not is_binary("POINT (1 2)")
    cols = [{"name": "geom", "data_type": "GEOMETRY"}, {"name": "label", "data_type": "TEXT"}]
    rows = [[wkb, "A"], [b"\x00\x01", "A"], ["POINT (1 2)", "B"], [None, "B"]]
    out = profile_rows(cols, ["geom", "label"], rows)
    assert out["geom"]["sample_values"] == ["POINT (1 2)"]
    assert out["geom"]["null_fraction"] == 0.25 and out["geom"]["distinct_in_sample"] == 3
    assert out["geom"]["needs_distinct_probe"] is False
    assert out["label"]["sample_values"] == ["A", "B"]


def test_readme_demo_reply_is_backed(modeled):
    """The README's retail demo: the reply 'Revenue was 316.80 from 4 order lines' is backed by its rows."""
    sql = (
        "SELECT ROUND(SUM(l.line_total), 2) AS revenue, COUNT(*) AS order_lines FROM order_lines l "
        "JOIN products p ON p.product_id = l.product_id JOIN orders o ON o.order_id = l.order_id "
        "JOIN customers c ON c.customer_id = o.customer_id JOIN cities ci ON ci.city_id = c.delivery_city_id "
        "JOIN states s ON s.state_id = ci.state_id WHERE p.product_name = 'USB Food Flash Drive - Sushi Roll' "
        "AND s.state_name = 'Pennsylvania' AND o.order_date >= '2024-06-01' AND o.order_date < '2024-07-01'"
    )
    ran = modeled.run_sql(sql)
    assert ran["rows"] == [[316.8, 4]]
    out = modeled.check_answer("Revenue was 316.80 from 4 order lines (delivery state Pennsylvania, June 2024).", ran["query_id"])
    assert out["ok"] and out["backed"] == ["316.80"], out


def test_large_object_columns_stay_out_of_the_sample_select(settings, tmp_path):
    """Upstream 70706112: a sample of N rows must not read N documents in full (BLOB, CLOB, LONG RAW)."""
    import sqlite3

    from auto_ontology_mcp.profiling import is_large_object
    from auto_ontology_mcp.service import OntologyService

    assert all(map(is_large_object, ["BLOB", "long raw", "CLOB(1M)", "bytea", "VARBINARY ( MAX )"]))
    assert not any(map(is_large_object, ["TEXT", "VARBINARY(16)", "LONGTEXT", "GEOMETRY", None]))
    db = tmp_path / "docs.sqlite"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE docs (doc_id INTEGER PRIMARY KEY, title TEXT, body BLOB)")
        con.executemany("INSERT INTO docs VALUES (?, ?, ?)", [(i, f"Doc {i % 3}", b"\x00" * 4096) for i in range(30)])
    svc = OntologyService(settings)
    seen: list[str] = []
    run = svc.connections.run_readonly

    def spy(ds, sql, *a, **kw):
        seen.append(sql)
        return run(ds, sql, *a, **kw)

    svc.connections.run_readonly = spy
    svc.add_datasource("docs", f"sqlite:///{db}")
    samples = [q for q in seen if "LIMIT" in q and "docs" in q and "COUNT" not in q.upper()]
    assert samples and all("body" not in q and "*" not in q for q in samples), samples
    table = next(t for t in svc.store.tables(svc.ds("docs")["id"]) if t["name"] == "docs")
    cols = {c["name"]: c for c in svc.store.columns(table["id"])}
    assert cols["body"]["sample_values"] is None
    assert sorted(cols["title"]["sample_values"]) == ["Doc 0", "Doc 1", "Doc 2"]
