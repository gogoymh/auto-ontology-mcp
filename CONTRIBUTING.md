# Contributing

Bug reports, fixes and new features are welcome. Every change reaches `main` through a pull request, and a pull request can be merged only after CI passes.

## Before you start

- For a bug, open an [issue](https://github.com/gogoymh/auto-ontology-mcp/issues) with the steps to reproduce it, what you expected and what happened. Include the tool name and its input if the bug is in an MCP tool.
- For a new tool, a new database dialect or a change to how the model is guided (`guidance.py`), open an issue first so we can agree on the approach before you write the code.
- Small fixes (typos, a failing edge case with a test) can go straight to a pull request.

## Set up and run the tests

```bash
git clone https://github.com/<your-account>/auto-ontology-mcp && cd auto-ontology-mcp
uv sync
uv run pytest
scripts/install-hooks.sh              # lint every commit and merge, like CI
```

`scripts/check.sh` runs `ruff check` over the whole repository. The CI `lint` job and the release workflow run this same script, so CI and your machine lint with the ruff version pinned in `uv.lock`. The hooks in `.githooks` call it before every commit and merge commit, so a lint error stops you locally instead of in CI. Tools that give each worktree its own hooks folder (Preconquer does) are covered too: `install-hooks.sh` adds a forwarding `pre-commit` or `pre-merge-commit` wherever one is missing, and every commit puts them back if the tool rebuilds that folder. It uses this worktree's `.venv/bin/ruff` only when its version matches `uv.lock`, so a worktree that has not been synced for a while still lints like CI. It never needs a dependency sync: otherwise (or in a worktree without `.venv`, such as a merge worktree) it uses the main checkout's `.venv/bin/ruff` when its version matches `uv.lock`, then `uvx ruff@<version in uv.lock>`, and only then `uv run ruff`. Run `scripts/check.sh --fix` to apply ruff's fixes.

The PostgreSQL tests are skipped unless `AO_TEST_PG_URL` points at a disposable database. CI runs them against PostgreSQL 17, so run them locally when your change touches SQL generation, validation or the catalog:

```bash
docker run -d --rm --name aomcp-pg -e POSTGRES_PASSWORD=pw -p 55432:5432 postgres:17
AO_TEST_PG_URL=postgresql+psycopg://postgres:pw@127.0.0.1:55432/postgres uv run --extra postgres pytest
```

## Benchmark and latency baseline

CI runs `benchmarks/run_benchmark.py --compare benchmarks/baseline.json --repeats 5` and fails when a quality score drops or when any p50 latency is more than 2.5x the baseline and more than 2 ms slower. The baseline is measured on GitHub-hosted runners, the same machines CI uses, so a laptop run is only a rough guide (`uv run python benchmarks/run_benchmark.py --compare benchmarks/baseline.json`).

When a change makes something slower on purpose, or a new task changes the scores, re-measure the baseline in the same pull request:

```bash
gh workflow run benchmark-baseline.yml --ref <your-branch>   # three runners, default mode and --semantic --iterations 10
gh run download <run-id> -n baseline -D benchmarks            # writes benchmarks/baseline.json
```

Pushing the branch as `baseline/<name>` starts the same workflow. Commit the new `benchmarks/baseline.json` and update the latency quoted in the README limits if `semantic_search` moved.

## Checks for SQL that runs and is wrong

`benchmarks/sql_pitfalls.json` scores `validate_sql` on pairs of a wrong and a right query for the same question. The sets are reported apart: `dev`, `holdout`, `blind`, `blind2`, `blind3` (clinic), `blind4` (school), `blind5` (library), `blind6` (permits) and `blind7` (fleet). In December 2026 dev and holdout read 100% and 93% while 17 new pairs on the same demo scored 18%: the checks had learned the items, not the mistakes. blind3 and blind4 were committed before the general checks and now score 100% with no false alarms; blind5 was written after those checks, on a schema they were not aimed at, and its first run is stored on the set as `first_contact` and copied into the README unedited. To keep the checks from learning the items again:

1. **Items first.** A new check starts with its benchmark items, wrong/right pairs and a few correct `clean` queries that look like the mistake, committed before the check in an earlier commit. Record the score of that commit in its message. A pull request whose check arrives without earlier items is sent back.
2. **General, not literal.** A check reads the query, the profile and the question. It never names a benchmark item id or matches the benchmark's SQL or question text; `tests/test_sql_pitfalls.py` fails when a `blind` to `blind7` id or SQL string appears under `src/`.
3. **No false alarm.** Every right and clean query of the gated sets stays silent. CI allows a mean of 50 ms per validation (`--max-mean-ms 50`); a local run is often faster.
4. **Name the fix.** Every warning says in one sentence which SQL shape answers the question.

```bash
uv run python benchmarks/sql_pitfalls.py --set all --verbose      # what each wrong query got
uv run python benchmarks/sql_pitfalls.py --set blind --min-recall 0.8 --max-false-positives 0 --max-mean-ms 50
```

When a set reaches 100%, measure a new schema written by someone who has not read the checks before calling the score general, and gate that set in CI as its own step. Do not change the checks to lift a first-contact score.

## Pull requests

1. Fork the repository and create a branch from `main`. Name it after the change (`fix-percent-warning`, not `patch-1`).
2. Keep one change per pull request. A bug fix and an unrelated refactor go in two pull requests.
3. Add or update tests in `tests/` for every behavior you change. A bug fix should come with a test that fails without the fix.
4. Update the README when a tool's input, output or behavior changes.
5. Leave the version alone. The maintainer bumps `pyproject.toml`, `__init__.py` and `uv.lock` when merging.
6. Fill in the pull request template: what changes, how you checked it, and what it still does not handle.

Pull requests are squash-merged, so the pull request title becomes the commit message on `main`. Write it as a sentence about the change (`Warn when a filter compares a percent column with a fraction`).

## Following upstream

This project derives from [NVIDIA Auto Ontology](https://github.com/NVIDIA/auto-ontology) (see [NOTICE](NOTICE)). `scripts/upstream_scout.py` lists the upstream pull requests merged since the last review, grouped by whether they touch code adapted here (`ported`), an area with a counterpart here (`related`) or upstream-only parts such as the web app (`other`):

```bash
python3 scripts/upstream_scout.py                    # digest since scripts/upstream_state.json
python3 scripts/upstream_scout.py --up-to-date       # exit 0 when there is nothing new
python3 scripts/upstream_scout.py --mark-reviewed SHA  # after filing tickets for the digest up to SHA
python3 scripts/upstream_scout.py --diff guidance.py   # upstream changes not yet ported into guidance.py
python3 scripts/upstream_scout.py --mark-synced guidance.py  # record the upstream head as ported there
```

Each entry under `ported` in `scripts/upstream_state.json` names an upstream path, the local files adapted from it and `synced`, the last upstream commit ported into them. `--diff FILE` shows only the upstream commits and diff after that commit, so you never reread pull requests that are already in.

A porting ticket ends with the file's commit:

1. Run `--diff FILE` and port what you need.
2. Run `--mark-synced FILE` (add `--at SHA` if you ported only up to an older commit) and commit the updated `scripts/upstream_state.json` in the same pull request.

Upstream history is kept as a blobless clone in `~/.cache/auto-ontology-mcp/` (a few MB). Port ideas, not code that is not Apache-2.0. When you adapt a new upstream file, add it to NOTICE and as a `ported` entry in `scripts/upstream_state.json`, with `synced` set to the upstream commit you ported from.

### Ontology Anything

[Ontology Anything](https://github.com/gogoymh/ontology-anything) writes this server's input (`-f auto_ontology_mcp`), so its changes are followed the same way with their own state file, `scripts/ontology_anything_state.json`. Its `related` table names the upstream paths this project depends on (the `auto_ontology_mcp` serializer, the CLI, the HTTP API, the skill, README and CHANGELOG), and `matches` keeps busy files such as README quiet unless a changed line mentions this server:

```bash
python3 scripts/upstream_scout.py --state scripts/ontology_anything_state.json                         # digest
python3 scripts/upstream_scout.py --state scripts/ontology_anything_state.json --up-to-date --relevant  # exit 0 when nothing here to follow
python3 scripts/upstream_scout.py --state scripts/ontology_anything_state.json --mark-reviewed
```

Once a day `scripts/ontology_anything_probe.sh` runs that check. When something changed, a mission updates this repository and records the reviewed commit, and `scripts/ontology_anything_pr.sh` then opens a pull request against `main` holding only that mission's changes. A day that needs no change here opens no pull request.

### Meta Ontology Lean

[Meta Ontology Lean](https://github.com/gogoymh/meta-ontology-lean) checks mappings between ontologies in Lean and exports them as this server's `save_concept` and `set_relationship` tool arguments, so its changes are followed with `scripts/meta_ontology_lean_state.json`. Its `related` table names the upstream paths this project follows (`MetaOntology/Engine/Export.lean`, `contracts/auto-ontology-mcp/`, `contracts/README.md`, `scripts/trilogy_store.py`, `scripts/trilogy.sh`, `scripts/contracts.sh`, `docs/trilogy/`, `skills/meta-ontology/`, `Main.lean` and `README.md`), and `matches` keeps shared files quiet unless a changed line touches this server's contract:

```bash
python3 scripts/upstream_scout.py --state scripts/meta_ontology_lean_state.json                         # digest
python3 scripts/upstream_scout.py --state scripts/meta_ontology_lean_state.json --up-to-date --relevant  # exit 0 when nothing here to follow
python3 scripts/upstream_scout.py --state scripts/meta_ontology_lean_state.json --mark-reviewed
```

Once a day `scripts/meta_ontology_lean_probe.sh` runs that check. When something changed, a mission updates this repository and records the reviewed commit, and `scripts/meta_ontology_lean_pr.sh` opens a pull request against `main` on `meta-ontology-lean/<sha>` holding only that mission's changes. A day that only records the reviewed commit opens no pull request.

## Safety rules for changes

The server connects to other people's databases. A change must not:

- let `run_sql` or any probe write to a connected database. The SQL guard, the read-only connection and the rollback in [Safety](README.md#safety) all stay in place.
- send data anywhere other than the MCP client that asked for it.
- add a dependency that needs a model API key.

## License

By submitting a pull request, you agree that your contribution is licensed under the [Apache License 2.0](LICENSE), as section 5 of the license describes.
