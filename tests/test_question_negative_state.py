import json
import sqlite3

from fastmcp import Client
from test_sql_pitfalls import SETS, bench

from auto_ontology_mcp.server import build_server


async def test_mcp_warns_on_omitted_or_reversed_negative_state(tmp_path):
    svc, path = bench.open_service(tmp_path, "repairs")
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE audits(first_approved BOOLEAN, last_approved BOOLEAN, completed_at TEXT, applied INTEGER);
            INSERT INTO audits VALUES (0,1,NULL,2),(1,0,'unknown',0);
        """)
    svc.scan_datasource("repairs")
    async with Client(build_server(svc.settings, svc)) as client:
        async def warnings(sql, question, tool="validate_sql"):
            args = {"datasource": "repairs", "sql": sql}
            if question:
                args["question"] = question
            result = json.loads((await client.call_tool(tool, args)).content[0].text)
            return result["warnings"]

        question = "List unfinished repairs"
        for sql in (
            "SELECT completed_at FROM repairs",
            "SELECT r.id FROM repairs r WHERE r.completed_at IS NOT NULL",
            "SELECT id FROM repairs WHERE hours > 2",
            "SELECT id, (SELECT COUNT(*) FROM repairs WHERE completed_at IS NULL) FROM repairs",
        ):
            messages = await warnings(sql, question)
            assert any("unfinished" in w and "repairs.completed_at IS NULL" in w for w in messages)
            assert messages == await warnings(sql, question, "run_sql")
        for sql in (
            "SELECT id FROM repairs WHERE completed_at IS NULL",
            "WITH r AS (SELECT id FROM repairs WHERE completed_at IS NULL) SELECT id FROM r",
            "SELECT id FROM (SELECT id, completed_at AS stamp FROM repairs) r WHERE stamp IS NULL",
            "SELECT id FROM repairs WHERE completed_at IS NULL OR completed_at > '2024-01-01'",
        ):
            assert not await warnings(sql, question)
        assert not await warnings("SELECT id FROM repairs WHERE NOT approved", "미승인 수리")
        for ambiguous in ("미승인", "미완료", "미적용"):
            assert not await warnings("SELECT * FROM audits", ambiguous)
        assert not await warnings(
            "SELECT id FROM repairs WHERE completed_at IS NULL OR completed_at > '2024-01-01'",
            "Which repairs were unfinished as of January 1?",
        )
        for question in (None, "List repairs"):
            assert not await warnings("SELECT id FROM repairs", question)


def test_negative_state_benchmark_reduces_misses():
    report = bench.run_set("negative_state", SETS["negative_state"])
    baseline = SETS["negative_state"]["first_contact"]
    misses = baseline["pairs"] - baseline["caught"]
    assert not report.false_alarms and not report.broken
    assert misses - len(report.missed) >= 10 and 10 * len(report.missed) <= misses
    library = bench.run_set("blind5", SETS["blind5"])
    assert library.correct_queries == 30 and not library.false_alarms and not library.broken
    assert not {"lib_open_loans", "lib_unwaived_overdue_cents", "lib_overdue_open_loans"}.intersection(library.missed)
