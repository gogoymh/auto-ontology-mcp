"""Index the markdown notes of the user's Obsidian vault, without a model.

A model that transcribes notes one by one into ``save_passages`` misses notes, paraphrases quotes and
keeps stale excerpts. ``index_vault`` reads the vault itself, deterministically:

- each note becomes one source (``kind = 'vault_note'``, ``original`` = its vault path, ``content_hash``
  = sha256 of the body without frontmatter) and one Term (a concept whose body is only the
  ``[[link]]`` to the note, so the text is not stored twice);
- each heading section becomes a passage (split at paragraphs above ``MAX_PASSAGE_CHARS``), so a
  ``search_text`` hit links to ``[[note#heading]]``;
- ``[[wikilinks]]``, embeds and ``[text](note.md)`` links between notes become ``links_to`` relations,
  resolved like Obsidian (name without extension, shortest path), so ``WITH RECURSIVE`` walks them.

Running it again rereads nothing that did not change: notes with the same hash are skipped, a changed
note has only its passages replaced and its outgoing links reconciled, a deleted note loses its
passages and links, and a moved note (same hash, new path) keeps its source, passage and Term ids.
The writes of one call share one transaction per store, so a failure leaves nothing half written.
"""

from __future__ import annotations

import fnmatch
import hashlib
import logging
import os
import posixpath
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

import yaml

from . import vault
from .errors import KnowledgeError
from .naming import term_key
from .store import now
from .textindex import MAX_PASSAGE_CHARS, PASSAGE_TERMS, PASSAGES

if TYPE_CHECKING:  # pragma: no cover
    from .knowledge import Knowledge

logger = logging.getLogger(__name__)

NOTE_KIND = vault.INDEXED_NOTE_KIND
NOTE_EXTENSIONS = (".md", ".markdown")
LINK_RELATION = "links_to"
NOTE_LOCATOR = "whole note"  # term_source.locator of the Term a note became
MAX_NOTE_BYTES = 2 * 1024 * 1024
DEFAULT_LIMIT = 500
MAX_LIMIT = 5000
MAX_LISTED = 100  # longest list of skipped notes, unresolved links or warnings in a reply
MAX_EVIDENCE_CHARS = 300

_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_CLOSING_HASHES = re.compile(r"(?:^|[ \t]+)#+$")
_INLINE_CODE = re.compile(r"`[^`]*`")
_WIKILINK = re.compile(r"(!?)\[\[([^\[\]\n]+?)\]\]")
_MD_LINK = re.compile(r"(!?)\[[^\]\n]*\]\((?:<([^>\n]+)>|([^)\s]+))(?:\s+\"[^\"\n]*\")?\)")
_TAG = re.compile(r"(?<![^\s(])#([\w][\w/-]*)")
_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_ATTACHMENTS = frozenset(vault.ORIGINAL_EXTENSIONS - set(NOTE_EXTENSIONS))


@dataclass
class Link:
    target: str  # as written, for unresolved_links
    line: int
    evidence: str
    heading: str | None
    markdown: bool  # [text](path.md): resolved relative to the note's folder first


@dataclass
class Note:
    path: str  # vault-relative, posix
    title: str
    sha: str
    body: str
    body_line: int  # line number of the body's first line in the file
    aliases: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    links: list[Link] = field(default_factory=list)


# ------------------------------------------------------------------ parsing
def _as_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [p.strip() for p in value.split(",") if p.strip()]
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if v is not None and str(v).strip()]
    return []


def split_frontmatter(text: str, path: str, warnings: list[str]) -> tuple[dict[str, Any], str, int]:
    """(frontmatter, body, line number where the body starts). Bad YAML is reported, never raised."""
    lines = text.split("\n")
    if not lines or lines[0].rstrip() != "---":
        return {}, text, 1
    for i in range(1, len(lines)):
        if lines[i].rstrip() in ("---", "..."):
            raw, body = "\n".join(lines[1:i]), "\n".join(lines[i + 1:])
            try:
                meta = yaml.safe_load(raw) if raw.strip() else {}
            except yaml.YAMLError as exc:
                mark = getattr(exc, "problem_mark", None)
                where = f" (line {mark.line + 2})" if mark is not None else ""
                warnings.append(f"{path}: frontmatter is not valid YAML{where}; indexed without it")
                logger.warning("index_vault: invalid frontmatter in %s: %s", path, exc)
                meta = {}
            if meta is not None and not isinstance(meta, dict):
                warnings.append(f"{path}: frontmatter is not a mapping; indexed without it")
                meta = {}
            return meta or {}, body, i + 2
    return {}, text, 1  # no closing line: Obsidian shows it as text, so it is text


def _clean_heading(raw: str | None) -> str | None:
    text = _CLOSING_HASHES.sub("", (raw or "").strip()).strip()
    return text or None


def _scan_lines(body: str, first_line: int):
    """Yield (line number, line, heading or None, inside a code fence) for each body line."""
    fence: str | None = None
    for offset, line in enumerate(body.split("\n")):
        m = _FENCE.match(line)
        if fence is None and m:
            fence = m.group(1)
            yield first_line + offset, line, None, True
            continue
        if fence is not None:
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not line.strip().strip(fence[0]):
                fence = None
            yield first_line + offset, line, None, True
            continue
        h = _HEADING.match(line)
        yield first_line + offset, line, (_clean_heading(h.group(2)) or "") if h else None, False


def parse_note(path: str, text: str, warnings: list[str]) -> Note:
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    meta, body, body_line = split_frontmatter(text, path, warnings)
    stem = posixpath.basename(path).rsplit(".", 1)[0]
    title = meta.get("title") if isinstance(meta.get("title"), str) and meta["title"].strip() else stem
    note = Note(
        path=path, title=" ".join(str(title).split()), sha=hashlib.sha256(body.encode("utf-8")).hexdigest(),
        body=body, body_line=body_line, aliases=_as_list(meta.get("aliases") or meta.get("alias")),
    )
    tags: dict[str, str] = {}
    for t in _as_list(meta.get("tags") or meta.get("tag")):
        t = t.lstrip("#")
        if t:
            tags.setdefault(t.casefold(), t)
    heading: str | None = None
    for lineno, line, head, fenced in _scan_lines(body, body_line):
        if fenced:
            continue
        if head is not None:
            heading = head or heading
        plain = _INLINE_CODE.sub("", line)
        if head is None:
            for m in _TAG.finditer(plain):
                tag = m.group(1).rstrip("/-")
                if tag and not tag.replace("/", "").isdigit():
                    tags.setdefault(tag.casefold(), tag)
        evidence = line.strip()[:MAX_EVIDENCE_CHARS]
        for m in _WIKILINK.finditer(plain):
            target = m.group(2).split("|", 1)[0].split("#", 1)[0].strip()
            if target:
                note.links.append(Link(target, lineno, evidence, heading, False))
        for m in _MD_LINK.finditer(plain):
            raw = unquote((m.group(2) or m.group(3) or "").split("#", 1)[0]).strip()
            if raw and not _SCHEME.match(raw) and raw.lower().endswith(NOTE_EXTENSIONS):
                note.links.append(Link(raw, lineno, evidence, heading, True))
    note.tags = list(tags.values())
    return note


def _paragraphs(lines: list[tuple[int, str]]) -> list[list[tuple[int, str]]]:
    out: list[list[tuple[int, str]]] = [[]]
    for item in lines:
        if item[1].strip():
            out[-1].append(item)
        elif out[-1]:
            out.append([])
    return [p for p in out if p]


def _pieces(para: list[tuple[int, str]], limit: int) -> list[list[tuple[int, str]]]:
    """A paragraph longer than the limit, cut at line ends (and a single long line into slices)."""
    out: list[list[tuple[int, str]]] = [[]]
    size = 0
    for lineno, line in para:
        while len(line) > limit:
            if out[-1]:
                out.append([])
            out[-1].append((lineno, line[:limit]))
            out.append([])
            line = line[limit:]
            size = 0
        if out[-1] and size + 1 + len(line) > limit:
            out.append([])
            size = 0
        size += (1 if out[-1] else 0) + len(line)
        out[-1].append((lineno, line))
    return [p for p in out if p]


def sections(note: Note, limit: int = MAX_PASSAGE_CHARS) -> list[dict[str, Any]]:
    """Passages of a note: one per heading section, split at paragraph boundaries above ``limit`` characters."""
    groups: list[tuple[str | None, list[tuple[int, str]]]] = [(None, [])]
    for lineno, line, head, _ in _scan_lines(note.body, note.body_line):
        if head is not None:
            groups.append((head or None, []))
        else:
            groups[-1][1].append((lineno, line))
    out: list[dict[str, Any]] = []
    for heading, lines in groups:
        chunks: list[list[tuple[int, str]]] = []
        size = 0
        for para in _paragraphs(lines):
            text_len = len("\n".join(line for _, line in para))
            parts = _pieces(para, limit) if text_len > limit else [para]
            for part in parts:
                part_len = len("\n".join(line for _, line in part))
                if chunks and size + 2 + part_len <= limit and len(parts) == 1:
                    chunks[-1].extend([(part[0][0], ""), *part])
                    size += 2 + part_len
                else:
                    chunks.append(list(part))
                    size = part_len
        for chunk in chunks:
            text = "\n".join(line for _, line in chunk).strip()
            if not text:
                continue
            first, last = chunk[0][0], chunk[-1][0]
            out.append({
                "kind": "quote", "heading": heading, "text": text[:limit],
                "locator": f"line {first}" if first == last else f"lines {first}-{last}",
            })
    return out


# ------------------------------------------------------------------ walking
def _matches(rel: str, patterns: list[str], folder: bool = False) -> str | None:
    for pat in patterns:
        if fnmatch.fnmatch(rel, pat) or (folder and fnmatch.fnmatch(rel + "/", pat)):
            return pat
    return None


def _inside(path: Path, root: Path) -> bool:
    return vault.inside(path, root)


@dataclass
class Scan:
    notes: dict[str, Path] = field(default_factory=dict)  # every indexable note path in the vault
    skipped: list[dict[str, str]] = field(default_factory=list)


def walk(root: Path, k: "Knowledge", exclude: list[str]) -> Scan:
    """Find the vault's markdown notes, pruning folders and files that must not be indexed."""
    scan = Scan()
    wiki_dir = k.wiki_dir.resolve()
    originals = k.originals_dir.resolve()
    for folder, dirs, files in os.walk(root, followlinks=False):
        here = Path(folder)
        rel_dir = here.relative_to(root).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir
        keep = []
        for d in sorted(dirs):
            full = here / d
            rel = f"{rel_dir}/{d}" if rel_dir else d
            reason = None
            if d == ".obsidian":
                reason = "Obsidian settings folder"
            elif d == ".trash":
                reason = "Obsidian trash"
            elif d.startswith("."):
                reason = "hidden folder"
            elif full.is_symlink():
                target = full.resolve()
                reason = "symlink outside the vault" if not _inside(target, root) else "symlinked folder (not followed)"
            elif full.resolve() == originals:
                reason = "originals saved by the model (indexed through their sources)"
            elif full.resolve() == wiki_dir and wiki_dir != root:
                reason = "pages written by export_wiki"
            elif (pat := _matches(rel, exclude, folder=True)) is not None:
                reason = f"excluded by {pat!r}"
            if reason:
                scan.skipped.append({"path": rel + "/", "reason": reason})
                if reason.startswith("pages written") and originals.is_dir() and _inside(originals, full.resolve()):
                    inner = originals.relative_to(root).as_posix()
                    scan.skipped.append({"path": inner + "/", "reason": "originals saved by the model (indexed through their sources)"})
            else:
                keep.append(d)
        dirs[:] = keep
        for f in sorted(files):
            if not f.lower().endswith(NOTE_EXTENSIONS):
                continue
            full = here / f
            rel = f"{rel_dir}/{f}" if rel_dir else f
            reason = None
            if f.startswith("."):
                reason = "hidden file"
            elif full.is_symlink():
                reason = "symlink outside the vault" if not _inside(full.resolve(), root) else "symlink to another note (its target is indexed)"
            elif (pat := _matches(rel, exclude)) is not None:
                reason = f"excluded by {pat!r}"
            if reason:
                scan.skipped.append({"path": rel, "reason": reason})
            else:
                scan.notes[rel] = full
    return scan


class Resolver:
    """Obsidian's link resolution: a path when one is given, else the note name, the shortest path winning."""

    def __init__(self, paths: list[str]) -> None:
        self.by_path: dict[str, str] = {}
        self.by_name: dict[str, list[str]] = {}
        for p in paths:
            key = _strip_ext(p).casefold()
            self.by_path[key] = p
            self.by_name.setdefault(posixpath.basename(key), []).append(p)

    @staticmethod
    def _best(hits: list[str]) -> str | None:
        return min(hits, key=lambda p: (p.count("/"), len(p), p)) if hits else None

    def resolve(self, link: Link, from_path: str) -> str | None:
        target = link.target.replace("\\", "/").strip()
        if posixpath.splitext(target)[1].lower() in _ATTACHMENTS:
            return ""  # an image, PDF or other attachment, not a note
        key = _strip_ext(target).casefold()
        if link.markdown and not key.startswith("/"):
            local = posixpath.normpath(posixpath.join(posixpath.dirname(from_path.casefold()), key))
            if local in self.by_path:
                return self.by_path[local]
        key = key.lstrip("/")
        if "/" in key:
            if key in self.by_path:
                return self.by_path[key]
            return self._best([p for k_, p in self.by_path.items() if k_.endswith("/" + key)])
        return self._best(self.by_name.get(key, []))


def _strip_ext(path: str) -> str:
    low = path.lower()
    for ext in NOTE_EXTENSIONS:
        if low.endswith(ext):
            return path[: -len(ext)]
    return path


# ------------------------------------------------------------------ indexing
def _scope(root: Path, path: str | None) -> tuple[Path, str]:
    if not path or path.strip() in ("", ".", "/"):
        return root, ""
    raw = Path(path.strip()).expanduser()
    if raw.is_absolute() or ".." in raw.parts:
        raise KnowledgeError(f"path {path!r} must be a folder inside the vault, relative to it (no '..' or absolute path); the vault is {root}.")
    full = (root / raw).resolve()
    if not _inside(full, root):
        raise KnowledgeError(f"path {path!r} resolves outside the vault ({root}).")
    if not full.exists():
        raise KnowledgeError(f"path {path!r} does not exist in the vault ({root}).")
    return full, full.relative_to(root).as_posix()


def _in_scope(rel: str, scope: str) -> bool:
    return not scope or rel == scope or rel.startswith(scope.rstrip("/") + "/")


def _capped(items: list[Any]) -> list[Any]:
    return items[:MAX_LISTED]


def index_vault(
    k: "Knowledge", path: str | None = None, exclude: list[str] | str | None = None, dry_run: bool = False,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    started = time.perf_counter()
    root = k.vault_root.expanduser()
    if not root.is_dir():
        raise KnowledgeError(f"The vault {root} does not exist. Set AUTO_ONTOLOGY_VAULT to your Obsidian vault folder.")
    root = root.resolve()
    patterns = _as_list(exclude) if isinstance(exclude, str) else [str(p).strip() for p in exclude or [] if str(p).strip()]
    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    _, scope = _scope(root, path)
    logger.info("index_vault: vault=%s scope=%s exclude=%s dry_run=%s limit=%d", root, scope or ".", patterns, dry_run, limit)

    scan = walk(root, k, patterns)
    skipped = [s for s in scan.skipped if _in_scope(s["path"].rstrip("/"), scope)]
    warnings: list[str] = []
    notes: dict[str, Note] = {}
    for rel, full in scan.notes.items():
        if not _in_scope(rel, scope):
            continue
        reason = None
        try:
            size = full.stat().st_size
            if size > MAX_NOTE_BYTES:
                reason = f"larger than {MAX_NOTE_BYTES // (1024 * 1024)} MB ({size} bytes)"
            else:
                text = full.read_bytes().decode("utf-8")
                if text.startswith("---") and vault_generated(full):
                    reason = "page written by export_wiki"
        except UnicodeDecodeError:
            reason = "not UTF-8 text"
        except OSError as exc:
            reason = f"unreadable ({exc.strerror or exc})"
        if reason:
            skipped.append({"path": rel, "reason": reason})
            continue
        notes[rel] = parse_note(rel, text, warnings)
    # Links resolve against every indexable note, also outside the scope; the skipped ones are not targets.
    unreadable = {s["path"] for s in skipped}
    resolver = Resolver([p for p in scan.notes if p not in unreadable])
    logger.info("index_vault: %d notes in scope, %d skipped, %d warnings", len(notes), len(skipped), len(warnings))

    ds = k.ds(create=not dry_run)
    existing: dict[str, dict[str, Any]] = {}
    modeled: set[str] = set()
    if ds is not None and k.path.exists():
        with k._write() as con:
            k._ensure_source_columns(con)
            for r in con.execute("SELECT id, title, kind, original, content_hash, tags FROM sources WHERE original IS NOT NULL"):
                if r["kind"] == NOTE_KIND:
                    existing[r["original"]] = dict(r)
                else:
                    modeled.add(r["original"])
    every_note = existing
    existing = {p: r for p, r in existing.items() if _in_scope(p, scope)}

    plan = _classify(notes, existing, modeled)
    plan.apply_limit(limit)
    desired = _desired_links(notes, plan, resolver)
    summary = plan.summary(len(notes), dry_run, desired, skipped, warnings, root, scope, limit)
    if dry_run or ds is None:
        summary["passages"] = sum(len(sections(notes[rel])) for rel in [*plan.added, *plan.changed])
        summary["seconds"] = round(time.perf_counter() - started, 3)
        logger.info("index_vault: dry run %s", {k_: v for k_, v in summary.items() if isinstance(v, int)})
        return summary
    written = _write(k, ds, notes, plan, desired, every_note)
    summary.update(written)
    summary["seconds"] = round(time.perf_counter() - started, 3)
    logger.info(
        "index_vault: added=%d changed=%d unchanged=%d renamed=%d removed=%d links=%d in %.2fs",
        summary["added"], summary["changed"], summary["unchanged"], summary["renamed"], summary["removed"],
        summary["links"], summary["seconds"],
    )
    return summary


def vault_generated(path: Path) -> bool:
    from .wiki import _is_generated  # noqa: PLC0415 (wiki imports the knowledge store)

    return _is_generated(path)


@dataclass
class Plan:
    added: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    renamed: list[tuple[dict[str, Any], str]] = field(default_factory=list)  # (old source row, new path)
    removed: list[dict[str, Any]] = field(default_factory=list)
    already_modeled: list[str] = field(default_factory=list)
    deferred: list[str] = field(default_factory=list)
    existing: dict[str, dict[str, Any]] = field(default_factory=dict)

    def apply_limit(self, limit: int) -> None:
        budget = limit
        for name in ("removed", "renamed", "changed", "added"):
            items = getattr(self, name)
            keep, rest = items[:budget], items[budget:]
            budget -= len(keep)
            setattr(self, name, keep)
            for item in rest:
                if name == "removed":
                    self.deferred.append(item["original"])
                elif name == "renamed":
                    self.deferred.append(item[1])
                else:
                    self.deferred.append(item)
        if self.deferred:
            logger.info("index_vault: %d notes left for the next call (limit %d)", len(self.deferred), limit)

    def summary(self, scanned, dry_run, desired, skipped, warnings, root, scope, limit) -> dict[str, Any]:
        out: dict[str, Any] = {
            "vault": str(root),
            **({"path": scope} if scope else {}),
            "scanned": scanned,
            "added": len(self.added),
            "changed": len(self.changed),
            "unchanged": len(self.unchanged),
            "renamed": len(self.renamed),
            "removed": len(self.removed),
            "passages": 0,
            "links": len(desired["links"]),
            "unresolved_links": _capped(desired["unresolved"]),
            "skipped": _capped(skipped),
            "warnings": _capped(warnings),
            "dry_run": dry_run,
        }
        if self.renamed:
            out["renames"] = _capped([{"from": old["original"], "to": new} for old, new in self.renamed])
        if self.already_modeled:
            out["already_modeled"] = _capped(self.already_modeled)
        for key, items in (("unresolved_links", desired["unresolved"]), ("skipped", skipped), ("warnings", warnings)):
            if len(items) > MAX_LISTED:
                out[f"{key}_total"] = len(items)
        if self.deferred:
            out["remaining"] = len(self.deferred)
            out["next_step"] = (
                f"{len(self.deferred)} notes are left (limit {limit} per call). Call index_vault again with the same "
                "arguments; notes indexed now are skipped as unchanged."
            )
        elif dry_run:
            out["next_step"] = "Nothing was written. Call index_vault without dry_run to index these notes."
        else:
            out["next_step"] = (
                "Search the notes with search_text (hits link to [[note#heading]]) and walk links_to in term_relations "
                "with WITH RECURSIVE. Run index_vault again after editing notes: only changed notes are read again."
            )
        return out


def _note_tags(note: Note) -> str | None:
    from .knowledge import _normalize_tags  # noqa: PLC0415

    return _normalize_tags(note.tags) if note.tags else None


def _classify(notes: dict[str, Note], existing: dict[str, dict[str, Any]], modeled: set[str]) -> Plan:
    plan = Plan(existing=existing)
    fresh: list[str] = []
    for rel, note in sorted(notes.items()):
        row = existing.get(rel)
        if rel in modeled:  # the model saved this note as a source: its passages are the model's, not ours
            plan.already_modeled.append(rel)
        elif row is None:
            fresh.append(rel)
        elif row["content_hash"] == note.sha and row["title"] == note.title and row["tags"] == _note_tags(note):
            plan.unchanged.append(rel)
        else:
            plan.changed.append(rel)
    gone = {p: r for p, r in existing.items() if p not in notes or p in modeled}
    by_hash: dict[str, list[dict[str, Any]]] = {}
    for row in sorted(gone.values(), key=lambda r: r["original"]):
        by_hash.setdefault(row["content_hash"], []).append(row)
    for rel in fresh:
        olds = by_hash.get(notes[rel].sha)
        if olds:
            old = olds.pop(0)
            plan.renamed.append((old, rel))
            gone.pop(old["original"], None)
        else:
            plan.added.append(rel)
    plan.removed = sorted(gone.values(), key=lambda r: r["original"])
    logger.info(
        "index_vault: plan added=%d changed=%d unchanged=%d renamed=%d removed=%d already_modeled=%d",
        len(plan.added), len(plan.changed), len(plan.unchanged), len(plan.renamed), len(plan.removed), len(plan.already_modeled),
    )
    return plan


def _desired_links(notes: dict[str, Note], plan: Plan, resolver: Resolver) -> dict[str, Any]:
    """Note-to-note links of every note in scope that is indexed after this call, by path."""
    linking = [*plan.unchanged, *plan.changed, *plan.added, *(new for _, new in plan.renamed)]
    links: dict[tuple[str, str], Link] = {}
    unresolved: list[dict[str, Any]] = []
    for rel in sorted(linking):
        for link in notes[rel].links:
            target = resolver.resolve(link, rel)
            if target is None:
                unresolved.append({"note": rel, "target": link.target, "line": link.line})
            elif target and target != rel:
                links.setdefault((rel, target), link)
    return {"links": links, "unresolved": unresolved}


def _label(text: str) -> str:
    """A note's Term name: its title as written (2026-12-01 stays 2026-12-01), whitespace collapsed."""
    return " ".join((text or "").split())


def _unique_name(title: str, rel: str, taken: dict[str, dict[str, Any]]) -> str:
    for candidate in (_label(title), _label(_strip_ext(rel))):
        if candidate and term_key(candidate) not in taken:
            return candidate
    n = 2
    while term_key(f"{_label(title)} ({n})") in taken:
        n += 1
    return f"{_label(title)} ({n})"


def _write(
    k: "Knowledge", ds: dict[str, Any], notes: dict[str, Note], plan: Plan, desired: dict[str, Any],
    every_note: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Apply the plan: knowledge.sqlite and the ontology store each in one transaction, the store's inside."""
    from .knowledge import concept_row, is_builtin  # noqa: PLC0415

    store = k.store
    k.index.ensure_schema(ds)
    terms = {t["id"]: t for t in store.terms(ds["id"])}
    note_links = store.all(
        "SELECT ts.term_id, ts.source_id FROM term_source ts JOIN term t ON t.id = ts.term_id "
        "WHERE t.datasource_id = ? AND ts.locator = ?",
        (ds["id"], NOTE_LOCATOR),
    )
    term_of_source = {lk["source_id"]: lk["term_id"] for lk in note_links if lk["term_id"] in terms}
    rels = store.all(
        "SELECT id, source_term_id, target_term_id, source_id, evidence, description FROM term_relation "
        "WHERE datasource_id = ? AND relation = ?",
        (ds["id"], LINK_RELATION),
    )
    sources_per_term: dict[str, int] = {}
    for row in store.all("SELECT term_id FROM term_source"):
        sources_per_term[row["term_id"]] = sources_per_term.get(row["term_id"], 0) + 1
    other_rels: dict[str, int] = {}
    for row in store.all(
        "SELECT source_term_id, target_term_id FROM term_relation WHERE datasource_id = ? AND relation != ?", (ds["id"], LINK_RELATION)
    ):
        for tid in (row["source_term_id"], row["target_term_id"]):
            other_rels[tid] = other_rels.get(tid, 0) + 1
    entity_tables = [t["spec"]["table"] for t in terms.values() if t.get("spec") and not is_builtin(t)]
    by_key: dict[str, dict[str, Any]] = {}
    for t in terms.values():
        by_key.setdefault(term_key(t["name"]), t)
    by_synonym: dict[str, dict[str, Any]] = {}
    for t in terms.values():
        for s in t.get("synonyms") or []:
            by_synonym.setdefault(term_key(s), t)
    claimed = set(term_of_source.values())

    stamp = now()
    note_term: dict[str, str] = {}  # note path -> Term id
    sid_of: dict[str, int] = {}  # note path -> source id
    counts = {"inserted": 0, "updated": 0, "deleted": 0}
    created_terms = removed_terms = updated_terms = 0
    deleted_tids: set[str] = set()
    links_added = links_removed = links_updated = 0

    def lookup(title: str) -> dict[str, Any] | None:
        key = term_key(title)
        return by_key.get(key) or by_synonym.get(key)

    def write_passages(kcon, rel: str, sid: int, tid: str) -> None:
        prepared = [{**p, "terms": [tid]} for p in sections(notes[rel])]
        result = k.index.write_passages(kcon, sid, prepared, {tid.casefold(): tid}, replace=True)
        for key in counts:
            counts[key] += len(result[key])

    with store.tx() as scon, k._write(foreign_keys=False) as kcon:
        # 1. Sources: new rows for added notes, new paths for renamed ones, new hashes for changed ones.
        for rel in plan.unchanged:
            sid_of[rel] = plan.existing[rel]["id"]
        for rel in plan.changed:
            note, sid = notes[rel], plan.existing[rel]["id"]
            kcon.execute("UPDATE sources SET title = ?, tags = ?, content_hash = ? WHERE id = ?", (note.title, _note_tags(note), note.sha, sid))
            sid_of[rel] = sid
        for old, rel in plan.renamed:
            note = notes[rel]
            kcon.execute(
                "UPDATE sources SET title = ?, tags = ?, original = ?, content_hash = ? WHERE id = ?",
                (note.title, _note_tags(note), rel, note.sha, old["id"]),
            )
            sid_of[rel] = old["id"]
            logger.info("index_vault: %s moved to %s (source %d kept)", old["original"], rel, old["id"])
        for rel in plan.added:
            note = notes[rel]
            values = {"kind": NOTE_KIND, "original": rel, "content_hash": note.sha}
            if note.tags:
                values["tags"] = _note_tags(note)
            sid_of[rel] = k._insert_source(kcon, note.title, values)

        # 2. Terms: one per note, reusing a Term of the same name nobody else's note claimed.
        for rel, sid in sid_of.items():
            note = notes[rel]
            link_body = vault.wikilink(rel)
            tid = term_of_source.get(sid)
            if tid is None:
                found = lookup(note.title)
                if found is not None and not is_builtin(found) and found["id"] not in claimed:
                    tid = found["id"]
                else:
                    taken = {**by_key, **({term_key(note.title): found} if found else {})}
                    row = concept_row(ds["id"], _unique_name(note.title, rel, taken), stamp, synonyms=note.aliases, body=link_body)
                    store.insert("term", row, scon)
                    terms[row["id"]] = row
                    by_key[term_key(row["name"])] = row
                    tid = row["id"]
                    created_terms += 1
                claimed.add(tid)
                scon.execute(
                    "INSERT OR REPLACE INTO term_source (term_id, source_id, locator, evidence, created_at) VALUES (?, ?, ?, ?, ?)",
                    (tid, sid, NOTE_LOCATOR, None, stamp),
                )
                sources_per_term[tid] = sources_per_term.get(tid, 0) + 1
            term = terms[tid]
            values: dict[str, Any] = {}
            synonyms = list(term.get("synonyms") or [])
            known = {term_key(s) for s in synonyms} | {term_key(term["name"])}
            new_syns = [a for a in note.aliases if term_key(a) not in known]
            if new_syns:
                values["synonyms"] = synonyms + new_syns
            old_path = next((old["original"] for old, new in plan.renamed if new == rel), rel)
            if term.get("body") == vault.wikilink(old_path):  # the Term this note became, not one the model wrote
                if old_path != rel:
                    values["body"] = link_body
                name = _label(note.title)
                if name and term_key(name) != term_key(term["name"]) and term_key(name) not in by_key:
                    by_key.pop(term_key(term["name"]), None)
                    values["name"] = name
                    by_key[term_key(name)] = term
            if values:
                values["updated_at"] = stamp
                store.update("term", tid, values, scon)
                term.update(values)
                updated_terms += 1
            note_term[rel] = tid

        # 3. Passages: replaced for added and changed notes; a moved note's passages keep their ids.
        for rel in [*plan.changed, *plan.added]:
            write_passages(kcon, rel, sid_of[rel], note_term[rel])
        for rel in plan.unchanged:  # repair a note whose Term was missing (an earlier call stopped halfway)
            if plan.existing[rel]["id"] not in term_of_source:
                write_passages(kcon, rel, sid_of[rel], note_term[rel])

        # 4. Removed notes: their passages, their source (unless records cite it) and the Term made for them.
        for row in plan.removed:
            sid = row["id"]
            stale = [r[0] for r in kcon.execute(f"SELECT id FROM {PASSAGES} WHERE source_id = ?", (sid,))]
            if stale:
                marks = ",".join("?" for _ in stale)
                kcon.execute(f"DELETE FROM {PASSAGE_TERMS} WHERE passage_id IN ({marks})", stale)
                kcon.execute(f"DELETE FROM {PASSAGES} WHERE id IN ({marks})", stale)
                counts["deleted"] += len(stale)
            cited = any(
                kcon.execute(f'SELECT 1 FROM "{table}" WHERE _source_id = ? LIMIT 1', (sid,)).fetchone() for table in entity_tables
            )
            if cited:
                kcon.execute("UPDATE sources SET kind = 'note', original = NULL, content_hash = NULL WHERE id = ?", (sid,))
            else:
                kcon.execute("DELETE FROM sources WHERE id = ?", (sid,))
            tid = term_of_source.get(sid)
            scon.execute("DELETE FROM term_source WHERE source_id = ? AND locator = ?", (sid, NOTE_LOCATOR))
            if tid and tid in terms:
                term = terms[tid]
                owned = (term.get("body") or "") in ("", vault.wikilink(row["original"])) and not term.get("spec")
                shared = sources_per_term.get(tid, 0) > 1 or other_rels.get(tid, 0) or kcon.execute(
                    f"SELECT 1 FROM {PASSAGE_TERMS} WHERE term_id = ? LIMIT 1", (tid,)
                ).fetchone()
                if owned and not shared:
                    scon.execute("DELETE FROM term WHERE id = ?", (tid,))  # its relations go with it (ON DELETE CASCADE)
                    deleted_tids.add(tid)
                    removed_terms += 1
            logger.info("index_vault: %s removed (source %d%s)", row["original"], sid, ", kept for its records" if cited else "")

        # 5. links_to relations: reconcile the links of every note this call read.
        reconcile = {sid_of[rel] for rel in sid_of} | {row["id"] for row in plan.removed}
        reconcile -= {plan.existing[p]["id"] for p in plan.deferred if p in plan.existing}
        want: dict[tuple[str, str], tuple[int, Link]] = {}
        pending = 0
        for (src, dst), link in desired["links"].items():
            to_tid = note_term.get(dst)
            if to_tid is None and dst in every_note:  # a note outside the scope, or left for the next call
                to_tid = term_of_source.get(every_note[dst]["id"])
            if to_tid is None and dst in plan.already_modeled:  # the model saved it: its concept, if one has its name
                found = lookup(notes[dst].title)
                to_tid = found["id"] if found and not is_builtin(found) else None
            if to_tid is None or note_term[src] == to_tid:
                pending += to_tid is None
                continue
            want.setdefault((note_term[src], to_tid), (sid_of[src], link))
        have = {(r["source_term_id"], r["target_term_id"]): r for r in rels}
        for pair, r in have.items():
            if pair not in want and r["source_id"] in reconcile:
                if not deleted_tids.intersection(pair):
                    scon.execute("DELETE FROM term_relation WHERE id = ?", (r["id"],))
                links_removed += 1
        for (from_tid, to_tid), (sid, link) in want.items():
            locator = f"line {link.line}" + (f" under {link.heading!r}" if link.heading else "")
            old = have.get((from_tid, to_tid))
            if old is not None and old["source_id"] == sid and old["evidence"] == link.evidence and old["description"] == locator:
                continue
            k._save_relation(
                scon, ds["id"], from_tid, to_tid,
                {"relation": LINK_RELATION, "evidence": link.evidence, "description": locator}, sid, stamp,
            )
            if old is None:
                links_added += 1
            else:
                links_updated += 1

        wrote = bool(plan.added or plan.changed or plan.renamed or plan.removed or created_terms or updated_terms
                     or links_added or links_removed or links_updated or counts["inserted"] or counts["updated"])
        if wrote:
            store.log(
                "vault", None, "index",
                {"added": len(plan.added), "changed": len(plan.changed), "renamed": len(plan.renamed), "removed": len(plan.removed),
                 "links_added": links_added, "links_removed": links_removed},
                scon,
            )
    if wrote:
        k._refresh(ds, (PASSAGES, PASSAGE_TERMS, "sources"))
        k.index.sync()
    out: dict[str, Any] = {
        "passages": counts["inserted"] + counts["updated"],
        "passages_deleted": counts["deleted"],
        "links": len(want),
        "links_added": links_added,
        "links_removed": links_removed,
        "terms_created": created_terms,
    }
    if removed_terms:
        out["terms_removed"] = removed_terms
    if pending:
        out["links_pending"] = pending
    return out
