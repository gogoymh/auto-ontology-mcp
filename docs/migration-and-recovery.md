# Migration, Backup, and Recovery Guide

This guide documents safe credential migration, shared-store staging recovery, and consistent backup/restore procedures.

## 1. Migrating Plaintext Datasource URLs to OS Credential Store

Inspect datasources containing plaintext passwords without modifying `ontology.db`:

```bash
auto-ontology-mcp credentials status
auto-ontology-mcp credentials migrate --dry-run
```

Migrate plaintext URLs to `cred://<datasource_name>` references backed by the OS credential store (`macos_keychain`, `linux_secret_service`, or `0600` local file fallback):

```bash
auto-ontology-mcp credentials migrate --backend auto --verify
```

**Safety guarantees**:
- A pre-migration backup (`ontology.db.pre_cred_migrate.bak`) is created under the cross-process store lock before any row is updated.
- If storing a secret or verifying round-trip resolution fails, `ontology.db` is restored from the backup and any newly stored credential keys are deleted.
- Plaintext passwords are never printed in CLI output or written to `changelog`.

## 2. Consistent Backup and Restore

Create a consistent, SHA-256 checksummed backup of `ontology.db`, `knowledge.sqlite`, and vault `originals/`:

```bash
auto-ontology-mcp backup /path/to/backup-2026-12-14 --label "pre-upgrade"
```

Verify a backup without touching live stores:

```bash
auto-ontology-mcp restore /path/to/backup-2026-12-14 --verify-only
```

Restore from backup and rebuild FTS + vector indexes:

```bash
auto-ontology-mcp restore /path/to/backup-2026-12-14
```

### Recovery Scope

| Component | Included in Backup | On Restore |
| --- | --- | --- |
| `ontology.db` | Yes (SQLite online backup + SHA-256) | Restored atomically |
| `knowledge.sqlite` | Yes (SQLite online backup + SHA-256) | Restored atomically |
| Vault `originals/` | Yes (full file copy + SHA-256) | Restored atomically |
| FTS5 index | Derived | Rebuilt (`index.sync(force=True)`) |
| Vector index (`.vectors.sqlite`) | Derived | Cleared and rebuilt from restored stores |
| Registered external databases | Excluded (read-only) | Never modified |

### Failure Recovery During Restore

Before modifying any live file, `restore_backup()` verifies the backup manifest, SHA-256 checksums, and SQLite `PRAGMA integrity_check`, and captures a temporary pre-restore safety snapshot. If any step fails mid-restore, live `ontology.db`, `knowledge.sqlite`, and `originals/` are automatically rolled back to the pre-restore state.

## 3. Shared-Store Staging & Crash Recovery

- `begin` copies both stores and starts a journal in them (two tables and triggers named `_aom_staging_*`, dropped by `commit` and `rollback`). Every changed row is journaled in the transaction that changes it, whichever tool or process wrote it.
- If Writer A rolls back while Writer B saved anything to the shared store (records, concepts, passages, glossary, joins, new entities or columns, deletions), B's rows are put back onto the snapshot and counted in `preserved_external_writes`.
- `conflicts` lists what needed a decision: a row both sides changed (B's values stay), a row of A that a row of B needs (it stays), and a new id for B's row when its id belongs to a row the rollback restored.
- The new files are built aside and swapped in while both stores are locked. If that fails, nothing is undone: the live stores still hold every session's writes and the journal, and `~/.auto-ontology-mcp/staging/` holds the snapshot and, under `pre_rollback/`, the stores as they were. Roll back again, or `commit` with `force=true`.
- `exclusive=True` refuses every write of other sessions, by any tool, until the staging ends. Reading goes on.
- A backup cannot be restored while a staging is open.
- If a staging process terminates abnormally (`SIGKILL`), `stage_changes(action="status")` reports `owner_alive: false, stale: true`, and `stage_changes(action="recover")` rolls back the abandoned staging while preserving committed writes from other processes.
