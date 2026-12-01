"""mask_url hides credentials in user:pass@, in the query string and in nested connection strings."""
from __future__ import annotations

import sqlite3

from auto_ontology_mcp.datasources import mask_url
from auto_ontology_mcp.service import OntologyService


def test_query_secret_keys_are_masked() -> None:
    assert mask_url("postgresql://h/db?password=secret") == "postgresql://h/db?password=***"
    masked = mask_url("snowflake://u@acct/db?token=abc&private_key_passphrase=sec&warehouse=wh")
    assert "abc" not in masked and "sec&" not in masked and "=sec" not in masked
    assert "token=***" in masked and "private_key_passphrase=***" in masked and "warehouse=wh" in masked
    masked = mask_url("databricks://h?access_token=t1&client_secret=s1&api_key=k1&PWD=p1")
    for secret in ("t1", "s1", "k1", "p1"):
        assert secret not in masked, masked


def test_query_secret_repeated_values_are_masked() -> None:
    masked = mask_url("postgresql://h/db?password=a1&password=b2")
    assert "a1" not in masked and "b2" not in masked


def test_nested_connection_string_pwd_is_masked() -> None:
    masked = mask_url("mssql+pyodbc://h/db?odbc_connect=DRIVER%3Dx%3BUID%3Dme%3BPWD%3Dsecret")
    assert "secret" not in masked, masked
    assert "PWD%3D***" in masked and "UID%3Dme" in masked
    masked = mask_url("mssql+pyodbc://h/db?odbc_connect=PWD%3D%7Bse%3Bcr%7D%7Det%7D%3BUID%3Dme")
    assert "se" not in masked.split("PWD")[1].split("UID")[0].replace("***", ""), masked
    assert "UID%3Dme" in masked


def test_keeps_password_mask_and_plain_query() -> None:
    assert mask_url("postgresql://u:pw@h:5432/db") == "postgresql://u:***@h:5432/db"
    masked = mask_url("postgresql://u:pw@h/db?sslmode=require&application_name=x")
    assert masked == "postgresql://u:***@h/db?application_name=x&sslmode=require"
    assert mask_url("sqlite:///tmp/a.db") == "sqlite:///tmp/a.db"
    assert mask_url("::not a url::") == "<unparseable url>"


def test_service_response_and_audit_log_hide_query_secret(svc: OntologyService, demo_path) -> None:
    result = svc.add_datasource("withtoken", f"sqlite:///{demo_path}?password=hunter2&token=tok99")
    assert "hunter2" not in result["url"] and "tok99" not in result["url"]
    with sqlite3.connect(svc.settings.store_path) as con:
        details = [row[0] for row in con.execute("SELECT detail FROM changelog WHERE entity_type = 'datasource'")]
    assert details and not any("hunter2" in (d or "") or "tok99" in (d or "") for d in details)
