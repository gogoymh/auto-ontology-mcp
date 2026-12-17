"""scripts/ship_guard.sh, step 1 of the workflow "preconquer-gogoymh to main" (AOM-244).

Each test builds a throwaway origin and clone and puts a fake `Preconquer-cua` on PATH that logs its
calls. The guard must start preconquer-to-main (which opens ship pull requests) only when
preconquer-gogoymh, local or on origin, changes a file against origin/main.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ship_guard.sh"
BR = "preconquer-gogoymh"
MARKER = f"preconquer-pending-sync-{BR}"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}
FAKE_CUA = """#!/bin/sh
echo "CLASH_HAND_OFF=$CLASH_HAND_OFF $*" >> "$CUA_LOG"
"""

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")


def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, name: str, *, empty: bool = False) -> None:
    if empty:
        _git(repo, "commit", "-q", "--allow-empty", "-m", name)
        return
    (repo / name).write_text(name)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", name)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    _commit(clone, "a")
    _git(clone, "push", "-q", "origin", "main")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    cua = bindir / "Preconquer-cua"
    cua.write_text(FAKE_CUA)
    cua.chmod(cua.stat().st_mode | stat.S_IEXEC)
    return clone


def _run(repo: Path) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    log = repo.parent / "cua.log"
    env = {
        **os.environ,
        **GIT_ENV,
        "PATH": f"{repo.parent / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "CUA_LOG": str(log),
    }
    # The workflow runs the step's command text with sh -c, as here.
    proc = subprocess.run(
        ["sh", "-c", SCRIPT.read_text()], cwd=repo, env=env, capture_output=True, text=True, timeout=60
    )
    calls = log.read_text().splitlines() if log.exists() else []
    return proc, calls


def test_healed_commits_without_file_change_open_no_ship_pr(repo: Path) -> None:
    """The 2026-12-17 loop: new commits on preconquer-gogoymh that change no file against main."""
    _git(repo, "checkout", "-qb", BR)
    _commit(repo, "healed 1", empty=True)
    _commit(repo, "healed 2", empty=True)
    _git(repo, "push", "-q", "origin", BR)
    marker = repo / ".git" / MARKER
    marker.write_text("sync pull request https://example.invalid/pull/189 into main waits on required checks")
    proc, calls = _run(repo)
    assert proc.returncode == 0, proc.stderr
    assert calls == []
    assert f"[ship-guard] {BR} changes no file against origin/main" in proc.stdout
    assert not marker.exists()
    assert "cleared the pending-sync marker" in proc.stdout


def test_branch_equal_to_main_without_marker_is_quiet(repo: Path) -> None:
    _git(repo, "push", "-q", "origin", f"main:{BR}")
    _git(repo, "branch", BR, "origin/main")
    proc, calls = _run(repo)
    assert proc.returncode == 0, proc.stderr
    assert calls == []
    assert "cleared" not in proc.stdout


def test_local_file_change_ships(repo: Path) -> None:
    """A mission merged into local preconquer-gogoymh, not pushed yet: preconquer-to-main runs."""
    _git(repo, "push", "-q", "origin", f"main:{BR}")
    _git(repo, "checkout", "-qb", BR)
    _commit(repo, "feature")
    _git(repo, "checkout", "-q", "main")
    proc, calls = _run(repo)
    assert proc.returncode == 0, proc.stderr
    assert calls == ["CLASH_HAND_OFF=1 preconquer-to-main"]
    assert "[ship-guard]" not in proc.stdout


def test_origin_file_change_ships(repo: Path) -> None:
    """Only origin/preconquer-gogoymh carries the change; the local branch is missing."""
    _git(repo, "checkout", "-qb", BR)
    _commit(repo, "feature")
    _git(repo, "push", "-q", "origin", BR)
    _git(repo, "checkout", "-q", "main")
    _git(repo, "branch", "-qD", BR)
    proc, calls = _run(repo)
    assert proc.returncode == 0, proc.stderr
    assert calls == ["CLASH_HAND_OFF=1 preconquer-to-main"]


def test_pending_marker_kept_while_there_is_something_to_ship(repo: Path) -> None:
    """A real ship PR waiting on CI keeps its marker so the probe completes it on the next run."""
    _git(repo, "checkout", "-qb", BR)
    _commit(repo, "feature")
    _git(repo, "push", "-q", "origin", BR)
    marker = repo / ".git" / MARKER
    marker.write_text("pending")
    proc, calls = _run(repo)
    assert proc.returncode == 0, proc.stderr
    assert len(calls) == 1
    assert marker.exists()


def test_fetch_failure_fails_the_step(repo: Path) -> None:
    _git(repo, "remote", "set-url", "origin", str(repo.parent / "missing.git"))
    proc, calls = _run(repo)
    assert proc.returncode != 0
    assert calls == []
