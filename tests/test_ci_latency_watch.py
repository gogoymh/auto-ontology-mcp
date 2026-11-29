"""Exercise the watcher with the same step prefixes and report rows as gh run view --log."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ci_latency_watch as watch  # noqa: E402


def line(step, message):
    return f"test\t{step}\t\ufeff2026-11-29T07:44:31.298Z {message}"


def metadata(run_id, conclusion):
    return {
        "databaseId": run_id,
        "url": f"https://example.test/{run_id}",
        "conclusion": conclusion,
        "attempt": 1,
    }


GATE = line(
    watch.STEP,
    "##[group]Run uv run python benchmarks/run_benchmark.py --fail-on-latency",
)
SLOW = line(
    watch.STEP, "  - vector_sync      1.000 -> 5.000 (+4.000ms, 5.00x) [SLOWDOWN]"
)
DOUBLE = line(watch.STEP, "  - validate_sql      3.000 -> 6.000 (+3.000ms, 2.00x)")
BELOW = line(watch.STEP, "  - vector_sync      5.000 -> 4.000 (-1.000ms, 0.80x)")


def test_collect_latest_pr_runs(monkeypatch):
    runs = [metadata(3, "failure"), metadata(2, "success"), metadata(1, "failure")]
    pytest_step = "Run uv run pytest -q"
    logs = {
        "3": "\n".join(
            [
                GATE,
                BELOW,
                DOUBLE,
                line(watch.STEP, "Runner CPU: AMD EPYC 7763"),
                line(watch.STEP, "  - old_category  not in both snapshots, skipped"),
                line("other", "  - ignored  1.000 -> 9.000 (+8.000ms, 9.00x)"),
            ]
        ),
        "2": SLOW,  # archived pre-gate run
        "1": line(
            pytest_step,
            "FAILED test_release_tags - AssertionError: annotated tag missing",
        ),
    }

    def fake_gh(*args):
        if args[:2] == ("run", "list"):
            assert args[2:-2] == (
                "--workflow",
                "ci.yml",
                "--event",
                "pull_request",
                "--status",
                "completed",
                "--limit",
                "10",
            )
            return json.dumps(runs)
        assert args[:2] == ("run", "view") and args[3:5] == ("--attempt", "1")
        if args[-1] == "--log":
            return logs[args[2]]
        step = pytest_step if args[2] == "1" else "Install semantic extra"
        return json.dumps(
            {
                "jobs": [
                    {"name": "test", "steps": [{"name": step, "conclusion": "failure"}]}
                ]
            }
        )

    monkeypatch.setattr(watch, "gh", fake_gh)
    report = watch.collect(10)
    assert report["summary"] == {"gated_count": 1, "runs_with_benchmark": 2}
    assert report["over_2x"] == ["vector_sync"]
    assert report["categories"]["vector_sync"] == {
        "count": 2,
        "max_ratio": 5.0,
        "run": 2,
        "gated_max_ratio": 0.8,
    }
    assert set(report["categories"]) == {"vector_sync", "validate_sql"}
    assert report["runs"][0]["cpu"] == "AMD EPYC 7763"
    failures = report["non_latency_failures"]
    assert [r["id"] for r in failures] == [3, 1]
    assert "Install semantic extra" in failures[0]["reasons"][0]
    assert "annotated tag missing" in failures[1]["reasons"][0]


def test_unnamed_steps_are_recovered_from_run_headers():
    log = "\n".join(
        line("UNKNOWN STEP", message)
        for message in [
            "##[group]Run uv run python benchmarks/run_benchmark.py --fail-on-latency",
            "  - vector_sync      1.000 -> 5.000 (+4.000ms, 5.00x) [SLOWDOWN]",
            "##[group]Run uv run pytest -q",
            "  - ignored  1.000 -> 9.000 (+8.000ms, 9.00x)",
            "FAILED test_x - boom",
        ]
    )
    row = watch.parse_run(
        metadata(5, "failure"), log, [("test", "Run uv run pytest -q")]
    )
    assert row["gated"] and row["ratios"] == {"vector_sync": 5.0}
    assert row["non_latency_reasons"] == [
        "test / Run uv run pytest -q: FAILED test_x - boom"
    ]


@pytest.mark.parametrize("quality", [True, False])
def test_latency_failure_only_lists_independent_quality_cause(quality):
    messages = [
        GATE,
        SLOW,
        line(watch.STEP, "##[error]Process completed with exit code 1."),
    ]
    if quality:
        messages.append(
            line(
                watch.STEP, "  - validate_sql    1.0000 -> 0.5000 (-0.5000) [REGRESSED]"
            )
        )
    row = watch.parse_run(
        metadata(4, "failure"), "\n".join(messages), [("test", watch.STEP)]
    )
    assert row["slowdowns"] == ["vector_sync"]
    assert bool(row["non_latency_reasons"]) == quality
    if quality:
        assert "quality regression in validate_sql" in row["non_latency_reasons"][0]


@pytest.mark.parametrize(
    ("at", "state", "valid"),
    [
        ("2026-12-12T15:00:00Z", "waiting", True),
        ("2026-12-13T15:00:00Z", "waiting", False),
        ("2026-12-13T00:00:00Z", "cancelled", False),
    ],
)
def test_schedule_checks_local_day_and_state(tmp_path, monkeypatch, at, state, valid):
    path = tmp_path / "scheduled.json"
    path.write_text(
        json.dumps(
            [
                {
                    "kind": "mission",
                    "state": state,
                    "id": "test",
                    "project": "project",
                    "at": at,
                    "text": "scripts/ci_latency_watch.py --limit 10 --format json",
                }
            ]
        )
    )
    monkeypatch.setenv("PQ_PROJECT", "project")
    monkeypatch.setenv("PQ_SCHEDULED", str(path))
    assert watch.check_schedule() is valid
