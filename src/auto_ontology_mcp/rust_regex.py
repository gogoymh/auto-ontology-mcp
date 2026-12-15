"""Compile pattern constraints written for Rust's ``regex`` crate (what Ontology Anything uses) with Python ``re``.

Rust accepts Unicode general-category classes such as ``\\p{Lu}`` and ``\\P{N}``, which ``re`` does not. They are
expanded into explicit code-point ranges built from ``unicodedata``. A pattern that still does not compile returns
None, matching Ontology Anything, which skips patterns its engine cannot compile (``Regex::new(..).ok()``).
"""

from __future__ import annotations

import functools
import logging
import re
import sys
import unicodedata

logger = logging.getLogger(__name__)

_CATEGORY_ALIASES = {
    "letter": "L", "uppercase_letter": "Lu", "lowercase_letter": "Ll", "titlecase_letter": "Lt",
    "modifier_letter": "Lm", "other_letter": "Lo", "mark": "M", "number": "N", "decimal_number": "Nd",
    "digit": "Nd", "letter_number": "Nl", "other_number": "No", "punctuation": "P", "symbol": "S",
    "separator": "Z", "space_separator": "Zs", "other": "C", "control": "Cc",
}

_VALID_CATEGORIES = frozenset({
    "L", "Lu", "Ll", "Lt", "Lm", "Lo",
    "M", "Mn", "Mc", "Me",
    "N", "Nd", "Nl", "No",
    "P", "Pc", "Pd", "Ps", "Pe", "Pi", "Pf", "Po",
    "S", "Sm", "Sc", "Sk", "So",
    "Z", "Zs", "Zl", "Zp",
    "C", "Cc", "Cf", "Cs", "Co", "Cn",
})

_PROPERTY = re.compile(r"\\([pP])(?:\{\^?([A-Za-z_ =]+)\}|([A-Za-z]))")


def _category(name: str) -> str | None:
    key = name.strip().replace(" ", "_")
    if "=" in key:  # \p{gc=Lu} / \p{General_Category=Lu}
        prop, _, key = key.partition("=")
        if prop.lower() not in ("gc", "general_category"):
            return None
    if key in _VALID_CATEGORIES:
        return key
    return _CATEGORY_ALIASES.get(key.lower())


@functools.lru_cache(maxsize=32)
def _ranges(cat: str) -> str:
    """Code-point ranges of one general category (or a one-letter group) as the inside of a character class."""
    out: list[str] = []
    start = prev = -2
    for cp in range(sys.maxunicode + 1):
        if unicodedata.category(chr(cp)).startswith(cat) if len(cat) == 1 else unicodedata.category(chr(cp)) == cat:
            if cp != prev + 1:
                if start >= 0:
                    out.append(_span(start, prev))
                start = cp
            prev = cp
    if start >= 0:
        out.append(_span(start, prev))
    return "".join(out)


def _span(a: int, b: int) -> str:
    return re.escape(chr(a)) if a == b else f"{re.escape(chr(a))}-{re.escape(chr(b))}"


def _translate(pattern: str) -> str | None:
    """Expand \\p{..}/\\P{..} into ranges; None when a class cannot be expressed in ``re``."""
    out: list[str] = []
    i, in_class = 0, False
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\":
            m = _PROPERTY.match(pattern, i)
            if m:
                negated = (m.group(1) == "P") ^ m.group(0).startswith(("\\p{^", "\\P{^"))
                cat = _category(m.group(2) or m.group(3))
                if cat is None or (negated and in_class):
                    return None
                body = _ranges(cat)
                if not body:
                    return None
                out.append(body if in_class else f"[{'^' if negated else ''}{body}]")
                i = m.end()
                continue
            out.append(pattern[i:i + 2])
            i += 2
            continue
        if ch == "[" and not in_class:
            in_class = True
        elif ch == "]" and in_class:
            in_class = False
        out.append(ch)
        i += 1
    return "".join(out)


@functools.lru_cache(maxsize=256)
def compile_pattern(pattern: str) -> re.Pattern[str] | None:
    """Compile a Rust-syntax pattern for ``re.search``, or None when it cannot be checked here."""
    try:
        return re.compile(pattern)
    except re.error:
        pass
    translated = _translate(pattern) if "\\p" in pattern or "\\P" in pattern else None
    if translated is not None:
        try:
            return re.compile(translated)
        except re.error:
            pass
    logger.info("rust_regex: pattern %r cannot be compiled with re; kept as stored_only", pattern)
    return None
