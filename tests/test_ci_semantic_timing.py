"""scripts/ci_semantic_timing.py reports semantic test time and cache step time separately."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import ci_semantic_timing as timing  # noqa: E402


def _step(name: str, start_sec: int, end_sec: int, conclusion: str = "success") -> dict:
    return {
        "name": name,
        "conclusion": conclusion,
        "started_at": f"2026-11-28T07:41:{start_sec:02d}Z",
        "completed_at": f"2026-11-28T07:41:{end_sec:02d}Z",
    }


def _mock_gh(monkeypatch, *, runs: list[dict], jobs_by_attempt: dict[tuple[int, int], dict], logs_by_attempt: dict[tuple[int, int], str]):
    def fake_gh(*args: str) -> str:
        if args[:2] == ("repo", "view"):
            return "gogoymh/auto-ontology-mcp\n"
        if args[0] == "api" and "/actions/workflows/ci.yml/runs" in args[1]:
            return json.dumps({"workflow_runs": runs})
        if args[0] == "api" and "/attempts/" in args[1]:
            parts = args[1].split("/")
            run_id = int(parts[parts.index("runs") + 1])
            attempt = int(parts[parts.index("attempts") + 1])
            return json.dumps(jobs_by_attempt[(run_id, attempt)])
        if args[:2] == ("run", "view"):
            run_id = int(args[2])
            attempt = int(args[args.index("--attempt") + 1])
            return logs_by_attempt[(run_id, attempt)]
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(timing, "gh", fake_gh)


def test_attempts_and_report_separate_semantic_and_cache_step_times_on_miss_and_hit(monkeypatch, caplog):
    runs = [{"id": 100, "event": "pull_request", "run_attempt": 3}]
    jobs = {
        # Attempt 1: failed cache miss must be excluded from successful miss/hit summary.
        (100, 1): {
            "jobs": [
                {
                    "conclusion": "failure",
                    "steps": [
                        _step("Cache fastembed model", 0, 0),
                        _step("Run semantic tests", 0, 5, conclusion="failure"),
                        _step("Post Cache fastembed model", 5, 5, conclusion="skipped"),
                    ],
                }
            ]
        },
        # Attempt 2: successful cache miss (22s semantic, 0s restore + 2s save = 2s cache step).
        (100, 2): {
            "jobs": [
                {
                    "conclusion": "success",
                    "steps": [
                        _step("Cache fastembed model", 10, 10),
                        _step("Run semantic tests", 10, 32),
                        _step("Post Cache fastembed model", 32, 34),
                    ],
                }
            ]
        },
        # Attempt 3: successful cache hit (21s semantic, 2s restore + 0s save = 2s cache step).
        (100, 3): {
            "jobs": [
                {
                    "conclusion": "success",
                    "steps": [
                        _step("Cache fastembed model", 10, 12),
                        _step("Run semantic tests", 13, 34),
                        _step("Post Cache fastembed model", 34, 34),
                    ],
                }
            ]
        },
    }
    logs = {
        (100, 1): f"Cache not found for input keys: Linux-{timing.CACHE_KEY}\n",
        (100, 2): f"Cache not found for input keys: Linux-{timing.CACHE_KEY}\n",
        (100, 3): f"Cache restored from key: Linux-{timing.CACHE_KEY}\n",
    }
    _mock_gh(monkeypatch, runs=runs, jobs_by_attempt=jobs, logs_by_attempt=logs)

    with caplog.at_level(logging.INFO, logger="ci_semantic_timing"):
        rc = timing.main(["--sha", "abc123", "--require-miss-and-hit", "--require-success"])
    assert rc == 0

    rows = timing.attempts("abc123", None)
    assert [(r["attempt"], r["cache"], r["semantic_seconds"], r["cache_seconds"]) for r in rows] == [
        (1, "miss", 5.0, 0.0),
        (2, "miss", 22.0, 2.0),
        (3, "hit", 21.0, 2.0),
    ]

    summary = timing.summarize(rows)
    assert summary["miss"] == {
        "count": 1,
        "semantic_seconds": 22.0,
        "cache_seconds": 2.0,
        "restore_seconds": 0.0,
        "save_seconds": 2.0,
        "total_seconds": 24.0,
    }
    assert summary["hit"] == {
        "count": 1,
        "semantic_seconds": 21.0,
        "cache_seconds": 2.0,
        "restore_seconds": 2.0,
        "save_seconds": 0.0,
        "total_seconds": 23.0,
    }
    assert summary["delta"] == {
        "semantic_saved_seconds": 1.0,
        "hit_cache_seconds": 2.0,
        "net_saved_seconds": -1.0,
    }

    text = "\n".join(caplog.messages)
    assert "successful cache miss (n=1): semantic 22.0s, cache step 2.0s (restore 0.0s, save 2.0s, total 24.0s)" in text
    assert "successful cache hit (n=1): semantic 21.0s, cache step 2.0s (restore 2.0s, save 0.0s, total 23.0s)" in text
    assert "cache net vs uncached semantic: -1.0s (semantic saved +1.0s, hit cache step 2.0s)" in text


def test_runs_without_cache_step_report_none_and_require_flags_enforce_order(monkeypatch):
    runs = [{"id": 200, "event": "push", "run_attempt": 1}]
    jobs = {
        (200, 1): {
            "jobs": [
                {
                    "conclusion": "success",
                    "steps": [_step("Run semantic tests", 0, 14)],
                }
            ]
        }
    }
    _mock_gh(monkeypatch, runs=runs, jobs_by_attempt=jobs, logs_by_attempt={})

    rows = timing.attempts("def456", "push")
    assert rows == [
        {
            "run": 200,
            "attempt": 1,
            "event": "push",
            "conclusion": "success",
            "semantic_step": "success",
            "semantic_seconds": 14.0,
            "cache": "none",
            "cache_seconds": None,
            "cache_restore_seconds": None,
            "cache_save_seconds": None,
        }
    ]
    assert timing.main(["--sha", "def456", "--require-success"]) == 0
    assert timing.main(["--sha", "def456", "--require-miss-and-hit"]) == 1


DURATIONS_LOG = """\
test\tUNKNOWN STEP\t2026-11-30T00:17:16.0Z ============================== slowest durations ===============================
test\tUNKNOWN STEP\t2026-11-30T00:17:16.1Z 0.50s call     tests/test_other.py::test_main_suite_is_ignored
test\tUNKNOWN STEP\t2026-11-30T00:17:16.2Z 745 passed, 5 skipped in 114.57s (0:01:54)
test\tUNKNOWN STEP\t2026-11-30T00:18:12.4Z ============================== slowest durations ===============================
test\tUNKNOWN STEP\t2026-11-30T00:18:12.4Z 19.52s call     tests/test_benchmark_semantic_model.py::test_cli
test\tUNKNOWN STEP\t2026-11-30T00:18:12.4Z 4.21s setup    tests/test_benchmark_semantic_model.py::test_cli
test\tUNKNOWN STEP\t2026-11-30T00:18:12.4Z 0.41s setup    tests/test_semantic_search.py::test_hybrid
test\tUNKNOWN STEP\t2026-11-30T00:18:12.4Z 0.40s call     tests/test_semantic_search.py::test_hybrid
test\tUNKNOWN STEP\t2026-11-30T00:18:12.4Z 0.10s teardown tests/test_semantic_search.py::test_hybrid
test\tUNKNOWN STEP\t2026-11-30T00:18:12.4Z ============================== 2 passed in 28.86s ==============================
test\tUNKNOWN STEP\t2026-11-30T00:18:12.5Z 9.99s call     tests/test_after.py::test_not_in_table
"""


def test_durations_split_last_table_into_model_setup_and_test_call():
    d = timing.pytest_durations(DURATIONS_LOG)
    assert d == {
        "tests": 2,
        "setup_seconds": 4.62,
        "call_seconds": 19.92,
        "teardown_seconds": 0.1,
        "total_seconds": 24.54,
        "slowest_setup_seconds": 4.21,
        "slowest_setup_test": "tests/test_benchmark_semantic_model.py::test_cli",
    }
    assert timing.pytest_durations("no table here\n") is None


def test_durations_flag_reports_and_requires_the_table(monkeypatch, caplog):
    runs = [{"id": 300, "event": "push", "run_attempt": 1}, {"id": 301, "event": "schedule", "run_attempt": 1}]
    job = {"jobs": [{"conclusion": "success", "steps": [_step("Run semantic tests", 0, 29)]}]}
    jobs = {(300, 1): job, (301, 1): job}
    _mock_gh(monkeypatch, runs=runs, jobs_by_attempt=jobs, logs_by_attempt={(300, 1): DURATIONS_LOG, (301, 1): ""})

    with caplog.at_level(logging.INFO, logger="ci_semantic_timing"):
        assert timing.main(["--sha", "abc", "--require-success", "--require-durations"]) == 0
    text = "\n".join(caplog.messages)
    assert (
        "run 300 attempt 1 durations (2 tests): model setup 4.62s (slowest 4.21s "
        "tests/test_benchmark_semantic_model.py::test_cli), test call 19.92s, teardown 0.1s"
    ) in text
    assert "run 301 attempt 1: no pytest slowest durations table in the log" in text

    _mock_gh(monkeypatch, runs=runs[1:], jobs_by_attempt=jobs, logs_by_attempt={(301, 1): ""})
    assert timing.main(["--sha", "abc", "--require-durations"]) == 1


def _durations_log(call: float) -> str:
    return DURATIONS_LOG.replace("19.52s call", f"{call - 0.4:.2f}s call")


def test_max_call_seconds_gates_the_median_of_successful_runs(monkeypatch, caplog):
    runs = [{"id": 400, "event": "pull_request", "run_attempt": 3}]
    job = {"jobs": [{"conclusion": "success", "steps": [_step("Run semantic tests", 0, 29)]}]}
    jobs = {(400, n): job for n in (1, 2, 3)}
    logs = {(400, 1): _durations_log(9.5), (400, 2): _durations_log(17.1), (400, 3): _durations_log(16.0)}
    _mock_gh(monkeypatch, runs=runs, jobs_by_attempt=jobs, logs_by_attempt=logs)

    with caplog.at_level(logging.INFO, logger="ci_semantic_timing"):
        assert timing.main(["--sha", "abc", "--max-call-seconds", "12"]) == 1
    assert "median test call over budget: 16.0s > 12.00s" in caplog.messages
    assert timing.main(["--sha", "abc", "--max-call-seconds", "16"]) == 0

    _mock_gh(monkeypatch, runs=runs, jobs_by_attempt=jobs, logs_by_attempt={k: "" for k in logs})
    assert timing.main(["--sha", "abc", "--max-call-seconds", "20"]) == 1


def test_max_call_and_baseline_sha_compare_medians(monkeypatch, caplog):
    job = {"jobs": [{"conclusion": "success", "steps": [_step("Run semantic tests", 0, 29)]}]}
    by_sha = {
        "new": ([{"id": 500, "event": "pull_request", "run_attempt": 2}], {(500, 1): _durations_log(15.0), (500, 2): _durations_log(17.0)}),
        "old": ([{"id": 600, "event": "pull_request", "run_attempt": 1}], {(600, 1): _durations_log(24.4)}),
    }

    def fake_gh(*args: str) -> str:
        if args[:2] == ("repo", "view"):
            return "owner/repo\n"
        if args[0] == "api" and "head_sha=" in args[1]:
            sha = args[1].split("head_sha=")[1].split("&")[0]
            return json.dumps({"workflow_runs": by_sha[sha][0]})
        if args[0] == "api":
            return json.dumps(job)
        run, attempt = int(args[2]), int(args[4])
        return next(logs[(run, attempt)] for _, logs in by_sha.values() if (run, attempt) in logs)

    monkeypatch.setattr(timing, "gh", fake_gh)
    with caplog.at_level(logging.INFO, logger="ci_semantic_timing"):
        assert timing.main(["--sha", "new", "--baseline-sha", "old"]) == 0
    assert "median test call 16.0s vs baseline 24.4s (-8.40s)" in caplog.messages
    assert timing.main(["--sha", "old", "--baseline-sha", "new"]) == 1


def test_phase_setup_gates_the_model_setup_median_against_the_baseline(monkeypatch, caplog):
    job = {"jobs": [{"conclusion": "success", "steps": [_step("Run semantic tests", 0, 29)]}]}

    def setup_log(slow_setup: float) -> str:  # summed setup = slow_setup + 0.41s
        return DURATIONS_LOG.replace("4.21s setup", f"{slow_setup:.2f}s setup")

    by_sha = {
        "new": ([{"id": 700, "event": "pull_request", "run_attempt": 3}],
                {(700, 1): setup_log(1.2), (700, 2): setup_log(0.9), (700, 3): setup_log(4.0)}),
        "old": ([{"id": 800, "event": "pull_request", "run_attempt": 1}], {(800, 1): setup_log(4.0)}),
    }

    def fake_gh(*args: str) -> str:
        if args[:2] == ("repo", "view"):
            return "owner/repo\n"
        if args[0] == "api" and "head_sha=" in args[1]:
            sha = args[1].split("head_sha=")[1].split("&")[0]
            return json.dumps({"workflow_runs": by_sha[sha][0]})
        if args[0] == "api":
            return json.dumps(job)
        run, attempt = int(args[2]), int(args[4])
        return next(logs[(run, attempt)] for _, logs in by_sha.values() if (run, attempt) in logs)

    monkeypatch.setattr(timing, "gh", fake_gh)
    with caplog.at_level(logging.INFO, logger="ci_semantic_timing"):
        assert timing.main(["--sha", "new", "--phase", "setup", "--baseline-sha", "old"]) == 0
    assert "median model setup 1.61s vs baseline 4.41s (-2.80s)" in caplog.messages
    assert timing.main(["--sha", "old", "--phase", "setup", "--baseline-sha", "new"]) == 1
    assert "median model setup is not below the baseline" in caplog.messages
    assert timing.main(["--sha", "new", "--phase", "setup", "--max-call-seconds", "1.5"]) == 1
    assert "median model setup over budget: 1.61s > 1.50s" in caplog.messages
    # The default phase still gates the call median (19.52s - 0.4s + 0.40s in every log).
    assert timing.main(["--sha", "new", "--baseline-sha", "old"]) == 1


def test_min_runs_fails_until_enough_successful_runs_back_the_median(monkeypatch, caplog):
    ok_job = {"jobs": [{"conclusion": "success", "steps": [_step("Run semantic tests", 0, 29)]}]}
    bad_job = {"jobs": [{"conclusion": "failure", "steps": [_step("Run semantic tests", 0, 29, "failure")]}]}
    runs = [{"id": 900, "event": "pull_request", "run_attempt": 3}]
    jobs = {(900, 1): ok_job, (900, 2): bad_job, (900, 3): ok_job}
    logs = {k: _durations_log(15.0) for k in jobs}
    _mock_gh(monkeypatch, runs=runs, jobs_by_attempt=jobs, logs_by_attempt=logs)

    with caplog.at_level(logging.INFO, logger="ci_semantic_timing"):
        assert timing.main(["--sha", "abc", "--require-success", "--min-runs", "3"]) == 1
    assert "only 2 successful runs, need at least 3" in caplog.messages
    assert timing.main(["--sha", "abc", "--require-success", "--min-runs", "2"]) == 0

    jobs[(900, 2)] = ok_job
    assert timing.main(["--sha", "abc", "--phase", "setup", "--max-call-seconds", "60", "--min-runs", "3"]) == 0
    logs[(900, 3)] = ""  # a run without a durations table does not count toward the median
    assert timing.main(["--sha", "abc", "--phase", "setup", "--max-call-seconds", "60", "--min-runs", "3"]) == 1


def test_phase_total_gates_setup_plus_call(monkeypatch, caplog):
    job = {"jobs": [{"conclusion": "success", "steps": [_step("Run semantic tests", 0, 29)]}]}
    runs = [{"id": 950, "event": "pull_request", "run_attempt": 1}]
    _mock_gh(monkeypatch, runs=runs, jobs_by_attempt={(950, 1): job}, logs_by_attempt={(950, 1): _durations_log(15.0)})
    d = timing.pytest_durations(_durations_log(15.0))
    assert d["total_seconds"] == round(d["setup_seconds"] + d["call_seconds"], 2)
    with caplog.at_level(logging.INFO, logger="ci_semantic_timing"):
        assert timing.main(["--sha", "abc", "--phase", "total", "--max-seconds", str(d["total_seconds"] - 0.1)]) == 1
    assert f"median setup and call over budget: {d['total_seconds']}s > {d['total_seconds'] - 0.1:.2f}s" in caplog.messages
    assert timing.main(["--sha", "abc", "--phase", "total", "--max-seconds", str(d["total_seconds"])]) == 0


MODEL_TIMING_LOG = """\
test\tRun semantic tests\t2026-12-01T05:06:27.1Z ============================ semantic model timing =============================
test\tRun semantic tests\t2026-12-01T05:06:27.2Z semantic-timing prefetch setup tests/test_benchmark_semantic_model.py::test_cli download=5.10
test\tRun semantic tests\t2026-12-01T05:06:27.3Z semantic-timing model_load setup tests/test_benchmark_semantic_model.py::test_cli download_wait=0.40 files=0.01 tokenizer=0.12 onnx_session=0.45 total=0.98
test\tRun semantic tests\t2026-12-01T05:06:27.4Z semantic-timing call call tests/test_benchmark_semantic_model.py::test_cli wall=6.99 cpu=9.80 threads=1
test\tRun semantic tests\t2026-12-01T05:06:27.5Z semantic-timing embed call tests/test_benchmark_semantic_model.py::test_cli calls=36 texts=338 seconds=3.20 first=0.02
"""


def test_model_timing_lines_are_parsed_and_reported_per_run(monkeypatch, caplog):
    rows = timing.model_timing(MODEL_TIMING_LOG)
    assert [(r["kind"], r["phase"], r["test"]) for r in rows] == [
        ("prefetch", "setup", "test_cli"), ("model_load", "setup", "test_cli"),
        ("call", "call", "test_cli"), ("embed", "call", "test_cli"),
    ]
    assert rows[1]["values"] == {"download_wait": 0.4, "files": 0.01, "tokenizer": 0.12, "onnx_session": 0.45, "total": 0.98}
    assert timing.model_timing("no timing here\n") == []

    runs = [{"id": 500, "event": "pull_request", "run_attempt": 1}]
    job = {"jobs": [{"conclusion": "success", "steps": [_step("Run semantic tests", 0, 29)]}]}
    _mock_gh(monkeypatch, runs=runs, jobs_by_attempt={(500, 1): job},
             logs_by_attempt={(500, 1): DURATIONS_LOG + MODEL_TIMING_LOG})
    with caplog.at_level(logging.INFO, logger="ci_semantic_timing"):
        assert timing.main(["--sha", "abc", "--require-durations"]) == 0
    text = "\n".join(caplog.messages)
    assert ("run 500 attempt 1 model timing: model_load in setup test_cli "
            "download_wait=0.4s files=0.01s tokenizer=0.12s onnx_session=0.45s total=0.98s") in text
    assert "run 500 attempt 1 model timing: embed in call test_cli calls=36 texts=338 seconds=3.2s first=0.02s" in text
    assert "run 500 attempt 1 model timing: call in call test_cli wall=6.99s cpu=9.8s threads=1" in text


def test_vector_cache_step_is_reported_and_added_to_the_gated_seconds(monkeypatch, caplog):
    def job(restore: int, save: int) -> dict:
        steps = [
            _step(timing.VECTOR_CACHE_STEP, 0, restore),
            _step("Run semantic tests", 5, 20),
            _step(timing.POST_VECTOR_CACHE_STEP, 30, 30 + save),
        ]
        return {"jobs": [{"conclusion": "success", "steps": steps}]}

    key = f"{timing.VECTOR_CACHE_KEY}Linux-abc-def"
    by_sha = {
        "new": (
            [{"id": 900, "event": "pull_request", "run_attempt": 3}],
            {(900, 1): job(0, 2), (900, 2): job(1, 0), (900, 3): job(1, 0)},
            {
                (900, 1): _durations_log(15.0) + f"Cache not found for input keys: {key}, {timing.VECTOR_CACHE_KEY}Linux-abc-\n",
                (900, 2): _durations_log(12.0) + f"Cache hit for: {key}\nCache restored from key: {key}\n",
                (900, 3): _durations_log(11.0) + f"Cache hit for restore-key: {timing.VECTOR_CACHE_KEY}Linux-abc-old\n",
            },
        ),
        "old": (
            [{"id": 901, "event": "pull_request", "run_attempt": 1}],
            {(901, 1): {"jobs": [{"conclusion": "success", "steps": [_step("Run semantic tests", 5, 20)]}]}},
            {(901, 1): _durations_log(12.5)},
        ),
    }

    def fake_gh(*args: str) -> str:
        if args[:2] == ("repo", "view"):
            return "owner/repo\n"
        if args[0] == "api" and "head_sha=" in args[1]:
            return json.dumps({"workflow_runs": by_sha[args[1].split("head_sha=")[1].split("&")[0]][0]})
        if args[0] == "api":
            parts = args[1].split("/")
            where = (int(parts[parts.index("runs") + 1]), int(parts[parts.index("attempts") + 1]))
            return json.dumps(next(jobs[where] for _, jobs, _ in by_sha.values() if where in jobs))
        where = (int(args[2]), int(args[4]))
        return next(logs[where] for _, _, logs in by_sha.values() if where in logs)

    monkeypatch.setattr(timing, "gh", fake_gh)
    rows = timing.attempts("new", "pull_request", durations=True)
    assert [(r["vector_cache"], r["vector_cache_restore_seconds"], r["vector_cache_save_seconds"]) for r in rows] == [
        ("miss", 0.0, 2.0), ("hit", 1.0, 0.0), ("hit", 1.0, 0.0),
    ]
    assert [timing.cache_step_seconds(r) for r in rows] == [2.0, 1.0, 1.0]
    assert "vector_cache" not in timing.attempts("old", "pull_request", durations=True)[0]

    # Tests alone: median 12.0s beats the baseline 12.5s. With the cache steps on top it is 13.0s and loses.
    with caplog.at_level(logging.INFO, logger="ci_semantic_timing"):
        assert timing.main(["--sha", "new", "--baseline-sha", "old", "--min-runs", "3"]) == 0
        assert timing.main(["--sha", "new", "--baseline-sha", "old", "--min-runs", "3", "--add-cache-steps"]) == 1
    assert "run 900 attempt 1 vector cache miss: restore 0.0s, save 2.0s" in caplog.messages
    assert "run 900 attempt 3 vector cache hit: restore 1.0s, save 0.0s" in caplog.messages
    assert "median test call 12.0s vs baseline 12.5s (-0.50s)" in caplog.messages
    assert "median test call plus cache steps 13.0s vs baseline 12.5s (+0.50s)" in caplog.messages
    assert "median test call plus cache steps is not below the baseline" in caplog.messages


def test_log_step_seconds_reads_a_step_duration_below_the_api_whole_second(monkeypatch):
    log = "\n".join([
        "test\tInstall semantic extra\t2026-12-01T06:47:58.1000000Z done",
        f"test\t{timing.VECTOR_CACHE_STEP}\t\ufeff2026-12-01T06:47:58.9905325Z ##[group]Run actions/cache@v6",
        "lint\tCheck action runtimes\t2026-12-01T06:47:59.2000000Z another job's line in between",
        f"test\t{timing.VECTOR_CACHE_STEP}\t2026-12-01T06:47:59.7877742Z Cache restored from key: {timing.VECTOR_CACHE_KEY}x",
        "test\tRun semantic tests\t\ufeff2026-12-01T06:47:59.8405325Z ##[group]Run uv run pytest",
        "test\tRun semantic tests\t2026-12-01T06:48:09.5000000Z 19 passed",
        f"test\t{timing.POST_VECTOR_CACHE_STEP}\t\ufeff2026-12-01T06:48:09.5749260Z Post job cleanup.",
        f"test\t{timing.POST_VECTOR_CACHE_STEP}\t2026-12-01T06:48:09.8249260Z Cache hit occurred on the primary key",
    ])
    assert timing.log_step_seconds(log, timing.VECTOR_CACHE_STEP) == 0.85
    assert timing.log_step_seconds(log, timing.POST_VECTOR_CACHE_STEP) == 0.25  # the job's last step
    assert timing.log_step_seconds(log, "Cache fastembed model") is None

    steps = [_step(timing.VECTOR_CACHE_STEP, 8, 9), _step("Run semantic tests", 9, 19), _step(timing.POST_VECTOR_CACHE_STEP, 19, 19)]
    _mock_gh(
        monkeypatch,
        runs=[{"id": 910, "event": "pull_request", "run_attempt": 1}],
        jobs_by_attempt={(910, 1): {"jobs": [{"conclusion": "success", "steps": steps}]}},
        logs_by_attempt={(910, 1): log},
    )
    row = timing.attempts("abc", None)[0]
    assert (row["vector_cache"], row["vector_cache_restore_seconds"], row["vector_cache_save_seconds"]) == ("hit", 0.85, 0.25)
    assert timing.cache_step_seconds(row) == 1.1


def test_max_hit_embedded_gates_the_kept_lines_of_exact_vector_cache_hits(monkeypatch, caplog):
    # AOM-130: a run that restored the exact key must re-embed no documents of the kept index.
    key = f"{timing.VECTOR_CACHE_KEY}Linux-abc-def"
    test = "tests/test_benchmark_semantic_model.py::test_default_model"

    def kept(embedded: int, step: str = timing.SEMANTIC_STEP) -> str:
        line = f"semantic-timing kept teardown {test} reused={105 - embedded} embedded={embedded}"
        return f"test\t{step}\t2026-12-01T07:03:40.1Z {line}\n"

    # The main pytest step's unit test prints a kept line from a hash embedder: it is not gated.
    unit = kept(95, "Run uv run pytest -q")

    job = {"jobs": [{"conclusion": "success", "steps": [_step(timing.VECTOR_CACHE_STEP, 0, 1), _step("Run semantic tests", 5, 20)]}]}
    partial = _durations_log(12.0) + f"Cache hit for restore-key: {timing.VECTOR_CACHE_KEY}Linux-abc-old\n"
    exact = _durations_log(11.0) + f"Cache hit for: {key}\nCache restored from key: {key}\n"

    def check(logs: dict[tuple[int, int], str]) -> int:
        runs = [{"id": 990, "event": "pull_request", "run_attempt": len(logs)}]
        _mock_gh(monkeypatch, runs=runs, jobs_by_attempt={k: job for k in logs}, logs_by_attempt=logs)
        return timing.main(["--sha", "abc", "--max-hit-embedded", "0"])

    assert timing.exact_cache_hit(exact, timing.VECTOR_CACHE_KEY) and not timing.exact_cache_hit(partial, timing.VECTOR_CACHE_KEY)
    with caplog.at_level(logging.INFO, logger="ci_semantic_timing"):
        # The first run restored only a restore key and embedded: only exact hits are gated.
        assert check({(990, 1): unit + partial + kept(105), (990, 2): unit + exact + kept(0)}) == 0
        assert "run 990 attempt 2 vector cache hit: restore 1.0s, save 0.0s (exact key)" in caplog.messages
        assert "run 990 attempt 2 model timing: kept in teardown test_default_model reused=105 embedded=0" in caplog.messages
        assert check({(990, 1): partial + kept(105)}) == 1
        assert "no successful run restored the exact vector cache key" in caplog.messages
        assert check({(990, 1): exact + kept(3)}) == 1
        assert "run 990 attempt 1: test_default_model embedded 3 documents (> 0)" in caplog.messages
        assert check({(990, 1): unit + exact}) == 1
        assert "run 990 attempt 1: no kept vectors line in the log" in caplog.messages
