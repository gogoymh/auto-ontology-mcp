"""FastEmbedder.prefetch downloads the model in the background; _model() waits, then loads it."""

from __future__ import annotations

import threading
import time

import pytest

from auto_ontology_mcp import semantic


class _Gate:
    """A fake fastembed module whose lazy (download-only) TextEmbedding blocks until released."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.created: list[tuple[str, bool]] = []
        gate = self

        class TextEmbedding:
            def __init__(self, model_name: str, cache_dir: str | None = None, lazy_load: bool = False) -> None:
                if lazy_load:
                    gate.release.wait(5)
                gate.created.append((threading.current_thread().name, lazy_load))

        self.TextEmbedding = TextEmbedding


@pytest.fixture()
def fake(monkeypatch):
    gate = _Gate()
    monkeypatch.setattr(semantic, "_MODEL_CACHE", {})
    monkeypatch.setattr(semantic, "_PRELOADS", {})
    monkeypatch.setattr(semantic.importlib, "import_module", lambda name: gate)
    yield gate
    gate.release.set()


def test_prefetch_downloads_in_background_and_model_waits_then_loads_on_its_thread(fake):
    emb = semantic.FastEmbedder("test/preload")
    thread = emb.prefetch()
    assert thread is not None and thread.is_alive()
    assert emb.prefetch() is thread  # a second call does not start another download
    threading.Timer(0.05, fake.release.set).start()
    model = emb._model()
    me = threading.current_thread().name
    # Download only in the background; tokenizer and ONNX session load after it, on the caller.
    assert fake.created == [("fastembed-prefetch", True), (me, False)]
    assert semantic.FastEmbedder("test/preload")._model() is model
    assert emb.prefetch() is None  # already cached


def test_failed_prefetch_falls_back_to_a_foreground_load(fake, monkeypatch):
    calls: list[bool] = []

    class Boom:
        class TextEmbedding:
            def __init__(self, lazy_load: bool = False, **kw) -> None:
                calls.append(lazy_load)
                if lazy_load:
                    raise RuntimeError("network down")

    monkeypatch.setattr(semantic.importlib, "import_module", lambda name: Boom)
    emb = semantic.FastEmbedder("test/boom")
    emb.prefetch().join(5)
    assert emb._model() is not None and calls == [True, False]


def test_patched_cache_during_prefetch_neither_waits_nor_redirects_it(fake, monkeypatch):
    emb = semantic.FastEmbedder("test/isolated")
    thread = emb.prefetch()

    # Another test swaps the cache and import while the prefetch still runs.
    other = _Gate()
    monkeypatch.setattr(semantic, "_MODEL_CACHE", {})
    monkeypatch.setattr(semantic.importlib, "import_module", lambda name: other)
    started = time.perf_counter()
    semantic.FastEmbedder("test/isolated")._model()
    assert time.perf_counter() - started < 1.0 and thread.is_alive()
    assert other.created == [(threading.current_thread().name, False)]

    fake.release.set()
    thread.join(5)
    assert fake.created == [("fastembed-prefetch", True)]  # the prefetch kept the real fastembed


def test_preload_loads_after_the_download_on_its_thread_and_model_reuses_it(fake):
    emb = semantic.FastEmbedder("test/preload-full")
    download = emb.prefetch()
    loader = emb.preload()
    assert loader is not None and loader is not download and loader.name == "fastembed-preload"
    assert emb.preload() is loader  # a second call does not start another load
    threading.Timer(0.05, fake.release.set).start()
    model = emb._model()
    # The download ran first, then the full load on the preload thread; the caller loaded nothing.
    assert fake.created == [("fastembed-prefetch", True), ("fastembed-preload", False)]
    assert semantic.FastEmbedder("test/preload-full")._model() is model
    assert emb.preload() is None and emb.prefetch() is None  # already cached


def test_failed_preload_falls_back_to_a_foreground_load(fake, monkeypatch):
    calls: list[str] = []

    class Boom:
        class TextEmbedding:
            def __init__(self, **kw) -> None:
                calls.append(threading.current_thread().name)
                if threading.current_thread().name == "fastembed-preload":
                    raise RuntimeError("out of memory")

    monkeypatch.setattr(semantic.importlib, "import_module", lambda name: Boom)
    emb = semantic.FastEmbedder("test/boom-preload")
    emb.preload().join(5)
    assert emb._model() is not None and calls == ["fastembed-preload", threading.current_thread().name]
