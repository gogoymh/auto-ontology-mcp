"""SQL parsing helpers: the read-only guard, column lineage and predicate extraction.

Everything here is static analysis with ``sqlglot``; the database probes that
build on it live in :mod:`auto_ontology_mcp.validation`.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from itertools import groupby
from typing import Any, Callable, Iterable, Iterator

import sqlglot
from sqlglot import TokenType, exp
from sqlglot.errors import ErrorLevel
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, traverse_scope
from sqlglot.schema import MappingSchema

from . import functions
from .config import allowed_functions

logger = logging.getLogger(__name__)


class SqlGuardError(ValueError):
    """The statement is not a single read-only query."""


_FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = tuple(
    getattr(exp, name)
    for name in (
        "Insert",
        "Update",
        "Delete",
        "Merge",
        "Create",
        "Drop",
        "Alter",
        "AlterTable",
        "TruncateTable",
        "Command",
        "Pragma",
        "Attach",
        "Detach",
        "Copy",
        "Grant",
        "Revoke",
        "Set",
        "Use",
        "LoadData",
        "Transaction",
        "Commit",
        "Rollback",
        "Lock",
        "Analyze",
        "Kill",
        "Cache",
        "Uncache",
    )
    if hasattr(exp, name)
)

# Functions that read or write outside the query's tables, or change server state.
_FORBIDDEN_FUNCTIONS = frozenset(
    {
        "pg_read_file",
        "pg_read_binary_file",
        "pg_ls_dir",
        "pg_stat_file",
        "lo_import",
        "lo_export",
        "lo_from_bytea",
        "lo_put",
        "dblink",
        "dblink_exec",
        "dblink_connect",
        "set_config",
        "pg_terminate_backend",
        "pg_cancel_backend",
        "pg_reload_conf",
        "pg_rotate_logfile",
        "pg_advisory_lock",
        "nextval",
        "setval",
        "load_extension",
        "readfile",
        "writefile",
        "edit",
        "fts3_tokenizer",
        # SQLite: a single call allocates a blob of the given size in memory.
        "randomblob",
        "zeroblob",
        "sleep",
        "pg_sleep",
        "benchmark",
        "xp_cmdshell",
        "openrowset",
        "opendatasource",
        "read_csv",
        "read_csv_auto",
        "read_parquet",
        "read_json",
        "read_json_auto",
        "read_text",
        "read_blob",
        "glob",
        # Oracle: URI types fetch URLs or rows by path, BFILENAME reads server files.
        "httpuritype",
        "dburitype",
        "xdburitype",
        "uritype",
        "bfilename",
        # PostgreSQL, BigQuery: run the SQL text they are given, past the table allow-list and the PII masking.
        "ts_stat",
        "crosstab",
        "connectby",
        "xpath_table",
        "external_query",
        # Geometry functions that open files or read another table's statistics.
        "st_read",
        "st_read_meta",
        "st_readosm",
        "st_readshp",
        "st_fromgdalraster",
        "st_estimatedextent",
        "st_findextent",
        # Server settings, other sessions, locks, sequences and transaction ids.
        "current_setting",
        "getenv",
        "pg_notify",
        "currval",
        "lastval",
        "next_value_for",
        "pg_sequence_last_value",
        "pg_export_snapshot",
        "setseed",
        "get_lock",
        "release_lock",
        "release_all_locks",
        "is_free_lock",
        "is_used_lock",
        "master_pos_wait",
        "source_pos_wait",
        "wait_for_executed_gtid_set",
    }
)

# Oracle owners whose members must not be called by qualified name (sys.dbms_*, ctxsys.*). Oracle
# only: on MySQL and SQL Server, sys.* holds harmless helpers and a user schema may be called sys.
_FORBIDDEN_QUALIFIERS = frozenset({"sys", "ctxsys", "ordsys", "mdsys", "xdb", "wmsys", "lbacsys", "dvsys", "olapsys"})
# Pseudo-columns that advance or read a sequence (seq.NEXTVAL changes state).
_SEQUENCE_PSEUDOCOLUMNS = frozenset({"nextval", "currval"})


# Name prefixes / suffixes of functions that touch files, other servers or server state.
_FORBIDDEN_PREFIXES = (
    "pg_read", "pg_write", "pg_file", "pg_ls", "pg_stat_file", "pg_terminate", "pg_cancel", "pg_reload",
    "pg_rotate", "pg_advisory", "pg_sleep", "pg_logical", "pg_replication", "pg_create", "pg_drop",
    "pg_switch", "pg_promote", "pg_backup", "pg_start", "pg_stop", "lo_", "dblink", "load_file", "utl_",
    "query_to_xml", "cursor_to_xml", "table_to_xml", "schema_to_xml", "database_to_xml",
    "pg_try_advisory", "txid_", "pg_current_", "pg_stat_",
    "dbms_", "xp_", "sp_", "openquery", "openrowset", "opendatasource", "read_", "system", "shell",
)
_FORBIDDEN_SUFFIXES = ("_scan", "_attach")
_FORBIDDEN_EXACT = frozenset({"query", "query_table", "glob", "sniff_csv", "copy", "outfile", "dumpfile"})


def _forbidden_function(name: str) -> bool:
    n = name.lower().rsplit(".", 1)[-1].strip('"`[]')
    return (
        n in _FORBIDDEN_FUNCTIONS
        or n in _FORBIDDEN_EXACT
        or n.startswith(_FORBIDDEN_PREFIXES)
        or n.endswith(_FORBIDDEN_SUFFIXES)
    )


def _qualifier_segments(func: exp.Expression) -> list[str]:
    """Owner / package names in front of a call such as ``sys.dbms_xmlgen.getxml(...)``.

    sqlglot builds either ``Dot(qualifier, call)`` or a ``Column`` whose parts
    end in the call, so the dotted text in front of the call is read off the
    outermost such ancestor.
    """
    top = func
    while isinstance(top.parent, (exp.Dot, exp.Column)):
        top = top.parent
    if top is func:
        return []
    head = top.sql().split("(", 1)[0]
    parts = [p.strip().strip('"`[]').lower() for p in head.split(".")]
    return [p for p in parts[:-1] if p]


_ORACLE_PACKAGE_PREFIXES = ("dbms_", "utl_")


def _forbidden_qualifier(part: str, dialect: str | None) -> bool:
    return dialect == "oracle" and part in _FORBIDDEN_QUALIFIERS


def _oracle_package_name(name: str) -> bool:
    return name in _FORBIDDEN_QUALIFIERS or name.startswith(_ORACLE_PACKAGE_PREFIXES)


def _package_alias(tree: exp.Expression) -> str | None:
    """A table alias, subquery alias or CTE name spelled like an Oracle package or system owner.

    Such a name is refused outright. Exempting columns qualified by it would have to follow
    Oracle's scoping exactly: an alias inside a subquery is not visible outside it, so
    ``SELECT utl_inaddr.get_host_name FROM dual WHERE EXISTS (SELECT 1 FROM dual utl_inaddr)``
    still calls the package.
    """
    for node in tree.find_all(exp.TableAlias, exp.CTE):
        name = (node.alias_or_name if isinstance(node, exp.CTE) else node.name).casefold()
        if _oracle_package_name(name):
            return name
    return None


def _table_names(tree: exp.Expression) -> set[str]:
    """Names of the tables the query reads; guard_sources checks them against the catalog."""
    return {table.name.casefold() for table in tree.find_all(exp.Table)}


def _package_column(column: exp.Column, tables: set[str]) -> str | None:
    """Oracle calls a zero-argument package function without parentheses (``utl_inaddr.get_host_name``),
    which parses as a qualified column. Returns the offending qualifier, if any.

    A qualifier that is a table the query reads is a real column (a catalog table may be called
    ``UTL_LOG``); a table of that name in the user's schema also hides the package from Oracle.
    """
    for part in column.parts[:-1]:
        name = part.name.casefold()
        if name not in tables and _oracle_package_name(name):
            return name
    return None


def _check_call(node: exp.Func, dialect: str | None) -> None:
    """Refuse a function on the deny-list, and one nobody vouches for (see :mod:`.functions`)."""
    unknown = isinstance(node, exp.Anonymous)
    name = (node.name if unknown else node.sql_name()).lower()
    qualifiers = [*_qualifier_segments(node), *name.split(".")[:-1]]
    if _forbidden_function(name):
        _refuse_call(name, dialect, f"Function {name}() is not allowed.")
    for part in qualifiers:
        if _forbidden_qualifier(part, dialect) or _forbidden_function(part):
            _refuse_call(name, dialect, f"Calls into {part}.* are not allowed.")
    if not unknown:
        return
    bare = name.rsplit(".", 1)[-1].strip('"`[]')
    if functions.is_safe(bare, dialect) and functions.is_builtin_namespace(qualifiers, dialect):
        return
    full = ".".join([*qualifiers, bare])
    if not {bare, full} & allowed_functions():
        _refuse_call(
            full, dialect,
            f"Function {full}() is not on the list of functions known to only read. If it is safe, the "
            f"server's operator can open it with AUTO_ONTOLOGY_ALLOWED_FUNCTIONS={full}.",
        )


def _refuse_call(name: str, dialect: str | None, message: str) -> None:
    logger.info("sql guard refused function %s (%s)", name[:80], dialect or "generic")
    raise SqlGuardError(message)


def _is_server_variable(node: exp.Expression) -> bool:
    """``@@datadir``, and ``@a := 1``, which sets a variable for the rest of the session."""
    if isinstance(node, exp.SessionParameter):
        return True
    return isinstance(node, (exp.Parameter, exp.PropertyEQ)) and isinstance(node.this, exp.Parameter)


def _is_sequence_reference(node: exp.Expression) -> bool:
    if isinstance(node, exp.Column):
        return bool(node.table) and node.name.lower() in _SEQUENCE_PSEUDOCOLUMNS
    if isinstance(node, exp.Dot):
        return node.name.lower() in _SEQUENCE_PSEUDOCOLUMNS
    return False


def guard_sources(tree: exp.Expression, catalog_tables: Iterable[tuple[str, str]]) -> None:
    """Only cataloged tables, CTEs, subqueries, VALUES and UNNEST may appear as row sources.

    A deny-list of functions cannot keep up with every engine's table functions
    (DuckDB reads files from ``FROM '/path'``, SQL Server has ``OPENQUERY``),
    so row sources are allow-listed against the scanned catalog instead.
    """
    known = {((schema or "").casefold(), name.casefold()) for schema, name in catalog_tables}
    names = {name for _, name in known}
    ctes = {cte.alias_or_name.casefold() for cte in tree.find_all(exp.CTE)}
    for table in tree.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            raise SqlGuardError(
                f"Only tables from the catalog can be read; {table.this.sql()[:60]} is a table function."
            )
        name, db = table.name.casefold(), (table.db or "").casefold()
        if table.catalog:
            raise SqlGuardError(f"Table {table.sql()} is not in the catalog of this datasource.")
        if not db and name in ctes:
            continue
        if (db, name) in known or (not db and name in names):
            continue
        raise SqlGuardError(f"Table {table.sql()} is not in the catalog of this datasource.")


def parse_one(sql: str, dialect: str | None) -> exp.Expression:
    # A trailing ";" after a comment parses as a bare Semicolon node, not a second statement.
    statements = [s for s in sqlglot.parse(sql, read=dialect, error_level=ErrorLevel.RAISE)
                  if s is not None and not isinstance(s, exp.Semicolon)]
    if len(statements) != 1:
        raise SqlGuardError(f"Expected exactly one statement, got {len(statements)}.")
    return statements[0]


def first_statement(sql: str, dialect: str | None) -> str:
    """*sql* cut at its first statement-ending ';'; trailing comments go with it."""
    for token in sqlglot.tokenize(sql, read=dialect):
        if token.token_type == TokenType.SEMICOLON:
            return sql[: token.start]
    return sql


# MySQL and MariaDB run the body of /*! ... */ and /*M! ... */ while sqlglot drops it as a comment,
# so a guarded query would reach the server with columns, unions or INTO clauses nobody checked.
_EXECUTABLE_COMMENT_DIALECTS = frozenset({"mysql", "mariadb", "starrocks", "doris", "singlestore", "tidb"})
# First keywords of a statement. sqlglot folds such a word after a query into an alias without AS
# (SELECT 1 DELETE FROM t -> SELECT 1 AS DELETE FROM t); SQL Server runs it as a second statement.
STATEMENT_KEYWORDS = frozenset(
    """DELETE INSERT UPDATE MERGE TRUNCATE DROP ALTER CREATE GRANT REVOKE DENY EXEC EXECUTE CALL COMMIT
    ROLLBACK BEGIN SAVE SHUTDOWN CHECKPOINT RECONFIGURE REVERT KILL USE GO WAITFOR BACKUP RESTORE DBCC
    DECLARE SET PRINT RAISERROR THROW BULK LOCK UNLOCK VACUUM ANALYZE COPY LOAD ATTACH DETACH PRAGMA
    REPLACE RENAME""".split()
)


def refuse_executable_comments(sql: str) -> None:
    """Refuse *sql* holding a MySQL/MariaDB executable comment marker, inside quotes or not: engines
    disagree on quoting and comment rules, so telling the two apart is itself a way around the guard."""
    upper = (sql or "").upper()
    if "/*!" in upper or "/*M!" in upper:
        logger.info("sql guard refused an executable comment")
        raise SqlGuardError(
            "MySQL executable comments (/*! ... */, /*M! ... */) are not allowed: the server runs their body. "
            "Write the SQL without them."
        )


def _alias_without_as(tree: exp.Expression, sql: str, dialect: str | None) -> str | None:
    """The first statement keyword the parser took as an alias written without AS, if any."""
    names: Counter[str] = Counter()
    for node in tree.walk():
        if isinstance(node, exp.Alias):
            ident = node.args.get("alias")
        elif isinstance(node, exp.TableAlias) and not isinstance(node.parent, exp.CTE):
            ident = node.this
        else:
            continue
        if isinstance(ident, exp.Identifier) and not ident.quoted and ident.name.upper() in STATEMENT_KEYWORDS:
            names[ident.name.upper()] += 1
    if not names:
        return None
    with_as: Counter[str] = Counter()
    previous = None
    for token in sqlglot.tokenize(sql, read=dialect):
        if previous is not None and previous.token_type == TokenType.ALIAS and token.token_type != TokenType.IDENTIFIER:
            with_as[token.text.upper()] += 1
        previous = token
    return next((name for name, count in names.items() if count > with_as[name]), None)


def guard_readonly(sql: str, dialect: str | None) -> exp.Expression:
    """Parse *sql* and refuse anything but a single read-only query."""
    text = (sql or "").strip().rstrip(";").strip()
    if not text:
        raise SqlGuardError("Empty SQL.")
    if dialect is None or dialect in _EXECUTABLE_COMMENT_DIALECTS:
        refuse_executable_comments(text)
    try:
        tree = parse_one(text, dialect)
    except SqlGuardError:
        raise
    except Exception as exc:  # sqlglot.ParseError, TokenError
        raise SqlGuardError(
            f"Could not parse the SQL for dialect {dialect or 'generic'}: {str(exc).splitlines()[0]}"
        ) from exc

    if not isinstance(tree, (exp.Select, exp.SetOperation, exp.Subquery)):
        raise SqlGuardError(
            f"Only SELECT queries are allowed (got {type(tree).__name__.upper()})."
        )
    if keyword := _alias_without_as(tree, text, dialect):
        logger.info("sql guard refused a statement keyword used as an alias without AS (%s)", dialect or "generic")
        raise SqlGuardError(
            f"{keyword} follows the query without AS; some servers run it as a second statement. "
            "Write AS before an alias or quote the name."
        )
    tables: set[str] = set()
    if dialect == "oracle":
        if alias := _package_alias(tree):
            raise SqlGuardError(
                f"The alias {alias} is spelled like an Oracle package or system owner. Use another alias."
            )
        tables = _table_names(tree)
    for node in tree.walk():
        if isinstance(node, _FORBIDDEN_NODES):
            raise SqlGuardError(f"{type(node).__name__.upper()} is not allowed in a read-only query.")
        if isinstance(node, exp.Select) and node.args.get("into") is not None:
            raise SqlGuardError("SELECT … INTO creates a table and is not allowed.")
        if isinstance(node, exp.Func):
            _check_call(node, dialect)
        if _is_server_variable(node):
            logger.info("sql guard refused a server variable (%s)", dialect or "generic")
            raise SqlGuardError(f"Server and session variables are not allowed: {node.sql(dialect=dialect)[:60]}.")
        if dialect == "oracle" and isinstance(node, exp.Column) and (part := _package_column(node, tables)):
            raise SqlGuardError(f"Calls into {part}.* are not allowed.")
        if dialect == "oracle" and _is_sequence_reference(node):  # elsewhere t.nextval is just a column
            raise SqlGuardError("Sequence NEXTVAL/CURRVAL is not allowed in a read-only query.")
        if isinstance(node, exp.Lock) or (isinstance(node, exp.Select) and node.args.get("locks")):
            raise SqlGuardError("Row locking clauses (FOR UPDATE/SHARE) are not allowed.")
    return tree


# --------------------------------------------------------------------- lineage


@dataclass(frozen=True)
class PhysicalColumn:
    schema: str
    table: str
    column: str

    @property
    def table_key(self) -> tuple[str, str]:
        return (self.schema.casefold(), self.table.casefold())


@dataclass
class Analysis:
    tree: exp.Expression
    qualified: bool
    error: str | None = None
    tables: list[tuple[str, str]] = field(default_factory=list)
    columns: list[PhysicalColumn] = field(default_factory=list)
    joins: list[tuple[PhysicalColumn, PhysicalColumn, str]] = field(default_factory=list)
    string_filters: list[dict[str, Any]] = field(default_factory=list)
    numeric_filters: list[dict[str, Any]] = field(default_factory=list)
    aggregates: list[dict[str, Any]] = field(default_factory=list)


def _coarse_type(data_type: str | None) -> str:
    t = (data_type or "").lower()
    if any(k in t for k in ("int", "serial")):
        return "BIGINT"
    if any(k in t for k in ("real", "float", "double", "numeric", "decimal", "money", "number")):
        return "DOUBLE"
    if "bool" in t:
        return "BOOLEAN"
    if "timestamp" in t or "datetime" in t:
        return "TIMESTAMP"
    if t.startswith("date"):
        return "DATE"
    return "TEXT"


def schema_mapping(columns: Iterable[dict[str, Any]]) -> tuple[dict[str, Any], bool]:
    """Build a sqlglot schema mapping from catalog column rows.

    Returns ``(mapping, nested)`` where ``nested`` tells whether tables are
    keyed by schema (``{schema: {table: {col: type}}}``).
    """
    by_schema: dict[str, dict[str, dict[str, str]]] = {}
    for col in columns:
        by_schema.setdefault(col.get("schema_name") or "", {}).setdefault(col["table_name"], {})[
            col["name"]
        ] = _coarse_type(col.get("data_type"))
    if set(by_schema) == {""}:
        return by_schema[""], False
    if "" in by_schema:
        # Mixed: put schema-less tables under a placeholder schema.
        by_schema["main"] = {**by_schema.get("main", {}), **by_schema.pop("")}
    return by_schema, True


def _source_for(scope: Scope, column: exp.Column) -> Any:
    return scope.sources.get(column.table)


def _trace(scope: Scope, column: exp.Column, depth: int = 0) -> PhysicalColumn | None:
    """Follow a column through CTEs / derived tables down to a physical column."""
    if depth > 8:
        return None
    source = _source_for(scope, column)
    if isinstance(source, exp.Table):
        return PhysicalColumn(schema=source.db or "", table=source.name, column=column.name)
    if isinstance(source, Scope):
        if isinstance(source.expression, exp.SetOperation):
            # A union has no sources of its own; output column i is each branch's projection at
            # position i. Trace that position in every branch and keep the result only when all
            # branches resolve to the same physical column.
            branches = getattr(source, "set_operation_scopes", None) or source.union_scopes
            ordinal = _leaf_ordinal(branches[0], column.name) if branches else None
            resolved = {_trace_branch(branch, column, depth + 1, ordinal) for branch in branches}
            return resolved.pop() if len(resolved) == 1 else None
        return _trace_output(source, column, depth)
    return None


def _leaf_ordinal(scope: Scope, name: str) -> int | None:
    """Position of a union's output column *name*: its projection index in the leftmost leaf."""
    if isinstance(scope.expression, exp.SetOperation):
        branches = getattr(scope, "set_operation_scopes", None) or scope.union_scopes
        return _leaf_ordinal(branches[0], name) if branches else None
    for i, projection in enumerate(scope.expression.expressions):
        if projection.alias_or_name == name:
            return i
    return None


def _trace_branch(scope: Scope, column: exp.Column, depth: int, ordinal: int | None) -> PhysicalColumn | None:
    """Trace a union's output column (position *ordinal*) through one branch."""
    if isinstance(scope.expression, exp.SetOperation):
        branches = getattr(scope, "set_operation_scopes", None) or scope.union_scopes
        resolved = {_trace_branch(branch, column, depth + 1, ordinal) for branch in branches}
        return resolved.pop() if len(resolved) == 1 else None
    if ordinal is None or not isinstance(scope.expression, exp.Select) or ordinal >= len(scope.expression.expressions):
        return None
    projection = scope.expression.expressions[ordinal]
    inner = projection.this if isinstance(projection, exp.Alias) else projection
    return _trace(scope, inner, depth + 1) if isinstance(inner, exp.Column) else None


def _trace_output(scope: Scope, column: exp.Column, depth: int) -> PhysicalColumn | None:
    select = scope.expression
    if not isinstance(select, exp.Select):
        return None
    for projection in select.expressions:
        if projection.alias_or_name == column.name:
            inner = projection.this if isinstance(projection, exp.Alias) else projection
            if isinstance(inner, exp.Column):
                return _trace(scope, inner, depth + 1)
            return None
    return None


def _literal_value(node: exp.Expression) -> Any:
    if isinstance(node, exp.Literal):
        if node.is_string:
            return node.this
        try:
            return float(node.this) if any(c in node.this for c in ".eE") else int(node.this)
        except ValueError:
            return node.this
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and not node.this.is_string:
        value = _literal_value(node.this)
        return -value if isinstance(value, (int, float)) else None
    return None


def _column_side(node: exp.Expression) -> exp.Column | None:
    """The column inside ``col`` / ``LOWER(col)`` / ``TRIM(col)`` / ``CAST(col …)``."""
    while isinstance(node, (exp.Lower, exp.Upper, exp.Trim, exp.Cast, exp.Paren)):
        node = node.this
    return node if isinstance(node, exp.Column) else None


# Oracle pseudo-columns and niladic functions written without parentheses (SELECT USER FROM DUAL).
# sqlglot parses them as columns, which then fail to resolve against the catalog.
_ORACLE_PSEUDOCOLUMNS = frozenset(
    {"user", "uid", "rownum", "rowid", "level", "ora_rowscn", "systimestamp", "localtimestamp", "sessiontimezone", "dbtimezone"}
)


def _mark_oracle_pseudocolumns(tree: exp.Expression, columns: list[dict[str, Any]]) -> exp.Expression:
    """Turn unqualified Oracle pseudo-columns into plain variables, unless a catalog column has that name."""
    real = {c["name"].casefold() for c in columns}
    for col in list(tree.find_all(exp.Column)):
        name = col.name.casefold()
        if not col.table and name in _ORACLE_PSEUDOCOLUMNS and name not in real:
            col.replace(exp.Var(this=col.name))
    return tree


def analyze(sql_or_tree: str | exp.Expression, columns: list[dict[str, Any]], dialect: str | None) -> Analysis:
    """Qualify the query against the catalog and collect what validation needs."""
    tree = sqlglot.parse_one(sql_or_tree, read=dialect) if isinstance(sql_or_tree, str) else sql_or_tree
    mapping, nested = schema_mapping(columns)
    default_db = None
    if nested:
        schemas = {c.get("schema_name") or "" for c in columns}
        for candidate in ("public", "dbo", "main"):
            if candidate in schemas:
                default_db = candidate
                break
    analysis = Analysis(tree=tree, qualified=False)
    try:
        # sqlglot lowercases the catalog's names for a dialect that folds unquoted identifiers, and
        # then a correctly quoted "OrderDate" no longer resolves. For those dialects the catalog
        # keeps its exact spelling, as the database does.
        exact = (dialect or "").lower() in ("postgres", "redshift")
        working = tree.copy()
        if dialect == "oracle":
            working = _mark_oracle_pseudocolumns(working, columns)
        qualified = qualify(
            working,
            schema=MappingSchema(mapping, dialect=dialect, normalize=not exact),  
            dialect=dialect,
            db=default_db,
            validate_qualify_columns=True,
            quote_identifiers=False,
            identify=False,
        )
        analysis.tree = qualified
        analysis.qualified = True
    except Exception as exc:  # OptimizeError and friends
        analysis.error = str(exc).splitlines()[0]
        qualified = tree

    seen_tables: set[tuple[str, str]] = set()
    seen_cols: set[PhysicalColumn] = set()
    try:
        scopes = traverse_scope(qualified)
    except Exception as exc:
        analysis.error = analysis.error or str(exc).splitlines()[0]
        scopes = []

    for scope in scopes:
        for source in scope.sources.values():
            if isinstance(source, exp.Table):
                key = (source.db or "", source.name)
                if key not in seen_tables:
                    seen_tables.add(key)
                    analysis.tables.append(key)
        for column in scope.columns:
            phys = _trace(scope, column)
            if phys and phys not in seen_cols:
                seen_cols.add(phys)
                analysis.columns.append(phys)

        select = scope.expression
        if not isinstance(select, exp.Select):
            continue
        # Join predicates: col = col across two different physical tables.
        predicate_roots: list[tuple[exp.Expression, str]] = []
        for join in select.args.get("joins") or []:
            on = join.args.get("on")
            if on is not None:
                predicate_roots.append((on, "join"))
        where = select.args.get("where")
        if where is not None:
            predicate_roots.append((where.this, "where"))
        having = select.args.get("having")
        if having is not None:
            predicate_roots.append((having.this, "having"))

        for root, origin in predicate_roots:
            for node in root.find_all(exp.EQ, exp.NEQ, exp.In, exp.Like, exp.ILike, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between):
                if isinstance(node, exp.EQ) and isinstance(node.left, exp.Column) and isinstance(node.right, exp.Column):
                    a, b = _trace(scope, node.left), _trace(scope, node.right)
                    if a and b and a.table_key != b.table_key:
                        analysis.joins.append((a, b, origin))
                    continue
                if isinstance(node, (exp.EQ, exp.NEQ, exp.Like, exp.ILike, exp.In)):
                    entry = _literal_filter(scope, node, dialect)
                    if entry is None:
                        continue
                    if all(isinstance(v, str) for v in entry["values"]):
                        analysis.string_filters.append(entry)
                    elif isinstance(node, (exp.EQ, exp.NEQ, exp.In)):
                        analysis.numeric_filters.append(entry)
                    continue
                if isinstance(node, exp.Between):
                    col = _column_side(node.this)
                    low, high = _literal_value(node.args.get("low")), _literal_value(node.args.get("high"))
                    if col is not None and isinstance(low, (int, float)) and isinstance(high, (int, float)):
                        phys = _trace(scope, col)
                        if phys:
                            analysis.numeric_filters.append({"column": phys, "op": "BETWEEN", "values": [low, high], "sql": node.sql(dialect=dialect)})
                    continue
                # GT / GTE / LT / LTE
                col = _column_side(node.left)
                value = _literal_value(node.right)
                if col is None:
                    col = _column_side(node.right)
                    value = _literal_value(node.left)
                if col is not None and isinstance(value, (int, float)) and not isinstance(value, bool):
                    phys = _trace(scope, col)
                    if phys:
                        analysis.numeric_filters.append({"column": phys, "op": type(node).__name__.upper(), "values": [value], "sql": node.sql(dialect=dialect)})

        # A comparison in the select list (SUM(col = 'x'), COUNT(CASE WHEN col = 'x' THEN 1 END))
        # picks rows just as WHERE does, so its string literals are checked against stored values
        # too. Column-to-column comparisons there are not joins.
        for projection in select.expressions:
            for node in projection.find_all(exp.EQ, exp.NEQ, exp.Like, exp.ILike, exp.In):
                if node.find_ancestor(exp.Select) is not select:
                    continue
                entry = _literal_filter(scope, node, dialect)
                if entry is not None and all(isinstance(v, str) for v in entry["values"]):
                    analysis.string_filters.append(entry)

        group_tables = _group_tables(scope, select)
        group_columns = _group_columns(scope, select)
        pinned = _pinned_columns(scope, select)
        for agg in select.find_all(exp.Sum, exp.Avg, exp.Count):
            if agg.find_ancestor(exp.Select) is not select:
                continue
            arg = agg.this
            if isinstance(arg, exp.Distinct):
                distinct = True
                arg = arg.expressions[0] if arg.expressions else None
            else:
                distinct = False
            cols = [] if arg is None else list(arg.find_all(exp.Column))
            physical = [p for p in (_trace(scope, c) for c in cols) if p]
            # Columns that only decide whether a row counts (CASE WHEN / IIF conditions) are not
            # aggregated themselves: SUM(CASE WHEN orders.day < x THEN lines.total END) sums lines.total.
            in_condition = {id(c) for cond in ([] if arg is None else arg.find_all(exp.If)) for c in cond.this.find_all(exp.Column)}
            values = [p for p in (_trace(scope, c) for c in cols if id(c) not in in_condition) if p]
            analysis.aggregates.append(
                {
                    "function": type(agg).__name__.upper(),
                    "distinct": distinct,
                    "columns": physical,
                    "value_columns": values,
                    "sql": agg.sql(dialect=dialect),
                    "scope_tables": [
                        (s.db or "", s.name) for s in scope.sources.values() if isinstance(s, exp.Table)
                    ],
                    "group_tables": group_tables,
                    "group_columns": group_columns,
                    "pinned": pinned,
                    "node": agg,
                }
            )
    return analysis


def _literal_filter(scope: Scope, node: exp.Expression, dialect: str | None) -> dict[str, Any] | None:
    """``col = 'x'`` / ``col LIKE 'x%'`` / ``col IN ('a', 'b')`` as a filter entry, or None."""
    if isinstance(node, exp.In):
        col = _column_side(node.this)
        values = [_literal_value(v) for v in node.expressions]
        if col is None or not values or any(v is None for v in values):
            return None
        op = "IN"
    else:
        col = _column_side(node.left) or _column_side(node.right)
        lit = node.right if _column_side(node.left) else node.left
        value = _literal_value(lit)
        if col is None or value is None:
            return None
        values, op = [value], type(node).__name__.upper()
    phys = _trace(scope, col)
    if phys is None:
        return None
    negated = bool(isinstance(node.parent, exp.Not) or node.args.get("negate"))
    return {"column": phys, "op": op, "values": values, "sql": node.sql(dialect=dialect), "negated": negated}


def _conjuncts(node: exp.Expression) -> list[exp.Expression]:
    """The top-level AND terms of a condition; anything under OR / NOT stays one term."""
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return _conjuncts(node.left) + _conjuncts(node.right)
    return [node]


def _pinned_literals(scope: Scope, select: exp.Select) -> dict[PhysicalColumn, Any]:
    """Columns that this scope's top-level AND conjuncts fix to one literal, with that literal.

    Only a WHERE or inner-JOIN ON conjunct of the form ``col = literal`` or ``col IN (literal)``
    counts. A condition under OR or NOT, on a function of the column, a range or a list does not
    fix it, and neither does a pin in another scope (a subquery fixing its own rows).
    """
    roots = [
        j.args["on"] for j in select.args.get("joins") or []
        if j.args.get("on") is not None and (j.side or "").upper() not in ("LEFT", "RIGHT", "FULL")
    ]
    where = select.args.get("where")
    if where is not None:
        roots.append(where.this)
    out: dict[PhysicalColumn, Any] = {}
    for root in roots:
        for term in _conjuncts(root):
            col: exp.Column | None = None
            value: Any = None
            if isinstance(term, exp.EQ):
                for side, other in ((term.left, term.right), (term.right, term.left)):
                    if isinstance(side, exp.Column):
                        value = _literal_value(other)
                        if value is not None:
                            col = side
                            break
            elif (
                isinstance(term, exp.In)
                and isinstance(term.this, exp.Column)
                and not term.args.get("query")
                and len(term.expressions) == 1
            ):
                value = _literal_value(term.expressions[0])
                if value is not None:
                    col = term.this
            if col is None or value is None or isinstance(value, bool):
                continue
            if not isinstance(scope.sources.get(col.table), exp.Table):
                continue
            phys = _trace(scope, col)
            if phys is not None:
                out[phys] = value
    return out


def pinned_literal_scopes(tree: exp.Expression) -> list[dict[PhysicalColumn, Any]]:
    """The pinned literals of each SELECT scope of *tree* (see :func:`_pinned_literals`)."""
    try:
        scopes = traverse_scope(tree)
    except Exception:  # noqa: BLE001
        return []
    out: list[dict[PhysicalColumn, Any]] = []
    for scope in scopes:
        select = scope.expression
        if isinstance(select, exp.Select):
            values = _pinned_literals(scope, select)
            if values:
                out.append(values)
    return out


def _pinned_columns(scope: Scope, select: exp.Select) -> list[PhysicalColumn]:
    """Columns of a table read directly in this scope that a WHERE or JOIN ON condition fixes to
    one value: ``col = 1`` or ``col IN (1)``. Ranges, longer IN lists, BETWEEN and conditions under
    OR or NOT do not fix a column, nor does a function of it (``LOWER(col) = 'x'`` matches
    several spellings)."""
    roots = [j.args["on"] for j in select.args.get("joins") or [] if j.args.get("on") is not None]
    where = select.args.get("where")
    if where is not None:
        roots.append(where.this)
    out: list[PhysicalColumn] = []
    for root in roots:
        for term in _conjuncts(root):
            col: Any = None
            if isinstance(term, exp.EQ):
                for side, other in ((term.left, term.right), (term.right, term.left)):
                    if isinstance(side, exp.Column) and _literal_value(other) is not None:
                        col = side
                        break
            elif (
                isinstance(term, exp.In)
                and isinstance(term.this, exp.Column)
                and not term.args.get("query")
                and len(term.expressions) == 1
                and _literal_value(term.expressions[0]) is not None
            ):
                col = term.this
            if col is None or not isinstance(scope.sources.get(col.table), exp.Table):
                continue
            phys = _trace(scope, col)
            if phys and phys not in out:
                out.append(phys)
    return out


def _group_columns(scope: Scope, select: exp.Select) -> list[PhysicalColumn]:
    """Stored columns the GROUP BY names directly (a bare column, or a select-list position of one)."""
    group = select.args.get("group")
    out: list[PhysicalColumn] = []
    for item in group.expressions if group is not None else []:
        if isinstance(item, exp.Literal) and not item.is_string and item.this.isdigit():
            idx = int(item.this) - 1
            item = select.expressions[idx] if 0 <= idx < len(select.expressions) else item
        item = item.this if isinstance(item, exp.Alias) else item
        if isinstance(item, exp.Column) and (phys := _trace(scope, item)) and phys not in out:
            out.append(phys)
    return out


def _group_tables(scope: Scope, select: exp.Select) -> list[tuple[str, str]]:
    """Physical tables whose columns the GROUP BY uses (``GROUP BY 1`` points into the select list)."""
    group = select.args.get("group")
    if group is None:
        return []
    out: list[tuple[str, str]] = []
    for item in group.expressions:
        if isinstance(item, exp.Literal) and not item.is_string and item.this.isdigit():
            idx = int(item.this) - 1
            item = select.expressions[idx] if 0 <= idx < len(select.expressions) else item
        for col in item.find_all(exp.Column):
            phys = _trace(scope, col)
            if phys and (phys.schema, phys.table) not in out:
                out.append((phys.schema, phys.table))
    return out


# ------------------------------------------------------------ expression mining
# Port of Auto Ontology's ``_extract_expressions`` (sql_attribute_suggester.py,
# Apache-2.0, NVIDIA): candidate reusable expressions found in executed SQL.

_BARE_KEYWORDS = frozenset({"count(*)", "count(1)", "1 = 1", "true", "false"})


def extract_expressions(sql_text: str, dialect: str | None) -> list[str]:
    try:
        ast = sqlglot.parse_one(sql_text, read=dialect, error_level=ErrorLevel.IGNORE)
    except Exception:
        return []
    if ast is None:
        return []

    seen: set[str] = set()
    results: list[str] = []
    cmp_types = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.In, exp.Between, exp.Like, exp.Is)

    def _is_pure_fk_eq(node: exp.Expression) -> bool:
        return isinstance(node, exp.EQ) and isinstance(node.left, exp.Column) and isinstance(node.right, exp.Column)

    def _add(node: exp.Expression) -> None:
        text = node.sql(dialect=dialect).strip()
        key = text.lower()
        if len(text) < 5 or key in seen:
            return
        if isinstance(node, (exp.Column, exp.Star, exp.Literal)):
            return
        if key in _BARE_KEYWORDS or _is_pure_fk_eq(node):
            return
        seen.add(key)
        results.append(text)

    where = ast.find(exp.Where)
    if where:
        for node in where.walk():
            if isinstance(node, cmp_types):
                _add(node)
    for node in ast.walk():
        if isinstance(node, (exp.AggFunc, exp.Anonymous, exp.Case)):
            _add(node)
    having = ast.find(exp.Having)
    if having and having.this:
        _add(having.this)
    for join in ast.find_all(exp.Join):
        on = join.args.get("on")
        if on:
            _add(on)
            for node in on.walk():
                if isinstance(node, cmp_types):
                    _add(node)
    for set_op in ast.find_all(exp.Union, exp.Intersect, exp.Except):
        _add(set_op)
        for branch in (set_op.left, set_op.right):
            if branch is not None:
                _add(branch)
    return results


def transpile(sql: str, dialect: str | None) -> str:
    """Translate neutral (postgres-style) probe SQL into the target dialect."""
    if not dialect or dialect == "postgres":
        return sql
    return sqlglot.transpile(sql, read="postgres", write=dialect)[0]


def normalize_sql(sql: str) -> str:
    return re.sub(r"\s+", " ", sql or "").strip().rstrip(";").casefold()


# ------------------------------------------------------------- PII literals
# What the query log and the example queries store: the SQL with every literal compared with a
# PII column replaced by "?".

UNREADABLE_SQL = "[pii] unreadable SQL"
_LITERALS = (exp.Literal, exp.National, exp.RawString, exp.HexString, exp.BitString, exp.ByteString, exp.UnicodeString)
# Where the climb from a column to the comparison around it stops.
_CLAUSES = (exp.Where, exp.Having, exp.Qualify, exp.Join, exp.From, exp.Order, exp.Group, exp.CTE, exp.Connector)


@dataclass
class MaskedSql:
    sql: str
    columns: list[str] = field(default_factory=list)  # the PII columns the replaced literals were compared with
    values: list[str] = field(default_factory=list)  # the replaced literals, to mask in the texts around the SQL


def mask_text(text: str | None, values: Iterable[str]) -> str | None:
    """*text* with each of *values* (a LIKE pattern by its parts) replaced by "[pii]".

    Values under 3 characters are left: they would match all over the text.
    """
    parts = {part.strip() for value in values for part in value.split("%")}
    for part in sorted((p for p in parts if len(p) >= 3), key=len, reverse=True):
        if text:
            text = re.sub(re.escape(part), "[pii]", text, flags=re.IGNORECASE)
    return text


def mask_pii_literals(
    sql: str,
    columns: list[dict[str, Any]],
    dialect: str | None,
    pick: Callable[[exp.Expression], exp.Expression] | None = None,
    pretty: bool = False,
) -> MaskedSql:
    """Replace the literals *sql* compares with a PII column of the catalog by "?".

    SQL that compares none is returned as written; masked SQL is written again without its
    comments. When the columns cannot be resolved, every literal goes. *pick* chooses the part
    of the masked tree to write, when *sql* is a wrapper around it.
    """
    pii = [c for c in columns if c.get("pii")]
    if not pii:
        return MaskedSql(sql)
    labels = {f"{c['table_name']}.{c['name']}" for c in pii}
    words = {str(c[key]) for c in pii for key in ("table_name", "name")}
    mentions = any(re.search(rf"(?<![^\W_]){re.escape(w)}(?![^\W_])", sql, re.IGNORECASE) for w in words)
    try:
        tree = parse_one(sql, dialect)
    except Exception:  # noqa: BLE001
        if not mentions:
            return MaskedSql(sql)
        return MaskedSql(UNREADABLE_SQL, sorted(labels), re.findall(r"'((?:[^']|'')+)'", sql))
    if dialect == "sqlite":
        _quoted_strings(tree, columns)
    literals = [n for n in tree.walk() if isinstance(n, _LITERALS) and not n.find_ancestor(exp.DataType)]
    for i, node in enumerate(literals):
        node.meta["pii_n"] = i
    try:
        analysis = analyze(tree, columns, dialect)
        found = _compared_literals(analysis.tree, columns) if analysis.qualified else None
    except Exception:  # noqa: BLE001
        found = None
    if found is None:
        found = ({i for i in range(len(literals))}, labels) if mentions else (set(), set())
    masked, used = found
    if not masked:
        return MaskedSql(sql)
    values = []
    for i in sorted(masked):
        values.append(str(literals[i].this))
        literals[i].replace(exp.var("?"))
    out = pick(tree) if pick else tree
    return MaskedSql(out.sql(dialect=dialect, comments=False, pretty=pretty), sorted(used), values)


def _table_refs(tree: exp.Expression) -> list[tuple[str, str]]:
    """The (schema, name) of every table or view *tree* reads; references to its own CTEs are left out."""
    ctes = list(tree.find_all(exp.CTE))

    def is_cte(table: exp.Table) -> bool:
        if table.db:
            return False
        around = [table]
        while around[-1].parent is not None:
            around.append(around[-1].parent)
        inside = {id(node) for node in around}
        # Visible from where its WITH is; inside its own body the name is the real table, unless recursive.
        return any(
            cte.alias.casefold() == table.name.casefold() and id(cte.parent.parent) in inside
            and (id(cte) not in inside or bool(cte.parent.args.get("recursive")))
            for cte in ctes
        )

    return [(t.db, t.name) for t in tree.find_all(exp.Table) if not is_cte(t)]


def view_sources(definition: str | None, dialect: str | None) -> list[tuple[str, str]] | None:
    """The tables and views a view reads, from its definition; None when that cannot be told."""
    try:
        tree = parse_one(definition or "", dialect)
        query = tree.expression if isinstance(tree, exp.Create) else tree
        return sorted(set(_table_refs(query))) if isinstance(query, exp.Query) else None
    except Exception:  # noqa: BLE001
        return None


def _by_name(tables: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    found: dict[str, list[dict[str, Any]]] = {}
    for t in tables:
        found.setdefault(t["name"].casefold(), []).append(t)
    return found


def _pii_refs(refs: Iterable[tuple[str, str]], by_name: dict[str, list[dict[str, Any]]], tainted: set[Any]) -> list[str]:
    """Those of *refs* that name a *tainted* table, or nothing in the catalog."""
    found = set()
    for db, name in refs:
        hits = [
            t for t in by_name.get(name.casefold(), [])
            if not db or not t.get("schema_name") or t["schema_name"].casefold() == db.casefold()
        ]
        if not hits or any(t["id"] in tainted for t in hits):
            found.add(f"{db}.{name}" if db else name)
    return sorted(found)


def pii_tables(tables: list[dict[str, Any]], pii: set[Any]) -> set[Any]:
    """The ids of the *tables* whose rows can hold PII: those in *pii* (they have a tagged column) and
    the views over them. A view that cannot be traced counts too: one whose sources are unknown, or
    name something no longer in the catalog.
    """
    by_name = _by_name(tables)
    tainted = {t["id"] for t in tables if t["id"] in pii}
    # Views of views: until no more turn out to read PII.
    views = [t for t in tables if t.get("table_type") == "view"]
    while True:
        more = {
            v["id"] for v in views
            if v["id"] not in tainted and (v.get("view_sources") is None or _pii_refs(v["view_sources"], by_name, tainted))
        }
        if not more:
            return tainted
        tainted |= more


def inherited_pii(
    tables: list[dict[str, Any]], columns: list[dict[str, Any]], own: set[Any], excluded: Iterable[Any] = (),
    outside: Callable[[str, str, str], bool | None] | None = None,
) -> dict[Any, list[str]]:
    """The view columns that hand out PII, by column id, each with the tagged columns its values come from.

    *own* holds the ids of the *columns* tagged in their own right, *excluded* those a pattern keeps
    untagged. A view column inherits from the tagged columns its view's lineage names (see
    view_lineage), through views of views. One that cannot be traced inherits from every source of
    its view that can hold PII (see pii_tables), written "users.*".

    *outside* tells whether a (schema, table, column) the catalog lacks holds PII, from its name
    alone: a column of a table outside the catalog, or one a cataloged table has gained since it was
    read. Without it such a source is untraced, as is a column of a cataloged table it does not tag.
    A column a cataloged view has gained is judged by its name too: True is the source, False (a
    pattern keeps it untagged) hands out nothing, and None follows the view's lineage. So is a column
    of a view the catalog lacks that the lineage passes through (see traced_lineage).
    """
    # A value that is not what the scan wrote reads as unknown.
    tables = [{**t, "view_sources": t["view_sources"] if isinstance(t.get("view_sources"), list) else None} for t in tables]
    views = [t for t in tables if t.get("table_type") == "view"]
    if not views or (not own and outside is None):
        return {}
    excluded = set(excluded)
    of_table: dict[Any, list[dict[str, Any]]] = {}
    named: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for c in columns:
        of_table.setdefault(c["table_id"], []).append(c)
        named.setdefault((c["table_name"].casefold(), c["name"].casefold()), []).append(c)
    by_name = _by_name(tables)
    tainted = pii_tables(tables, {c["table_id"] for c in columns if c["id"] in own})
    origins: dict[Any, set[str]] = {}

    def label(c: dict[str, Any]) -> str:
        return ".".join(part for part in (c.get("schema_name"), c["table_name"], c["name"]) if part)

    def cataloged(db: str, table: str) -> list[dict[str, Any]]:
        return [
            t for t in by_name.get(table.casefold(), [])
            if not db or not t.get("schema_name") or t["schema_name"].casefold() == db.casefold()
        ]

    def gained(sources: list[dict[str, Any]], name: str, schema: str, depth: int) -> set[str] | None:
        """traced for a column *name* that the catalog's *sources* lack: they have changed since."""
        found: set[str] = set()
        told = True
        for t in sources:
            place = t.get("schema_name") or schema
            if t.get("table_type") != "view":
                # A name that tells nothing can be a tagged column renamed: left untraced.
                if outside is not None and outside(place, t["name"], name):
                    found.add(".".join(part for part in (place, t["name"], name) if part))
                else:
                    told = False
                continue
            decision = None if outside is None else outside(place, t["name"], name)
            if decision is not None:
                if decision:
                    found.add(".".join(part for part in (place, t["name"], name) if part))
                continue
            lineage = t.get("view_lineage")
            refs = next(
                (v for k, v in lineage.items() if k.casefold() == name.casefold()), None
            ) if isinstance(lineage, dict) else None
            deeper = None if refs is None or depth >= 8 else traced(refs, t.get("schema_name") or "", depth + 1)
            if deeper is None:
                told = False
            else:
                found |= deeper
        return found if found or told else None

    def traced(refs: list[list[Any]], schema: str, depth: int = 0) -> set[str] | None:
        """The tagged columns that feed *refs* of a view in *schema*; None when one of them cannot be told."""
        found: set[str] = set()
        for ref in refs:
            if not isinstance(ref, list) or len(ref) not in (3, 4):
                raise ValueError("not a source of a view column")
            db, table, name, *through = ref
            # Unqualified, it is read from the schema of the view.
            place = db or schema
            # Through a view the catalog lacked. A table of its name in the catalog is what it was before
            # it became that view; a view of its name was cataloged since, and is read like any other.
            if through and not any(t.get("table_type") == "view" for t in cataloged(db, table)):
                decision = None if outside is None else outside(place, table, name)
                if decision:
                    found.add(".".join(part for part in (place, table, name) if part))
                elif decision is None:
                    more = traced(through[0], place, depth)
                    if more is None:
                        return None
                    found |= more
                continue
            hits = [
                c for c in named.get((table.casefold(), name.casefold()), [])
                if not db or not c.get("schema_name") or c["schema_name"].casefold() == db.casefold()
            ]
            if not hits:
                sources = cataloged(db, table)
                if sources:
                    more = gained(sources, name, schema, depth)
                    if more is None:
                        return None
                    found |= more
                elif outside is None:
                    return None
                elif outside(place, table, name):
                    found.add(".".join(part for part in (place, table, name) if part))
            for c in hits:
                found |= {label(c)} if c["id"] in own else origins.get(c["id"], set())
        return found

    def untraced(view: dict[str, Any]) -> set[str]:
        if view["id"] not in tainted:
            return set()
        if view.get("view_sources") is None:
            return {"unknown sources"}
        return {f"{name}.*" for name in _pii_refs(view["view_sources"], by_name, tainted)}

    # Views of views: until no column inherits anything more.
    while True:
        grew = False
        for view in views:
            lineage = view.get("view_lineage")
            for c in of_table.get(view["id"], []):
                if c["id"] in own or c["id"] in excluded:
                    continue
                refs = lineage.get(c["name"]) if isinstance(lineage, dict) else None
                try:
                    found = None if refs is None else traced(refs, view.get("schema_name") or "")
                except (AttributeError, TypeError, ValueError):
                    found = None
                if found is None:
                    found = untraced(view)
                if not found <= origins.get(c["id"], set()):
                    origins.setdefault(c["id"], set()).update(found)
                    grew = True
        if not grew:
            return {column: sorted(found) for column, found in origins.items()}


def pii_reads(sql: str, tables: list[dict[str, Any]], columns: list[dict[str, Any]], dialect: str | None) -> list[str]:
    """What *sql* reads that can put PII into its database error.

    A database can quote any value of a row it was reading, a column computed from a tagged one
    included, so every table with a PII column counts, and so does a view over one. What cannot
    be traced counts too: SQL that does not parse, a view whose sources are unknown, and a name
    no longer in the catalog.
    """
    pii = {c.get("table_id") for c in columns if c.get("pii")}
    if not pii:
        return []
    try:
        refs = _table_refs(parse_one(sql, dialect))
    except Exception:  # noqa: BLE001
        return ["unreadable SQL"]
    return _pii_refs(refs, _by_name(tables), pii_tables(tables, pii))


def mask_pii_code(
    code: str, columns: list[dict[str, Any]], dialect: str | None, table: tuple[str | None, str] | None = None
) -> MaskedSql:
    """mask_pii_literals for one stored piece of SQL: a statement, or a fragment read over *table*.

    A fragment without a *table* is read over the tables it names and one that has the PII column
    it names. Code that compares no PII literal, or does not parse, is returned as written.
    """
    words = {w.casefold() for w in re.findall(r"\w+", code)}
    named = [c for c in columns if c.get("pii") and str(c["name"]).casefold() in words]
    if not named:
        return MaskedSql(code)
    lead = re.match(r"\s*(?:(?:where|and|or|having)\b)?\s*", code, re.IGNORECASE).group()
    body = code[len(lead) :].rstrip()
    tail = code[len(lead) + len(body) :]
    try:
        tree = parse_one(body, dialect)
    except Exception:  # noqa: BLE001
        return MaskedSql(code)
    pretty = "\n" in body
    if not isinstance(tree, (exp.Condition, exp.Alias)):
        found = mask_pii_literals(body, columns, dialect, pretty=pretty)
    else:
        if table:
            tables = [table]
        else:
            qualifiers = {c.table.casefold() for c in tree.find_all(exp.Column) if c.table}
            hit = next((c for c in named if c["table_name"].casefold() in qualifiers), named[0])
            tables = [(hit.get("schema_name"), hit["table_name"])]
            for c in columns:
                key = (c.get("schema_name"), c["table_name"])
                if c["table_name"].casefold() in qualifiers - {t.casefold() for _, t in tables}:
                    tables.append(key)
        sources = ", ".join(
            exp.table_(exp.to_identifier(name, quoted=True), db=exp.to_identifier(schema, quoted=True) if schema else None)
            .as_(name)
            .sql(dialect=dialect)
            for schema, name in tables
        )
        wrapped = f"SELECT (\n{body}\n) AS aoq FROM {sources}"
        found = mask_pii_literals(wrapped, columns, dialect, pick=lambda t: t.selects[0].this.this, pretty=pretty)
    if not found.values or found.sql == UNREADABLE_SQL:
        return MaskedSql(code)
    return MaskedSql(lead + found.sql + tail, found.columns, found.values)


def _value_columns(node: exp.Expression) -> Iterator[exp.Column]:
    """The columns whose values can come out of *node*: not those it only counts, tests or sorts by."""
    if isinstance(node, exp.Column):
        yield node
        return
    if isinstance(node, (exp.Count, exp.CountIf, exp.ApproxDistinct, exp.Predicate, exp.Where, exp.Ordered)):
        return
    if isinstance(node, exp.Select):
        children = node.expressions
    elif isinstance(node, exp.Case):
        children = [*(i.args.get("true") for i in node.args.get("ifs") or []), node.args.get("default")]
    elif isinstance(node, exp.If):
        children = [node.args.get("true"), node.args.get("false")]
    elif isinstance(node, (exp.Nullif, exp.Window)):
        children = [node.this]
    else:
        children = node.iter_expressions()
    for child in list(children):
        if child is not None:
            yield from _value_columns(child)


def pii_outputs(
    expression: str, columns: list[dict[str, Any]], dialect: str | None, table: tuple[str | None, str]
) -> list[str]:
    """The PII columns whose values the fragment *expression*, read over *table*, can return.

    When it cannot be resolved, every PII column it names counts.
    """
    words = {w.casefold() for w in re.findall(r"\w+", expression)}
    named = sorted({f"{c['table_name']}.{c['name']}" for c in columns if c.get("pii") and str(c["name"]).casefold() in words})
    schema, name = table

    def identifier(part: str, quote: bool) -> exp.Identifier:
        # Oracle and Snowflake fold an unquoted name, so a quoted "users" would match no column there.
        return exp.to_identifier(part, quoted=quote or not re.fullmatch(r"[a-z_][a-z0-9_]*", part))

    for quote in (False, True):  # the second try is for a name that is a reserved word
        source = exp.table_(identifier(name, quote), db=identifier(schema, quote) if schema else None)
        try:
            tree = parse_one(f"SELECT (\n{expression}\n) AS aoq FROM {source.as_(identifier(name, quote)).sql(dialect=dialect)}", dialect)
            if dialect == "sqlite":
                _quoted_strings(tree, columns)
            analysis = analyze(tree, columns, dialect)
            if not analysis.qualified:
                continue
            sources = _pii_lineage(analysis.tree, columns, _value_columns)
            projection = analysis.tree.selects[0]
            # A whole row (users::text, to_json(users)) holds every column of its table.
            if any(isinstance(n, (exp.Star, exp.TableColumn)) and not n.find_ancestor(exp.Count) for n in projection.walk()):
                return sorted({f"{c['table_name']}.{c['name']}" for c in columns if c.get("pii")})
            return sorted(set().union(*(sources(c) for c in _value_columns(projection))))
        except Exception:  # noqa: BLE001
            continue
    return named


# Fenced blocks, then inline code spans.
_MARKDOWN_CODE = re.compile(
    r"(?ms)(?P<open>^[ \t]*(?P<fence>`{3,}|~{3,})[^\n]*\n)(?P<block>.*?)(?P<close>\n[ \t]*(?P=fence)|\Z)"
    r"|(?<!`)`(?!`)(?P<span>[^`\n]+)`(?!`)"
)


def mask_pii_markdown(text: str, catalogs: list[tuple[list[dict[str, Any]], str | None]]) -> MaskedSql:
    """Mask the PII literals compared in the code blocks and spans of markdown *text*.

    Prose names no datasource, so each piece of code is read against every catalog in *catalogs*.
    """
    used: set[str] = set()
    values: list[str] = []

    def statement(code: str) -> str:
        for columns, dialect in catalogs:
            found = mask_pii_code(code, columns, dialect)
            used.update(found.columns)
            values.extend(found.values)
            code = found.sql
        return code

    def code_of(code: str) -> str:
        try:
            cuts = [t.start for t in sqlglot.tokenize(code) if t.token_type == TokenType.SEMICOLON]
        except Exception:  # noqa: BLE001
            cuts = []
        pieces = [code[a:b] for a, b in zip([0, *(c + 1 for c in cuts)], [*cuts, len(code)])]
        return ";".join(statement(p) if p.strip() else p for p in pieces)

    def replace(m: re.Match[str]) -> str:
        if m.group("span") is not None:
            return f"`{code_of(m.group('span'))}`"
        return m.group("open") + code_of(m.group("block")) + m.group("close")

    masked = _MARKDOWN_CODE.sub(replace, text)
    return MaskedSql(masked, sorted(used), values)


def _quoted_strings(tree: exp.Expression, columns: list[dict[str, Any]]) -> None:
    """SQLite reads "x" as the string 'x' when nothing is named x. Turn those into literals."""
    names = {c["name"].casefold() for c in columns}
    names |= {i.name.casefold() for a in tree.find_all(exp.Alias, exp.TableAlias) for i in a.find_all(exp.Identifier)}
    for col in list(tree.find_all(exp.Column)):
        if not col.table and isinstance(col.this, exp.Identifier) and col.this.quoted and col.name.casefold() not in names:
            col.replace(exp.Literal.string(col.name))


# A column's source: (schema, table, column), or (None, None, column) where the trace ends in something unknown.
_Ref = tuple[str | None, str | None, str]


def _column_lineage(
    tree: exp.Expression, reads: Callable[[exp.Expression], Iterable[exp.Column]]
) -> tuple[Callable[[exp.Column], set[_Ref]], Callable[[int], set[_Ref]]]:
    """The table columns that feed a column of a qualified *tree*, and those that feed its nth output
    column; *reads* picks what a projection takes from it."""
    scopes = {id(scope.expression): scope for scope in traverse_scope(tree)}

    def scope_of(node: exp.Expression) -> Scope | None:
        while node is not None and id(node) not in scopes:
            node = node.parent
        return None if node is None else scopes[id(node)]

    def sources(column: exp.Column, depth: int = 0) -> set[_Ref]:
        """What feeds *column*, through CTEs, derived tables and unions."""
        scope = scope_of(column)
        while scope is not None and column.table not in scope.sources:
            scope = scope.parent
        source = None if scope is None else scope.sources[column.table]
        if isinstance(source, exp.Table):
            return {(source.db, source.name, column.name)}
        if isinstance(source, Scope) and depth <= 8:
            return outputs(source, column.name, None, depth + 1)
        return {(None, None, column.name)}

    def outputs(scope: Scope, name: str, ordinal: int | None, depth: int) -> set[_Ref]:
        if isinstance(scope.expression, exp.SetOperation):
            branches = getattr(scope, "set_operation_scopes", None) or scope.union_scopes
            if ordinal is None:
                ordinal = _leaf_ordinal(branches[0], name)
            return set().union(*(outputs(b, name, ordinal, depth) for b in branches))
        projections = scope.expression.expressions if isinstance(scope.expression, exp.Select) else []
        if ordinal is None:
            picked = [p for p in projections if p.alias_or_name.casefold() == name.casefold()]
        else:
            picked = projections[ordinal : ordinal + 1]
        if not picked:
            return {(None, None, name)}
        return set().union(*(sources(c, depth) for p in picked for c in reads(p)))

    def output(ordinal: int) -> set[_Ref]:
        root = scopes.get(id(tree))
        return {(None, None, "")} if root is None else outputs(root, "", ordinal, 0)

    return sources, output


def _pii_ref_matcher(columns: list[dict[str, Any]]) -> Callable[[_Ref], set[str]]:
    by_table: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for c in columns:
        by_table.setdefault((c["table_name"].casefold(), c["name"].casefold()), []).append(c)

    def label(c: dict[str, Any]) -> str:
        return f"{c['table_name']}.{c['name']}"

    def by_name(name: str) -> set[str]:
        return {label(c) for c in columns if c.get("pii") and c["name"].casefold() == name.casefold()}

    def tagged(ref: _Ref) -> set[str]:
        db, table, name = ref
        hits = [] if table is None else by_table.get((table.casefold(), name.casefold()), [])
        hits = [c for c in hits if not db or (c.get("schema_name") or "").casefold() == db.casefold()] or hits
        # What is not a column of the catalog counts as every PII column of its name.
        return {label(c) for c in hits if c.get("pii")} if hits else by_name(name)

    return tagged


def _pii_lineage(
    tree: exp.Expression, columns: list[dict[str, Any]], reads: Callable[[exp.Expression], Iterable[exp.Column]]
) -> Callable[[exp.Column], set[str]]:
    """The PII columns that feed a column of a qualified *tree*; *reads* picks what a projection takes from it."""
    sources, _ = _column_lineage(tree, reads)
    tagged = _pii_ref_matcher(columns)
    return lambda column: set().union(*(tagged(ref) for ref in sources(column)))


def pii_select_indices(
    sql: str,
    columns: list[dict[str, Any]],
    dialect: str | None,
    result_columns: list[str],
) -> set[int]:
    """Return 0-based indices of *result_columns* whose values come from PII columns,
    tracing through CTEs, subqueries, aliases, and set operations."""
    tagged_names = {c["name"].casefold() for c in columns if c.get("pii")}
    if not tagged_names:
        return set()
    indices: set[int] = set()
    qualified = False
    try:
        tree = parse_one(sql, dialect)
        if dialect == "sqlite":
            _quoted_strings(tree, columns)
        analysis = analyze(tree, columns, dialect)
        if analysis.qualified:
            qualified = True
            _, output = _column_lineage(analysis.tree, _value_columns)
            tagged = _pii_ref_matcher(columns)
            selects = analysis.tree.selects if isinstance(analysis.tree, (exp.Select, exp.SetOperation)) else []
            for idx in range(len(result_columns)):
                if any(tagged(ref) for ref in output(idx)):
                    indices.add(idx)
                    continue
                if idx < len(selects) and any(
                    isinstance(n, (exp.Star, exp.TableColumn)) and not n.find_ancestor(exp.Count)
                    for n in selects[idx].walk()
                ):
                    indices.add(idx)
    except Exception:  # noqa: BLE001
        pass

    if not qualified:
        try:
            raw_tree = parse_one(sql, dialect)
            select = raw_tree if isinstance(raw_tree, exp.Select) else raw_tree.find(exp.Select)
            if select is not None:
                for idx, proj in enumerate(select.expressions):
                    if idx >= len(result_columns):
                        break
                    if isinstance(proj, exp.Star):
                        continue
                    for col_expr in _value_columns(proj):
                        if col_expr.name and col_expr.name.casefold() in tagged_names:
                            indices.add(idx)
                            break
        except Exception:  # noqa: BLE001
            pass
        for idx, col in enumerate(result_columns):
            if col.casefold() in tagged_names:
                indices.add(idx)
    return indices


def _assumed_columns(query: exp.Expression, columns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Catalog-shaped columns of the tables *query* reads that *columns* lack (a table filter left
    them out of the catalog and the scan could not read them either), as far as the query itself
    tells: those written with the table's name or alias, and the bare ones of a SELECT that reads only
    that table. Raises LookupError where a star or a whole row would need the table's other columns.
    """
    known = {((c.get("schema_name") or "").casefold(), c["table_name"].casefold()) for c in columns}

    def missing(db: str, name: str) -> bool:
        return not any(t == name.casefold() and (not db or not s or s == db.casefold()) for s, t in known)

    if not any(missing(db, name) for db, name in _table_refs(query)):
        return []
    if any(not star.find_ancestor(exp.Count) for star in query.find_all(exp.Star)):
        raise LookupError("a star over a table outside the catalog")
    # Where an unqualified table goes when the catalog is keyed by schema (see analyze).
    schemas = {schema for schema, _ in known}
    default = next((s for s in ("public", "dbo", "main") if s in schemas), "")
    found: set[tuple[str, str, str]] = set()
    for scope in traverse_scope(query):
        for column in scope.columns:
            source = None
            if column.table:
                around: Scope | None = scope
                while around is not None and column.table not in around.sources:
                    around = around.parent
                source = None if around is None else around.sources[column.table]
            elif column.name.casefold() in {name.casefold() for name in scope.sources}:
                raise LookupError("a whole row")
            # A bare name in a subquery may belong to the query around it: left unresolved.
            elif len(scope.selected_sources) == 1 and not scope.can_be_correlated:
                source = next(iter(scope.selected_sources.values()))[1]
            if (
                isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier)
                and missing(source.db, source.name)
            ):
                found.add((source.db or default, source.name, column.name))
    return [{"schema_name": s, "table_name": t, "name": n, "data_type": None} for s, t, n in sorted(found)]


def view_lineage(
    definition: str | None, columns: list[dict[str, Any]], dialect: str | None, names: list[str]
) -> dict[str, list[list[str]] | None] | None:
    """For each column of a view (*names*, in its order), the [schema, table, column] its values come from.

    Read from the view's definition against the catalog *columns*. A column counts when its value can
    come out (login AS handle, UPPER(login), MAX(login)), not when it is only counted or tested. A
    view column that cannot be traced maps to None, and the whole view is None when its definition
    cannot be read. A table outside the catalog is read as far as the definition names its columns
    (see _assumed_columns).
    """
    try:
        tree = parse_one(definition or "", dialect)
        query = tree.expression if isinstance(tree, exp.Create) else tree
        if not isinstance(query, exp.Query):
            return None
        assumed = _assumed_columns(query, columns)
        columns = [*columns, *assumed]
        # Not over a table outside the catalog: its "x" may be a column the query is the only one to name.
        if dialect == "sqlite" and not assumed:
            _quoted_strings(query, columns)
        analysis = analyze(query, columns, dialect)
        if not analysis.qualified or len(analysis.tree.selects) != len(names):
            return None

        def reads(projection: exp.Expression) -> Iterator[exp.Column]:
            # A whole row (users::text, to_json(users)) holds every column of its table.
            if any(isinstance(n, (exp.Star, exp.TableColumn)) and not n.find_ancestor(exp.Count) for n in projection.walk()):
                raise LookupError("a whole row")
            return _value_columns(projection)

        _, output = _column_lineage(analysis.tree, reads)
        found: dict[str, list[list[str]] | None] = {}
        for ordinal, name in enumerate(names):
            try:
                refs = output(ordinal)
            except LookupError:
                refs = {(None, None, name)}
            traced = all(table is not None for _, table, _ in refs)
            found[name] = sorted([db or "", table, column] for db, table, column in refs) if traced else None
        return found
    except Exception:  # noqa: BLE001
        return None


def traced_lineage(
    view: dict[str, Any],
    columns_of: Callable[[str], list[dict[str, Any]]],
    outside: Callable[[str, str, str], dict[str, Any] | None],
    dialect: str | None,
    depth: int = 0,
) -> dict[str, list[list[str]] | None] | None:
    """view_lineage of *view*, a view as a scan reads it, traced through the views the catalog lacks.

    A column that comes through such a view is [schema, view, column, what feeds that column in turn],
    so the patterns and name rules can judge the view's column by its name (see inherited_pii).

    *columns_of* gives the catalog's columns of the tables of a name. *outside* reads what a
    (schema, name) the catalog lacks is, for a view in a schema: a record like *view*, or None where
    that cannot be told. Its columns let a star over it be traced, and a view among them is followed
    to what it reads in turn, so the lineage ends at tables and at what the catalog holds: a column
    of such a view can hand out PII under a name that tells nothing. A column that comes through a
    source that cannot be read or traced maps to None.
    """
    sources = view.get("view_sources")
    if sources is None:
        return None
    names = [name.casefold() for _, name in sources]
    # Only the columns of what the view names: the whole catalog would be mapped once a view.
    columns = [c for name in sorted(set(names)) for c in columns_of(name)]
    beyond: dict[str, dict[str, Any] | None] = {}
    for db, name in sources:
        if any(not db or not c.get("schema_name") or c["schema_name"].casefold() == db.casefold() for c in columns_of(name)):
            continue
        # The lineage does not tell two sources of one name apart, and a chain of views ends somewhere.
        source = outside(db, name, view["schema"]) if names.count(name.casefold()) == 1 and depth < 8 else None
        beyond[name.casefold()] = source
        if source is not None:
            columns += [
                {"schema_name": source["schema"], "table_name": source["name"], "name": c["name"], "data_type": None}
                for c in source["columns"]
            ]
    lineage = view_lineage(view.get("view_definition"), columns, dialect, [c["name"] for c in view["columns"]])
    if lineage is None or not beyond:
        return lineage
    inner: dict[str, dict[str, list[list[str]] | None] | None] = {}
    for column, refs in lineage.items():
        found: list[list[Any]] | None = []
        for db, table, name in refs or []:
            key = table.casefold()
            source = beyond.get(key)
            if key not in beyond:
                found.append([db, table, name])
            elif source is None:
                found = None
            elif source["kind"] != "view":
                found.append([source["schema"], source["name"], name])
            else:
                if key not in inner:
                    inner[key] = traced_lineage(source, columns_of, outside, dialect, depth + 1)
                own, deeper = next(
                    ((k, v) for k, v in (inner[key] or {}).items() if k.casefold() == name.casefold()), (name, None)
                )
                if deeper is None:
                    found = None
                else:
                    found.append([source["schema"], source["name"], own, deeper])
            if found is None:
                break
        if refs is not None:
            lineage[column] = None if found is None else [ref for ref, _ in groupby(sorted(found))]
    return lineage


def _compared_literals(tree: exp.Expression, columns: list[dict[str, Any]]) -> tuple[set[int], set[str]]:
    """The numbered literals of a qualified *tree* that are compared with PII, and those columns."""
    sources = _pii_lineage(tree, columns, lambda p: p.find_all(exp.Column))

    def comparison(node: exp.Expression) -> exp.Expression:
        """The predicate around *node*, or else the whole expression it is part of."""
        while not isinstance(node, exp.Predicate):
            parent = node.parent
            if parent is None or isinstance(parent, _CLAUSES):
                break
            if isinstance(parent, exp.Select) and not isinstance(parent.parent, (exp.Subquery, exp.Predicate)):
                break
            node = parent
        return node

    masked: set[int] = set()

    def collect(node: exp.Expression) -> bool:
        hit = False
        if isinstance(node, _LITERALS) and "pii_n" in node.meta:
            masked.add(node.meta["pii_n"])
            hit = True
        # A subquery is compared by what it selects; its own filters are comparisons of their own.
        children = node.expressions if isinstance(node, exp.Select) else node.iter_expressions()
        for child in list(children):
            hit = collect(child) or hit
        return hit

    def counted(node: exp.Expression) -> bool:
        """Under a COUNT with no condition between: COUNT(CASE WHEN email = 'x' …) compares it."""
        while node.parent is not None:
            node = node.parent
            if isinstance(node, exp.Count):
                return True
            if isinstance(node, (exp.Predicate, exp.Case, exp.If, exp.Nullif)):
                return False
        return False

    used: set[str] = set()
    for column in tree.find_all(exp.Column):
        if counted(column):
            continue  # a count of the column is not its value
        found = sources(column)
        if found and collect(comparison(column)):
            used |= found
    return masked, used
