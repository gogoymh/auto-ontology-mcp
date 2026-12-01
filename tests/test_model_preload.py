"""FastEmbedder.preload loads the model in the background and _model() reuses it."""

from __future__ import annotations

import threading
import time

import pytest

from auto_ontology_mcp import semantic


class _Gate:
    """A fake fastembed module whose TextEmbedding blocks until released."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.created: list[str] = []
        gate = self

        class TextEmbedding:
            def __init__(self, model_name: str, cache_dir: str | None = None) -> None:
                gate.release.wait(5)
                gate.created.append(threading.current_thread().name)

        self.TextEmbedding = TextEmbedding


@pytest.fixture()
def fake(monkeypatch):
    gate = _Gate()
    monkeypatch.setattr(semantic, "_MODEL_CACHE", {})
    monkeypatch.setattr(semantic, "_PRELOADS", {})
    monkeypatch.setattr(semantic.importlib, "import_module", lambda name: gate)
    yield gate
    gate.release.set()


def test_preload_runs_in_background_and_model_waits_for_it(fake):
    emb = semantic.FastEmbedder("test/preload")
    thread = emb.preload()
    assert thread is not None and thread.is_alive()
    assert emb.preload() is thread  # a second call does not start another load
    threading.Timer(0.05, fake.release.set).start()
    model = emb._model()
    assert fake.created == ["fastembed-preload"]  # loaded once, by the preload thread
    assert semantic.FastEmbedder("test/preload")._model() is model
    assert emb.preload() is None  # already cached


def test_failed_preload_falls_back_to_a_foreground_load(fake, monkeypatch):
    calls: list[int] = []

    class Boom:
        class TextEmbedding:
            def __init__(self, **kw) -> None:
                calls.append(1)
                if len(calls) == 1:
                    raise RuntimeError("network down")

    monkeypatch.setattr(semantic.importlib, "import_module", lambda name: Boom)
    emb = semantic.FastEmbedder("test/boom")
    emb.preload().join(5)
    assert emb._model() is not None and len(calls) == 2


def test_patched_cache_during_preload_neither_waits_nor_steals_the_model(fake, monkeypatch):
    real_cache = semantic._MODEL_CACHE
    emb = semantic.FastEmbedder("test/isolated")
    thread = emb.preload()

    # Another test swaps the cache and import while the preload still runs.
    other = _Gate()
    other.release.set()
    monkeypatch.setattr(semantic, "_MODEL_CACHE", {})
    monkeypatch.setattr(semantic.importlib, "import_module", lambda name: other)
    started = time.perf_counter()
    semantic.FastEmbedder("test/isolated")._model()
    assert time.perf_counter() - started < 1.0 and thread.is_alive()
    assert other.created == [threading.current_thread().name]

    fake.release.set()
    thread.join(5)
    assert ("test/isolated", None) in real_cache and fake.created == ["fastembed-preload"]
