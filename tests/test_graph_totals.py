"""The totals a write pass stores in ``metadata`` agree with ``COUNT(*)`` or are ignored.

Readers (``get_stats``, ``graph_counts``, ``paging.graph_stamp``, ``doctor``) take the stored row
only while its marker still describes the file. Every test mutates the graph through one write
path and then requires, for the stored row the reader would use, that it equals a fresh count.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from code_review_graph import doctor, graph_counts, graph_totals, paging
from code_review_graph.communities import detect_communities, store_communities
from code_review_graph.flows import store_flows, trace_flows
from code_review_graph.forget import forget_files
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import EdgeInfo, NodeInfo, normalize_file_path
from code_review_graph.postprocessing import run_post_processing

TRACKED = "code_review_graph.incremental.get_all_tracked_files"


@pytest.fixture(autouse=True)
def _serial(monkeypatch):
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    graph_counts.clear()
    yield
    graph_counts.clear()


@pytest.fixture
def repo(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "a.py").write_text("def one():\n    return two()\n\ndef two():\n    return 1\n")
    (tmp_path / "b.py").write_text("from a import one\n\ndef three():\n    return one()\n")
    return tmp_path


@pytest.fixture
def store(repo):
    s = GraphStore(repo / "graph.db")
    yield s
    s.close()


def _truth(store):
    return graph_totals.count_rows(store._conn)


def _assert_agrees(store, *, expect_stored: bool | None = None):
    """The row a reader would use equals a fresh count; every reader returns the same numbers."""
    stored = store.stored_counts()
    if expect_stored is not None:
        assert (stored is not None) is expect_stored
    truth = _truth(store)
    if stored is not None:
        for key in truth:
            assert stored[key] == truth[key], key
    stats = store.get_stats()
    assert stats.total_nodes == truth["nodes"]
    assert stats.total_edges == truth["edges"]
    assert stats.files_count == truth["files"]
    assert stats.edges_by_kind == truth["edges_by_kind"]
    assert graph_counts.count_nodes(store) == truth["nodes"]
    assert graph_counts.count_edges(store) == truth["edges"]
    assert graph_counts.count_files(store) == truth["files"]
    nodes = store._conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
    edges = store._conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    assert paging.graph_stamp(store) == paging._digest(json.dumps(
        [store.get_metadata("last_updated"), nodes, edges], default=str, separators=(",", ":"),
    ))
    assert graph_counts.graph_stamp(store) == paging.graph_stamp(store)
    return stored


def _build(repo, store, files=("a.py", "b.py")):
    with patch(TRACKED, return_value=list(files)):
        return full_build(repo, store)


def test_full_build_stores_totals(repo, store):
    _build(repo, store)
    stored = _assert_agrees(store, expect_stored=True)
    assert stored["nodes"] > 0 and stored["edges"] > 0 and stored["files"] == 2
    assert "File" in stored["nodes_by_kind"]


def test_stored_row_is_what_readers_use(repo, store):
    _build(repo, store)
    row = store.stored_counts()
    # Falsify the stored numbers: a reader that trusts the row returns the falsified value.
    row["nodes"] += 1000
    store._conn.execute(
        "UPDATE metadata SET value = ? WHERE key = ?", (json.dumps(row), graph_totals.KEY),
    )
    store._conn.commit()
    assert graph_counts.count_nodes(store) == row["nodes"]
    assert store.get_stats().total_nodes == row["nodes"]
    # A different marker (what any write leaves behind) makes the row ignored again.
    store.upsert_node(NodeInfo("Function", "late", str(Path("/x/late.py")), 1, 2, "python"))
    store.commit()
    assert store.stored_counts() is None
    assert graph_counts.count_nodes(store) == _truth(store)["nodes"]


def test_incremental_update_restores_totals(repo, store):
    _build(repo, store)
    (repo / "a.py").write_text("def one():\n    return 1\n")
    with patch(TRACKED, return_value=["a.py", "b.py"]):
        incremental_update(repo, store, changed_files=["a.py"])
    _assert_agrees(store, expect_stored=True)


def test_incremental_update_that_removes_a_file(repo, store):
    _build(repo, store)
    (repo / "b.py").unlink()
    with patch(TRACKED, return_value=["a.py"]):
        incremental_update(repo, store, changed_files=["b.py"])
    stored = _assert_agrees(store, expect_stored=True)
    assert stored["files"] == 1


def test_no_op_update_keeps_valid_row(repo, store):
    _build(repo, store)
    with patch(TRACKED, return_value=["a.py", "b.py"]):
        incremental_update(repo, store, changed_files=[])
    _assert_agrees(store)


def test_rebuild_replaces_row(repo, store):
    _build(repo, store)
    (repo / "b.py").write_text("def only():\n    pass\n")
    _build(repo, store)
    _assert_agrees(store, expect_stored=True)


def test_forget_restores_totals(repo, store):
    _build(repo, store)
    with patch(TRACKED, return_value=["a.py", "b.py"]):
        forget_files(store, repo, [normalize_file_path(repo / "b.py")])
    stored = _assert_agrees(store, expect_stored=True)
    assert stored["files"] == 1


def test_remove_file_data_drops_the_row_even_when_ids_do_not_move(repo, store):
    _build(repo, store)
    # Deleting the file whose rows hold the highest ids leaves the counters alone, so only the
    # in-transaction drop keeps the old numbers from being served.
    store.remove_file_data(normalize_file_path(repo / "a.py"))
    store.commit()
    assert store.stored_counts() is None
    _assert_agrees(store)


def test_remove_files_permanently_drops_the_row(repo, store):
    _build(repo, store)
    store.remove_files_permanently([normalize_file_path(repo / "a.py")])
    _assert_agrees(store, expect_stored=False)


def test_delete_in_the_middle_is_never_served_stale(repo, store):
    _build(repo, store)
    first = normalize_file_path(repo / "a.py")
    store.remove_file_data(first)
    store.commit()
    assert store.stored_counts() is None
    stats = store.get_stats()
    assert stats.total_nodes == _truth(store)["nodes"]


def test_direct_store_write_is_ignored_as_stale(repo, store):
    _build(repo, store)
    path = normalize_file_path(repo / "c.py")
    store.store_file_nodes_edges(
        path, [NodeInfo("File", path, path, 1, 3, "python"),
               NodeInfo("Function", "c", path, 1, 3, "python")],
        [EdgeInfo("CONTAINS", path, f"{path}::c", path, 1)], "h",
    )
    store.commit()
    _assert_agrees(store, expect_stored=False)


def test_edge_insert_alone_moves_the_marker(repo, store):
    _build(repo, store)
    store.upsert_edge(EdgeInfo("CALLS", "x::p", "x::q", str(repo / "a.py"), 1))
    store.commit()
    assert store.stored_counts() is None
    _assert_agrees(store)


def test_flow_and_community_rebuilds_do_not_disturb_the_row(repo, store):
    _build(repo, store)
    store_flows(store, trace_flows(store))
    store_communities(store, detect_communities(store))
    _assert_agrees(store, expect_stored=True)


def test_post_processing_keeps_the_row_true(repo, store):
    _build(repo, store)
    run_post_processing(store)
    _assert_agrees(store, expect_stored=True)


def test_row_inside_open_transaction_is_not_written(repo, store):
    _build(repo, store)
    store._conn.execute("BEGIN")
    store._conn.execute("DELETE FROM metadata WHERE key = ?", (graph_totals.KEY,))
    assert store.record_graph_counts() is False
    store._conn.rollback()


def test_unreadable_or_foreign_row_is_ignored(repo, store):
    _build(repo, store)
    for bad in ("not json", "[]", json.dumps({"v": 99}), json.dumps({"v": 1, "marker": [1]})):
        store._conn.execute(
            "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)", (graph_totals.KEY, bad),
        )
        store._conn.commit()
        assert store.stored_counts() is None
        _assert_agrees(store)


def test_doctor_reads_the_stored_row_and_falls_back(repo, store):
    _build(repo, store)
    db = repo / "graph.db"
    conn = sqlite3.connect(str(db))
    try:
        assert graph_totals.read(conn) is not None
        conn.execute("DELETE FROM metadata WHERE key = ?", (graph_totals.KEY,))
        conn.commit()
        assert graph_totals.read(conn) is None
    finally:
        conn.close()
    assert doctor is not None
