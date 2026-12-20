"""Structure, link, length, code-fence, and English-heading checks for README.md and docs/."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

TARGET_DOCS = (
    "README.md",
    "docs/knowledge-base.md",
    "docs/validation-and-safety.md",
    "docs/trilogy/README.md",
)

HANGUL_RE = re.compile(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7a3]")
FENCE_RE = re.compile(r"^\s*(`{3,})")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
INLINE_CODE_RE = re.compile(r"`[^`]*`")
MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
HTML_ATTR_LINK_RE = re.compile(r"""\b(?:href|src|srcset)=["']([^"']+)["']""")
HTML_COMMENT_RE = re.compile(r"<!--.*?-->\n?", re.S)
SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def _read(rel_path: str) -> str:
    path = ROOT / rel_path
    assert path.is_file(), f"Expected documentation file is missing: {rel_path}"
    return path.read_text(encoding="utf-8")


def _iter_non_code_lines(text: str):
    """Yield (lineno, line) for lines outside fenced code blocks."""
    open_fence: str | None = None
    for lineno, line in enumerate(text.splitlines(), 1):
        m = FENCE_RE.match(line)
        if m:
            ticks = m.group(1)
            if open_fence is None:
                open_fence = ticks
            elif len(ticks) >= len(open_fence) and line.strip() == ticks:
                open_fence = None
            continue
        if open_fence is None:
            yield lineno, line


def _strip_heading_markup(heading: str) -> str:
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = text.replace("`", "")
    text = re.sub(r"(\*\*|__)", "", text)
    text = re.sub(r"(?<!\w)[*_]|[*_](?!\w)", "", text)
    return text.strip()


def _github_heading_slugs(text: str) -> set[str]:
    """Compute GitHub-compatible heading anchor slugs for a Markdown file."""
    counts: dict[str, int] = {}
    slugs: set[str] = set()
    for _, line in _iter_non_code_lines(text):
        m = HEADING_RE.match(line)
        if not m:
            continue
        clean = _strip_heading_markup(m.group(2)).lower()
        clean = re.sub(r"[^\w\s-]", "", clean)
        base = clean.replace(" ", "-")
        idx = counts.get(base, 0)
        counts[base] = idx + 1
        slug = base if idx == 0 else f"{base}-{idx}"
        slugs.add(slug)
    return slugs


def _extract_links(text: str) -> list[tuple[int, str]]:
    links: list[tuple[int, str]] = []
    for lineno, line in _iter_non_code_lines(text):
        scrubbed = INLINE_CODE_RE.sub("", line)
        for m in MD_LINK_RE.finditer(scrubbed):
            links.append((lineno, m.group(1).strip()))
        for m in HTML_ATTR_LINK_RE.finditer(scrubbed):
            raw = m.group(1).strip()
            for part in raw.split(","):
                target = part.strip().split()[0]
                if target:
                    links.append((lineno, target))
    return links


def test_code_fences_are_balanced():
    for rel_path in TARGET_DOCS:
        text = _read(rel_path)
        fence_lines = [
            lineno
            for lineno, line in enumerate(text.splitlines(), 1)
            if line.lstrip().startswith("```")
        ]
        assert len(fence_lines) % 2 == 0, (
            f"{rel_path} has an odd number of ``` fences ({len(fence_lines)}): lines {fence_lines}"
        )

        open_fence: tuple[int, str] | None = None
        for lineno, line in enumerate(text.splitlines(), 1):
            m = FENCE_RE.match(line)
            if not m:
                continue
            ticks = m.group(1)
            if open_fence is None:
                open_fence = (lineno, ticks)
            elif len(ticks) >= len(open_fence[1]) and line.strip() == ticks:
                open_fence = None
        assert open_fence is None, (
            f"{rel_path} has an unclosed code fence opened at line {open_fence[0]}"
        )


def test_readme_total_and_intro_length():
    readme = _read("README.md")
    assert len(readme) <= 55_000, f"README.md is {len(readme)} chars (limit 55,000)"
    assert "\n## " in readme, "README.md must have level-2 headings"
    intro = HTML_COMMENT_RE.sub("", readme.split("\n## ", 1)[0])
    assert len(intro) <= 3_000, (
        f"README.md intro before first '## ' is {len(intro)} chars (limit 3,000)"
    )


def test_ontology_trilogy_is_first_section_above_why():
    readme = _read("README.md")
    h2_headings = [
        _strip_heading_markup(m.group(2))
        for _, line in _iter_non_code_lines(readme)
        if (m := HEADING_RE.match(line)) and m.group(1) == "##"
    ]
    assert h2_headings, "README.md must have level-2 headings"
    assert h2_headings[0] == "The Ontology Trilogy", (
        f"First '##' heading in README.md must be 'The Ontology Trilogy', got {h2_headings[0]!r}"
    )
    assert "Why" in h2_headings, "README.md must contain '## Why'"
    assert h2_headings.index("The Ontology Trilogy") < h2_headings.index("Why")

    start_idx = readme.index("<!-- ontology-trilogy:start -->")
    end_idx = readme.index("<!-- ontology-trilogy:end -->")
    details_idx = readme.index(
        "<summary><b>Extracting files with Ontology Anything (I → III) and applying Lean mappings (II → III)</b></summary>"
    )
    details_close_idx = readme.index("</details>", details_idx)
    why_idx = readme.index("\n## Why\n")
    assert start_idx < end_idx < details_idx < details_close_idx < why_idx, (
        "The Ontology Trilogy marker block and its companion <details> block must appear above '## Why'"
    )


def test_readme_paragraph_and_table_cell_lengths():
    readme = _read("README.md")
    for lineno, line in _iter_non_code_lines(readme):
        stripped = line.strip()
        if stripped.startswith("|") and stripped.endswith("|"):
            cells = [c.strip() for c in re.split(r"(?<!\\)\|", stripped[1:-1])]
            for col_idx, cell in enumerate(cells, 1):
                assert len(cell) <= 1_000, (
                    f"README.md line {lineno} column {col_idx} is {len(cell)} chars (limit 1,000)"
                )
        else:
            assert len(line) <= 1_200, (
                f"README.md line {lineno} is {len(line)} chars (limit 1,200)"
            )


def test_readme_internal_anchors_and_relative_doc_links():
    slug_cache: dict[Path, set[str]] = {}

    def slugs_for(md_file: Path) -> set[str]:
        resolved = md_file.resolve()
        if resolved not in slug_cache:
            slug_cache[resolved] = _github_heading_slugs(
                resolved.read_text(encoding="utf-8")
            )
        return slug_cache[resolved]

    for rel_path in TARGET_DOCS:
        doc_path = ROOT / rel_path
        text = _read(rel_path)
        own_slugs = slugs_for(doc_path)

        for lineno, target in _extract_links(text):
            if SCHEME_RE.match(target) or target.startswith("//"):
                continue
            if target.startswith("#"):
                anchor = target[1:]
                assert anchor in own_slugs, (
                    f"{rel_path}:{lineno} broken internal anchor #{anchor}"
                )
                continue

            path_part, _, anchor = target.partition("#")
            path_part = path_part.split("?", 1)[0]
            if not path_part:
                continue
            resolved = (doc_path.parent / path_part).resolve()
            assert resolved.exists(), (
                f"{rel_path}:{lineno} broken relative link {target!r} -> {resolved}"
            )
            if anchor:
                md_target = resolved / "README.md" if resolved.is_dir() else resolved
                assert md_target.is_file() and md_target.suffix.lower() == ".md", (
                    f"{rel_path}:{lineno} anchor #{anchor} on non-Markdown target {target!r}"
                )
                target_slugs = slugs_for(md_target)
                assert anchor in target_slugs, (
                    f"{rel_path}:{lineno} broken anchor #{anchor} in {path_part!r}"
                )


def test_generated_markers_and_doc_guide_links():
    readme = _read("README.md")
    for marker in ("ontology-trilogy", "ontology-trilogy-figure", "yuniverse"):
        start_tag = f"<!-- {marker}:start -->"
        end_tag = f"<!-- {marker}:end -->"
        assert start_tag in readme, f"Missing marker {start_tag}"
        assert end_tag in readme, f"Missing marker {end_tag}"
        start_idx = readme.index(start_tag) + len(start_tag)
        end_idx = readme.index(end_tag)
        assert start_idx < end_idx, f"Marker order inverted for {marker}"
        assert readme[start_idx:end_idx].strip(), f"Empty marker block for {marker}"

    for expected_link in (
        "docs/knowledge-base.md",
        "docs/validation-and-safety.md",
        "docs/trilogy/README.md",
        "docs/operations.md",
        "docs/migration-and-recovery.md",
        "docs/evaluation/",
    ):
        assert expected_link in readme, f"README.md must link to {expected_link}"


def test_english_headings_and_prose():
    korean_sentence_ending = re.compile(r"(합니다|입니다|습니다|하세요|됩니다)(?:[.!?]|$)")
    for rel_path in TARGET_DOCS:
        text = _read(rel_path)
        headings = []
        for lineno, line in _iter_non_code_lines(text):
            m = HEADING_RE.match(line)
            if m:
                heading_text = _strip_heading_markup(m.group(2))
                headings.append((lineno, heading_text))
                assert not HANGUL_RE.search(heading_text), (
                    f"{rel_path}:{lineno} heading must be in English: {heading_text!r}"
                )
                assert re.search(r"[A-Za-z]", heading_text), (
                    f"{rel_path}:{lineno} heading has no English letters: {heading_text!r}"
                )
                continue

            scrubbed = INLINE_CODE_RE.sub("", line)
            assert not korean_sentence_ending.search(scrubbed), (
                f"{rel_path}:{lineno} contains Korean prose outside code blocks: {line!r}"
            )
            hangul_chars = len(HANGUL_RE.findall(scrubbed))
            if hangul_chars:
                latin_chars = len(re.findall(r"[A-Za-z]", scrubbed))
                assert hangul_chars <= 15 and latin_chars > hangul_chars, (
                    f"{rel_path}:{lineno} prose must be in English (except short Korean examples): {line!r}"
                )
        assert headings, f"{rel_path} must contain at least one Markdown heading"
