from pathlib import Path

import yaml


def assert_zsh_setup(filename, job):
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows" / filename
    steps = yaml.safe_load(workflow.read_text())["jobs"][job]["steps"]
    commands = [line.strip() for step in steps for line in step.get("run", "").splitlines()]
    first_pytest = next(i for i, line in enumerate(commands) if "pytest" in line.split())
    setup = commands[:first_pytest]
    required = [
        "sudo apt-get update",
        "sudo apt-get install -y --no-install-recommends zsh",
        "zsh --version",
    ]
    for command in required:
        assert command in setup
        setup = setup[setup.index(command) + 1:]


def test_ci_installs_zsh_before_pytest():
    assert_zsh_setup("ci.yml", "test")


def test_release_installs_zsh_before_pytest():
    assert_zsh_setup("release.yml", "release")
