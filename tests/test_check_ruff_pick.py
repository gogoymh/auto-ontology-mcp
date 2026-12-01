"""scripts/check.sh picks a ruff that needs no dependency sync.

A merge worktree has no .venv; 'uv run ruff' there syncs every dependency on the
first merge. check.sh must reach for the shared checkout's .venv/bin/ruff, then
'uvx ruff@<uv.lock version>', and only then 'uv run'.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
REAL_RUFF = Path(sys.executable).parent / "ruff"
FIRST_MERGE_BUDGET_S = 3.0
BAD = 'print(f"no placeholders")\n'


def _locked_ruff() -> str:
    m = re.search(
        r'^name = "ruff"\nversion = "([^"]+)"', (REPO / "uv.lock").read_text(), re.M
    )
    assert m, "ruff not pinned in uv.lock"
    return m.group(1)


def _git(cwd: Path, *args: str, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, env=env
    )


def _fake(bindir: Path, name: str, log: Path, code: int) -> None:
    path = bindir / name
    path.write_text(
        f'#!/bin/sh\necho "{name} $*" >> "{log}"\nexit {code}\n', encoding="utf-8"
    )
    path.chmod(0o755)


def _copy_repo_files(dst: Path) -> None:
    (dst / "scripts").mkdir(parents=True)
    shutil.copy2(REPO / "scripts" / "check.sh", dst / "scripts" / "check.sh")
    shutil.copytree(REPO / ".githooks", dst / ".githooks")
    for name in ("pyproject.toml", "uv.lock"):
        shutil.copy2(REPO / name, dst / name)
    (dst / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    (dst / "ok.py").write_text("x = 1\n", encoding="utf-8")


@pytest.fixture
def repo(tmp_path):
    """Main checkout plus a merge worktree without .venv; uv/uvx are logging fakes."""
    bindir, log = tmp_path / "bin", tmp_path / "calls.log"
    bindir.mkdir()
    _fake(bindir, "uv", log, 1)
    _fake(bindir, "uvx", log, 0)
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("RUFF", "GIT_DIR", "VIRTUAL_ENV")
    }
    env.update(
        PATH=f"{bindir}:/usr/bin:/bin",
        RUFF_NO_CACHE="true",
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@t",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@t",
    )
    if shutil.which("git", path=env["PATH"]) is None:
        env["PATH"] += ":" + os.path.dirname(shutil.which("git"))
    main = tmp_path / "main"
    _copy_repo_files(main)
    assert _git(main, "init", "-q", "-b", "main", env=env).returncode == 0
    _git(main, "add", "-A", env=env)
    assert (
        _git(main, "commit", "-q", "--no-verify", "-m", "init", env=env).returncode == 0
    )
    merge = tmp_path / "merge"
    assert (
        _git(
            main, "worktree", "add", "-q", "-b", "target", str(merge), env=env
        ).returncode
        == 0
    )
    assert not (merge / ".venv").exists()
    return {"main": main, "merge": merge, "env": env, "log": log}


def _shared_venv(main: Path) -> Path:
    venv_bin = main / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "ruff").symlink_to(REAL_RUFF)
    return venv_bin / "ruff"


def _check(cwd: Path, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "scripts/check.sh"], cwd=cwd, capture_output=True, text=True, env=env
    )


def _calls(log: Path) -> str:
    return log.read_text() if log.exists() else ""


def test_merge_worktree_uses_shared_checkout_ruff(repo):
    ruff = _shared_venv(repo["main"])
    res = _check(repo["merge"], repo["env"])
    assert res.returncode == 0, res.stderr
    assert f"check.sh: {ruff} check" in res.stderr
    assert _calls(repo["log"]) == "", "uv/uvx must not run when a shared ruff exists"


def test_shared_checkout_ruff_still_catches_f541(repo):
    _shared_venv(repo["main"])
    (repo["merge"] / "bad.py").write_text(BAD, encoding="utf-8")
    res = _check(repo["merge"], repo["env"])
    assert res.returncode != 0
    assert "F541" in res.stdout + res.stderr


def test_no_venv_anywhere_runs_uvx_pinned(repo):
    version = _locked_ruff()
    res = _check(repo["merge"], repo["env"])
    assert res.returncode == 0, res.stderr
    assert f"check.sh: uvx ruff@{version} check" in res.stderr
    assert _calls(repo["log"]) == f"uvx ruff@{version} check\n"


def test_own_venv_wins_over_shared(repo):
    _shared_venv(repo["main"])
    own = repo["merge"] / ".venv" / "bin"
    own.mkdir(parents=True)
    (own / "ruff").symlink_to(REAL_RUFF)
    res = _check(repo["merge"], repo["env"])
    assert res.returncode == 0, res.stderr
    assert "check.sh: .venv/bin/ruff check" in res.stderr


def test_first_merge_timing_in_merge_worktree(repo):
    """Time the first merge in a fresh merge worktree with the lint hook on."""
    main, merge, env = repo["main"], repo["merge"], repo["env"]
    _shared_venv(main)
    _git(main, "config", "core.hooksPath", ".githooks", env=env)
    _git(main, "checkout", "-q", "-b", "mission", env=env)
    (main / "good.py").write_text("y = 2\n", encoding="utf-8")
    _git(main, "add", "good.py", env=env)
    assert _git(main, "commit", "-q", "-m", "add good", env=env).returncode == 0

    start = time.perf_counter()
    res = _git(merge, "merge", "--no-ff", "-m", "Merge mission", "mission", env=env)
    elapsed = time.perf_counter() - start
    print(f"\nfirst merge in merge worktree (lint hook on): {elapsed:.3f}s")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "check.sh:" in res.stderr, "pre-merge-commit hook did not lint"
    assert _calls(repo["log"]) == "", "merge fell back to uv/uvx"
    assert elapsed < FIRST_MERGE_BUDGET_S


def test_real_uvx_lints_folder_without_venv(tmp_path):
    uvx = shutil.which("uvx")
    assert uvx, "uvx not installed"
    _copy_repo_files(tmp_path)
    env = {k: v for k, v in os.environ.items() if k not in ("RUFF", "VIRTUAL_ENV")}
    env.update(PATH=f"{os.path.dirname(uvx)}:/usr/bin:/bin", RUFF_NO_CACHE="true")
    res = _check(tmp_path, env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert f"check.sh: uvx ruff@{_locked_ruff()} check" in res.stderr
    (tmp_path / "bad.py").write_text(BAD, encoding="utf-8")
    bad = _check(tmp_path, env)
    assert bad.returncode != 0 and "F541" in bad.stdout


def _shared_fake_ruff(main: Path, version: str, log: Path) -> Path:
    """Shared .venv ruff that reports `version` and logs its lint calls."""
    venv_bin = main / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    path = venv_bin / "ruff"
    path.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = "--version" ]; then echo "ruff {version}"; exit 0; fi\n'
        f'echo "shared-ruff $*" >> "{log}"\n',
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def test_shared_version_mismatch_uses_uvx(repo):
    version = _locked_ruff()
    _shared_fake_ruff(repo["main"], "0.0.1", repo["log"])
    res = _check(repo["merge"], repo["env"])
    assert res.returncode == 0, res.stderr
    assert f"shared ruff 0.0.1 != uv.lock {version}, using uvx" in res.stderr
    assert f"check.sh: uvx ruff@{version} check" in res.stderr
    assert _calls(repo["log"]) == f"uvx ruff@{version} check\n"


def test_shared_version_match_uses_shared(repo):
    ruff = _shared_fake_ruff(repo["main"], _locked_ruff(), repo["log"])
    res = _check(repo["merge"], repo["env"])
    assert res.returncode == 0, res.stderr
    assert f"check.sh: {ruff} check" in res.stderr
    assert _calls(repo["log"]) == "shared-ruff check\n"


def test_shared_version_mismatch_without_uvx_keeps_shared(repo):
    (repo["log"].parent / "bin" / "uvx").unlink()
    version = _locked_ruff()
    ruff = _shared_fake_ruff(repo["main"], "0.0.1", repo["log"])
    res = _check(repo["merge"], repo["env"])
    assert res.returncode == 0, res.stderr
    assert f"shared ruff 0.0.1 != uv.lock {version} and no uvx" in res.stderr
    assert f"check.sh: {ruff} check" in res.stderr
    assert _calls(repo["log"]) == "shared-ruff check\n"


def _own_fake_ruff(merge: Path, version: str, log: Path) -> Path:
    """The worktree's own .venv ruff that reports `version` and logs lint calls."""
    venv_bin = merge / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    path = venv_bin / "ruff"
    path.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = "--version" ]; then echo "ruff {version}"; exit 0; fi\n'
        f'echo "own-ruff $*" >> "{log}"\n',
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def test_own_version_mismatch_uses_uvx(repo):
    version = _locked_ruff()
    _own_fake_ruff(repo["merge"], "0.0.1", repo["log"])
    res = _check(repo["merge"], repo["env"])
    assert res.returncode == 0, res.stderr
    assert f"own ruff 0.0.1 != uv.lock {version}, using uvx" in res.stderr
    assert f"check.sh: uvx ruff@{version} check" in res.stderr
    assert _calls(repo["log"]) == f"uvx ruff@{version} check\n"


def test_own_version_mismatch_falls_to_matching_shared(repo):
    version = _locked_ruff()
    _own_fake_ruff(repo["merge"], "0.0.1", repo["log"])
    shared = _shared_fake_ruff(repo["main"], version, repo["log"])
    res = _check(repo["merge"], repo["env"])
    assert res.returncode == 0, res.stderr
    assert f"own ruff 0.0.1 != uv.lock {version}" in res.stderr
    assert f"check.sh: {shared} check" in res.stderr
    assert _calls(repo["log"]) == "shared-ruff check\n"


def test_own_version_mismatch_without_uvx_keeps_own(repo):
    (repo["log"].parent / "bin" / "uvx").unlink()
    version = _locked_ruff()
    _own_fake_ruff(repo["merge"], "0.0.1", repo["log"])
    res = _check(repo["merge"], repo["env"])
    assert res.returncode == 0, res.stderr
    assert f"own ruff 0.0.1 != uv.lock {version} and no uvx" in res.stderr
    assert "check.sh: .venv/bin/ruff check" in res.stderr
    assert _calls(repo["log"]) == "own-ruff check\n"


def test_own_version_match_uses_own(repo):
    _own_fake_ruff(repo["merge"], _locked_ruff(), repo["log"])
    _shared_fake_ruff(repo["main"], _locked_ruff(), repo["log"])
    res = _check(repo["merge"], repo["env"])
    assert res.returncode == 0, res.stderr
    assert "check.sh: .venv/bin/ruff check" in res.stderr
    assert "!=" not in res.stderr
    assert _calls(repo["log"]) == "own-ruff check\n"
