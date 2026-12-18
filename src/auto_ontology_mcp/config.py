"""Runtime settings, read from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _opt_bool(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "" or raw.strip().lower() == "auto":
        return None
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _opt_float(name: str) -> float | None:
    raw = (os.environ.get(name) or "").strip()
    try:
        return float(raw) if raw else None
    except ValueError:
        return None


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


TOOLSETS = ("answer", "model", "knowledge", "share")


def split_patterns(value: str | Iterable[str] | None) -> list[str]:
    """Table filter patterns from a comma-separated string or a list, stripped, blanks dropped.

    Every entry point (env, CLI, MCP arguments, the saved filter) splits with this, so blank
    input means "not given" everywhere.
    """
    if value is None:
        return []
    items = value.split(",") if isinstance(value, str) else [part for v in value for part in str(v or "").split(",")]
    return [p.strip() for p in items if p.strip()]


def allowed_functions() -> frozenset[str]:
    """Functions the operator opens for queries (AUTO_ONTOLOGY_ALLOWED_FUNCTIONS, comma-separated):
    ``my_func`` in any schema, or ``app.my_func`` in one. Read per query by the SQL guard, which every
    entry point shares; names on its deny-list stay refused."""
    return frozenset(p.lower() for p in split_patterns(os.environ.get("AUTO_ONTOLOGY_ALLOWED_FUNCTIONS")))


def _patterns(raw: str | None) -> tuple[str, ...]:
    return tuple(split_patterns(raw))


def _toolsets(raw: str | None) -> frozenset[str]:
    if not raw or raw.strip().lower() == "all":
        return frozenset(TOOLSETS)
    chosen = {x.strip().lower() for x in raw.split(",") if x.strip()}
    unknown = chosen - set(TOOLSETS)
    if unknown:
        raise ValueError(f"AUTO_ONTOLOGY_TOOLSETS: unknown toolset(s) {sorted(unknown)}; choose from {', '.join(TOOLSETS)} or all.")
    return frozenset(chosen | {"answer"})


@dataclass(frozen=True)
class Settings:
    home: Path
    """Directory holding the ontology store (and the demo database)."""

    store_path: Path
    """SQLite file that holds catalogs, terms, relationships and logs."""

    max_rows: int
    """Upper bound on rows ``run_sql`` returns to the model."""

    query_timeout_s: int
    """Per-statement timeout applied to queries against source databases."""

    profile_sample_rows: int
    """Rows sampled per table when profiling columns."""

    allow_datasource_tools: bool
    """Expose ``add_datasource`` / ``scan_datasource`` over MCP."""

    token: str | None
    """Shared secret required by the HTTP transport, when set."""

    host: str
    port: int

    vault: Path | None = None
    """Obsidian vault for originals (AUTO_ONTOLOGY_VAULT). Unset: the knowledge export folder is the vault."""

    oracle_client_lib: str | None = None
    """Oracle thick mode (AUTO_ONTOLOGY_ORACLE_CLIENT_LIB): an Instant Client directory, or 1 to use the
    client found on the library path, for servers that enforce native network encryption. Unset: python-oracledb
    thin mode (no client install). Both modes need Oracle 12.1+."""

    value_index_max: int = 200
    """Values per text column kept in the local value index (AUTO_ONTOLOGY_VALUE_INDEX_MAX), so an
    answerability check can match a stored name without a LIKE sweep over the connected database."""

    value_index_max_age_days: int = 7
    """How old the catalog may be while the value index is trusted (AUTO_ONTOLOGY_VALUE_INDEX_MAX_AGE_DAYS).
    Past it, the remote probe answers instead, because rows may have changed since the scan."""

    scan_workers: int = 1
    """Tables a scan reads and profiles in parallel (AUTO_ONTOLOGY_SCAN_WORKERS). 1 keeps it serial,
    which is the right default for a database that is not ours to load."""

    scan_tables: tuple[str, ...] = ()
    """Default table filter for scans (AUTO_ONTOLOGY_SCAN_TABLES, comma-separated globs such as
    ``SALES_*,HR.EMP*,!*_LOG``). Empty: every table. A datasource's own filter or the scan's
    ``tables`` argument takes precedence."""

    pii_columns: tuple[str, ...] = ()
    """Columns tagged PII on every datasource (AUTO_ONTOLOGY_PII_COLUMNS, comma-separated globs such as
    ``email,users.phone,hr.staff.*``; ``!pattern`` removes a tag). Their values are never sampled,
    stored or returned by the server's own probes. Scans also tag columns by name
    (``profiling.pii_name_rule``); ``!pattern`` turns that off too."""

    toolsets: frozenset[str] = frozenset({"answer", "model", "knowledge", "share"})
    """Tool groups to expose (AUTO_ONTOLOGY_TOOLSETS, comma-separated; default all). A client that only
    asks questions of modeled databases needs 'answer'; fewer tools leave the model more context."""

    semantic_search: bool | None = None
    """Optional local hybrid semantic search (AUTO_ONTOLOGY_SEMANTIC): unset/'auto' enables it when
    fastembed and sqlite-vec are installed; 0/false disables it even when installed."""

    embedding_model: str = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    """Local fastembed ONNX model name (AUTO_ONTOLOGY_EMBEDDING_MODEL)."""

    embedding_cache_dir: Path | None = None
    """Optional cache directory for fastembed ONNX models (AUTO_ONTOLOGY_EMBEDDING_CACHE)."""

    min_similarity: float | None = None
    """Cosine floor for vector hits (AUTO_ONTOLOGY_MIN_SIMILARITY). Unset: the model's measured
    floor (0.50 for MiniLM, 0.40 for mpnet, 0.50 for any other model)."""

    execution_policy: str = "explore"
    """Default SQL execution policy (AUTO_ONTOLOGY_EXECUTION_POLICY): explore, verify, or report."""

    pii_result_mode: str = "allow"
    """How run_sql handles PII-tagged columns in returned rows (AUTO_ONTOLOGY_PII_RESULT_MODE): allow, mask, redact, or block."""

    user: str | None = None
    """Active user/principal name (AUTO_ONTOLOGY_USER) for RBAC access policy enforcement."""

    access_policy_path: Path | None = None
    """Optional JSON/YAML access policy file (AUTO_ONTOLOGY_ACCESS_POLICY) for per-user datasource/tool RBAC."""

    credential_backend: str = "file"
    """Credential store backend (AUTO_ONTOLOGY_CREDENTIAL_BACKEND): auto, macos_keychain, linux_secret_service, file, or memory."""

    tool_preset: str | None = None
    """Named tool preset (AUTO_ONTOLOGY_TOOL_PRESET): readonly, answer, analyst, modeler, knowledge, admin, or all."""

    file_roots: tuple[Path, ...] = ()
    """Folders whose files can become a datasource over the HTTP transport (AUTO_ONTOLOGY_FILE_ROOTS,
    separated like PATH: ``:``, or ``;`` on Windows). Empty: none. stdio and the command line run as the
    user and may read any file that is not hidden."""

    cross_source_rows: int = 100_000
    """Rows copied from one non-SQLite table into a cross-source query (AUTO_ONTOLOGY_CROSS_SOURCE_ROWS).
    Above this the query is refused; it is never run on a truncated copy."""

    @classmethod
    def from_env(cls) -> "Settings":
        home = Path(os.environ.get("AUTO_ONTOLOGY_HOME", "~/.auto-ontology-mcp")).expanduser()
        store = os.environ.get("AUTO_ONTOLOGY_STORE")
        cache = os.environ.get("AUTO_ONTOLOGY_EMBEDDING_CACHE")
        policy_path = os.environ.get("AUTO_ONTOLOGY_ACCESS_POLICY")
        return cls(
            home=home,
            store_path=Path(store).expanduser() if store else home / "ontology.db",
            max_rows=max(1, _int("AUTO_ONTOLOGY_MAX_ROWS", 500)),
            query_timeout_s=max(1, _int("AUTO_ONTOLOGY_QUERY_TIMEOUT_S", 30)),
            profile_sample_rows=max(10, _int("AUTO_ONTOLOGY_PROFILE_ROWS", 1000)),
            scan_workers=max(1, min(8, _int("AUTO_ONTOLOGY_SCAN_WORKERS", 1))),
            value_index_max=max(1, min(1000, _int("AUTO_ONTOLOGY_VALUE_INDEX_MAX", 200))),
            value_index_max_age_days=max(1, _int("AUTO_ONTOLOGY_VALUE_INDEX_MAX_AGE_DAYS", 7)),
            allow_datasource_tools=_bool("AUTO_ONTOLOGY_ALLOW_DATASOURCE_TOOLS", True),
            token=os.environ.get("AUTO_ONTOLOGY_MCP_TOKEN") or None,
            host=os.environ.get("AUTO_ONTOLOGY_MCP_HOST", "127.0.0.1"),
            port=_int("AUTO_ONTOLOGY_MCP_PORT", 8765),
            vault=Path(os.environ["AUTO_ONTOLOGY_VAULT"]).expanduser() if os.environ.get("AUTO_ONTOLOGY_VAULT") else None,
            toolsets=_toolsets(os.environ.get("AUTO_ONTOLOGY_TOOLSETS")),
            oracle_client_lib=os.environ.get("AUTO_ONTOLOGY_ORACLE_CLIENT_LIB") or None,
            scan_tables=_patterns(os.environ.get("AUTO_ONTOLOGY_SCAN_TABLES")),
            pii_columns=_patterns(os.environ.get("AUTO_ONTOLOGY_PII_COLUMNS")),
            semantic_search=_opt_bool("AUTO_ONTOLOGY_SEMANTIC"),
            embedding_model=os.environ.get("AUTO_ONTOLOGY_EMBEDDING_MODEL")
            or "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
            embedding_cache_dir=Path(cache).expanduser() if cache else None,
            min_similarity=_opt_float("AUTO_ONTOLOGY_MIN_SIMILARITY"),
            execution_policy=(os.environ.get("AUTO_ONTOLOGY_EXECUTION_POLICY") or "explore").strip().lower(),
            pii_result_mode=(os.environ.get("AUTO_ONTOLOGY_PII_RESULT_MODE") or "allow").strip().lower(),
            user=os.environ.get("AUTO_ONTOLOGY_USER") or None,
            access_policy_path=Path(policy_path).expanduser() if policy_path else None,
            credential_backend=(os.environ.get("AUTO_ONTOLOGY_CREDENTIAL_BACKEND") or "file").strip().lower(),
            file_roots=tuple(
                Path(p.strip()).expanduser() for p in (os.environ.get("AUTO_ONTOLOGY_FILE_ROOTS") or "").split(os.pathsep) if p.strip()
            ),
            tool_preset=(os.environ.get("AUTO_ONTOLOGY_TOOL_PRESET") or "").strip().lower() or None,
            cross_source_rows=max(1, _int("AUTO_ONTOLOGY_CROSS_SOURCE_ROWS", 100_000)),
        )
