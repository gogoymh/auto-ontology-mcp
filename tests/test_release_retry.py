import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
STEPS = WORKFLOW["jobs"]["release"]["steps"]


@pytest.fixture
def release(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("commit", "--allow-empty", "-qm", "release")
    sha = git("rev-parse", "HEAD")
    git("tag", "-a", "v1.0", "-m", "release")
    git("remote", "add", "origin", str(tmp_path))
    git("commit", "--allow-empty", "-qm", "main")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    for key, value in dict(RELEASE_TAG="v1.0", EXPECTED=sha, GITHUB_REF="refs/heads/main",
                           GITHUB_EVENT_NAME="workflow_dispatch").items():
        monkeypatch.setenv(key, value)
    for name, body in {
        "gh": '''case "$1 $2" in
"release view") if [ "$#" -gt 3 ]; then echo 'github-actions[bot]'; else test -f published; fi ;;
"release create") echo "$3" >> published ;;
api*) cat run.json ;;
*) exit 1 ;;
esac''',
        "uv": '''case "$2" in python) echo 1.0 ;; pytest) git rev-parse HEAD > tested; test -z "$FAIL" ;; esac''',
        "sudo": "exit 0",
    }.items():
        path = tmp_path / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
    (tmp_path / "scripts").mkdir()
    lint = tmp_path / "scripts/check.sh"
    lint.write_text("#!/bin/sh\nexit 0\n")
    lint.chmod(0o755)
    return sha


def run_release():
    for step in STEPS:
        if "run" in step:
            result = subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]])
            if result.returncode:
                return result.returncode
    return 0


def test_release_retry_uses_tag_commit(release, monkeypatch):
    monkeypatch.setenv("EXPECTED", "a" * 40)
    assert run_release() != 0
    assert not Path("tested").exists()
    monkeypatch.setenv("EXPECTED", release)
    monkeypatch.setenv("FAIL", "1")
    assert run_release() != 0
    assert Path("tested").read_text().strip() == release
    assert not Path("published").exists()


def test_retry_is_idempotent(release):
    assert run_release() == run_release() == 0
    assert Path("published").read_text().splitlines() == ["v1.0"]


def test_auto_rejects_unrelated_run(release, monkeypatch):
    monkeypatch.setenv("AOM_RELEASE_RUN_ID", "27")
    record = dict(id=27, path=".github/workflows/release.yml", status="completed", conclusion="success",
                  event="workflow_dispatch", head_branch="main", display_title=f"Release v1.0 {release}")
    for changes in ({}, {"display_title": f"Release v2.0 {release}"}, {"display_title": "Release v1.0 deadbeef"},
                    {"path": ".github/workflows/ci.yml"}, {"id": 28}, {"conclusion": "failure"}):
        Path("run.json").write_text(json.dumps(record | changes))
        result = subprocess.run([ROOT / "scripts/check_releases.sh", "auto", "v1.0"])
        assert (result.returncode == 0) == (not changes)
