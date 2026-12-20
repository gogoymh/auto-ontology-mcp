"""Cross-source validation parity, security/pushdown hardening, and multi-source discovery tests (AOM-281)."""

from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from auto_ontology_mcp.datasources import QueryResult
from auto_ontology_mcp.errors import OntologyError
from auto_ontology_mcp.server import build_server
from auto_ontology_mcp.service import OntologyService

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "cross_source_pitfalls", ROOT / "benchmarks" / "cross_source_pitfalls.py"
)
assert _spec is not None and _spec.loader is not None
xs_bench = importlib.util.module_from_spec(_spec)
sys.modules["cross_source_pitfalls"] = xs_bench
_spec.loader.exec_module(xs_bench)
XS_SETS = json.loads(xs_bench.ITEMS_PATH.read_text(encoding="utf-8"))["sets"]


def _sqlite(path: Path, script: str) -> None:
    con = sqlite3.connect(path)
    try:
        con.executescript(script)
        con.commit()
    finally:
        con.close()


async def test_cross_source_security_and_governance_hardening(settings, tmp_path: Path, monkeypatch):
    """Criterion 1: block excluded tables, sqlite_master, report-policy unapproved knowledge,
    cross-user query_id RBAC bypass, same-name table PII over-masking, error PII leaks, and resolve cred://.
    """
    sales_db = tmp_path / "sales.sqlite"
    hr_db = tmp_path / "hr.sqlite"
    _sqlite(
        sales_db,
        """
        CREATE TABLE orders (id INTEGER PRIMARY KEY, dept TEXT NOT NULL, amount INTEGER NOT NULL);
        INSERT INTO orders VALUES (1, 'Engineering', 500), (2, 'Marketing', 300);
        CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
        INSERT INTO users VALUES (1, 'AcmePublicAccount');
        CREATE TABLE internal_secrets (id INTEGER PRIMARY KEY, secret_token TEXT NOT NULL);
        INSERT INTO internal_secrets VALUES (1, 'TOP-SECRET-TOKEN-999');
        """,
    )
    _sqlite(
        hr_db,
        """
        CREATE TABLE departments (dept TEXT PRIMARY KEY, headcount INTEGER NOT NULL);
        INSERT INTO departments VALUES ('Engineering', 12), ('Marketing', 8);
        CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL);
        INSERT INTO users VALUES (1, 'JaneSecretName', 'jane@secret.test');
        """,
    )

    policy_file = tmp_path / "policy.json"
    policy_file.write_text(
        json.dumps(
            {
                "default_deny": True,
                "users": {
                    "bob": {"role": "admin", "datasources": ["*"], "token": "tok-bob"},
                    "alice": {"role": "viewer", "datasources": ["hr"], "token": "tok-alice"},
                    "carol": {"role": "viewer", "datasources": ["hr", "knowledge"], "token": "tok-carol"},
                },
            }
        ),
        encoding="utf-8",
    )

    svc = OntologyService(
        replace(
            settings,
            access_policy_path=policy_file,
            user="bob",
            pii_result_mode="mask",
            credential_backend="file",
        )
    )
    # Register sales with tables=['orders', 'users'] so internal_secrets is excluded from catalog.
    svc.add_datasource("sales", f"sqlite:///{sales_db}", tables=["orders", "users"])
    svc.add_datasource("hr", f"sqlite:///{hr_db}", pii_columns=["users.name", "users.email"])

    svc.knowledge.define_entity(
        "Budget",
        [
            {"name": "dept", "type": "text", "required": True},
            {"name": "amount", "type": "number", "required": True},
        ],
        table="budgets",
        keys=["dept"],
    )
    ins = svc.knowledge.add_records(
        "Budget",
        [
            {"dept": "Engineering", "amount": 90000},
            {"dept": "Marketing", "amount": 40000},
        ],
        source={"title": "Finance Plan"},
    )
    eng_id = ins["inserted"][0]
    svc.knowledge.edit_records(
        "Budget",
        "authorize",
        [eng_id],
        values={"_authorized_by": "CFO"},
    )
    # Flag a conflict on Marketing so it remains unapproved/disputed.
    svc.knowledge.add_records(
        "Budget",
        [{"dept": "Marketing", "amount": 60000}],
        source={"title": "Draft Slide"},
        on_conflict="flag",
    )

    # 1) Excluded tables, sqlite_master, sqlite_schema, and table functions are refused in all policies.
    forbidden_queries = [
        "SELECT s.secret_token FROM sales.internal_secrets s JOIN hr.departments d ON 1=1",
        "SELECT secret_token FROM internal_secrets JOIN hr.departments d ON 1=1",
        "SELECT m.sql FROM sales.sqlite_master m JOIN hr.departments d ON 1=1",
        "SELECT m.sql FROM sales.sqlite_schema m JOIN hr.departments d ON 1=1",
        "SELECT m.sql FROM sales.sqlite_temp_master m JOIN hr.departments d ON 1=1",
        "SELECT j.value FROM json_each('[1,2]') j JOIN hr.departments d ON 1=1",
    ]
    for bad_sql in forbidden_queries:
        v_res = svc.validate_sql(bad_sql, datasource="sales")
        assert v_res["valid"] is False, bad_sql
        assert "TOP-SECRET-TOKEN-999" not in json.dumps(v_res)
        for pol in ("explore", "verify", "report"):
            with pytest.raises(OntologyError) as exc:
                svc.run_sql(bad_sql, datasource="sales", policy=pol)
            assert "TOP-SECRET-TOKEN-999" not in str(exc.value)

    mcp = build_server(svc.settings, svc)
    async with Client(mcp) as client:
        with pytest.raises(ToolError):
            await client.call_tool(
                "run_sql",
                {
                    "sql": "SELECT s.secret_token FROM sales.internal_secrets s JOIN hr.departments d ON 1=1",
                    "datasource": "sales",
                    "policy": "explore",
                },
            )

        # 2) policy='report' enforces authorized=True even when anchor is 'hr' (not 'knowledge').
        rep = await client.call_tool(
            "run_sql",
            {
                "sql": "SELECT d.dept, b.amount FROM hr.departments d JOIN knowledge.budgets b ON b.dept = d.dept ORDER BY d.dept",
                "datasource": "hr",
                "policy": "report",
            },
        )
        assert rep.data["authorized_only"] is True
        assert rep.data["rows"] == [["Engineering", 90000.0]]

    # 3) Cross-user query_id RBAC check in check_answer.
    admin_run = svc.run_sql(
        "SELECT d.dept, b.amount FROM hr.departments d JOIN knowledge.budgets b ON b.dept = d.dept WHERE b._status = 'authorized'",
        datasource="hr",
        principal="bob",
    )
    qid = admin_run["query_id"]
    assert admin_run["rows"] == [["Engineering", 90000.0]]

    bob_check = svc.check_answer("Engineering budget is 90000.", query_id=qid, principal="bob")
    assert bob_check["ok"] is True

    # Alice has access to 'hr' only, NOT 'knowledge': check_answer must reject the cross-source query_id.
    with pytest.raises(OntologyError, match="not permitted to access datasource 'knowledge'"):
        svc.check_answer("Engineering budget is 90000.", query_id=qid, principal="alice")

    # Carol is a non-admin viewer: cannot check another principal's query_id under AccessPolicy.
    with pytest.raises(OntologyError, match="Access denied"):
        svc.check_answer("Engineering budget is 90000.", query_id=qid, principal="carol")

    # 4) Same-named table PII scoping: sales.users.name (non-PII) stays unmasked while hr.users.name/email are masked.
    pii_run = svc.run_sql(
        """
        SELECT s.name AS sales_account, h.name AS hr_person, h.email AS hr_email
        FROM sales.users s
        JOIN hr.users h ON h.id = s.id
        WHERE s.name = 'AcmePublicAccount' AND h.name = 'JaneSecretName'
        """,
        question="Compare AcmePublicAccount with JaneSecretName",
        datasource="sales",
        principal="bob",
    )
    assert pii_run["rows"] == [["AcmePublicAccount", "***", "***"]]
    assert set(pii_run["pii_masked_columns"]) == {"hr_person", "hr_email"}
    logged = svc.store.one("SELECT sql, question, status FROM query_log WHERE id = ?", (pii_run["query_id"],))
    assert logged is not None and logged["status"] == "ok"
    assert "AcmePublicAccount" in logged["sql"]
    assert "JaneSecretName" not in logged["sql"]
    assert "JaneSecretName" not in (logged["question"] or "")

    # 5a) Failed cross-source query reading PII table withholds error in query_log; non-PII error logs normally.
    with pytest.raises(OntologyError):
        svc.run_sql(
            "SELECT json_extract(h.email, '$[broken') FROM sales.users s JOIN hr.users h ON h.id = s.id",
            datasource="sales",
            principal="bob",
        )
    pii_err_log = svc.store.one(
        "SELECT status, error FROM query_log WHERE status = 'error' ORDER BY executed_at DESC LIMIT 1"
    )
    assert pii_err_log is not None
    assert "[pii]" in (pii_err_log["error"] or "")
    assert "jane@secret.test" not in (pii_err_log["error"] or "")

    with pytest.raises(OntologyError):
        svc.run_sql(
            "SELECT json_extract(s.name, '$[broken') FROM sales.users s JOIN sales.orders o ON o.id = s.id JOIN hr.departments d ON d.dept = o.dept",
            datasource="sales",
            principal="bob",
        )
    non_pii_err_log = svc.store.one(
        "SELECT status, error FROM query_log WHERE status = 'error' ORDER BY rowid DESC LIMIT 1"
    )
    assert non_pii_err_log is not None
    assert "[pii]" not in (non_pii_err_log["error"] or "")

    # 5b) cred:// resolution in cross_source._sqlite_file without exposing credentials.
    svc.credentials.set("sales_secret_ref", f"sqlite:///{sales_db}")
    sales_ds = svc.ds("sales")
    with svc.store.tx() as con:
        con.execute("UPDATE datasource SET url = ? WHERE id = ?", ("cred://sales_secret_ref", sales_ds["id"]))
    svc.connections.forget(sales_ds["id"])

    cred_val = svc.validate_sql(
        "SELECT o.dept, d.headcount FROM sales.orders o JOIN hr.departments d ON d.dept = o.dept",
        datasource="sales",
    )
    assert cred_val["valid"] is True
    cred_res = svc.run_sql(
        "SELECT o.dept, d.headcount FROM sales.orders o JOIN hr.departments d ON d.dept = o.dept ORDER BY o.dept",
        datasource="sales",
        principal="bob",
    )
    assert cred_res["rows"] == [["Engineering", 12], ["Marketing", 8]]


def test_cross_source_pushdown_preserves_exact_results(settings, tmp_path: Path, monkeypatch):
    """Criterion 2: copy pushdown returns exact SQL results across LEFT JOIN IS NULL, UNION ALL,
    self-joins, and subqueries on both copied knowledge (current=True) and non-SQLite copied sources.
    """
    hr_db = tmp_path / "hr.sqlite"
    remote_db = tmp_path / "remote_backing.sqlite"
    _sqlite(
        hr_db,
        """
        CREATE TABLE departments (dept TEXT PRIMARY KEY, floor INTEGER NOT NULL);
        INSERT INTO departments VALUES ('Engineering', 3), ('HR', 2), ('Legal', 4);
        """,
    )
    _sqlite(
        remote_db,
        """
        CREATE TABLE ledger (id INTEGER PRIMARY KEY, dept TEXT NOT NULL, cost INTEGER NOT NULL);
        INSERT INTO ledger VALUES (1, 'Engineering', 90), (2, 'HR', 40), (3, 'Legal', 50);
        """,
    )

    svc = OntologyService(settings)
    svc.add_datasource("hr", f"sqlite:///{hr_db}")
    svc.knowledge.define_entity(
        "DeptBudget",
        [
            {"name": "dept", "type": "text", "required": True},
            {"name": "budget", "type": "integer", "required": True},
        ],
        table="dept_budgets",
        keys=["dept"],
    )
    ins = svc.knowledge.add_records(
        "DeptBudget",
        [
            {"dept": "Engineering", "budget": 50000},
            {"dept": "HR", "budget": 30000},
        ],
        source={"title": "v1"},
    )
    svc.knowledge.edit_records(
        "DeptBudget",
        "supersede",
        [ins["inserted"][0]],
        values={"budget": 80000},
        source={"title": "v2"},
    )

    # Register a non-SQLite datasource ('warehouse', dialect='postgres') backed by real SQL execution on remote_db
    # so any pushed-down WHERE clause actually filters rows the way a remote database does.
    svc.store.insert(
        "datasource",
        {
            "id": "ds_warehouse",
            "name": "warehouse",
            "url": "postgresql://localhost/warehouse",
            "dialect": "postgres",
            "created_at": "2026-01-01T00:00:00+00:00",
        },
    )
    svc.store.insert(
        "catalog_table",
        {
            "id": "tbl_wh_ledger",
            "datasource_id": "ds_warehouse",
            "schema_name": "public",
            "name": "ledger",
            "table_type": "table",
            "pk": ["id"],
        },
    )
    for ordinal, (cname, ctype) in enumerate([("id", "INTEGER"), ("dept", "TEXT"), ("cost", "INTEGER")]):
        svc.store.insert(
            "catalog_column",
            {
                "id": f"col_wh_{cname}",
                "table_id": "tbl_wh_ledger",
                "name": cname,
                "data_type": ctype,
                "ordinal": ordinal,
                "is_unique": 1 if cname == "id" else 0,
                "sample_values": [],
                "pii": 0,
            },
        )

    executed_remote_sql: list[str] = []
    real_run = svc.connections.run_readonly

    def fake_run_readonly(ds, sql, max_rows=None):
        if ds["name"] == "warehouse":
            executed_remote_sql.append(sql)
            con = sqlite3.connect(remote_db)
            try:
                cur = con.execute(sql)
                cols = [d[0] for d in (cur.description or [])]
                rows = [list(r) for r in cur.fetchall()]
                return QueryResult(columns=cols, rows=rows, truncated=False)
            finally:
                con.close()
        return real_run(ds, sql, max_rows=max_rows)

    monkeypatch.setattr(svc.connections, "run_readonly", fake_run_readonly)

    # 1) LEFT JOIN ... WHERE nullable.col IS NULL:
    # (a) warehouse.ledger covers all 3 departments -> anti-join MUST return 0 rows (not 2 or 3 bogus rows!).
    anti_empty = svc.run_sql(
        """
        SELECT d.dept
        FROM hr.departments d
        LEFT JOIN warehouse.ledger l ON l.dept = d.dept
        WHERE l.dept IS NULL
        ORDER BY d.dept
        """,
        datasource="hr",
    )
    assert anti_empty["rows"] == []

    # (b) knowledge.dept_budgets (current=True forces _copy_source) lacks 'Legal' -> anti-join returns [['Legal']].
    anti_one = svc.run_sql(
        """
        SELECT d.dept
        FROM hr.departments d
        LEFT JOIN knowledge.dept_budgets b ON b.dept = d.dept
        WHERE b.dept IS NULL
        ORDER BY d.dept
        """,
        datasource="hr",
        current=True,
    )
    assert anti_one["rows"] == [["Legal"]]

    # 2) UNION ALL with two distinct filters on the same copied table (both knowledge current=True and warehouse).
    union_kb = svc.run_sql(
        """
        SELECT d.dept, b.budget
        FROM hr.departments d
        JOIN knowledge.dept_budgets b ON b.dept = d.dept
        WHERE b.dept = 'Engineering'
        UNION ALL
        SELECT d.dept, b.budget
        FROM hr.departments d
        JOIN knowledge.dept_budgets b ON b.dept = d.dept
        WHERE b.dept = 'HR'
        ORDER BY 1
        """,
        datasource="hr",
        current=True,
    )
    assert union_kb["rows"] == [["Engineering", 80000], ["HR", 30000]]

    union_wh = svc.run_sql(
        """
        SELECT d.dept, l.cost
        FROM hr.departments d
        JOIN warehouse.ledger l ON l.dept = d.dept
        WHERE l.dept = 'Engineering'
        UNION ALL
        SELECT d.dept, l.cost
        FROM hr.departments d
        JOIN warehouse.ledger l ON l.dept = d.dept
        WHERE l.dept = 'Legal'
        ORDER BY 1
        """,
        datasource="hr",
    )
    assert union_wh["rows"] == [["Engineering", 90], ["Legal", 50]]

    # 3) Self-join on copied table with different filters on each alias.
    self_join_kb = svc.run_sql(
        """
        SELECT b1.budget - b2.budget AS diff
        FROM hr.departments d
        JOIN knowledge.dept_budgets b1 ON b1.dept = d.dept
        JOIN knowledge.dept_budgets b2 ON b2.dept <> b1.dept
        WHERE b1.dept = 'Engineering' AND b2.dept = 'HR'
        """,
        datasource="hr",
        current=True,
    )
    assert self_join_kb["rows"] == [[50000]]

    self_join_wh = svc.run_sql(
        """
        SELECT l1.cost - l2.cost AS diff
        FROM hr.departments d
        JOIN warehouse.ledger l1 ON l1.dept = d.dept
        JOIN warehouse.ledger l2 ON l2.dept <> l1.dept
        WHERE l1.dept = 'Engineering' AND l2.dept = 'HR'
        """,
        datasource="hr",
    )
    assert self_join_wh["rows"] == [[50]]

    # 4) Subquery filter does NOT slice outer query rows (scalar subquery and NOT EXISTS).
    subq_kb = svc.run_sql(
        """
        SELECT b.dept, b.budget
        FROM hr.departments d
        JOIN knowledge.dept_budgets b ON b.dept = d.dept
        WHERE b.budget <= (SELECT MAX(b2.budget) FROM knowledge.dept_budgets b2 WHERE b2.dept = 'Engineering')
        ORDER BY b.dept
        """,
        datasource="hr",
        current=True,
    )
    assert subq_kb["rows"] == [["Engineering", 80000], ["HR", 30000]]

    subq_wh = svc.run_sql(
        """
        SELECT d.dept
        FROM hr.departments d
        WHERE NOT EXISTS (
            SELECT 1 FROM warehouse.ledger l WHERE l.dept = d.dept AND l.dept = 'Engineering'
        )
        ORDER BY d.dept
        """,
        datasource="hr",
    )
    assert subq_wh["rows"] == [["HR"], ["Legal"]]

    # Safe single-table inner-join pushdown still pushes down the single unambiguous WHERE conjunct.
    executed_remote_sql.clear()
    pushed = svc.run_sql(
        """
        SELECT d.dept, l.cost
        FROM hr.departments d
        JOIN warehouse.ledger l ON l.dept = d.dept
        WHERE l.dept = 'Engineering'
        """,
        datasource="hr",
    )
    assert pushed["rows"] == [["Engineering", 90]]
    assert len(executed_remote_sql) == 1
    assert "WHERE" in executed_remote_sql[0].upper() and "'Engineering'" in executed_remote_sql[0]


async def test_cross_source_validator_and_grounding_parity(settings, tmp_path: Path, monkeypatch):
    """Criterion 3: cross-source validate_sql & run_sql run Validator checks, populate grounding,
    applied_joins, term_review_status, verification_questions, warn on superseded knowledge rows,
    diagnose empty results, keep no-copy on remote sources, and catch >= 90% on benchmark with 0 false alarms.
    """
    sales_db = tmp_path / "sales.sqlite"
    _sqlite(
        sales_db,
        """
        CREATE TABLE regions (region_code TEXT PRIMARY KEY, region_name TEXT NOT NULL);
        INSERT INTO regions VALUES ('US', 'United States'), ('KR', 'Korea');
        CREATE TABLE orders (
            order_id INTEGER PRIMARY KEY,
            region_code TEXT NOT NULL REFERENCES regions(region_code),
            amount REAL NOT NULL,
            status TEXT NOT NULL,
            internal_flag TEXT
        );
        INSERT INTO orders VALUES (1, 'US', 400.0, 'completed', 'x'), (2, 'KR', 600.0, 'completed', 'y');
        """,
    )
    csv_path = tmp_path / "quotas.csv"
    csv_path.write_text("region_code,quota\nUS,1000\nKR,1200\n", encoding="utf-8")

    svc = OntologyService(settings)
    svc.add_datasource("sales", f"sqlite:///{sales_db}")
    svc.add_datasource("targets", str(csv_path))

    # Model Terms (one certified, one draft) and a SQL attribute, leaving orders.internal_flag unmodeled.
    svc.save_table_terms(
        "regions",
        [
            {
                "name": "Sales Region",
                "description": "Geographic sales region.",
                "columns": [
                    {"column": "region_code", "display_name": "Region Code"},
                    {"column": "region_name", "display_name": "Region Name"},
                ],
            }
        ],
        datasource="sales",
    )
    svc.update_term("Sales Region", status="certified", datasource="sales")
    svc.save_table_terms(
        "orders",
        [
            {
                "name": "Sales Order",
                "description": "Customer sales order.",
                "columns": [
                    {"column": "order_id", "display_name": "Order ID"},
                    {"column": "amount", "display_name": "Order Amount"},
                    {"column": "status", "display_name": "Order Status"},
                ],
            }
        ],
        datasource="sales",
    )
    svc.save_sql_attribute(
        "Sales Order",
        "Total Order Amount",
        "SUM(orders.amount)",
        description="Sum of order amounts.",
        kind="measure",
        status="certified",
        datasource="sales",
    )

    # Knowledge entity with a superseded row (old 50,000 -> current 90,000; unfiltered sum would be 140,000).
    svc.knowledge.define_entity(
        "Regional Plan",
        [
            {"name": "region_code", "type": "text", "required": True},
            {"name": "budget_usd", "type": "number", "required": True},
        ],
        table="regional_plans",
        keys=["region_code"],
    )
    added = svc.knowledge.add_records(
        "Regional Plan",
        [{"region_code": "US", "budget_usd": 50000}],
        source={"title": "Q1 Plan"},
    )
    svc.knowledge.edit_records(
        "Regional Plan",
        "supersede",
        [added["inserted"][0]],
        values={"budget_usd": 90000},
        source={"title": "Q2 Plan"},
    )

    # 1) Superseded knowledge row warning + grounding + applied_joins + term_review_status + verification_questions.
    unfiltered_sql = """
    SELECT r.region_name, SUM(o.amount), MAX(q.quota), SUM(p.budget_usd)
    FROM sales.regions r
    JOIN sales.orders o ON o.region_code = r.region_code
    JOIN targets.quotas q ON q.region_code = r.region_code
    JOIN knowledge.regional_plans p ON p.region_code = r.region_code
    GROUP BY r.region_name
    """
    mcp = build_server(settings, svc)
    async with Client(mcp) as client:
        val_tool = await client.call_tool(
            "validate_sql",
            {"sql": unfiltered_sql, "datasource": "sales", "question": "Regional revenue and budget"},
        )
        val = val_tool.data
        assert val["valid"] is True
        assert any("superseded" in w and "regional_plans" in w for w in val["warnings"]), val["warnings"]
        term_names = {t["term"] for t in val["grounding"]["terms"]}
        assert {"Sales Region", "Sales Order", "Regional Plan"} <= term_names
        assert "Sales Order" in val["grounding"]["draft_terms"]
        assert "Sales Region" not in val["grounding"]["draft_terms"]
        assert any(sa["name"] == "Total Order Amount" for sa in val["grounding"]["sql_attributes"])
        assert "quotas.quota" in val["grounding"]["unmodeled_columns"]
        assert len(val["applied_joins"]) == 3
        assert any(tr["term"] == "Sales Region" and tr["status"] == "certified" for tr in val["term_review_status"])
        assert any(tr["term"] == "Sales Order" and tr["status"] == "draft" for tr in val["term_review_status"])
        assert any("draft" in q.lower() for q in val["verification_questions"])

        # run_sql without current=True warns on superseded rows; with current=True returns 90,000 (not 140,000) with no stale warning.
        ran_unfiltered = (
            await client.call_tool("run_sql", {"sql": unfiltered_sql, "datasource": "sales"})
        ).data
        assert ran_unfiltered["rows"][0][3] == 140000.0
        assert any("superseded" in w for w in ran_unfiltered["warnings"])
        assert len(ran_unfiltered["applied_joins"]) == 3
        assert ran_unfiltered["grounding"]["terms"]

        ran_current = (
            await client.call_tool(
                "run_sql", {"sql": unfiltered_sql, "datasource": "sales", "current": True}
            )
        ).data
        assert ran_current["rows"][0][3] == 90000.0
        assert not any("superseded" in w for w in ran_current["warnings"])

    # 2) Empty-result diagnostics on 0-row cross-source query (out-of-range numeric filter).
    empty_run = svc.run_sql(
        """
        SELECT o.order_id, q.quota
        FROM sales.orders o
        JOIN targets.quotas q ON q.region_code = o.region_code
        WHERE o.amount > 999999
        """,
        datasource="sales",
    )
    assert empty_run["rows"] == []
    assert any("999999" in w and ("range" in w.lower() or "matches no row" in w.lower()) for w in empty_run["warnings"]), (
        empty_run["warnings"]
    )

    # 3) Non-SQLite remote source no-copy contract during validate_sql.
    svc.store.insert(
        "datasource",
        {
            "id": "ds_remote_pg",
            "name": "remote_pg",
            "url": "postgresql://localhost/never_open",
            "dialect": "postgres",
            "created_at": "2026-01-01T00:00:00+00:00",
        },
    )
    svc.store.insert(
        "catalog_table",
        {
            "id": "tbl_pg_fx",
            "datasource_id": "ds_remote_pg",
            "schema_name": "public",
            "name": "fx_rates",
            "table_type": "table",
            "pk": ["region_code"],
        },
    )
    for ordinal, (cname, ctype) in enumerate([("region_code", "TEXT"), ("rate", "REAL")]):
        svc.store.insert(
            "catalog_column",
            {
                "id": f"col_pg_{cname}",
                "table_id": "tbl_pg_fx",
                "name": cname,
                "data_type": ctype,
                "ordinal": ordinal,
                "is_unique": 1 if cname == "region_code" else 0,
                "sample_values": ["US", "KR"] if cname == "region_code" else [1.0, 1350.0],
                "value_set_complete": 1 if cname == "region_code" else 0,
                "pii": 0,
            },
        )

    def forbid_remote(*_args, **_kwargs):
        raise AssertionError("validate_sql opened or copied a non-SQLite remote datasource")

    monkeypatch.setattr(svc.connections, "run_readonly", forbid_remote)
    monkeypatch.setattr(svc.connections, "engine", forbid_remote)

    remote_clean = svc.validate_sql(
        "SELECT o.order_id, f.rate FROM sales.orders o JOIN remote_pg.fx_rates f ON f.region_code = o.region_code WHERE f.region_code = 'US'",
        datasource="sales",
    )
    assert remote_clean["valid"] is True and remote_clean["warnings"] == []
    remote_pitfall = svc.validate_sql(
        "SELECT o.order_id, f.rate FROM sales.orders o JOIN remote_pg.fx_rates f ON f.region_code = o.region_code WHERE f.rate = NULL",
        datasource="sales",
    )
    assert remote_pitfall["valid"] is False and any("IS NULL" in e for e in remote_pitfall["errors"])

    # 4) Cross-source pitfalls benchmark: >= 90% recall on dev & unseen, <= 1/10 baseline misses on dev, 0 false alarms, no leaks.
    assert len(XS_SETS["dev"]["pairs"]) >= 20 and len(XS_SETS["dev"]["clean"]) >= 20
    assert len(XS_SETS["unseen"]["pairs"]) >= 10 and len(XS_SETS["unseen"]["clean"]) >= 10

    dev_report = xs_bench.run_set("dev", XS_SETS["dev"])
    assert dev_report.broken == []
    assert dev_report.false_alarms == []
    assert dev_report.recall >= 0.90, dev_report.missed
    dev_fc = XS_SETS["dev"]["first_contact"]
    baseline_misses = dev_fc["pairs"] - dev_fc["caught"]
    assert len(dev_report.missed) * 10 <= baseline_misses

    unseen_report = xs_bench.run_set("unseen", XS_SETS["unseen"])
    assert unseen_report.broken == []
    assert unseen_report.false_alarms == []
    assert unseen_report.recall >= 0.90, unseen_report.missed

    src_code = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "src").rglob("*.py"))
    for set_name in ("dev", "unseen"):
        for pair in XS_SETS[set_name]["pairs"]:
            assert not re.search(rf"(?<![A-Za-z0-9_]){re.escape(pair['id'])}(?![A-Za-z0-9_])", src_code), pair["id"]
            assert pair["wrong"] not in src_code and pair["right"] not in src_code
        for clean in XS_SETS[set_name]["clean"]:
            assert clean["sql"] not in src_code


async def test_multi_source_discovery_and_query_context(settings, tmp_path: Path):
    """Criterion 4: search_ontology, check_answerable, and get_query_context support datasource='*'
    and comma-separated lists within RBAC bounds, returning datasource tags and cross_source_joins.
    """
    retail_db = tmp_path / "retail.sqlite"
    secret_db = tmp_path / "secret_hr.sqlite"
    _sqlite(
        retail_db,
        """
        CREATE TABLE regions (region_code TEXT PRIMARY KEY, region_name TEXT NOT NULL);
        INSERT INTO regions VALUES ('US', 'United States'), ('KR', 'Korea');
        CREATE TABLE line_items (
            item_id INTEGER PRIMARY KEY,
            region_code TEXT NOT NULL REFERENCES regions(region_code),
            sku_code INTEGER NOT NULL,
            revenue REAL NOT NULL
        );
        INSERT INTO line_items VALUES (1, 'US', 101, 500.0), (2, 'KR', 102, 750.0);
        """,
    )
    _sqlite(
        secret_db,
        """
        CREATE TABLE compensation (emp_id INTEGER PRIMARY KEY, base_salary REAL NOT NULL);
        INSERT INTO compensation VALUES (1, 220000.0);
        """,
    )
    csv_dir = tmp_path / "targets_csv"
    csv_dir.mkdir()
    (csv_dir / "quotas.csv").write_text("region_code,annual_quota\nUS,5000\nKR,6000\n", encoding="utf-8")
    (csv_dir / "sku_catalog.csv").write_text("sku_code,category\nSKU-101,Hardware\nSKU-102,Software\n", encoding="utf-8")

    policy_file = tmp_path / "policy.json"
    policy_file.write_text(
        json.dumps(
            {
                "default_deny": True,
                "users": {
                    "admin_user": {"role": "admin", "datasources": ["*"], "token": "tok-admin"},
                    "analyst_user": {
                        "role": "analyst",
                        "datasources": ["retail", "targets", "knowledge"],
                        "token": "tok-analyst",
                    },
                    "empty_user": {"role": "viewer", "datasources": ["unregistered_ds"], "token": "tok-empty"},
                },
            }
        ),
        encoding="utf-8",
    )

    svc = OntologyService(
        replace(settings, access_policy_path=policy_file, user="admin_user", semantic_search=False)
    )
    svc.add_datasource("retail", f"sqlite:///{retail_db}")
    svc.add_datasource("targets", str(csv_dir))
    svc.add_datasource("secret_hr", f"sqlite:///{secret_db}")

    svc.save_table_terms(
        "regions",
        [
            {
                "name": "Region",
                "description": "Sales region master.",
                "columns": [
                    {"column": "region_code", "display_name": "Region Code"},
                    {"column": "region_name", "display_name": "Region Name"},
                ],
            }
        ],
        datasource="retail",
    )
    svc.save_table_terms(
        "line_items",
        [
            {
                "name": "Sales Line",
                "description": "Order line revenue by SKU and region.",
                "columns": [
                    {"column": "item_id", "display_name": "Item ID"},
                    {"column": "sku_code", "display_name": "SKU Code"},
                    {"column": "revenue", "display_name": "Sales Revenue"},
                ],
            }
        ],
        datasource="retail",
    )
    svc.save_table_terms(
        "quotas",
        [
            {
                "name": "Sales Quota",
                "description": "Annual regional sales quota.",
                "columns": [
                    {"column": "region_code", "display_name": "Region Code"},
                    {"column": "annual_quota", "display_name": "Annual Quota"},
                ],
            }
        ],
        datasource="targets",
    )
    svc.save_table_terms(
        "sku_catalog",
        [
            {
                "name": "SKU Catalog",
                "description": "Product SKU category lookup.",
                "columns": [
                    {"column": "sku_code", "display_name": "SKU Code"},
                    {"column": "category", "display_name": "Product Category"},
                ],
            }
        ],
        datasource="targets",
    )
    svc.save_table_terms(
        "compensation",
        [
            {
                "name": "Executive Compensation",
                "description": "Confidential salary table.",
                "columns": [
                    {"column": "emp_id", "display_name": "Employee ID"},
                    {"column": "base_salary", "display_name": "Base Salary"},
                ],
            }
        ],
        datasource="secret_hr",
    )
    svc.knowledge.define_entity(
        "Approved Budget",
        [
            {"name": "region_code", "type": "text", "required": True},
            {"name": "approved_budget", "type": "number", "required": True},
        ],
        table="approved_budgets",
        keys=["region_code"],
    )
    svc.knowledge.add_records(
        "Approved Budget",
        [{"region_code": "US", "approved_budget": 80000}, {"region_code": "KR", "approved_budget": 65000}],
        source={"title": "Board Memo"},
    )

    # RBAC checks on '*' and comma-separated lists.
    with pytest.raises(OntologyError, match="Access denied"):
        svc.search_ontology("quota", datasource="retail,secret_hr", principal="analyst_user")
    with pytest.raises(OntologyError, match="Access denied"):
        svc.check_answerable("Salary and quota", entities=["Base Salary", "Annual Quota"], datasource="retail,secret_hr", principal="analyst_user")
    with pytest.raises(OntologyError, match="Access denied"):
        svc.get_query_context(["Region", "Executive Compensation"], datasource="retail,secret_hr", principal="analyst_user")
    with pytest.raises(OntologyError, match="Access denied"):
        svc.search_ontology("region", datasource="*", principal="empty_user")

    # FastMCP Client running as analyst_user (permitted on retail, targets, knowledge; denied on secret_hr).
    analyst_settings = replace(svc.settings, user="analyst_user")
    svc.principal = "analyst_user"
    mcp = build_server(analyst_settings, svc)
    async with Client(mcp) as client:
        # 1) Multi-source search_ontology with datasource='*' omits secret_hr and tags every hit.
        s_star = (await client.call_tool("search_ontology", {"query": "region", "datasource": "*"})).data
        assert set(s_star["datasources"]) == {"retail", "targets", "knowledge"}
        assert "secret_hr" not in s_star["datasources"]
        assert s_star["hits"]
        assert all("datasource" in h and h["datasource"] != "secret_hr" for h in s_star["hits"])

        s_sal = (await client.call_tool("search_ontology", {"query": "Executive Compensation", "datasource": "*"})).data
        assert all(h.get("name") != "Executive Compensation" for h in s_sal["hits"])

        with pytest.raises(ToolError):
            await client.call_tool("search_ontology", {"query": "salary", "datasource": "retail,secret_hr"})

        # 2) Multi-source check_answerable across 3 datasources turns cross-source question answerable!
        ans = (
            await client.call_tool(
                "check_answerable",
                {
                    "question": "Compare sales revenue, annual quota, and approved budget by region",
                    "entities": ["Sales Revenue", "Annual Quota", "Approved Budget"],
                    "datasource": "*",
                },
            )
        ).data
        assert ans["verdict"] == "answerable", ans
        assert ans["coverage"] == 1.0
        by_ent = {e["entity"]: e for e in ans["entities"]}
        assert by_ent["Sales Revenue"]["datasource"] == "retail"
        assert by_ent["Annual Quota"]["datasource"] == "targets"
        assert by_ent["Approved Budget"]["datasource"] == "knowledge"
        assert any(lnk["state"] == "cross_source" and lnk["candidates"] for lnk in ans["links"]), ans["links"]
        assert "region_code" in ans["next_step"]

        # 3) Multi-source get_query_context with both 'datasource.Term' and unique 'Term' names.
        ctx = (
            await client.call_tool(
                "get_query_context",
                {
                    "terms": [
                        "retail.Region",
                        "retail.Sales Line",
                        "targets.Sales Quota",
                        "SKU Catalog",
                        "Approved Budget",
                    ],
                    "question": "Compare revenue, quota, and budget by region and SKU category",
                    "datasource": "retail,targets,knowledge",
                },
            )
        ).data
        assert ctx["dialect"] == "sqlite"
        assert ctx["datasources"] == ["retail", "targets", "knowledge"]
        q_tables = {t["name"]: t["qualified_table"] for t in ctx["terms"]}
        assert q_tables == {
            "Region": "retail.regions",
            "Sales Line": "retail.line_items",
            "Sales Quota": "targets.quotas",
            "SKU Catalog": "targets.sku_catalog",
            "Approved Budget": "knowledge.approved_budgets",
        }
        # Internal retail join path (line_items -> regions) is preserved alongside cross_source_joins.
        assert ctx["join_path"]["by_datasource"]["retail"]["hops"]
        cs_joins = ctx["cross_source_joins"]
        assert any(
            "retail.regions.region_code" in j["on"] and "targets.quotas.region_code" in j["on"]
            for j in cs_joins
        ), cs_joins
        assert any(
            "knowledge.approved_budgets.region_code" in j["on"] for j in cs_joins
        ), cs_joins
        # SKU integer vs text mismatch caution and 1:N fan-out caution are surfaced.
        sku_join = next(
            j for j in cs_joins if "line_items.sku_code" in j["on"] and "sku_catalog.sku_code" in j["on"]
        )
        assert sku_join["type_compatible"] is False
        assert any("Key format differs" in c for c in sku_join["cautions"])
        assert "datasource.table" in ctx["sql_rules"]

        # Single-source behavior remains 100% intact.
        single = (await client.call_tool("get_query_context", {"terms": ["Region"], "datasource": "retail"})).data
        assert single["datasource"] == "retail"
        assert single["terms"][0]["qualified_table"] == '"regions"'
