"""Access control (per-user datasource & tool RBAC), OS credential store, and plaintext URL migration."""

from __future__ import annotations

import fnmatch
import hmac
import json
import logging
import os
import platform
import shutil
import subprocess
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy.engine import make_url

from .datasources import _NESTED_SECRET, _SECRET_KEY, mask_url
from .errors import OntologyError
from .staging import _copy
from .store import now

if TYPE_CHECKING:  # pragma: no cover
    from .service import OntologyService

logger = logging.getLogger(__name__)

CRED_SCHEME = "cred://"
KEYCHAIN_SERVICE = "auto-ontology-mcp"

REQUEST_PRINCIPAL: ContextVar[str | None] = ContextVar("auto_ontology_principal", default=None)


def current_principal(fallback: str | None = None) -> str | None:
    """Return the per-request authenticated principal, falling back to *fallback*."""
    return REQUEST_PRINCIPAL.get() or fallback

READONLY_TOOLS = frozenset({
    "check_readiness",
    "search_ontology",
    "get_term",
    "describe_table",
    "find_join_path",
    "check_answerable",
    "get_query_context",
    "lookup_values",
    "validate_sql",
    "run_sql",
    "check_answer",
    "search",
    "fetch",
    "search_text",
    "get_source",
    "list_terms",
    "recent_changes",
    "read_fact",
    "list_conflicts",
    "analyze_impact",
    "list_change_events",
    "audit_rules",
})

ROLE_TOOLS: dict[str, frozenset[str]] = {
    "viewer": READONLY_TOOLS,
    "analyst": READONLY_TOOLS | frozenset({"save_example_query"}),
    "modeler": READONLY_TOOLS | frozenset({
        "save_example_query",
        "add_datasource",
        "scan_datasource",
        "get_modeling_worklist",
        "save_table_terms",
        "list_relationships",
        "set_relationship",
        "suggest_sql_attributes",
        "save_sql_attribute",
        "update_term",
        "save_glossary",
        "save_golden_query",
        "stage_changes",
        "define_entity",
        "add_records",
        "edit_records",
        "resolve_conflict",
        "save_concept",
        "save_passages",
        "index_vault",
        "export_wiki",
        "export_ontology",
        "import_ontology",
        "revalidate_impacted",
        "register_report",
        "ingest_ontology_anything",
        "apply_lean_mappings",
        # verify_source_authority is admin-only: whoever ingests a source must not approve its authority.
    }),
    "admin": frozenset({"*"}),
}


@dataclass(frozen=True)
class UserGrant:
    username: str
    role: str = "viewer"
    datasources: tuple[str, ...] = ("*",)
    allow_tools: tuple[str, ...] = ()
    deny_tools: tuple[str, ...] = ()
    token: str | None = None

    def allows_datasource(self, datasource: str) -> bool:
        return any(fnmatch.fnmatchcase(datasource, pat) for pat in self.datasources)

    def allows_tool(self, tool: str) -> bool:
        if tool in self.deny_tools:
            return False
        if self.allow_tools and tool in self.allow_tools:
            return True
        role_set = ROLE_TOOLS.get(self.role, frozenset())
        return "*" in role_set or tool in role_set


@dataclass
class AccessPolicy:
    users: dict[str, UserGrant] = field(default_factory=dict)
    default_deny: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AccessPolicy":
        users: dict[str, UserGrant] = {}
        raw_users = data.get("users") or {}
        for uname, cfg in raw_users.items():
            cfg = cfg or {}
            role = str(cfg.get("role", "viewer")).strip().lower()
            if role not in ROLE_TOOLS:
                raise OntologyError(f"Unknown role {role!r} for user {uname!r}; choose from {sorted(ROLE_TOOLS)}.")
            ds_raw = cfg.get("datasources", ["*"])
            ds_tuple = (ds_raw,) if isinstance(ds_raw, str) else tuple(str(x) for x in ds_raw)
            users[uname] = UserGrant(
                username=uname,
                role=role,
                datasources=ds_tuple,
                allow_tools=tuple(cfg.get("allow_tools") or ()),
                deny_tools=tuple(cfg.get("deny_tools") or ()),
                token=cfg.get("token"),
            )
        return cls(users=users, default_deny=bool(data.get("default_deny", True)))

    @classmethod
    def from_file(cls, path: str | Path) -> "AccessPolicy":
        p = Path(path).expanduser()
        if not p.exists():
            raise OntologyError(f"Access policy file not found: {p}")
        text = p.read_text(encoding="utf-8")
        if p.suffix.lower() in (".yml", ".yaml"):
            import yaml

            data = yaml.safe_load(text) or {}
        else:
            data = json.loads(text)
        return cls.from_dict(data)

    def authenticate_token(self, token: str | None) -> UserGrant | None:
        if not token:
            return None
        for grant in self.users.values():
            if grant.token and hmac.compare_digest(grant.token.encode(), token.encode()):
                return grant
        return None

    def authorize(
        self,
        principal: str | None,
        *,
        datasource: str | None = None,
        tool: str | None = None,
    ) -> None:
        if not self.users and not self.default_deny:
            return
        if not principal:
            if self.default_deny:
                raise OntologyError("Access denied: no authenticated user/principal supplied.")
            return
        grant = self.users.get(principal)
        if grant is None:
            raise OntologyError(f"Access denied: unknown user {principal!r}.")
        if tool and not grant.allows_tool(tool):
            raise OntologyError(
                f"Access denied: user {principal!r} (role={grant.role}) is not permitted to use tool {tool!r}."
            )
        if datasource and not grant.allows_datasource(datasource):
            raise OntologyError(
                f"Access denied: user {principal!r} is not permitted to access datasource {datasource!r}."
            )


# ----------------------------------------------------------------- OS Credential Store


class CredentialStore:
    """Stores datasource secrets in the OS credential store (or a 0600 file/memory fallback)."""

    def __init__(
        self,
        backend: str = "auto",
        *,
        service_name: str = KEYCHAIN_SERVICE,
        file_path: Path | None = None,
    ) -> None:
        self.service_name = service_name
        self.file_path = file_path
        self._memory: dict[str, str] = {}
        self.backend = self._select_backend(backend)

    @staticmethod
    def _select_backend(requested: str) -> str:
        req = (requested or "auto").strip().lower()
        if req in ("memory", "file", "macos_keychain", "linux_secret_service"):
            return req
        if req != "auto":
            raise OntologyError(f"Unknown credential store backend {requested!r}.")
        sysname = platform.system()
        if sysname == "Darwin" and shutil.which("security"):
            return "macos_keychain"
        if sysname == "Linux" and shutil.which("secret-tool"):
            return "linux_secret_service"
        return "file"

    def _load_file(self) -> dict[str, str]:
        if not self.file_path or not self.file_path.exists():
            return {}
        try:
            return json.loads(self.file_path.read_text(encoding="utf-8"))
        except ValueError:
            return {}

    def _save_file(self, data: dict[str, str]) -> None:
        if not self.file_path:
            raise OntologyError("file_path is required for the file credential store backend.")
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.file_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.file_path)

    def set(self, key: str, secret: str) -> None:
        if self.backend == "memory":
            self._memory[key] = secret
            return
        if self.backend == "file":
            data = self._load_file()
            data[key] = secret
            self._save_file(data)
            return
        if self.backend == "macos_keychain":
            res = subprocess.run(
                ["security", "add-generic-password", "-U", "-s", self.service_name, "-a", key, "-w", secret],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                raise OntologyError(f"macOS Keychain store failed: {res.stderr.strip()}")
            return
        if self.backend == "linux_secret_service":
            res = subprocess.run(
                ["secret-tool", "store", "--label", f"{self.service_name}:{key}", "service", self.service_name, "account", key],
                input=secret,
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                raise OntologyError(f"Linux Secret Service store failed: {res.stderr.strip()}")
            return
        raise OntologyError(f"Unsupported credential backend {self.backend!r}.")

    def get(self, key: str) -> str | None:
        if self.backend == "memory":
            return self._memory.get(key)
        if self.backend == "file":
            return self._load_file().get(key)
        if self.backend == "macos_keychain":
            res = subprocess.run(
                ["security", "find-generic-password", "-s", self.service_name, "-a", key, "-w"],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                return None
            return res.stdout.rstrip("\r\n")
        if self.backend == "linux_secret_service":
            res = subprocess.run(
                ["secret-tool", "lookup", "service", self.service_name, "account", key],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                return None
            return res.stdout.rstrip("\r\n")
        return None

    def delete(self, key: str) -> None:
        if self.backend == "memory":
            self._memory.pop(key, None)
            return
        if self.backend == "file":
            data = self._load_file()
            if key in data:
                del data[key]
                self._save_file(data)
            return
        if self.backend == "macos_keychain":
            subprocess.run(
                ["security", "delete-generic-password", "-s", self.service_name, "-a", key],
                capture_output=True,
                text=True,
                check=False,
            )
            return
        if self.backend == "linux_secret_service":
            subprocess.run(
                ["secret-tool", "clear", "service", self.service_name, "account", key],
                capture_output=True,
                text=True,
                check=False,
            )


def is_cred_ref(url: str | None) -> bool:
    return bool(url) and str(url).startswith(CRED_SCHEME)


def cred_key_from_url(url: str) -> str:
    return url[len(CRED_SCHEME):].strip()


def has_plaintext_secret(url: str | None) -> bool:
    """Return True if *url* carries an inline password or secret query parameter."""
    if not url or is_cred_ref(url):
        return False
    try:
        parsed = make_url(url)
    except Exception:
        return False
    if parsed.password:
        return True
    for k, v in parsed.query.items():
        if _SECRET_KEY.search(k):
            return True
        vals = v if isinstance(v, tuple) else (v,)
        if any(_NESTED_SECRET.search(str(item)) for item in vals):
            return True
    return False


def resolve_url(url: str, cred_store: CredentialStore | None) -> str:
    """Resolve ``cred://<key>`` to its underlying SQLAlchemy URL using *cred_store*."""
    if not is_cred_ref(url):
        return url
    if cred_store is None:
        raise OntologyError(f"Cannot resolve credential reference {url!r}: no credential store configured.")
    key = cred_key_from_url(url)
    resolved = cred_store.get(key)
    if not resolved:
        raise OntologyError(
            f"Credential {key!r} not found in {cred_store.backend} credential store. "
            "Re-register the datasource or restore its credential."
        )
    return resolved


def migrate_plaintext_urls(
    svc: "OntologyService",
    cred_store: CredentialStore,
    *,
    dry_run: bool = False,
    verify_connection: bool = False,
) -> dict[str, Any]:
    """Safely migrate plaintext datasource URLs in ontology.db to ``cred://<name>`` references.

    Creates a pre-migration backup of ontology.db and rolls back both the database and newly
    written credential keys if any step fails.
    """
    datasources = svc.store.datasources()
    candidates = [ds for ds in datasources if has_plaintext_secret(ds.get("url"))]
    already_migrated = [ds["name"] for ds in datasources if is_cred_ref(ds.get("url"))]
    if dry_run:
        return {
            "dry_run": True,
            "backend": cred_store.backend,
            "candidates": [{"name": d["name"], "masked_url": mask_url(d["url"])} for d in candidates],
            "already_migrated": already_migrated,
            "migrated": [],
        }

    svc.staging.check_write_access()
    backup_path = svc.store.path.with_name(f"{svc.store.path.name}.pre_cred_migrate.bak")
    stored_keys: list[str] = []
    migrated: list[dict[str, str]] = []
    with svc.staging._process_lock():
        _copy(svc.store.path, backup_path)
        try:
            for ds in candidates:
                key = ds["name"]
                raw_url = ds["url"]
                cred_store.set(key, raw_url)
                stored_keys.append(key)
                ref = f"{CRED_SCHEME}{key}"
                with svc.store.tx() as con:
                    con.execute("UPDATE datasource SET url = ? WHERE id = ?", (ref, ds["id"]))
                    svc.store.log("datasource", ds["id"], "migrate_credential", {"name": key, "backend": cred_store.backend}, con)
                if verify_connection:
                    resolved = resolve_url(ref, cred_store)
                    if resolved != raw_url:
                        raise OntologyError(f"Credential round-trip mismatch for {key!r}.")
                migrated.append({"name": key, "ref": ref, "masked_url": mask_url(raw_url)})
            backup_path.unlink(missing_ok=True)
        except Exception as exc:
            _copy(backup_path, svc.store.path)
            backup_path.unlink(missing_ok=True)
            for key in stored_keys:
                cred_store.delete(key)
            raise OntologyError(f"Credential migration failed and was rolled back: {exc}") from exc

    return {
        "dry_run": False,
        "backend": cred_store.backend,
        "migrated": migrated,
        "already_migrated": already_migrated,
        "migrated_at": now(),
    }
