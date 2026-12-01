"""Lint hooks also run where a tool gives each worktree its own hooks folder.

Mirrors Preconquer's layout: the main checkout and the merge worktree share a hooks
folder holding only a pre-commit that chains to .git/hooks (no pre-merge-commit), and
the mission worktree's folder holds only commit-msg.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BAD = 'print(f"no placeholders")\n'

MAIN_PRE_COMMIT = """#!/bin/sh
# tool-owned main-folder hook
if [ -x '{common}/hooks/pre-commit' ]; then exec '{common}/hooks/pre-commit' "$@"; fi
"""
COMMIT_MSG = "#!/bin/sh\n# tool-owned commit-msg\nexit 0\n"


def _git(cwd: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, env=env
    )


def _hook(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def layout(tmp_path):
    env = {
        **os.environ,
        "RUFF": str(Path(sys.executable).parent / "ruff"),
        "RUFF_NO_CACHE": "true",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    env.pop("GIT_DIR", None)
    main = tmp_path / "main"
    (main / "scripts").mkdir(parents=True)
    for name in ("check.sh", "install-hooks.sh"):
        shutil.copy2(REPO / "scripts" / name, main / "scripts" / name)
    shutil.copytree(REPO / ".githooks", main / ".githooks")
    shutil.copy2(REPO / "pyproject.toml", main / "pyproject.toml")
    (main / "ok.py").write_text("x = 1\n", encoding="utf-8")
    assert _git(main, "init", "-q", "-b", "main").returncode == 0
    _git(main, "add", "-A")
    assert _git(main, "commit", "-q", "-m", "init", env=env).returncode == 0
    _git(main, "config", "extensions.worktreeConfig", "true")

    common = main / ".git"
    main_hooks = common / "tool-main-hooks"
    _hook(main_hooks / "pre-commit", MAIN_PRE_COMMIT.format(common=common))
    _git(main, "config", "--worktree", "core.hooksPath", str(main_hooks))

    merge, mission = tmp_path / "merge", tmp_path / "mission"
    assert (
        _git(main, "worktree", "add", "-q", "-b", "target", str(merge)).returncode == 0
    )
    assert (
        _git(main, "worktree", "add", "-q", "-b", "mission", str(mission)).returncode
        == 0
    )
    _git(merge, "config", "--worktree", "core.hooksPath", str(main_hooks))
    mission_hooks = common / "worktrees" / "mission" / "tool-hooks"
    _hook(mission_hooks / "commit-msg", COMMIT_MSG)
    _git(mission, "config", "--worktree", "core.hooksPath", str(mission_hooks))

    before = {
        p: p.read_text()
        for p in (main_hooks / "pre-commit", mission_hooks / "commit-msg")
    }
    inst = subprocess.run(
        ["bash", "scripts/install-hooks.sh"],
        cwd=main,
        capture_output=True,
        text=True,
        env=env,
    )
    assert inst.returncode == 0, inst.stderr
    return {
        "env": env,
        "merge": merge,
        "mission": mission,
        "main_hooks": main_hooks,
        "mission_hooks": mission_hooks,
        "before": before,
    }


def _commit(
    wt: Path, name: str, body: str, env: dict, *extra: str
) -> subprocess.CompletedProcess:
    (wt / name).write_text(body, encoding="utf-8")
    _git(wt, "add", name)
    return _git(wt, "commit", "-q", *extra, "-m", f"add {name}", env=env)


def test_mission_commit_blocks_f541(layout):
    mission, env = layout["mission"], layout["env"]
    head = _git(mission, "rev-parse", "HEAD").stdout
    bad = _commit(mission, "bad.py", BAD, env)
    assert bad.returncode != 0
    assert "F541" in bad.stdout + bad.stderr
    assert _git(mission, "rev-parse", "HEAD").stdout == head


def test_mission_merge_blocks_f541(layout):
    mission, merge, env = layout["mission"], layout["merge"], layout["env"]
    assert _commit(mission, "bad.py", BAD, env, "--no-verify").returncode == 0
    head = _git(merge, "rev-parse", "HEAD").stdout
    res = _git(merge, "merge", "--no-ff", "-m", "Merge mission", "mission", env=env)
    assert res.returncode != 0
    assert "F541" in res.stdout + res.stderr
    assert _git(merge, "rev-parse", "HEAD").stdout == head


def test_clean_merge_passes(layout):
    mission, merge, env = layout["mission"], layout["merge"], layout["env"]
    ok = _commit(mission, "good.py", "y = 2\n", env)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    res = _git(merge, "merge", "--no-ff", "-m", "Merge mission", "mission", env=env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert _git(merge, "rev-list", "--count", "HEAD").stdout.strip() == "3"
    for path, text in layout["before"].items():
        assert path.read_text() == text, f"{path} was changed"


def test_pre_commit_repairs_missing_shims(layout):
    mission, env = layout["mission"], layout["env"]
    shim = layout["main_hooks"] / "pre-merge-commit"
    assert shim.exists()
    shim.unlink()
    ok = _commit(mission, "good.py", "y = 2\n", env)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert shim.exists() and os.access(shim, os.X_OK)
    assert "auto-ontology-mcp lint shim" in shim.read_text()
