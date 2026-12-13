"""The daily ontology-anything tracking: the relevance probe and the pull request step.

A local git repository stands in for gogoymh/ontology-anything and a local bare repository for
origin; a fake `gh` records what the pull request step asks GitHub for.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "scripts" / "ontology_anything_state.json"
PROBE = ROOT / "scripts" / "ontology_anything_probe.sh"
PR = ROOT / "scripts" / "ontology_anything_pr.sh"
MOL_STATE = ROOT / "scripts" / "meta_ontology_lean_state.json"
MOL_PROBE = ROOT / "scripts" / "meta_ontology_lean_probe.sh"
MOL_PR = ROOT / "scripts" / "meta_ontology_lean_pr.sh"

_spec = importlib.util.spec_from_file_location("upstream_scout_oa", ROOT / "scripts" / "upstream_scout.py")
scout = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scout)

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
}


def _env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "PRECONQUER_"))}
    return {**env, **GIT_ENV, **extra}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env=_env(), check=True, capture_output=True,
                          text=True).stdout.strip()


def _commit(repo: Path, path: str, text: str, msg: str | None = None) -> str:
    f = repo / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text((f.read_text() if f.exists() else "") + text + "\n")
    _git(repo, "add", path)
    _git(repo, "commit", "-q", "-m", msg or text)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def upstream(tmp_path, monkeypatch):
    """A fake ontology-anything and a state file that follows it with the real tables."""
    repo = tmp_path / "ontology-anything"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, "README.md", "# Ontology Anything")
    base = _commit(repo, "src/serializer/auto_ontology_mcp.rs", "pub fn serialize() {}")
    state = json.loads(STATE.read_text())
    state.update(remote=str(repo), reviewed=base)
    path = tmp_path / "state.json"
    path.write_text(json.dumps(state))
    monkeypatch.setenv("UPSTREAM_SCOUT_CACHE", str(tmp_path / "cache"))
    return repo, path


def test_state_file_follows_ontology_anything():
    state = json.loads(STATE.read_text())
    assert state["remote"] == "https://github.com/gogoymh/ontology-anything"
    assert len(state["reviewed"]) == 40 and int(state["reviewed"], 16) >= 0
    assert state["ported"] == {}  # nothing here is copied from it, so the NVIDIA table never applies
    assert "src/serializer/auto_ontology_mcp.rs" in state["related"]
    for local in {f for files in state["related"].values() for f in files}:
        assert (ROOT / local).exists() or (ROOT / "src" / "auto_ontology_mcp" / local).exists(), local
    for path in state["matches"]:
        assert path in state["related"], path


def test_relevant_ignores_engine_internals(upstream, capsys):
    repo, state = upstream
    _commit(repo, "src/pipeline/grounded_v18/mod.rs", "Tune the pair recall pass")
    _commit(repo, "datasets/gold/cassettes/abc.json", "Record new cassettes")
    assert scout.main(["--state", str(state), "--up-to-date"]) == 1  # upstream moved...
    assert scout.main(["--state", str(state), "--up-to-date", "--relevant"]) == 0  # ...but not here
    assert capsys.readouterr().out == ""


def test_relevant_reports_serializer_change(upstream, capsys):
    repo, state = upstream
    _commit(repo, "src/pipeline/grounded_v18/mod.rs", "Tune the pair recall pass")
    sha = _commit(repo, "src/serializer/auto_ontology_mcp.rs", "// add a units key to records",
                  "Emit units with every record")
    assert scout.main(["--state", str(state), "--up-to-date", "--relevant"]) == 1
    out = capsys.readouterr().out
    assert out.startswith("1 of 2 new upstream PRs touch code this project follows")
    assert f"{sha[:8]} Emit units with every record -> " in out
    assert "src/serializer/auto_ontology_mcp.rs" in out
    assert "Tune the pair recall pass" not in out


def test_relevant_counts_readme_only_when_a_changed_line_mentions_this_server(upstream, capsys):
    repo, state = upstream
    _commit(repo, "README.md", "Fit the nav on one line.")
    assert scout.main(["--state", str(state), "--up-to-date", "--relevant"]) == 0
    _commit(repo, "README.md", "Ask for -f auto_ontology_mcp to fill auto-ontology-mcp.", "Document MCP output")
    assert scout.main(["--state", str(state), "--up-to-date", "--relevant"]) == 1
    out = capsys.readouterr().out
    assert "Document MCP output" in out and "Fit the nav" not in out


def test_relevant_follows_prs_merged_with_their_files(upstream, capsys):
    repo, state = upstream
    _git(repo, "checkout", "-q", "-b", "feature")
    _commit(repo, "src/pipeline/plugin.rs", "Plugin strategies")
    _commit(repo, "skills/ontology-anything/SKILL.md", "Hand the result to auto-ontology-mcp")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "feature", "-m", "Merge mission 104: pluggable strategies")
    assert scout.main(["--state", str(state), "--up-to-date", "--relevant"]) == 1
    out = capsys.readouterr().out
    assert "Merge mission 104: pluggable strategies" in out
    assert "skills/ontology-anything/SKILL.md" in out and "plugin.rs" not in out


def test_relevant_offline_is_quiet(upstream, tmp_path):
    _, state = upstream
    assert scout.main(["--state", str(state), "--remote", str(tmp_path / "gone"), "--up-to-date",
                       "--relevant"]) == 0


def test_relevant_wakes_the_reviewer_when_upstream_history_is_rewritten(upstream, capsys):
    repo, state = upstream
    saved = json.loads(state.read_text())
    saved["reviewed"] = "3" * 40  # a commit upstream no longer has
    state.write_text(json.dumps(saved))
    assert scout.main(["--state", str(state), "--up-to-date", "--relevant"]) == 1
    assert "no longer in" in capsys.readouterr().out


def test_state_tables_do_not_leak_into_the_nvidia_scout(upstream):
    _, state = upstream
    scout.main(["--state", str(state), "--up-to-date", "--relevant"])
    scout.apply_state(json.loads((ROOT / "scripts" / "upstream_state.json").read_text()))
    assert scout.classify("auto_ontology/connectors/bigquery.py") == ("related", ["datasources.py"])
    assert scout.classify("README.md")[0] == "other"
    assert scout.classify("auto_ontology/semantic/date_format.py") == ("ported", ["profiling.py"])
    assert scout.MATCHES == {}


# --- the probe the bot runs once a day in the main checkout -------------------------------------


def _project(tmp_path: Path, state: Path | None) -> Path:
    """A main checkout on main whose 'pq' branch holds the scout (and the state when given)."""
    proj = tmp_path / "project"
    proj.mkdir()
    _git(proj, "init", "-q", "-b", "main")
    _commit(proj, "README.md", "project")
    _git(proj, "checkout", "-q", "-b", "pq")
    (proj / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "upstream_scout.py", proj / "scripts" / "upstream_scout.py")
    if state is not None:
        shutil.copy(state, proj / "scripts" / "ontology_anything_state.json")
    _git(proj, "add", "scripts")
    _git(proj, "commit", "-q", "-m", "scout")
    _git(proj, "checkout", "-q", "main")
    assert not (proj / "scripts").exists()
    return proj


def _probe(proj: Path, tmp_path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["sh", str(PROBE)], cwd=proj, capture_output=True, text=True, timeout=120,
                          env=_env(OA_STATE_REF="pq", UPSTREAM_SCOUT_CACHE=str(tmp_path / "cache")))


def test_probe_without_state_on_the_branch_says_nothing_to_do(tmp_path):
    proj = _project(tmp_path, None)
    r = _probe(proj, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "nothing to follow" in r.stderr


def test_probe_reads_the_state_from_the_mission_branch(upstream, tmp_path):
    repo, state = upstream
    proj = _project(tmp_path, state)
    r = _probe(proj, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    _commit(repo, "src/serializer/auto_ontology_mcp.rs", "// passages carry a heading", "Passage headings")
    r = _probe(proj, tmp_path)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "Passage headings" in r.stdout and "src/serializer/auto_ontology_mcp.rs" in r.stdout


# --- the pull request step after the mission is merged ------------------------------------------


@pytest.fixture
def repos(tmp_path):
    """origin (bare) with main; a clone whose pq branch has one commit main lacks."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "checkout", "-q", "-b", "main")
    _commit(work, "README.md", "# auto-ontology-mcp")
    (work / "scripts").mkdir()
    old = json.loads(STATE.read_text())
    old["reviewed"] = "1" * 40
    (work / "scripts" / "ontology_anything_state.json").write_text(json.dumps(old, indent=2) + "\n")
    _git(work, "add", "scripts")
    _git(work, "commit", "-q", "-m", "state")
    _git(work, "push", "-q", "origin", "main")
    _git(work, "checkout", "-q", "-b", "pq")
    _commit(work, "NOTES.md", "pq-only work not on main yet")
    return origin, work


def _mission(work: Path, files: dict[str, str], subject: str) -> str:
    """Merge a mission branch into pq the way Preconquer does, returning the merge commit."""
    _git(work, "checkout", "-q", "-b", "mission", "pq")
    state = json.loads((work / "scripts" / "ontology_anything_state.json").read_text())
    state["reviewed"] = "2" * 40
    (work / "scripts" / "ontology_anything_state.json").write_text(json.dumps(state, indent=2) + "\n")
    for path, text in files.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(text)
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", subject)
    _git(work, "checkout", "-q", "pq")
    _git(work, "merge", "-q", "--no-ff", "mission", "-m", "Merge mission 200")
    _git(work, "branch", "-q", "-D", "mission")
    return _git(work, "rev-parse", "HEAD")


def _fake_gh(tmp_path: Path, open_pr: str = "") -> tuple[Path, Path]:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "gh.log"
    gh = bindir / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{log}"\n'
        'case "$1 $2" in\n'
        f'  "pr list") printf "%s\\n" "{open_pr}" ;;\n'
        '  "pr create") echo "https://github.com/o/r/pull/9" ;;\n'
        "esac\n"
    )
    gh.chmod(0o755)
    return bindir, log


def _run_pr(work: Path, bindir: Path, commit: str) -> subprocess.CompletedProcess:
    env = _env(PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}", PRECONQUER_BOT_COMMIT=commit)
    return subprocess.run(["sh", str(PR)], cwd=work, env=env, capture_output=True, text=True, timeout=120)


def test_pr_holds_only_the_mission_change_on_main(repos, tmp_path):
    origin, work = repos
    merge = _mission(work, {"README.md": "# auto-ontology-mcp\nOntology Anything now emits units.\n"},
                     "[AOM-300] feat: document units from Ontology Anything")
    bindir, log = _fake_gh(tmp_path)
    r = _run_pr(work, bindir, merge)
    assert r.returncode == 0, r.stdout + r.stderr
    branch = "ontology-anything/" + "2" * 12
    assert f"pushed {branch}" in r.stdout and "opened pull request https://github.com/o/r/pull/9" in r.stdout

    head = _git(origin, "rev-parse", branch)
    assert _git(origin, "rev-parse", f"{head}^") == _git(origin, "rev-parse", "main")  # one commit on main
    files = _git(origin, "ls-tree", "-r", "--name-only", branch).splitlines()
    assert "NOTES.md" not in files  # pq-only work stays out of this pull request
    assert "units" in _git(origin, "show", f"{branch}:README.md")
    assert '"reviewed": "' + "2" * 40 in _git(origin, "show", f"{branch}:scripts/ontology_anything_state.json")
    assert _git(origin, "log", "-1", "--format=%s", branch) == "[AOM-300] feat: document units from Ontology Anything"

    calls = log.read_text()
    assert f"pr create --base main --head {branch} --title [AOM-300] feat: document units from Ontology Anything" \
        in calls
    assert "compare/111111111111...222222222222" in calls
    assert not any(ord(c) > 0x2FFF for c in calls), "GitHub text stays English"
    assert not _git(work, "worktree", "list").count("\n"), "the throwaway worktree is removed"


def test_pr_skips_a_mission_that_only_recorded_the_review(repos, tmp_path):
    origin, work = repos
    merge = _mission(work, {}, "[AOM-301] chore: record ontology-anything as reviewed")
    bindir, log = _fake_gh(tmp_path)
    r = _run_pr(work, bindir, merge)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "no pull request" in r.stdout
    assert not log.exists()
    assert "ontology-anything/" not in _git(origin, "branch", "--list")


def test_pr_rerun_updates_the_open_pull_request(repos, tmp_path):
    _, work = repos
    merge = _mission(work, {"src/x.py": "x = 1\n"}, "[AOM-302] fix: accept the new key")
    bindir, log = _fake_gh(tmp_path, open_pr="https://github.com/o/r/pull/7")
    r = _run_pr(work, bindir, merge)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "updated open pull request https://github.com/o/r/pull/7" in r.stdout
    assert "pr edit https://github.com/o/r/pull/7" in log.read_text()
    assert "pr create" not in log.read_text()


def test_pr_falls_back_to_the_mission_history_when_main_clashes(repos, tmp_path):
    origin, work = repos
    _git(work, "checkout", "-q", "main")
    (work / "README.md").write_text("# auto-ontology-mcp on main\n")
    _git(work, "commit", "-q", "-am", "main edit")
    _git(work, "push", "-q", "origin", "main")
    _git(work, "checkout", "-q", "pq")
    merge = _mission(work, {"README.md": "# auto-ontology-mcp from the mission\n"}, "[AOM-303] docs: follow")
    bindir, _ = _fake_gh(tmp_path)
    r = _run_pr(work, bindir, merge)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "does not apply cleanly" in r.stdout
    assert _git(origin, "rev-parse", "ontology-anything/" + "2" * 12) == merge


def test_pr_without_a_commit_fails(repos, tmp_path):
    _, work = repos
    bindir, _ = _fake_gh(tmp_path)
    r = _run_pr(work, bindir, "")
    assert r.returncode == 1 and "no mission commit" in r.stdout


def test_pr_step_wrapper_runs_under_zsh(repos, tmp_path):
    if not shutil.which("zsh"):
        pytest.skip("zsh not installed")
    _, work = repos
    merge = _mission(
        work,
        {
            "scripts/ontology_anything_pr.sh": PR.read_text(encoding="utf-8"),
            "README.md": "# auto-ontology-mcp\nUpdated via zsh step.\n",
        },
        "[AOM-304] docs: verify zsh step wrapper",
    )
    bindir, log = _fake_gh(tmp_path)
    cmd = (
        'f=$(mktemp) && git show "${PRECONQUER_BOT_COMMIT}:scripts/ontology_anything_pr.sh" > "$f" '
        '&& sh "$f"; r=$?; rm -f "$f"; exit $r'
    )
    env = _env(PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}", PRECONQUER_BOT_COMMIT=merge)
    r = subprocess.run(["zsh", "-c", cmd], cwd=work, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "opened pull request https://github.com/o/r/pull/9" in r.stdout
    assert "pr create --base main --head ontology-anything/" in log.read_text()


def test_check_oa_workflow_catches_zsh_bad_substitution(tmp_path):
    if not shutil.which("zsh"):
        pytest.skip("zsh not installed")
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    bot_file = tmp_path / "ontology-anything.json"
    bot_file.write_text(
        json.dumps(
            {
                "name": "ontology-anything",
                "watch": {
                    "sources": ["probe"],
                    "probe": (
                        'f=$(mktemp) && git show preconquer-gogoymh:scripts/ontology_anything_probe.sh > "$f" '
                        '2>/dev/null || { rm -f "$f"; exit 0; }; sh "$f"; r=$?; rm -f "$f"; exit $r'
                    ),
                    "probe_every": 86400,
                    "action": "workflow",
                    "workflow": 7,
                },
            }
        ),
        encoding="utf-8",
    )
    wf_path = workflows / "7.json"

    def write_wf(step2_cmd: str) -> None:
        wf_path.write_text(
            json.dumps(
                {
                    "id": 7,
                    "name": "ontology-anything 추적",
                    "routine": {"kind": "none"},
                    "steps": [
                        {
                            "kind": "bot",
                            "bot": "ontology-anything",
                            "wait": True,
                            "prompt": "scripts/ontology_anything_state.json --mark-reviewed auto_ontology_mcp",
                        },
                        {"kind": "shell", "command": step2_cmd},
                    ],
                }
            ),
            encoding="utf-8",
        )

    checker = ROOT / "scripts" / "check_oa_workflow.py"
    env = {**os.environ, "PQ_WORKFLOWS": str(workflows), "PQ_BOT": str(bot_file)}

    write_wf(
        'f=$(mktemp) && git show "$PRECONQUER_BOT_COMMIT:scripts/ontology_anything_pr.sh" > "$f" '
        '&& sh "$f"; r=$?; rm -f "$f"; exit $r'
    )
    bad = subprocess.run([sys.executable, str(checker)], env=env, capture_output=True, text=True, timeout=60)
    assert bad.returncode == 1
    assert "bad substitution" in bad.stdout

    write_wf(
        'f=$(mktemp) && git show "${PRECONQUER_BOT_COMMIT}:scripts/ontology_anything_pr.sh" > "$f" '
        '&& sh "$f"; r=$?; rm -f "$f"; exit $r'
    )
    good = subprocess.run([sys.executable, str(checker)], env=env, capture_output=True, text=True, timeout=60)
    assert good.returncode == 0, good.stdout + good.stderr


def test_check_oa_workflow_accepts_workflow_trigger_and_scout_bot(tmp_path):
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    (workflows / "7.json").write_text(
        json.dumps(
            {
                "id": 7,
                "name": "ontology-anything 추적",
                "routine": {"kind": "none"},
                "trigger": {
                    "sources": ["probe"],
                    "probe": (
                        'f=$(mktemp) && git show preconquer-gogoymh:scripts/ontology_anything_probe.sh > "$f" '
                        '2>/dev/null || { rm -f "$f"; exit 0; }; sh "$f"; r=$?; rm -f "$f"; exit $r'
                    ),
                    "probe_every": 86400,
                },
                "steps": [
                    {
                        "kind": "bot",
                        "bot": "scout",
                        "wait": True,
                        "prompt": "scripts/ontology_anything_state.json --mark-reviewed auto_ontology_mcp",
                    },
                    {
                        "kind": "shell",
                        "command": (
                            'f=$(mktemp) && git show "${PRECONQUER_BOT_COMMIT}:scripts/ontology_anything_pr.sh" > "$f" '
                            '&& sh "$f"; r=$?; rm -f "$f"; exit $r'
                        ),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    checker = ROOT / "scripts" / "check_oa_workflow.py"
    env = {**os.environ, "PQ_WORKFLOWS": str(workflows), "PQ_BOT": str(tmp_path / "missing-bot.json")}
    r = subprocess.run([sys.executable, str(checker)], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "bot @scout" in r.stdout and "workflow 7 trigger" in r.stdout


def test_meta_ontology_lean_state_and_scripts():
    assert MOL_STATE.exists()
    state = json.loads(MOL_STATE.read_text(encoding="utf-8"))
    assert state["remote"] == "https://github.com/gogoymh/meta-ontology-lean"
    assert len(state["reviewed"]) == 40 and int(state["reviewed"], 16) >= 0
    assert state["ported"] == {}
    for expected in (
        "MetaOntology/Engine/Export.lean",
        "contracts/auto-ontology-mcp/",
        "contracts/README.md",
        "scripts/trilogy_store.py",
        "scripts/trilogy.sh",
        "scripts/contracts.sh",
        "docs/trilogy/",
        "skills/meta-ontology/",
        "Main.lean",
        "README.md",
    ):
        assert expected in state["related"], expected
    for local in {f for files in state["related"].values() for f in files}:
        assert (ROOT / local).exists() or (ROOT / "src" / "auto_ontology_mcp" / local).exists(), local
    for path in state["matches"]:
        assert path in state["related"], path
    assert {"ported", "related", "other"} <= set(state["labels"])

    for script in (MOL_PROBE, MOL_PR):
        assert script.exists(), script
        assert os.access(script, os.X_OK), f"{script} is not executable"
        for shell in ("sh", "zsh"):
            if not shutil.which(shell):
                continue
            r = subprocess.run([shell, "-n", str(script)], capture_output=True, text=True, timeout=30)
            assert r.returncode == 0, f"{shell} -n {script}: {r.stderr}"

    probe_text = MOL_PROBE.read_text(encoding="utf-8")
    assert "MOL_STATE_REF" in probe_text
    assert "scripts/meta_ontology_lean_state.json" in probe_text
    assert "--up-to-date --relevant" in probe_text

    pr_text = MOL_PR.read_text(encoding="utf-8")
    assert "MOL_PR_BASE" in pr_text and "MOL_PR_REMOTE" in pr_text
    assert "scripts/meta_ontology_lean_state.json" in pr_text
    assert "https://github.com/gogoymh/meta-ontology-lean" in pr_text
    assert 'branch="meta-ontology-lean/$tag"' in pr_text
