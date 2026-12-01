"""CI lints every pull request with ruff, and the repo's ruff config catches F541."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
CI_PATH = REPO / ".github" / "workflows" / "ci.yml"


def _ci() -> dict:
    return yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))


def test_ci_lint_job_runs_ruff_on_pull_requests():
    ci = _ci()
    triggers = ci.get("on", ci.get(True))  # YAML 1.1 reads the bare key `on` as True
    assert "pull_request" in triggers
    job = ci["jobs"]["lint"]
    assert "needs" not in job, "lint must report on its own, not wait for the test job"
    runs = [" ".join(str(s.get("run", "")).split()) for s in job["steps"]]
    assert any(r.startswith("uv run ruff check") for r in runs), runs


def test_repo_ruff_config_flags_f541(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text('print(f"no placeholders")\n', encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--config", str(REPO / "pyproject.toml"), "--no-cache", str(bad)],
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "F541" in proc.stdout, proc.stdout


RELEASE_PATH = REPO / ".github" / "workflows" / "release.yml"


def test_release_lints_whole_repo_like_ci():
    release = yaml.safe_load(RELEASE_PATH.read_text(encoding="utf-8"))
    runs = [" ".join(str(s.get("run", "")).split()) for job in release["jobs"].values() for s in job["steps"]]
    ruff = [r for r in runs if r.startswith("uv run ruff check")]
    assert ruff == ["uv run ruff check"], runs  # no path arguments: same scope as ci.yml


def _git(cwd, *args, **kw):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, **kw)


def test_pre_commit_hook_blocks_f541(tmp_path):
    import os
    import shutil

    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(REPO / "scripts" / "check.sh", repo / "scripts" / "check.sh")
    shutil.copytree(REPO / ".githooks", repo / ".githooks")
    shutil.copy2(REPO / "pyproject.toml", repo / "pyproject.toml")
    env = {
        **os.environ,
        "RUFF": str(Path(sys.executable).parent / "ruff"),
        "RUFF_NO_CACHE": "true",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    assert _git(repo, "init", "-q").returncode == 0
    assert _git(repo, "config", "core.hooksPath", ".githooks").returncode == 0
    (repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    ok = _git(repo, "commit", "-q", "-m", "ok", env=env)
    assert ok.returncode == 0, ok.stdout + ok.stderr

    (repo / "bad.py").write_text('print(f"no placeholders")\n', encoding="utf-8")
    _git(repo, "add", "bad.py")
    bad = _git(repo, "commit", "-q", "-m", "bad", env=env)
    assert bad.returncode != 0
    assert "F541" in bad.stdout + bad.stderr
    assert _git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "1"


def test_pre_merge_commit_hook_runs_the_same_check():
    hook = (REPO / ".githooks" / "pre-merge-commit").read_text(encoding="utf-8")
    assert "pre-commit" in hook
