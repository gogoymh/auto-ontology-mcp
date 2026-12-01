"""PII-tagged columns: their values never leave the database through the server's own reads.

Ported from Auto Ontology's PII value withholding (87583ba9, 3eb8fa6b). A SQLite database holds
canary values in personal-data columns; every result the server reads from it, every row of the
store and every tool reply is checked for them. Each test also checks that a non-PII value does
move, so a server that samples nothing cannot pass for one that withholds the right columns.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from auto_ontology_mcp import catalog, inference
from auto_ontology_mcp import service as service_module
from auto_ontology_mcp import store as store_module
from auto_ontology_mcp.catalog import PiiPatterns
from auto_ontology_mcp.datasources import error_kind
from auto_ontology_mcp.inference import Candidate, probe_containment
from auto_ontology_mcp.profiling import pii_column_names, pii_name_rule
from auto_ontology_mcp.service import OntologyError, OntologyService
from auto_ontology_mcp.sqlcheck import (
    MaskedSql,
    inherited_pii,
    pii_outputs,
    pii_reads,
    traced_lineage,
    view_lineage,
    view_sources,
)

CANARY = "pii-canary-7f3a9c"
SCRUBBED = "Scrubbed deleted values from the store files"


@pytest.fixture()
def people_db(tmp_path: Path) -> Path:
    path = tmp_path / "people.sqlite"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, phone TEXT, status TEXT)")
    con.executemany(
        "INSERT INTO users VALUES (?, ?, ?, ?)",
        [(i, f"{CANARY}-{i}@example.invalid", f"{CANARY}-555-{i % 3}", s) for i, s in enumerate(["open", "open", "closed"] * 4)],
    )
    con.commit()
    con.close()
    return path


@pytest.fixture()
def unnamed_db(people_db: Path) -> Path:
    """The same data under names no rule matches, for tags only a pattern sets."""
    con = sqlite3.connect(people_db)
    con.execute("ALTER TABLE users RENAME COLUMN email TO login")
    con.execute("ALTER TABLE users RENAME COLUMN phone TO desk")
    con.commit()
    con.close()
    return people_db


class Recorder:
    """Wraps Connections.run_readonly and keeps every statement and every row it returned."""

    def __init__(self, svc: OntologyService) -> None:
        self.statements: list[str] = []
        self.rows: list[list] = []
        inner = svc.connections.run_readonly

        def run(ds, sql, **kw):
            result = inner(ds, sql, **kw)
            self.statements.append(sql)
            self.rows.extend(result.rows)
            return result

        svc.connections.run_readonly = run  # type: ignore[method-assign]

    def text(self) -> str:
        return json.dumps(self.rows, default=str)


def store_dump(svc: OntologyService) -> str:
    con = sqlite3.connect(svc.store.path)
    try:
        names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        return json.dumps({n: con.execute(f'SELECT * FROM "{n}"').fetchall() for n in names}, default=str)
    finally:
        con.close()


def column(svc: OntologyService, name: str) -> dict:
    ds = svc.ds("people")
    return next(c for c in svc.store.columns_for_datasource(ds["id"]) if c["name"] == name)


def new_service(settings, **changes) -> OntologyService:
    return OntologyService(replace(settings, **changes))


# ------------------------------------------------------------------ patterns


@pytest.mark.parametrize(
    "patterns,schema,table,col,expected",
    [
        ("email", "", "users", "email", True),
        ("EMAIL", "", "users", "Email", True),
        ("email", "", "users", "email_verified", None),
        ("users.*", "", "users", "status", True),
        ("users.*", "", "orders", "status", None),
        ("hr.staff.ssn", "hr", "staff", "ssn", True),
        ("hr.staff.ssn", "sales", "staff", "ssn", None),
        ("*phone*,!users.phone_type", "", "users", "phone_type", False),
        ("*phone*,!users.phone_type", "", "users", "mobile_phone", True),
    ],
)
def test_pattern_decisions(patterns, schema, table, col, expected):
    assert PiiPatterns.parse(patterns).decide(schema, table, col) is expected


def test_unreadable_tag_raises():
    assert pii_column_names([{"name": "a", "pii": 0}, {"name": "b", "pii": 1}]) == {"b"}
    with pytest.raises(LookupError):
        pii_column_names([{"name": "a"}])


# ------------------------------------------------------------------ canaries


def test_canary_never_read_stored_or_returned(settings, people_db):
    svc = new_service(settings)
    rec = Recorder(svc)
    out = svc.add_datasource("people", f"sqlite:///{people_db}", pii_columns=["users.email", "phone"])
    assert out["scan"]["pii_columns"] == ["users.email", "users.phone"]

    svc.save_table_terms("users", [{"name": "User", "description": "A user account.", "columns": [
        {"column": "id", "display_name": "User ID"}, {"column": "email", "display_name": "Email"},
        {"column": "phone", "display_name": "Phone"}, {"column": "status", "display_name": "Status"}]}])
    replies = [
        svc.describe_table("users"),
        svc.get_modeling_worklist(tables=["users"]),
        svc.get_term("User"),
        svc.get_query_context(["User"]),
        svc.check_answerable("users with pii canary in their email", ["pii canary", "closed"]),
        svc.search_ontology("pii canary"),
        svc.validate_sql("SELECT id FROM users WHERE email = 'PII-CANARY-7F3A9C-1@EXAMPLE.INVALID'"),
        svc.validate_sql("SELECT id FROM users WHERE phone LIKE '%PII-CANARY%'"),
        svc.scan_datasource("people"),
    ]
    with pytest.raises(OntologyError, match="tagged PII"):
        svc.lookup_values("users.email")

    assert CANARY not in rec.text()
    assert CANARY not in store_dump(svc)
    for reply in replies:
        assert CANARY not in json.dumps(reply, default=str)
    # Non-PII values still move.
    assert "closed" in rec.text()
    assert "closed" in json.dumps(svc.describe_table("users"))
    assert column(svc, "status")["sample_values"]
    view = {c["column"]: c for c in svc.describe_table("users")["columns"]}
    assert "pii" in view["email"] and "pii" not in view["status"]
    assert any('"status"' in s and "email" not in s for s in rec.statements)


def test_canary_all_columns_pii_skips_the_sample(settings, people_db):
    svc = new_service(settings, pii_columns=("users.*",))
    rec = Recorder(svc)
    svc.add_datasource("people", f"sqlite:///{people_db}")
    assert not any("LIMIT" in s and "FROM \"users\"" in s and "COUNT" not in s for s in rec.statements)
    assert CANARY not in rec.text() and CANARY not in store_dump(svc)
    assert column(svc, "status")["sample_values"] is None


# ------------------------------------------------------------------ tags by column name


@pytest.mark.parametrize(
    "name,category",
    [
        ("ssn", "government_id"),
        ("passport_number", "government_id"),
        ("email", "email_address"),
        ("customer_email", "email_address"),
        ("E-Mail", "email_address"),
        ("EmailAddress", "email_address"),
        ("phone", "phone_number"),
        ("homePhone", "phone_number"),
        ("mobile_number", "phone_number"),
        ("date_of_birth", "date_of_birth"),
        ("DOB", "date_of_birth"),
        ("card_number", "payment_card"),
        ("credit_card_number", "payment_card"),
        ("iban", "banking"),
        ("user_password", "credential"),
        ("ip_address", "online_identifier"),
        ("email_verified", None),
        ("no_email", None),
        ("email_address_hash", None),
        ("phone_type", None),
        ("username", None),
        ("name", None),
        ("address", None),
        ("id", None),
        ("card_count", None),
        ("", None),
    ],
)
def test_name_rules(name, category):
    assert pii_name_rule(name) == category


def test_auto_tag_withholds_values(settings, people_db):
    svc = new_service(settings)
    rec = Recorder(svc)
    out = svc.add_datasource("people", f"sqlite:///{people_db}")
    assert out["scan"]["pii_columns"] == ["users.email", "users.phone"]
    svc.scan_datasource("people")
    with pytest.raises(OntologyError, match="tagged PII"):
        svc.lookup_values("users.email")
    assert CANARY not in rec.text() and CANARY not in store_dump(svc)
    assert column(svc, "status")["sample_values"] and "closed" in rec.text()


def test_scan_result_lists_auto_tagged(settings, people_db):
    svc = new_service(settings)
    out = svc.add_datasource("people", f"sqlite:///{people_db}", pii_columns=["users.status", "users.email"])
    assert out["scan"]["pii_auto_tagged"] == {"users.phone": "phone_number"}
    assert out["scan"]["pii_columns"] == ["users.email", "users.phone", "users.status"]
    # A re-scan, with or without profiling, still says which tags came from the names.
    assert svc.scan_datasource("people", profile=False)["pii_auto_tagged"] == {"users.phone": "phone_number"}


def test_auto_tag_off_switch(settings, people_db):
    svc = new_service(settings)
    svc.add_datasource("people", f"sqlite:///{people_db}")
    assert column(svc, "phone")["pii"] == 1
    for out in (svc.scan_datasource("people", pii_columns=["!users.phone"]), svc.scan_datasource("people")):
        assert out["pii_auto_tagged"] == {"users.email": "email_address"}
        phone = column(svc, "phone")
        assert phone["pii"] == 0 and phone["sample_values"]
    # A server restarted on the same store does not put the tag back either.
    assert column(new_service(settings), "phone")["pii"] == 0
    # From the environment, before anything was ever scanned.
    svc2 = new_service(settings, pii_columns=("!email", "!phone"))
    out = svc2.add_datasource("people2", f"sqlite:///{people_db}")
    assert "pii_auto_tagged" not in out["scan"] and "pii_columns" not in out["scan"]


# ------------------------------------------------------------------ name rules at server start


def scanned_without_name_rules(settings, path: Path, monkeypatch, **add) -> OntologyService:
    """A store as a version without name rules left it."""
    with monkeypatch.context() as m:
        m.setattr(catalog, "pii_name_rule", lambda _name: None)
        svc = new_service(settings)
        svc.add_datasource("people", f"sqlite:///{path}", **add)
    assert CANARY in json.dumps(column(svc, "email")["sample_values"])
    assert CANARY in json.dumps(column(svc, "phone")["sample_values"])
    return svc


def test_startup_tags_scanned_columns_by_name(settings, people_db, monkeypatch):
    scanned_without_name_rules(settings, people_db, monkeypatch)
    svc = new_service(settings)
    for name in ("email", "phone"):
        c = column(svc, name)
        assert c["pii"] == 1 and c["sample_values"] is None and c["is_unique"] is None, c
        with pytest.raises(OntologyError, match="tagged PII"):
            svc.lookup_values(f"users.{name}")
    assert CANARY not in store_dump(svc)
    assert column(svc, "status")["sample_values"] and not column(svc, "status")["pii"]


@pytest.mark.parametrize("source", ["datasource", "environment"])
def test_startup_keeps_saved_off_switch(settings, people_db, monkeypatch, source):
    add = {"pii_columns": ["!users.phone"]} if source == "datasource" else {}
    before = column(scanned_without_name_rules(settings, people_db, monkeypatch, **add), "phone")
    env = {"pii_columns": ("!phone",)} if source == "environment" else {}
    svc = new_service(settings, **env)
    after = column(svc, "phone")
    assert after["pii"] == 0 and after["sample_values"] == before["sample_values"]
    assert after["is_unique"] == before["is_unique"]
    assert svc.lookup_values("users.phone")["top_values"]
    assert column(svc, "email")["pii"] == 1  # the rest is still tagged


def test_startup_logs_columns_tagged_by_name(settings, people_db, monkeypatch, caplog):
    scanned_without_name_rules(settings, people_db, monkeypatch)
    caplog.set_level(logging.INFO, logger=catalog.logger.name)
    caplog.clear()
    new_service(settings)
    messages = [r.getMessage() for r in caplog.records if r.getMessage().startswith("PII tags on")]
    assert messages == [
        "PII tags on people: 2 tagged, 0 untagged, 2 value profiles cleared",
        "PII tags on people by column name: {'users.email': 'email_address', 'users.phone': 'phone_number'}",
    ]
    caplog.clear()
    new_service(settings)
    assert not [r for r in caplog.records if r.getMessage().startswith("PII tags on")]


def test_knowledge_store_is_not_tagged_by_name(settings):
    svc = new_service(settings)
    svc.knowledge.define_entity("Friend", [{"name": "name", "type": "text"}, {"name": "email", "type": "text"}], table="friends")
    svc.knowledge.add_records("Friend", [{"name": "Kim", "email": "kim@example.invalid"}])

    def found(service: OntologyService) -> bool:
        return "kim@example.invalid" in json.dumps(service.lookup_values("friends.email", datasource="knowledge"))

    svc2 = new_service(settings)
    assert found(svc2)
    assert "pii_auto_tagged" not in svc2.scan_datasource("knowledge")
    assert found(svc2)
    # A pattern still tags it.
    svc3 = new_service(settings, pii_columns=("friends.email",))
    with pytest.raises(OntologyError, match="tagged PII"):
        svc3.lookup_values("friends.email", datasource="knowledge")


# ------------------------------------------------------------------ unreadable tags


def test_unreadable_tags_skip_sampling_and_clear_profiles(settings, unnamed_db, monkeypatch):
    svc = new_service(settings)
    svc.add_datasource("people", f"sqlite:///{unnamed_db}")
    assert column(svc, "login")["sample_values"] and column(svc, "status")["sample_values"]

    def unreadable(columns):
        raise LookupError("tag store unavailable")

    monkeypatch.setattr(catalog, "pii_column_names", unreadable)
    rec = Recorder(svc)
    out = svc.scan_datasource("people", tables=["users"])
    assert not any("LIMIT" in s for s in rec.statements), rec.statements
    assert any("Could not read the PII tags of users" in w for w in out["warnings"])
    for name in ("id", "login", "desk", "status"):
        c = column(svc, name)
        assert c["sample_values"] is None and c["is_unique"] is None and c["min_value"] is None, c
    assert CANARY not in store_dump(svc)


# ------------------------------------------------------------------ tags added after a scan


def test_tagged_later_clears_stored_samples(settings, unnamed_db):
    svc = new_service(settings)
    svc.add_datasource("people", f"sqlite:///{unnamed_db}")
    assert CANARY in json.dumps(column(svc, "login")["sample_values"])

    out = svc.scan_datasource("people", profile=False, pii_columns=["users.login"])
    assert out["pii_columns"] == ["users.login"]
    login = column(svc, "login")
    assert login["pii"] == 1 and login["sample_values"] is None and login["is_unique"] is None
    assert column(svc, "status")["sample_values"]
    assert column(svc, "desk")["sample_values"]  # not tagged

    # A client without the pattern does not lift the tag, and a later full scan keeps it out.
    svc2 = new_service(settings)
    svc2.ds("people")  # the saved pattern is on the datasource
    svc2.store.update("datasource", svc2.ds("people")["id"], {"pii_columns": None})
    rec = Recorder(svc2)
    svc2.scan_datasource("people")
    assert column(svc2, "login")["pii"] == 1
    assert "@example.invalid" not in rec.text()


def test_tagged_later_by_environment_on_startup(settings, unnamed_db):
    svc = new_service(settings)
    svc.add_datasource("people", f"sqlite:///{unnamed_db}")
    assert column(svc, "desk")["sample_values"]
    svc2 = new_service(settings, pii_columns=("desk",))
    desk = column(svc2, "desk")
    assert desk["pii"] == 1 and desk["sample_values"] is None
    with pytest.raises(OntologyError, match="tagged PII"):
        svc2.lookup_values("users.desk")


def test_untag_with_exclusion(settings, people_db):
    svc = new_service(settings, pii_columns=("phone",))
    svc.add_datasource("people", f"sqlite:///{people_db}")
    assert column(svc, "phone")["pii"] == 1
    svc.scan_datasource("people", pii_columns=["!users.phone"])
    phone = column(svc, "phone")
    assert phone["pii"] == 0 and phone["sample_values"]


# ------------------------------------------------------------------ tools


def test_lookup_refuses_pii_and_serves_the_rest(settings, people_db):
    svc = new_service(settings)
    svc.add_datasource("people", f"sqlite:///{people_db}", pii_columns=["email"])
    with pytest.raises(OntologyError, match="tagged PII"):
        svc.lookup_values("users.email", contains="canary")
    values = {v["value"] for v in svc.lookup_values("users.status")["top_values"]}
    assert values == {"open", "closed"}


def test_validate_does_not_probe_pii_literals(settings, people_db):
    svc = new_service(settings)
    svc.add_datasource("people", f"sqlite:///{people_db}", pii_columns=["email"])
    rec = Recorder(svc)
    pii = svc.validate_sql("SELECT id FROM users WHERE email = 'PII-CANARY-7F3A9C-1@EXAMPLE.INVALID'")
    assert CANARY not in json.dumps(pii)
    assert CANARY not in rec.text()
    # The same check still runs on a column that is not PII.
    plain = svc.validate_sql("SELECT id FROM users WHERE status = 'Closed'")
    assert any("'closed'" in w for w in plain["warnings"]), plain["warnings"]


# ------------------------------------------------------------------ deleted values leave the store files


def store_bytes(settings) -> bytes:
    """The store as it sits on disk: free pages and the WAL included, which a query never shows."""
    paths = [settings.store_path.with_name(settings.store_path.name + suffix) for suffix in ("", "-wal")]
    return b"".join(p.read_bytes() for p in paths if p.exists())


@pytest.fixture()
def hold_wal(settings):
    """Another open connection keeps the WAL file from being deleted when the server's close, so it is checked too."""
    held: list[sqlite3.Connection] = []

    def hold() -> None:
        con = sqlite3.connect(settings.store_path)
        con.execute("SELECT COUNT(*) FROM meta").fetchone()
        held.append(con)

    yield hold
    for con in held:
        con.close()


def assert_scrubbed(settings) -> None:
    assert settings.store_path.with_name(settings.store_path.name + "-wal").exists()
    assert CANARY.encode() not in store_bytes(settings)


def test_tagging_scrubs_store_files(settings, unnamed_db, hold_wal):
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{unnamed_db}")
    assert CANARY.encode() in store_bytes(settings)
    svc.scan_datasource("people", profile=False, pii_columns=["login", "desk"])
    assert_scrubbed(settings)
    assert column(svc, "status")["sample_values"]


def test_startup_tagging_scrubs_store_files(settings, people_db, monkeypatch, hold_wal, caplog):
    scanned_without_name_rules(settings, people_db, monkeypatch)
    hold_wal()
    assert CANARY.encode() in store_bytes(settings)
    caplog.set_level(logging.INFO, logger=store_module.logger.name)
    svc = new_service(settings)
    assert_scrubbed(settings)
    assert column(svc, "status")["sample_values"]
    assert SCRUBBED in caplog.messages


def test_startup_scrubs_legacy_store_once(settings, people_db, monkeypatch, hold_wal, caplog):
    # A store as the previous version left it: profiles cleared, their bytes still in the file, no scrub mark.
    with monkeypatch.context() as m:
        m.setattr(store_module.Store, "scrub", lambda self: False)
        new_service(settings).add_datasource("people", f"sqlite:///{people_db}")
    con = sqlite3.connect(settings.store_path)
    con.execute("UPDATE catalog_column SET pii = 0, sample_values = 'x' || ? WHERE name = 'email'", (CANARY * 200,))
    con.commit()
    con.execute("UPDATE catalog_column SET sample_values = NULL, min_value = NULL, max_value = NULL")
    con.execute("DELETE FROM meta WHERE key = 'scrub_pending'")
    con.commit()
    con.close()
    hold_wal()
    assert CANARY.encode() in store_bytes(settings)

    caplog.set_level(logging.INFO, logger=store_module.logger.name)
    new_service(settings)
    assert_scrubbed(settings)
    assert caplog.messages.count(SCRUBBED) == 1
    caplog.clear()
    new_service(settings)
    assert SCRUBBED not in caplog.messages


def test_new_store_is_not_scrubbed(settings, caplog):
    caplog.set_level(logging.INFO, logger=store_module.logger.name)
    new_service(settings)
    new_service(settings)
    assert SCRUBBED not in caplog.messages


def test_busy_store_is_scrubbed_at_next_start(settings, unnamed_db, caplog):
    svc = new_service(settings)
    svc.add_datasource("people", f"sqlite:///{unnamed_db}")
    svc.store.busy_timeout_s = 0.05
    reader = sqlite3.connect(settings.store_path)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM meta").fetchone()  # a read held open keeps the WAL from being emptied
    try:
        svc.scan_datasource("people", profile=False, pii_columns=["login", "desk"])
    finally:
        reader.close()
    assert "will retry" in caplog.text
    caplog.set_level(logging.INFO, logger=store_module.logger.name)
    new_service(settings)
    assert SCRUBBED in caplog.messages
    assert CANARY.encode() not in store_bytes(settings)


def test_unreadable_tags_scrub_store_files(settings, unnamed_db, monkeypatch, hold_wal):
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{unnamed_db}")
    assert CANARY.encode() in store_bytes(settings)

    def unreadable(columns):
        raise LookupError("tag store unavailable")

    monkeypatch.setattr(catalog, "pii_column_names", unreadable)
    svc.scan_datasource("people", tables=["users"])
    assert_scrubbed(settings)


# ------------------------------------------------------------------ stored queries


EMAIL = f"{CANARY}-1@example.invalid"


def logged(svc: OntologyService) -> list[dict]:
    return svc.store.all("SELECT question, sql, status, error FROM query_log ORDER BY rowid")


def people(settings, path: Path, **changes) -> OntologyService:
    svc = new_service(settings, **changes)
    svc.add_datasource("people", f"sqlite:///{path}")
    return svc


@pytest.mark.parametrize(
    "where",
    [
        f"email = '{EMAIL}'",
        f"'{EMAIL}' = email",
        f"email IN ('{EMAIL}', 'x')",
        f"email LIKE '%{CANARY}%'",
        f"LOWER(email) = LOWER('{EMAIL}')",
        f"instr(email, '{CANARY}') > 0",
        f'email = "{EMAIL}"',
        f"id IN (SELECT id FROM users WHERE phone = '{CANARY}-555-1')",
        f"'{EMAIL}' IN (SELECT email FROM users)",
        f"CASE email WHEN '{EMAIL}' THEN 1 END = 1",
        f"email = '{EMAIL}' -- {EMAIL}",
    ],
)
def test_query_log_masks_comparisons(settings, people_db, where):
    svc = people(settings, people_db)
    svc.run_sql(f"SELECT id FROM users WHERE {where}", question=f"Who is {EMAIL} ({CANARY}-555-1)?")
    row = logged(svc)[-1]
    assert row["status"] == "ok"
    assert "?" in row["sql"]
    assert CANARY not in row["sql"]
    assert "[pii]" in row["question"]
    if EMAIL in where:
        assert EMAIL not in row["question"]


@pytest.mark.parametrize(
    "sql",
    [
        f"WITH t AS (SELECT email AS e FROM users) SELECT e FROM t WHERE e = '{EMAIL}'",
        f"SELECT v FROM (SELECT LOWER(email) AS v FROM users) AS d WHERE v = '{EMAIL}'",
        f"SELECT v FROM (SELECT status AS v FROM users UNION ALL SELECT email FROM users) AS d WHERE v = '{EMAIL}'",
        f"SELECT SUM(CASE WHEN email = '{EMAIL}' THEN 1 ELSE 0 END) FROM users",
    ],
)
def test_query_log_masks_through_lineage(settings, people_db, sql):
    svc = people(settings, people_db)
    svc.run_sql(sql)
    assert "?" in logged(svc)[-1]["sql"]
    assert CANARY.encode() not in store_bytes(settings)


def test_query_log_masks_failed_queries(settings, people_db):
    svc = people(settings, people_db)
    for sql in (
        f"SELECT id FROM users WHERE email = '{EMAIL}' AND no_such_function(id) = 1",
        f"SELECT id FROM users WHERE emial = '{EMAIL}'",
    ):
        with pytest.raises(OntologyError):
            svc.run_sql(sql, question=f"Find {EMAIL}")
    rows = logged(svc)
    assert [r["status"] for r in rows] == ["error", "error"]
    assert CANARY not in json.dumps(rows)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM users WHERE status = 'open'  -- open ones",
        "SELECT email FROM users WHERE id > 3 LIMIT 5",
        "SELECT status, COUNT(email) FROM users GROUP BY status HAVING COUNT(email) > 1",
        "SELECT * FROM users WHERE email IS NOT NULL AND status IN ('open', 'closed')",
    ],
)
def test_query_log_keeps_other_queries(settings, people_db, sql):
    svc = people(settings, people_db)
    svc.run_sql(sql, question="How many are open?")
    assert logged(svc)[-1]["sql"] == sql
    assert logged(svc)[-1]["question"] == "How many are open?"


def test_query_log_keeps_other_literals(settings, people_db):
    svc = people(settings, people_db)
    svc.run_sql(f"SELECT id, 'tag' FROM users WHERE status = 'open' AND email <> '{EMAIL}' LIMIT 7")
    sql = logged(svc)[-1]["sql"]
    assert "status = 'open'" in sql and "'tag'" in sql and "LIMIT 7" in sql and "email <> ?" in sql


def test_example_query_masks_pii(settings, people_db):
    svc = people(settings, people_db)
    sql = f"SELECT id FROM users WHERE email = '{EMAIL}' AND status = 'open'"
    out = svc.save_example_query(f"Open rows of {EMAIL}", sql, note=f"{EMAIL} asked")
    assert out["pii_masked"] == ["users.email"]
    assert out["saved"]["question"] == "Open rows of [pii]"
    [saved] = svc.store.examples(svc.ds("people")["id"])
    assert saved["sql"] == "SELECT id FROM users WHERE email = ? AND status = 'open'"
    assert saved["note"] == "[pii] asked"
    assert CANARY.encode() not in store_bytes(settings)
    # The masked SQL still saves again, as an import of an export does.
    again = svc.save_example_query(saved["question"], saved["sql"], saved["note"])
    assert again["examples"] == 1 and "pii_masked" not in again
    assert "pii_masked" not in svc.save_example_query("Open rows", "SELECT id FROM users WHERE status = 'open'")


def store_queries(svc: OntologyService) -> None:
    sql = f"SELECT id FROM users WHERE login = '{EMAIL}' AND status = 'open'"
    svc.run_sql(sql, question=f"Find {EMAIL}")
    svc.save_example_query(f"Rows of {EMAIL}", sql, note=f"for {EMAIL}")


def assert_queries_masked(svc: OntologyService) -> None:
    [row] = logged(svc)
    [saved] = svc.store.examples(svc.ds("people")["id"])
    assert row["sql"] == saved["sql"] == "SELECT id FROM users WHERE login = ? AND status = 'open'"
    assert (row["question"], saved["question"], saved["note"]) == ("Find [pii]", "Rows of [pii]", "for [pii]")


def test_tagging_masks_stored_queries_on_scan(settings, unnamed_db, hold_wal):
    svc = people(settings, unnamed_db)
    hold_wal()
    store_queries(svc)
    assert CANARY.encode() in store_bytes(settings)
    svc.scan_datasource("people", profile=False, pii_columns=["login", "desk"])
    assert_queries_masked(svc)
    assert_scrubbed(settings)


def test_tagging_masks_stored_queries_on_startup(settings, unnamed_db, hold_wal):
    store_queries(people(settings, unnamed_db))
    hold_wal()
    assert CANARY.encode() in store_bytes(settings)
    svc = new_service(settings, pii_columns=("login", "desk"))
    assert_queries_masked(svc)
    assert_scrubbed(settings)


def test_startup_masks_legacy_queries_once(settings, unnamed_db, monkeypatch, hold_wal, caplog):
    # A store as the previous version left it: the column tagged, the queries as written, no mask mark.
    svc = people(settings, unnamed_db, pii_columns=("login", "desk"))
    with monkeypatch.context() as m:
        m.setattr(service_module, "mask_pii_literals", lambda sql, columns, dialect: MaskedSql(sql))
        store_queries(svc)
    con = sqlite3.connect(settings.store_path)
    con.execute("DELETE FROM meta WHERE key = 'mask_pending'")
    con.commit()
    con.close()
    hold_wal()
    assert CANARY.encode() in store_bytes(settings)

    caplog.set_level(logging.INFO, logger=service_module.logger.name)
    svc = new_service(settings)
    assert_queries_masked(svc)
    assert_scrubbed(settings)
    message = "Masked PII values in 1 logged and 1 example queries"
    assert caplog.messages.count(message) == 1
    caplog.clear()
    new_service(settings)
    assert message not in caplog.messages


# SQLite puts the value it could not read into the message: bad JSON path: '<value>'.
FAILS_ON_EMAIL = "SELECT json_extract('{}', email) FROM users"


@pytest.mark.parametrize(
    "sql",
    [
        FAILS_ON_EMAIL,
        "WITH t AS (SELECT email AS e FROM users) SELECT json_extract('{}', e) FROM t",
        "SELECT json_extract('{}', v) FROM (SELECT * FROM (SELECT LOWER(email) AS v FROM users) AS a) AS b",
        "SELECT id FROM users WHERE json_extract('{}', email) IS NULL",
    ],
)
def test_error_message_of_pii_query_is_withheld(settings, people_db, sql):
    svc = people(settings, people_db)
    with pytest.raises(OntologyError) as raised:
        svc.run_sql(sql)
    assert CANARY in str(raised.value)  # the caller still hears what the database said
    [row] = logged(svc)
    assert row["error"] == "OperationalError: [pii]"
    assert CANARY.encode() not in all_bytes(settings)


@pytest.mark.parametrize("dialect", ["sqlite", "postgres", "duckdb", "mysql", "tsql", "oracle", "snowflake", "bigquery"])
def test_error_message_of_pii_query_is_withheld_in_dialects(dialect):
    tables = [{"id": n, "schema_name": "", "name": n, "table_type": "table"} for n in ("users", "states")]
    columns = [{"table_id": "users", "pii": True}, {"table_id": "states", "pii": False}]
    for sql in (
        "SELECT CAST(email AS INT) FROM users",
        "SELECT CAST(status AS INT) FROM Users AS u",
        "SELECT 1 FROM states WHERE name IN (SELECT status FROM users)",
        "WITH users AS (SELECT * FROM users) SELECT * FROM users",
        "SELECT * FROM (WITH gone AS (SELECT 1 AS a) SELECT a FROM gone) AS x, gone",
        "SELECT * FROM dropped_since",
        "SELECT ((( email FROM users",
    ):
        assert pii_reads(sql, tables, columns, dialect), sql
    for sql in ("SELECT CAST(name AS INT) FROM states", "WITH t AS (SELECT name FROM states) SELECT * FROM t", "SELECT 1"):
        assert pii_reads(sql, tables, columns, dialect) == [], sql
    assert pii_reads("SELECT * FROM users", tables, [{"table_id": "users", "pii": False}], dialect) == []


@pytest.fixture()
def view_db(probe_db: Path) -> Path:
    """probe_db with views over orders (raw is PII there, user_id is computed from it) and over a PII-free table."""
    con = sqlite3.connect(probe_db)
    con.execute("CREATE TABLE states (id INTEGER PRIMARY KEY, name TEXT)")
    con.execute("INSERT INTO states VALUES (1, 'open')")
    con.execute("CREATE VIEW order_users AS SELECT id, user_id AS buyer FROM orders")
    con.execute("CREATE VIEW buyers AS WITH b AS (SELECT buyer FROM order_users) SELECT buyer FROM b")
    con.execute("CREATE VIEW state_names AS SELECT name FROM states")
    con.commit()
    con.close()
    return probe_db


def failed_log(svc: OntologyService, sql: str) -> str:
    """The error the query log keeps for *sql*, which the database refuses with a message quoting a value."""
    with pytest.raises(OntologyError) as raised:
        svc.run_sql(sql)
    assert CANARY in str(raised.value) or "open" in str(raised.value)
    return logged(svc)[-1]["error"]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT user_id FROM orders",
        "SELECT SUM(user_id) FROM orders WHERE id > 0",
        "SELECT name FROM states WHERE id IN (SELECT user_id FROM orders)",
    ],
)
def test_error_message_of_pii_table_query_is_withheld(settings, view_db, sql):
    svc = probing(settings, view_db, pii_columns=("orders.raw",))
    assert failed_log(svc, sql) == "OperationalError: [pii]"
    assert CANARY.encode() not in all_bytes(settings)


@pytest.mark.parametrize("sql", ["SELECT buyer FROM order_users", "SELECT buyer FROM buyers"])
def test_error_message_of_view_over_pii_table_is_withheld(settings, view_db, sql):
    svc = probing(settings, view_db, pii_columns=("orders.raw",))
    assert failed_log(svc, sql) == "OperationalError: [pii]"
    assert CANARY.encode() not in all_bytes(settings)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT json_extract('{}', name) FROM states",
        "SELECT json_extract('{}', name) FROM state_names",
        "SELECT json_extract('{}', 'open')",
    ],
)
def test_error_message_without_pii_is_kept(settings, view_db, sql):
    svc = probing(settings, view_db, pii_columns=("orders.raw",))
    with pytest.raises(OntologyError) as raised:
        svc.run_sql(sql)
    [row] = logged(svc)
    assert "open" in row["error"]
    assert row["error"] in str(raised.value)


@pytest.mark.parametrize("definition", [None, "CREATE VIEW broken AS ((("])
def test_error_message_of_unknown_view_is_withheld(settings, view_db, monkeypatch, definition):
    monkeypatch.setattr(sa.engine.reflection.Inspector, "get_view_definition", lambda *a, **k: definition)
    svc = probing(settings, view_db, pii_columns=("orders.raw",))
    assert failed_log(svc, "SELECT json_extract('{}', name) FROM state_names") == "OperationalError: [pii]"


def fail_on_tables(svc: OntologyService) -> None:
    for sql in (
        "SELECT user_id FROM orders",
        "SELECT buyer FROM buyers",
        "SELECT json_extract('{}', name) FROM state_names",
    ):
        with pytest.raises(OntologyError):
            svc.run_sql(sql)


def test_startup_withholds_legacy_table_error_messages(settings, view_db, monkeypatch, hold_wal, caplog):
    # A store as the previous version left it: the messages as written, views without their sources, no mark of this pass.
    with monkeypatch.context() as m:
        m.setattr(service_module, "pii_reads", lambda *args: [])
        svc = probing(settings, view_db, pii_columns=("orders.raw",))
        fail_on_tables(svc)
    con = sqlite3.connect(settings.store_path)
    con.execute("ALTER TABLE catalog_table DROP COLUMN view_sources")
    con.execute("DELETE FROM meta WHERE key = 'mask_table_error'")
    con.commit()
    con.close()
    hold_wal()
    assert CANARY.encode() in store_bytes(settings)

    caplog.set_level(logging.INFO, logger=service_module.logger.name)
    svc = new_service(settings)
    # The sources of the old views are unknown until the next scan, so the PII-free view's message goes too.
    assert [row["error"] for row in logged(svc)] == ["[pii]"] * 3
    assert CANARY.encode() not in all_bytes(settings)
    message = "Withheld the stored database errors of 3 queries"
    assert caplog.messages.count(message) == 1
    caplog.clear()
    new_service(settings)
    assert message not in caplog.messages


def fail_on_login(svc: OntologyService) -> None:
    for sql in (
        "SELECT json_extract('{}', login) FROM users",
        "SELECT json_extract('{}', 'open')",
    ):
        with pytest.raises(OntologyError):
            svc.run_sql(sql)


def assert_errors_withheld(svc: OntologyService, settings) -> None:
    pii, plain = logged(svc)
    assert pii["error"] == "[pii]"
    assert "open" in plain["error"]  # the error of a query that reads no PII stays
    assert CANARY.encode() not in all_bytes(settings)


def test_startup_withholds_legacy_error_messages(settings, unnamed_db, monkeypatch, hold_wal, caplog):
    # A store as the previous version left it: the column tagged, the message as written, no mark of this pass.
    svc = people(settings, unnamed_db, pii_columns=("login", "desk"))
    with monkeypatch.context() as m:
        m.setattr(service_module, "pii_reads", lambda *args: [])
        fail_on_login(svc)
    con = sqlite3.connect(settings.store_path)
    con.execute("DELETE FROM meta WHERE key = 'mask_error'")
    con.commit()
    con.close()
    hold_wal()
    assert CANARY.encode() in store_bytes(settings)

    caplog.set_level(logging.INFO, logger=service_module.logger.name)
    svc = new_service(settings)
    assert_errors_withheld(svc, settings)
    message = "Withheld the stored database errors of 1 queries"
    assert caplog.messages.count(message) == 1
    caplog.clear()
    new_service(settings)
    assert message not in caplog.messages


@pytest.mark.parametrize("at", ["scan", "startup"])
def test_tagging_withholds_stored_error_messages(settings, unnamed_db, hold_wal, at):
    svc = people(settings, unnamed_db)
    hold_wal()
    fail_on_login(svc)
    assert CANARY in logged(svc)[0]["error"]
    if at == "scan":
        svc.scan_datasource("people", profile=False, pii_columns=["login", "desk"])
    else:
        svc = new_service(settings, pii_columns=("login", "desk"))
    assert_errors_withheld(svc, settings)


def db_error(name: str, *args, **attrs) -> Exception:
    exc = type(name, (Exception,), attrs)(*args)
    wrapper = Exception(f"wrapped {CANARY}")
    wrapper.orig = exc  # as SQLAlchemy keeps the driver's error
    return wrapper


@pytest.mark.parametrize(
    "error, kind",
    [
        (db_error("InvalidTextRepresentation", CANARY, sqlstate="22P02"), "InvalidTextRepresentation (22P02)"),
        (db_error("DataError", CANARY, pgcode="22P02"), "DataError (22P02)"),
        (db_error("OperationalError", 1292, f"Truncated incorrect value: '{CANARY}'"), "OperationalError (1292)"),
        (db_error("DatabaseError", SimpleNamespace(full_code="ORA-01722")), "DatabaseError (ORA-01722)"),
        (db_error("OperationalError", f"bad JSON path: '{CANARY}'"), "OperationalError"),
        (db_error("Error", CANARY, sqlstate=CANARY), "Error"),
        (ValueError(CANARY), "ValueError"),
    ],
)
def test_error_kind_keeps_the_code(error, kind):
    assert error_kind(error) == kind


# ------------------------------------------------------------------ SQL attributes and concept bodies


def modeled_people(settings, path: Path, **changes) -> OntologyService:
    svc = people(settings, path, **changes)
    svc.save_table_terms(
        "users",
        [{"name": "Account", "description": "One user.", "columns": [{"column": "id", "display_name": "Account ID"}]}],
    )
    return svc


def attributes(svc: OntologyService) -> dict[str, dict]:
    return {a["name"]: a for a in svc.store.sql_attributes_for_datasource(svc.ds("people")["id"])}


def concept(svc: OntologyService, name: str = "Vip Rule") -> dict:
    return svc.store.one("SELECT description, body FROM term WHERE name = ?", (name,))


def all_bytes(settings) -> bytes:
    """Every store file the server writes, the knowledge store and WALs included."""
    return b"".join(p.read_bytes() for p in settings.home.glob("*") if p.is_file() and p.name != "people.sqlite")


@pytest.mark.parametrize(
    "kind,expression,stored",
    [
        ("measure", f"SUM(CASE WHEN users.email = '{EMAIL}' THEN 1 ELSE 0 END)", "SUM(CASE WHEN users.email = ? THEN 1 ELSE 0 END)"),
        ("measure", f"COUNT(CASE WHEN email = '{EMAIL}' THEN 1 END)", "COUNT(CASE WHEN email = ? THEN 1 END)"),
        ("filter", f"users.email = '{EMAIL}' AND users.status = 'open'", "users.email = ? AND users.status = 'open'"),
        ("dimension", f"CASE users.email WHEN '{EMAIL}' THEN 'a' END", None),
        ("query", f"SELECT id FROM users WHERE email = '{EMAIL}'", "SELECT id FROM users WHERE email = ?"),
    ],
)
def test_sql_attribute_masks_pii(settings, people_db, kind, expression, stored):
    svc = modeled_people(settings, people_db)
    out = svc.save_sql_attribute("Account", "Vip", expression, f"Counts {EMAIL}", kind)
    assert out["pii_masked"] == ["users.email"]
    saved = attributes(svc)["Vip"]
    assert saved["expression"] == out["sql_attribute"]["expression"]
    assert "?" in saved["expression"] and (stored is None or saved["expression"] == stored)
    assert saved["description"] == "Counts [pii]"
    assert "?" in saved["validation"]["probe"]
    assert CANARY not in store_dump(svc)
    assert CANARY.encode() not in all_bytes(settings)
    # The stored form saves again, from the call and from the attribute itself.
    assert "pii_masked" not in svc.save_sql_attribute("Account", "Vip", saved["expression"], kind=kind)
    assert "pii_masked" not in svc.save_sql_attribute("Account", "Vip", kind=kind)


BODY = f"""Rows of {EMAIL} are VIP.

```sql
SELECT id
FROM users
WHERE email = '{EMAIL}' AND status = 'open';
SELECT 1
```

Filter with `users.phone = '{CANARY}-555-1'` or `WHERE email IN ('{EMAIL}')`."""


def test_concept_body_masks_pii(settings, people_db):
    svc = modeled_people(settings, people_db)
    out = svc.knowledge.save_concept("Vip Rule", f"About {EMAIL}: `email = '{EMAIL}'`", body=BODY)
    assert out["pii_masked"] == ["users.email", "users.phone"]
    row = concept(svc)
    assert row["description"] == "About [pii]: `email = ?`"
    assert "Rows of [pii] are VIP." in row["body"]
    assert "status = 'open'" in row["body"] and "SELECT 1\n```" in row["body"]
    assert "`users.phone = ?`" in row["body"] and "`WHERE email IN (?)`" in row["body"]
    svc.knowledge.save_concept("Vip Rule", append_body=f"Also `email <> '{EMAIL}'`.")
    assert concept(svc)["body"].endswith("Also `email <> ?`.")
    assert CANARY not in store_dump(svc)
    assert CANARY.encode() not in all_bytes(settings)


def test_masked_ontology_exports_and_imports(settings, people_db, tmp_path):
    svc = modeled_people(settings, people_db)
    svc.save_sql_attribute("Account", "Vip", f"users.email = '{EMAIL}'", kind="filter")
    svc.knowledge.save_concept("Vip Rule", "VIP accounts.", body=BODY, datasource="people")
    document = svc.export_ontology("people")["document"]
    assert CANARY not in document and "users.email = ?" in document and "[pii]" in document

    other = replace(settings, home=tmp_path / "other", store_path=tmp_path / "other" / "ontology.db")
    target = people(other, people_db)
    report = target.import_ontology(document, "people")
    assert report["skipped"] == []
    assert attributes(target)["Vip"]["expression"] == "users.email = ?"
    assert concept(target)["body"] == concept(svc)["body"]


def store_attributes_and_bodies(svc: OntologyService) -> None:
    svc.save_sql_attribute("Account", "Vip", f"login = '{EMAIL}'", f"Is {EMAIL}", "filter")
    svc.save_sql_attribute("Account", "Gone", f"login = '{EMAIL}'", kind="filter")
    svc.save_sql_attribute("Account", "Gone", delete=True)
    svc.knowledge.save_concept("Vip Rule", f"About {EMAIL}", body=f"`login = '{EMAIL}'`")


def assert_attributes_and_bodies_masked(svc: OntologyService, settings) -> None:
    saved = attributes(svc)["Vip"]
    assert (saved["expression"], saved["description"]) == ("login = ?", "Is [pii]")
    assert concept(svc) == {"description": "About [pii]", "body": "`login = ?`"}
    assert CANARY not in store_dump(svc)
    assert CANARY.encode() not in all_bytes(settings)


def test_tagging_masks_stored_attributes_and_bodies(settings, unnamed_db, hold_wal):
    svc = modeled_people(settings, unnamed_db)
    hold_wal()
    store_attributes_and_bodies(svc)
    assert CANARY.encode() in (settings.home / "knowledge.sqlite").read_bytes()
    svc.scan_datasource("people", profile=False, pii_columns=["login", "desk"])
    assert_attributes_and_bodies_masked(svc, settings)


def test_startup_masks_legacy_attributes_and_bodies(settings, unnamed_db, monkeypatch, hold_wal, caplog):
    # A store as the previous version left it: the column tagged, the text as written, no mark of this pass.
    svc = modeled_people(settings, unnamed_db, pii_columns=("login", "desk"))
    with monkeypatch.context() as m:
        m.setattr(service_module, "mask_pii_code", lambda code, *args: MaskedSql(code))
        m.setattr(service_module, "mask_pii_markdown", lambda text, catalogs: MaskedSql(text))
        store_attributes_and_bodies(svc)
    con = sqlite3.connect(settings.store_path)
    con.execute("DELETE FROM meta WHERE key = 'mask_prose'")
    con.commit()
    con.close()
    hold_wal()
    assert CANARY.encode() in store_bytes(settings)

    caplog.set_level(logging.INFO, logger=service_module.logger.name)
    svc = new_service(settings)
    assert_attributes_and_bodies_masked(svc, settings)
    message = "Masked PII values in 1 SQL attributes and 1 Terms"
    assert caplog.messages.count(message) == 1
    caplog.clear()
    new_service(settings)
    assert message not in caplog.messages


def test_plain_attributes_and_bodies_are_kept(settings, people_db):
    svc = modeled_people(settings, people_db)
    for kind, expression in (
        ("measure", "COUNT(users.email)"),
        ("filter", "users.status = 'open' -- open ones"),
        ("filter", "users.email IS NOT NULL AND users.status IN ('open')"),
        ("query", "SELECT email FROM users WHERE id > 3"),
    ):
        out = svc.save_sql_attribute("Account", "Plain", expression, "Open ones, 'open'.", kind)
        assert "pii_masked" not in out
        assert attributes(svc)["Plain"]["expression"] == expression
    body = (
        "Call `email` 'open'; `status = 'open'`; `COUNT(email) > 3`.\n\n"
        "```python\nif email == 'x':  # not SQL\n    pass\n```\n\n```sql\nSELECT email  -- all\nFROM users;\n```"
    )
    out = svc.knowledge.save_concept("Vip Rule", "Plain `status = 'open'`.", body=body)
    assert "pii_masked" not in out
    assert concept(svc) == {"description": "Plain `status = 'open'`.", "body": body}


# ------------------------------------------------------------------ measured values


def measured(svc: OntologyService, name: str = "Measure") -> dict:
    return attributes(svc)[name]["validation"]


@pytest.mark.parametrize(
    "expression",
    [
        "MAX(users.email)",
        "MIN(email)",
        "'x' || MAX(lower(users.email))",
        "(SELECT MAX(u.email) FROM users u)",
        "(SELECT MAX(e) FROM (SELECT email AS e FROM users) t)",
        "MAX(CASE WHEN users.status = 'open' THEN users.phone END)",
        "MAX(users.email) -- latest",
    ],
)
def test_measure_of_pii_stores_no_value(settings, people_db, expression):
    svc = modeled_people(settings, people_db)
    recorder = Recorder(svc)
    svc.save_sql_attribute("Account", "Measure", expression)
    validation = measured(svc)
    assert validation["ok"] and "value_over_whole_table" not in validation and validation["pii_withheld"]
    assert recorder.statements and CANARY not in recorder.text()
    assert CANARY not in store_dump(svc)
    assert CANARY.encode() not in all_bytes(settings)
    with pytest.raises(OntologyError):  # the database still checks the expression
        svc.save_sql_attribute("Account", "Bad", "MAX(users.email) + nope(1)")


@pytest.mark.parametrize(
    "expression,value",
    [
        ("COUNT(users.email)", 12),
        ("COUNT(DISTINCT email)", 12),
        ("COUNT(*)", 12),
        ("MAX(users.status)", "open"),
        ("SUM(CASE WHEN users.email IS NOT NULL THEN 1 ELSE 0 END)", 12),
        ("(SELECT MAX(n) FROM (SELECT COUNT(email) AS n FROM users) t)", 12),
    ],
)
def test_measure_counts_keep_value(settings, people_db, expression, value):
    svc = modeled_people(settings, people_db)
    svc.save_sql_attribute("Account", "Measure", expression)
    assert measured(svc)["value_over_whole_table"] == value
    assert "pii_withheld" not in measured(svc)


@pytest.mark.parametrize("dialect", ["sqlite", "postgres", "duckdb", "mysql", "tsql", "oracle", "snowflake", "bigquery"])
def test_measure_counts_keep_value_in_dialects(dialect):
    columns = [{"table_name": "users", "schema_name": None, "name": n, "data_type": "TEXT", "pii": n == "email"} for n in ("id", "email")]
    assert pii_outputs("MAX(users.email)", columns, dialect, (None, "users")) == ["users.email"]
    assert pii_outputs("COUNT(DISTINCT email)", columns, dialect, (None, "users")) == []


def store_measures(svc: OntologyService) -> None:
    svc.save_sql_attribute("Account", "Measure", "MAX(login)")
    svc.save_sql_attribute("Account", "Rows", "COUNT(login)")


def assert_measures_dropped(svc: OntologyService, settings) -> None:
    assert "value_over_whole_table" not in measured(svc) and measured(svc)["pii_withheld"] == ["users.login"]
    assert measured(svc, "Rows")["value_over_whole_table"] == 12
    assert CANARY not in store_dump(svc)
    assert CANARY.encode() not in all_bytes(settings)


def test_startup_drops_legacy_measure_values(settings, unnamed_db, monkeypatch, hold_wal, caplog):
    # A store as the previous version left it: the column tagged, the value stored, no mark of this pass.
    svc = modeled_people(settings, unnamed_db, pii_columns=("login", "desk"))
    with monkeypatch.context() as m:
        m.setattr(service_module, "pii_outputs", lambda *args: [])
        store_measures(svc)
    con = sqlite3.connect(settings.store_path)
    con.execute("DELETE FROM meta WHERE key = 'mask_measure'")
    con.commit()
    con.close()
    hold_wal()
    assert CANARY.encode() in store_bytes(settings)

    caplog.set_level(logging.INFO, logger=service_module.logger.name)
    svc = new_service(settings)
    assert_measures_dropped(svc, settings)
    message = "Dropped the stored PII values of 1 measures of people"
    assert caplog.messages.count(message) == 1
    caplog.clear()
    new_service(settings)
    assert message not in caplog.messages


@pytest.mark.parametrize("at", ["scan", "startup"])
def test_tagging_drops_stored_measure_values(settings, unnamed_db, hold_wal, at):
    svc = modeled_people(settings, unnamed_db)
    hold_wal()
    store_measures(svc)
    assert CANARY in measured(svc)["value_over_whole_table"]
    if at == "scan":
        svc.scan_datasource("people", profile=False, pii_columns=["login", "desk"])
    else:
        svc = new_service(settings, pii_columns=("login", "desk"))
    assert_measures_dropped(svc, settings)


# ------------------------------------------------------------------ errors of the relationship value probe


@pytest.fixture()
def probe_db(tmp_path: Path) -> Path:
    """orders.user_id is generated from raw, so reading it fails and SQLite quotes raw in the message."""
    path = tmp_path / "people.sqlite"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
    con.execute("INSERT INTO users VALUES (1)")
    con.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, raw TEXT)")
    con.executemany("INSERT INTO orders (id, raw) VALUES (?, ?)", [(1, "$.a"), (2, CANARY)])
    # Added after the rows: SQLite then computes it only when it is read.
    con.execute("ALTER TABLE orders ADD COLUMN user_id INTEGER AS (json_extract('{}', raw))")
    con.commit()
    con.close()
    return path


PROBE_PII = ("orders.raw", "orders.user_id")


def probing(settings, path: Path, **changes) -> OntologyService:
    """Profiling samples the first row only, so the bad value reaches the value probe alone."""
    return people(settings, path, profile_sample_rows=1, **changes)


def probe_reason(svc: OntologyService) -> str:
    [rel] = svc.store.relationships(svc.ds("people")["id"], ("proposed", "accepted", "rejected"))
    [reason] = [r for r in rel["evidence"]["reasons"] if r.startswith("value probe failed")]
    return reason


def assert_probe_errors_withheld(svc: OntologyService, settings, reason: str) -> None:
    assert probe_reason(svc) == reason
    [entry] = svc.store.all("SELECT detail FROM changelog WHERE entity_type = 'relationship'")
    assert reason in entry["detail"]["evidence"]
    assert CANARY.encode() not in all_bytes(settings)


@pytest.mark.parametrize("pii", ["orders.user_id", "users.id"])
def test_probe_error_of_pii_relationship_is_withheld(settings, probe_db, pii):
    svc = probing(settings, probe_db, pii_columns=("orders.raw", pii))
    assert probe_reason(svc) == "value probe failed: OperationalError: [pii]"
    assert CANARY.encode() not in all_bytes(settings)


def test_probe_error_keeps_kind_and_code():
    def run(sql):
        raise db_error("DataError", CANARY, pgcode="22P02")

    table = {"name": "users", "schema_name": None}
    candidate = Candidate(
        source={"name": "email", "table": table, "pii": 1}, target={"name": "id", "table": table, "pii": 0},
        name_score=0.9, role=None,
    )
    probe_containment(candidate, run=run, qualify=lambda t: t["name"], quote=lambda n: n)
    assert candidate.reasons == ["value probe failed: DataError (22P02): [pii]"]


def test_probe_error_without_pii_is_kept(settings, probe_db):
    svc = probing(settings, probe_db)
    assert CANARY in probe_reason(svc)


def store_probe_error(svc: OntologyService) -> None:
    """Keep the raw message in the relationship and, by reviewing it, in the changelog."""
    assert CANARY in probe_reason(svc)
    [rel] = svc.store.relationships(svc.ds("people")["id"], ("proposed",))
    svc.set_relationship("update", relationship_id=rel["id"], description="checked")


def test_startup_withholds_legacy_probe_errors(settings, probe_db, monkeypatch, hold_wal, caplog):
    # A store as the previous version left it: the columns tagged, the message as written, no mark of this pass.
    with monkeypatch.context() as m:
        m.setattr(inference, "_holds_pii", lambda candidate: False)
        m.setattr(catalog.Scanner, "_withhold_probe_errors", lambda *args: None)
        svc = probing(settings, probe_db, pii_columns=PROBE_PII)
        store_probe_error(svc)
    con = sqlite3.connect(settings.store_path)
    con.execute("DELETE FROM meta WHERE key = 'mask_probe'")
    con.commit()
    con.close()
    hold_wal()
    assert CANARY.encode() in store_bytes(settings)

    caplog.set_level(logging.INFO)
    svc = new_service(settings)
    assert_probe_errors_withheld(svc, settings, "value probe failed: [pii]")
    message = "Withheld 2 stored value probe errors"
    assert caplog.messages.count(message) == 1
    caplog.clear()
    new_service(settings)
    assert message not in caplog.messages


@pytest.mark.parametrize("at", ["scan", "startup"])
def test_tagging_withholds_stored_probe_errors(settings, probe_db, hold_wal, at):
    svc = probing(settings, probe_db)
    hold_wal()
    store_probe_error(svc)
    if at == "scan":
        svc.scan_datasource("people", pii_columns=list(PROBE_PII))
    else:
        svc = new_service(settings, profile_sample_rows=1, pii_columns=PROBE_PII)
    # The reviewed relationship is not probed again, so the scan only withholds what is stored.
    assert_probe_errors_withheld(svc, settings, "value probe failed: [pii]")


# ------------------------------------------------------------------ errors of profiling


PROFILING_FAILED = "Profiling orders failed: "


def scan_warnings(svc: OntologyService) -> list[str]:
    """The profiling warnings of every scan the changelog keeps."""
    rows = svc.store.all("SELECT detail FROM changelog WHERE entity_type = 'datasource' AND action = 'scan' ORDER BY seq")
    return [w for row in rows for w in row["detail"]["warnings"] if w.startswith(PROFILING_FAILED)]


@pytest.mark.parametrize("tags", [("orders.raw",), ("orders.id",)])
def test_profiling_error_of_pii_table_is_withheld(settings, probe_db, tags):
    svc = new_service(settings, pii_columns=tags)
    out = svc.add_datasource("people", f"sqlite:///{probe_db}")
    withheld = PROFILING_FAILED + "OperationalError: [pii]"
    assert withheld in out["scan"]["warnings"]
    assert scan_warnings(svc) == [withheld]
    assert CANARY.encode() not in all_bytes(settings)


def test_profiling_error_keeps_kind_and_code(settings, probe_db, monkeypatch):
    def fail(*args):
        raise db_error("DataError", CANARY, pgcode="22P02")

    monkeypatch.setattr(catalog.Scanner, "_probe_table", fail)
    svc = people(settings, probe_db, pii_columns=("orders.raw",))
    assert scan_warnings(svc) == [PROFILING_FAILED + "DataError (22P02): [pii]"]


def test_profiling_error_without_pii_is_kept(settings, probe_db):
    svc = people(settings, probe_db)
    [warning] = scan_warnings(svc)
    assert CANARY in warning


def test_startup_withholds_legacy_profiling_errors(settings, probe_db, monkeypatch, hold_wal, caplog):
    # A store as the previous version left it: the column tagged, the warning as written, no mark of this pass.
    with monkeypatch.context() as m:
        m.setattr(catalog, "_profiling_warning", lambda table, exc, pii: PROFILING_FAILED + str(exc.orig))
        m.setattr(catalog.Scanner, "_withhold_scan_errors", lambda *args: None)
        # It also kept the probe error of user_id, which is computed from raw but not tagged itself.
        m.setattr(inference, "_holds_pii", lambda candidate: False)
        people(settings, probe_db, pii_columns=("orders.raw",))
    con = sqlite3.connect(settings.store_path)
    con.execute("DELETE FROM meta WHERE key = 'mask_profiling'")
    con.commit()
    con.close()
    hold_wal()
    assert CANARY.encode() in store_bytes(settings)

    caplog.set_level(logging.INFO)
    svc = new_service(settings)
    assert scan_warnings(svc) == [PROFILING_FAILED + "[pii]"]
    assert probe_reason(svc) == "value probe failed: [pii]"
    assert CANARY.encode() not in all_bytes(settings)
    message = "Withheld the stored profiling errors of 1 scans"
    assert caplog.messages.count(message) == 1
    caplog.clear()
    new_service(settings)
    assert message not in caplog.messages


@pytest.mark.parametrize("at", ["scan", "startup"])
def test_tagging_withholds_stored_profiling_errors(settings, probe_db, hold_wal, at):
    svc = people(settings, probe_db)
    hold_wal()
    assert CANARY in scan_warnings(svc)[0]
    if at == "scan":
        svc.scan_datasource("people", profile=False, pii_columns=["orders.raw"])
    else:
        svc = new_service(settings, pii_columns=("orders.raw",))
    assert scan_warnings(svc)[0] == PROFILING_FAILED + "[pii]"
    assert CANARY not in json.dumps(scan_warnings(svc))


# ------------------------------------------------------------------ errors of views over tables with PII


PLAIN = "plain-path-52b1"
WITHHELD = "OperationalError: [pii]"
VIEWS_OVER_PII = ("order_users", "buyers", "order_refs")  # buyers reads order_users, the others read orders


@pytest.fixture()
def ref_view_db(view_db: Path) -> Path:
    """view_db with a view whose user_id joins users, and the same over a table without PII that fails alike."""
    con = sqlite3.connect(view_db)
    con.execute("CREATE TABLE tickets (id INTEGER PRIMARY KEY, path TEXT)")
    con.executemany("INSERT INTO tickets VALUES (?, ?)", [(1, "$.a"), (2, PLAIN)])
    con.execute("ALTER TABLE tickets ADD COLUMN user_id INTEGER AS (json_extract('{}', path))")
    con.execute("CREATE VIEW order_refs AS SELECT user_id FROM orders")
    con.execute("CREATE VIEW ticket_refs AS SELECT user_id FROM tickets")
    con.commit()
    con.close()
    return view_db


def profiling_errors(svc: OntologyService) -> dict[str, list[str]]:
    """What the changelog keeps of each failed profile, by table or view, one entry a scan."""
    rows = svc.store.all("SELECT detail FROM changelog WHERE entity_type = 'datasource' AND action = 'scan' ORDER BY seq")
    kept: dict[str, list[str]] = {}
    for row in rows:
        for warning in row["detail"]["warnings"]:
            head, failed, error = warning.partition(catalog.PROFILING_FAILED)
            if failed and head.startswith(catalog.PROFILING):
                kept.setdefault(head[len(catalog.PROFILING):], []).append(error)
    return kept


def _probe_errors(reasons_by_source: list[tuple[str, list[str]]]) -> dict[str, str]:
    start = inference.PROBE_FAILED
    return {source: r[len(start):] for source, reasons in reasons_by_source for r in reasons if r.startswith(start)}


def probe_errors(svc: OntologyService) -> dict[str, str]:
    """What each relationship keeps of its failed value probe, by source column."""
    rels = svc.store.relationships(svc.ds("people")["id"], ("proposed", "accepted", "rejected"))
    return _probe_errors([(f"{r['source_table']}.{r['source_column']}", r["evidence"]["reasons"]) for r in rels])


def reviewed_probe_errors(svc: OntologyService) -> dict[str, str]:
    """The same as the changelog keeps it for the reviewed relationships."""
    rows = svc.store.all("SELECT detail FROM changelog WHERE entity_type = 'relationship' ORDER BY seq")
    return _probe_errors([(row["detail"]["source"], row["detail"]["evidence"]) for row in rows])


def review_failed_probes(svc: OntologyService) -> None:
    """Reviewing a relationship copies its reasons into the changelog."""
    for rel in svc.store.relationships(svc.ds("people")["id"], ("proposed",)):
        if any(r.startswith(inference.PROBE_FAILED) for r in rel["evidence"]["reasons"]):
            svc.set_relationship("update", relationship_id=rel["id"], description="checked")


def test_profiling_error_of_view_over_pii_table_is_withheld(settings, ref_view_db):
    svc = new_service(settings, pii_columns=("orders.raw",))
    out = svc.add_datasource("people", f"sqlite:///{ref_view_db}")
    errors = profiling_errors(svc)
    for view in VIEWS_OVER_PII:
        assert f"Profiling {view} failed: {WITHHELD}" in out["scan"]["warnings"]
        assert errors[view] == [WITHHELD]
    assert CANARY not in json.dumps(out)
    assert CANARY.encode() not in all_bytes(settings)


def test_probe_error_of_view_over_pii_table_is_withheld(settings, ref_view_db):
    svc = probing(settings, ref_view_db, pii_columns=("orders.raw",))
    assert probe_errors(svc)["order_refs.user_id"] == WITHHELD
    assert CANARY.encode() not in all_bytes(settings)


def test_probe_error_of_view_keeps_kind_and_code():
    def run(sql):
        raise db_error("DataError", CANARY, pgcode="22P02")

    view = {"name": "order_refs", "schema_name": None, "pii": True}  # as the scanner marks a view over PII
    users = {"name": "users", "schema_name": None, "pii": False}
    candidate = Candidate(
        source={"name": "user_id", "table": view, "pii": 0}, target={"name": "id", "table": users, "pii": 0},
        name_score=0.9, role=None,
    )
    probe_containment(candidate, run=run, qualify=lambda t: t["name"], quote=lambda n: n)
    assert candidate.reasons == ["value probe failed: DataError (22P02): [pii]"]


@pytest.mark.parametrize("tags", [("orders.raw",), ()])
def test_view_error_without_pii_is_kept(settings, ref_view_db, tags):
    svc = people(settings, ref_view_db, pii_columns=tags)
    for name in ("tickets", "ticket_refs"):
        assert PLAIN in profiling_errors(svc)[name][0]
        assert PLAIN in probe_errors(svc)[f"{name}.user_id"]
    if not tags:
        # Nothing is tagged, so no value counts as PII: the views over orders keep their messages too.
        assert CANARY in profiling_errors(svc)["order_refs"][0]
        assert CANARY in probe_errors(svc)["order_refs.user_id"]


@pytest.mark.parametrize("definition", [None, "CREATE VIEW broken AS ((("])
def test_error_of_unknown_view_is_withheld(settings, ref_view_db, monkeypatch, definition):
    monkeypatch.setattr(sa.engine.reflection.Inspector, "get_view_definition", lambda *a, **k: definition)
    svc = people(settings, ref_view_db, pii_columns=("orders.raw",))
    # For all the server can tell the view hands out PII: its columns are not sampled, so its profile cannot fail,
    assert "ticket_refs" not in profiling_errors(svc)
    assert all(c["pii"] == 1 and c["sample_values"] is None for c in view_cols(svc, "ticket_refs"))
    # and the value check of its join keeps only the error's kind.
    assert probe_errors(svc)["ticket_refs.user_id"] == WITHHELD
    # A table is no view: what it reads is known, and tickets has no PII.
    assert PLAIN in profiling_errors(svc)["tickets"][0]
    assert PLAIN in probe_errors(svc)["tickets.user_id"]


def assert_view_errors_withheld(svc: OntologyService, settings) -> None:
    errors, probes, reviewed = profiling_errors(svc), probe_errors(svc), reviewed_probe_errors(svc)
    for view in VIEWS_OVER_PII:
        assert errors[view] == ["[pii]"]
    assert probes["order_refs.user_id"] == reviewed["order_refs.user_id"] == "[pii]"
    # The view over the table without PII keeps what the database said.
    assert PLAIN in errors["ticket_refs"][0]
    assert PLAIN in probes["ticket_refs.user_id"] and PLAIN in reviewed["ticket_refs.user_id"]
    assert CANARY.encode() not in all_bytes(settings)


def tables_with_tagged_columns(tables, pii):
    """What counted before views were followed."""
    return {t["id"] for t in tables if t["id"] in pii}


def test_startup_withholds_legacy_view_errors(settings, ref_view_db, monkeypatch, hold_wal, caplog):
    # A store as the previous version left it: the views' messages as written, no pass pending, no mark of this one.
    with monkeypatch.context() as m:
        m.setattr(catalog, "pii_tables", tables_with_tagged_columns)
        svc = people(settings, ref_view_db, pii_columns=("orders.raw",))
        review_failed_probes(svc)
    assert CANARY in profiling_errors(svc)["order_refs"][0]
    assert CANARY in probe_errors(svc)["order_refs.user_id"] and CANARY in reviewed_probe_errors(svc)["order_refs.user_id"]
    con = sqlite3.connect(settings.store_path)
    assert con.execute("SELECT value FROM meta WHERE key = 'mask_pending'").fetchone()[0] == 0
    con.execute("DELETE FROM meta WHERE key = 'mask_view_error'")
    con.commit()
    con.close()
    hold_wal()
    assert CANARY.encode() in store_bytes(settings)

    caplog.set_level(logging.INFO)
    svc = new_service(settings)
    assert_view_errors_withheld(svc, settings)
    # The table's own messages were withheld when they were written.
    assert profiling_errors(svc)["orders"] == [WITHHELD]
    assert probe_errors(svc)["orders.user_id"] == WITHHELD
    messages = ("Withheld the stored profiling errors of 1 scans", "Withheld 2 stored value probe errors")
    for message in messages:
        assert caplog.messages.count(message) == 1
    caplog.clear()
    new_service(settings)
    assert not set(messages) & set(caplog.messages)


@pytest.mark.parametrize("at", ["scan", "startup"])
def test_tagging_withholds_stored_view_errors(settings, ref_view_db, hold_wal, at):
    svc = people(settings, ref_view_db)
    hold_wal()
    review_failed_probes(svc)
    assert CANARY in profiling_errors(svc)["order_refs"][0]
    if at == "scan":
        svc.scan_datasource("people", profile=False, pii_columns=["orders.raw"])
    else:
        svc = new_service(settings, pii_columns=("orders.raw",))
    # The reviewed relationships are not probed again, so the scan only withholds what is stored.
    assert_view_errors_withheld(svc, settings)


# ------------------------------------------------------------------ view columns that hand out PII


LINEAGE_PII = ("users.login", "users.desk")
# The view columns whose values come from a tagged column, and that column.
INHERITED = {
    "contacts.handle": ["users.login"],
    "counted.last_desk": ["users.desk"],
    "declared.first": ["users.login"],
    "everything.desk": ["users.desk"],
    "everything.login": ["users.login"],
    "merged.either": ["users.login"],
    "nested.inner_handle": ["users.login"],
    "shouting.loud": ["users.login"],
    "staged.staged_desk": ["users.desk"],
}
# Their neighbours, which read no tagged column or only count one.
SAMPLED = (
    "contacts.id", "contacts.status", "counted.state", "counted.logins", "declared.second", "everything.status",
    "nested.inner_status", "shouting.width", "staged.staged_status", "state_labels.shown",
)
VIEWS_OVER_USERS = ("contacts", "counted", "declared", "everything", "merged", "nested", "shouting", "staged")


@pytest.fixture()
def lineage_db(unnamed_db: Path) -> Path:
    """unnamed_db (login and desk hold the canary) with views that hand its columns out under other names."""
    con = sqlite3.connect(unnamed_db)
    con.executescript(
        """
        CREATE TABLE states (code INTEGER PRIMARY KEY, label TEXT);
        INSERT INTO states VALUES (1, 'plain-state');
        CREATE VIEW contacts AS SELECT id, login AS handle, status FROM users;
        CREATE VIEW shouting AS SELECT upper(login) || '!' AS loud, length(status) AS width FROM users;
        CREATE VIEW nested AS SELECT handle AS inner_handle, status AS inner_status FROM contacts;
        CREATE VIEW staged AS
            WITH c AS (SELECT desk AS x, status AS y FROM users) SELECT x AS staged_desk, y AS staged_status FROM c;
        CREATE VIEW merged AS SELECT status AS either FROM users UNION ALL SELECT login FROM users;
        CREATE VIEW everything AS SELECT * FROM users;
        CREATE VIEW declared (first, second) AS SELECT login, status FROM users;
        CREATE VIEW counted AS
            SELECT status AS state, COUNT(login) AS logins, MAX(desk) AS last_desk FROM users GROUP BY status;
        CREATE VIEW state_labels AS SELECT label AS shown FROM states;
        """
    )
    con.commit()
    con.close()
    return unnamed_db


def view_col(svc: OntologyService, label: str, datasource: str = "people") -> dict:
    table, name = label.split(".")
    columns = svc.store.columns_for_datasource(svc.ds(datasource)["id"])
    return next(c for c in columns if c["table_name"] == table and c["name"] == name)


def view_cols(svc: OntologyService, view: str) -> list[dict]:
    return [c for c in svc.store.columns_for_datasource(svc.ds("people")["id"]) if c["table_name"] == view]


def assert_no_canary(svc: OntologyService, settings) -> None:
    """Not in the store's rows nor in its files, in any case: upper(login) hands the canary out in capitals."""
    assert CANARY not in store_dump(svc).casefold()
    assert CANARY.encode() not in store_bytes(settings).lower()


def assert_inherited(svc: OntologyService) -> None:
    for label, origin in INHERITED.items():
        c = view_col(svc, label)
        assert c["pii"] == 1 and c["pii_from"] == origin, (label, c["pii"], c["pii_from"])
        assert c["sample_values"] is None and c["min_value"] is None and c["is_unique"] is None, label
    for label in SAMPLED:
        c = view_col(svc, label)
        assert c["pii"] == 0 and c["pii_from"] is None and c["sample_values"], label


def test_view_column_inherits_pii_tag(settings, lineage_db, hold_wal):
    svc = new_service(settings)
    hold_wal()
    rec = Recorder(svc)
    out = svc.add_datasource("people", f"sqlite:///{lineage_db}", pii_columns=list(LINEAGE_PII))
    replies = [svc.describe_table(view) for view in (*VIEWS_OVER_USERS, "state_labels")]

    # The values never leave the database: not read, not stored, not returned.
    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert CANARY not in json.dumps(replies).casefold()
    assert_inherited(svc)
    assert out["scan"]["pii_inherited"] == INHERITED
    assert set(INHERITED) <= set(out["scan"]["pii_columns"])
    with pytest.raises(OntologyError, match="tagged PII"):
        svc.lookup_values("contacts.handle")

    # The model is told where the tag comes from, and the rest of the view still shows its values.
    contacts = {c["column"]: c for c in replies[0]["columns"]}
    assert "users.login" in contacts["handle"]["pii"] and "pii" not in contacts["status"]
    assert set(contacts["status"]["all_values"]) == {"open", "closed"}
    assert {v["value"] for v in svc.lookup_values("contacts.status")["top_values"]} == {"open", "closed"}
    assert view_col(svc, "state_labels.shown")["sample_values"] == ["plain-state"]


@pytest.mark.parametrize("unknown", ["definition", "lineage"])
def test_untraced_view_over_pii_is_not_sampled(settings, lineage_db, monkeypatch, unknown):
    if unknown == "definition":
        # Nothing is known of the views, not even what they read.
        monkeypatch.setattr(sa.engine.reflection.Inspector, "get_view_definition", lambda *a, **k: None)
    else:
        # What they read is known; which column feeds which is not.
        monkeypatch.setattr(catalog, "traced_lineage", lambda *a, **k: None)
    svc = new_service(settings)
    rec = Recorder(svc)
    svc.add_datasource("people", f"sqlite:///{lineage_db}", pii_columns=list(LINEAGE_PII))

    assert CANARY not in rec.text().casefold()
    assert CANARY not in store_dump(svc).casefold()
    for view in VIEWS_OVER_USERS:
        assert not any("LIMIT" in s and view in s for s in rec.statements), (view, rec.statements)
        for c in view_cols(svc, view):
            assert c["pii"] == 1 and c["pii_from"] and c["sample_values"] is None, (view, c["name"])
        assert CANARY not in json.dumps(svc.describe_table(view)).casefold()
    # The table itself is no view: its other columns are sampled.
    assert view_col(svc, "users.status")["sample_values"]
    shown = view_col(svc, "state_labels.shown")
    if unknown == "lineage":
        # A view that reads no table with PII is sampled as before.
        assert shown["pii"] == 0 and shown["sample_values"] == ["plain-state"]
        assert any("LIMIT" in s and "state_labels" in s for s in rec.statements)
    else:
        # It may read one, for all the server can tell.
        assert shown["pii"] == 1 and shown["sample_values"] is None

    # Without a tagged column there is nothing to withhold, where the server can tell what a view reads.
    svc.add_datasource("untagged", f"sqlite:///{lineage_db}")
    handle = view_col(svc, "contacts.handle", "untagged")
    if unknown == "lineage":
        assert handle["pii"] == 0 and CANARY in json.dumps(handle["sample_values"])
    else:
        # It may read a table no scan has seen, with columns the name rules would tag.
        assert handle["pii"] == 1 and handle["sample_values"] is None


def test_startup_clears_legacy_view_samples(settings, lineage_db, monkeypatch, hold_wal, caplog):
    # A store as the previous version left it: the table's columns tagged and cleared, the views' columns
    # sampled, no column lineage, nothing left to scrub.
    svc = new_service(settings)
    svc.add_datasource("people", f"sqlite:///{lineage_db}")
    con = sqlite3.connect(settings.store_path)
    con.execute(
        "UPDATE catalog_column SET pii = 1, sample_values = NULL, min_value = NULL, max_value = NULL, is_unique = NULL "
        "WHERE name IN ('login', 'desk') AND table_id = (SELECT id FROM catalog_table WHERE name = 'users')"
    )
    con.execute("UPDATE datasource SET pii_columns = ?", (json.dumps(LINEAGE_PII),))
    con.execute("ALTER TABLE catalog_table DROP COLUMN view_lineage")
    con.execute("ALTER TABLE catalog_column DROP COLUMN pii_from")
    con.execute("UPDATE meta SET value = 0 WHERE key = 'scrub_pending'")
    con.commit()
    con.execute("VACUUM")
    con.close()
    hold_wal()
    assert CANARY.encode() in store_bytes(settings)
    assert CANARY in json.dumps(view_col(svc, "contacts.handle")["sample_values"])

    caplog.set_level(logging.INFO)
    svc = new_service(settings)
    assert_scrubbed(settings)
    assert_no_canary(svc, settings)
    assert caplog.messages.count(SCRUBBED) == 1
    # Which column feeds which is unknown until the next scan, so every column of a view over users is withheld.
    for view in VIEWS_OVER_USERS:
        for c in view_cols(svc, view):
            assert c["pii"] == 1 and c["sample_values"] is None, (view, c["name"])
    assert view_col(svc, "state_labels.shown")["sample_values"] == ["plain-state"]
    assert view_col(svc, "users.status")["sample_values"]

    # Nothing is left to clear at the start after that one.
    caplog.clear()
    new_service(settings)
    assert SCRUBBED not in caplog.messages

    # The next scan reads the lineage: only the columns that hand out PII stay withheld.
    svc.scan_datasource("people")
    assert_inherited(svc)
    assert_no_canary(svc, settings)


def test_inherited_tag_follows_its_source(settings, lineage_db, hold_wal):
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{lineage_db}")
    assert CANARY in json.dumps(view_col(svc, "contacts.handle")["sample_values"])
    assert CANARY.encode() in store_bytes(settings)

    # Tagging the table's columns later tags the view columns they feed and clears what was stored.
    out = svc.scan_datasource("people", profile=False, pii_columns=list(LINEAGE_PII))
    assert out["pii_inherited"] == INHERITED
    assert_inherited(svc)
    assert_scrubbed(settings)
    assert_no_canary(svc, settings)

    # A '!' pattern on the view column itself is the off switch for what it inherits.
    out = svc.scan_datasource("people", pii_columns=["!nested.inner_handle"])
    assert out["pii_inherited"] == {label: origin for label, origin in INHERITED.items() if label != "nested.inner_handle"}
    inner = view_col(svc, "nested.inner_handle")
    assert inner["pii"] == 0 and inner["pii_from"] is None and CANARY in json.dumps(inner["sample_values"])
    handle = view_col(svc, "contacts.handle")
    assert handle["pii"] == 1 and handle["sample_values"] is None

    # Lifting the tag of login lifts the tags it handed down; desk keeps its own.
    out = svc.scan_datasource("people", pii_columns=["!users.login"])
    assert out["pii_inherited"] == {label: origin for label, origin in INHERITED.items() if origin == ["users.desk"]}
    for label, origin in INHERITED.items():
        c = view_col(svc, label)
        if origin == ["users.login"]:
            assert c["pii"] == 0 and c["pii_from"] is None and c["sample_values"], label
        else:
            assert c["pii"] == 1 and c["sample_values"] is None, label
    assert CANARY in json.dumps(view_col(svc, "contacts.handle")["sample_values"])


def catalog_columns(spec: dict[tuple[str, str], list[str]]) -> list[dict]:
    """Catalog-shaped columns of {(schema, table): [column, ...]}, with the names as their ids."""
    return [
        {"id": f"{table}.{name}", "table_id": table, "schema_name": schema, "table_name": table, "name": name, "data_type": "TEXT"}
        for (schema, table), names in spec.items() for name in names
    ]


@pytest.mark.parametrize(
    "dialect,schema,definition,names,expected",
    [
        # As each database hands a view's definition back.
        ("postgres", "public", " SELECT u.id,\n    (u.login)::text AS handle\n   FROM users u;", ["id", "handle"],
         {"id": [["public", "users", "id"]], "handle": [["public", "users", "login"]]}),
        ("mysql", "", "CREATE ALGORITHM=UNDEFINED DEFINER=`root`@`%` SQL SECURITY DEFINER VIEW `contacts` AS "
         "select `users`.`id` AS `id`,`users`.`login` AS `handle` from `users`", ["id", "handle"],
         {"id": [["", "users", "id"]], "handle": [["", "users", "login"]]}),
        ("tsql", "dbo", "CREATE VIEW dbo.contacts AS SELECT id, login AS handle FROM dbo.users", ["id", "handle"],
         {"id": [["dbo", "users", "id"]], "handle": [["dbo", "users", "login"]]}),
        ("duckdb", "main", "CREATE VIEW contacts AS SELECT id, login AS handle FROM users;", ["id", "handle"],
         {"id": [["main", "users", "id"]], "handle": [["main", "users", "login"]]}),
        # A value that comes out counts, through a subquery and an aggregate; a count or a test does not.
        ("postgres", "public", "SELECT (SELECT max(login) FROM users) AS latest, count(login) AS n, login = 'x' AS hit FROM users",
         ["latest", "n", "hit"], {"latest": [["public", "users", "login"]], "n": [], "hit": []}),
        # A whole row holds every column, so that one column is unknown.
        ("postgres", "public", "SELECT row_to_json(u.*) AS doc, u.id FROM users u", ["doc", "id"],
         {"doc": None, "id": [["public", "users", "id"]]}),
        # A table outside the catalog is read by the names the definition gives its columns.
        ("postgres", "public", "SELECT secret AS handle FROM elsewhere", ["handle"],
         {"handle": [["public", "elsewhere", "secret"]]}),
        ("sqlite", "", 'SELECT "login" AS handle, o.label FROM elsewhere e JOIN other AS o ON e.id = o.id',
         ["handle", "label"], None),
        ("sqlite", "", 'SELECT "login" AS handle FROM elsewhere', ["handle"], {"handle": [["", "elsewhere", "login"]]}),
        ("sqlite", "", "SELECT e.login AS handle, users.status FROM elsewhere e JOIN users ON e.id = users.id",
         ["handle", "status"], {"handle": [["", "elsewhere", "login"]], "status": [["", "users", "status"]]}),
        ("sqlite", "", "WITH c AS (SELECT login AS x FROM elsewhere) SELECT x AS handle FROM c", ["handle"],
         {"handle": [["", "elsewhere", "login"]]}),
        # Unknown as a whole: columns the definition does not tell (a star, a whole row, a bare name of
        # two tables or of a subquery), other columns than the view has, no SQL.
        ("postgres", "public", "SELECT * FROM elsewhere", ["handle"], None),
        ("postgres", "public", "SELECT e.*, e.id AS n FROM elsewhere e", ["id", "n"], None),
        ("postgres", "public", "SELECT row_to_json(elsewhere) AS doc FROM elsewhere", ["doc"], None),
        ("sqlite", "", "SELECT login FROM elsewhere, other", ["login"], None),
        ("sqlite", "", "SELECT (SELECT max(login) FROM elsewhere) AS h FROM users", ["h"], None),
        ("postgres", "public", "SELECT id, login FROM users", ["id"], None),
        ("postgres", "public", "CREATE VIEW broken AS (((", ["id"], None),
        ("postgres", "public", None, ["id"], None),
    ],
)
def test_view_lineage_by_dialect(dialect, schema, definition, names, expected):
    columns = catalog_columns({(schema, "users"): ["id", "login", "status"]})
    assert view_lineage(definition, columns, dialect, names) == expected


def test_view_lineage_keeps_oracle_names():
    columns = catalog_columns({("", "USERS"): ["ID", "LOGIN"]})
    found = view_lineage("SELECT id, login AS handle FROM users", columns, "oracle", ["ID", "HANDLE"])
    assert found == {"ID": [["", "USERS", "ID"]], "HANDLE": [["", "USERS", "LOGIN"]]}


def trace(dialect, schema, cataloged, relations, definition, names):
    """traced_lineage of a view in *schema* over the catalog *cataloged* and, outside it, *relations*:
    {(schema, name): (columns, a view's definition)}, or None for one that cannot be read."""
    columns = catalog_columns(cataloged)

    def outside(db, name, view_schema):
        hits = [
            (key, found) for key, found in relations.items()
            if key[1].casefold() == name.casefold() and (not db or key[0].casefold() == db.casefold())
        ]
        if len(hits) != 1 or hits[0][1] is None:
            return None
        (found_schema, found_name), (found_columns, inner) = hits[0]
        return {
            "schema": found_schema, "name": found_name, "kind": "view" if inner else "table",
            "columns": [{"name": c} for c in found_columns],
            "view_definition": inner, "view_sources": view_sources(inner, dialect) if inner else None,
        }

    view = {
        "schema": schema, "name": "v", "kind": "view", "columns": [{"name": n} for n in names],
        "view_definition": definition, "view_sources": view_sources(definition, dialect),
    }
    return traced_lineage(
        view, lambda name: [c for c in columns if c["table_name"].casefold() == name.casefold()], outside, dialect
    )


# What a table filter left out of the catalog: tables, and views over users, over them and over each other.
OUTSIDE = {
    ("", "accounts"): (["id", "secret", "plan"], None),
    ("", "states"): (["code", "label"], None),
    ("", "contacts"): (["id", "handle", "status"], "SELECT id, login AS handle, status FROM users"),
    ("", "holders"): (["nick", "plan"], "SELECT secret AS nick, plan FROM accounts"),
    ("", "wide"): (["id", "secret", "plan"], "SELECT * FROM accounts"),
    ("", "chain"): (["n2"], "SELECT nick AS n2 FROM holders"),
    ("", "broken"): (["x"], "CREATE VIEW broken AS ((("),
    ("", "opaque"): None,
    ("", "loop"): (["x"], "SELECT x FROM loop"),
}


@pytest.mark.parametrize(
    "definition,names,expected",
    [
        # Through a view to a table of the catalog, and through two views to a table outside it.
        ("SELECT handle AS h, status FROM contacts", ["h", "status"],
         {"h": [["", "contacts", "handle", [["", "users", "login"]]]],
          "status": [["", "contacts", "status", [["", "users", "status"]]]]}),
        ("SELECT HANDLE FROM Contacts", ["HANDLE"],
         {"HANDLE": [["", "contacts", "handle", [["", "users", "login"]]]]}),
        ("SELECT n2 FROM chain", ["n2"],
         {"n2": [["", "chain", "n2", [["", "holders", "nick", [["", "accounts", "secret"]]]]]]}),
        ("SELECT upper(nick) || plan AS both, 1 AS one, count(nick) AS n FROM holders", ["both", "one", "n"],
         {"both": [["", "holders", "nick", [["", "accounts", "secret"]]],
                   ["", "holders", "plan", [["", "accounts", "plan"]]]], "one": [], "n": []}),
        ("SELECT handle FROM contacts UNION ALL SELECT nick FROM holders", ["handle"],
         {"handle": [["", "contacts", "handle", [["", "users", "login"]]],
                     ["", "holders", "nick", [["", "accounts", "secret"]]]]}),
        # With the columns of what is outside the catalog: a star, also over a star, and a bare name of two tables.
        ("SELECT * FROM accounts", ["id", "secret", "plan"],
         {"id": [["", "accounts", "id"]], "secret": [["", "accounts", "secret"]], "plan": [["", "accounts", "plan"]]}),
        ("SELECT * FROM wide", ["id", "secret", "plan"],
         {c: [["", "wide", c, [["", "accounts", c]]]] for c in ("id", "secret", "plan")}),
        ("SELECT secret, label FROM accounts, states", ["secret", "label"],
         {"secret": [["", "accounts", "secret"]], "label": [["", "states", "label"]]}),
        # Unknown, column by column: a source that cannot be read, a view whose definition cannot, one
        # that never ends at a table, and a name that is not in the database.
        ("SELECT c.handle, u.status, o.x FROM contacts c JOIN users u ON u.id = c.id JOIN opaque o ON o.id = u.id",
         ["handle", "status", "x"],
         {"handle": [["", "contacts", "handle", [["", "users", "login"]]]], "status": [["", "users", "status"]], "x": None}),
        ("SELECT x FROM broken", ["x"], {"x": None}),
        ("SELECT x FROM loop", ["x"], {"x": None}),
        ("SELECT missing FROM nowhere", ["missing"], {"missing": None}),
        ("SELECT * FROM opaque", ["x"], None),
    ],
)
def test_traced_lineage_through_views_outside_the_catalog(definition, names, expected):
    cataloged = {("", "users"): ["id", "login", "status"]}
    assert trace("sqlite", "", cataloged, OUTSIDE, definition, names) == expected


@pytest.mark.parametrize(
    "definition,names,expected",
    [
        # A source is named with the schema it was found in, whatever the definition leaves out.
        ("SELECT secret FROM sales.accounts", ["secret"], {"secret": [["sales", "accounts", "secret"]]}),
        ("SELECT secret FROM accounts", ["secret"], {"secret": [["sales", "accounts", "secret"]]}),
        ("SELECT nick FROM sales.holders", ["nick"],
         {"nick": [["sales", "holders", "nick", [["sales", "accounts", "secret"]]]]}),
        # users of the catalog and sales.users outside it are not told apart: both are unknown.
        ("SELECT a.secret, u.login FROM sales.users a JOIN users u ON u.id = a.id", ["secret", "login"],
         {"secret": None, "login": None}),
    ],
)
def test_traced_lineage_names_the_schema_of_a_source(definition, names, expected):
    relations = {
        ("sales", "accounts"): (["id", "secret"], None),
        ("sales", "users"): (["id", "secret"], None),
        ("sales", "holders"): (["nick"], "SELECT secret AS nick FROM sales.accounts"),
    }
    cataloged = {("public", "users"): ["id", "login", "status"]}
    assert trace("postgres", "public", cataloged, relations, definition, names) == expected


def test_traced_lineage_keeps_oracle_names():
    relations = {("", "ACCOUNTS"): (["ID", "SECRET"], None), ("", "HOLDERS"): (["NICK"], "SELECT secret AS nick FROM accounts")}
    for definition in ("SELECT nick FROM holders", "SELECT * FROM holders"):
        found = trace("oracle", "", {("", "USERS"): ["ID", "LOGIN"]}, relations, definition, ["NICK"])
        assert found == {"NICK": [["", "HOLDERS", "NICK", [["", "ACCOUNTS", "SECRET"]]]]}, definition


def test_view_over_unscanned_table_inherits_pattern(settings, lineage_db, hold_wal):
    svc = new_service(settings)
    hold_wal()
    rec = Recorder(svc)
    out = svc.add_datasource(
        "people", f"sqlite:///{lineage_db}", tables=["contacts", "nested"], pii_columns=["users.login"]
    )
    replies = [svc.describe_table("contacts"), svc.describe_table("nested")]

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert CANARY not in json.dumps(replies).casefold()
    assert out["scan"]["pii_inherited"] == {"contacts.handle": ["users.login"], "nested.inner_handle": ["users.login"]}
    handle = view_col(svc, "contacts.handle")
    assert handle["pii"] == 1 and handle["sample_values"] is None
    with pytest.raises(OntologyError, match="tagged PII"):
        svc.lookup_values("contacts.handle")
    # Its neighbour, which reads no column the pattern names, is sampled.
    assert set(view_col(svc, "contacts.status")["sample_values"]) == {"open", "closed"}

    # The tag holds over a restart, from the stored lineage.
    svc = new_service(settings)
    assert view_col(svc, "contacts.handle")["pii_from"] == ["users.login"]


def test_view_over_unscanned_table_inherits_name_rule(settings, people_db, hold_wal):
    con = sqlite3.connect(people_db)
    con.execute("CREATE VIEW reach AS SELECT email AS contact, status FROM users")
    con.commit()
    con.close()
    svc = new_service(settings)
    hold_wal()
    rec = Recorder(svc)
    out = svc.add_datasource("people", f"sqlite:///{people_db}", tables=["reach"])

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert out["scan"]["pii_inherited"] == {"reach.contact": ["users.email"]}
    assert view_col(svc, "reach.status")["sample_values"]

    svc.scan_datasource("people", tables=["reach"], pii_columns=["!users.email"])
    contact = view_col(svc, "reach.contact")
    assert contact["pii"] == 0 and contact["pii_from"] is None and CANARY in json.dumps(contact["sample_values"])


@pytest.mark.parametrize("unknown", ["definition", "lineage"])
def test_untraced_view_over_unscanned_table_is_not_sampled(settings, lineage_db, monkeypatch, unknown):
    view = "contacts"
    if unknown == "definition":
        monkeypatch.setattr(sa.engine.reflection.Inspector, "get_view_definition", lambda *a, **k: None)
    else:
        monkeypatch.setattr(catalog, "traced_lineage", lambda *a, **k: None)
    svc = new_service(settings)
    rec = Recorder(svc)
    # No pattern at all: the name rules alone could tag what the view reads.
    svc.add_datasource("people", f"sqlite:///{lineage_db}", tables=[view])

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert not any("LIMIT" in s and view in s for s in rec.statements), rec.statements
    columns = view_cols(svc, view)
    assert columns
    for c in columns:
        assert c["pii"] == 1 and c["pii_from"] and c["sample_values"] is None, c["name"]
    assert CANARY not in json.dumps(svc.describe_table(view)).casefold()


def test_startup_clears_samples_of_views_over_unscanned_tables(settings, lineage_db, monkeypatch, hold_wal, caplog):
    # A store as the previous version left it: no lineage for a view over a table outside the catalog,
    # and its values sampled.
    with monkeypatch.context() as old:
        old.setattr(catalog, "traced_lineage", lambda *a, **k: None)
        old.setattr(catalog, "inherited_pii", lambda *a, **k: {})
        svc = new_service(settings)
        svc.add_datasource("people", f"sqlite:///{lineage_db}", tables=["contacts"], pii_columns=["users.login"])
    con = sqlite3.connect(settings.store_path)
    con.execute("UPDATE meta SET value = 0 WHERE key = 'scrub_pending'")
    con.commit()
    con.execute("VACUUM")
    con.close()
    hold_wal()
    assert CANARY.encode() in store_bytes(settings)

    caplog.set_level(logging.INFO)
    svc = new_service(settings)
    assert_scrubbed(settings)
    assert_no_canary(svc, settings)
    assert caplog.messages.count(SCRUBBED) == 1
    for c in view_cols(svc, "contacts"):
        assert c["pii"] == 1 and c["sample_values"] is None, c["name"]

    # The next scan reads the lineage: only the column that hands out login stays withheld.
    svc.scan_datasource("people", tables=["contacts"])
    assert view_col(svc, "contacts.handle")["pii_from"] == ["users.login"]
    assert view_col(svc, "contacts.status")["sample_values"]
    assert_no_canary(svc, settings)


@pytest.mark.parametrize("view,handle,status", [("nested", "inner_handle", "inner_status"), ("deep", "h", "s")])
def test_view_through_unscanned_view_inherits_pattern(settings, lineage_db, hold_wal, view, handle, status):
    # deep reads nested, nested reads contacts and contacts reads users: only *view* is scanned.
    con = sqlite3.connect(lineage_db)
    con.execute("CREATE VIEW deep AS SELECT inner_handle AS h, inner_status AS s FROM nested")
    con.commit()
    con.close()
    svc = new_service(settings)
    hold_wal()
    rec = Recorder(svc)
    out = svc.add_datasource("people", f"sqlite:///{lineage_db}", tables=[view], pii_columns=["users.login"])
    reply = svc.describe_table(view)

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert CANARY not in json.dumps(reply).casefold()
    assert out["scan"]["pii_inherited"] == {f"{view}.{handle}": ["users.login"]}
    tagged = view_col(svc, f"{view}.{handle}")
    assert tagged["pii"] == 1 and tagged["sample_values"] is None
    with pytest.raises(OntologyError, match="tagged PII"):
        svc.lookup_values(f"{view}.{handle}")
    # Its neighbour comes from users.status, which the pattern does not name: it is sampled.
    assert set(view_col(svc, f"{view}.{status}")["sample_values"]) == {"open", "closed"}
    # The views in between were read for their definitions alone: no row of theirs, and no catalog entry.
    assert rec.statements and all(view in s for s in rec.statements), rec.statements
    assert {t["name"] for t in svc.store.tables(svc.ds("people")["id"])} == {view}

    # The tag holds over a restart, from the stored lineage.
    svc = new_service(settings)
    assert view_col(svc, f"{view}.{handle}")["pii_from"] == ["users.login"]


@pytest.mark.parametrize("schemas,source", [(["main"], "contacts"), (None, "main.contacts")])
def test_view_through_unscanned_view_of_a_named_schema(settings, lineage_db, hold_wal, schemas, source):
    # The scan lists the schema by name, or the definition names it: contacts and users are found there.
    con = sqlite3.connect(lineage_db)
    con.execute(f"CREATE VIEW qualified AS SELECT handle AS h, status AS s FROM {source}")
    con.commit()
    con.close()
    svc = new_service(settings)
    hold_wal()
    rec = Recorder(svc)
    out = svc.add_datasource(
        "people", f"sqlite:///{lineage_db}", schemas=schemas, tables=["qualified"], pii_columns=["users.login"]
    )

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert out["scan"]["pii_inherited"] == {f"{'main.' if schemas else ''}qualified.h": ["main.users.login"]}
    assert view_col(svc, "qualified.h")["sample_values"] is None
    assert set(view_col(svc, "qualified.s")["sample_values"]) == {"open", "closed"}


def test_unqualified_source_is_found_in_the_login_schema(settings, lineage_db, monkeypatch):
    # As on Postgres, where a view of another schema names a view of the login schema without its
    # schema. SQLite has one schema, so "aux" is made up here: it lists solo and nothing else.
    con = sqlite3.connect(lineage_db)
    con.execute("CREATE VIEW solo AS SELECT handle AS h, status AS s FROM contacts")
    con.commit()
    con.close()
    inspector = sa.engine.reflection.Inspector
    for name in (
        "get_table_names", "get_view_names", "get_columns", "get_pk_constraint", "get_foreign_keys",
        "get_table_comment", "get_view_definition",
    ):
        def made_up(self, *args, schema=None, _read=getattr(inspector, name), _name=name, **kwargs):
            if schema != "aux":
                found = _read(self, *args, schema=schema, **kwargs)
                return [n for n in found if n != "solo"] if _name == "get_view_names" else found
            if _name.endswith("_names"):
                return ["solo"] if _name == "get_view_names" else []
            return _read(self, *args, **kwargs)

        monkeypatch.setattr(inspector, name, made_up)
    svc = new_service(settings)
    rec = Recorder(svc)
    out = svc.add_datasource("people", f"sqlite:///{lineage_db}", schemas=["aux"], pii_columns=["users.login"])

    assert CANARY not in rec.text().casefold()
    # contacts and users were looked up in main, the login schema, and solo.s is not withheld with solo.h.
    assert out["scan"]["pii_inherited"] == {"aux.solo.h": ["main.users.login"]}
    assert view_col(svc, "solo.s")["pii"] == 0


@pytest.mark.parametrize("unknown", ["definition", "error", "columns", "unlisted", "ambiguous"])
def test_unreadable_unscanned_view_is_not_sampled(settings, lineage_db, monkeypatch, unknown):
    # nested itself is read. contacts, the view it reads outside the catalog, is not: its definition or
    # its columns cannot be read, or the database lists no such view, or two whose names differ in case.
    inspector = sa.engine.reflection.Inspector
    name = {"columns": "get_columns", "unlisted": "get_view_names", "ambiguous": "get_view_names"}.get(unknown, "get_view_definition")
    read = getattr(inspector, name)

    def unreadable(self, *args, **kwargs):
        if unknown == "unlisted":
            return [view for view in read(self, *args, **kwargs) if view != "contacts"]
        if unknown == "ambiguous":
            return [*read(self, *args, **kwargs), "Contacts"]
        if args[0] != "contacts":
            return read(self, *args, **kwargs)
        if unknown == "definition":
            return None
        raise RuntimeError("cannot be read")

    monkeypatch.setattr(inspector, name, unreadable)
    svc = new_service(settings)
    rec = Recorder(svc)
    svc.add_datasource("people", f"sqlite:///{lineage_db}", tables=["nested"], pii_columns=["users.login"])

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert not any("LIMIT" in s and "nested" in s for s in rec.statements), rec.statements
    columns = view_cols(svc, "nested")
    assert {c["name"] for c in columns} == {"inner_handle", "inner_status"}
    for c in columns:
        assert c["pii"] == 1 and c["pii_from"] == ["contacts.*"] and c["sample_values"] is None, c["name"]
    assert CANARY not in json.dumps(svc.describe_table("nested")).casefold()


def test_star_view_over_unscanned_table_is_traced(settings, lineage_db, hold_wal):
    # What AOM-90 withheld as a whole: a star, and a bare column name over two tables. starred reads
    # its star through a view that is not scanned either.
    con = sqlite3.connect(lineage_db)
    con.execute("CREATE VIEW joined AS SELECT login AS handle, label FROM users, states")
    con.execute("CREATE VIEW starred AS SELECT * FROM contacts")
    con.commit()
    con.close()
    svc = new_service(settings)
    hold_wal()
    rec = Recorder(svc)
    views = ["everything", "joined", "starred"]
    out = svc.add_datasource("people", f"sqlite:///{lineage_db}", tables=views, pii_columns=list(LINEAGE_PII))
    replies = [svc.describe_table(view) for view in views]

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert CANARY not in json.dumps(replies).casefold()
    assert out["scan"]["pii_inherited"] == {
        "everything.desk": ["users.desk"], "everything.login": ["users.login"],
        "joined.handle": ["users.login"], "starred.handle": ["users.login"],
    }
    for label in out["scan"]["pii_inherited"]:
        assert view_col(svc, label)["sample_values"] is None, label
    # The columns beside them are sampled again.
    assert set(view_col(svc, "everything.status")["sample_values"]) == {"open", "closed"}
    assert view_col(svc, "everything.id")["sample_values"]
    assert view_col(svc, "joined.label")["sample_values"] == ["plain-state"]
    assert set(view_col(svc, "starred.status")["sample_values"]) == {"open", "closed"}
    assert {t["name"] for t in svc.store.tables(svc.ds("people")["id"])} == set(views)


def test_startup_clears_samples_of_views_through_unscanned_views(settings, lineage_db, monkeypatch, hold_wal, caplog):
    # A store as the previous version left it: nested traced as far as contacts.handle, a column of a
    # view outside the catalog that no pattern names, and its values sampled.
    def lineage_by_name(view, columns_of, outside, dialect):
        columns = [c for _, name in view["view_sources"] for c in columns_of(name)]
        return view_lineage(view["view_definition"], columns, dialect, [c["name"] for c in view["columns"]])

    with monkeypatch.context() as old:
        old.setattr(catalog, "traced_lineage", lineage_by_name)
        svc = new_service(settings)
        svc.add_datasource("people", f"sqlite:///{lineage_db}", tables=["nested"], pii_columns=["users.login"])
    assert view_col(svc, "nested.inner_handle")["pii"] == 0
    con = sqlite3.connect(settings.store_path)
    con.execute("DELETE FROM meta WHERE key = 'lineage_outside'")
    con.execute("UPDATE meta SET value = 0 WHERE key = 'scrub_pending'")
    con.commit()
    con.execute("VACUUM")
    con.close()
    hold_wal()
    assert CANARY.encode() in store_bytes(settings)

    caplog.set_level(logging.INFO)
    svc = new_service(settings)
    assert_scrubbed(settings)
    assert_no_canary(svc, settings)
    assert caplog.messages.count(SCRUBBED) == 1
    for c in view_cols(svc, "nested"):
        assert c["pii"] == 1 and c["pii_from"] == ["contacts.*"] and c["sample_values"] is None, c["name"]

    # The next scan reads contacts as well: only the column that hands out login stays withheld.
    svc.scan_datasource("people", tables=["nested"])
    assert view_col(svc, "nested.inner_handle")["pii_from"] == ["users.login"]
    assert set(view_col(svc, "nested.inner_status")["sample_values"]) == {"open", "closed"}
    assert_no_canary(svc, settings)

    # That lineage names users, a table outside the catalog, and is kept at the next start.
    svc = new_service(settings)
    assert set(view_col(svc, "nested.inner_status")["sample_values"]) == {"open", "closed"}


@pytest.mark.parametrize(
    "stored", ["not json", '{"handle": "users"}', '{"handle": ["users"]}', '{"handle": [5]}', "[1]", '{"handle": null}']
)
def test_startup_reads_odd_lineage_as_unknown(settings, lineage_db, stored):
    # The store of an earlier version, with lineage no scan wrote: it opens, and that view is unknown.
    svc = new_service(settings)
    svc.add_datasource("people", f"sqlite:///{lineage_db}", pii_columns=list(LINEAGE_PII))
    con = sqlite3.connect(settings.store_path)
    con.execute("UPDATE catalog_table SET view_lineage = ? WHERE name = 'contacts'", (stored,))
    con.execute("DELETE FROM meta WHERE key = 'lineage_outside'")
    con.commit()
    con.close()

    svc = new_service(settings)
    for c in view_cols(svc, "contacts"):
        assert c["pii"] == 1 and c["pii_from"] == ["users.*"] and c["sample_values"] is None, c["name"]
    # Lineage that names only the catalog is left as the scan wrote it.
    assert view_col(svc, "shouting.loud")["pii_from"] == ["users.login"]
    assert view_col(svc, "shouting.width")["sample_values"]
    assert view_col(svc, "state_labels.shown")["sample_values"] == ["plain-state"]


CONTACTS_OVER_STATUS = "CREATE VIEW contacts AS SELECT id, status AS handle, status FROM users"
CONTACTS_OVER_LOGIN = "CREATE VIEW contacts AS SELECT id, login AS handle, status FROM users"


def redefine(path: Path, *statements: str) -> None:
    con = sqlite3.connect(path)
    for statement in statements:
        con.execute(statement)
    con.commit()
    con.close()


@pytest.fixture()
def harmless_db(lineage_db: Path) -> Path:
    """lineage_db before contacts handed login out: its handle is the status, and so is nested's."""
    redefine(lineage_db, "DROP VIEW contacts", CONTACTS_OVER_STATUS)
    return lineage_db


def test_changed_unscanned_catalog_view_is_traced_again(settings, harmless_db, hold_wal):
    # The whole database is scanned while contacts.handle is the status. contacts then hands login
    # out under that name, and only nested, which reads it, is scanned again.
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{harmless_db}", pii_columns=list(LINEAGE_PII))
    inner = view_col(svc, "nested.inner_handle")
    assert inner["pii"] == 0 and set(inner["sample_values"]) == {"open", "closed"}

    redefine(harmless_db, "DROP VIEW contacts", CONTACTS_OVER_LOGIN)
    rec = Recorder(svc)
    out = svc.scan_datasource("people", tables=["nested"])
    reply = svc.describe_table("nested")

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert CANARY not in json.dumps(reply).casefold()
    assert out["pii_inherited"]["nested.inner_handle"] == ["users.login"]
    inner = view_col(svc, "nested.inner_handle")
    assert inner["pii"] == 1 and inner["pii_from"] == ["users.login"] and inner["sample_values"] is None
    with pytest.raises(OntologyError, match="tagged PII"):
        svc.lookup_values("nested.inner_handle")
    # Its neighbour still comes from users.status: it is sampled again.
    assert set(view_col(svc, "nested.inner_status")["sample_values"]) == {"open", "closed"}
    assert any("LIMIT" in s and "nested" in s for s in rec.statements), rec.statements

    # The tag holds over a restart, from the lineage stored for both views.
    svc = new_service(settings)
    assert view_col(svc, "nested.inner_handle")["pii_from"] == ["users.login"]


def test_changed_unscanned_catalog_view_is_traced_again_under_a_star(settings, harmless_db, hold_wal):
    # contacts changes the order of its columns as well: starred, a star over it, follows the columns
    # the database has now, not the ones the catalog kept.
    redefine(harmless_db, "CREATE VIEW starred AS SELECT * FROM contacts")
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{harmless_db}", pii_columns=list(LINEAGE_PII))
    assert set(view_col(svc, "starred.handle")["sample_values"]) == {"open", "closed"}

    redefine(
        harmless_db, "DROP VIEW contacts", "CREATE VIEW contacts AS SELECT id, status, login AS handle FROM users"
    )
    rec = Recorder(svc)
    out = svc.scan_datasource("people", tables=["starred"])

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert out["pii_inherited"]["starred.handle"] == ["users.login"]
    assert view_col(svc, "starred.handle")["sample_values"] is None
    status = view_col(svc, "starred.status")
    assert status["pii"] == 0 and set(status["sample_values"]) == {"open", "closed"}


def test_changed_unscanned_catalog_view_is_tagged(settings, harmless_db, hold_wal):
    # contacts itself stays outside the filter. What the catalog says of it follows its new definition.
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{harmless_db}", pii_columns=list(LINEAGE_PII))
    handle = view_col(svc, "contacts.handle")
    assert handle["pii"] == 0 and set(handle["sample_values"]) == {"open", "closed"}
    assert {v["value"] for v in svc.lookup_values("contacts.handle")["top_values"]} == {"open", "closed"}

    redefine(harmless_db, "DROP VIEW contacts", CONTACTS_OVER_LOGIN)
    rec = Recorder(svc)
    out = svc.scan_datasource("people", tables=["nested"])

    assert out["pii_inherited"]["contacts.handle"] == ["users.login"]
    handle = view_col(svc, "contacts.handle")
    assert handle["pii"] == 1 and handle["pii_from"] == ["users.login"] and handle["sample_values"] is None
    with pytest.raises(OntologyError, match="tagged PII"):
        svc.lookup_values("contacts.handle")
    assert CANARY not in rec.text().casefold()
    assert CANARY not in json.dumps(svc.describe_table("contacts")).casefold()
    assert_no_canary(svc, settings)
    # Its other columns keep what the first scan sampled: contacts was read for its definition, not profiled.
    assert set(view_col(svc, "contacts.status")["sample_values"]) == {"open", "closed"}
    assert not any("LIMIT" in s and "contacts" in s for s in rec.statements), rec.statements

    # The tag is not the column's own: it goes when contacts stops handing login out.
    redefine(harmless_db, "DROP VIEW contacts", CONTACTS_OVER_STATUS)
    svc.scan_datasource("people", tables=["nested"])
    handle = view_col(svc, "contacts.handle")
    assert handle["pii"] == 0 and handle["pii_from"] is None
    assert {v["value"] for v in svc.lookup_values("contacts.handle")["top_values"]} == {"open", "closed"}
    assert set(view_col(svc, "nested.inner_handle")["sample_values"]) == {"open", "closed"}


@pytest.mark.parametrize("unknown", ["definition", "error", "columns", "unlisted", "ambiguous"])
def test_unreadable_unscanned_catalog_view_is_not_sampled(settings, harmless_db, monkeypatch, unknown):
    # As above, but when nested is scanned again contacts cannot be read: its definition or its columns
    # fail, or the database lists no such view, or two whose names differ in case.
    svc = new_service(settings)
    svc.add_datasource("people", f"sqlite:///{harmless_db}", pii_columns=list(LINEAGE_PII))
    assert set(view_col(svc, "nested.inner_handle")["sample_values"]) == {"open", "closed"}

    redefine(harmless_db, "DROP VIEW contacts", CONTACTS_OVER_LOGIN)
    inspector = sa.engine.reflection.Inspector
    name = {"columns": "get_columns", "unlisted": "get_view_names", "ambiguous": "get_view_names"}.get(unknown, "get_view_definition")
    read = getattr(inspector, name)

    def unreadable(self, *args, **kwargs):
        if unknown == "unlisted":
            return [view for view in read(self, *args, **kwargs) if view != "contacts"]
        if unknown == "ambiguous":
            return [*read(self, *args, **kwargs), "Contacts"]
        if args[0] != "contacts":
            return read(self, *args, **kwargs)
        if unknown == "definition":
            return None
        raise RuntimeError("cannot be read")

    monkeypatch.setattr(inspector, name, unreadable)
    rec = Recorder(svc)
    svc.scan_datasource("people", tables=["nested"])

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert not any("LIMIT" in s and "nested" in s for s in rec.statements), rec.statements
    columns = view_cols(svc, "nested")
    assert {c["name"] for c in columns} == {"inner_handle", "inner_status"}
    # What contacts reads is unknown now, and so is what comes through it.
    for c in [*columns, *view_cols(svc, "contacts")]:
        assert c["pii"] == 1 and c["pii_from"] == ["unknown sources"] and c["sample_values"] is None, c["name"]
    assert CANARY not in json.dumps(svc.describe_table("nested")).casefold()
    # A view that does not read contacts keeps what the first scan sampled.
    assert view_col(svc, "shouting.width")["sample_values"]

    # Once contacts can be read again, only the column that hands out login stays withheld.
    monkeypatch.undo()
    svc.scan_datasource("people", tables=["nested"])
    assert view_col(svc, "nested.inner_handle")["pii_from"] == ["users.login"]
    assert set(view_col(svc, "nested.inner_status")["sample_values"]) == {"open", "closed"}
    assert view_col(svc, "contacts.status")["pii"] == 0
    assert_no_canary(svc, settings)


@pytest.mark.parametrize("first", [None, ["contacts", "deep"]])
def test_changed_catalog_view_behind_unscanned_views(settings, harmless_db, hold_wal, first):
    # deep reads nested and nested reads contacts, which changes: only deep is scanned again. nested
    # is in the catalog like contacts, or a filter kept it out from the start.
    redefine(harmless_db, "CREATE VIEW deep AS SELECT inner_handle AS h, inner_status AS s FROM nested")
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{harmless_db}", tables=first, pii_columns=list(LINEAGE_PII))
    assert set(view_col(svc, "deep.h")["sample_values"]) == {"open", "closed"}

    redefine(harmless_db, "DROP VIEW contacts", CONTACTS_OVER_LOGIN)
    rec = Recorder(svc)
    out = svc.scan_datasource("people", tables=["deep"])

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert CANARY not in json.dumps(svc.describe_table("deep")).casefold()
    assert out["pii_inherited"]["deep.h"] == ["users.login"]
    h = view_col(svc, "deep.h")
    assert h["pii"] == 1 and h["pii_from"] == ["users.login"] and h["sample_values"] is None
    assert set(view_col(svc, "deep.s")["sample_values"]) == {"open", "closed"}
    # Every catalog view on the way hands login out too, and none of them was read for its rows.
    on_the_way = ["contacts.handle"] if first else ["contacts.handle", "nested.inner_handle"]
    for label in on_the_way:
        c = view_col(svc, label)
        assert c["pii_from"] == ["users.login"] and c["sample_values"] is None, label
    assert rec.statements and all("deep" in s for s in rec.statements), rec.statements


def test_unchanged_unscanned_catalog_view_keeps_samples(settings, lineage_db, hold_wal):
    # Nothing changed in the database: scanning nested again leaves every tag and sample as they were.
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{lineage_db}", pii_columns=list(LINEAGE_PII))
    assert_inherited(svc)
    ds_id = svc.ds("people")["id"]
    traced = {t["name"]: (t["view_sources"], t["view_lineage"]) for t in svc.store.tables(ds_id)}
    sampled = {label: view_col(svc, label)["sample_values"] for label in SAMPLED}

    rec = Recorder(svc)
    out = svc.scan_datasource("people", tables=["nested"])

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert out["pii_inherited"] == INHERITED
    assert_inherited(svc)
    assert {t["name"]: (t["view_sources"], t["view_lineage"]) for t in svc.store.tables(ds_id)} == traced
    assert {label: view_col(svc, label)["sample_values"] for label in SAMPLED} == sampled
    # nested was profiled again. contacts was read for its definition alone: no statement is about
    # anything but nested.
    assert any("LIMIT" in s and "nested" in s for s in rec.statements), rec.statements
    assert all("nested" in s for s in rec.statements), rec.statements


# users with login and status in each other's place: a star over it hands them out in that order.
REORDER_USERS = (
    "CREATE TEMP TABLE kept AS SELECT * FROM users",
    "DROP TABLE users",
    "CREATE TABLE users (id INTEGER PRIMARY KEY, status TEXT, desk TEXT, login TEXT)",
    "INSERT INTO users SELECT id, status, desk, login FROM kept",
    "DROP TABLE kept",
)


def test_reordered_unscanned_catalog_table_is_traced_again(settings, lineage_db, hold_wal, caplog):
    # The whole database is scanned, then users changes the order of its columns. Only everything, a
    # star over it, is scanned again: the star follows the columns the database has now.
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{lineage_db}", pii_columns=list(LINEAGE_PII))
    assert_inherited(svc)

    redefine(lineage_db, *REORDER_USERS)
    caplog.set_level(logging.INFO)
    rec = Recorder(svc)
    out = svc.scan_datasource("people", tables=["everything"])
    reply = svc.describe_table("everything")

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert CANARY not in json.dumps(reply).casefold()
    assert [c["name"] for c in view_cols(svc, "everything")] == ["id", "status", "desk", "login"]
    assert out["pii_inherited"] == INHERITED
    login = view_col(svc, "everything.login")
    assert login["pii"] == 1 and login["pii_from"] == ["users.login"] and login["sample_values"] is None
    with pytest.raises(OntologyError, match="tagged PII"):
        svc.lookup_values("everything.login")
    status = view_col(svc, "everything.status")
    assert status["pii"] == 0 and status["pii_from"] is None and set(status["sample_values"]) == {"open", "closed"}
    assert view_col(svc, "everything.id")["sample_values"]
    # users was read for its column names alone: no statement is about anything but everything, and
    # the catalog keeps users as the first scan read it.
    assert rec.statements and all("everything" in s for s in rec.statements), rec.statements
    assert [c["name"] for c in view_cols(svc, "users")] == ["id", "login", "desk", "status"]
    assert "Read again the columns of 1 catalog tables of people that the scan did not read and its views read; 0 could not be read" in caplog.messages

    # The tags hold over a restart, from the lineage stored for the view.
    svc = new_service(settings)
    assert view_col(svc, "everything.login")["pii_from"] == ["users.login"]
    assert view_col(svc, "everything.status")["pii"] == 0


@pytest.mark.parametrize("first", [None, ["users", "relabelled"]])
def test_reordered_catalog_table_behind_unscanned_views(settings, lineage_db, hold_wal, first):
    # relabelled reads everything, the star over users, by its column names. users changes the order
    # of its columns and only relabelled is scanned again. everything is in the catalog like users,
    # or a filter kept it out from the start.
    redefine(lineage_db, "CREATE VIEW relabelled AS SELECT login AS l, status AS s FROM everything")
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{lineage_db}", tables=first, pii_columns=list(LINEAGE_PII))
    assert view_col(svc, "relabelled.l")["pii_from"] == ["users.login"]
    assert set(view_col(svc, "relabelled.s")["sample_values"]) == {"open", "closed"}

    redefine(lineage_db, *REORDER_USERS)
    rec = Recorder(svc)
    out = svc.scan_datasource("people", tables=["relabelled"])

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert CANARY not in json.dumps(svc.describe_table("relabelled")).casefold()
    assert out["pii_inherited"]["relabelled.l"] == ["users.login"]
    handle = view_col(svc, "relabelled.l")
    assert handle["pii"] == 1 and handle["pii_from"] == ["users.login"] and handle["sample_values"] is None
    state = view_col(svc, "relabelled.s")
    assert state["pii"] == 0 and set(state["sample_values"]) == {"open", "closed"}
    if first is None:
        # everything, the catalog view on the way, follows the new order too, and was not read for its rows.
        assert out["pii_inherited"]["everything.login"] == ["users.login"]
        assert view_col(svc, "everything.login")["sample_values"] is None
        status = view_col(svc, "everything.status")
        assert status["pii"] == 0 and set(status["sample_values"]) == {"open", "closed"}
    assert rec.statements and all("relabelled" in s for s in rec.statements), rec.statements


@pytest.mark.parametrize("unknown", ["error", "unlisted", "ambiguous"])
def test_unreadable_unscanned_catalog_table_is_not_sampled(settings, lineage_db, monkeypatch, unknown):
    # As above, but when the views are scanned again users and states cannot be read: their columns
    # fail, or the database lists no such table, or two whose names differ in case. states has no
    # tagged column, and plain, which paired reads beside users, can still be read.
    redefine(
        lineage_db,
        "CREATE TABLE plain (code INTEGER PRIMARY KEY, note TEXT)",
        "INSERT INTO plain VALUES (1, 'plain-note')",
        "CREATE VIEW paired AS SELECT u.status AS state, p.note AS shown FROM users u, plain p",
    )
    svc = new_service(settings)
    svc.add_datasource("people", f"sqlite:///{lineage_db}", pii_columns=list(LINEAGE_PII))
    assert_inherited(svc)
    assert set(view_col(svc, "paired.state")["sample_values"]) == {"open", "closed"}

    redefine(lineage_db, *REORDER_USERS)
    inspector = sa.engine.reflection.Inspector
    name = "get_columns" if unknown == "error" else "get_table_names"
    read = getattr(inspector, name)

    def unreadable(self, *args, **kwargs):
        if unknown == "unlisted":
            return [table for table in read(self, *args, **kwargs) if table not in ("users", "states")]
        if unknown == "ambiguous":
            return [*read(self, *args, **kwargs), "Users", "States"]
        if args[0] not in ("users", "states"):
            return read(self, *args, **kwargs)
        raise RuntimeError("cannot be read")

    monkeypatch.setattr(inspector, name, unreadable)
    rec = Recorder(svc)
    views = ["everything", "paired", "state_labels"]
    svc.scan_datasource("people", tables=views)

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert not any("LIMIT" in s and "everything" in s for s in rec.statements), rec.statements
    columns = view_cols(svc, "everything")
    assert {c["name"] for c in columns} == {"id", "login", "desk", "status"}
    # What users and states hold is unknown now, and so is what a view reads from them.
    for c in [*columns, view_col(svc, "paired.state"), view_col(svc, "state_labels.shown")]:
        assert c["pii"] == 1 and c["pii_from"] == ["unknown sources"] and c["sample_values"] is None, c["name"]
    assert CANARY not in json.dumps([svc.describe_table(view) for view in views]).casefold()
    # The column beside them comes from a table that was read again: it is sampled.
    shown = view_col(svc, "paired.shown")
    assert shown["pii"] == 0 and shown["sample_values"] == ["plain-note"]
    # The catalog keeps the tables as the first scan read them, and a view that was not scanned its samples.
    assert [c["name"] for c in view_cols(svc, "users")] == ["id", "login", "desk", "status"]
    assert set(view_col(svc, "users.status")["sample_values"]) == {"open", "closed"}
    assert view_col(svc, "states.label")["sample_values"] == ["plain-state"]
    assert set(view_col(svc, "contacts.status")["sample_values"]) == {"open", "closed"}

    # Once the tables can be read again, only the columns that hand out login and desk stay withheld.
    monkeypatch.undo()
    out = svc.scan_datasource("people", tables=views)
    assert out["pii_inherited"] == INHERITED
    assert view_col(svc, "everything.login")["pii_from"] == ["users.login"]
    assert view_col(svc, "everything.desk")["pii_from"] == ["users.desk"]
    for label in ("everything.status", "paired.state"):
        c = view_col(svc, label)
        assert c["pii"] == 0 and set(c["sample_values"]) == {"open", "closed"}, label
    assert view_col(svc, "state_labels.shown")["sample_values"] == ["plain-state"]
    assert_no_canary(svc, settings)


def test_view_over_table_a_full_scan_cannot_read_is_not_sampled(settings, lineage_db, monkeypatch):
    # No filter this time: the scan reads every view, and users, whose columns changed their order,
    # fails. Its catalog rows are kept, and the views over it are not traced by them.
    svc = new_service(settings)
    svc.add_datasource("people", f"sqlite:///{lineage_db}", pii_columns=list(LINEAGE_PII))
    assert_inherited(svc)

    redefine(lineage_db, *REORDER_USERS)
    inspector = sa.engine.reflection.Inspector
    read = inspector.get_columns

    def unreadable(self, *args, **kwargs):
        if args[0] != "users":
            return read(self, *args, **kwargs)
        raise RuntimeError("cannot be read")

    monkeypatch.setattr(inspector, "get_columns", unreadable)
    rec = Recorder(svc)
    out = svc.scan_datasource("people")

    assert any("Could not read" in w and "users" in w and "its catalog entry is kept" in w for w in out["warnings"])
    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert [c["name"] for c in view_cols(svc, "users")] == ["id", "login", "desk", "status"]
    # nested reads users through contacts: withheld as well. A count hands out no value of users,
    # whatever its columns are.
    for view in VIEWS_OVER_USERS:
        for c in view_cols(svc, view):
            if (view, c["name"]) == ("counted", "logins"):
                assert c["pii"] == 0 and c["sample_values"]
                continue
            assert c["pii"] == 1 and c["pii_from"] == ["unknown sources"] and c["sample_values"] is None, (view, c["name"])
    assert view_col(svc, "state_labels.shown")["sample_values"] == ["plain-state"]

    monkeypatch.undo()
    out = svc.scan_datasource("people")
    assert out["pii_inherited"] == INHERITED
    assert_inherited(svc)
    assert_no_canary(svc, settings)


def test_unscanned_catalog_table_that_became_a_view_is_traced_through(settings, lineage_db, hold_wal):
    # facade is a table of harmless words when the whole database is scanned. It is then dropped for
    # a view of that name that hands login out as its word, and only shown, which reads it, is
    # scanned again.
    redefine(
        lineage_db,
        "CREATE TABLE facade (id INTEGER PRIMARY KEY, word TEXT)",
        "INSERT INTO facade VALUES (1, 'plain-word')",
        "CREATE VIEW shown AS SELECT id AS n, word AS w FROM facade",
    )
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{lineage_db}", pii_columns=list(LINEAGE_PII))
    assert view_col(svc, "shown.w")["sample_values"] == ["plain-word"]

    redefine(lineage_db, "DROP TABLE facade", "CREATE VIEW facade AS SELECT id, login AS word FROM users")
    rec = Recorder(svc)
    out = svc.scan_datasource("people", tables=["shown"])

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert CANARY not in json.dumps(svc.describe_table("shown")).casefold()
    assert out["pii_inherited"]["shown.w"] == ["users.login"]
    word = view_col(svc, "shown.w")
    assert word["pii"] == 1 and word["pii_from"] == ["users.login"] and word["sample_values"] is None
    # Its neighbour comes from users.id: it is sampled again.
    number = view_col(svc, "shown.n")
    assert number["pii"] == 0 and number["sample_values"]
    assert any("LIMIT" in s and "shown" in s for s in rec.statements), rec.statements


def test_unchanged_unscanned_catalog_table_keeps_samples(settings, lineage_db, hold_wal):
    # Nothing changed in the database: scanning everything again leaves every tag and sample as they were.
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{lineage_db}", pii_columns=list(LINEAGE_PII))
    assert_inherited(svc)
    ds_id = svc.ds("people")["id"]
    traced = {t["name"]: (t["view_sources"], t["view_lineage"]) for t in svc.store.tables(ds_id)}
    sampled = {label: view_col(svc, label)["sample_values"] for label in SAMPLED}
    users = view_cols(svc, "users")

    rec = Recorder(svc)
    out = svc.scan_datasource("people", tables=["everything"])

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert out["pii_inherited"] == INHERITED
    assert_inherited(svc)
    assert {t["name"]: (t["view_sources"], t["view_lineage"]) for t in svc.store.tables(ds_id)} == traced
    assert {label: view_col(svc, label)["sample_values"] for label in SAMPLED} == sampled
    # everything was profiled again. users was read for its column names alone: no statement is
    # about anything but everything, and its catalog rows are as they were.
    assert any("LIMIT" in s and "everything" in s for s in rec.statements), rec.statements
    assert all("everything" in s for s in rec.statements), rec.statements
    assert view_cols(svc, "users") == users


@pytest.fixture()
def star_db(lineage_db: Path) -> Path:
    """lineage_db with all_states, a star over states, a table without a tagged column."""
    redefine(lineage_db, "CREATE VIEW all_states AS SELECT * FROM states")
    return lineage_db


def add_column(path: Path, table: str, column: str, value: str) -> None:
    redefine(path, f"ALTER TABLE {table} ADD COLUMN {column} TEXT", f"UPDATE {table} SET {column} = '{value}'")


def test_new_column_of_unscanned_catalog_table_inherits_pattern(settings, star_db, hold_wal):
    # The whole database is scanned, then states gains contact. Only all_states is scanned again, with
    # a pattern on a column the catalog's states does not have.
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{star_db}", pii_columns=list(LINEAGE_PII))
    add_column(star_db, "states", "contact", f"{CANARY}-contact")
    rec = Recorder(svc)
    out = svc.scan_datasource("people", tables=["all_states"], pii_columns=["states.contact"])

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert CANARY not in json.dumps(svc.describe_table("all_states")).casefold()
    assert out["pii_inherited"]["all_states.contact"] == ["states.contact"]
    contact = view_col(svc, "all_states.contact")
    assert contact["pii"] == 1 and contact["pii_from"] == ["states.contact"] and contact["sample_values"] is None
    with pytest.raises(OntologyError, match="tagged PII"):
        svc.lookup_values("all_states.contact")
    assert view_col(svc, "all_states.label")["sample_values"] == ["plain-state"]

    # The tag holds over a restart, from the stored lineage.
    svc = new_service(settings)
    assert view_col(svc, "all_states.contact")["pii_from"] == ["states.contact"]


def test_new_column_of_unscanned_catalog_table_inherits_name_rule(settings, star_db, hold_wal):
    # No pattern names anything of states. mailed hands the email it gains out under a name no rule
    # matches, so only the source column's name tells.
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{star_db}", pii_columns=list(LINEAGE_PII))
    add_column(star_db, "states", "email", f"{CANARY}-email")
    redefine(star_db, "CREATE VIEW mailed AS SELECT email AS way FROM states")
    rec = Recorder(svc)
    out = svc.scan_datasource("people", tables=["mailed"])

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert out["pii_inherited"]["mailed.way"] == ["states.email"]
    assert view_col(svc, "mailed.way")["sample_values"] is None

    svc.scan_datasource("people", tables=["mailed"], pii_columns=["!states.email"])
    way = view_col(svc, "mailed.way")
    assert way["pii"] == 0 and way["pii_from"] is None and CANARY in json.dumps(way["sample_values"])


def test_new_column_behind_unscanned_catalog_view_inherits_pattern(settings, star_db, hold_wal):
    # relayed reads contact through all_states, which the catalog keeps without that column, and only
    # relayed is scanned.
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{star_db}", pii_columns=list(LINEAGE_PII))
    add_column(star_db, "states", "contact", f"{CANARY}-contact")
    redefine(star_db, "CREATE VIEW relayed AS SELECT contact AS reach, label AS shown FROM all_states")
    rec = Recorder(svc)
    out = svc.scan_datasource("people", tables=["relayed"], pii_columns=["states.contact"])

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert CANARY not in json.dumps(svc.describe_table("relayed")).casefold()
    assert out["pii_inherited"]["relayed.reach"] == ["states.contact"]
    reach = view_col(svc, "relayed.reach")
    assert reach["pii"] == 1 and reach["sample_values"] is None
    assert view_col(svc, "relayed.shown")["sample_values"] == ["plain-state"]


def test_new_column_of_unscanned_catalog_view_inherits_pattern(settings, star_db, hold_wal):
    # The pattern names the column all_states gains, which the catalog's all_states does not have, and
    # only relayed is scanned.
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{star_db}", pii_columns=list(LINEAGE_PII))
    add_column(star_db, "states", "contact", f"{CANARY}-contact")
    redefine(star_db, "CREATE VIEW relayed AS SELECT contact AS reach, label AS shown FROM all_states")
    rec = Recorder(svc)
    out = svc.scan_datasource("people", tables=["relayed"], pii_columns=["all_states.contact"])

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert CANARY not in json.dumps(svc.describe_table("relayed")).casefold()
    assert out["pii_inherited"]["relayed.reach"] == ["all_states.contact"]
    reach = view_col(svc, "relayed.reach")
    assert reach["pii"] == 1 and reach["sample_values"] is None
    assert view_col(svc, "relayed.shown")["sample_values"] == ["plain-state"]


def test_new_column_of_unscanned_catalog_view_inherits_name_rule(settings, star_db, hold_wal):
    # all_states comes to hand reach out as email. No rule matches reach, nor way, the name mailed
    # gives it, so only the view column's name tells.
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{star_db}", pii_columns=list(LINEAGE_PII))
    add_column(star_db, "states", "reach", f"{CANARY}-reach")
    redefine(
        star_db,
        "DROP VIEW all_states",
        "CREATE VIEW all_states AS SELECT label, reach AS email FROM states",
        "CREATE VIEW mailed AS SELECT email AS way FROM all_states",
    )
    rec = Recorder(svc)
    out = svc.scan_datasource("people", tables=["mailed"])

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert out["pii_inherited"]["mailed.way"] == ["all_states.email"]
    assert view_col(svc, "mailed.way")["sample_values"] is None


@pytest.mark.parametrize("tables", [None, ["relayed"]])
def test_excluded_new_column_of_unscanned_catalog_view(settings, star_db, hold_wal, tables):
    # A ! pattern on the view column keeps it off what reads it, as it does when the whole database is
    # scanned and the catalog's all_states has the column.
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{star_db}", pii_columns=list(LINEAGE_PII))
    add_column(star_db, "states", "contact", "plain-contact")
    redefine(star_db, "CREATE VIEW relayed AS SELECT contact AS reach FROM all_states")
    out = svc.scan_datasource("people", tables=tables, pii_columns=["states.contact", "!all_states.contact"])

    assert "relayed.reach" not in out["pii_inherited"]
    reach = view_col(svc, "relayed.reach")
    assert reach["pii"] == 0 and reach["sample_values"] == ["plain-contact"]


def test_unnamed_new_column_of_unscanned_catalog_table(settings, star_db, hold_wal):
    # A name no pattern or rule matches tells nothing: the column is untraced as before. states has no
    # tagged column, users has.
    svc = new_service(settings)
    hold_wal()
    svc.add_datasource("people", f"sqlite:///{star_db}", pii_columns=list(LINEAGE_PII))
    add_column(star_db, "states", "motto", "plain-motto")
    add_column(star_db, "users", "remark", f"{CANARY}-remark")
    rec = Recorder(svc)
    svc.scan_datasource("people", tables=["all_states", "everything"])

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    motto = view_col(svc, "all_states.motto")
    assert motto["pii"] == 0 and motto["sample_values"] == ["plain-motto"]
    remark = view_col(svc, "everything.remark")
    assert remark["pii"] == 1 and remark["pii_from"] == ["users.*"] and remark["sample_values"] is None


def flat_lineage(monkeypatch) -> None:
    """traced_lineage as the previous version stored it: nothing of the views it passes through."""
    real = catalog.traced_lineage

    def flat(refs):
        for ref in refs:
            yield from flat(ref[3]) if len(ref) == 4 else [ref]

    def traced(view, columns_of, outside, dialect):
        lineage = real(view, columns_of, outside, dialect)
        return {name: None if refs is None else list(flat(refs)) for name, refs in (lineage or {}).items()}

    monkeypatch.setattr(catalog, "traced_lineage", traced)


@pytest.mark.parametrize("view,reach,shown", [("relayed", "reach", "shown"), ("onward", "far", "near")])
def test_column_of_view_outside_catalog_inherits_pattern(settings, star_db, hold_wal, view, reach, shown):
    # The pattern names a column of all_states, which no scan has read: only *view* is added.
    add_column(star_db, "states", "contact", f"{CANARY}-contact")
    redefine(
        star_db,
        "CREATE VIEW relayed AS SELECT contact AS reach, label AS shown FROM all_states",
        "CREATE VIEW onward AS SELECT reach AS far, shown AS near FROM relayed",
    )
    svc = new_service(settings)
    hold_wal()
    rec = Recorder(svc)
    out = svc.add_datasource("people", f"sqlite:///{star_db}", tables=[view], pii_columns=["all_states.contact"])

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert CANARY not in json.dumps(svc.describe_table(view)).casefold()
    assert out["scan"]["pii_inherited"] == {f"{view}.{reach}": ["all_states.contact"]}
    tagged = view_col(svc, f"{view}.{reach}")
    assert tagged["pii"] == 1 and tagged["sample_values"] is None
    assert view_col(svc, f"{view}.{shown}")["sample_values"] == ["plain-state"]

    # The tag holds over a restart, from the stored lineage.
    svc = new_service(settings)
    assert view_col(svc, f"{view}.{reach}")["pii_from"] == ["all_states.contact"]
    assert view_col(svc, f"{view}.{shown}")["sample_values"] == ["plain-state"]


def test_column_of_view_outside_catalog_inherits_name_rule(settings, star_db, hold_wal):
    # No rule matches reach, nor way, the name mailed gives it: only all_states.email tells.
    add_column(star_db, "states", "reach", f"{CANARY}-reach")
    redefine(
        star_db,
        "DROP VIEW all_states",
        "CREATE VIEW all_states AS SELECT label, reach AS email FROM states",
        "CREATE VIEW mailed AS SELECT email AS way, label AS shown FROM all_states",
    )
    svc = new_service(settings)
    hold_wal()
    rec = Recorder(svc)
    out = svc.add_datasource("people", f"sqlite:///{star_db}", tables=["mailed"])

    assert CANARY not in rec.text().casefold()
    assert_no_canary(svc, settings)
    assert out["scan"]["pii_inherited"] == {"mailed.way": ["all_states.email"]}
    assert view_col(svc, "mailed.way")["sample_values"] is None
    assert view_col(svc, "mailed.shown")["sample_values"] == ["plain-state"]


def test_excluded_column_of_view_outside_catalog(settings, star_db, hold_wal):
    add_column(star_db, "states", "contact", "plain-contact")
    redefine(star_db, "CREATE VIEW relayed AS SELECT contact AS reach FROM all_states")
    svc = new_service(settings)
    hold_wal()
    out = svc.add_datasource(
        "people", f"sqlite:///{star_db}", tables=["relayed"], pii_columns=["states.contact", "!all_states.contact"]
    )

    assert "relayed.reach" not in out["scan"].get("pii_inherited", {})
    reach = view_col(svc, "relayed.reach")
    assert reach["pii"] == 0 and reach["sample_values"] == ["plain-contact"]


@pytest.mark.parametrize("cataloged_since", [False, True])
def test_startup_withholds_lineage_traced_past_views_outside_catalog(
    settings, star_db, monkeypatch, hold_wal, caplog, cataloged_since
):
    # A store as the previous version left it: relayed traced to states, past all_states, and reach sampled.
    add_column(star_db, "states", "contact", f"{CANARY}-contact")
    redefine(
        star_db,
        "CREATE VIEW relayed AS SELECT contact AS reach, label AS shown FROM all_states",
    )
    with monkeypatch.context() as old:
        flat_lineage(old)
        svc = new_service(settings)
        svc.add_datasource(
            "people", f"sqlite:///{star_db}", tables=["relayed", "state_labels"], pii_columns=["all_states.contact"]
        )
        if cataloged_since:
            svc.scan_datasource("people", tables=["all_states"], pii_columns=["all_states.contact"])
    assert view_col(svc, "relayed.reach")["pii"] == 0
    con = sqlite3.connect(settings.store_path)
    con.execute("DELETE FROM meta WHERE key = 'lineage_through'")
    con.execute("UPDATE meta SET value = 0 WHERE key = 'scrub_pending'")
    con.commit()
    con.execute("VACUUM")
    con.close()
    hold_wal()

    caplog.set_level(logging.INFO)
    svc = new_service(settings)
    for c in view_cols(svc, "relayed"):
        assert c["pii"] == 1 and c["sample_values"] is None, c["name"]
    # Lineage that ends at what the view names is kept.
    assert view_col(svc, "state_labels.shown")["sample_values"] == ["plain-state"]
    if not cataloged_since:
        assert_scrubbed(settings)
        assert_no_canary(svc, settings)
        assert caplog.messages.count(SCRUBBED) == 1

    # The next scan keeps the column of all_states in the lineage.
    svc.scan_datasource("people", tables=["relayed"])
    assert view_col(svc, "relayed.reach")["pii_from"] == ["all_states.contact"]
    assert view_col(svc, "relayed.shown")["sample_values"] == ["plain-state"]

    # Done once: the next start keeps what that scan traced.
    svc = new_service(settings)
    assert view_col(svc, "relayed.shown")["sample_values"] == ["plain-state"]


def test_inherited_pii_through_views_of_views():
    def view(name, sources, lineage):
        return {"id": name, "schema_name": "", "name": name, "table_type": "view", "view_sources": sources, "view_lineage": lineage}

    tables = [
        {"id": "users", "schema_name": "", "name": "users", "table_type": "table"},
        {"id": "states", "schema_name": "", "name": "states", "table_type": "table"},
        view("a", [["", "users"]], {"x": [["", "users", "login"]], "y": [["", "users", "status"]]}),
        view("b", [["", "a"]], {"x": [["", "a", "x"]], "y": [["", "a", "y"]]}),
        view("c", [["", "b"]], None),  # reads b, which hands out PII: untraced, so every column counts
        view("d", [["", "states"]], None),  # untraced too, but states holds no PII
        view("e", None, None),  # what it reads is unknown
        view("f", [["", "b"]], {"x": [["", "b", "gone"]]}),  # names a column the catalog no longer has
    ]
    columns = catalog_columns({
        ("", "users"): ["login", "status"], ("", "states"): ["label"], ("", "a"): ["x", "y"], ("", "b"): ["x", "y"],
        ("", "c"): ["x"], ("", "d"): ["x"], ("", "e"): ["x"], ("", "f"): ["x"],
    })
    assert inherited_pii(tables, columns, {"users.login"}) == {
        "a.x": ["users.login"], "b.x": ["users.login"], "c.x": ["b.*"], "e.x": ["unknown sources"], "f.x": ["b.*"],
    }
    # A pattern that keeps a.x untagged cuts what was traced through it. The untraced views still read
    # what reads users, a table with PII.
    assert inherited_pii(tables, columns, {"users.login"}, {"a.x"}) == {
        "c.x": ["b.*"], "e.x": ["unknown sources"], "f.x": ["b.*"],
    }
    # Nothing tagged, nothing inherited: not even by a view of unknown sources.
    assert inherited_pii(tables, columns, set()) == {}
