"""scripts/pr_sync.sh, step 3 of the workflow "preconquer-gogoymh to main" (AOM-240).

Each test builds a throwaway origin and clone and puts a fake `gh` on PATH that logs its calls and,
like GitHub, refuses `pr create` when the head branch is missing or has no commits ahead of main.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "pr_sync.sh"
BR = "preconquer-gogoymh"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}
FAKE_GH = """#!/bin/sh
echo "$*" >> "$GH_LOG"
case "$1 $2" in
  "pr list") exit 0 ;;
  "pr create")
    if ! git rev-parse -q --verify "refs/remotes/origin/$PR_SYNC_BRANCH" >/dev/null \\
       || [ "$(git rev-list --count origin/main..origin/$PR_SYNC_BRANCH)" -eq 0 ]; then
      echo "pull request create failed: GraphQL: No commits between main and $PR_SYNC_BRANCH" >&2
      exit 1
    fi
    echo "https://example.invalid/pull/1" ;;
  "pr view") echo BLOCKED ;;
esac
"""

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, name: str) -> None:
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
    gh = bindir / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    return clone


def _run(repo: Path) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    log = repo.parent / "gh.log"
    env = {
        **os.environ,
        **GIT_ENV,
        "PATH": f"{repo.parent / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "GH_LOG": str(log),
        "PR_SYNC_BRANCH": BR,
    }
    proc = subprocess.run(
        ["bash", str(SCRIPT)], cwd=repo, env=env, capture_output=True, text=True, timeout=60
    )
    calls = log.read_text().splitlines() if log.exists() else []
    return proc, calls


def test_missing_remote_branch_is_nothing_to_sync(repo: Path) -> None:
    """Run #165: origin/preconquer-gogoymh was deleted when its sync pull request merged."""
    _git(repo, "branch", BR)
    _commit(repo, "b")
    _git(repo, "push", "-q", "origin", "main")
    proc, calls = _run(repo)
    assert proc.returncode == 0, proc.stderr
    assert f"origin has no {BR} branch" in proc.stdout
    assert "ambiguous argument" not in proc.stderr
    assert not any(c.startswith("pr create") for c in calls)


def test_branch_behind_main_opens_no_empty_pull_request(repo: Path) -> None:
    """A file diff only because main moved on is not something to sync."""
    _git(repo, "push", "-q", "origin", f"main:{BR}")
    _commit(repo, "b")
    _git(repo, "push", "-q", "origin", "main")
    proc, calls = _run(repo)
    assert proc.returncode == 0, proc.stderr
    assert "no commits ahead of origin/main" in proc.stdout
    assert not any(c.startswith("pr create") for c in calls)


def test_branch_ahead_of_main_opens_pull_request(repo: Path) -> None:
    _git(repo, "checkout", "-qb", BR)
    _commit(repo, "c")
    _git(repo, "push", "-q", "origin", BR)
    _git(repo, "checkout", "-q", "main")
    proc, calls = _run(repo)
    assert proc.returncode == 0, proc.stderr
    assert "[pr-sync] opened PR: https://example.invalid/pull/1" in proc.stdout
    assert any(c.startswith(f"pr create --base main --head {BR}") for c in calls)
    assert "is BLOCKED" in proc.stdout
