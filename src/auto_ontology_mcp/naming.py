"""Name and text helpers shared by inference, modeling and search."""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from typing import Any

_CAMEL_1 = re.compile(r"(?<=[A-Z])(?=[A-Z][a-z])")
_CAMEL_2 = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SPLIT = re.compile(r"[^0-9A-Za-zÀ-￿]+")
_TOKEN = re.compile(r"[0-9A-Za-zÀ-￿]+")

# Suffixes that mark identifier-like columns (customer_id, CustomerID, order_no …).
_ID_SUFFIXES = ("id", "key", "code", "no", "num", "number", "ref", "uuid", "guid")

ARABIC_PREFIXES = ("وال", "بال", "كال", "فال", "لل", "ال")
ARABIC_DIACRITICS_CHARS = "\u0640" + "".join(chr(c) for c in range(0x064B, 0x0660)) + "\u0670"
ARABIC_LETTER_MAP = (
    ("أ", "ا"),
    ("إ", "ا"),
    ("آ", "ا"),
    ("ٱ", "ا"),
    ("ى", "ي"),
    ("ؤ", "و"),
    ("ئ", "ي"),
    ("ک", "ك"),
    ("ی", "ي"),
)
_ARABIC_DIACRITICS = re.compile(r"[\u0610-\u061A\u0640\u064B-\u065F\u0670\u06D6-\u06ED]+")
_ARABIC_CHAR = re.compile(r"[\u0600-\u06FF]")
_ARABIC_WORD = re.compile(r"^[\u0600-\u06FF]+$")
_ARABIC_LETTER_TABLE = str.maketrans(dict(ARABIC_LETTER_MAP))


def has_arabic(text: str) -> bool:
    return bool(text and _ARABIC_CHAR.search(text))


def is_arabic_word(word: str) -> bool:
    return bool(word and _ARABIC_WORD.match(word))


def strip_arabic_diacritics(text: str) -> str:
    return _ARABIC_DIACRITICS.sub("", text) if text else ""


def normalize_arabic(text: str, *, strip_norm_chars: bool = True) -> str:
    """Strip Arabic diacritics/tatweel and unify Alef/Ya/Hamza/Persian letter variants."""
    if not text:
        return ""
    s = strip_arabic_diacritics(text)
    if strip_norm_chars and _ARABIC_CHAR.search(s):
        s = s.translate(_ARABIC_LETTER_TABLE)
    return s


def strip_arabic_prefix(word: str) -> str:
    """Strip attached Arabic definite article / preposition clitics when stem >= 3 chars."""
    if word in ("الله", "اللهم"):
        return word
    for p in ARABIC_PREFIXES:
        if word.startswith(p) and len(word) - len(p) >= 3:
            return word[len(p):]
    return word


def normalize_arabic_stem(word: str) -> str:
    """Canonical stem for one Arabic word: strip diacritics, drop definite clitics, unify letters."""
    if not word:
        return ""
    s = strip_arabic_diacritics(word)
    s = strip_arabic_prefix(s)
    return s.translate(_ARABIC_LETTER_TABLE)


def arabic_fts_sql_expr(column_expr: str) -> str:
    """Pure SQLite replace() chain matching normalize_arabic for FTS triggers and reindexing."""
    expr = column_expr
    for ch in ARABIC_DIACRITICS_CHARS:
        expr = f"replace({expr}, '{ch}', '')"
    for src, dst in ARABIC_LETTER_MAP:
        expr = f"replace({expr}, '{src}', '{dst}')"
    return expr

STOPWORDS = frozenset(
    """
    a an the of for to in on at by with from and or per vs versus is are was were be been
    what which who whom whose when where why how many much does do did show list give get
    find tell me my our their his her its this that these those all any each every
    please can could would should will there than then into over under between during
    last next previous current first top bottom most least total number count sum avg
    average min max minimum maximum
    """.split()
)


# Words a question is built from rather than a name it asks about: auxiliaries and
# negation. Dropped from a question's own tokens only -- never from indexed field
# text, where "Make", "Place" and "Order No" are ordinary column names.
QUESTION_WORDS = frozenset(
    """
    has have had having no not
    """.split()
)


def split_words(name: str) -> list[str]:
    """Split snake_case / camelCase / PascalCase / spaced names into words."""
    separated = _CAMEL_1.sub(" ", name.strip())
    separated = _CAMEL_2.sub(" ", separated)
    return [p for p in _SPLIT.split(separated) if p]


def to_label(name: str) -> str:
    """Human label with spaces between words (``purchase_orders`` → ``Purchase Orders``).

    Mirrors Auto Ontology's ``to_term_name``: acronyms stay upper-case.
    """
    return " ".join(p if p.isupper() and len(p) > 1 else p.capitalize() for p in split_words(name))


def singular(word: str) -> str:
    w = word.lower()
    if len(w) <= 3:
        return w
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith(("sses", "xes", "ches", "shes", "zes")):
        return w[:-2]
    if w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def compact(name: str) -> str:
    """Lower-case, separators removed: ``Delivery_City_ID`` → ``deliverycityid``."""
    return "".join(p.lower() for p in split_words(name))


def compact_singular(name: str) -> str:
    words = split_words(name)
    if not words:
        return ""
    words = [w.lower() for w in words]
    words[-1] = singular(words[-1])
    return "".join(words)


def id_base(column: str) -> str | None:
    """Return the entity part of an identifier-like column, or None.

    ``customer_id`` → ``customer``; ``DeliveryCityID`` → ``deliverycity``;
    ``order_no`` → ``order``; ``id`` → ``""``.
    """
    words = [w.lower() for w in split_words(column)]
    if not words:
        return None
    if words[-1] in _ID_SUFFIXES:
        return "".join(words[:-1])
    low = column.lower()
    # Unseparated lowercase forms such as ``customerid``.
    for suffix in ("id", "key", "uuid"):
        if low.endswith(suffix) and len(low) > len(suffix) + 2 and low.isalnum():
            return low[: -len(suffix)]
    return None


def is_id_like(column: str) -> bool:
    return id_base(column) is not None


def normalize_text(text: str) -> str:
    s = unicodedata.normalize("NFKC", text or "")
    s = normalize_arabic(s, strip_norm_chars=True)
    return s.casefold()


def tokens(text: str, *, drop_stopwords: bool = True) -> list[str]:
    """Search tokens: split camel/snake case, lowercase, singularize, and stem Arabic (one token per word)."""
    out: list[str] = []
    cleaned = strip_arabic_diacritics(unicodedata.normalize("NFKC", text or ""))
    for raw in _TOKEN.findall(cleaned):
        for word in split_words(raw) or [raw]:
            w = word.casefold()
            if drop_stopwords and w in STOPWORDS:
                continue
            if w.isascii():
                out.append(singular(w))
            elif _ARABIC_CHAR.search(w):
                out.append(normalize_arabic_stem(w))
            else:
                out.append(w)
    return out


@lru_cache(maxsize=4096)
def trigrams(text: str) -> frozenset[str]:
    """The trigrams of *text*, with two spaces in front and one behind.

    Memoized because a search compares the same field tokens over and over: one query against a
    300-table catalog makes about 220,000 comparisons over 330 distinct strings. The result is a
    frozenset because every caller gets the same object back and must not change it.
    """
    s = f"  {normalize_text(text)} "
    return frozenset(s[i : i + 3] for i in range(len(s) - 2))


def trigram_similarity(a: str, b: str) -> float:
    ta, tb = trigrams(a), trigrams(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


LABEL_RE = re.compile(r"^[^\s_].*[^\s_]$|^[^\s_]$")


def clean_label(name: str) -> str:
    """Normalize a proposed Term / attribute label to spaced words.

    ``PurchaseOrder`` and ``purchase_order`` become ``Purchase Order``; labels
    that already contain spaces (or non-ASCII text such as Korean) are kept,
    with whitespace collapsed.
    """
    name = " ".join((name or "").split())
    if not name:
        return name
    if " " in name or not name.isascii():
        return name
    return to_label(name)


def term_key(name: str) -> str:
    """Comparison key of a Term name: ``StaffMember``, ``staff_member``, ``staffmember`` and
    ``Staff Member`` share one (case folded, without spaces; punctuation still tells names apart)."""
    return "".join(clean_label(name or "").casefold().split())


def find_term(terms: list[dict[str, Any]], ref: str) -> dict[str, Any] | None:
    """The Term ``ref`` names: by id or exact name (ignoring case), then by the name in the
    spelling it was given (``StaffMember`` finds ``Staff Member``), then by a synonym."""
    ref = (ref or "").strip()
    if not ref:
        return None
    folded = ref.casefold()
    for t in terms:
        if t["id"] == ref or t["name"].casefold() == folded:
            return t
    key = term_key(ref)
    for t in terms:
        if term_key(t["name"]) == key:
            return t
    for t in terms:
        syns = t.get("synonyms") or []
        if any(s.casefold() == folded for s in syns) or any(term_key(s) == key for s in syns):
            return t
    return None
