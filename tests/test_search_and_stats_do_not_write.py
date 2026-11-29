"""A search or a stats call on a graph that holds vectors writes nothing to the graph file.

Round 17 (R1). A semantic search on a graph that already holds vectors opened the graph
for writing. Closing a writable connection checkpoints the frames a reader left in the
``-wal``, which moves the graph file's modification time and so drops every cache keyed
on the file state. The search now reads the stored vectors through a read-only
connection, and ``list_graph_stats`` does the same once the vector table exists.
"""

from __future__ import annotations

import sqlite3
import struct
from pathlib import Path

import pytest

from code_review_graph import repo_cache
from code_review_graph import search as search_module
from code_review_graph.analysis_snapshot import file_state
from code_review_graph.embeddings import EmbeddingProvider
from code_review_graph.graph import GraphStore
from code_review_graph.parser import NodeInfo
from code_review_graph.search import rebuild_fts_index
from code_review_graph.tools import query as query_module
from code_review_graph.tools.query import list_graph_stats, semantic_search_nodes
from code_review_graph.vector_read import (
    ReadOnlyEmbeddingStore,
    vector_table_ready,
    vectors_readable_as_stored,
)

PROVIDER = "local:fake"


class FakeProvider(EmbeddingProvider):
    """Embeds every query as the x axis, so stored vectors rank by their x component."""

    def embed(self, texts):
        return [[1.0, 0.0, 0.0] for _ in texts]

    def embed_query(self, text):
        return [1.0, 0.0, 0.0]

    @property
    def dimension(self):
        return 3

    @property
    def name(self):
        return PROVIDER


@pytest.fixture()
def provider(monkeypatch):
    monkeypatch.setattr(
        "code_review_graph.embeddings.get_provider", lambda *a, **k: FakeProvider(),
    )


def _qualified(root: Path, index: int) -> str:
    return f"{(root / f'm{index}.py').as_posix()}::handle_order{index}"


def _graph(tmp_path: Path, vectors: range | None, *, legacy: bool = False) -> Path:
    """A graph of 40 functions; *vectors* says which of them have a stored vector."""
    root = (tmp_path / "repo").resolve()
    (root / ".git").mkdir(parents=True)
    (root / ".code-review-graph").mkdir()
    db = root / ".code-review-graph" / "graph.db"
    with GraphStore(db) as store:
        for index in range(40):
            path = (root / f"m{index}.py").as_posix()
            store.upsert_node(NodeInfo(
                kind="File", name=path, file_path=path, line_start=1, line_end=3,
                language="python",
            ))
            store.upsert_node(NodeInfo(
                kind="Function", name=f"handle_order{index}", file_path=path, line_start=1,
                line_end=3, language="python",
            ))
        store.commit()
        rebuild_fts_index(store)
    if vectors is None:
        return root
    conn = sqlite3.connect(str(db))
    try:
        if legacy:
            conn.execute(
                "CREATE TABLE embeddings (qualified_name TEXT PRIMARY KEY, "
                "vector BLOB NOT NULL, text_hash TEXT NOT NULL)"
            )
        else:
            conn.execute(
                "CREATE TABLE embeddings (qualified_name TEXT PRIMARY KEY, "
                "vector BLOB NOT NULL, text_hash TEXT NOT NULL, "
                "provider TEXT NOT NULL DEFAULT 'unknown')"
            )
        for index in vectors:
            row = [_qualified(root, index), struct.pack("3f", 1.0, 0.05 * index, 0.0), "h"]
            conn.execute(
                "INSERT INTO embeddings VALUES (?, ?, ?" + ("" if legacy else ", ?") + ")",
                row if legacy else [*row, PROVIDER],
            )
        conn.commit()
    finally:
        conn.close()
    return root


def _leave_frames_in_the_wal(db: Path) -> None:
    """What a build leaves when a reader outlives it: committed frames, not checkpointed."""
    reader = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        reader.execute("SELECT COUNT(*) FROM nodes").fetchone()
        writer = sqlite3.connect(str(db))
        writer.execute(
            "INSERT OR REPLACE INTO metadata (key, value) VALUES ('last_updated', 'now')"
        )
        writer.commit()
        writer.close()
    finally:
        reader.close()
    wal = db.with_name(db.name + "-wal")
    assert wal.exists() and wal.stat().st_size > 32, "the fixture must leave WAL frames"


def _marker(db: Path) -> tuple:
    """Everything a cache is keyed on: page count, content marker, mtime, size, WAL."""
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
    finally:
        conn.close()
    return (
        pages, repo_cache._graph_marker(db), file_state(db), db.stat().st_mtime_ns,
        repo_cache._file_signature(db),
    )


def _db(root: Path) -> Path:
    return root / ".code-review-graph" / "graph.db"


# ------------------------------------------------------------------ search with vectors


@pytest.mark.parametrize("wal_frames", [False, True], ids=["checkpointed", "wal-frames"])
def test_a_search_on_a_graph_with_vectors_leaves_the_marker_alone(
    tmp_path, provider, wal_frames,
):
    root = _graph(tmp_path, range(40))
    if wal_frames:
        _leave_frames_in_the_wal(_db(root))
    before = _marker(_db(root))
    found = semantic_search_nodes(query="handle order", repo_root=str(root))
    assert found["status"] == "ok" and found["search_mode"] == "hybrid"
    assert _marker(_db(root)) == before
    # And again: nothing was left behind for the second call to move either.
    semantic_search_nodes(query="handle order", repo_root=str(root))
    assert _marker(_db(root)) == before


def test_the_writable_open_did_move_the_file_state(tmp_path, provider):
    """The cost being removed: a writable open and close checkpoints the WAL."""
    root = _graph(tmp_path, range(40))
    _leave_frames_in_the_wal(_db(root))
    before = _marker(_db(root))
    GraphStore(_db(root)).close()
    after = _marker(_db(root))
    assert after[0] == before[0], "the page count does not move"
    assert after[2] != before[2], "the file state the snapshot caches are keyed on does"


def test_stored_vectors_decide_the_ranking_on_a_read_only_store(tmp_path, provider, monkeypatch):
    root = _graph(tmp_path, range(40))
    opened: list[bool] = []
    real = query_module.GraphStore

    def spy(path, **kwargs):
        opened.append(bool(kwargs.get("read_only")))
        return real(path, **kwargs)

    monkeypatch.setattr(query_module, "GraphStore", spy)
    # No keyword of the query is in any name, so only the vector side can answer.
    found = semantic_search_nodes(query="zzz", repo_root=str(root), limit=3)
    assert opened == [True]
    assert found["search_mode"] == "semantic"
    # Cosine with the x axis falls as the y component grows: index 0, 1, 2.
    assert [row["name"] for row in found["results"]] == [
        "handle_order0", "handle_order1", "handle_order2",
    ]


def test_a_search_still_works_when_some_nodes_have_no_vector(tmp_path, provider):
    root = _graph(tmp_path, range(10))
    _leave_frames_in_the_wal(_db(root))
    before = _marker(_db(root))
    found = semantic_search_nodes(query="handle_order33", repo_root=str(root))
    assert found["search_mode"] == "hybrid"
    names = [row["name"] for row in found["results"]]
    assert "handle_order33" in names, "a node without a vector is still found by keyword"
    assert any(name in names for name in ("handle_order0", "handle_order1"))
    assert _marker(_db(root)) == before
    conn = sqlite3.connect(f"{_db(root).resolve().as_uri()}?mode=ro", uri=True)
    try:
        assert conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 10, (
            "a search embeds and stores nothing"
        )
    finally:
        conn.close()


def test_the_kind_filter_applies_to_the_vector_side(tmp_path, provider):
    root = _graph(tmp_path, range(40))
    found = semantic_search_nodes(query="zzz", kind="Class", repo_root=str(root))
    assert found["results"] == []
    found = semantic_search_nodes(query="zzz", kind="Function", repo_root=str(root), limit=2)
    assert [row["kind"] for row in found["results"]] == ["Function", "Function"]


def test_a_table_that_needs_its_migration_keeps_the_writable_open(
    tmp_path, provider, monkeypatch,
):
    root = _graph(tmp_path, range(5), legacy=True)
    assert vector_table_ready(_db(root)) is False
    assert vectors_readable_as_stored(_db(root)) is False
    opened: list[bool] = []
    real = query_module.GraphStore

    def spy(path, **kwargs):
        opened.append(bool(kwargs.get("read_only")))
        return real(path, **kwargs)

    monkeypatch.setattr(query_module, "GraphStore", spy)
    assert semantic_search_nodes(query="handle order", repo_root=str(root))["status"] == "ok"
    assert opened == [], "the usual writable open, which adds the provider column"
    assert vector_table_ready(_db(root)) is True


def test_the_read_only_vector_store_cannot_write(tmp_path, provider):
    root = _graph(tmp_path, range(3))
    store = ReadOnlyEmbeddingStore(_db(root))
    try:
        assert store.available and store.count() == 3
        assert store.search("anything", limit=1) == [(_qualified(root, 0), 1.0)]
        with pytest.raises(sqlite3.OperationalError):
            store.remove_node(_qualified(root, 0))
    finally:
        store.close()


def test_other_read_only_searches_still_skip_the_vector_side(tmp_path, provider):
    """Only ``semantic_search_nodes`` asks for it; every other caller is as it was."""
    root = _graph(tmp_path, range(40))
    with GraphStore(_db(root), read_only=True) as store:
        mode: list[str] = []
        search_module.hybrid_search(store, "zzz", _out_mode=mode)
        assert mode == ["none"]
        assert search_module._embedding_search(store, "zzz") == []
    with GraphStore(_db(root)) as store:
        assert len(search_module._embedding_search(store, "zzz", limit=4)) == 4


# ------------------------------------------------------------------ stats


@pytest.mark.parametrize("vectors", [range(0), range(7)], ids=["empty-table", "vectors"])
def test_stats_leave_the_marker_alone_once_the_vector_table_exists(
    tmp_path, provider, vectors,
):
    root = _graph(tmp_path, vectors)
    _leave_frames_in_the_wal(_db(root))
    before = _marker(_db(root))
    stats = list_graph_stats(repo_root=str(root))
    assert stats["status"] == "ok" and stats["embeddings_count"] == len(vectors)
    assert stats["total_nodes"] == 80
    assert _marker(_db(root)) == before


def test_stats_without_a_vector_table_still_create_it_once(tmp_path, provider):
    """Pinned by test_embedding_refresh_skip_notice: the first stats call makes the table."""
    root = _graph(tmp_path, None)
    before = _marker(_db(root))
    assert list_graph_stats(repo_root=str(root))["embeddings_count"] == 0
    created = _marker(_db(root))
    assert created[0] == before[0] + 2, "the table and its index: two pages, once"
    assert list_graph_stats(repo_root=str(root))["embeddings_count"] == 0
    assert _marker(_db(root)) == created


def test_stats_say_when_no_provider_is_available(tmp_path, monkeypatch):
    monkeypatch.setattr("code_review_graph.embeddings.get_provider", lambda *a, **k: None)
    root = _graph(tmp_path, range(2))
    stats = list_graph_stats(repo_root=str(root))
    assert stats["embeddings_count"] == 2
    assert "install sentence-transformers" in stats["summary"]
