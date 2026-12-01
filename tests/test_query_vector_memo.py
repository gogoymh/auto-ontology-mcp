"""Repeated queries reuse their vector, and store/vector connections skip the per-commit fsync."""

from __future__ import annotations

import sqlite3

from auto_ontology_mcp.semantic import VectorIndex
from auto_ontology_mcp.store import Store


class CountingEmbedder:
    model_name = "stub-model"

    def __init__(self) -> None:
        self.queries: list[str] = []

    def embed_documents(self, texts):
        return [[float(len(t)), 1.0] for t in texts]

    def embed_query(self, text):
        self.queries.append(text)
        return [float(len(text)), 1.0]


def test_repeated_query_embeds_once_and_memo_stays_bounded(tmp_path):
    emb = CountingEmbedder()
    index = VectorIndex(tmp_path / "v.sqlite", enabled=True, embedder=emb, use_sqlite_vec=False)
    index.sync_items("ds", "term", {"a": "order status", "b": "customer"})
    first = index.search("ds", ["term"], "order", min_similarity=0.0)
    assert index.search("ds", ["term"], "order", min_similarity=0.0) == first
    assert index.similarities("order", ["order status"]) is not None
    assert emb.queries == ["order"]

    for i in range(VectorIndex.QUERY_MEMO_SIZE + 5):
        index.similarities(f"q{i}", ["x"])
    assert len(index._query_vectors) == VectorIndex.QUERY_MEMO_SIZE
    index.similarities("order", ["x"])  # evicted as the oldest entry: embedded again
    assert emb.queries.count("order") == 2


def test_store_and_vector_connections_use_wal_with_normal_sync(tmp_path, monkeypatch):
    seen: list[int] = []
    real_connect = sqlite3.connect

    class Spy(sqlite3.Connection):
        def close(self) -> None:
            seen.append(self.execute("PRAGMA synchronous").fetchone()[0])
            super().close()

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: real_connect(*a, factory=Spy, **k))
    store = Store(tmp_path / "s.sqlite")
    seen.clear()
    store.all("SELECT 1")
    index = VectorIndex(tmp_path / "v.sqlite", enabled=True, embedder=CountingEmbedder(), use_sqlite_vec=False)
    index.sync_items("ds", "term", {"a": "x"})
    assert seen and set(seen) == {1}  # 1 = NORMAL
    with real_connect(tmp_path / "s.sqlite") as con:
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
