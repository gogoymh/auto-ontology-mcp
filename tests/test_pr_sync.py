"""scripts/pr_sync.sh, step 3 of the workflow "preconquer-gogoymh to main" (AOM-240).

Each test builds a throwaway origin and clone and puts a fake `gh` on PATH that logs its calls and,
like GitHub, refuses `pr create` when the head branch is missing or has no commits ahead of main.
GH_OPEN_PR, GH_STATE and GH_CHECKS set the open pull request, its merge state and its check buckets.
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
MARKER = f"preconquer-pending-sync-{BR}"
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
  "pr list") [ -z "$GH_OPEN_PR" ] || echo "$GH_OPEN_PR" ;;
  "pr create")
    shift 2
    while [ "$#" -gt 0 ] && [ "$1" != --head ]; do shift; done
    head=${2:?missing PR head}
    if ! git rev-parse -q --verify "refs/remotes/origin/$head" >/dev/null \
       || [ "$(git rev-list --count "origin/main..origin/$head")" -eq 0 ]; then
      echo "pull request create failed: GraphQL: No commits between main and $head" >&2
      exit 1
    fi
    echo "https://example.invalid/pull/1" ;;
  "pr view") echo "${GH_STATE:-BLOCKED}" ;;
  "pr checks") echo "$GH_CHECKS" ;;
  "pr merge") git push -q origin "origin/$TEST_MERGE_BRANCH:main" && git push -q origin ":$TEST_MERGE_BRANCH" ;;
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
    _git(clone, "config", "preconquer.workBranch", BR)
    _commit(clone, "a")
    _git(clone, "push", "-q", "origin", "main")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    return clone


def _run(repo: Path, *, cwd: Path | None = None, **gh: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    log = repo.parent / "gh.log"
    env = {
        **os.environ,
        **GIT_ENV,
        "PRECONQUER_WORK_BRANCH": "",
        "PATH": f"{repo.parent / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "GH_LOG": str(log),
        "TEST_MERGE_BRANCH": BR,
        **gh,
    }
    proc = subprocess.run(
        ["bash", str(SCRIPT)], cwd=cwd or repo, env=env, capture_output=True, text=True, timeout=60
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


@pytest.fixture
def waiting(repo: Path) -> Path:
    """A clone whose origin/preconquer-gogoymh carries one change that main lacks."""
    _git(repo, "checkout", "-qb", BR)
    _commit(repo, "c")
    _git(repo, "push", "-q", "origin", BR)
    return repo


def test_waiting_pull_request_is_reused_and_marked_pending(waiting: Path) -> None:
    """AOM-255: runs while CI is busy reuse the one pull request; the marker brings the next run."""
    marker = waiting / ".git" / MARKER
    for _ in range(3):
        proc, calls = _run(waiting, GH_OPEN_PR="7", GH_CHECKS="pass pending")
        assert proc.returncode == 0, proc.stderr
        assert "PR #7 already open" in proc.stdout
        assert "sync pull request #7 into main waits on required checks" in marker.read_text()
    assert not any(c.startswith(("pr create", "pr merge")) for c in calls)


@pytest.mark.parametrize("gh", [{"GH_CHECKS": "fail pass"}, {"GH_CHECKS": "cancel"}, {"GH_STATE": "DIRTY"}])
def test_failed_checks_clear_the_marker(waiting: Path, gh: dict[str, str]) -> None:
    marker = waiting / ".git" / MARKER
    marker.write_text("pending")
    proc, calls = _run(waiting, GH_OPEN_PR="7", **gh)
    assert proc.returncode == 0, proc.stderr
    assert "left open, not retried" in proc.stdout
    assert not marker.exists()
    assert not any(c.startswith("pr merge") for c in calls)


def test_pull_request_without_running_checks_is_retried_once(waiting: Path) -> None:
    """CI needs a moment to register; a pull request no check ever reports on must not loop."""
    marker = waiting / ".git" / MARKER
    _run(waiting, GH_OPEN_PR="7", GH_CHECKS="")
    assert marker.exists()
    proc, _ = _run(waiting, GH_OPEN_PR="7", GH_CHECKS="")
    assert proc.returncode == 0, proc.stderr
    assert not marker.exists()


def test_clean_pull_request_merges_and_clears_the_marker(waiting: Path) -> None:
    marker = waiting / ".git" / MARKER
    marker.write_text("pending")
    proc, calls = _run(waiting, GH_OPEN_PR="7", GH_STATE="CLEAN")
    assert proc.returncode == 0, proc.stderr
    assert "pr merge 7 --merge" in calls
    assert not marker.exists()
    assert (waiting / "c").read_text() == "c"
    assert "c" in _git(waiting, "ls-tree", "--name-only", "origin/main").split()


def test_branch_main_has_passed_is_fast_forwarded(repo: Path) -> None:
    """A pull request merged straight into main reaches local and origin preconquer-gogoymh."""
    _git(repo, "push", "-q", "origin", f"main:{BR}")
    _commit(repo, "b")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", "-B", BR, f"origin/{BR}")
    proc, calls = _run(repo)
    assert proc.returncode == 0, proc.stderr
    main = _git(repo, "rev-parse", "origin/main")
    assert _git(repo, "rev-parse", BR) == main
    assert _git(repo, "ls-remote", "origin", f"refs/heads/{BR}").split()[0] == main
    assert not any(c.startswith("pr create") for c in calls)


@pytest.fixture
def squashed(repo: Path) -> tuple[Path, str]:
    renamed = f"{BR}-ywdvic"
    _git(repo, "checkout", "-qb", BR)
    _commit(repo, "feature")
    _commit(repo, "extra")
    _git(repo, "push", "-qu", "origin", BR)
    _git(repo, "branch", "-m", renamed)
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "--squash", renamed)
    _git(repo, "commit", "-qm", "squashed feature")
    _git(repo, "push", "-q", "origin", "main")
    return repo, renamed


@pytest.mark.parametrize("checked_out", [False, True])
def test_renamed_local_realigns_after_squash(squashed: tuple[Path, str], checked_out: bool) -> None:
    repo, renamed = squashed
    if checked_out:
        _git(repo, "worktree", "add", "-q", str(repo.parent / "integration branch"), renamed)
    subdir = repo / "nested"
    subdir.mkdir()

    for _ in range(2):
        proc, calls = _run(repo, cwd=subdir)
        assert proc.returncode == 0, proc.stderr
        assert _git(repo, "rev-list", "--count", f"origin/main..{renamed}") == "0"
        assert _git(repo, "rev-list", "--count", f"origin/main..origin/{BR}") == "0"
        assert not any(c.startswith("pr create") for c in calls)



def test_squash_realign_preserves_dirty_worktree(squashed: tuple[Path, str]) -> None:
    repo, renamed = squashed
    worktree = repo.parent / "integration branch"
    _git(repo, "worktree", "add", "-q", str(worktree), renamed)
    (worktree / "feature").write_text("staged edit")
    _git(worktree, "add", "feature")
    (worktree / "extra").write_text("unstaged edit")
    (worktree / "draft").write_text("untracked edit")
    status = _git(worktree, "status", "--porcelain")
    before = _git(repo, "rev-parse", renamed, f"origin/{BR}")

    proc, calls = _run(repo)

    assert proc.returncode == 0, proc.stderr
    assert "worktree is dirty" in proc.stdout
    assert _git(repo, "rev-parse", renamed, f"origin/{BR}") == before
    assert _git(worktree, "status", "--porcelain") == status
    assert [_git(worktree, "show", ":feature"), (worktree / "extra").read_text(),
            (worktree / "draft").read_text()] == ["staged edit", "unstaged edit", "untracked edit"]
    assert not calls


def test_squash_realign_rejects_new_remote_tip(squashed: tuple[Path, str]) -> None:
    repo, renamed = squashed
    before = _git(repo, "rev-parse", renamed)
    _git(repo, "checkout", "-qb", "concurrent", renamed)
    _commit(repo, "new remote work")
    new_tip = _git(repo, "rev-parse", "HEAD")
    real_git = shutil.which("git")
    assert real_git is not None
    wrapper = repo.parent / "bin" / "git"
    # Simulate a concurrent push and fetch between the sync's fetch and the actual push.
    wrapper.write_text("""#!/bin/sh
if [ "$1" = push ]; then
    "$REAL_GIT" push -q origin "$NEW_TIP:refs/heads/$TEST_MERGE_BRANCH" || exit 1
    "$REAL_GIT" fetch -q origin || exit 1
fi
exec "$REAL_GIT" "$@"
""")
    wrapper.chmod(0o755)

    proc, calls = _run(repo, REAL_GIT=real_git, NEW_TIP=new_tip)

    assert proc.returncode != 0
    assert "stale info" in proc.stderr
    assert _git(repo, "rev-parse", renamed) == before
    assert _git(repo, "ls-remote", "origin", f"refs/heads/{BR}").split()[0] == new_tip
    assert not calls


def test_sync_refuses_ambiguous_integration_branch(squashed: tuple[Path, str]) -> None:
    repo, renamed = squashed
    _git(repo, "branch", "--track", "another-integration", f"origin/{BR}")
    before = _git(repo, "rev-parse", renamed, "another-integration", f"origin/{BR}")

    proc, calls = _run(repo)

    assert proc.returncode != 0
    assert "multiple local branches" in proc.stderr
    assert _git(repo, "rev-parse", renamed, "another-integration", f"origin/{BR}") == before
    assert not calls


@pytest.mark.parametrize("override", [False, True])
def test_configured_branch_without_upstream(repo: Path, override: bool) -> None:
    current = f"{BR}-ywdvic"
    _git(repo, "checkout", "--no-track", "-qb", current)
    _commit(repo, "feature")
    _git(repo, "push", "-q", "origin", f"main:{BR}", current)
    _git(repo, "config", "preconquer.workBranch", BR if override else current)
    assert _git(repo, "for-each-ref", "--format=%(upstream)", f"refs/heads/{current}") == ""

    proc, calls = _run(repo, PRECONQUER_WORK_BRANCH=current if override else "")

    assert proc.returncode == 0, proc.stderr
    creates = [c for c in calls if c.startswith("pr create")]
    assert len(creates) == 1
    assert creates[0].startswith(f"pr create --base main --head {current} ")


@pytest.mark.parametrize("checked_out", [False, True])
def test_configured_branch_realigns_after_squash(repo: Path, checked_out: bool) -> None:
    current = f"{BR}-ywdvic"
    _git(repo, "config", "preconquer.workBranch", current)
    _git(repo, "branch", "--no-track", BR, "main")
    old = _git(repo, "rev-parse", BR)
    _git(repo, "checkout", "--no-track", "-qb", current)
    _commit(repo, "feature")
    _commit(repo, "extra")
    _git(repo, "push", "-q", "origin", BR, current)
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "--squash", current)
    _git(repo, "commit", "-qm", "squashed feature")
    _git(repo, "push", "-q", "origin", "main")
    assert _git(repo, "rev-list", "--count", f"origin/main..{current}") == "2"
    if checked_out:
        _git(repo, "worktree", "add", "-q", str(repo.parent / "integration branch"), current)

    for _ in range(2):
        proc, calls = _run(repo)

        assert proc.returncode == 0, proc.stderr
        main = _git(repo, "rev-parse", "origin/main")
        assert _git(repo, "rev-parse", current, f"origin/{current}").splitlines() == [main, main]
        assert _git(repo, "rev-parse", BR, f"origin/{BR}").splitlines() == [old, old]
        assert not any(c.startswith("pr create") for c in calls)
