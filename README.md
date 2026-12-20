<div align="center">

# Auto Ontology MCP

<img alt="Auto Ontology MCP: a semantic layer your AI assistant builds and queries. Works with Claude, Codex, OpenClaw, Hermes and any MCP client." src="docs/assets/banner.png" width="100%">

<p>
  <a href="https://github.com/gogoymh/auto-ontology-mcp/stargazers"><img src="https://img.shields.io/github/stars/gogoymh/auto-ontology-mcp?style=social" alt="GitHub stars"></a>
  <a href="https://github.com/gogoymh/auto-ontology-mcp/actions/workflows/ci.yml"><img src="https://github.com/gogoymh/auto-ontology-mcp/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="License: Apache-2.0"></a>
  <img src="https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12+">
  <a href="https://modelcontextprotocol.io"><img src="https://img.shields.io/badge/MCP-stdio%20%7C%20streamable%20HTTP-8250df" alt="MCP: stdio and streamable HTTP"></a>
  <a href="https://glama.ai/mcp/servers/gogoymh/auto-ontology-mcp"><img src="https://glama.ai/mcp/servers/gogoymh/auto-ontology-mcp/badges/score.svg" alt="gogoymh/auto-ontology-mcp MCP server"></a>
</p>

<p>
  <a href="#quick-start">Quick start</a> ·
  <a href="#see-it-in-action">Demo</a> ·
  <a href="#personal-knowledge-base">Knowledge base</a> ·
  <a href="#tools">Tools</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#safety">Safety</a> ·
  <a href="https://github.com/gogoymh/ontology-anything">Ontology Anything</a> ·
  <a href="#the-ontology-trilogy">Trilogy</a> ·
  <a href="#citation">Cite</a>
</p>

<a href="https://github.com/gogoymh/auto-ontology-mcp"><img src="docs/assets/star.gif" width="380" alt="Animation: a cursor clicks the Star button and it turns into Starred"></a>

</div>

**Auto Ontology MCP** (`auto-ontology-mcp`) brings [NVIDIA Auto Ontology](https://github.com/NVIDIA/auto-ontology)'s semantic layer to any MCP client, for two jobs:

- **Ask your databases.** Point it at a database or files, and your MCP client's model builds Terms, reviews joins, and answers with SQL checked against the ontology and live data.
- **Keep a personal knowledge base.** Share receipts, papers, notes, or photos; the store saves typed records, linked concepts, searchable passages, and provenance, with originals in Obsidian.

Upstream Auto Ontology hosts its own LLMs (NVIDIA NIM) behind Next.js, FastAPI, and Postgres. Here, your MCP client's model handles every language step (no model server or API key), while this server runs profiling, key inference, SQL validation, and read-only queries in local SQLite.

> [!TIP]
> **Structured LLM Wiki.** Like Karpathy's [LLM Wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f), sources compile into Obsidian—backed by SQL tables, typed links, and quotes via `export_wiki` ([details](#personal-knowledge-base)).

## Why

Text-to-SQL fails quietly: the query runs, a number comes back, and nothing says it is wrong.

| ❌ A model reading a raw schema | ✅ The same model with Auto Ontology MCP |
| --- | --- |
| Guesses between `billing_city_id` and `delivery_city_id` for "the customer's state" | Gets reviewed join paths with the default role and alternatives spelled out |
| Joins `customers.customer_id = orders.order_id` because integer IDs overlap | `validate_sql` rejects the join and names the relationship in the ontology |
| Filters `state_name = 'pennsylvania'` or `discount_pct > 20` (stored as `'Pennsylvania'` and `0..0.3`) | Probes real values and column ranges before running, suggesting `'Pennsylvania'` and `0.2` |
| Inflates totals across a 1:N join, or aggregates order lines and product tags in one `SELECT` | Flags one-to-many fan-out and multi-branch chasm traps, prompting separate subqueries |
| Writes `WHERE id NOT IN (SELECT manager_id FROM employees)` and gets 0 rows because of `NULL` | Flags nullable `NOT IN` (25% `NULL`) and gives the `NOT EXISTS` rewrite |
| Counts all rows for "unfinished repairs" or "excluding returned orders" | Warns in English and Korean when a state filter is missing or reversed |
| Sums retired knowledge rows after rent was corrected or a fare retracted | Flags unfiltered superseded/retracted rows and offers `run_sql(current=true)` |
| Answers "return on ad spend" with a revenue column, or cites `587` beside rows holding `17,999` | `check_answerable` abstains on missing metrics; `check_answer` flags unbacked or retired figures |

## Quick start

You need [uv](https://docs.astral.sh/uv/getting-started/installation/).

**1. Set up the demos** (or skip to [your own database](#connect-your-database)). Creates the synthetic retail database and stores three demo documents in the knowledge store, with originals in `~/.auto-ontology-mcp/wiki/knowledge/originals`:

```bash
uvx --from git+https://github.com/gogoymh/auto-ontology-mcp auto-ontology-mcp demo
```

To upgrade a cached `uvx` install later, run once with `--refresh` (for example `uvx --refresh --from git+https://github.com/gogoymh/auto-ontology-mcp auto-ontology-mcp --version`) and restart your client; existing stores upgrade automatically on open.

**2. Connect your client.** One click for Cursor or VS Code:

<p>
  <a href="https://cursor.com/en/install-mcp?name=auto-ontology&config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyItLWZyb20iLCJnaXQraHR0cHM6Ly9naXRodWIuY29tL2dvZ295bWgvYXV0by1vbnRvbG9neS1tY3AiLCJhdXRvLW9udG9sb2d5LW1jcCJdfQ%3D%3D"><img src="https://cursor.com/deeplink/mcp-install-dark.svg" alt="Install in Cursor" height="32"></a>
  <a href="https://insiders.vscode.dev/redirect?url=vscode%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522auto-ontology%2522%252C%2522command%2522%253A%2522uvx%2522%252C%2522args%2522%253A%255B%2522--from%2522%252C%2522git%252Bhttps%253A%252F%252Fgithub.com%252Fgogoymh%252Fauto-ontology-mcp%2522%252C%2522auto-ontology-mcp%2522%255D%257D"><img src="https://img.shields.io/badge/VS_Code-Install_Server-0098FF?style=for-the-badge&logo=visualstudiocode&logoColor=white" alt="Install in VS Code" height="32"></a>
</p>

For other clients, copy a snippet below (`auto-ontology-mcp config` prints them with absolute paths when `uvx` is not on a GUI app's `PATH`):

<details open>
<summary><b>Claude Code</b></summary>

```bash
claude mcp add auto-ontology -- uvx --from git+https://github.com/gogoymh/auto-ontology-mcp auto-ontology-mcp
```
</details>
<details>
<summary><b>Codex CLI</b></summary>

Add to `~/.codex/config.toml`:
```toml
[mcp_servers.auto-ontology]
command = "uvx"
args = ["--from", "git+https://github.com/gogoymh/auto-ontology-mcp", "auto-ontology-mcp"]
```
</details>
<details>
<summary><b>OpenClaw</b></summary>

Save in OpenClaw's MCP registry ([docs](https://docs.openclaw.ai/cli/mcp/registry)) while the local Gateway is stopped, then restart it:
```bash
openclaw mcp set auto-ontology '{"command":"uvx","args":["--from","git+https://github.com/gogoymh/auto-ontology-mcp","auto-ontology-mcp"]}'
openclaw mcp list
```
</details>
<details>
<summary><b>Hermes Agent</b></summary>

Add to `~/.hermes/config.yaml` ([docs](https://hermes-agent.nousresearch.com/docs/user-guide/features/mcp)), then run `/reload-mcp` (set `env.AUTO_ONTOLOGY_HOME` if using a custom store path):
```yaml
mcp_servers:
  auto_ontology:
    command: "uvx"
    args: ["--from", "git+https://github.com/gogoymh/auto-ontology-mcp", "auto-ontology-mcp"]
```
</details>
<details>
<summary><b>Cursor</b></summary>

Add to `~/.cursor/mcp.json`:
```json
{"mcpServers": {"auto-ontology": {"command": "uvx", "args": ["--from", "git+https://github.com/gogoymh/auto-ontology-mcp", "auto-ontology-mcp"]}}}
```
</details>
<details>
<summary><b>VS Code</b></summary>

Add to `.vscode/mcp.json`:
```json
{"servers": {"auto-ontology": {"type": "stdio", "command": "uvx", "args": ["--from", "git+https://github.com/gogoymh/auto-ontology-mcp", "auto-ontology-mcp"]}}}
```
</details>
<details>
<summary><b>Claude Desktop</b></summary>

Add to `claude_desktop_config.json` and restart Claude Desktop:
```json
{"mcpServers": {"auto-ontology": {"command": "uvx", "args": ["--from", "git+https://github.com/gogoymh/auto-ontology-mcp", "auto-ontology-mcp"]}}}
```
</details>
<details>
<summary><b>ChatGPT and claude.ai (remote)</b></summary>

Expose the streamable HTTP transport with a random token over an HTTPS tunnel:
```bash
uvx --from git+https://github.com/gogoymh/auto-ontology-mcp auto-ontology-mcp \
  serve --transport http --port 8765 --token "$(openssl rand -hex 24)"
cloudflared tunnel --url http://127.0.0.1:8765      # or: ngrok http 8765
```
Register `https://<tunnel-host>/<token>/mcp` (or pass `Authorization: Bearer <token>` / `?key=<token>`). ChatGPT deep-research connectors use the built-in `search` and `fetch` tools; write tools require developer mode.
</details>

**3. Ask.** Try these in order:

1. *"Use auto-ontology to build the ontology for the demo datasource: review the proposed joins, model every table, then save useful SQL attributes."* (or pick the `build_ontology` prompt)
2. *"Which states brought in the most delivered revenue in 2024?"*
3. *"What was return on ad spend last quarter?"* — reports that ad spend is not in the schema.
4. *"Why did Midwest revenue fall in 2024?"* — combines SQL numbers from `demo` with reasons cited from the demo documents.
5. Attach a receipt, article, or book notes and say *"Remember this."* (or pick the `remember` prompt). See [Personal knowledge base](#personal-knowledge-base).
6. *"Export my knowledge base for Obsidian."* — `export_wiki` writes linked pages to `~/.auto-ontology-mcp/wiki/knowledge`.

## See it in action

`auto-ontology-mcp demo` sets up one fictional retail store across an 11-table database (`demo`, 3,200 orders) and three store documents in `knowledge` (`--remove` cleans everything up; `--no-knowledge` creates only the database). Tool traces below come from [`tests/test_demo.py`](tests/test_demo.py).

- **1. Structured data (`demo`)**: Checks answerability, resolves `delivery_city_id` vs. `billing_city_id` role notes, catches a wrong join and lowercase `'pennsylvania'` in `validate_sql`, verifies `316.80` with `check_answer`, and refuses unanswerable ROAS questions.
- **2. Unstructured documents (`knowledge`)**: Saves originals in Obsidian, answers tag definitions via `search_text`, and combines FTS5 `bm25` search with `WITH RECURSIVE` graph walks over `term_relations`.
- **3. Both together**: Joins monthly Midwest order drops in `demo` with fulfilment cutover and stockout causes, open action items, and merchandising tag policies in `knowledge`.

<details>
<summary><b>View the full tool-by-tool session transcripts</b></summary>

```text
# 1. Structured data: the retail database
You     What was revenue for the sushi roll flash drive in Pennsylvania in June 2024?
Model   → check_answerable(entities=["revenue", "sushi roll flash drive", "Pennsylvania"])
          verdict: answerable (Order Line › Revenue, products.product_name, states.state_name)
        → get_query_context(terms=["Order Line", "Product", "State", "Order"])
          join path: order_lines → products; order_lines → orders → customers → cities → states
          role note: customers.delivery_city_id = cities.city_id (default); other: billing_city_id
        → validate_sql(first draft)
          ✗ Join customers.customer_id = orders.order_id is not how the ontology joins these tables.
          ! No row has states.state_name = 'pennsylvania'. Close real values: 'Pennsylvania'.
        → run_sql(fixed query) → revenue 316.8, order_lines 4 (draft Terms noted)
        → check_answer(draft reply, query_id) → ok: 316.80 is backed by the rows

You     What was return on ad spend for the sushi roll flash drive?
Model   → check_answerable(...) → verdict: partially_answerable, not covered: "ad spend"

# 2. Unstructured data: the store's documents
You     What led to the Midwest sales decline, and which product problems sent products back?
Model   → run_sql(datasource="knowledge", sql="WITH RECURSIVE chain AS (... term_relations ...)")
          Fulfilment Cutover → Delivery Delay → Fewer Repeat Orders ← September Stockout
        → run_sql(datasource="knowledge", sql="SELECT t.name, p.heading, snippet(passages_fts, ...)
              FROM passages_fts ... WHERE passages_fts MATCH '\"returns\"* OR \"back\"' ...")
          Wobbling Chair Base (Office Chair), Ear Cushion Cracking (Noise Cancelling Headphones)

# 3. Structured and unstructured together
You     Do bestseller products sell more?
Model   → run_sql(datasource="demo", ...)   bestseller: 7 products, avg 1,309 units; other: 11, avg 1,365
        → search_text("bestseller")         "It is a placement decision and does not mean the product sells the most units."
```
</details>

## What it does

| Capability | Summary |
| --- | --- |
| **Catalog and profiling** | Extracts tables, columns, keys, comments, and partition keys via SQLAlchemy; samples top values, null rates, ranges, dates, small enums, and delimited list columns (`'SLE, RA'`). |
| **Key inference** | Detects undeclared primary/foreign keys by naming rules and SQL value containment, including role pairs (`billing_` vs. `delivery_`), self-references, and bridge tables. |
| **Modeling & SQL attributes** | Feeds tables with samples and keys to your client's model to build Terms, and mines reusable filters, measures, and joins from verified queries (test-run before saving). |
| **Answerability** | Matches entities to Terms, SQL attributes, glossary interpretations, and stored values, then verifies whether tables connect row-to-row or only at a shared parent ([details](docs/validation-and-safety.md#answerability-and-join-path-resolution)). |
| **Validation** | Catches unknown columns/joins, partial composite keys, near-miss literals, list `=`, percent-vs-fraction bugs, 1:N fan-out and multi-branch chasm traps, dropped EN/KO question filters, 6 AST pitfalls, and 2 profile-backed `NULL` traps ([full rule list](docs/validation-and-safety.md#sql-validation-rules-validate_sql-and-run_sql)). |
| **Governance** | Tracks `draft`, `certified`, and `deprecated` status (edits reset `certified` to `draft`), source authority verification, golden-query staging, and selective change-impact revalidation. |
| **Knowledge store & search** | Stores typed entities, linked concepts, full-text passages (FTS5 `bm25` + optional local hybrid vectors), and Obsidian originals with in-place updates and YAML/JSON portability ([guide](docs/knowledge-base.md)). |

Results of scanning the demo database (`auto-ontology-mcp demo`):

| Undeclared foreign keys in the demo | Found and auto-accepted | Proposed for review | Reported as unlinked |
| :---: | :---: | :---: | :---: |
| 9 | 7 | 1 (`employees.manager_id`, a self reference) | 1 (`orders.sales_rep_id`, no name match) |

## Connect your database

```bash
uvx --from git+https://github.com/gogoymh/auto-ontology-mcp --with "psycopg[binary]" auto-ontology-mcp \
  add shop "postgresql+psycopg://readonly_user:pass@host:5432/db" --schemas sales,geo
```

Pass the same `--with` driver in your MCP client's `args` (or `uv sync --extra postgres|mysql|duckdb|oracle|semantic|all` in a local clone), or let the model call `add_datasource`:

| Database | URL | Driver (`uvx --with`) |
| --- | --- | --- |
| SQLite | `sqlite:////absolute/path/file.db` | built in |
| PostgreSQL | `postgresql+psycopg://user:pass@host:5432/db` | `psycopg[binary]` |
| MySQL / MariaDB | `mysql+pymysql://user:pass@host:3306/db` | `pymysql` |
| DuckDB | `duckdb:////absolute/path/file.duckdb` | `duckdb-engine` |
| Oracle | `oracle+oracledb://user:pass@host:1521/?service_name=ORCLPDB1` | `oracledb` |

### No database? Connect files

Point `add` or `add_datasource` at a CSV, TSV, JSON, JSONL, or XLSX file (or folder):

```bash
auto-ontology-mcp add sales ~/Documents/sales           # one table per file, one per Excel sheet
auto-ontology-mcp scan sales                            # refresh after source files change
```

Files are imported into a private read-only SQLite copy under `~/.auto-ontology-mcp/files` preserving leading zeros (`00123`), account strings, UTF-8/CP949 encodings, and messy headers cleanly. Over HTTP, file access is disabled unless folders are allow-listed in `AUTO_ONTOLOGY_FILE_ROOTS` ([file access rules](docs/operations.md#files-as-a-datasource)). For Parquet, connect a DuckDB view.

### One query, several sources

Pass `datasource="*"` or `"demo,targets,knowledge"` to `search_ontology`, `check_answerable`, and `get_query_context` to inspect `cross_source_joins`, then qualify tables by datasource in SQL:

```sql
SELECT s.state_name, t.goal
FROM demo.states s
JOIN targets.targets t ON t.state = s.state_name
```

SQLite and file datasources attach read-only; remote engines copy up to `AUTO_ONTOLOGY_CROSS_SOURCE_ROWS` rows (refusing rather than truncating above the cap) with safe single-table filter pushdown, full pitfall validation, per-source RBAC, and PII masking. Tested on SQLite, PostgreSQL 17, DuckDB, and Oracle (`AO_TEST_ORACLE_URL`).

### Large schemas

Filter multi-thousand-table schemas with case-insensitive globs (`*`, `?`, `%`, literal `_`, `schema.table`, `!exclude`) via `--tables`, `tables=[...]`, or `AUTO_ONTOLOGY_SCAN_TABLES`.

<details>
<summary><b>Table filter precedence, partitioned tables, and Oracle notes</b></summary>

- **Filter behavior**: Call `tables` overrides the datasource's saved filter, then `AUTO_ONTOLOGY_SCAN_TABLES`, then `*`. Previously modeled tables outside a narrower filter stay in the catalog; `knowledge` is never filtered.
- **Partitions**: Declared partition keys are recorded on PostgreSQL, MySQL/MariaDB, and Oracle, and PostgreSQL child partitions (`events_2024`) fold into their parent (`partitions_folded`).
- **Oracle notes**: Requires Oracle 12.1+ (`FETCH FIRST n ROWS ONLY`). Uses `python-oracledb` thin mode by default; set `AUTO_ONTOLOGY_ORACLE_CLIENT_LIB` to an Instant Client path (or `1`) for native network encryption. Pass `--schemas HR,SALES` to scan beyond the login schema.
</details>

## Personal knowledge base

The built-in `knowledge` datasource (`~/.auto-ontology-mcp/knowledge.sqlite`) gives your assistant a structured, citable memory alongside your Obsidian vault:

| Part | What it holds | Example |
| --- | --- | --- |
| **Entity** | Typed tables and foreign-key references for facts you count, sum, or compare | `Receipt`: `paid_on`, `merchant` → `Merchant`, `category`, `total_krw` |
| **Concept** | One-line definition, markdown body, and typed relations (`is_a`, `part_of`, `causes`, ...) | `Spaced Repetition` `is_a` `Learning Technique`, `related_to` `Forgetting Curve` |
| **Passage** | Full-text indexed excerpts and section summaries linked to Terms and headings | *Make It Stick*, ch. 2: "Retrieval practice beats rereading." |
| **Source** | Provenance (locator, quote, authority) and vault path to the full original in Obsidian | `IMG_2041.jpg`, line 3; `originals/Make It Stick ch2.md` |

- **Vault indexing & in-place updates**: `index_vault` indexes existing Obsidian Markdown notes, headings, `[[links]]`, and tags without an LLM, skipping unchanged hashes. Revising a document updates passages in place, preserves old annotated originals, and tracks `supersede`/`retract` fact history (`run_sql(current=true)`).
- **Unified SQL + FTS + Wiki export**: Join entity tables, `term_relations` (`WITH RECURSIVE`), and FTS5 `passages_fts` in one validated SQL query, export everything to Obsidian with `export_wiki`, or chat from messaging apps via OpenClaw and Hermes Agent.

See **[docs/knowledge-base.md](docs/knowledge-base.md)** for the complete guide: Obsidian `original`/`original_text`/`original_file` rules, `index_vault` internals, source revisions, FTS + SQL mirror queries, fact history, LLM Wiki comparison, and chat agent examples.

<details>
<summary><b>Lexical vs. hybrid semantic search and embedding model benchmarks</b></summary>

- Search is lexical by default (FTS5 matches words and prefixes, not meaning). Install the optional `semantic` extra (`fastembed` + `sqlite-vec`) to enable local hybrid vector search for synonyms, paraphrases and multilingual queries without external API keys. On the built-in benchmark it lifts recall@3 on synonym, paraphrase and Korean-English queries from 0.40 to 0.96 and raises query latency from p50 2.9 ms to 6.4 ms, about 3.5 ms more (`uv run python benchmarks/run_benchmark.py --semantic --iterations 10`, median of three 4-vCPU GitHub Actions runners on 2026-11-28, kept in `benchmarks/baseline.json`).
- Save missed domain phrases as synonyms (`update_term`, suggested automatically in `learn.candidates`), or opt into `mpnet` via `AUTO_ONTOLOGY_EMBEDDING_MODEL=mpnet`:

| Model | Recall@3 | Negatives | `check_answerable` precision | `check_answerable` recall | Disk | Load | p50 |
|---|---:|---:|---:|---:|---:|---:|---:|
| MiniLM-L12 (default) | 0.96 | 1.00 | 1.00 | 0.36 | 252 MB | 0.6 s | 15.5 ms |
| mpnet-base | 1.00 | 1.00 | 1.00 | 0.43 | 1127 MB | 0.9 s | 22.8 ms |

Measured with `uv run --extra semantic python scripts/check_semantic_recall.py --model mpnet` and `scripts/check_answerable_precision.py --model mpnet` on 53 Korean phrases (28 covered, 25 uncovered). A vector hit covers a phrase only when it clears the larger of the model floor and the matched name's noise level by a per-model margin, 0.30 for MiniLM and 0.40 for mpnet, keeping precision at 1.0. MiniLM stays the default: at the same precision mpnet covers 2 more of the 28 phrases and finds "주문 상태" in search, for 4.5 times the disk.
</details>

<!-- ontology-trilogy:start -->
<!-- Generated by docs/trilogy/build.py of meta-ontology-lean. Change it there and run install again. -->
## The Ontology Trilogy

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/trilogy/auto-ontology-mcp/trilogy-dark.svg">
  <img alt="The Ontology Trilogy, chapter III of III. I Ontology Anything extracts, II Meta Ontology Lean verifies, III Auto Ontology MCP serves. property_graph goes from I to II, checked mappings from II to III, records, concepts and passages from I to III, and schemas and known keys flow back from III to I." src="docs/trilogy/auto-ontology-mcp/trilogy-light.svg" width="100%">
</picture>

Auto Ontology MCP is chapter III of the Ontology Trilogy: three open projects that take a group's raw data to knowledge an AI assistant can query and cite. Each works on its own, and each reads what the others write, so together they run as one loop.

| | Project | What it does | Passes on |
|:-:|---|---|---|
| I | [Ontology Anything](https://github.com/gogoymh/ontology-anything) | Turns any file into an ontology, with the source of every fact | `property_graph` to II, `auto_ontology_mcp` records to III |
| II | [Meta Ontology Lean](https://github.com/gogoymh/meta-ontology-lean) | Checks the mappings between groups' ontologies, with Lean as a judge | checked mappings to III |
| III | **Auto Ontology MCP** (this repository) | Keeps ontologies and facts in a store an AI assistant queries with checked SQL and search | schemas and known keys back to I |
<!-- ontology-trilogy:end -->

See **[docs/trilogy/README.md](docs/trilogy/README.md)** for CLI workflows, folder `--merge` and vault filename rules, temporal `read_fact` fields, `--known-entities` round-trips, and Lean verification payloads.

<details>
<summary><b>Extracting files with Ontology Anything (I → III) and applying Lean mappings (II → III)</b></summary>

**Pair it with [Ontology Anything](https://github.com/gogoymh/ontology-anything).** Its Rust CLI and HTTP/gRPC engine turn text, JSON/YAML/TOML/XML, PDF, Office, HWP, e-mail, SQLite/SQL dumps, Parquet/Avro/Arrow, dBase, Shapefile, SPSS and Stata files, RDF (Turtle, TriG, JSON-LD), graphs (GraphML, GEXF, DOT, Mermaid), code, server logs, subtitles, BibTeX, Obsidian notes, archives, images, audio and video into a schema-checked ontology with source locators ([every input format](https://github.com/gogoymh/ontology-anything/blob/main/docs/inputs.md)).

```bash
ontology-anything extract demo.mp4 -f auto_ontology_mcp --source-uri file://demo.mp4 -o demo.json
auto-ontology-mcp trilogy ingest demo.json

# Offline Obsidian vault note (marked already_modeled for index_vault):
ontology-anything extract ~/vault/Projects/Alpha.md --offline -f auto_ontology_mcp --vault-root ~/vault -o alpha.json
auto-ontology-mcp trilogy ingest alpha.json

# Feed schemas and current natural keys back to Ontology Anything:
auto-ontology-mcp export knowledge --format json --known-entities -o store.json
ontology-anything extract minutes.pdf --schema store.json --known-entities store.json -f auto_ontology_mcp
```

**Connect groups with [Meta Ontology Lean](https://github.com/gogoymh/meta-ontology-lean).** Apply Lean-checked `term_relations` and `relationships` (carrying `proof_id` and SHA-256 provenance, separating formal proof status from live join containment) in one call via `apply_lean_mappings` or `auto-ontology-mcp trilogy apply-lean`.
</details>

## Tools

| Stage | Tools |
| --- | --- |
| Status & connect | `check_readiness`, `add_datasource`, `scan_datasource` |
| Model & joins | `get_modeling_worklist`, `save_table_terms`, `update_term`, `save_glossary`, `list_relationships`, `set_relationship`, `find_join_path` |
| SQL attributes | `suggest_sql_attributes`, `save_sql_attribute` |
| Explore | `search_ontology`, `get_term`, `describe_table`, `lookup_values` |
| Answer | `check_answerable`, `get_query_context`, `validate_sql`, `run_sql`, `check_answer`, `save_example_query` |
| Knowledge store | `define_entity`, `add_records`, `edit_records`, `save_concept`, `save_passages`, `index_vault`, `search_text`, `get_source`, `list_terms`, `recent_changes`, `export_wiki`, `read_fact` |
| Governance & Trilogy | `list_conflicts`, `resolve_conflict`, `audit_rules`, `verify_source_authority`, `export_ontology`, `import_ontology`, `ingest_ontology_anything`, `apply_lean_mappings` |
| Staging & impact | `save_golden_query`, `stage_changes`, `analyze_impact`, `revalidate_impacted`, `register_report`, `list_change_events` |
| ChatGPT connectors | `search`, `fetch` |

- **Safe autonomous writes (`stage_changes`)**: Snapshot both stores with `begin`, let an agent modify mappings or records, and run `finish` to commit only if every registered golden query holds and disputed facts do not jump (preserving concurrent sessions' writes on rollback; see [docs/migration-and-recovery.md](docs/migration-and-recovery.md#3-shared-store-staging--crash-recovery)).
- **Selective revalidation**: `scan_datasource` logs `schema_diff` events, and `analyze_impact` / `revalidate_impacted` re-run only the golden queries and reports touched by a revised document, table, or Term ([docs/operations.md](docs/operations.md#change-detection--selective-revalidation)).
- **Prompts, annotations, and toolsets**: Prompts `build_ontology`, `answer_question`, `remember`, `review_ontology`; resource `ontology://guide`; MCP `readOnlyHint`/`destructiveHint` annotations. Set `AUTO_ONTOLOGY_TOOLSETS=answer` (or `AUTO_ONTOLOGY_TOOL_PRESET` in [docs/operations.md](docs/operations.md#tool-presets-auto_ontology_tool_preset)) to trim `tools/list` from ~105 KB to ~20 KB for read-only Q&A clients.

## How it works

<!-- ontology-trilogy-figure:start -->
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/trilogy/auto-ontology-mcp/how-dark.svg">
  <img alt="How Auto Ontology MCP works: you share receipts, papers, notes and screenshots, plus auto_ontology_mcp output from Ontology Anything and checked mappings from Meta Ontology Lean. The model in your MCP client (Claude Code, Codex, Cursor, VS Code, OpenClaw, Hermes, the Claude and ChatGPT apps) does every language step. The server scans, infers keys, checks answerability, validates SQL and runs it read-only, and keeps ontology.db, knowledge.sqlite with full-text search and an Obsidian vault on your machine. Connected databases are only read." src="docs/trilogy/auto-ontology-mcp/how-light.svg" width="100%">
</picture>
<!-- ontology-trilogy-figure:end -->

```mermaid
flowchart LR
    U([You]) <--> M["Your MCP client's model<br/>names Terms, reviews joins,<br/>extracts entities, writes SQL"]
    M <-- "MCP (stdio / HTTP)" --> S["Auto Ontology MCP<br/>scans, profiles, infers keys,<br/>validates, stores, runs read-only"]
    S <--> O[("ontology.db")]
    S <-- "validated writes" --> K[("knowledge.sqlite + FTS5")]
    S -- "originals & wiki" --> V[("Obsidian vault")]
    S -- "read-only" --> D[("Your databases")]
```

| Step | NVIDIA Auto Ontology | Auto Ontology MCP |
| --- | --- | --- |
| Schema, profiling & FK inference | Ingestion service + LLM + vector search + SQL probes | Server (`scan_datasource`): naming rules + SQL containment probes; ambiguous cases go to your model |
| Terms & SQL attributes | Hosted LLM + warehouse query-log mining | Client model via `get_modeling_worklist`; server mines verified queries and test-runs candidates |
| Answerability, SQL & verification | Hosted LLM + embedding search + database probes | Client model writes SQL; server runs lexical/hybrid matching, `validate_sql` probes, and `check_answer` |
| Storage & knowledge | Postgres + pgvector (databases only) | Local SQLite + FTS5 (optional `sqlite-vec`), writable document knowledge store, and Obsidian export |

- **SQL pitfalls & answer checking**: Tested across 10 benchmark sets in `benchmarks/sql_pitfalls.py` with 0 false alarms on valid queries. Even when a tuned set reaches 100% (`blind5` caught 6 of 18 on its first run before the five question checks raised it to 18 of 18), unseen schemas are reported at first-contact transfer (`blind7`: 13 of 17 caught, 0 of 36 false alarms). `check_answer` verifies every cited figure against returned rows and flags retired knowledge-store facts. Full benchmark table and rules: **[docs/validation-and-safety.md](docs/validation-and-safety.md)**.

## Safety

The server writes only to `~/.auto-ontology-mcp/knowledge.sqlite` via parameterized knowledge tools (`run_sql` cannot write anywhere). Connected databases are protected by three read-only layers:

1. **SQL guard**: Single `SELECT`/`WITH`/set query only; blocks DML/DDL, file/network functions, unapproved UDFs (`AUTO_ONTOLOGY_ALLOWED_FUNCTIONS`), uncatalogued row sources, and Oracle `DBMS_*`/`UTL_*`/system-schema/URI/sequence calls.
2. **Read-only driver sessions**: Opens SQLite (`mode=ro`), PostgreSQL, DuckDB, MySQL, and Oracle (`SET TRANSACTION READ ONLY`) in read-only mode (still use a read-only DB account, especially on Oracle where `PRAGMA AUTONOMOUS_TRANSACTION` can bypass transaction flags).
3. **Unconditional rollback & limits**: Every transaction rolls back; queries time out at 30 s and cap at 500 rows; non-localhost HTTP requires `--token`.

- **Personal data (PII)**: Columns named like `email`, `phone`, `ssn`, or `card_number` (plus `AUTO_ONTOLOGY_PII_COLUMNS` globs and inherited view lineage, including views over filtered-out tables) are never profiled or value-probed. Tagging a column rewrites `ontology.db`, clears its WAL, and masks literals and database errors across query logs, join probes, SQL attributes, and concept bodies. Full specification: **[docs/validation-and-safety.md#personal-data-pii-protection](docs/validation-and-safety.md#personal-data-pii-protection)** and **[docs/operations.md](docs/operations.md)**.

> [!WARNING]
> Datasource URLs sit in `~/.auto-ontology-mcp/ontology.db` unless migrated via `auto-ontology-mcp credentials migrate` ([docs/migration-and-recovery.md](docs/migration-and-recovery.md)). Use a read-only database user, and set `AUTO_ONTOLOGY_ALLOW_DATASOURCE_TOOLS=0` on shared hosts.

## Configuration

<details>
<summary>Environment variables</summary>

| Variable | Default | Meaning |
| --- | --- | --- |
| `AUTO_ONTOLOGY_HOME` | `~/.auto-ontology-mcp` | Directory for `ontology.db`, `knowledge.sqlite`, file copies, and demo data |
| `AUTO_ONTOLOGY_STORE` | `$AUTO_ONTOLOGY_HOME/ontology.db` | Ontology store path |
| `AUTO_ONTOLOGY_VAULT` | unset | Obsidian vault root (`auto-ontology/` subfolder used; defaults to `$AUTO_ONTOLOGY_HOME/wiki/knowledge`) |
| `AUTO_ONTOLOGY_MAX_ROWS` | `500` | Maximum rows `run_sql` returns |
| `AUTO_ONTOLOGY_QUERY_TIMEOUT_S` | `30` | Per-query timeout in seconds |
| `AUTO_ONTOLOGY_CROSS_SOURCE_ROWS` | `100000` | Row cap copied per remote table in cross-source queries (refused above cap) |
| `AUTO_ONTOLOGY_SCAN_TABLES` | unset | Default comma-separated scan globs (`SALES_*,HR.EMP*,!*_LOG`). See [Large schemas](#large-schemas) |
| `AUTO_ONTOLOGY_PII_COLUMNS` | unset | Comma-separated PII column globs (`email,users.phone,!users.nickname`). See [Safety](#safety) |
| `AUTO_ONTOLOGY_ORACLE_CLIENT_LIB` | unset | Instant Client path (or `1`) for Oracle thick mode (Oracle 12.1+ required) |
| `AUTO_ONTOLOGY_PROFILE_ROWS` | `1000` | Rows sampled per table during profiling |
| `AUTO_ONTOLOGY_SCAN_WORKERS` | `1` | Concurrent tables profiled during `scan_datasource` |
| `AUTO_ONTOLOGY_VALUE_INDEX_MAX` | `200` | Distinct values per text column cached locally for answerability |
| `AUTO_ONTOLOGY_VALUE_INDEX_MAX_AGE_DAYS` | `7` | Days before answerability falls back from cached values to live probes |
| `AUTO_ONTOLOGY_ALLOW_DATASOURCE_TOOLS` | `1` | `0` hides `add_datasource` and `scan_datasource` over MCP |
| `AUTO_ONTOLOGY_FILE_ROOTS` | unset | `PATH`-separated directories readable as file datasources over HTTP (default: none) |
| `AUTO_ONTOLOGY_ALLOWED_FUNCTIONS` | unset | Comma-separated user-defined SQL functions allowed by the guard |
| `AUTO_ONTOLOGY_TOOLSETS` | `all` | Exposed tool groups: `answer` (always on), `model`, `knowledge`, `share` |
| `AUTO_ONTOLOGY_SEMANTIC` | `auto` | Local hybrid search (`auto` enables when `semantic` extra is installed; `0` disables) |
| `AUTO_ONTOLOGY_EMBEDDING_MODEL` | `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` | Local `fastembed` model (`mpnet` selects `paraphrase-multilingual-mpnet-base-v2`) |
| `AUTO_ONTOLOGY_MIN_SIMILARITY` | per model | Vector cosine floor (`0.50` MiniLM, `0.40` mpnet; `check_answerable` adds `0.30` / `0.40` margin) |
| `AUTO_ONTOLOGY_EMBEDDING_CACHE` | unset | Custom directory for local `fastembed` ONNX model files |
| `AUTO_ONTOLOGY_MCP_TOKEN` | unset | Bearer/path token for the HTTP transport (same as `--token`) |
| `AUTO_ONTOLOGY_MCP_HOST` / `_PORT` | `127.0.0.1` / `8765` | HTTP bind host and port |
</details>

<details>
<summary>CLI</summary>

```text
auto-ontology-mcp                      stdio MCP server (what desktop clients launch)
auto-ontology-mcp serve --transport http --port 8765 --token ...
auto-ontology-mcp init --preset analyst --policy verify
auto-ontology-mcp demo [--remove] [--compare] [--promotions]
auto-ontology-mcp add NAME URL         register and scan a database or file/folder
auto-ontology-mcp scan NAME            re-scan; keeps Terms and reviewed joins
auto-ontology-mcp list                 readiness of every datasource
auto-ontology-mcp export NAME -o ontology.yaml
auto-ontology-mcp import NAME ontology.yaml
auto-ontology-mcp export-wiki -o ~/vault/ontology
auto-ontology-mcp index-vault [--path P] [--exclude GLOB] [--dry-run]
auto-ontology-mcp remove NAME
auto-ontology-mcp config               print client configuration snippets
auto-ontology-mcp trilogy ingest oa.json
auto-ontology-mcp trilogy apply-lean lean.json
auto-ontology-mcp impact --table orders [--revalidate]
auto-ontology-mcp audit-rules --entity Person
auto-ontology-mcp verify-authority 3 official --by NAME
auto-ontology-mcp backup DIR / restore DIR [--verify-only]
auto-ontology-mcp credentials status | migrate [--backend auto --verify]
```
</details>

## Development

Pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md).

```bash
git clone https://github.com/gogoymh/auto-ontology-mcp && cd auto-ontology-mcp
uv sync
uv run pytest
```

Optional live-engine tests run when `AO_TEST_PG_URL` (PostgreSQL 17) or `AO_TEST_ORACLE_URL` (disposable Oracle schema) is set:

```bash
AO_TEST_PG_URL=postgresql+psycopg://postgres:pw@127.0.0.1:55432/postgres uv run --extra postgres pytest
AO_TEST_ORACLE_URL="oracle+oracledb://ao:pw@127.0.0.1:1521/?service_name=FREEPDB1" uv run --extra oracle pytest tests/test_oracle.py
```

| Modules | Responsibility |
| --- | --- |
| `catalog.py`, `profiling.py`, `inference.py`, `files.py` | Schema extraction, profiling, key/bridge inference, and CSV/TSV/JSON/XLSX file datasources |
| `knowledge.py`, `textindex.py`, `vault.py`, `wiki.py` | Writable knowledge store, SQL mirror & FTS5 `search_text`, Obsidian originals, and wiki export |
| `validation.py`, `sqlcheck.py`, `functions.py`, `structure.py`, `pitfalls.py` | Read-only guard, function allow-list, PII lineage, live probes, AST checks, and SQL pitfall detectors |
| `search.py`, `semantic.py`, `graph.py`, `guidance.py` | Lexical and local hybrid vector search (`fastembed` + `sqlite-vec`), join paths, and model prompts |
| `service.py`, `backup.py`, `security.py`, `grounded.py`, `impact.py`, `trilogy.py` | Tool orchestration, backup/restore, RBAC & credentials, answer checks, impact revalidation, Trilogy adapters |
| `server.py`, `http_auth.py`, `__main__.py`, `demo.py`, `demo_knowledge.py` | FastMCP server, HTTP auth, CLI commands, and retail + document demo fixtures |

## Documentation

- **Personal Knowledge Base & LLM Wiki**: [docs/knowledge-base.md](docs/knowledge-base.md) — Obsidian originals, model-free `index_vault`, incremental revisions, FTS5 + SQL mirror queries, fact history, and chat agent setups.
- **SQL Validation, Pitfalls & PII Safety**: [docs/validation-and-safety.md](docs/validation-and-safety.md) — full `validate_sql` rule set, `sql_pitfalls.py` benchmark results, `check_answer` retired-fact detection, read-only guards, and PII lineage/masking rules.
- **Ontology Trilogy Integration**: [docs/trilogy/README.md](docs/trilogy/README.md) — ingesting Ontology Anything extractions, temporal `read_fact` lookups, `--known-entities` round-trips, and Meta Ontology Lean verified mappings.
- **Operations, RBAC & Policies**: [docs/operations.md](docs/operations.md) — `explore`/`verify`/`report` execution policies, tool presets, per-user RBAC, PII result modes, file datasource roots, and source authority audits.
- **Migration, Backup & Recovery**: [docs/migration-and-recovery.md](docs/migration-and-recovery.md) — migrating plaintext URLs to the OS credential store, SHA-256 checksummed backup/restore, and shared-store `stage_changes` crash recovery.
- **Evaluation & Human Study Kit**: [docs/evaluation/](docs/evaluation/) ([protocol.md](docs/evaluation/protocol.md), [consent-and-rubric.md](docs/evaluation/consent-and-rubric.md)) — held-out bilingual E2E evaluation (`benchmarks/eval_e2e.py`), study consent procedure, and scoring rubric.

## Support the project

If Auto Ontology MCP saved you from a wrong number or replaced a pile of notes, a star on GitHub is the simplest way to help other people find it. Bug reports and ideas are welcome in [Issues](https://github.com/gogoymh/auto-ontology-mcp/issues).

<p align="center">
  <a href="https://github.com/gogoymh/auto-ontology-mcp"><img src="docs/assets/star.gif" width="380" alt="Animation: a cursor clicks the Star button and it turns into Starred"></a>
</p>

## Acknowledgements

Built on the ideas and code of [NVIDIA Auto Ontology](https://github.com/NVIDIA/auto-ontology) (Apache-2.0): its modeling, relationship, SQL attribute, entity extraction and SQL rules, column profiling, expression mining and database probes. [NOTICE](NOTICE) lists what came from which file.

Uses [FastMCP](https://github.com/jlowin/fastmcp), [SQLAlchemy](https://www.sqlalchemy.org/) and [sqlglot](https://github.com/tobymao/sqlglot).

## Disclaimer

This is a personal open-source project. I built it on my own time and with my own resources, as a contribution to the open-source community.

- It is not affiliated with, sponsored by or endorsed by NVIDIA, or by any company or organization I am associated with. "Auto Ontology" refers to the NVIDIA project this work builds on.
- It is provided "as is", without warranty of any kind, under the [Apache License 2.0](LICENSE). Use it at your own risk.
- You decide what it touches. Review which databases and files you connect, and keep in mind that what the server returns is passed to the model behind your MCP client and handled under that provider's terms.

## Citation

Auto Ontology MCP is chapter III of the [Ontology Trilogy](#the-ontology-trilogy); [Ontology Anything](https://github.com/gogoymh/ontology-anything) (I) and [Meta Ontology Lean](https://github.com/gogoymh/meta-ontology-lean) (II) are cited the same way.

If you use it in your work, please cite it as below. GitHub's **Cite this repository** button gives the same entry from [`CITATION.cff`](CITATION.cff), which also lists [NVIDIA Auto Ontology](https://github.com/NVIDIA/auto-ontology) as the work it builds on.

```bibtex
@software{autoontologymcp2026,
  author  = {Yu, Minhyeong},
  title   = {Auto Ontology MCP: A semantic layer your AI assistant builds and queries},
  year    = {2026},
  version = {0.9.0},
  url     = {https://github.com/gogoymh/auto-ontology-mcp},
  license = {Apache-2.0}
}
```

## License

[Apache License 2.0](LICENSE)

---

Made by [Goyo Drive](https://goyodrive.com/).

<!-- yuniverse:start -->
<p align="center">
  <a href="https://github.com/gogoymh/yuniverse"><img src="https://raw.githubusercontent.com/gogoymh/yuniverse/main/assets/yuniverse-banner.svg" alt="Part of Yuniverse" width="100%"></a>
</p>
<!-- yuniverse:end -->
