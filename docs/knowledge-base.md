# Personal Knowledge Base Guide

Your assistant can already read PDFs, photos, web pages, and notes. What it lacks is a place to keep what it read, in a form it can count, compare, and cite later. Auto Ontology MCP's `knowledge` store (`~/.auto-ontology-mcp/knowledge.sqlite`) is built from the same semantic-layer parts as connected databases:

| Part | What it holds | Example |
| --- | --- | --- |
| **Entity** | Facts you will count, sum, filter, or compare: a Term with its own table, typed columns, and references to other entities | `Receipt`: `paid_on`, `merchant` → `Merchant`, `category`, `total_krw` |
| **Concept** | Meaning: a one-line definition, a markdown body, and typed relations (`is_a`, `part_of`, `related_to`, `causes`, ...) | `Spaced Repetition` `is_a` `Learning Technique`, `related_to` `Forgetting Curve` |
| **Passage** | An excerpt or section summary worth finding again, with its heading or locator in the original and the Terms it is about; full-text indexed | *Make It Stick*, ch. 2: "Retrieval practice beats rereading." about `Retrieval Practice` |
| **Source** | Where each record, concept, relation, and passage came from, with a locator, supporting quote, and vault path to the full original | `IMG_2041.jpg`, line 3; `originals/Make It Stick ch2.md` |

The store is created the first time the model saves something. Synonyms, glossary entries, SQL attributes (such as a reusable filter for "eating out"), SQL validation, certification states, and verified example queries all work on `knowledge` just as they do on external databases.

## Originals in Obsidian, summaries and excerpts in the store

A long document does not belong in a database row, and an excerpt is no use without the page around it. The full original stays in your Obsidian vault where you read and annotate it, while the store keeps what you search and count: a summary on the source, passages for excerpts worth finding again, records for facts, and concepts for ideas.

A source points at its original in one of three ways:

| Source field | When | What happens |
| --- | --- | --- |
| `original` | The note is already in your vault (a web clipping, your own notes) | The path is checked and stored, relative to the vault |
| `original_text` | The text exists only in the conversation (a web page the model read, a transcript) | Written as a new note in `originals/`, with the source's title, URI, date, and a `sha256` hash of the text as frontmatter |
| `original_file` | A local PDF, image, or document | Copied into `originals/`. Hidden files and unsupported file types are refused |

Existing files are never overwritten; a different original with the same name gets a numbered filename (`Team handbook (2).md`, see [When a source changes](#when-a-source-changes)). Passages carry the heading they came from, so search results and exported pages link to `[[originals/Note#Heading]]` and Obsidian opens the original at that section.

Set `AUTO_ONTOLOGY_VAULT` to your own Obsidian vault so generated pages and originals go to its `auto-ontology/` folder; when unset, `~/.auto-ontology-mcp/wiki/knowledge` is used as the vault.

## Your existing vault, indexed without a model

A vault of 1,000 notes should not take 1,000 model reads. `index_vault` (or `auto-ontology-mcp index-vault`) reads every Markdown note in `AUTO_ONTOLOGY_VAULT` directly, without calling an LLM:

| Note part | Becomes |
| --- | --- |
| The note | A source (`kind = 'vault_note'`, its vault path, and a `sha256` of the body) and a concept Term whose body is only the `[[link]]` back to the note, so nothing is stored twice |
| Each heading section | A passage with that heading, split at paragraphs above 5,000 characters, so a `search_text` hit links to `[[Note#Heading]]`. A `#` inside a code fence is not treated as a heading |
| `[[Note]]`, `[[Note\|alias]]`, `[[Note#Heading]]`, `![[Embed]]`, `[text](Note.md)` | A `links_to` relation with the line it sits on as evidence, resolved like Obsidian (name without extension, shortest path wins), so `WITH RECURSIVE` walks your link graph. Links to notes that do not exist are listed in `unresolved_links` and create no empty concepts |
| Frontmatter `aliases`, `tags`, and `#tags` | Synonyms of the Term and tags of the source. Malformed YAML produces a warning rather than a failure |

Incremental behavior and safety rules:

- **Incremental hash reconciliation**: On re-runs, notes with the same hash are skipped without a write. A changed note gets only its own passages replaced and its outgoing links reconciled. A deleted note loses its passages and links. A moved note (same text, new path) keeps its source, passage, and Term IDs.
- **Exclusions**: `.obsidian/`, `.trash/`, hidden folders, the export folder, the model's `originals/`, symlinks that leave the vault, notes over 2 MB, non-UTF-8 files, and your `exclude` globs are skipped, each reported with its reason.
- **No double-indexing**: A note the model or Ontology Anything already saved as a source is reported as `already_modeled` and left alone.
- **Batching and transactions**: `dry_run` computes the same summary without writing. `limit` (500 notes by default) caps one call and reports how many notes remain. Each call writes in a single transaction per store.

```text
You     what did I write about spaced repetition, and what does it lead to?

Model   → index_vault()        {"added": 1042, "passages": 3870, "links": 2210, "unresolved_links": [...]}
        → search_text("spaced repetition")   hits link to [[Learning/Spaced Repetition#Schedule]]
        → run_sql("WITH RECURSIVE walk ... FROM term_relations WHERE relation = 'links_to' AND depth < 3 ...")
```

## When a source changes

Nothing is rebuilt from scratch. Each update touches only the rows it concerns, and the search indexes follow row by row:

| What changed | What the model does | What happens |
| --- | --- | --- |
| A document | Saves the source again with the same `uri` (or its ID) and the new `original_text` or `original_file`, then calls `save_passages(..., replace=true)` with every passage of the new version | The source keeps its ID. Passages whose text is unchanged keep their IDs and Term links; removed passages are deleted and listed in `deleted`. The new original becomes a numbered note (`Team handbook (2).md`) and the source points at it, so passage `[[links]]` open the new version. The old note stays intact with your annotations, and `recent_changes` records the switch. `get_source` lists the records and concepts citing the source so they can be updated with `edit_records` and `save_concept` |
| A note in your vault | Calls `index_vault` again (or you run `auto-ontology-mcp index-vault`) | Only notes whose text, title, or tags changed are reread; see [Your existing vault, indexed without a model](#your-existing-vault-indexed-without-a-model) |
| A database schema | Calls `scan_datasource` (or you run `auto-ontology-mcp scan NAME`) | Tables and columns are added to and dropped from the catalog. Terms, certified status, reviewed joins, and SQL attributes stay, and inferred joins are re-tested. `get_modeling_worklist` returns new tables and modeled tables that gained columns (`new_columns` + `current_terms`) |
| Rows in a database | Nothing | Queries run against the live database. A re-scan refreshes samples and profiles |

The server runs no background file watcher. Saving an identical document again changes nothing. Notes written in `originals/` by version 0.5.0 and later carry a `sha256` of the text in their frontmatter, so a note you have annotated in Obsidian still counts as the same original; older notes are compared by their body text. A note you linked yourself via `original` is yours to edit and is never replaced.

## Searching and combining with SQL

`search_text` searches passages, Term definitions and bodies, and sources with SQLite FTS5 (`bm25` ranking), returning snippets, headings, linked Terms, and a vault link to the original. Prefix matching finds words with Korean particles attached (기억 finds 기억을), and a substring pass finds stems inside compounds (곡선 finds 망각곡선을).

Passage hits include `truncated: true` when the passage exceeds 600 characters. To read or cite the full text, reopen the passage reference returned by the hit:

```python
hit = search_text("spaced repetition", kinds=["passage"])["hits"][0]
result = get_source(str(hit["source_id"]), passage_ref=hit["passage_ref"])
quote = result["passage"]["text"]
```

Check the returned fact status and warnings before citing; if the passage changed or was deleted since the search, run a fresh search to inspect current evidence.

### SQL mirror tables and FTS joins

The knowledge graph sits in SQLite tables right next to your entity tables: `terms`, `term_relations` (walk chains with `WITH RECURSIVE`), `term_sources`, `passages`, `passage_terms`, and the FTS5 tables `passages_fts`, `terms_fts`, and `sources_fts`:

```sql
-- Passages that mention 간격 and are about a concept that is_a Learning Technique
SELECT s.title, p.heading, snippet(passages_fts, 3, '[', ']', '…', 12) AS hit
FROM passages_fts
JOIN passages p ON p.id = passages_fts.passage_id
JOIN sources s ON s.id = p.source_id
JOIN passage_terms pt ON pt.passage_id = p.id
JOIN terms t ON t.id = pt.term_id
JOIN term_relations r ON r.from_term_id = t.id
WHERE passages_fts MATCH '"간격"*' AND r.relation = 'is_a' AND r.to_term = 'Learning Technique'
ORDER BY bm25(passages_fts);
```

`validate_sql` understands these mirror tables, their joins, and SQLite FTS5 functions. It warns (while still accepting the query):

- when a `MATCH` on `passages_fts`, `terms_fts`, or `sources_fts` does not use the `"word"*` prefix form (which would miss Korean particles or Arabic prefixes);
- when that `MATCH` returns no rows while the stem appears inside a compound word (suggesting `LIKE` or `search_text`);
- when a `WITH RECURSIVE` walk over `term_relations` lacks a numeric depth bound (such as `depth < 5`) and lacks a cycle-prevention condition.

The Term tables mirror the ontology and are read-only in SQL; modify Terms through `save_concept`, `define_entity`, and `update_term`.

### Incremental index updates and write latency

Triggers reindex only the passages and sources touched by a write, and only changed Terms are synced to the SQL mirror. Write latency therefore stays flat as the store grows: with 20,000 passages, adding a record took about 20 ms and saving a passage took about 40 ms (Apple M4 Pro, median of five writes).

## A session and fact history

The tool calls and results below mirror [`tests/test_knowledge.py`](../tests/test_knowledge.py); the conversation text is illustrative:

```text
You     [two receipt photos] Remember these.

Model   → search_ontology("receipt", datasource="knowledge")              no match yet
        → define_entity("Merchant", columns=[name (key), city])
        → define_entity("Receipt", table="receipts", synonyms=["영수증"],
              columns=[paid_on date required, merchant ref:Merchant, category, total_krw integer])
        → add_records("Receipt", source={"title": "IMG_2041.jpg", "kind": "image"}, records=[
              {"paid_on": "2026/10/03", "merchant": "을지로 국수집", "category": "Eating Out",
               "total_krw": "12,000원", "_evidence": "합계 12,000"}, ...])
          inserted 3 · created Merchant: 을지로 국수집, Chipotle
          (dates and amounts normalized; adding the same receipt again changes nothing)

You     [book notes] Keep my notes on chapter 2 of Make It Stick.

Model   → save_concept("Spaced Repetition", description="Reviewing material at increasing intervals.",
              body="...", relations=[is_a Learning Technique, related_to Forgetting Curve],
              source={"title": "Make It Stick", "kind": "book"}, locator="ch. 2")
          empty concepts created to fill in later: Learning Technique, Forgetting Curve

You     How much did I spend eating out in October, and where is that from?

Model   → check_answerable(["영수증", "Eating Out"], datasource="knowledge")    answerable
        → run_sql("SELECT SUM(total_krw) FROM receipts
                   WHERE category = 'Eating Out' AND paid_on LIKE '2026-10-%'")   27500
        → get_source(1)      IMG_2041.jpg: 3 Receipt and 2 Merchant records

Model   27,500 KRW, from two receipts in IMG_2041.jpg.
```

### Batch atomicity, integrity, and revision history

- **All-or-nothing batches**: If any record in an `add_records` batch is invalid (a date written as `"last tuesday"`, an amount as `"12%"`, or an unknown column), nothing in the batch is saved and every error is listed so the model can fix and retry.
- **Referential and schema integrity**: Records referenced by other records cannot be deleted; an entity that holds records is dropped only with `force`; column types cannot change once defined.
- **Superseding and retracting facts**: `edit_records(..., "supersede")` retains the old row with `_status = 'superseded'` alongside the replacement, and `"retract"` retains a withdrawn fact as `'retracted'` (relations and passages track revisions the same way). Because a bare `SUM` or `COUNT` would include retired rows, `validate_sql` and `run_sql` warn whenever a query touches a table containing retired rows without filtering on `_status` or `_valid_until`, reporting the row counts and a rewritten query for current facts (or for the date named in the question).
- **Execution filters and policies**: Pass `current=true` to `run_sql` to query only currently active facts, `authorized=true` to include only authority-verified sources, or `policy="report"` for strict validation over authorized facts (see [docs/operations.md](operations.md#execution-policies-auto_ontology_execution_policy)).
- **Stale reload protection and export**: Re-ingesting a record matches its current version, and an older value that the record already left behind is reported as `stale` instead of overwriting the current row, unless the incoming record explicitly specifies a later `_valid_from` or `_status`. Calling `export_ontology(records=true)` exports status, successors (referenced by natural keys rather than internal IDs), and full revision history to another store.

## Using it as an LLM Wiki

Every element of Karpathy's [LLM Wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f) pattern maps directly to Auto Ontology MCP:

| LLM Wiki | Auto Ontology MCP |
| --- | --- |
| Raw sources the model reads but never edits | Originals in the Obsidian vault and `sources` rows in the store (title, path or URL, summary, vault path), linked from every record, concept, relation, and passage |
| Wiki pages the model writes | Concepts (definition, markdown body, typed relations) and entities (records with typed columns) |
| Schema file (`CLAUDE.md`, `AGENTS.md`) | Handshake instructions, tool schemas, and the `remember` prompt |
| Ingest | `index_vault` for existing vault notes; `remember` → `define_entity`, `add_records`, `save_concept`, `save_passages` for shared files |
| Query | `search_text`, `search_ontology`, `get_term`, `check_answerable`, `run_sql` |
| Filing good answers back | `save_concept(append_body=...)`, `save_example_query` |
| Lint | `review_ontology` prompt; `check_readiness` counts empty concepts and sourceless records |
| `index.md` | `list_terms` |
| `log.md` | `recent_changes` |
| Obsidian as the viewer | `export_wiki`: one page per Term (synonyms as aliases, relations as `[[links]]`, linked passages), one per source (link to original, passages), plus `index.md` and `log.md` |

What typed structure adds on top of loose markdown pages:

- **Numbers you can trust**: "How much on eating out in October?" runs a validated SQL `SUM` over typed records rather than prose arithmetic.
- **Provenance per fact**: Each record carries its source, locator, and quote.
- **No silent duplicates or broken rows**: Natural keys and duplicate detection prevent storing the same receipt twice, and malformed dates or amounts reject the batch cleanly.
- **Typed links**: `is_a`, `part_of`, `causes`, and custom relations can be traversed deterministically with `WITH RECURSIVE`.
- **Unified search and SQL**: Full-text search, graph walks, and relational aggregations share one query engine.
- **Review states**: Draft, certified, and deprecated statuses show which definitions a human confirmed.

### Limits and connecting large CSVs directly

- **One-way wiki export**: Pages written by `export_wiki` are generated views. Edit knowledge through the assistant and re-run `export_wiki`, which updates only its generated pages and never touches originals or handwritten vault notes.
- **Lexical default vs. optional local hybrid search**: FTS5 matches words and prefixes by default. Install `--extra semantic` (`fastembed` + `sqlite-vec`) for local multilingual vector + lexical search without API keys, or save recurring domain phrases as synonyms with `update_term`.
- **Non-markdown files**: `index_vault` indexes Markdown notes directly; PDFs and images become searchable through passages and summaries extracted by your model or [Ontology Anything](trilogy/README.md).
- **Single-user local store**: Back up `~/.auto-ontology-mcp` directly or with `auto-ontology-mcp backup` (see [docs/migration-and-recovery.md](migration-and-recovery.md#2-consistent-backup-and-restore)).

Large tabular exports (bank statements, workout logs) do not need row-by-row ingestion into `knowledge`—register the file itself as a read-only datasource alongside the knowledge store:

```bash
uvx --from git+https://github.com/gogoymh/auto-ontology-mcp auto-ontology-mcp add spending ~/Downloads/card-export.csv
```

## From a chat app, with OpenClaw or Hermes Agent

[OpenClaw](https://docs.openclaw.ai) and [Hermes Agent](https://hermes-agent.nousresearch.com) run on your own machine or server and connect to messaging apps. Once Auto Ontology MCP is registered (see [Quick start](../README.md#quick-start)), you can send a receipt photo from your phone and query it weeks later. Hermes prefixes tools with `mcp_auto_ontology_`:

```text
You     [photo of a receipt] lunch today

Agent   → mcp_auto_ontology_search_ontology(query="receipt", datasource="knowledge")
        → mcp_auto_ontology_add_records(entity="Receipt", records=[{...}],
              source={"title": "chat photo, 2026-11-06", "kind": "image"})

You     eating out this month vs last month?

Agent   → mcp_auto_ontology_check_answerable(...) → mcp_auto_ontology_run_sql(...)
```

Image reading depends on the agent's configured model, so pick a vision-capable model. `~/.auto-ontology-mcp` lives on the host running the agent.
