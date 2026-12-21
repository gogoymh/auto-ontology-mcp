"""Deterministic relationship inference.

Auto Ontology finds undeclared foreign keys with an LLM (which columns look
like FKs), a vector search (which primary key they point at) and a
sample-value SQL probe (do the values actually match). Here the first two
steps are name heuristics and the third is kept as is: a containment probe
against the live database. Every candidate keeps its evidence so the host
model can review it with ``list_relationships`` / ``set_relationship``.
"""

from __future__ import annotations

import difflib
import logging
import re
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import combinations
from typing import Any, Callable, Iterable, Sequence

from .datasources import error_kind
from .naming import compact, compact_singular, id_base, singular, split_words
from .profiling import is_numeric_type, is_text_type

logger = logging.getLogger(__name__)

# Containment ≥ this and a good name match → accepted automatically.
AUTO_ACCEPT_CONTAINMENT = 0.98
AUTO_ACCEPT_NAME = 0.75
# Below this the values do not support a join on their own.
MIN_CONTAINMENT = 0.6
# Below MIN_CONTAINMENT a candidate is still proposed when its names share a word and its values
# match far more often than values that cannot refer to the key: sampled or archived data drops
# parent rows, so parties.case_id may find only 5% of its values in collisions.case_id. Its share
# has to be this many times the best share of the comparisons (ported from Auto Ontology #764).
CHANCE_FACTOR = 3.0
# Integer FK values shifted by these no longer refer to the rows they named, but land in a dense
# key as often as the real ones would by chance.
_VALUE_SHIFTS = (1, -1, 2, -2, 3, -3, 4, -4, 5, -5)
# Text has no shift: it is compared with up to this many key columns of other tables whose names
# share no word with the FK's and whose sampled values are about as long (within this many chars).
_DECOY_COLUMNS = 3
_DECOY_LENGTH_SLACK = 2
# A match or two may be a typo or a shared sentinel (0, -1).
_MIN_MATCHED_VALUES = 3
# Words every key name may carry; sharing one says nothing about the entity.
_GENERIC_NAME_WORDS = frozenset({"id", "ids", "key", "pk", "fk", "code", "no", "num", "number", "the", "of", "uuid", "guid"})

_SELF_REFERENCE = {"parent", "manager", "reportsto", "supervisor", "boss", "lead", "mentor", "predecessor", "successor", "referrer", "referredby"}

_MEASURE_HINTS = (
    "amount", "price", "cost", "total", "qty", "quantity", "weight", "height", "length",
    "width", "size", "volume", "rate", "pct", "percent", "ratio", "score", "count",
)


# A table's own single PK that does not extend the target never auto-accepts: two tables keyed by the
# same column (customers.customer_id, customer_scores.customer_id) would otherwise accept each other
# and both lose their key to an FK.
_OWN_PK_CEILING = round(AUTO_ACCEPT_NAME - 0.01, 2)
# Name score of an extension table's key referencing its parent's (dim_customer.id -> customers.id).
EXTENSION_NAME_SCORE = 0.9

# Name tokens and schema names that say how a table was derived, not which entity it holds.
_DERIVED_TOKENS = frozenset(
    {
        "dim", "fact", "v", "vw", "view", "stg", "staging", "clean", "cleaned", "curated", "enriched",
        "ext", "extension", "detail", "details", "info", "profile", "profiles", "extra", "meta", "metadata",
        "attrs", "attributes", "satellite", "sat", "tbl", "table", "mart", "dw", "raw", "src", "landing",
    }
)  # fmt: skip


def _derivation(table: dict[str, Any]) -> tuple[tuple[str, ...], int]:
    """*table*'s entity tokens (affixes dropped, singular) and how it is marked derived: 0 not at
    all, 1 by its schema only (``staging.customers``, ``dw.customers``), 2 by its own name or as a view."""
    core, derived = [], 2 if table.get("table_type") == "view" else 0
    for word in split_words(table["name"]):
        word = word.lower()
        if word in _DERIVED_TOKENS:
            derived = 2
        else:
            core.append(singular(word))
    if not derived and any(word.lower() in _DERIVED_TOKENS for word in split_words(table.get("schema_name") or "")):
        derived = 1
    return tuple(core), derived


# Words any key name may carry whatever entity it identifies.
_KEY_WORDS = frozenset({"id", "key", "pk", "uuid", "guid", "code", "no", "num", "nbr", "number", "sk", "seq"})


def _key_entity(name: str) -> set[str]:
    """The entity words of a key column's name: line_id -> {line}, a bare id -> nothing."""
    words = {singular(w.lower()) for w in split_words(name)}
    return {w for w in words if w not in _KEY_WORDS and w not in _DERIVED_TOKENS}


def _keyed_by_parent(child: dict[str, Any], parent: dict[str, Any]) -> bool:
    """Whether *child*'s key names *parent*'s entity (or no entity at all). order_details keyed by
    line_id holds order lines, an entity of its own, not orders keyed by order_id."""
    own = _key_entity(str(child["pk"][0]))
    known = {singular(w.lower()) for w in split_words(parent["name"])} | _key_entity(str(parent["pk"][0]))
    return own <= known


def _reads(view: dict[str, Any], table: dict[str, Any]) -> bool:
    """Whether *view*'s definition names *table*: by name, and by schema when the reference gives one."""
    name, schema = table["name"].casefold(), (table.get("schema_name") or "").casefold()
    for ref in view.get("view_sources") or []:
        if isinstance(ref, (list, tuple)) and len(ref) == 2 and ref[1] and str(ref[1]).casefold() == name:
            if not ref[0] or not schema or str(ref[0]).casefold() == schema:
                return True
    return False


_MIN_TWIN_JACCARD = 0.8
_MIN_EDGE_TWIN_JACCARD = 0.5
_MIN_PAIR_EVIDENCE = 3
_HISTORY_TOKENS = frozenset({"HIST", "HISTORY"})
# Columns any code table has, whatever it lists. CUSTOMER_TYPE and PRODUCT_TYPE, both (id, code, name),
# are two lookups of one design, not two copies of one table, so a pair that shares only these does
# not show a migration.
_GENERIC_COLUMNS = frozenset(
    """ID KEY UUID CODE NAME LABEL TITLE VALUE DESCRIPTION DESC DESCR NOTE NOTES COMMENT COMMENTS ABBREVIATION
    SHORT_NAME LONG_NAME DISPLAY_NAME SORT SORT_ORDER DISPLAY_ORDER ORDINAL POSITION SEQ STATUS STATE TYPE
    ACTIVE IS_ACTIVE ENABLED IS_ENABLED IS_DEFAULT DELETED IS_DELETED VALID_FROM VALID_TO
    CREATED CREATED_AT CREATED_ON CREATED_BY CREATED_DATE CREATE_DATE UPDATED UPDATED_AT UPDATED_ON UPDATED_BY
    UPDATED_DATE UPDATE_DATE MODIFIED_AT MODIFIED_BY DELETED_AT VERSION""".split()
)
# Prefixes that say "another copy" by themselves. Between two of them, same columns are evidence enough;
# between two business words (CUSTOMER_, PRODUCT_) the tables have to show what they hold.
_COPY_PREFIX = re.compile(
    r"V?\d+|OLD|NEW|LEGACY|PREV|PREVIOUS|CURRENT|STG|STAGING|RAW|DEV|QA|UAT|PRD|PROD|BAK|BKP|BACKUP|TMP|TEMP|ARCHIVE|MIG|COPY"
)

_FamilyEdgeSignature = frozenset[tuple[str, str]]


@dataclass
class TableFamily:
    """One prefix of one schema, and the tables that belong to it."""

    schema_name: str
    prefix: str
    # table_id -> base name with the leading prefix stripped
    members: dict[str, str] = field(default_factory=dict)
    twins: int = 0
    expanded: int = 0
    mirrored_edges: int = 0


@dataclass
class _FamilyTable:
    id: str
    schema_name: str
    name: str
    prefix: str
    base: str
    columns: frozenset[str]
    is_history: bool


class TableFamilies:
    """Index of confirmed prefix families in a datasource (ported from Auto Ontology ``term_families``).

    A warehouse migrated from one system to another often keeps parallel copies separated by a
    table-name prefix (``OLD_ROOMS`` beside ``NEW_ROOMS``, ``V1_ORDERS`` beside ``V2_ORDERS``).
    This index answers whether two tables are twins across families, or whether an FK candidate
    points to another family's copy of a table the source's own family already holds.
    """

    def __init__(self, families: list[TableFamily], table_names: dict[str, str] | None = None) -> None:
        self.families = families
        self._table_names = dict(table_names or {})
        self._by_table: dict[str, tuple[TableFamily, str]] = {}
        self._by_schema_base: dict[tuple[str, str], list[tuple[TableFamily, str]]] = defaultdict(list)
        self._by_schema_prefix: dict[str, list[str]] = defaultdict(list)
        self._bases_by_family: dict[tuple[str, str], set[str]] = {}
        for fam in families:
            self._by_schema_prefix[fam.schema_name].append(fam.prefix)
            bases = self._bases_by_family.setdefault((fam.schema_name, fam.prefix), set())
            for tid, base in fam.members.items():
                self._by_table[tid] = (fam, base)
                self._by_schema_base[(fam.schema_name, base)].append((fam, tid))
                bases.add(base)

    def __bool__(self) -> bool:
        return bool(self.families)

    def family_of(self, table_id: str) -> TableFamily | None:
        hit = self._by_table.get(table_id)
        return hit[0] if hit else None

    def base_of(self, table_id: str) -> str | None:
        hit = self._by_table.get(table_id)
        return hit[1] if hit else None

    def are_twins(self, table_id: str, other_id: str) -> bool:
        """Whether two tables are copies of the same base table in different prefix families."""
        a = self._by_table.get(table_id)
        b = self._by_table.get(other_id)
        if a is None or b is None:
            return False
        return a[0].schema_name == b[0].schema_name and a[0].prefix != b[0].prefix and a[1] == b[1]

    def is_cross_family_copy(self, source_table_id: str, target_table_id: str) -> bool:
        """Whether *target_table_id* is another family's copy of a base table *source_table_id*'s family has."""
        src = self._by_table.get(source_table_id)
        tgt = self._by_table.get(target_table_id)
        if src is None or tgt is None:
            return False
        s_fam, _ = src
        t_fam, t_base = tgt
        if s_fam.schema_name != t_fam.schema_name or s_fam.prefix == t_fam.prefix:
            return False
        return t_base in self._bases_by_family.get((s_fam.schema_name, s_fam.prefix), set())

    def names_family_of(self, column: str, target_table_id: str) -> bool:
        """Whether *column* spells out the prefix of the target's family: ``product_type_id`` in
        ``CUSTOMER_ORDERS`` means ``PRODUCT_TYPE``, whatever table of its own family looks the same."""
        fam = self.family_of(target_table_id)
        return fam is not None and fam.prefix in _family_tokens(column)

    def twins_of(self, table_id: str) -> list[tuple[str, str, str]]:
        """Other families' copies of *table_id*: ``[(prefix, other_table_id, other_table_name), ...]``."""
        hit = self._by_table.get(table_id)
        if hit is None:
            return []
        fam, base = hit
        out = [
            (other_fam.prefix, other_tid, self._table_names.get(other_tid, other_tid))
            for other_fam, other_tid in self._by_schema_base.get((fam.schema_name, base), [])
            if other_fam.prefix != fam.prefix
        ]
        out.sort(key=lambda item: (item[0], item[2]))
        return out

    def sibling_prefixes(self, table_id: str) -> list[str]:
        """Other confirmed family prefixes in the same schema as *table_id*."""
        fam = self.family_of(table_id)
        if fam is None:
            return []
        return sorted(p for p in self._by_schema_prefix.get(fam.schema_name, []) if p != fam.prefix)


def _family_tokens(name: str) -> list[str]:
    return [t for t in re.split(r"[^A-Za-z0-9]+", name.upper()) if t]


def _strip_family_prefix(name: str, prefix: str) -> str:
    upper = name.upper()
    lead = f"{prefix}_"
    return upper[len(lead) :] if upper.startswith(lead) and upper != lead else upper


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    return len(a & b) / len(a | b) if a | b else 0.0


def _telling_twins(twins: list[str], p_tables: dict[str, _FamilyTable], q_tables: dict[str, _FamilyTable]) -> set[str]:
    """The twins that share a column saying what they hold.

    Not such a column: the key, code, name and audit columns of any lookup table, and one that more
    than half of the twins have (``parent_id``, ``use_yn``, ``color``), which is the house style of a
    set of lookup tables rather than the content of one.
    """
    if twins and all(_COPY_PREFIX.fullmatch(tables[twins[0]].prefix) for tables in (p_tables, q_tables)):
        return set(twins)
    shared = {
        base: {_strip_family_prefix(c, base) for c in p_tables[base].columns & q_tables[base].columns} - _GENERIC_COLUMNS
        for base in twins
    }
    spread = Counter(c for columns in shared.values() for c in columns)
    house_style = {c for c, n in spread.items() if len(twins) > 2 and n * 2 > len(twins)}
    return {base for base, columns in shared.items() if columns - house_style}


def _confirm_family_pair(
    p_tables: dict[str, _FamilyTable],
    q_tables: dict[str, _FamilyTable],
    shared_signatures: set[_FamilyEdgeSignature],
) -> tuple[list[str] | None, int]:
    edge_bases = {base for sig in shared_signatures for base, _ in sig}
    twins: list[str] = []
    for base in sorted(p_tables.keys() & q_tables.keys()):
        a, b = p_tables[base], q_tables[base]
        if a.is_history or b.is_history:
            continue
        bar = _MIN_EDGE_TWIN_JACCARD if base in edge_bases else _MIN_TWIN_JACCARD
        if _jaccard(a.columns, b.columns) >= bar:
            twins.append(base)
    twin_set = set(twins)
    telling = _telling_twins(twins, p_tables, q_tables)
    mirrored = sum(
        1 for sig in shared_signatures
        if all(base in twin_set for base, _ in sig) and any(base in telling for base, _ in sig)
    )
    if len(telling) + mirrored < _MIN_PAIR_EVIDENCE:
        if len(twins) + mirrored >= _MIN_PAIR_EVIDENCE:
            logger.info("table families: %d same-named table pair(s) share only lookup columns, not a family", len(twins))
        return None, 0
    return twins, mirrored


def _expand_family(seeds: set[str], neighbours: dict[str, set[str]]) -> set[str]:
    found = set(seeds)
    frontier = list(seeds)
    while frontier:
        for nb in neighbours.get(frontier.pop(), ()):
            if nb not in found:
                found.add(nb)
                frontier.append(nb)
    return found


def detect_table_families(
    tables: list[dict[str, Any]],
    columns_by_table: dict[str, list[dict[str, Any]]],
    edges: Iterable[Any] = (),
) -> TableFamilies:
    """Detect parallel schema copies told apart by a table-name prefix.

    *edges* may contain ``(source_column_id, target_column_id)`` tuples, relationship dicts with
    ``source_column_id``/``target_column_id``, or dicts with ``source_table_id``,
    ``source_column``, ``target_table_id``, ``target_column``.
    """
    indexed: dict[str, _FamilyTable] = {}
    table_names: dict[str, str] = {}
    col_lookup: dict[str, tuple[str, str]] = {}
    for table in tables:
        tid = table["id"]
        table_names[tid] = table["name"]
        cols = columns_by_table.get(tid, [])
        for col in cols:
            if col.get("id"):
                col_lookup[col["id"]] = (tid, col["name"])
        tokens = _family_tokens(table["name"])
        if len(tokens) < 2:
            continue
        prefix = tokens[0]
        indexed[tid] = _FamilyTable(
            id=tid,
            schema_name=(table.get("schema_name") or "").casefold(),
            name=table["name"],
            prefix=prefix,
            base="_".join(tokens[1:]),
            columns=frozenset(_strip_family_prefix(c["name"], prefix) for c in cols),
            is_history=tokens[-1] in _HISTORY_TOKENS,
        )

    by_prefix: dict[tuple[str, str], dict[str, _FamilyTable]] = defaultdict(dict)
    signatures: dict[tuple[str, str], set[_FamilyEdgeSignature]] = defaultdict(set)
    neighbours: dict[str, set[str]] = defaultdict(set)
    for ft in indexed.values():
        by_prefix[(ft.schema_name, ft.prefix)].setdefault(ft.base, ft)

    for edge in edges:
        if isinstance(edge, (tuple, list)) and len(edge) == 2:
            src_info = col_lookup.get(edge[0])
            tgt_info = col_lookup.get(edge[1])
            if src_info is None or tgt_info is None:
                continue
            src_tid, src_col = src_info
            tgt_tid, tgt_col = tgt_info
        elif isinstance(edge, dict) and "source_column_id" in edge and "target_column_id" in edge:
            src_info = col_lookup.get(edge["source_column_id"])
            tgt_info = col_lookup.get(edge["target_column_id"])
            if src_info is None or tgt_info is None:
                continue
            src_tid, src_col = src_info
            tgt_tid, tgt_col = tgt_info
        elif isinstance(edge, dict):
            src_tid = edge.get("source_table_id")
            tgt_tid = edge.get("target_table_id")
            src_col = edge.get("source_column")
            tgt_col = edge.get("target_column")
            if not (src_tid and tgt_tid and src_col and tgt_col):
                continue
        else:
            continue
        a = indexed.get(src_tid)
        b = indexed.get(tgt_tid)
        if a is None or b is None or a.id == b.id or a.schema_name != b.schema_name or a.prefix != b.prefix:
            continue
        neighbours[a.id].add(b.id)
        neighbours[b.id].add(a.id)
        signatures[(a.schema_name, a.prefix)].add(
            frozenset(
                {
                    (a.base, _strip_family_prefix(src_col, a.prefix)),
                    (b.base, _strip_family_prefix(tgt_col, b.prefix)),
                }
            )
        )

    members: dict[tuple[str, str], dict[str, _FamilyTable]] = defaultdict(dict)
    mirrored_count: dict[tuple[str, str], int] = defaultdict(int)
    prefixes_by_schema: dict[str, list[str]] = defaultdict(list)
    for schema_name, prefix in sorted(by_prefix):
        prefixes_by_schema[schema_name].append(prefix)

    for schema_name, prefixes in prefixes_by_schema.items():
        for p, q in combinations(prefixes, 2):
            key_p, key_q = (schema_name, p), (schema_name, q)
            twins, mirrored = _confirm_family_pair(
                by_prefix[key_p],
                by_prefix[key_q],
                signatures[key_p] & signatures[key_q],
            )
            if twins is None:
                continue
            for base in twins:
                members[key_p][base] = by_prefix[key_p][base]
                members[key_q][base] = by_prefix[key_q][base]
            mirrored_count[key_p] += mirrored
            mirrored_count[key_q] += mirrored

    families: list[TableFamily] = []
    for key in sorted(members):
        schema_name, prefix = key
        twin_ids = {table.id for table in members[key].values()}
        member_ids = _expand_family(twin_ids, neighbours)
        family = TableFamily(
            schema_name=schema_name,
            prefix=prefix,
            twins=len(twin_ids),
            expanded=len(member_ids - twin_ids),
            mirrored_edges=mirrored_count[key],
        )
        for tid in sorted(member_ids, key=lambda i: indexed[i].name):
            family.members[tid] = indexed[tid].base
        families.append(family)
    return TableFamilies(families, table_names)


def extension_parents(
    tables: list[dict[str, Any]],
    *,
    families: TableFamilies | None = None,
) -> dict[str, tuple[str, str]]:
    """Tables that extend another keyed by the same entity: child id -> (parent id, reason).

    ``dim_customer``, ``customers_clean``, ``staging.customers`` and a view over ``customers`` hold
    the same customer rows as ``customers``: their key is a reference to its key, not an entity of
    their own. Only single-key tables count, a parent is never derived itself (so no chains and no
    mutual picks), and a group with several base tables is ambiguous unless a view names its source.
    A group whose every table sits in a derived schema (``dw.customers`` next to ``dw.dim_customer``)
    takes the tables whose own name is plain as its bases. Twin tables in different prefix families
    never extend each other, and a derived copy whose key names an entity of its own (order_details
    keyed by line_id) is not one.
    """
    groups: dict[tuple[str, ...], list[tuple[dict[str, Any], int]]] = {}
    for table in tables:
        if len(table.get("pk") or []) != 1:
            continue
        core, derived = _derivation(table)
        if core:
            groups.setdefault(core, []).append((table, derived))
    parents: dict[str, tuple[str, str]] = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        floor = min(derived for _, derived in members)
        if floor == 2:
            continue
        bases = [t for t, derived in members if derived == floor]
        for child, derived in members:
            if derived == floor:
                continue
            eligible = (
                [
                    t
                    for t in bases
                    if not families.are_twins(child["id"], t["id"])
                    and not families.is_cross_family_copy(child["id"], t["id"])
                ]
                if families
                else bases
            )
            named = [t for t in eligible if _reads(child, t)]
            if len(named) == 1:  # the view's definition is the evidence, whatever its key is called
                parent, why = named[0], "a view over"
            elif len(eligible) == 1:
                parent, why = eligible[0], "a derived copy of"
                if not _keyed_by_parent(child, parent):
                    logger.debug("extension refused: %s key names its own entity", child["name"])
                    continue
            else:
                continue
            parents[child["id"]] = (parent["id"], f"{child['name']} is {why} {parent['name']} (same entity key)")
    return parents


@dataclass
class Candidate:
    source: dict[str, Any]
    target: dict[str, Any]
    name_score: float
    role: str | None
    reasons: list[str] = field(default_factory=list)
    containment: float | None = None
    probe_size: int | None = None
    # The parent table's name when the source is an extension table's key referencing the parent's.
    extension_of: str | None = None
    # The values match only with surrounding whitespace trimmed ('C001 ' = 'C001').
    trimmed: bool = False
    # Distinct sampled source values the target holds (the numerator of containment).
    matched: int | None = None
    # Best share reached by values that cannot refer to the target (shifted or decoy keys), and
    # whether the real share beats it by CHANCE_FACTOR; set only for a low-containment candidate.
    chance: float | None = None
    beats_chance: bool = False


def _type_family(data_type: str | None) -> str:
    if is_numeric_type(data_type):
        t = (data_type or "").lower()
        return "int" if "int" in t or "serial" in t or t.startswith("number") else "num"
    if is_text_type(data_type):
        return "text"
    return (data_type or "").lower() or "unknown"


def _families_compatible(first: str, second: str) -> bool:
    """Whether two columns of these type families may join."""
    if first == second:
        return True
    numeric = {"int", "num"}
    if first in numeric and second in numeric:
        return True
    # A text code never references an integer key (state_code → state_id).
    return "unknown" in (first, second)


def infer_primary_key(table: dict[str, Any], columns: list[dict[str, Any]]) -> list[str]:
    """Pick an undeclared single-column PK: ``id`` / ``<table>_id`` that is unique and non-null."""
    tname = compact(table["name"])
    tsing = compact_singular(table["name"])
    best: tuple[int, str] | None = None
    for col in columns:
        # The store keeps flags as 0/1, so any true value counts (a stored 1 used to be skipped).
        if not col.get("is_unique") or (col.get("null_fraction") or 0) > 0:
            continue
        name = compact(col["name"])
        rank = None
        if name in ("id", "uuid", "guid"):
            rank = 0
        elif name in (f"{tsing}id", f"{tname}id", f"{tsing}key", f"{tsing}code", f"{tsing}uuid", f"{tsing}no"):
            rank = 1
        elif id_base(col["name"]) is not None and col.get("ordinal", 99) == 0:
            rank = 2
        if rank is not None and (best is None or rank < best[0]):
            best = (rank, col["name"])
    return [best[1]] if best else []


def names_own_table(column: str, table: str) -> bool:
    """``states.state_code`` / ``orders.order_no``: the table's own key or code, not a reference."""
    return id_base(column) in (compact(table), compact_singular(table))


def _looks_like_measure(column: str) -> bool:
    words = [w.lower() for w in split_words(column)]
    return any(w in _MEASURE_HINTS for w in words)


# Values of a primary key column that name the key itself rather than an entity: "customer_id"
# cannot reference a table by matching "id", so these fall through to the table-name rules.
_BARE_NAMES = ("id", "uuid", "guid", "key")
_FUZZY_CUTOFF = 0.85
# The fuzzy rule scores 0.6, and a column keeps only candidates within 0.1 of its best score.
# Once an indexed rule scores above this, no fuzzy candidate can be kept, so the scan is skipped.
_FUZZY_FLOOR = 0.7


@dataclass(frozen=True)
class _Prepared:
    """A column with the string work `_score_prepared` needs, done once instead of once per pair."""

    column: dict[str, Any]
    table: dict[str, Any]
    name: str
    base: str | None
    family: str
    table_compact: str
    table_singular: str


def _prepare(column: dict[str, Any], table: dict[str, Any]) -> _Prepared:
    return _Prepared(
        column=column,
        table=table,
        name=compact(column["name"]),
        base=id_base(column["name"]),
        family=_type_family(column.get("data_type")),
        table_compact=compact(table["name"]),
        table_singular=compact_singular(table["name"]),
    )


def _similar(base: str, table_name: str) -> float:
    """``SequenceMatcher.ratio()``, with the two cheap upper bounds that can rule it out first."""
    matcher = difflib.SequenceMatcher(None, base, table_name)
    if matcher.real_quick_ratio() < _FUZZY_CUTOFF or matcher.quick_ratio() < _FUZZY_CUTOFF:
        return 0.0
    return matcher.ratio()


def _score_prepared(source: _Prepared, target: _Prepared) -> tuple[float, str | None, str] | None:
    """Name evidence that *source* references *target* (a PK).

    The order of these rules is part of the behavior: the first match wins, so a 0.8 rule taken
    early beats a 0.85 rule taken later.
    """
    s_name, base, s_col = source.name, source.base, source.column["name"]
    t_name, t_col = target.name, target.column["name"]

    # Same column name on both sides, and it is not a bare id: customerid vs customers.customerid.
    if s_name == t_name and t_name not in ("id", "uuid", "guid", "key", "code"):
        return 0.95, None, f"same column name as {target.table['name']}.{t_col}"

    if base is None:
        return None

    # Within one table only genuine self references count (parent_id, manager_id).
    if source.table["id"] == target.table["id"]:
        if base in _SELF_REFERENCE or base.startswith("parent"):
            return 0.7, base, f"self-reference '{s_col}'"
        return None

    # Target PK is a bare id: customer_id -> customers.id
    if t_name in ("id", "uuid", "guid", "key"):
        if base in (target.table_singular, target.table_compact):
            return 0.9, None, f"'{s_col}' names table {target.table['name']}"
        for stem in (target.table_singular, target.table_compact):
            if stem and len(stem) >= 3 and base.endswith(stem):
                role = base[: -len(stem)] or None
                return 0.8, role, f"'{s_col}' ends with {target.table['name']} (role '{role}')"
        ratio = _similar(base, target.table_singular)
        if ratio >= _FUZZY_CUTOFF:
            return 0.6, None, f"'{base}' resembles {target.table['name']} ({ratio:.2f})"
        return None

    # Target PK is entity-named: delivery_city_id -> cities.city_id, billingcustomerid -> customerid
    if len(t_name) >= 4 and s_name.endswith(t_name):
        role = s_name[: -len(t_name)] or None
        return 0.8, role, f"'{s_col}' ends with {t_col} (role '{role}')"
    t_base = target.base
    if t_base and base == t_base:
        return 0.85, None, f"same entity stem '{base}'"
    if t_base and len(t_base) >= 3 and base.endswith(t_base):
        role = base[: -len(t_base)] or None
        return 0.75, role, f"'{s_col}' ends with entity '{t_base}' (role '{role}')"
    return None


class _TargetIndex:
    """Name lookups that replace "compare this column with every primary key".

    Every rule in `_score_prepared` asks whether a source name *ends with* a target name or table
    name, so a target is found from a suffix of the source name. The index only narrows the
    candidates: the rules still decide, in order, and a target the index misses would only ever
    fail them, because each rule's condition is one of the keys here.
    """

    def __init__(self, targets: list[_Prepared]) -> None:
        self.targets = targets
        self.order = {target.column["id"]: i for i, target in enumerate(targets)}
        self._by_name: dict[str, list[_Prepared]] = {}
        self._by_stem: dict[str, list[_Prepared]] = {}
        self._by_base: dict[str, list[_Prepared]] = {}
        self._same_table: dict[str, list[_Prepared]] = {}
        self._fuzzy: list[_Prepared] = []
        for target in targets:
            self._by_name.setdefault(target.name, []).append(target)
            self._same_table.setdefault(target.table["id"], []).append(target)
            if target.base:
                self._by_base.setdefault(target.base, []).append(target)
            if target.name in _BARE_NAMES:
                for stem in {target.table_singular, target.table_compact}:
                    if stem:
                        self._by_stem.setdefault(stem, []).append(target)
                self._fuzzy.append(target)
        self._fuzzy.sort(key=lambda target: len(target.table_singular))
        self._fuzzy_lengths = [len(target.table_singular) for target in self._fuzzy]

    def candidates(self, source: _Prepared) -> list[_Prepared]:
        found: dict[str, _Prepared] = {}

        def add(items: list[_Prepared]) -> None:
            for target in items:
                found[target.column["id"]] = target

        add(self._same_table.get(source.table["id"], []))
        add(self._by_name.get(source.name, []))
        base = source.base
        if base is None:
            return list(found.values())
        # A source name ends with the target it references, so every suffix is a key to try.
        for i in range(len(base)):
            suffix = base[i:]
            add(self._by_stem.get(suffix, []))
            add(self._by_base.get(suffix, []))
        for i in range(len(source.name) - 3):
            add(self._by_name.get(source.name[i:], []))
        return list(found.values())

    def fuzzy_candidates(self, source: _Prepared) -> list[_Prepared]:
        """The bare-id targets the fuzzy rule could reach.

        It wants a ratio of 0.85 between the source's entity stem and the target's table name,
        which caps how far apart their lengths can be: only that window is worth scoring.
        """
        base = source.base
        if base is None:
            return []
        low = (85 * len(base) + 114) // 115
        high = (115 * len(base)) // 85
        return self._fuzzy[bisect_left(self._fuzzy_lengths, low) : bisect_right(self._fuzzy_lengths, high)]


def candidate_pairs(
    tables: list[dict[str, Any]],
    columns_by_table: dict[str, list[dict[str, Any]]],
    declared: set[tuple[str, str]],
    *,
    families: TableFamilies | None = None,
) -> tuple[list[Candidate], list[dict[str, Any]]]:
    """Name-based FK candidates, plus identifier-like columns left without one.

    ``declared`` holds ``(source_column_id, target_column_id)`` already known.
    """
    declared_sources = {s for s, _ in declared}
    targets: list[_Prepared] = []
    for table in tables:
        pk = table.get("pk") or []
        if len(pk) != 1:
            continue
        for col in columns_by_table.get(table["id"], []):
            if col["name"] == pk[0]:
                targets.append(_prepare(col, table))
    index = _TargetIndex(targets)
    key_of = {target.table["id"]: target for target in targets}
    if families is None:
        families = detect_table_families(tables, columns_by_table, declared)
    if families:
        logger.info("table families: %d prefix family(ies) detected", len(families.families))
    parents = extension_parents(tables, families=families)
    if parents:
        logger.info("extension tables: %d keyed by a parent's entity", len(parents))

    candidates: list[Candidate] = []
    unlinked: list[dict[str, Any]] = []
    for table in tables:
        pk = set(table.get("pk") or [])
        for col in columns_by_table.get(table["id"], []):
            if col["id"] in declared_sources:
                continue
            is_own_pk = col["name"] in pk and len(pk) == 1
            source = _prepare(col, table)
            id_like = source.base is not None
            if _looks_like_measure(col["name"]) and not id_like:
                continue
            extends = parents.get(table["id"]) if is_own_pk else None

            def score_all(candidates: Any) -> list[tuple[float, str | None, str, _Prepared]]:
                out: list[tuple[float, str | None, str, _Prepared]] = []
                for target in candidates:
                    if target.column["id"] == col["id"]:
                        continue
                    if is_own_pk and target.table["id"] == table["id"]:
                        continue
                    if (
                        families
                        and families.is_cross_family_copy(table["id"], target.table["id"])
                        and not families.names_family_of(col["name"], target.table["id"])
                    ):
                        continue
                    if is_own_pk and (
                        (extends and target.table["id"] == extends[0])  # scored as an extension below
                        or parents.get(target.table["id"], ("",))[0] == table["id"]  # a parent never references its extension
                    ):
                        continue
                    if not _families_compatible(source.family, target.family):
                        continue
                    hit = _score_prepared(source, target)
                    if hit is None:
                        continue
                    score, role, reason = hit
                    # A table's own single PK only references another table in 1:1 extension tables.
                    out.append((min(score - 0.2, _OWN_PK_CEILING) if is_own_pk else score, role, reason, target))
                return out

            found = score_all(index.candidates(source))
            if not found or max(item[0] for item in found) <= _FUZZY_FLOOR:
                matched = {item[3].column["id"] for item in found}
                found += score_all(target for target in index.fuzzy_candidates(source) if target.column["id"] not in matched)
            parent_key = key_of.get(extends[0]) if extends else None
            if parent_key is not None and _families_compatible(source.family, parent_key.family):
                found.append((EXTENSION_NAME_SCORE, None, extends[1], parent_key))
            if found:
                # The old loop appended candidates in target order and sorted by score (stable), so
                # an equal score keeps the earlier target. Sorting by (-score, position) reproduces
                # that order without walking the targets this column did not match.
                found.sort(key=lambda item: (-item[0], index.order[item[3].column["id"]]))
                top = found[0][0]
                candidates.extend(
                    Candidate(
                        source={**col, "table": table},
                        target={**target.column, "table": target.table},
                        name_score=score,
                        role=role,
                        reasons=[reason],
                        extension_of=target.table["name"] if target is parent_key and reason == extends[1] else None,
                    )
                    for score, role, reason, target in found
                    if score >= top - 0.1
                )
            elif id_like and not is_own_pk and col["name"] not in pk and not names_own_table(col["name"], table["name"]):
                unlinked.append({"table": table, "column": col})
    return candidates, unlinked


# Starts the evidence reason of a failed value probe; a database error message can follow it.
PROBE_FAILED = "value probe failed: "


def _holds_pii(candidate: Candidate) -> bool:
    # A table with a PII column counts, and a view over one: a column computed from it can quote it
    # without being tagged.
    return any(side.get("pii") or side["table"].get("pii") for side in (candidate.source, candidate.target))


def containment_sql(
    source: str, s_col: str, target: str, t_col: str, *, trim: bool = False, limit: int = 500, offset: int = 0
) -> str:
    """Count up to *limit* distinct source values, and those the target column holds.

    Membership is tested with ``IN`` rather than a ``LEFT JOIN``: ClickHouse fills an unmatched
    join row with the type's default instead of NULL (unless ``join_use_nulls``), so counting the
    joined column would report every value as held. With *trim*, both sides are compared as text
    with surrounding whitespace removed (``'C001 '`` holds ``C001``). A non-zero integer *offset*
    shifts every source value before the lookup: the chance baseline of :func:`probe_chance`.
    """
    s_expr = f"TRIM(CAST({s_col} AS TEXT))" if trim else s_col
    t_expr = f"TRIM(CAST({t_col} AS TEXT))" if trim else t_col
    probe = f"(s.v + {int(offset)})" if offset and not trim else "s.v"
    return (
        "SELECT COUNT(*) AS total, "
        f"SUM(CASE WHEN {probe} IN (SELECT {t_expr} FROM {target} WHERE {t_col} IS NOT NULL) THEN 1 ELSE 0 END) AS hits "
        f"FROM (SELECT DISTINCT {s_expr} AS v FROM {source} WHERE {s_col} IS NOT NULL LIMIT {limit}) s"
    )


# How many containment probes share one statement. Each branch is a scalar subquery over one
# source column, so a batch answers in one round trip what used to be one round trip per pair:
# a 200-table catalog issues about 40,000 of them.
PROBE_BATCH = 25


def _probe_args(
    candidate: Candidate, qualify: Callable[[dict[str, Any]], str], quote: Callable[[str], str]
) -> tuple[str, str, str, str]:
    return (
        qualify(candidate.source["table"]),
        quote(candidate.source["name"]),
        qualify(candidate.target["table"]),
        quote(candidate.target["name"]),
    )


def containment_batch_sql(probes: Sequence[tuple[str, str, str, str]], *, trim: bool = False, limit: int = 500) -> str:
    """One statement answering many containment probes: one UNION ALL branch each.

    The branch index is the first column and the statement orders by it, so the rows come back in
    the caller's order whatever the engine does internally.
    """
    branches = [
        f"SELECT {i} AS probe, total, hits FROM ({containment_sql(source, s_col, target, t_col, trim=trim, limit=limit)}) probe_{i}"
        for i, (source, s_col, target, t_col) in enumerate(probes)
    ]
    # No ORDER BY: the caller maps rows back by their branch index, and positional ordering
    # makes sqlglot warn on mysql, mariadb and mssql.
    return " UNION ALL ".join(branches)


def _apply_containment(candidate: Candidate, total: Any, hits: Any) -> bool:
    """Record one probe's counts; True when the trimmed retry could still improve them."""
    total, hits = int(total or 0), int(hits or 0)
    candidate.probe_size = total
    candidate.matched = hits
    if total:
        candidate.containment = round(float(hits) / float(total), 4)
        candidate.reasons.append(f"{hits}/{total} sampled distinct values exist in the target")
    else:
        candidate.reasons.append("source column has no non-null values to probe")
    return bool(
        total
        and hits < total
        and (is_text_type(candidate.source.get("data_type")) or is_text_type(candidate.target.get("data_type")))
    )


def _apply_trimmed(candidate: Candidate, total: Any, hits: Any) -> None:
    """Keep a trimmed retry when it matched more values than the plain probe did.

    The count the plain probe wrote is replaced, not kept above the trimmed one: evidence has one
    "N/M sampled distinct values exist in the target", the final one.
    """
    total, hits = int(total or 0), int(hits or 0)
    if hits <= (candidate.matched or 0):
        return
    candidate.probe_size = total
    candidate.matched = hits
    candidate.containment = round(float(hits) / float(total), 4) if total else candidate.containment
    candidate.trimmed = True
    updated = f"{hits}/{total} sampled distinct values exist in the target"
    for i, reason in enumerate(candidate.reasons):
        if reason.endswith("sampled distinct values exist in the target"):
            candidate.reasons[i] = updated
            break
    else:
        candidate.reasons.append(updated)
    candidate.reasons.append("values match only with surrounding whitespace trimmed: join on TRIM(...)")


def _failed(candidate: Candidate, exc: Exception) -> None:
    # The message can quote a key value, so a PII column leaves only the error's kind and code.
    message = f"{error_kind(exc)}: [pii]" if _holds_pii(candidate) else str(exc).splitlines()[0][:160]
    candidate.reasons.append(PROBE_FAILED + message)


def _trim_retry(
    candidate: Candidate,
    run: Callable[[str], list[list[Any]]],
    args: tuple[str, str, str, str],
    limit: int,
) -> None:
    try:
        again = run(containment_sql(*args, trim=True, limit=limit))
    except Exception as exc:  # noqa: BLE001
        logger.info(
            "trimmed containment probe failed for %s.%s: %s",
            candidate.source["table"]["name"], candidate.source["name"], error_kind(exc),
        )
        return
    if again:
        _apply_trimmed(candidate, again[0][0], again[0][1])


def probe_containment(
    candidate: Candidate,
    run: Callable[[str], list[list[Any]]],
    qualify: Callable[[dict[str, Any]], str],
    quote: Callable[[str], str],
    limit: int = 500,
) -> None:
    """Fraction of distinct source values found in the target column (sampled).

    When either side is text and some values miss, the probe is repeated with both sides trimmed:
    keys padded with spaces are the same keys, and a join on them only needs TRIM.
    """
    args = _probe_args(candidate, qualify, quote)
    try:
        rows = run(containment_sql(*args, limit=limit))
    except Exception as exc:  # noqa: BLE001
        _failed(candidate, exc)
        return
    if not rows:
        return
    if _apply_containment(candidate, rows[0][0], rows[0][1]):
        _trim_retry(candidate, run, args, limit)


def probe_containments(
    candidates: Sequence[Candidate],
    run: Callable[[str], list[list[Any]]],
    qualify: Callable[[dict[str, Any]], str],
    quote: Callable[[str], str],
    limit: int = 500,
    batch: int | None = None,
) -> None:
    """Probe many candidates in a few statements, with the single probe as the fallback.

    A batch that the database refuses is retried one candidate at a time, so a dialect that cannot
    fold the subqueries answers exactly as :func:`probe_containment` does, failures included.
    """
    size = PROBE_BATCH if batch is None else max(1, batch)
    pending = list(candidates)
    trims: list[tuple[Candidate, tuple[str, str, str, str]]] = []
    while pending:
        chunk, pending = pending[:size], pending[size:]
        probes = [_probe_args(candidate, qualify, quote) for candidate in chunk]
        try:
            rows = run(containment_batch_sql(probes, limit=limit))
        except Exception:  # noqa: BLE001
            for candidate in chunk:
                probe_containment(candidate, run=run, qualify=qualify, quote=quote, limit=limit)
            continue
        by_index = {int(row[0]): row for row in rows}
        for i, candidate in enumerate(chunk):
            row = by_index.get(i)
            if row is None:
                continue  # the same as a single probe that returned no rows
            if _apply_containment(candidate, row[1], row[2]):
                trims.append((candidate, probes[i]))
    while trims:
        chunk, trims = trims[:size], trims[size:]
        try:
            rows = run(containment_batch_sql([args for _, args in chunk], trim=True, limit=limit))
        except Exception:  # noqa: BLE001
            for candidate, args in chunk:
                _trim_retry(candidate, run, args, limit)
            continue
        by_index = {int(row[0]): row for row in rows}
        for i, (candidate, _args) in enumerate(chunk):
            row = by_index.get(i)
            if row is not None:
                _apply_trimmed(candidate, row[1], row[2])


def decide(candidate: Candidate) -> tuple[str, float] | None:
    """Status and confidence for a probed candidate, or None to drop it."""
    c = candidate.containment
    if c is None:
        if candidate.probe_size == 0:
            return "proposed", round(candidate.name_score * 0.6, 3)
        return "proposed", round(candidate.name_score * 0.5, 3)
    if c < MIN_CONTAINMENT:
        if not candidate.beats_chance:
            return None
        # Far above chance, but most values miss: a reviewer confirms it, it never auto-accepts.
        return "proposed", round(0.4 * candidate.name_score + 0.5 * c, 3)
    confidence = round(0.5 * candidate.name_score + 0.5 * c, 3)
    if c >= AUTO_ACCEPT_CONTAINMENT and candidate.name_score >= AUTO_ACCEPT_NAME:
        return "accepted", confidence
    return "proposed", confidence


def _name_words(name: str) -> set[str]:
    return {singular(w.lower()) for w in split_words(name)} - _GENERIC_NAME_WORDS


def names_share_a_word(fk_name: str, key_name: str, table_name: str) -> bool:
    """Whether the FK's name and the key's (or its table's) share a word that is not generic.

    ``parties.case_id`` and ``collisions.case_id`` share ``case``; ``order_id`` and
    ``customers.id`` share none, whatever the values say.
    """
    return bool(_name_words(fk_name) & (_name_words(key_name) | _name_words(table_name)))


def key_columns(tables: list[dict[str, Any]], columns_by_table: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Each single-column primary key, as a column dict carrying its ``table``."""
    keys = []
    for table in tables:
        pk = table.get("pk") or []
        if len(pk) != 1:
            continue
        keys.extend({**col, "table": table} for col in columns_by_table.get(table["id"], []) if col["name"] == pk[0])
    return keys


def _median_length(values: Any) -> float | None:
    lengths = sorted(len(str(v).strip()) for v in values or [] if v is not None) if isinstance(values, list) else []
    return lengths[len(lengths) // 2] if lengths else None


def decoy_keys(candidate: Candidate, keys: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Text key columns *candidate*'s source cannot refer to, about as long as its values.

    On tables other than the source's and the target's, named with no word in common with the
    source column, with sampled values within :data:`_DECOY_LENGTH_SLACK` characters of the source's
    median length; closest first.
    """
    length = _median_length(candidate.source.get("sample_values"))
    if length is None:
        return []
    own = {candidate.source["table"].get("id"), candidate.target["table"].get("id")}
    fk_name = str(candidate.source["name"])
    scored = []
    for key in keys:
        if key["table"].get("id") in own or _type_family(key.get("data_type")) != "text":
            continue
        if names_share_a_word(fk_name, key["name"], key["table"]["name"]):
            continue
        decoy_length = _median_length(key.get("sample_values"))
        if decoy_length is None or abs(decoy_length - length) > _DECOY_LENGTH_SLACK:
            continue
        scored.append((abs(decoy_length - length), key["table"]["name"], key["name"], key))
    scored.sort(key=lambda item: item[:3])
    return [item[3] for item in scored[:_DECOY_COLUMNS]]


def probe_chance(
    candidate: Candidate,
    run: Callable[[str], list[list[Any]]],
    qualify: Callable[[dict[str, Any]], str],
    quote: Callable[[str], str],
    decoys: list[dict[str, Any]] | None = None,
    limit: int = 500,
) -> bool:
    """Whether a low-containment candidate still matches far more often than chance.

    Chance is measured, not assumed: the share of values that cannot refer to the target yet land
    in it. For integers those are the source's own values shifted by :data:`_VALUE_SHIFTS`; for
    text, the source's values looked up in unrelated key columns (*decoys*, see :func:`decoy_keys`).
    The real share has to be :data:`CHANCE_FACTOR` times the best of them, the names have to share
    a word, and at least :data:`_MIN_MATCHED_VALUES` values have to match. Without a comparison
    that ran, the candidate is not taken. Sets ``chance`` and ``beats_chance`` on *candidate*.
    """
    share, matched = candidate.containment, candidate.matched or 0
    if share is None or share >= MIN_CONTAINMENT or matched < _MIN_MATCHED_VALUES:
        return False
    s_tab, t_tab = candidate.source["table"], candidate.target["table"]
    if not names_share_a_word(str(candidate.source["name"]), str(candidate.target["name"]), str(t_tab["name"])):
        return False
    source, s_col = qualify(s_tab), quote(candidate.source["name"])
    integers = (
        not candidate.trimmed
        and _type_family(candidate.source.get("data_type")) == "int"
        and _type_family(candidate.target.get("data_type")) == "int"
    )
    if integers:
        kind = "shifted values"
        target, t_col = qualify(t_tab), quote(candidate.target["name"])
        queries = [containment_sql(source, s_col, target, t_col, limit=limit, offset=k) for k in _VALUE_SHIFTS]
    else:
        kind = "unrelated key columns"
        queries = [
            containment_sql(source, s_col, qualify(d["table"]), quote(d["name"]), trim=candidate.trimmed, limit=limit)
            for d in decoys or []
        ]
    best: float | None = None
    for sql in queries:
        try:
            rows = run(sql)
        except Exception as exc:  # noqa: BLE001
            logger.info("chance probe failed for %s.%s: %s", s_tab["name"], candidate.source["name"], error_kind(exc))
            continue
        if not rows or not rows[0][0]:
            continue
        best = max(best or 0.0, float(rows[0][1] or 0) / float(rows[0][0]))
        if share < CHANCE_FACTOR * best:
            break
    beats = best is not None and share >= CHANCE_FACTOR * best
    candidate.chance, candidate.beats_chance = (round(best, 4) if best is not None else None), beats
    logger.info(
        "chance check: %s.%s -> %s.%s holds %d sampled values (%.1f%%; %s hold %s); %s",
        s_tab["name"], candidate.source["name"], t_tab["name"], candidate.target["name"], matched, share * 100, kind,
        "nothing measurable" if best is None else f"up to {best:.1%}", "proposed" if beats else "dropped",
    )
    if beats:
        candidate.reasons.append(
            f"only {share:.0%} of values match, but {kind} match at most {best:.0%}: "
            f"far above chance (partial data?), review before accepting"
        )
    return beats


def junction_verdict(table: dict[str, Any], columns: list[dict[str, Any]], fk_columns: set[str]) -> tuple[bool, str] | None:
    """Pure bridge tables are certain; payload-bearing ones are only candidates.

    Returns ``(is_certain, reason)`` or None when the table is not a junction.
    """
    if len(fk_columns) < 2:
        return None
    pk = set(table.get("pk") or [])
    others = [c for c in columns if c["name"] not in fk_columns and c["name"] not in pk]
    if not others:
        return True, f"every non-key column is a foreign key ({', '.join(sorted(fk_columns))})"
    payload_words = ("qty", "quantity", "role", "rank", "order", "position", "seq", "sort", "status", "date", "from", "to", "start", "end", "created", "updated", "weight", "is", "flag", "primary")
    if len(others) <= 2 and all(any(w in [x.lower() for x in split_words(c["name"])] for w in payload_words) for c in others):
        return False, (
            f"{len(fk_columns)} foreign keys plus association properties ({', '.join(c['name'] for c in others)})"
        )
    return None


def default_join_choice(group: list[dict[str, Any]]) -> str:
    """Pick the one default join among the accepted relationships between two tables.

    A declared foreign key beats every inferred one between the same two tables, in either
    direction: the database asserts it, an inferred one only matched values. Among the rest,
    the unqualified role wins (``orders.customer_id`` beats ``orders.billing_customer_id``);
    otherwise the alphabetically first column (Auto Ontology's deterministic fallback).
    """
    declared = [r for r in group if r.get("origin") == "declared"]
    pool = declared or group

    def key(rel: dict[str, Any]) -> tuple[int, str, str]:
        target_stem = compact_singular(rel["target_table"])
        base = id_base(rel["source_column"]) or compact(rel["source_column"])
        exact = base in (target_stem, compact(rel["target_table"]), compact(rel["target_column"]))
        return (0 if exact else 1, rel["source_column"].casefold(), rel["source_table"].casefold())

    return min(pool, key=key)["id"]


def join_pair(rel: dict[str, Any]) -> frozenset[str]:
    """The unordered pair of tables a relationship joins: A->B and B->A share one default."""
    return frozenset((rel["source_table_id"], rel["target_table_id"]))
