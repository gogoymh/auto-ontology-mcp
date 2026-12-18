"""Consistent backup and restore for ontology.db, knowledge.sqlite, and vault originals.

Uses SQLite's online backup API under the cross-process store lock, records SHA-256 checksums
and explicit recovery scope in manifest.json, verifies checksums and SQLite integrity before
restoring, rebuilds FTS and vector indexes after restore, and rolls back to a pre-restore
safety snapshot if restore fails midway.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .errors import OntologyError
from . import journal
from .staging import _copy, _drop
from .store import now

if TYPE_CHECKING:  # pragma: no cover
    from .service import OntologyService

logger = logging.getLogger(__name__)

MANIFEST_NAME = "manifest.json"
BACKUP_SCHEMA_VERSION = 1


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _sqlite_ok(path: Path) -> bool:
    con = sqlite3.connect(path, timeout=30)
    try:
        row = con.execute("PRAGMA integrity_check").fetchone()
        return bool(row and row[0] == "ok")
    except sqlite3.Error:
        return False
    finally:
        con.close()


def _copy_tree(src: Path, dst: Path) -> list[Path]:
    copied: list[Path] = []
    if not src.exists():
        return copied
    for item in sorted(src.rglob("*")):
        if item.is_file():
            rel = item.relative_to(src)
            target = dst / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            copied.append(target)
    return copied


def _forget_staging(path: Path) -> None:
    """A backup taken while a staging is open must not go on journaling after a restore."""
    con = sqlite3.connect(path, timeout=30)
    try:
        if journal.installed(con):
            journal.uninstall(con)
        con.commit()
    finally:
        con.close()


def create_backup(svc: "OntologyService", dest: str | Path, *, label: str | None = None) -> dict[str, Any]:
    """Create a consistent, checksummed backup of both SQLite stores and vault originals."""
    dest_path = Path(dest).expanduser().resolve()
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".aom_backup_", dir=str(dest_path.parent)))
    try:
        files: dict[str, dict[str, Any]] = {}
        included = ["ontology.db"]
        with svc.staging._process_lock():
            ont_dst = tmp_dir / "ontology.db"
            _copy(svc.store.path, ont_dst)
            _forget_staging(ont_dst)
            files["ontology.db"] = {"sha256": _sha256(ont_dst), "bytes": ont_dst.stat().st_size}

            kpath = svc.knowledge.path
            has_knowledge = kpath.exists()
            if has_knowledge:
                k_dst = tmp_dir / "knowledge.sqlite"
                _copy(kpath, k_dst)
                _forget_staging(k_dst)
                files["knowledge.sqlite"] = {"sha256": _sha256(k_dst), "bytes": k_dst.stat().st_size}
                included.append("knowledge.sqlite")

            orig_dir = svc.knowledge.originals_dir
            orig_files = _copy_tree(orig_dir, tmp_dir / "originals")
            if orig_files:
                included.append("originals")
            for f in orig_files:
                rel = f.relative_to(tmp_dir).as_posix()
                files[rel] = {"sha256": _sha256(f), "bytes": f.stat().st_size}

            revision = svc.store.revision()

        recovery_scope = {
            "included": included,
            "rebuilt_on_restore": ["fts_index", "vector_index"],
            "excluded": ["registered_databases"],
        }
        manifest = {
            "schema_version": BACKUP_SCHEMA_VERSION,
            "created_at": now(),
            "label": label,
            "revision": revision,
            "has_knowledge": has_knowledge,
            "originals_count": len(orig_files),
            "files": files,
            "recovery_scope": recovery_scope,
        }
        (tmp_dir / MANIFEST_NAME).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        if dest_path.exists():
            shutil.rmtree(dest_path)
        shutil.move(str(tmp_dir), str(dest_path))
        logger.info("Created consistent backup at %s (%d files)", dest_path, len(files))
        return {
            "backup_dir": str(dest_path),
            "created_at": manifest["created_at"],
            "revision": revision,
            "file_count": len(files),
            "originals_count": len(orig_files),
            "recovery_scope": recovery_scope,
            "manifest_path": str(dest_path / MANIFEST_NAME),
        }
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def verify_backup(backup_dir: str | Path) -> dict[str, Any]:
    """Verify backup manifest, file SHA-256 checksums, and SQLite integrity."""
    bdir = Path(backup_dir).expanduser().resolve()
    mpath = bdir / MANIFEST_NAME
    if not mpath.exists():
        raise OntologyError(f"Backup manifest missing: {mpath}")
    try:
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise OntologyError(f"Backup manifest is corrupted: {exc}") from exc

    problems: list[str] = []
    files: dict[str, dict[str, Any]] = manifest.get("files") or {}
    if "ontology.db" not in files:
        problems.append("manifest is missing ontology.db")
    for rel, meta in files.items():
        fpath = bdir / rel
        if not fpath.exists():
            problems.append(f"missing file: {rel}")
            continue
        actual_hash = _sha256(fpath)
        if actual_hash != meta.get("sha256"):
            problems.append(f"checksum mismatch for {rel}")
        if rel.endswith((".db", ".sqlite")) and not _sqlite_ok(fpath):
            problems.append(f"SQLite integrity check failed for {rel}")

    return {
        "valid": not problems,
        "backup_dir": str(bdir),
        "file_count": len(files),
        "problems": problems,
        "manifest": manifest,
    }


def _restore_originals(src_dir: Path, dst_dir: Path) -> int:
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    if not src_dir.exists():
        return 0
    copied = _copy_tree(src_dir, dst_dir)
    return len(copied)


def restore_backup(
    svc: "OntologyService",
    backup_dir: str | Path,
    *,
    rebuild_vectors: bool = True,
    fail_hook: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Restore SQLite stores and vault originals from backup, rebuilding indexes and rolling back on failure."""
    if svc.staging.open():
        raise OntologyError("A staging is open; commit it or roll it back before restoring a backup. Nothing was changed.")
    check = verify_backup(backup_dir)
    if not check["valid"]:
        raise OntologyError("Backup verification failed; nothing was changed: " + "; ".join(check["problems"]))

    bdir = Path(backup_dir).expanduser().resolve()
    manifest = check["manifest"]
    kpath = svc.knowledge.path
    orig_dir = svc.knowledge.originals_dir

    # Take a pre-restore safety snapshot so any mid-restore failure can be undone cleanly.
    safety_dir = Path(tempfile.mkdtemp(prefix=".aom_pre_restore_", dir=str(svc.store.path.parent)))
    had_knowledge = kpath.exists()
    had_originals = orig_dir.exists()
    try:
        with svc.staging._process_lock():
            _copy(svc.store.path, safety_dir / "ontology.db")
            if had_knowledge:
                _copy(kpath, safety_dir / "knowledge.sqlite")
            if had_originals:
                _copy_tree(orig_dir, safety_dir / "originals")

            try:
                _copy(bdir / "ontology.db", svc.store.path)
                if fail_hook:
                    fail_hook("after_ontology")

                if manifest.get("has_knowledge") and (bdir / "knowledge.sqlite").exists():
                    _copy(bdir / "knowledge.sqlite", kpath)
                else:
                    _drop(kpath)
                if fail_hook:
                    fail_hook("after_knowledge")

                restored_originals = _restore_originals(bdir / "originals", orig_dir)
                if fail_hook:
                    fail_hook("after_originals")
            except Exception as exc:
                # Failure recovery: restore live state from pre-restore safety snapshot.
                logger.error("Restore failed (%s); rolling back to pre-restore snapshot", exc)
                _copy(safety_dir / "ontology.db", svc.store.path)
                if had_knowledge and (safety_dir / "knowledge.sqlite").exists():
                    _copy(safety_dir / "knowledge.sqlite", kpath)
                else:
                    _drop(kpath)
                if had_originals:
                    _restore_originals(safety_dir / "originals", orig_dir)
                elif orig_dir.exists():
                    shutil.rmtree(orig_dir)
                svc.staging._forget_caches()
                raise OntologyError(
                    f"Restore failed ({exc}); rolled back live stores and originals to pre-restore state."
                ) from exc

            # Clear caches and rebuild derived indexes (FTS + vector index).
            svc._docs_cache.clear()
            svc._synced_docs.clear()
            svc._synced_ontology_digest.clear()
            svc._noise.clear()
            svc._missed.clear()

            fts_rebuilt = False
            svc.knowledge.index._ready = None
            if kpath.exists() and svc.knowledge.ds(create=False):
                svc.knowledge.index.sync(force=True)
                fts_rebuilt = True

            vector_rebuilt = False
            vector_datasources: list[str] = []
            if rebuild_vectors:
                try:
                    _drop(svc.vectors.path)
                    if svc.vectors.is_available():
                        for ds in svc.store.datasources():
                            docs = svc._docs(ds)
                            svc._sync_ontology_vectors(ds, docs)
                            vector_datasources.append(ds["name"])
                    vector_rebuilt = True
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Vector index rebuild skipped or failed: %s", exc)

            svc.store.log(
                "backup",
                bdir.name,
                "restore",
                {
                    "originals_restored": restored_originals,
                    "fts_rebuilt": fts_rebuilt,
                    "vector_rebuilt": vector_rebuilt,
                },
            )
        return {
            "restored": True,
            "backup_dir": str(bdir),
            "originals_restored": restored_originals,
            "fts_index_rebuilt": fts_rebuilt,
            "vector_index_rebuilt": vector_rebuilt,
            "vector_datasources": vector_datasources,
            "recovery_scope": manifest.get("recovery_scope"),
        }
    finally:
        shutil.rmtree(safety_dir, ignore_errors=True)
