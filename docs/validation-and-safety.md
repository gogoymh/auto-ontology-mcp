# SQL Validation, Pitfall Benchmarks, and Data Safety

Text-to-SQL fails quietly: a query executes without a syntax error, returns a plausible number, and gives no hint that it joined the wrong key, dropped NULL rows, multiplied rows across a one-to-many join, or ignored a condition in the question. Auto Ontology MCP checks answerability before SQL is written, validates SQL against both the ontology and live data probes, checks cited numbers in the final prose reply, enforces three layers of read-only execution on external databases, and protects personal data (PII) across profiles, views, logs, and errors.

## Answerability and join-path resolution

`check_answerable` matches entities from the user's question against Terms, column mappings, SQL attributes, and sampled or indexed column values (products, places, statuses). Following NVIDIA Auto Ontology, a glossary entry interprets a phrase rather than covering it on its own: a glossary hit counts as `covered` only when its definition names or matches part of the modeled schema.

After matching entities, `check_answerable` and `find_join_path` verify how the matched tables connect:

- **Row to row**: Tables connect along directed foreign-key relationships so individual rows align meaningfully.
- **Counted at a named parent**: Two branches meet at a parent table that the question explicitly names (for example, counting orders and tags per product).
- **Shared parent only**: Two tables point to the same parent (such as order lines and product tags of one product) without saying which row belongs to which; `find_join_path` and `check_answerable` warn instead of treating the shared parent as a row-level join, and `find_join_path` prefers a longer row-to-row route over a shorter route that only meets at a shared parent.
- **Unlinked**: No reviewed or inferred join connects the matched tables.

## SQL validation rules (`validate_sql` and `run_sql`)

### Catalog, join, and value probes

- **Unknown columns**: Reports unknown column names alongside the ontology's mapped Term or column name.
- **Unapproved joins**: Rejects joins that do not match a known relationship in the ontology (joins saved as `join` SQL attributes count as known).
- **Incomplete composite foreign keys**: Flags joins that compare only part of a multi-column foreign key and names the missing key columns.
- **Near-miss string literals**: Probes `WHERE`, `HAVING`, and comparisons inside the `SELECT` list (such as `SUM(status = 'shipped')`) against real values and suggests close matches (such as `'Pennsylvania'` for `'pennsylvania'`).
- **List-storing text columns**: Flags `=` comparisons against columns profiled as storing delimited lists (such as `'SLE, RA'`).
- **Percent-vs-fraction thresholds**: Checked in both `validate_sql` and `run_sql`. Compares numeric literals against the profiled column range (`discount_pct > 20` on a `0` to `0.3` column). When `question` is supplied, an explicit percentage in the question is checked even when the number happens to fit `[0, 1]` (so `rate < 0.18` for *"below 0.18%"* on a `0` to `1` fraction column is flagged).
- **PostgreSQL mixed-case identifiers**: Reports unquoted mixed-case table or column identifiers on PostgreSQL together with a properly double-quoted rewrite.
- **Dry-run execution**: Runs a bounded probe against the target database to catch dialect errors before returning results.

### One-to-many fan-out and multi-branch aggregation

- **Expression-aware fan-out**: Fan-out is judged on what is actually aggregated. `SUM(products.unit_price)` after joining `products` to `order_lines` is flagged because `products` sits on the one side, whereas `SUM(order_lines.quantity * products.unit_cost)` or `SUM(CASE WHEN orders.status = 'Shipped' THEN order_lines.line_total END)` is accepted because each summand is evaluated per `order_lines` row.
- **Two one-to-many branches (chasm trap)**: Aggregating two independent one-to-many branches of the same parent in a single `SELECT` (for example, summing a product's order lines and counting its tags at once) is flagged unless the query groups by the other branch (such as revenue grouped by tag), prompting separate pre-aggregated subqueries.

### Corrected SQL for a direct fan-out (`corrected_sql`)

When the only fan-out is the direct kind above (a one-side column aggregated under a one-to-many join), `validate_sql` also returns `corrected_sql` and `corrections` (each applied rule with the aggregate it rewrote), and `next_step` says to run `corrected_sql` with `run_sql`. `run_sql` never rewrites a query on its own. The rewrite is built on the parsed query and rendered in the datasource dialect, from a closed list of rules:

| Aggregate | Rule | Rewrite |
| --- | --- | --- |
| `COUNT(o.c)`, `c` the key or a unique column | `count_distinct` | `COUNT(DISTINCT o.c)` |
| `COUNT(<expression over o>)`, single-column key `k` | `count_distinct_key` | `COUNT(DISTINCT CASE WHEN <expression> IS NOT NULL THEN o.k END)` |
| `SUM`, `AVG`, or `COUNT` under a composite key | `distinct_one_side_rows` | The original `FROM`, `JOIN` and `WHERE` select the `DISTINCT` group values and one-side keys in a subquery; the one-side table is joined back on its key and aggregated, with `GROUP BY`, `HAVING`, `ORDER BY` and `LIMIT` carried over |
| `MIN`, `MAX` | none | A repeated row does not change them |

`distinct_one_side_rows` is used only when every aggregate of that `SELECT` reads the one side alone. The key is the one side's primary key (composite keys included), or else a unique column that holds no NULLs.

The server checks its own rewrite: `corrected_sql` is returned only when it validates again with no error and no `Fan-out` warning, and passes the dry run when probes are on. It is left out, and the warning stays as it was, for set operations, window functions, `SELECT DISTINCT`, a many-side aggregate in the same `SELECT` as a `SUM`/`AVG` fan-out, a sibling-branch or nested (CTE or subquery) fan-out, a cross-source query, a one side with neither a primary key nor a unique column, a one side an outer join can null-extend, `ROLLUP` or `GROUPING SETS`, and any other shape whose equivalence the rules cannot show. `tests/test_fanout_correction.py` compares every rule against the one-side answer computed in Python, on 240 random SQLite datasets.

### Dropped question conditions and the five question checks

When `question` (in English or Korean) is passed to `validate_sql` or `run_sql`, the server checks for conditions stated in the question that the SQL omits or reverses:

- **Dropped question constraints**: A year with no literal holding it, a relative or bounded time window with no date expression, a top-N phrasing with no matching `LIMIT`, an ordering request with no `ORDER BY`, a share/percentage question with no division, a unit scale with no conversion factor, a distinct-count phrasing with no `DISTINCT`, or a negative/unfinished state question (such as *"unfinished repairs"* or *"excluding returned orders"*) missing or inverting a predicate on a catalog-backed state column (suggesting `completed_at IS NULL` or `status <> 'Returned'`).
- **The five question checks**:
  1. Strict vs. inclusive bound mismatch (such as *"more than 50"* written `>= 50`, or *"at least 50"* written `> 50`).
  2. Filtering on a different date column than the one the question names.
  3. Counting or anti-joining on a different entity table than the one the question asks about.
  4. Joining a dimension (such as a branch or city) through a different intermediate table than the question specifies.
  5. Matching a full person or entity name by only its first token (such as `LIKE 'Alice%'` for *"Alice Nguyen"*), reporting the colliding values the pattern also matches.

### Six static parsed-query (AST) checks

These checks inspect the parsed SQL AST alone, without needing a database probe:

1. **Integer division truncation**: Flags `/` between integer columns or literals on dialects that truncate (SQLite, PostgreSQL).
2. **Vacuous query**: Flags a constant-false `WHERE` predicate or an all-`NULL` projection.
3. **Redundant primary-key grouping**: Flags `GROUP BY` on the primary key of the sole table queried.
4. **Bare many-side column**: Flags selecting an unaggregated column from the many side alongside `GROUP BY` on the one side.
5. **Accidental Cartesian product**: Flags tables read side by side with no linking predicate (`CROSS JOIN` or comma-separated `FROM` tables multiplying rows).
6. **Outer-join nullification**: Flags a `WHERE` filter on the null-extended side of a `LEFT`/`RIGHT`/`FULL` join that discards unmatched rows and silently turns the outer join into an inner join (predicates in `ON` and `IS NULL` anti-join idioms are allowed).

### Two profile-backed NULL checks

Using stored column null rates from `scan_datasource` rather than extra live probes:

1. **`NOT IN (SELECT …)` over a nullable column**: Reported as an error when the subquery column holds NULLs (for example, 25% of `employees.manager_id` is `NULL`, causing `NOT IN` to return zero rows), accompanied by the safe `NOT EXISTS` rewrite.
2. **Silent NULL exclusion**: Warns on `<>`, `NOT IN`, or `NOT LIKE` against a nullable column whose `NULL` rows are silently dropped, quoting the column's profiled `NULL` share.

## SQL pitfalls benchmark (`benchmarks/sql_pitfalls.py`)

`benchmarks/sql_pitfalls.py` pairs wrong queries that execute cleanly with right queries for the same question, verifies on real rows that their outputs differ, and measures what `validate_sql` catches and whether it raises false alarms on valid queries:

| Set | Wrong queries caught | Before | False alarms |
| --- | :---: | :---: | :---: |
| `dev`: the retail demo, used while writing the checks | 33 of 33 | 10 of 33 | 0 of 77 correct queries |
| `holdout`: another schema, committed before the checks | 30 of 30 | 1 of 30 | 0 of 50 correct queries |
| `blind`: the demo, written by someone who never read the checks | 17 of 17 | 3 of 17 | 0 of 35 correct queries |
| `blind2`: the holdout schema, only mistake kinds no other set has | 18 of 18 | 2 of 18 | 0 of 38 correct queries |
| `blind3`: a clinic schema, committed before any check for it | 29 of 29 | 9 of 29 | 0 of 49 correct queries |
| `blind4`: a school schema, a third of the questions in Korean, committed before any check for it | 22 of 22 | 5 of 22 | 0 of 43 correct queries |
| `blind5`: a library schema, written after the checks by someone who had not read them | 18 of 18 (12 before the five question checks) | 6 of 18 (first run) | 0 of 30 correct queries |
| `negative_state`: a repair schema committed before the negative-state check | 12 of 12 | 0 of 12 | 0 of 12 correct queries |
| `blind6`: a trail-permit schema, committed before the list-value check | 6 of 6 | 0 of 6 | 0 of 15 correct queries |
| `blind7`: a vehicle-fleet schema, committed before the five question checks and not used to write them | 17 of 17 (13 before AOM-314) | 1 of 17 (first run) | 0 of 36 correct queries |

### Reading the benchmark honestly

- **Why "Before" and unseen schemas matter**: `dev` and `holdout` once read 100% and 93% while `blind`—new SQL on the very same demo—scored 18%, showing that early checks recognized specific benchmark items rather than general mistake classes. `blind3` and `blind4` were written on new schemas before checks targeted their mistake classes and now score 100% with 0 false alarms (originally 9 of 29 with 1 false alarm on 49 correct queries, and 5 of 22 with 2 false alarms on 43 correct queries).
- **100% on a tuned set is not a general score**: `blind5` was written afterward on a library schema by someone who had not read the checks. Its first run caught **6 of 18** wrong queries with 0 false alarms on 30 correct queries (mean 69.1 ms). The five question checks were subsequently designed from its misses and now catch all 18 (CI gates `blind5` at `>= 88%` recall), so `18 of 18` reflects post-check coverage on that set, not expected first-contact recall on an arbitrary domain.
- **Unseen first-contact transfer (`blind7`)**: `blind7`, a vehicle-fleet schema committed before the five question checks and never inspected while writing them, scored 1 of 17 on its first run and 13 of 17 after those checks. AOM-314 closed the last four misses with general rules rather than per-item ones: an anti-join or join path judged with any Korean particle and with fleet nouns in the shared vocabulary, a date column chosen by how many of the question's words it matches, and a negative state looked for across every joined table. It now reads **17 of 17** (CI gate `>= 94%`), which is again post-check coverage, not first-contact recall; the first-contact figure for unseen mistakes is the mutation benchmark below.
- **Benchmark-first discipline**: Every new check starts with benchmark items committed ahead of the check ([CONTRIBUTING.md](../CONTRIBUTING.md)), CI gates each set independently, and a hygiene test fails if any blind item ID or SQL string appears in `src/`.

## Mutation benchmark (`benchmarks/sql_mutations.py`)

Hand-written pairs are few (about 200) and every set above was tuned until it read 100%. The mutation benchmark makes its wrong queries by machine instead. It takes every correct query of the eight schemas (each pair's right query and every clean query, 258 originals) and applies general operators to its syntax tree: a strict bound the question states turned inclusive or back, a negative state dropped or inverted, a foreign key moved to a sibling key, an unused one-to-many table joined in, NOT EXISTS turned into NOT IN over a nullable column, a named date moved to another date column, a literal's case or scale changed, a LIKE prefix shortened, and a named value's filter dropped. Both queries run on the database and a mutant with the same result is dropped. The seed is fixed, so every run builds the same 1,010 wrong queries.

| Score | Wrong queries caught | False alarms on the originals | Errors |
| --- | :---: | :---: | :---: |
| First contact, before AOM-314 changed any check (`benchmarks/sql_mutations_first_contact.json`) | 540 of 1,010 (53.5%) | 0 of 258 | 0 |
| Current | 923 of 1,010 (91.4%) | 0 of 258 | 0 |

The first-contact file is written once and never rewritten. Per operator, the current run catches: unused one-to-many join 506 of 527 (first contact 181), literal case 279 of 279 (253), boundary flip 24 of 29 (11), dropped named value 51 of 75 (37), negative state 22 of 38 (19), date column swap 13 of 27 (11), literal scale 15 of 16, LIKE prefix 12 of 17, and NOT IN over NULLs 1 of 1. The checks that raised it read the syntax tree and the catalog, not mutation IDs or SQL strings: a joined table none of whose columns is read, whose join column is not unique and meets a key; a `<>` filter on a value no row holds; a month or year range cut at a period edge with `>` or `<=`; `ROW_NUMBER() < N` for a question that asks for N; and a column compared with itself. CI runs it with `--min-pairs 1000 --min-recall 0.8 --max-false-positives 0 --max-errors 0 --max-mean-ms 50` (about 13 seconds).

## Knowledge-store mutation benchmark (`benchmarks/knowledge_mutations.py`)

The same method for SQL over the knowledge store. The benchmark builds its own store through the public API (save_concept, save_passages, define_entity and add_records) in a domain no check was written against, fermentation science: 48 concepts linked by is_a, part_of, depends_on, produces and related_to (some links authorized, some superseded or retracted), four sources, 108 Korean and English passages (12 tagged with several concepts), and a `batch` record table with superseded and retracted rows. Its 68 correct queries, each paired with a Korean or English question, cover FTS search ordered by rank or bm25, depth-bounded walks of one relation, `COUNT(DISTINCT p.id)` through passage_terms and term_sources, status filters, and queries that join FTS, a relation walk and record aggregates in one SQL. Seven operators rewrite them: rank or bm25 order flipped, the named relation condition dropped, from and to swapped, DISTINCT dropped or a link table joined in, the approval condition dropped or loosened, the depth bound dropped, and the current-fact condition dropped or loosened.

| Score | Wrong queries caught | False alarms on the originals | Errors |
| --- | :---: | :---: | :---: |
| First contact, before AOM-318 changed any check (`benchmarks/knowledge_mutations_first_contact.json`) | 88 of 178 (49.4%) | 5 of 68 | 0 |
| Current | 178 of 178 (100%) | 0 of 68 | 0 |

The 100% is coverage on the store the new checks were measured on, not a general score (the first contact is the transfer figure). At first contact the existing checks caught every dropped depth bound and current-fact condition, 11 of 14 bridge fan-outs and 10 of 21 dropped approval conditions, but 0 of 23 flipped FTS orders, 2 of 20 dropped relation types and 4 of 39 swapped directions. Two existing checks raised false alarms on correct SQL: `walk.depth < 2` in a recursive step read as a cut bound for "up to 2 levels", and `COUNT(p.id) ... GROUP BY t.name` through passage_terms read as a fan-out. The checks AOM-318 added, all limited to the knowledge datasource:

- **FTS order** (`fts_rank_order`): with a MATCH in the query, `ORDER BY rank DESC` or `ORDER BY bm25(<fts>) DESC` (through a column alias or a CTE column) lists the worst match first. With a LIMIT it is an error, otherwise a warning; `-rank DESC` is accepted.
- **Relation type** (`relation_type_missing`): a read of term_relations with no condition on `relation`, when the question names one of the stored relation values (as written, with spaces, or as common words: kinds of, 하위 종류, part of, depends on, 의존).
- **Relation direction** (`relation_direction`): the question puts the concept on one side ("kinds of X", "X의 하위", "what depends on X" put X in to_term; "X is a kind of", "X가 의존하는", "what does X produce" put it in from_term), the query binds it to the other side (a literal, a joined terms.name, or the anchor of a recursive walk), and term_relations has rows on the side the question asks for. A question that matches neither or both readings is left alone.
- **Link-table fan-out**: `COUNT(*)` over passages or terms joined to passage_terms or term_sources counts each row once per link, unless the scope fixes the other side to one row (`t.name = 'X'`, or GROUP BY a key of the other side). The warning uses the `Fan-out:` form and comes with `corrected_sql` (`COUNT(DISTINCT p.id)`). The existing fan-out check now also accepts a link table whose other key is grouped by or pinned through a joined table.
- **Verified status** (`unverified_rows`): the question asks for verified, approved or certified facts (검증된, 승인된, 확인된, 인증된), a table it reads holds an approval value in its status column (authorized, certified), and no condition keeps only approved rows.

CI runs it with `--min-pairs 150 --min-recall 0.8 --max-false-positives 0 --max-errors 0 --max-mean-ms 50` (about 6 seconds); the structured mutation benchmark above stayed at 923 of 1,010 with 0 false alarms. `tests/test_knowledge_sql_mutations.py` holds the behaviour tests, including silence on a plain SQLite datasource with the same table names and the same verdicts under renamed aliases, CTE names and JOIN order.

`tests/test_validation_invariance.py` guards the same property on every hand-written pair: an unrelated *by/for/with* phrase in the question, a condition that already holds, renamed table aliases, another JOIN and WHERE order, other whitespace and keyword case, and other Korean particles must leave the wrong query flagged and the right query clean.

## Answer verification and retired facts (`check_answer`)

Even when the SQL is right, a model's prose reply can quote a number from an earlier query, a draft guess, or faulty mental arithmetic. `check_answer(answer, query_id)` verifies every figure in the draft answer against the rows returned by `run_sql` (adapted from NVIDIA Auto Ontology's answer-number check):

- **What counts as backed**: Any cell value, the row count, a column's sum or mean, or a difference, ratio, or percentage share derived from the returned rows, within the precision written in the reply. Shorthand scales (`K`, `M`, `B`, `thousand`, `million`, Korean 천/만/억/조) and percentages are parsed. Years, dates, ranks (`top 5`, `3위`), small counts, and literals taken from the question or SQL are skipped. Truncated result sets do not lend derived totals.
- **Failure vs. `unbacked` warning**: `check_answer` fails (`ok: false`) when none of the checked figures is backed and the reply cites no row values, when the query result is empty, or when a figure matches an `earlier` draft passed to the tool. Figures that cannot be reconciled alongside other backed numbers are listed in `unbacked` so the model rechecks its arithmetic.
- **Retired knowledge-store facts**: If an answer cites a number held only by a `superseded` or `retracted` record (or an old value in its revision history), or quotes a superseded or retracted passage, `check_answer` returns `verdict: "retired"` with the current value (or retraction reason) and source. You can also call `check_answer` without `query_id` to verify prose written from `search` or `fetch` results.

## Read-only execution and query limits

The server writes in only one database file: `~/.auto-ontology-mcp/knowledge.sqlite`, exclusively through parameterized statements inside the knowledge tools (`run_sql` cannot write there either). Every connected external database is strictly read-only across three independent layers:

1. **SQL guard**:
   - Permits a single `SELECT`, `WITH`, or set operation per call. Refuses DML, DDL, `PRAGMA`, `ATTACH`, `SELECT … INTO`, `FOR UPDATE`, server/session variables, and functions that touch files, remote servers, locks, or server state (`pg_read_file`, `dblink`, `LOAD_FILE`, `set_config`, `load_extension`, ...).
   - Unknown SQL functions execute only if listed in the dialect's pure-computation allow-list or explicitly opened via `AUTO_ONTOLOGY_ALLOWED_FUNCTIONS` (see [docs/operations.md](operations.md#sql-function-allow-list-auto_ontology_allowed_functions)), blocking functions such as `query_to_xml('select ...')`.
   - Refuses MySQL/MariaDB executable comments (`/*! ... */`, `/*M! ... */`) on MySQL-family and unknown dialects, and on every multi-source query: the parser drops them as comments while the server runs their body. Optimizer hints (`/*+ ... */`) still pass.
   - Refuses a statement keyword (`DELETE`, `EXEC`, `SHUTDOWN`, `COMMIT`, `WAITFOR`, ...) that follows the query as an alias written without `AS`. The parser reads `SELECT 1 DELETE FROM orders` as `SELECT 1 AS DELETE FROM orders`, while SQL Server runs a semicolon-free batch as two statements. Write `AS` before such an alias or quote it; keyword-named columns (`SELECT commit FROM commits`) pass.
   - Row sources must belong to the scanned catalog (blocking `sqlite_master`, DuckDB's `FROM '/path/to/file'`, and `OPENQUERY`). Oracle's one-row `DUAL` is the sole extra source allowed.
   - **Oracle-specific blocks**: Refuses calls into `DBMS_*`/`UTL_*` packages and system schemas (`SYS`, `CTXSYS`, `XDB`, ...), even when schema-qualified (`sys.dbms_xmlgen.getxml(...)`) or called without parentheses (`utl_inaddr.get_host_name`); refuses table aliases or CTE names spelled like those packages or owners (`FROM orders utl_x`); refuses URI types (`HTTPURITYPE`, ...) and `BFILENAME`; and refuses sequence `NEXTVAL`/`CURRVAL`.
2. **Read-only driver sessions**: SQLite opens with `mode=ro`, PostgreSQL sets `default_transaction_read_only`, DuckDB opens with `read_only`, MySQL uses a read-only session, and Oracle executes `SET TRANSACTION READ ONLY` at the start of every transaction. Because an Oracle PL/SQL function declared with `PRAGMA AUTONOMOUS_TRANSACTION` can still write outside the caller's read-only transaction, always pair Oracle connections with a read-only database user. SQL Server has no read-only session here, so the SQL guard is its only in-server layer: connect it with a read-only login.
3. **Unconditional rollback**: Every transaction is rolled back when the query finishes.

### Timeouts, row caps, and transport safety

- Queries time out after `30` seconds (`AUTO_ONTOLOGY_QUERY_TIMEOUT_S`) and return at most `500` rows (`100` by default; `AUTO_ONTOLOGY_MAX_ROWS`).
- Text cells exceeding `100,000` characters are truncated in tool output, and SQLite refuses to materialize values above `50 MB`.
- Over HTTP, non-localhost requests require `--token` (`AUTO_ONTOLOGY_MCP_TOKEN`); without a token, requests with non-local `Host` headers are rejected for DNS-rebinding protection.
- Plaintext datasource URLs in `ontology.db` are masked in tool output and can be migrated to the OS credential store with `auto-ontology-mcp credentials migrate` (see [docs/migration-and-recovery.md](migration-and-recovery.md#1-migrating-plaintext-datasource-urls-to-os-credential-store)).

## Personal data (PII) protection

### Automatic name-based tagging and exceptions

- On every `scan_datasource`—and at every server startup for previously scanned catalogs—columns whose full name denotes personal data are tagged automatically: `email`, `phone`, `ssn`, passport and tax IDs, `date_of_birth`, `card_number`, bank accounts, passwords, biometrics, and IP or MAC addresses, including role-prefixed spellings (`customer_email`, `homePhone`).
- Non-value metadata columns such as `email_verified` or `phone_type` are left untagged.
- Newly tagged columns appear in the scan result's `pii_auto_tagged` list and in the server log.
- Prefixing a pattern with `!` (such as `!users.phone` or `!phone`) disables automatic or inherited tagging for matching columns.
- The built-in `knowledge` store is never auto-tagged by column name because users save records there specifically to retrieve them.
- Broad names like `name` or `address` are not guessed automatically; tag them explicitly via `pii_columns` on `add_datasource` / `scan_datasource`, `--pii-columns` on the CLI, or `AUTO_ONTOLOGY_PII_COLUMNS` (comma-separated globs such as `email,users.phone,hr.staff.*,!users.nickname`).

### What PII tagging suppresses

- **No profiling or value probes**: Tagged columns are excluded from profiling `SELECT` statements. No sample values, min/max ranges, top values, or uniqueness stats are stored, and `lookup_values`, `validate_sql` literal/range probes, and `check_answerable` value searches skip them.
- **Query results and join checks**: `run_sql` still returns selected rows by default (set `AUTO_ONTOLOGY_PII_RESULT_MODE` to `mask`, `redact`, or `block` to scrub or block query output; see [docs/operations.md](operations.md#pii-result-protection-auto_ontology_pii_result_mode)). Inferred-join probes count matching keys in SQL without fetching key values.

### View lineage and out-of-catalog source tracking

- **Lineage propagation**: A view column derived from a tagged column inherits the tag (`SELECT login AS handle FROM users`, `UPPER(login)`, `MAX(login)`), including across CTEs, `UNION`s, and nested views of views. Aggregations that only count or test existence (`COUNT(login)`) do not inherit the tag. Inherited tags are reported in `pii_inherited`, and `describe_table` shows the source columns behind each inherited tag.
- **Filtered-out tables and views**: When a scanned view reads a table or view omitted from the catalog by a scan table filter (`AUTO_ONTOLOGY_SCAN_TABLES` / `--tables`), the scan inspects that underlying source's column names and view definitions recursively—without reading rows—and applies configured glob patterns and name rules along the chain (`!view.column` stops propagation; unannotated intermediate columns continue tracing downward).
- **Schema drift on unrescanned dependencies**: If a previously catalogued table or view falls outside the current scan filter but is referenced by a scanned view, its current column list or view definition is re-read so `SELECT *` expansion and newly added columns are evaluated accurately.
- **Fail-closed withholding**: If an underlying source or view definition cannot be read, or if column lineage cannot be parsed for a view that touches a tagged or out-of-catalog source (or whose sources are unknown), affected view columns—or every column of the untraceable view—are withheld from profiling. Views scanned by earlier server versions (including views previously traced outside the catalog) have stored samples cleared on the next server start and are re-traced on the next scan.
- **Tag removal**: An inherited tag disappears automatically when its upstream source column is untagged, or can be turned off locally with `!contacts.handle`.

### Store file rewrite and WAL clearing

- Tagging an already-profiled column deletes its stored profile statistics, rewrites `ontology.db`, and empties its SQLite WAL file so previously sampled values do not remain in unallocated SQLite pages.
- Stores created by earlier versions undergo a one-time rewrite at the next server start. If another process holds a lock on the store, the server logs a warning and retries on the next scan or startup.
- Whenever a table's PII tags cannot be read reliably, sampling is skipped and all stored profiles for that table are cleared.

### Masking across logs, errors, join evidence, warnings, SQL attributes, and concept bodies

- **Query logs and example queries**: Literals compared against a tagged column (including arguments to functions wrapping a tagged column) are replaced with `?` in stored SQL and `[pii]` in the stored question, note, and error text (`save_example_query` reports masked columns in `pii_masked`).
- **Database error messages**: Because database engines can echo raw row values inside constraint or conversion error messages—even from columns the query did not reference—any failed query reading a table or view with a tagged column (or a view with unknown sources) logs only the exception class and database code (`OperationalError: [pii]`). `run_sql` still returns the error to the active caller, while earlier stored error messages are scrubbed when a column is tagged or at server startup.
- **Join-probe evidence and scan warnings**: Failed join-containment probes and failed table/view profiling warnings on tables or views with tagged columns (or untraceable views) likewise keep only the error class and code, scrubbing earlier stored messages on tag changes or startup.
- **SQL attributes and concept Markdown**: Saved SQL attributes and SQL snippets inside fenced code blocks or inline code of concept definitions and bodies are masked with the same parser (non-SQL code snippets are left untouched, and masked SQL attributes remain valid for saving and re-importing). Value-returning measures on tagged columns (such as `MAX(users.email)`) are validated without reading or storing the resulting value, whereas `COUNT(users.email)` retains its numeric count.

### Boundary conditions to keep in mind

- **Previously exported wiki files**: Markdown pages already written by `export_wiki` keep their existing text until you run `export_wiki` again.
- **Retrospective cleanup**: Tagging a column immediately masks stored queries, error messages, join evidence, scan warnings, SQL attributes, and concept bodies; upgraded stores run the same pass on startup.
- **Free-text matching scope**: Prose masking in questions and notes matches literals extracted from SQL comparisons against tagged columns. A value formatted differently in prose (`555-1234` when the SQL compared `'5551234'`) or shorter than 3 characters is not detected automatically in free text.
