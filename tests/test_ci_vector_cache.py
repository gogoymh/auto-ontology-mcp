"""CI keeps the semantic benchmark's document vectors between runs and hands the file to the CLI test (AOM-129)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path, PurePosixPath

import yaml

import test_benchmark_semantic_model as bench_semantic

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import ci_semantic_timing as timing  # noqa: E402
import semantic_call_budget as budget  # noqa: E402


def _steps() -> list[dict]:
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    return workflow["jobs"]["test"]["steps"]


def test_ci_restores_the_vector_file_right_before_the_semantic_tests():
    steps = _steps()
    sem = next(i for i, s in enumerate(steps) if "test_benchmark_semantic_model.py" in s.get("run", ""))
    cache = steps[sem - 1]
    assert cache["name"] == timing.VECTOR_CACHE_STEP and cache["uses"].startswith("actions/cache@")

    kept = PurePosixPath(steps[sem]["env"][bench_semantic.VECTORS_ENV])
    assert kept.suffix == ".sqlite"  # *.sqlite is git-ignored
    assert cache["with"]["path"] == str(kept.parent)

    # Another fastembed or onnxruntime (a new uv.lock) may embed differently: its key shares no prefix
    # with the old one, so nothing is restored. An edited corpus restores the last file and saves anew.
    key, restore = cache["with"]["key"], cache["with"]["restore-keys"]
    assert restore.startswith(timing.VECTOR_CACHE_KEY) and restore.endswith("${{ hashFiles('uv.lock') }}-")
    assert key.startswith(restore) and "benchmarks/tasks.json" in key[len(restore):]


def test_cli_test_hands_the_file_from_the_environment_to_the_benchmark(monkeypatch, tmp_path):
    assert budget.VECTORS_ENV == bench_semantic.VECTORS_ENV
    monkeypatch.delenv(bench_semantic.VECTORS_ENV, raising=False)
    assert bench_semantic.kept_vector_args() == []
    kept = tmp_path / "vectors.sqlite"
    monkeypatch.setenv(bench_semantic.VECTORS_ENV, str(kept))
    assert bench_semantic.kept_vector_args() == ["--semantic-vectors", str(kept)]

    spec = importlib.util.spec_from_file_location("run_benchmark_vector_cache", bench_semantic.SCRIPT_PATH)
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    calls: list[dict] = []
    monkeypatch.setattr(runner, "run_benchmark", lambda *a, **k: {})
    monkeypatch.setattr(runner, "run_semantic_benchmark", lambda *a, **k: calls.append(k) or {})
    base = ["--semantic", "--format", "json", "--output", str(tmp_path / "out.json")]
    assert runner.main([*base, *bench_semantic.kept_vector_args()]) == 0
    assert runner.main(base) == 0
    assert [c["vectors"] for c in calls] == [kept, None]
