"""Connections to source databases, with read-only execution.

Every statement that reaches a source database goes through
:func:`run_readonly`. Three layers keep it read-only:

1. the SQL guard (:mod:`auto_ontology_mcp.sqlcheck`) accepts a single
   SELECT / WITH / set-operation statement and nothing else, refusing MySQL
   executable comments (``/*! */``, ``/*M! */``) and a statement keyword the
   parser folded into an alias without AS (``SELECT 1 DELETE FROM t``, which
   SQL Server runs as two statements);
2. the connection itself is opened read-only where the driver allows it
   (SQLite ``mode=ro``, Postgres ``default_transaction_read_only``, DuckDB
   ``read_only``, MySQL ``SET SESSION TRANSACTION READ ONLY``, Oracle
   ``SET TRANSACTION READ ONLY`` at the start of every transaction);
3. the transaction is always rolled back, never committed.

On Oracle, names are kept the way the database stores them. Oracle stores
unquoted names in upper case; SQLAlchemy lowercases them on reflection and in
result keys. :func:`native_name` undoes that so quoted probes such as
``"CUSTOMERS"`` and result column names match the catalog exactly. Other
dialects that normalize names (Snowflake, DB2) keep SQLAlchemy's spelling:
renaming an existing lowercase catalog there would delete its tables, and with
them the Terms' column mappings, on the next scan.
"""

from __future__ import annotations

import datetime as _dt
import decimal
import re
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.engine import Engine, make_url

from . import files

# SQLAlchemy dialect name → sqlglot dialect name.
_SQLGLOT_DIALECTS = {
    "postgresql": "postgres",
    "postgres": "postgres",
    "mysql": "mysql",
    "mariadb": "mysql",
    "sqlite": "sqlite",
    "mssql": "tsql",
    "oracle": "oracle",
    "snowflake": "snowflake",
    "bigquery": "bigquery",
    "duckdb": "duckdb",
    "redshift": "redshift",
    "trino": "trino",
    "presto": "presto",
    "databricks": "databricks",
    "clickhouse": "clickhouse",
}


def sqlglot_dialect(sa_dialect: str | None) -> str | None:
    if not sa_dialect:
        return None
    return _SQLGLOT_DIALECTS.get(sa_dialect.split("+")[0].lower())


def normalize_url(url: str) -> str:
    """Make relative SQLite paths absolute so the URL works from any cwd.

    A bare ``oracle://`` URL gets the maintained ``oracledb`` driver instead of
    SQLAlchemy's legacy cx_Oracle default.
    """
    parsed = make_url(url)
    if parsed.drivername == "oracle":
        parsed = parsed.set(drivername="oracle+oracledb")
    if parsed.get_backend_name() == "sqlite" and parsed.database not in (None, "", ":memory:"):
        db = parsed.database
        if not db.startswith("file:"):
            parsed = parsed.set(database=str(Path(db).expanduser().resolve()))
    return parsed.render_as_string(hide_password=False)


# Query keys whose values are credentials: password, pwd, token, secret, private key (passphrase), API key.
_SECRET_KEY = re.compile(r"pass|pwd|token|secret|private_?key|api_?key|credential|access_?key", re.I)
# ``PWD=...`` inside a nested ODBC connection string (``odbc_connect``); a value may be ``{braced;}``.
_NESTED_SECRET = re.compile(r"(?i)\b((?:pwd|password|[a-z_]*token|[a-z_]*secret)\s*=\s*)(\{(?:[^}]|\}\})*\}|[^;]*)")
_MASK = "***"


def _mask_query_value(key: str, value: str) -> str:
    if _SECRET_KEY.search(key):
        return _MASK
    return _NESTED_SECRET.sub(lambda m: m.group(1) + _MASK, value)


def mask_url(url: str) -> str:
    """*url* with its password hidden, in ``user:pass@`` and in the query string.

    Query keys that carry credentials (``password``, ``token``, ``private_key_passphrase`` ...) show
    ``***``, as does ``PWD=`` inside a nested connection string such as ``odbc_connect``.
    """
    if files.is_file_url(url):
        return files.display(url)
    try:
        parsed = make_url(url)
        query = {
            key: tuple(_mask_query_value(key, v) for v in value) if isinstance(value, tuple)
            else _mask_query_value(key, value)
            for key, value in parsed.query.items()
        }
        rendered = parsed.set(query=query).render_as_string(hide_password=True)
        return rendered.replace("%2A%2A%2A", _MASK)
    except Exception:
        return "<unparseable url>"


# Backends whose scan covers only the connection's default schema unless schemas are named.
# Oracle lists every database user as a schema (SYS, XDB, MDSYS, ...), so it belongs here.
_DEFAULT_SCHEMA_ONLY = frozenset({"sqlite", "mysql", "mariadb", "oracle", "duckdb"})


def _backend(backend: str | None) -> str:
    return (backend or "").split("+")[0].lower()


def is_oracle(backend: str | None) -> bool:
    """*backend* is a dialect or URL driver name (``oracle``, ``oracle+oracledb``)."""
    return _backend(backend) == "oracle"


def scans_default_schema_only(backend: str | None) -> bool:
    return _backend(backend) in _DEFAULT_SCHEMA_ONLY


def builtin_sources(backend: str | None) -> list[tuple[str, str]]:
    """Row sources every query may read besides the catalog (Oracle's one-row ``DUAL``)."""
    return [("", "DUAL"), ("SYS", "DUAL")] if is_oracle(backend) else []


def builtin_tables(backend: str | None) -> list[dict[str, Any]]:
    """Catalog-shaped tables of the builtin row sources: with the catalog, all a query or a view can read."""
    return [{"id": None, "schema_name": "", "name": name} for _, name in builtin_sources(backend)]


def builtin_columns(backend: str | None) -> list[dict[str, Any]]:
    """Catalog-shaped columns of the builtin row sources, so validation can resolve ``DUAL.DUMMY``.

    Only the unqualified ``DUAL``: a second, SYS-qualified copy would make every unqualified
    name in the validation schema ambiguous.
    """
    if not is_oracle(backend):
        return []
    return [
        {
            "id": "builtin:DUAL:DUMMY", "table_id": None, "schema_name": "", "table_name": "DUAL",
            "name": "DUMMY", "data_type": "VARCHAR2(1)", "pseudo": True,
        }
    ]


def ping_sql(backend: str | None) -> str:
    return "SELECT 1 FROM DUAL" if is_oracle(backend) else "SELECT 1"


def keeps_native_names(dialect: sa.Dialect) -> bool:
    """Whether the catalog stores the database's own spelling (Oracle only; see the module docstring)."""
    return is_oracle(dialect.name)


def native_name(dialect: sa.Dialect, name: Any) -> Any:
    """The name as the database stores it (Oracle); other dialects get *name* back unchanged.

    Pass the names the inspector returns (``quoted_name`` objects), so a name
    that really is lower case in Oracle stays lower case.
    """
    if name is None or not keeps_native_names(dialect):
        return name
    return str(dialect.denormalize_name(name))


def _thick_mode(oracle_client_lib: str | None) -> Any:
    value = (oracle_client_lib or "").strip()
    if not value or value.lower() in {"0", "false", "no", "off"}:
        return None
    if value.lower() in {"1", "true", "yes", "on"}:
        return True
    return {"lib_dir": str(Path(value).expanduser())}


def _readonly_engine(url: str, timeout_s: int, oracle_client_lib: str | None = None) -> Engine:
    parsed = make_url(url)
    backend = parsed.get_backend_name()
    connect_args: dict[str, Any] = {}
    engine_args: dict[str, Any] = {}

    if backend == "sqlite":
        db = parsed.database
        if db and db != ":memory:":
            if db.startswith("file:"):
                # make_url decodes %xx, so a '#' in the database part or in a query key or value
                # would swallow the appended mode=ro into a fragment; refuse those ('?' in the
                # query is harmless, only the first '?' starts it).
                query_text = [str(part) for item in parsed.query.items() for part in item]
                if "#" in db or any("#" in part for part in query_text):
                    raise ValueError(f"SQLite file: URI must not contain a '#': {db}")
                if "?" in db:
                    raise ValueError(f"SQLite file: URI path must not contain a '?': {db}")
                # Keep the user's URI options (immutable, nolock, vfs), overriding only mode;
                # with uri=true SQLAlchemy appends the query to url.database, so mode must sit
                # in the query dict or pysqlite sees 'file:...?mode=ro?immutable=1'.
                opts = {k: v for k, v in parsed.query.items() if k != "mode"}
                opts["mode"] = "ro"
                parsed = parsed.set(database=db, query=opts)
            else:
                path = Path(db).expanduser().resolve()
                # Interpolated into a file: URI below, so a '#' would start a fragment that
                # swallows mode=ro (opening a truncated, writable file) and a '?' would
                # truncate the path at the query. Refuse both, as the file: branch does.
                if "#" in str(path):
                    raise ValueError(f"SQLite plain path must not contain a '#': {path}")
                if "?" in str(path):
                    raise ValueError(f"SQLite plain path must not contain a '?': {path}")
                if not path.exists():
                    raise FileNotFoundError(f"SQLite file not found: {path}")
                # URI mode lets the driver itself refuse writes.
                parsed = parsed.set(database=f"file:{path}?mode=ro", query={"uri": "true"})
        connect_args["check_same_thread"] = False
    elif backend == "postgresql":
        driver = parsed.get_driver_name()
        if driver in ("psycopg", "psycopg2", None, ""):
            connect_args["options"] = (
                f"-c default_transaction_read_only=on -c statement_timeout={timeout_s * 1000}"
            )
    elif backend == "duckdb":
        connect_args["read_only"] = True
    elif backend == "oracle":
        thick = _thick_mode(oracle_client_lib)
        if thick is not None and parsed.get_driver_name() == "oracledb":
            # Thick mode (Oracle Instant Client) for servers that enforce native network encryption.
            engine_args["thick_mode"] = thick

    engine = sa.create_engine(parsed, connect_args=connect_args, pool_pre_ping=True, **engine_args)

    if backend == "oracle":

        @sa.event.listens_for(engine, "connect")
        def _oracle_timeout(dbapi_con, _record):  # pragma: no cover - needs Oracle
            try:
                dbapi_con.call_timeout = timeout_s * 1000  # milliseconds, per round trip
            except Exception:
                pass

        @sa.event.listens_for(engine, "begin")
        def _oracle_readonly(conn):  # pragma: no cover - needs Oracle
            # Must be the first statement of each transaction; every use ends in a rollback.
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")

    if backend == "sqlite":

        @sa.event.listens_for(engine, "connect")
        def _sqlite_value_limit(dbapi_con, _record):
            # Refuse an oversized value before it is built; _cap only trims it afterwards.
            dbapi_con.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _SQLITE_MAX_LENGTH)

    if backend in ("mysql", "mariadb"):

        @sa.event.listens_for(engine, "connect")
        def _mysql_readonly(dbapi_con, _record):  # pragma: no cover - needs MySQL
            cur = dbapi_con.cursor()
            cur.execute("SET SESSION TRANSACTION READ ONLY")
            try:
                cur.execute(f"SET SESSION MAX_EXECUTION_TIME = {timeout_s * 1000}")
            except Exception:
                pass
            cur.close()

    return engine


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool


def json_value(value: Any) -> Any:
    """Coerce driver values into JSON-friendly ones."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if value == value and value not in (float("inf"), float("-inf")) else str(value)
    if isinstance(value, decimal.Decimal):
        return int(value) if value == value.to_integral_value() and abs(value) < 2**53 else float(value)
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    if isinstance(value, _dt.timedelta):
        return str(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(bytes(value))} bytes>"
    read = getattr(value, "read", None)
    if callable(read):  # a LOB the driver did not convert
        try:
            return json_value(read())
        except Exception:
            return str(value)
    if isinstance(value, (list, tuple)):
        return [json_value(v) for v in value]
    if isinstance(value, dict):
        return {str(k): json_value(v) for k, v in value.items()}
    return str(value)


# printf('%.*c', N, 'x') returns N chars near-instantly, so the statement timeout never fires.
_MAX_VALUE_CHARS = 100_000
# Largest string, blob or row SQLite may build or read: above what a real table holds,
# far below what printf/replace/hex can ask for.
_SQLITE_MAX_LENGTH = 50_000_000


def _cap(value: Any) -> Any:
    if isinstance(value, str) and len(value) > _MAX_VALUE_CHARS:
        return value[:_MAX_VALUE_CHARS] + f"... [truncated, {len(value):,} chars in total]"
    return value


class Connections:
    """Caches one read-only engine per datasource."""

    def __init__(self, timeout_s: int, oracle_client_lib: str | None = None, url_resolver: Any = None,
                 copies: files.FileCopies | None = None) -> None:
        self.timeout_s = timeout_s
        self.oracle_client_lib = oracle_client_lib
        self.url_resolver = url_resolver
        self.copies = copies
        self._engines: dict[str, Engine] = {}
        self._lock = threading.Lock()

    def engine(self, datasource: dict[str, Any]) -> Engine:
        key = datasource["id"]
        with self._lock:
            engine = self._engines.get(key)
            if engine is None:
                raw_url = datasource["url"]
                resolved_url = self.url_resolver(raw_url) if self.url_resolver else raw_url
                if self.copies and files.is_file_url(resolved_url):
                    resolved_url = self.copies.engine_url(key)
                engine = _readonly_engine(resolved_url, self.timeout_s, self.oracle_client_lib)
                self._engines[key] = engine
            return engine

    def forget(self, datasource_id: str) -> None:
        with self._lock:
            engine = self._engines.pop(datasource_id, None)
        if engine is not None:
            engine.dispose()

    def test(self, datasource: dict[str, Any]) -> tuple[bool, str | None]:
        try:
            engine = self.engine(datasource)
            with engine.connect() as con:
                con.execute(sa.text(ping_sql(engine.dialect.name)))
                con.rollback()
            return True, None
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            return False, _short_error(exc)

    def run_readonly(
        self,
        datasource: dict[str, Any],
        sql: str,
        *,
        max_rows: int | None = None,
    ) -> QueryResult:
        """Execute *sql* (already guarded) and fetch at most ``max_rows`` rows."""
        engine = self.engine(datasource)
        with engine.connect() as con:
            timer = _arm_timeout(con, engine.dialect.name, self.timeout_s)
            try:
                # exec_driver_sql, not text(): text() parses ":word" inside string literals
                # as a bind parameter and refuses to run the query.
                # no_parameters=True: with a (possibly empty) parameter set psycopg parses
                # the SQL for '%' placeholders, so LIKE '%…%' and modulo would be refused.
                result = con.execution_options(no_parameters=True).exec_driver_sql(sql)
                if not result.returns_rows:
                    return QueryResult(columns=[], rows=[], truncated=False)
                if keeps_native_names(engine.dialect) and result.cursor is not None:
                    # Raw names (CUSTOMER_ID), matching the catalog, not SQLAlchemy's lowercased keys.
                    columns = [d[0] for d in result.cursor.description]
                else:
                    columns = list(result.keys())
                if max_rows is None:
                    fetched = result.fetchall()
                    truncated = False
                else:
                    fetched = result.fetchmany(max_rows + 1)
                    truncated = len(fetched) > max_rows
                    fetched = fetched[:max_rows]
                rows = [[_cap(json_value(v)) for v in row] for row in fetched]
                return QueryResult(columns=columns, rows=rows, truncated=truncated)
            finally:
                if timer is not None:
                    timer.cancel()
                con.rollback()


def _arm_timeout(con: sa.Connection, dialect: str, timeout_s: int) -> threading.Timer | None:
    """SQLite and DuckDB have no statement timeout; interrupt them from a timer instead.

    The other dialects get one from the server: PostgreSQL sees ``statement_timeout``
    in the connection options, MySQL a session ``MAX_EXECUTION_TIME``, Oracle the
    driver's per-round-trip ``call_timeout``. DuckDB has neither a setting nor a
    server to carry one, so without this the per-query timeout never fires there.
    """
    if dialect not in ("sqlite", "duckdb"):
        return None
    raw = con.connection.dbapi_connection
    interrupt = getattr(raw, "interrupt", None)
    if not callable(interrupt):
        return None
    timer = threading.Timer(timeout_s, interrupt)
    timer.daemon = True
    timer.start()
    return timer


def _short_error(exc: BaseException) -> str:
    text = str(getattr(exc, "orig", None) or exc).strip()
    first = text.splitlines()[0] if text else type(exc).__name__
    return first[:500]


short_error = _short_error


_ERROR_CODE = re.compile(r"[0-9A-Z]{5}|[0-9]{1,6}|[A-Z]{2,4}-[0-9]{3,5}")
# An error already withheld: "[pii]", or the error's kind and code before it.
WITHHELD_ERROR = re.compile(r"(?:\w+(?: \([\w-]+\))?: )?\[pii\]")


def error_kind(exc: BaseException) -> str:
    """The class of a database error and its code, without the message, which can quote a value."""
    orig = getattr(exc, "orig", None) or exc
    first = orig.args[0] if orig.args else None
    # psycopg 3 and Snowflake; psycopg2; python-oracledb; PyMySQL.
    codes = (
        getattr(orig, "sqlstate", None),
        getattr(orig, "pgcode", None),
        getattr(first, "full_code", None),
        first if type(first) is int else None,
    )
    code = next((str(c) for c in codes if c is not None and _ERROR_CODE.fullmatch(str(c))), None)
    return f"{type(orig).__name__} ({code})" if code else type(orig).__name__


def quote_ident(name: str) -> str:
    """Quote an identifier in the neutral (postgres-style) syntax we transpile from."""
    return '"' + name.replace('"', '""') + '"'


def qualified_name(schema: str | None, table: str) -> str:
    return f"{quote_ident(schema)}.{quote_ident(table)}" if schema else quote_ident(table)
