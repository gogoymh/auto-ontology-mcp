# Operations, Security, and Configuration Guide

This guide covers configuring execution policies, tool presets, per-user RBAC access control, PII result protection, source authority governance, and change impact tracking in **Auto Ontology MCP**.

## Quick First Run

Initialize the demo database, promotion knowledge, and join error-correction comparison in one command:

```bash
auto-ontology-mcp init --preset analyst --policy verify
auto-ontology-mcp demo --compare --promotions
auto-ontology-mcp answer "2024년 매출과 프로모션 조건을 배송지 기준으로 알려줘" --policy report
```

## Execution Policies (`AUTO_ONTOLOGY_EXECUTION_POLICY`)

| Policy | Behavior | Recommended Use |
| --- | --- | --- |
| `explore` (default) | Runs read-only SQL and attaches validation warnings. | Interactive exploration and schema debugging. |
| `verify` | Validates SQL (including joins and value probes) before execution; blocks queries with validation errors and returns `blocked: true` with no misleading numbers. | Daily analyst Q&A and automated workflows. |
| `report` | Strictest mode: blocks on validation errors, enforces `authorized=true` on the knowledge store, defaults staging `max_disputed_increase=0`, and returns `term_review_status`, `applied_joins`, and `verification_questions`. | Scheduled KPI reports and executive dashboards. |

## Tool Presets (`AUTO_ONTOLOGY_TOOL_PRESET`)

- `readonly`: Strictly read-only tools (excludes `save_example_query` and all write/staging/modeling tools); includes `analyze_impact`, `list_change_events` and `audit_rules`.
- `answer`: Default question-answering group.
- `analyst`: `answer` + read-only review tools (`search_text`, `get_source`, `list_terms`, `recent_changes`, `list_conflicts`, `analyze_impact`, `list_change_events`, `audit_rules`).
- `modeler`: `answer` + `model` tools.
- `knowledge`: `answer` + `knowledge` tools.
- `admin` / `all`: Full toolset.

## Per-User Access Control (`AUTO_ONTOLOGY_ACCESS_POLICY`, `AUTO_ONTOLOGY_USER`)

Configure a JSON or YAML access policy file mapping users to roles (`viewer`, `analyst`, `modeler`, `admin`), allowed datasource globs, optional per-tool allow/deny overrides, and HTTP bearer tokens:

```json
{
  "default_deny": true,
  "users": {
    "alice": { "role": "viewer", "datasources": ["demo", "sales_*"], "token": "tok-alice" },
    "bob": { "role": "admin", "datasources": ["*"], "token": "tok-bob" }
  }
}
```

Role tool sets (`security.ROLE_TOOLS`): `viewer` gets the read-only tools, `analyst` adds `save_example_query`, `modeler` adds the modeling, knowledge-write, trilogy (`ingest_ontology_anything`, `apply_lean_mappings`) and impact-write (`register_report`, `revalidate_impacted`) tools, and `admin` gets everything. `verify_source_authority` is admin only, so whoever ingests a source cannot approve its authority. `tests/test_tool_registry.py` fails when a role, preset or group names a tool the server does not register.

## Which Writes a Staging Counts as Its Own (`stage_changes`)

A rollback undoes the writes of the session that called `begin` and keeps everyone else's. `begin` says in `sessions` how it tells them apart:

| How clients connect | What counts as one session |
| --- | --- |
| stdio, CLI | One server process. Two processes with the same `AUTO_ONTOLOGY_USER` as the `owner` count as one |
| HTTP, a token per user in `AUTO_ONTOLOGY_ACCESS_POLICY` | One user, from any of their clients. Another user's writes are kept, and another user cannot commit or roll back, whatever `owner` they name |
| HTTP, one shared token (`AUTO_ONTOLOGY_TOKEN`) | The whole server: its clients cannot be told apart, so a rollback also undoes what other clients wrote meanwhile. Use a token per user when several people write |

See [Shared-Store Staging & Crash Recovery](migration-and-recovery.md#3-shared-store-staging--crash-recovery) for what a rollback keeps and reports.

## PII Result Protection (`AUTO_ONTOLOGY_PII_RESULT_MODE`)

- `allow` (default for backwards compatibility): returns query rows as selected while masking PII in logs and probes.
- `mask`: replaces PII-tagged column values in `run_sql` output with `***` and lists `pii_masked_columns`.
- `redact`: replaces PII-tagged column values with `[REDACTED]`.
- `block`: refuses queries whose output projection includes any PII-tagged column.

## SQL Function Allow-List (`AUTO_ONTOLOGY_ALLOWED_FUNCTIONS`)

A query may call:

1. functions the SQL parser knows (`SUM`, `DATE_TRUNC`, ...), unless they are on the deny-list;
2. other built-in functions on the dialect's list in `functions.py`: text, date, math, JSON, array, window, statistics and full-text functions that compute from their arguments alone;
3. functions you open by name: `AUTO_ONTOLOGY_ALLOWED_FUNCTIONS=net_price,app.fx_rate`. A bare name is allowed in any schema, a qualified one only there.

Everything else is refused, and the message names the setting. The deny-list always wins: functions that run SQL text (`query_to_xml`, `crosstab`, `ts_stat`), read files or settings (`pg_read_file`, `LOAD_FILE`, `current_setting`, `getenv`), take locks or move sequences cannot be opened. Server and session variables (`@@datadir`, `@a := 1`) are refused too. A function in a schema of your own is treated as yours even when it shares a built-in name (`app.lower(x)`).

Open only functions that read: the guard cannot see what a user-defined function does. Refused names are logged at `INFO`.

## Files as a Datasource

`add_datasource` and `auto-ontology-mcp add` take a path or a `file://` URL of a CSV, TSV, JSON (an array of objects), JSONL or XLSX file, or of a folder. Subfolders are not read.

| Rule | Detail |
| --- | --- |
| Who may read what | stdio and the CLI run as you and may read any file that is not hidden. Over HTTP only folders in `AUTO_ONTOLOGY_FILE_ROOTS` are readable, for adding and for re-scanning; the default is none |
| Links | Resolved to the real path before any check, so a link out of an allowed folder is refused |
| Hidden files | Never read, nor anything inside a hidden folder, unless that folder is itself listed in `AUTO_ONTOLOGY_FILE_ROOTS`. Hidden Excel sheets are skipped and reported |
| Network paths | `\\host\share` and `file://host/...` are refused before they are opened |
| Limits | 500 MB per file (100 MB for `.json` and `.xlsx`), 5,000,000 rows and 1,000 columns per table, 200 tables, 500 MB unpacked per workbook. XML document types and entities are refused |
| The copy | `~/.auto-ontology-mcp/files/<id>.sqlite`, readable only by you. It is built aside and swapped in when complete, so a failed conversion keeps the last good one. `auto-ontology-mcp remove` deletes it. Backups leave it out: run `scan` after a restore |
| Logs | Paths, table names and counts. Never values |

`AUTO_ONTOLOGY_ALLOW_DATASOURCE_TOOLS` and the access policy apply to files as to databases. Personal-data tagging works on file columns too, but the copy holds the values, as the source does.

## Source Authority & Ontology Rules

- Ingestor-submitted `authority` is stored as `claimed_authority`.
- An admin verifies it separately; conflict resolution then uses `verified_authority` and flags `authority_mismatch` when a source claimed a higher grade:

  ```bash
  auto-ontology-mcp verify-authority 3 secondary --by "Data Steward" --note "blog repost of the filing"
  ```

  MCP: `verify_source_authority(source_id=3, authority="secondary", verified_by="Data Steward")`.
- `audit_rules` classifies rules into `enforced_rules` (`required`, `enum`, `pattern`), `stored_only_rules` (`subclass_of`, `disjoint_with`, `cardinality`, `unit`, `iri`, `same_as`), and lists `violating_rows`. Patterns use Ontology Anything's Rust regex syntax: Unicode classes such as `\p{Lu}` and `\P{N}` are checked, the older `{"params": {"pattern": ...}}` form is read too, and a pattern Python cannot express (such as the script class `\p{Han}`) is skipped and listed in `stored_only_rules` with `reason: pattern_not_supported`, as Ontology Anything skips patterns it cannot compile:

  ```bash
  auto-ontology-mcp audit-rules --entity Person
  ```

## Change Detection & Selective Revalidation

- Re-ingesting an identical document is deduplicated by SHA-256 content hash; a revision replaces its passages in place, logs a `change_event`, and returns its `source_id`.
- `analyze_impact` names the facts, example queries, golden queries and registered reports a change touches; `revalidate_impacted` takes the same arguments and re-runs only those, counting the unrelated ones it skipped. `register_report` adds a recurring report to that tracking; `list_change_events` shows document, schema and metric changes.

```bash
auto-ontology-mcp impact --source-id 3 --table orders               # what the change touches
auto-ontology-mcp impact --source-id 3 --table orders --revalidate  # re-run only those
auto-ontology-mcp impact --term "Net Revenue" --datasource sales
```

## Sync Conflict After the Branches Have Converged

Fetch `origin/main` and compare it with the mission branch before resolving a sync conflict:

```sh
git fetch origin main
git merge-base HEAD origin/main
git log --left-right --oneline HEAD...origin/main -- MEMORY.md scripts/check_ship_guard_workflow.py scripts/ship_guard.sh tests/test_ship_guard.py
git log --oneline HEAD..origin/main
git merge origin/main
```

In workflow run #351 (AOM-265), the mission and `origin/main` both started at
`4be7f52df09e71e61bd7870bba882ff81f0fede4`, their common ancestor. The file logs
were empty on both sides and there were no main-only missions. Git reported
`Already up to date.` and produced no merge commit.

The run log identifies `ship/preconquer-gogoymh/797772d` as the stale ref it
tried to rebase. The commit in that name, `797772d`, is an ancestor of
`4be7f52`. Compared with that commit, main contains missions 177 through 184.
The stale remote ref was gone by the time of the investigation, so its exact tip
could not be verified.

| Conflict file | Original AOM-244 commit (`33511c3`) | Changes already in main |
| --- | --- | --- |
| `MEMORY.md` | Recorded the ship guard workflow rule. | `9d50df4` added the citation rule, `2734c1d` required one sync PR, and `3f672c8` added the blind evaluation rule. The original first rule survived. |
| `scripts/check_ship_guard_workflow.py` | Checked the registered ship guard and the PR sync step. | `2734c1d` updated its description and output for the single sync PR. |
| `scripts/ship_guard.sh` | Skipped shipping when the work branch changed no files. | `2734c1d` kept the no-change path and pending-marker cleanup, and stopped invoking the ship tool when a change was waiting. |
| `tests/test_ship_guard.py` | Covered the empty ship PR loop. | `2734c1d` covered the single PR path, repeat runs, branch divergence and fetch failure. |

Replaying the AOM-244 patch produces the same four conflicts as run #351:

```sh
git merge-tree --write-tree --merge-base=33511c3^ 4be7f52 33511c3
```

With both refs at the same commit, the ship guard leaves existing remote refs
alone and clears any pending sync marker. The regression test
`test_converged_branches_ignore_conflicting_stale_ship_branch` checks that
behavior with a stale ship branch that edits the same rule as main.

## Ontology Trilogy

```bash
ontology-anything extract minutes.pdf -f auto_ontology_mcp -o minutes.json
auto-ontology-mcp trilogy ingest minutes.json            # MCP: ingest_ontology_anything(payload=<file text>)
auto-ontology-mcp trilogy apply-lean lean_mappings.json  # MCP: apply_lean_mappings(mappings=<file text>)
```

Malformed JSON, an empty payload, or an entity, passage or join missing a required key is refused with a message naming what to fix; nothing is written. See [docs/trilogy/README.md](trilogy/README.md) for the payload shapes.
