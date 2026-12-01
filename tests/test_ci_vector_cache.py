"""CI keeps the semantic benchmark's document vectors between runs and hands the file to the CLI test (AOM-129)."""

from __future__ import annotations

import importlib.util
import inspect
import logging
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


def _runner():
    spec = importlib.util.spec_from_file_location("run_benchmark_vector_cache", bench_semantic.SCRIPT_PATH)
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    return runner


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
    # The second model test's documents come from the demo Terms in conftest and the test itself
    # (AOM-130): an edit there must change the key, or the new file is never saved.
    for source in ("tests/conftest.py", "tests/test_benchmark_semantic_model.py", "src/auto_ontology_mcp/demo*.py"):
        assert f"'{source}'" in key[len(restore):], source


def test_cli_test_hands_the_file_from_the_environment_to_the_benchmark(monkeypatch, tmp_path):
    assert budget.VECTORS_ENV == bench_semantic.VECTORS_ENV
    monkeypatch.delenv(bench_semantic.VECTORS_ENV, raising=False)
    assert bench_semantic.kept_vector_args() == []
    kept = tmp_path / "vectors.sqlite"
    monkeypatch.setenv(bench_semantic.VECTORS_ENV, str(kept))
    assert bench_semantic.kept_vector_args() == ["--semantic-vectors", str(kept)]

    runner = _runner()
    calls: list[dict] = []
    monkeypatch.setattr(runner, "run_benchmark", lambda *a, **k: {})
    monkeypatch.setattr(runner, "run_semantic_benchmark", lambda *a, **k: calls.append(k) or {})
    base = ["--semantic", "--format", "json", "--output", str(tmp_path / "out.json")]
    assert runner.main([*base, *bench_semantic.kept_vector_args()]) == 0
    assert runner.main(base) == 0
    assert [c["vectors"] for c in calls] == [kept, None]


def test_second_model_test_keeps_its_vectors_next_to_the_benchmark_file(modeled, monkeypatch, tmp_path, caplog):
    # The real test asks for the fixture that wraps its index (AOM-130).
    assert "_kept_modeled_vectors" in inspect.signature(
        bench_semantic.test_default_model_saves_missed_korean_compound_from_the_translated_search).parameters
    runner = _runner()
    stub = runner.HashEmbedder()
    modeled.vectors._embedder = stub

    monkeypatch.delenv(bench_semantic.VECTORS_ENV, raising=False)
    assert bench_semantic.keep_document_vectors(modeled, bench_semantic.MODELED_VECTORS_FILE, runner) is None
    assert modeled.vectors._embedder is stub  # nothing wrapped, nothing written

    bench = tmp_path / "cache" / "benchmark.sqlite"
    monkeypatch.setenv(bench_semantic.VECTORS_ENV, str(bench))
    kept = bench_semantic.keep_document_vectors(modeled, bench_semantic.MODELED_VECTORS_FILE, runner)
    assert modeled.vectors._embedder is kept and kept.path == bench.with_name(bench_semantic.MODELED_VECTORS_FILE)
    assert kept.path.name != bench.name
    modeled.search_ontology("주문 상태")
    with caplog.at_level(logging.INFO, logger="auto_ontology_mcp.semantic"):
        bench_semantic.save_kept_vectors(kept)
    assert kept.embedded > 50 and kept.reused == 0
    assert sorted(p.name for p in bench.parent.iterdir()) == [bench_semantic.MODELED_VECTORS_FILE]
    timing_records = [getattr(r, "semantic_timing", None) for r in caplog.records]
    assert ("kept", {"reused": 0, "embedded": kept.embedded}) in timing_records

    # The next run reads every document vector back from the file.
    again = runner.KeptVectors(runner.HashEmbedder(), kept.path)
    assert len(again._kept) == kept.embedded
