"""Check the figures a prose answer cites against the rows its query returned.

The host model writes the answer after run_sql, and the failure this catches is the answer of a
different query: prose that cites 587 units beside rows holding 17,999, or figures carried over
from an earlier draft. Idea from NVIDIA Auto Ontology (Apache-2.0),
``retrieval/text_to_sql/react/answer_numbers.py`` (05afac4a); reimplemented here for an MCP
client, with Korean units and counters, SQL literals read through sqlglot, and no totals taken
from a truncated result.

A cited figure is *backed* when, within the precision it is written with or about 1%, it equals
a number in the rows (a numeric cell, or a number written inside a text cell), the row count, a
column's sum or mean, or, for a short result, a difference or ratio of two cells of one row or
one column, or a cell's share of its column. ``K``/``M``/``B``, thousand/million/billion,
천/만/억/조, currency signs, thousands separators and percentages are understood.

Not checked, so a false alarm stays rare: years, days of a month, times, ranks and ordinals
(top 5, 3위, 2번째), small whole numbers (a count of items listed), numbers inside identifiers
(WWI-321-A, #587), code spans, and any number the question or the SQL states.

Answers that cite facts the knowledge store has retired are caught too (``retired_citations``): a
figure that only a superseded or retracted record, or an old value in a record's value history,
holds exactly, and a quote (8 characters or more) of a superseded or retracted passage. The
service puts verdict ``retired`` ahead of every verdict below.

Verdicts, strongest first: ``stale`` (a figure from *earlier* text the rows do not hold exactly),
``empty_result`` (no rows, yet the answer cites figures), ``contradicted`` (the rows hold numbers,
none of the checked figures is backed and the answer cites none of the rows' own values),
``partly_backed`` (some figures backed, some not: maybe the model's own arithmetic, so a note,
not a failure), ``backed`` and ``nothing_to_check``.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from decimal import Decimal
from itertools import combinations
from typing import Any, Iterable

logger = logging.getLogger(__name__)

SMALL_INT = 12
REL_TOL = 0.011
ABS_TOL = 0.006
# Pairwise values grow with the rows, and with them the odds of an accidental match.
PAIR_ROWS = 12
ROW_RATIO_ROWS = 50
PAIR_COLUMNS = 10

_EN_SCALE = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6, "b": 1e9, "bn": 1e9, "billion": 1e9, "trillion": 1e12}
_KO_BASE = {"만": 1e4, "억": 1e8, "조": 1e12}
_KO_PREFIX = {"십": 10.0, "백": 100.0, "천": 1e3}

_NUMBER = re.compile(
    r"(?<![A-Za-z0-9_.\-/#:])"
    r"(?P<sign>-)?(?:[$€£₩¥]\s?)?"
    r"(?P<digits>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?:(?P<percent>\s?%|\s?(?:percent|pct)\b|\s?(?:퍼센트|프로))"
    r"|(?P<ko>\s?(?:[십백천]?[만억조]|천)(?![만억조큼]))"
    r"|(?P<en>\s?(?:k|m|b|bn)\b|\s(?:thousand|million|billion|trillion)\b))?"
    r"(?![A-Za-z0-9_\-/%]|[.:,]\d)",
    re.IGNORECASE,
)
# A Hangul word right after a number that makes it a date, a time, a rank or an ordinal.
_KO_NOT_MEASURE = re.compile(r"\s?(?:년|월|일|시|분(?!의)|초|위|등|번째|째|차|분기|주차|회차|학년|층)")
_KO_YEAR = re.compile(r"\s?년")
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_DAY_OF_MONTH = re.compile(
    rf"\b\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH}\b|\b{_MONTH}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?\b", re.IGNORECASE
)
_CODE = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)
_RANK_BEFORE = re.compile(r"(?:\b(?:top|bottom|first|last|best|worst|rank(?:ed)?|no\.)|상위|하위|최근|지난)\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class Figure:
    """One number as written: what it may mean, and how precisely it was written."""

    text: str
    readings: tuple[tuple[float, float], ...]  # (value, half a unit of its last digit)
    percent: bool
    whole: bool  # an integer with no unit or scale
    skip: bool  # a year, a date, a time, a rank or an ordinal

    def near(self, target: float, rel: float = REL_TOL) -> bool:
        return any(abs(v - target) <= max(rel * abs(target), half, ABS_TOL) for v, half in self.readings)


def figures(text: str) -> list[Figure]:
    """Every number *text* states, in order; "1억 2천만" is one number."""
    text = text or ""
    out: list[Figure] = []
    last_ko: tuple[int, float] | None = None  # (end, scale) of the previous Korean-scaled number
    for m in _NUMBER.finditer(text):
        digits = m.group("digits")
        value = float(digits.replace(",", ""))
        if m.group("sign"):
            value = -value
        decimals = len(digits.partition(".")[2])
        half = 0.5 * 10.0**-decimals
        percent = bool(m.group("percent"))
        scale, ambiguous = 1.0, False
        ko = (m.group("ko") or "").strip()
        en_raw = m.group("en") or ""
        if ko:
            scale = _KO_PREFIX.get(ko[0], 1.0) * _KO_BASE[ko[-1]] if ko[-1] in _KO_BASE else 1e3
        elif en := en_raw.strip():
            scale = _EN_SCALE[en.lower()]
            # "300m" may be metres and "3 B" a grade: either reading may be meant.
            ambiguous = en.lower() == "m" or (en_raw[0].isspace() and len(en) <= 2)
        if ko and last_ko and last_ko[1] > scale and not text[last_ko[0]: m.start()].strip():
            prev = out.pop()
            (pv, ph), = prev.readings[:1]
            merged = Figure(f"{prev.text} {m.group(0).strip()}", ((pv + value * scale, min(ph, half * scale)),), False, False, False)
            out.append(merged)
            last_ko = (m.end(), scale)
            continue
        last_ko = (m.end(), scale) if ko else None
        readings = [(value * scale, half * scale)]
        if ambiguous:
            readings.append((value, half))
        whole = not decimals and not percent and (scale == 1.0 or ambiguous)
        year = whole and len(digits) == 4 and 1900 <= abs(value) <= 2100
        skip = (
            year
            or (not percent and scale == 1.0 and bool(_KO_NOT_MEASURE.match(text, m.end())))
            or bool(_RANK_BEFORE.search(text, 0, m.start()))
        )
        out.append(Figure(m.group(0).strip(), tuple(readings), percent, whole, skip))
    return out


def _prose(text: str) -> str:
    return _DAY_OF_MONTH.sub(" ", _CODE.sub(" ", text or ""))


def sql_numbers(sql: str, dialect: str | None = None) -> set[float]:
    """The numbers a statement writes, negative only where ``-`` is a sign (``x < -100``, not ``x - 100``)."""
    if not (sql or "").strip():
        return set()
    try:
        import sqlglot
        from sqlglot import exp

        found: set[float] = set()
        for tree in sqlglot.parse(sql, read=dialect or None):
            for lit in tree.find_all(exp.Literal) if tree else ():
                if not lit.is_number:
                    continue
                value = float(lit.this)
                found.add(-value if isinstance(lit.parent, exp.Neg) else value)
        return found
    except Exception:  # noqa: BLE001 - a statement sqlglot cannot read still has numbers
        return {v for f in figures(sql) for v, _ in f.readings}


def _number(cell: Any) -> float | None:
    if cell is None or isinstance(cell, bool):
        return None
    if isinstance(cell, (int, float, Decimal)):
        n = float(cell)
        return n if math.isfinite(n) else None
    if isinstance(cell, str):
        try:
            n = float(cell.strip().replace(",", ""))
        except ValueError:
            return None
        return n if math.isfinite(n) else None
    return None


@dataclass
class _Backing:
    cells: list[float]
    totals: list[float]  # row count, column sums and means: not for a truncated result
    derived: list[float]  # differences
    ratios: list[float]  # fractions, shown as percentages


def _backing(rows: list[list[Any]], truncated: bool) -> _Backing:
    cells: list[float] = []
    numeric_rows: list[list[float]] = []
    columns: dict[int, list[float]] = {}
    for row in rows:
        nums: list[float] = []
        for i, cell in enumerate(row):
            n = _number(cell)
            if n is not None:
                cells.append(n)
                nums.append(n)
                columns.setdefault(i, []).append(n)
            elif isinstance(cell, str):
                cells.extend(v for f in figures(cell) for v, _ in f.readings)
        numeric_rows.append(nums)
    totals: list[float] = []
    if not truncated:
        totals.append(float(len(rows)))
        for col in columns.values():
            totals.append(sum(col))
            totals.append(sum(col) / len(col))
    derived: list[float] = []
    ratios: list[float] = []
    if len(rows) <= ROW_RATIO_ROWS:
        for nums in numeric_rows:
            for a, b in combinations(nums[:PAIR_COLUMNS], 2):
                derived.extend((a - b, b - a))
                ratios.extend(x / y for x, y in ((a, b), (b, a)) if y)
        if not truncated:
            for col in columns.values():
                total = sum(col)
                # A column one value makes up is 100% of itself whatever the data.
                if total and sum(1 for n in col if n) > 1:
                    ratios.extend(n / total for n in col)
    if len(rows) <= PAIR_ROWS:
        for col in columns.values():
            for a, b in combinations(col, 2):
                derived.extend((a - b, b - a))
                ratios.extend((x - y) / y for x, y in ((a, b), (b, a)) if y)
    return _Backing(cells, totals, derived, ratios)


def _backed(f: Figure, b: _Backing, rel: float = REL_TOL) -> bool:
    plain = (*b.cells, *b.derived)
    if not f.percent:
        return any(f.near(v, rel) for v in (*plain, *b.totals, *b.ratios))
    # A row count is never a percentage; a value is one when written as one or as a fraction.
    values = (*plain, *b.totals[1:])
    return (
        any(f.near(v, rel) for v in values)
        or any(f.near(v * 100, rel) for v in values if abs(v) <= 1)
        or any(f.near(r * 100, rel) or f.near(r, rel) for r in b.ratios)
    )


def _stated(texts: Iterable[str]) -> set[float]:
    return {v for t in texts for f in figures(t) for v, _ in f.readings}


def checked_figures(answer: str, *, question: str = "", sql: str = "", dialect: str | None = None) -> list[Figure]:
    """The figures of *answer* worth checking: not a year, date, rank, small count or a number the question or SQL states."""
    stated = _stated([question]) | sql_numbers(sql, dialect)
    return [
        f
        for f in figures(_prose(answer))
        if not f.skip
        and not (f.whole and any(abs(v) <= SMALL_INT for v, _ in f.readings))
        and not any(v in stated for v, _ in f.readings)
    ]


def check_answer_numbers(
    answer: str,
    rows: list[list[Any]],
    *,
    question: str = "",
    sql: str = "",
    dialect: str | None = None,
    earlier: str = "",
    truncated: bool = False,
) -> dict[str, Any]:
    """Which figures of *answer* its *rows* back; see the module docstring for the verdicts."""
    cited = [f for f in figures(_prose(answer)) if not f.skip]
    checked = checked_figures(answer, question=question, sql=sql, dialect=dialect)
    backing = _backing(rows, truncated)
    flags = [_backed(f, backing) for f in checked]
    backed = [f.text for f, ok in zip(checked, flags) if ok]
    unbacked = [f.text for f, ok in zip(checked, flags) if not ok]
    out: dict[str, Any] = {"ok": True, "verdict": "backed", "backed": backed, "unbacked": unbacked}

    if earlier and checked:
        old = [v for f in figures(_prose(earlier)) for v, _ in f.readings]
        # Exact here: 640 is not backed by a 634 in the rows, though 1% forgives rounding elsewhere.
        stale = [f.text for f in checked if any(f.near(v, 0) for v in old) and not _backed(f, backing, 0)]
        if stale:
            kept = [t for t in backed if t not in stale]
            return {**out, "ok": False, "verdict": "stale", "backed": kept, "flagged": stale}

    if not checked:
        return {**out, "verdict": "nothing_to_check"}
    if not rows:
        return {**out, "ok": False, "verdict": "empty_result", "flagged": unbacked}
    if not backing.cells:
        # Rows of text only: nothing to hold a figure against, so no verdict either way.
        return {**out, "verdict": "nothing_to_check" if not unbacked else "partly_backed"}
    if not backed:
        # Any value of the rows cited, a small one too, means the prose is about these rows.
        cites_rows = any(_backed(f, _Backing(backing.cells, [], [], [])) for f in cited)
        if not cites_rows:
            return {**out, "ok": False, "verdict": "contradicted", "flagged": unbacked}
    return {**out, "verdict": "partly_backed" if unbacked else "backed"}


# ---------------------------------------------------------------- retired facts
MIN_QUOTE = 8
# Quotation marks an answer quotes a source with: curly and straight double quotes, and the CJK corner brackets.
_QUOTE = re.compile(r"“([^”]+)”|\"([^\"\n]+)\"|「([^」]+)」|『([^』]+)』")
_QUOTE_EDGE = " \t.,;:!?。、…'"
# Retired facts reported per figure or quote when nothing in the answer says which record it means.
_PER_CITATION = 3


def quotes(text: str) -> list[str]:
    """Quoted passages of *text* at least MIN_QUOTE characters long, whitespace collapsed, in order."""
    out: list[str] = []
    for m in _QUOTE.finditer(_CODE.sub(" ", text or "")):
        quote = " ".join(next(g for g in m.groups() if g is not None).split()).strip(_QUOTE_EDGE)
        if len(quote) >= MIN_QUOTE and quote not in out:
            out.append(quote)
    return out


def _mentions(text: str, label: Any) -> bool:
    """Whether *text* (casefolded) names *label*: as a word for a Latin label, anywhere for others."""
    name = str(label or "").strip().casefold()
    if len(name) < 2:
        return False
    if name.isascii():
        return re.search(rf"(?<![0-9a-z]){re.escape(name)}(?![0-9a-z])", text) is not None
    return name in text


def _item(cited: dict[str, Any], fact: dict[str, Any]) -> dict[str, Any]:
    keys = ("table", "record_id", "label", "field", "status", "current", "superseded_by", "retracted_reason", "changed_at", "source")
    item = {**cited, **{k: fact.get(k) for k in keys}}
    if isinstance(item.get("current"), float) and item["current"].is_integer():
        item["current"] = int(item["current"])
    return {k: v for k, v in item.items() if v is not None}


def retired_citations(
    answer: str,
    facts: dict[str, list[dict[str, Any]]],
    *,
    question: str = "",
    sql: str = "",
    dialect: str | None = None,
    rows: list[list[Any]] | None = None,
    truncated: bool = False,
) -> list[dict[str, Any]]:
    """Figures and quotes of *answer* that only a superseded or retracted fact holds, exactly.

    *facts* is what ``Knowledge.retired_matches`` found for the answer's figures and quotes. A
    figure is not flagged when a live fact holds the same value: when the answer or question names
    the record (its label), only a live fact with a named label counts, and otherwise any live fact
    or a value the query rows back does. A quote a live passage also contains is not flagged."""
    said = f"{answer or ''}\n{question or ''}".casefold()
    records = facts.get("records") or []
    live = facts.get("current") or []
    backing = _backing(rows or [], truncated) if rows else None
    out: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for f in checked_figures(answer, question=question, sql=sql, dialect=dialect):
        values = {v for v, _ in f.readings}
        matches = [r for r in records if r.get("value") in values]
        if not matches:
            continue
        holders = [c for c in live if c.get("value") in values]
        named = [r for r in matches if _mentions(said, r.get("label"))]
        if named:
            if any(_mentions(said, c.get("label")) for c in holders):
                continue
            matches = named
        elif holders or (backing is not None and _backed(f, backing, 0)):
            continue
        for r in matches[:_PER_CITATION]:
            key = (f.text, r.get("table"), r.get("record_id"), r.get("field"))
            if key not in seen:
                seen.add(key)
                out.append(_item({"figure": f.text}, r))
    stated = set(quotes(question))
    current_quotes = set(facts.get("current_quotes") or [])
    for quote in quotes(answer):
        if quote in stated or quote in current_quotes:
            continue
        for p in [p for p in facts.get("passages") or [] if p.get("quote") == quote][:_PER_CITATION]:
            out.append(_item({"quote": quote}, p))
    logger.debug("retired_citations: %d flagged", len(out))
    return out


def retired_message(items: list[dict[str, Any]]) -> str:
    """What to replace, one sentence per flagged figure or quote."""
    parts: list[str] = []
    for it in items:
        where = f"{it.get('table')} #{it.get('record_id')}" + (f" ({it['label']})" if it.get("label") else "")
        if "quote" in it:
            src = it.get("source") or {}
            at = ", ".join(str(src[k]) for k in ("title", "locator") if src.get(k))
            parts.append(
                f"The quote \u201c{it['quote']}\u201d is from a {it.get('status')} passage ({where}{', ' + at if at else ''}): "
                + ("it was withdrawn; drop it." if it.get("status") == "retracted" else "quote the current text instead.")
            )
            continue
        what = f"The cited {it['figure']} is an old value ({it.get('status')}) of {where}'s {it.get('field')}."
        if it.get("status") == "retracted":
            reason = it.get("retracted_reason")
            parts.append(f"The cited {it['figure']} is {where}'s {it.get('field')}, which was retracted" + (f": {reason}." if reason else ".") + " Drop it.")
        elif it.get("current") is not None:
            parts.append(f"{what} Use the current value {it['current']}.")
        else:
            parts.append(f"{what} No current value replaces it; drop it.")
    return " ".join(parts)
