"""CI lints every pull request with ruff, and the repo's ruff config catches F541."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
CI_PATH = REPO / ".github" / "workflows" / "ci.yml"


def _ci() -> dict:
    return yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))


def _lint_runs() -> list[str]:
    job = _ci()["jobs"]["lint"]
    return [" ".join(str(s["run"]).split()) for s in job["steps"] if "run" in s]


def test_ci_lint_job_runs_check_sh():
    ci = _ci()
    triggers = ci.get("on", ci.get(True))  # YAML 1.1 reads the bare key `on` as True
    assert "pull_request" in triggers
    assert "needs" not in ci["jobs"]["lint"], "lint must report on its own, not wait for the test job"
    # check.sh picks the ruff pinned in uv.lock; 'uv sync' would add a .venv whose ruff
    # follows pyproject's 'ruff>=0.14' instead, and 'uv run ruff' bypasses the pin check.
    assert _lint_runs()[0] == "scripts/check.sh --output-format=github"
    assert "uv sync" not in " ".join(_lint_runs())
    assert os.access(REPO / "scripts" / "check.sh", os.X_OK)
    mode = subprocess.run(
        ["git", "ls-files", "-s", "scripts/check.sh"], cwd=REPO, capture_output=True, text=True
    ).stdout.split()[0]
    assert mode == "100755", "CI runs check.sh directly, so git must keep it executable"


def test_ci_lint_step_runs_locked_ruff_via_uvx(tmp_path):
    """A fresh CI checkout has no .venv: the lint step must run uvx ruff@<uv.lock version>."""
    locked = re.search(r'^name = "ruff"\nversion = "([^"]+)"', (REPO / "uv.lock").read_text(), re.M)
    assert locked
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(REPO / "scripts" / "check.sh", repo / "scripts" / "check.sh")
    shutil.copy2(REPO / "uv.lock", repo / "uv.lock")
    bindir, log = tmp_path / "bin", tmp_path / "calls.log"
    bindir.mkdir()
    for name in ("uv", "uvx"):
        fake = bindir / name
        fake.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\n', encoding="utf-8")
        fake.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in ("RUFF", "VIRTUAL_ENV", "GIT_DIR")}
    env["PATH"] = f"{bindir}:/usr/bin:/bin"
    step = _lint_runs()[0]
    res = subprocess.run(["bash", "-c", step], cwd=repo, capture_output=True, text=True, env=env)
    assert res.returncode == 0, res.stderr
    assert log.read_text() == f"uvx ruff@{locked.group(1)} check --output-format=github\n"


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
    lint = [r for r in runs if "ruff" in r or "check.sh" in r]
    assert lint == ["scripts/check.sh"], runs  # same script and scope as ci.yml, ruff pinned by uv.lock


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


EVIDENCE = REPO / "scripts" / "ci_lint_evidence.sh"


def _evidence(tmp_path, log_line: str, notes: str, conclusion: str, expect: str) -> int:
    log, ann = tmp_path / "lint.log", tmp_path / "ann.txt"
    log.write_text(f"lint\tRun scripts/check.sh\t2026-12-01T00:00:00Z {log_line}\n", encoding="utf-8")
    ann.write_text(notes, encoding="utf-8")
    args = ["--log", str(log), "--annotations", str(ann), "--conclusion", conclusion, "--expect", expect]
    return subprocess.run(["bash", str(EVIDENCE), *args], capture_output=True, text=True).returncode


def test_evidence_script_judges_lint_job_logs(tmp_path):
    """ci_lint_evidence.sh reads a GitHub lint job: uvx ruff@<uv.lock> line, result, annotations."""
    locked = re.search(r'^name = "ruff"\nversion = "([^"]+)"', (REPO / "uv.lock").read_text(), re.M).group(1)
    line = f"check.sh: uvx ruff@{locked} check --output-format=github"
    f541 = "ruff (F541): ci_lint_probe.py:1:7: F541 f-string without any placeholders\n"  # as GitHub shows it
    assert os.access(EVIDENCE, os.X_OK)
    assert _evidence(tmp_path, line, "", "success", "pass") == 0
    assert _evidence(tmp_path, line, f541, "failure", "F541") == 0
    assert _evidence(tmp_path, "check.sh: uv run ruff check --output-format=github", "", "success", "pass") != 0
    assert _evidence(tmp_path, line.replace(locked, "0.0.1"), "", "success", "pass") != 0
    assert _evidence(tmp_path, line, "", "failure", "pass") != 0
    assert _evidence(tmp_path, line, f541, "success", "pass") != 0
    assert _evidence(tmp_path, line, "", "failure", "F541") != 0


def test_evidence_rejects_node20_warning(tmp_path):
    """A passing lint job that GitHub annotates with the Node.js 20 deprecation is not clean."""
    locked = re.search(r'^name = "ruff"\nversion = "([^"]+)"', (REPO / "uv.lock").read_text(), re.M).group(1)
    line = f"check.sh: uvx ruff@{locked} check --output-format=github"
    node20 = (
        "Node.js 20 actions are deprecated: Node.js 20 actions are deprecated. The following actions are "
        "running on Node.js 20 and may not work as expected: actions/checkout@v4, astral-sh/setup-uv@v6.\n"
    )
    assert _evidence(tmp_path, line, "", "success", "pass") == 0
    assert _evidence(tmp_path, line, node20, "success", "pass") != 0


def test_node24_action_pins():
    """ci.yml and release.yml use the Node 24 majors of checkout and setup-uv, nothing older."""
    for name in ("ci.yml", "release.yml"):
        text = (REPO / ".github" / "workflows" / name).read_text(encoding="utf-8")
        uses = set(re.findall(r"uses:\s*(\S+)", text))
        assert "actions/checkout@v7" in uses, name
        assert "astral-sh/setup-uv@v10.4.0" in uses, name
        old = {u for u in uses if re.fullmatch(r"actions/checkout@v[1-6]|astral-sh/setup-uv@v[1-6](\..*)?", u)}
        assert not old, (name, old)


def test_benchmark_baseline_node24_action_pins():
    """benchmark-baseline.yml uses the Node 24 majors of every action it runs, nothing older."""
    text = (REPO / ".github" / "workflows" / "benchmark-baseline.yml").read_text(encoding="utf-8")
    uses = set(re.findall(r"uses:\s*(\S+)", text))
    assert uses == {
        "actions/checkout@v7",
        "astral-sh/setup-uv@v10.4.0",
        "actions/cache@v6",
        "actions/upload-artifact@v7",
        "actions/download-artifact@v8",
    }, uses


RUN_EVIDENCE = REPO / "scripts" / "workflow_run_evidence.sh"


def _run_evidence(tmp_path, notes: str, conclusion: str) -> int:
    path = tmp_path / "annotations.txt"
    path.write_text(notes, encoding="utf-8")
    cmd = ["bash", str(RUN_EVIDENCE), "--annotations", str(path), "--conclusion", conclusion]
    return subprocess.run(cmd, capture_output=True, check=False).returncode


def test_workflow_run_evidence_rejects_node20_and_failure(tmp_path):
    """workflow_run_evidence.sh passes a clean successful run, fails a Node.js 20 warning or a failed run."""
    node20 = "Node.js 20 actions are deprecated: actions/cache@v4, actions/upload-artifact@v4.\n"
    assert _run_evidence(tmp_path, "", "success") == 0
    assert _run_evidence(tmp_path, node20, "success") != 0
    assert _run_evidence(tmp_path, "", "failure") != 0


RUNTIMES = REPO / "scripts" / "check_action_runtimes.sh"


def test_ci_lint_job_checks_action_runtimes():
    """The required lint job runs check_action_runtimes.sh with the workflow's GITHUB_TOKEN."""
    steps = [s for s in _ci()["jobs"]["lint"]["steps"] if s.get("run") == "scripts/check_action_runtimes.sh"]
    assert len(steps) == 1, "lint must run scripts/check_action_runtimes.sh once"
    assert steps[0].get("env", {}).get("GH_TOKEN") == "${{ secrets.GITHUB_TOKEN }}"
    mode = subprocess.run(
        ["git", "ls-files", "-s", "scripts/check_action_runtimes.sh"], cwd=REPO, capture_output=True, text=True
    ).stdout.split()[0]
    assert mode == "100755", "CI runs check_action_runtimes.sh directly, so git must keep it executable"


def _fake_gh(tmp_path: Path) -> dict:
    """A `gh` on PATH that serves action.yml from $FAKE_ACTIONS/<owner>/<repo>[/<sub>]/<name>@<ref>."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        r"""#!/usr/bin/env bash
# gh api repos/<owner>/<repo>/contents/<path>?ref=<ref> --jq .content
url="${2#repos/}"; ref="${url##*\?ref=}"; path="${url%%\?*}"
file="$FAKE_ACTIONS/$(echo "$path" | sed "s#/contents/#/#")@$ref"
[ -f "$file" ] || exit 1
base64 < "$file"
""",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    return {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "FAKE_ACTIONS": str(tmp_path / "actions")}


def _action(tmp_path: Path, ref: str, using: str, name: str = "action.yml") -> None:
    path, tag = ref.split("@")
    file = tmp_path / "actions" / f"{path}/{name}@{tag}"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(f"name: x\nruns:\n  using: '{using}'\n  main: index.js\n", encoding="utf-8")


def _check_runtimes(tmp_path: Path, env: dict, uses: list[str]) -> subprocess.CompletedProcess:
    wf = tmp_path / "workflows"
    wf.mkdir(exist_ok=True)
    steps = "".join(f"      - uses: {u}\n" for u in uses)
    (wf / "pr.yml").write_text(f"jobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n{steps}", encoding="utf-8")
    return subprocess.run(["bash", str(RUNTIMES), str(wf)], env=env, capture_output=True, text=True, check=False)


def test_action_runtime_script_rejects_node20(tmp_path):
    """A workflow that adds a node20 action fails the check; node24, composite and action.yaml pass."""
    env = _fake_gh(tmp_path)
    _action(tmp_path, "actions/checkout@v7", "node24")
    _action(tmp_path, "acme/setup@v2", "composite", name="action.yaml")
    _action(tmp_path, "acme/mono/sub@v1", "docker")
    _action(tmp_path, "actions/checkout@v4", "node20")
    ok = _check_runtimes(tmp_path, env, ["actions/checkout@v7", "acme/setup@v2", "acme/mono/sub@v1"])
    assert ok.returncode == 0, ok.stderr
    bad = _check_runtimes(tmp_path, env, ["actions/checkout@v7", "actions/checkout@v4"])
    assert bad.returncode != 0, bad.stderr
    assert "actions/checkout@v4 runs on node20" in bad.stderr
    missing = _check_runtimes(tmp_path, env, ["nobody/gone@v1"])
    assert missing.returncode != 0 and "gh api failed" in missing.stderr


RUNTIME_EVIDENCE = REPO / "scripts" / "ci_runtime_evidence.sh"


def _runtime_evidence(tmp_path: Path, lines: list[str], conclusion: str, expect: str) -> int:
    log = tmp_path / "lint.log"
    stamp = "lint\tCheck action runtimes\t2026-12-01T00:00:00.0000000Z "
    log.write_text("".join(f"{stamp}check_action_runtimes: {line}\r\n" for line in lines), encoding="utf-8")
    args = ["--log", str(log), "--conclusion", conclusion, "--expect", expect]
    return subprocess.run(["bash", str(RUNTIME_EVIDENCE), *args], capture_output=True, text=True).returncode


def test_runtime_evidence_judges_lint_job_logs(tmp_path):
    """ci_runtime_evidence.sh passes an all-node24 lint job and a node20 failure, rejects anything else."""
    ok = ["actions/checkout@v7 runs on node24", "astral-sh/setup-uv@v10.4.0 runs on node24"]
    v4 = [*ok, "actions/checkout@v4 runs on node20", "FAIL - move the actions above to a node24 release"]
    no_token = ["actions/checkout@v7 has no action.yml (gh api failed; is GH_TOKEN set?)"]
    assert _runtime_evidence(tmp_path, ok, "success", "pass") == 0
    assert _runtime_evidence(tmp_path, v4, "failure", "node20") == 0
    assert _runtime_evidence(tmp_path, ok, "failure", "pass") != 0
    assert _runtime_evidence(tmp_path, v4, "success", "pass") != 0
    assert _runtime_evidence(tmp_path, ok, "failure", "node20") != 0
    assert _runtime_evidence(tmp_path, [*no_token, "FAIL - move"], "failure", "node20") != 0
    assert _runtime_evidence(tmp_path, [], "success", "pass") != 0
    assert os.access(RUNTIME_EVIDENCE, os.X_OK), "ci_runtime_evidence.sh must stay executable"
