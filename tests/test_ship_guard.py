"""scripts/ship_guard.sh, step 1 of the workflow "preconquer-gogoymh to main" (AOM-244, AOM-255).

Each test builds a throwaway origin and clone and puts a fake `Preconquer-cua` on PATH that does what
preconquer-to-main did on 2026-12-17: rewrite the commits of preconquer-gogoymh and push a new ship/
branch. The guard must never start it, and only push local preconquer-gogoymh for the one sync PR.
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
echo "$*" >> "$CUA_LOG"
new=$(git commit-tree -p origin/main -m "healed $(wc -l < "$CUA_LOG")" "$(git rev-parse "origin/$BR^{tree}")")
git push -q -f origin "$new:refs/heads/$BR" "$new:refs/heads/ship/$BR/$(git rev-parse --short "$new")"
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
    _git(clone, "config", "preconquer.workBranch", BR)
    _commit(clone, "a")
    _git(clone, "push", "-q", "origin", "main")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    cua = bindir / "Preconquer-cua"
    cua.write_text(FAKE_CUA)
    cua.chmod(cua.stat().st_mode | stat.S_IEXEC)
    return clone


def _run(
    repo: Path, shell: tuple[str, str] = ("sh", "-c"), *, work_branch: str = "",
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    log = repo.parent / "cua.log"
    env = {
        **os.environ,
        **GIT_ENV,
        "PRECONQUER_WORK_BRANCH": work_branch,
        "PATH": f"{repo.parent / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "CUA_LOG": str(log),
        "BR": BR,
    }
    proc = subprocess.run(
        [*shell, SCRIPT.read_text()], cwd=repo, env=env, capture_output=True, text=True, timeout=60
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


def _heads(repo: Path) -> dict[str, str]:
    rows = (line.split() for line in _git(repo, "ls-remote", "--heads", "origin").splitlines())
    return {ref.removeprefix("refs/heads/"): sha for sha, ref in rows}


def test_converged_branches_ignore_conflicting_stale_ship_branch(repo: Path) -> None:
    """Run #351 attempted to replay a stale ship branch after both refs converged."""
    stale = f"ship/{BR}/stale"
    _git(repo, "checkout", "-qb", stale)
    memory = repo / "MEMORY.md"
    memory.write_text("1. Keep the first rule.\n2. Original ship guard.\n")
    _git(repo, "add", memory.name)
    _git(repo, "commit", "-qm", "original ship guard")
    _git(repo, "push", "-q", "origin", stale)

    _git(repo, "checkout", "-q", "main")
    memory.write_text("1. Keep the first rule.\n2. Use one sync pull request.\n")
    _git(repo, "add", memory.name)
    _git(repo, "commit", "-qm", "keep one sync pull request")
    _git(repo, "branch", BR, "main")
    _git(repo, "push", "-q", "origin", "main", BR)
    before = _heads(repo)
    marker = repo / ".git" / MARKER
    marker.write_text("pending")

    proc, calls = _run(repo)

    assert proc.returncode == 0, proc.stderr
    assert calls == []
    assert before["main"] == before[BR] != before[stale]
    assert _heads(repo) == before
    assert not marker.exists()


def test_local_change_is_pushed_for_the_one_sync_pr(repo: Path) -> None:
    """A mission merged into local preconquer-gogoymh; origin's copy is behind, then deleted."""
    _git(repo, "push", "-q", "origin", f"main:{BR}")
    _git(repo, "checkout", "-qb", BR)
    _commit(repo, "feature")
    proc, calls = _run(repo)
    assert proc.returncode == 0, proc.stderr
    assert calls == []
    assert _heads(repo)[BR] == _git(repo, "rev-parse", BR)
    _git(repo, "push", "-q", "origin", f":{BR}")
    proc, calls = _run(repo)
    assert proc.returncode == 0, proc.stderr
    assert calls == []
    assert _heads(repo)[BR] == _git(repo, "rev-parse", BR)


def _check_shell_push(repo: Path, shell: tuple[str, str]) -> None:
    _git(repo, "checkout", "-qb", BR)
    _commit(repo, "feature")
    expected = {**_heads(repo), BR: _git(repo, "rev-parse", BR)}

    proc, calls = _run(repo, shell)

    assert proc.returncode == 0, proc.stderr
    assert calls == []
    assert _heads(repo) == expected


@pytest.mark.parametrize("shell", [("sh", "-c"), ("zsh", "-fc")])
def test_shell_push_fast_forward(repo: Path, shell: tuple[str, str]) -> None:
    _git(repo, "push", "-q", "origin", f"main:{BR}")
    _check_shell_push(repo, shell)


@pytest.mark.parametrize("shell", [("sh", "-c"), ("zsh", "-fc")])
def test_shell_push_missing_branch(repo: Path, shell: tuple[str, str]) -> None:
    _check_shell_push(repo, shell)


def test_repeated_runs_on_a_waiting_change_make_no_ship_pr(repo: Path) -> None:
    """The #190-#207 loop: a change waits on CI while the probe and the ref watch run step 1 again."""
    _git(repo, "checkout", "-qb", BR)
    _commit(repo, "feature")
    _git(repo, "push", "-q", "origin", BR)
    marker = repo / ".git" / MARKER
    marker.write_text("pending")
    before = _heads(repo)
    for _ in range(3):
        proc, calls = _run(repo)
        assert proc.returncode == 0, proc.stderr
    assert calls == []
    assert _heads(repo) == before
    assert set(before) == {"main", BR}
    assert marker.exists()  # step 3 owns it while there is something to sync


def test_change_only_on_origin_is_left_to_the_sync_pr(repo: Path) -> None:
    """Only origin/preconquer-gogoymh carries the change; the local branch is missing or behind."""
    _git(repo, "checkout", "-qb", BR)
    _commit(repo, "feature")
    _git(repo, "push", "-q", "origin", BR)
    _git(repo, "checkout", "-q", "main")
    before = _heads(repo)
    for local in (["branch", "-f", BR, "main"], ["branch", "-qD", BR]):
        _git(repo, *local)
        proc, calls = _run(repo)
        assert proc.returncode == 0, proc.stderr
        assert calls == []
        assert _heads(repo) == before


def test_diverged_branch_fails_without_pushing(repo: Path) -> None:
    _git(repo, "checkout", "-qb", BR)
    _commit(repo, "theirs")
    _git(repo, "push", "-q", "origin", BR)
    _git(repo, "reset", "-q", "--hard", "main")
    _commit(repo, "ours")
    before = _heads(repo)
    proc, calls = _run(repo)
    assert proc.returncode == 1
    assert "diverged" in proc.stderr
    assert calls == []
    assert _heads(repo) == before


def test_fetch_failure_fails_the_step(repo: Path) -> None:
    _git(repo, "remote", "set-url", "origin", str(repo.parent / "missing.git"))
    proc, calls = _run(repo)
    assert proc.returncode != 0
    assert calls == []


def test_renamed_local_pushes_to_tracked_remote(repo: Path) -> None:
    renamed = f"{BR}-ywdvic"
    _git(repo, "checkout", "-qb", BR)
    _git(repo, "push", "-qu", "origin", BR)
    _git(repo, "branch", "-m", renamed)
    _commit(repo, "feature")
    expected = {**_heads(repo), BR: _git(repo, "rev-parse", renamed)}
    _git(repo, "checkout", "-qb", "unrelated", "main")
    _commit(repo, "unrelated")

    proc, calls = _run(repo)

    assert proc.returncode == 0, proc.stderr
    assert calls == []
    assert _heads(repo) == expected



def test_ship_guard_refuses_ambiguous_integration_branch(repo: Path) -> None:
    _git(repo, "push", "-q", "origin", f"main:{BR}")
    _git(repo, "checkout", "-qb", f"{BR}-renamed", f"origin/{BR}")
    _commit(repo, "feature")
    _git(repo, "branch", "--track", "another-integration", f"origin/{BR}")
    before = _heads(repo)

    proc, calls = _run(repo)

    assert proc.returncode != 0
    assert "multiple local branches" in proc.stderr
    assert _heads(repo) == before
    assert not calls


@pytest.mark.parametrize("override", [False, True])
def test_configured_branch_without_upstream(repo: Path, override: bool) -> None:
    current = f"{BR}-ywdvic"
    _git(repo, "push", "-q", "origin", f"main:{BR}", f"main:{current}")
    _git(repo, "checkout", "--no-track", "-qb", current, f"origin/{current}")
    _commit(repo, "feature")
    _git(repo, "config", "preconquer.workBranch", BR if override else current)
    _git(repo, "config", f"branch.{current}.remote", "origin")
    assert _git(repo, "for-each-ref", "--format=%(upstream)", f"refs/heads/{current}") == ""
    expected = {**_heads(repo), current: _git(repo, "rev-parse", current)}

    proc, calls = _run(repo, work_branch=current if override else "")

    assert proc.returncode == 0, proc.stderr
    assert calls == []
    assert _heads(repo) == expected


@pytest.mark.parametrize("unsafe", ["main", "HEAD", "-bad", "feature..bad"])
def test_ship_guard_rejects_unsafe_work_branch(repo: Path, unsafe: str) -> None:
    before = _heads(repo)
    proc, calls = _run(repo, work_branch=unsafe)
    assert proc.returncode != 0
    assert _heads(repo) == before
    assert not calls
