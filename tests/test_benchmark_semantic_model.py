"""End-to-end semantic benchmark with the real local model (needs the `semantic` extra)."""

from __future__ import annotations

import importlib.util
import json
import os
import threading
from pathlib import Path

import pytest

from auto_ontology_mcp.config import Settings
from auto_ontology_mcp.semantic import FastEmbedder, resolve_model_name, semantic_dependencies_available

from strict_skip import REQUIRE_SEMANTIC_ENV, skip_unless_required

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "benchmarks" / "run_benchmark.py"


# CI restores this file from a cache step before the semantic tests (AOM-129).
VECTORS_ENV = "AO_SEMANTIC_VECTORS"


def kept_vector_args() -> list[str]:
    """The CLI option that keeps the benchmark's document vectors in the file VECTORS_ENV names.

    A test session embeds those 300 texts once, in this test, right after the model download: no
    other work can overlap it. Kept between runs, only texts whose content changed are embedded.
    """
    path = os.environ.get(VECTORS_ENV)
    return ["--semantic-vectors", path] if path else []


def require_semantic_extra() -> None:
    if not semantic_dependencies_available():
        skip_unless_required("semantic extra not installed", REQUIRE_SEMANTIC_ENV)


def _load_runner():
    spec = importlib.util.spec_from_file_location("run_benchmark_semantic_model", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _forbid_reload(monkeypatch) -> None:
    import fastembed

    monkeypatch.setattr(
        fastembed.TextEmbedding,
        "__init__",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("TextEmbedding reloaded instead of reusing session model")),
    )


@pytest.fixture()
def _share_session_model(semantic_model, monkeypatch):
    _forbid_reload(monkeypatch)
    return semantic_model


@pytest.fixture()
def session_embedder() -> FastEmbedder:
    """The session's model wrapper, not loaded yet: the first embed loads it (or reuses the cache)."""
    require_semantic_extra()
    cfg = Settings.from_env()
    return FastEmbedder(resolve_model_name(cfg.embedding_model), cache_dir=cfg.embedding_cache_dir)


def test_cli_semantic_flag_measures_recall_gain_and_latency(tmp_path: Path, capsys, monkeypatch, session_embedder):
    # The CLI scores the model-free lexical mode first, so the model is not loaded in setup: it loads
    # in a background thread (after the download started at session start) while the single-threaded
    # lexical mode runs, and the hybrid mode takes it from the session cache that semantic_model then
    # returns (AOM-127).
    # Only the semantic_search block is asserted here, so the CLI skips the lexical core suite
    # (tests/test_benchmark.py runs it) and the Korean check_answerable phrases
    # (tests/test_benchmark_answerable.py scores them): both cost model time without checking anything.
    import fastembed

    real_init, loads = fastembed.TextEmbedding.__init__, []

    def counting_init(self, *args, **kwargs):
        if threading.current_thread() is threading.main_thread():  # not the background download
            loads.append(kwargs.get("model_name"))
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(fastembed.TextEmbedding, "__init__", counting_init)
    out_file = tmp_path / "semantic.json"
    runner = _load_runner()
    monkeypatch.setattr(runner, "run_benchmark", lambda *a, **k: {"skipped": "lexical suite"})
    spec = json.loads(runner.DEFAULT_TASKS_PATH.read_text(encoding="utf-8"))
    spec.pop("answerable_semantic", None)
    tasks = tmp_path / "tasks.json"
    tasks.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    session_embedder.preload()
    rc = runner.main(
        ["--semantic", "--tasks", str(tasks), "--iterations", "1", "--warmup", "0", "--repeats", "1",
         "--output", str(out_file), "--format", "json", *kept_vector_args()]
    )
    captured = capsys.readouterr()
    assert rc == 0, captured.err

    # The model loaded off the main thread into the session cache: the CLI did not load it again.
    assert loads == [], loads
    _forbid_reload(monkeypatch)
    assert session_embedder._model() is not None

    sem = json.loads(out_file.read_text(encoding="utf-8"))["semantic_search"]
    lex, hyb = sem["modes"]["lexical"], sem["modes"]["hybrid"]
    assert sem["tasks_total"] == len(spec["semantic_search"]) == hyb["total"] == lex["total"]
    assert hyb["recall_at_3"] > lex["recall_at_3"]
    assert hyb["recall_by_group"]["cross_lingual"] >= 0.5 > lex["recall_by_group"]["cross_lingual"]
    assert hyb["negative_precision"] == 1.0 and not sem["delta"]["lost"]
    assert hyb["latency_ms"]["p50"] > 0 and lex["latency_ms"]["p50"] > 0 and sem["delta"]["p50_ratio"] > 0
    if kept_vector_args():
        assert Path(os.environ[VECTORS_ENV]).is_file() and sum(hyb["kept_vectors"].values()) > 100


def test_default_model_saves_missed_korean_compound_from_the_translated_search(modeled, _share_session_model):
    semantic_model = _share_session_model
    # MiniLM puts "주문 상태" at 0.31 from "Order Status": the hybrid search misses it, the
    # translated search offers the update_term call, and after it the phrase finds the column.
    assert modeled.vectors.min_similarity == 0.50
    miss = modeled.search_ontology("주문 상태")
    assert modeled.vectors._get_embedder()._model() is semantic_model
    assert miss["search_mode"] == "hybrid"
    assert "Order › Order Status" not in [h["name"] for h in miss["hits"][:3]]
    learn = modeled.search_ontology("order status")["learn"]
    assert learn["phrase"] == "주문 상태"
    call = next(c["update_term"] for c in learn["candidates"] if c["name"] == "Order › Order Status")
    modeled.update_term(**call)
    assert modeled.search_ontology("주문 상태")["hits"][0]["name"] == "Order › Order Status"
    # An unrelated miss is not offered as a synonym of the next hit.
    modeled.search_ontology("astrophysics telescope")
    assert "learn" not in modeled.search_ontology("order date")
