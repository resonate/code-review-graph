"""Communities must not depend on the row order of the node and edge tables.

An update deletes a changed file's rows and inserts them again at the tail of
both tables. Leiden numbers its vertices by position in the node list, so
reading the tables in row order gave the same graph different communities after
an update than after a full build.
"""

from __future__ import annotations

import random
from pathlib import Path

import pytest

import code_review_graph.communities as communities_module
from code_review_graph.communities import IGRAPH_AVAILABLE, detect_communities
from code_review_graph.graph import GraphStore
from code_review_graph.parser import EdgeInfo, NodeInfo

_FILES = 40
_FUNCTIONS = 5


def _file_rows(index: int, rng: random.Random) -> tuple[str, list[NodeInfo], list[EdgeInfo]]:
    path = f"pkg{index % 8}/mod{index:02d}.py"
    nodes = [NodeInfo(
        kind="File", name=path, file_path=path, line_start=1, line_end=100,
        language="python",
    )]
    edges: list[EdgeInfo] = []
    for number in range(_FUNCTIONS):
        nodes.append(NodeInfo(
            kind="Function", name=f"fn{number}", file_path=path,
            line_start=number * 10 + 1, line_end=number * 10 + 9, language="python",
        ))
        for _ in range(2):
            other = rng.randrange(_FILES)
            target = f"pkg{other % 8}/mod{other:02d}.py::fn{rng.randrange(_FUNCTIONS)}"
            edges.append(EdgeInfo(
                kind="CALLS", source=f"{path}::fn{number}", target=target,
                file_path=path, line=number * 10 + 2,
            ))
    return path, nodes, edges


def _seed(store: GraphStore) -> list[tuple[str, list[NodeInfo], list[EdgeInfo]]]:
    rng = random.Random(1234)
    files = [_file_rows(index, rng) for index in range(_FILES)]
    store.store_file_batch([(path, nodes, edges, "h1") for path, nodes, edges in files])
    return files


def _restore_at_tail(
    store: GraphStore, files: list[tuple[str, list[NodeInfo], list[EdgeInfo]]],
) -> None:
    """Re-store some files the way an update does: same rows, new row ids."""
    moved = [files[index] for index in (3, 11, 17, 29, 38)]
    before = store._conn.execute("SELECT MAX(id) FROM nodes").fetchone()[0]
    store.store_file_batch([(path, nodes, edges, "h2") for path, nodes, edges in moved])
    lowest = store._conn.execute(
        "SELECT MIN(id) FROM nodes WHERE file_path = ?", (moved[0][0],),
    ).fetchone()[0]
    assert lowest > before, "the fixture must move rows to the tail of the table"


def _partition(store: GraphStore) -> set[tuple[str, frozenset[str]]]:
    return {
        (community["name"], frozenset(community["members"]))
        for community in detect_communities(store, min_size=2)
    }


@pytest.fixture
def store(tmp_path: Path):
    graph = GraphStore(str(tmp_path / "graph.db"))
    yield graph
    graph.close()


def test_detection_reads_nodes_and_edges_in_name_order(store, monkeypatch) -> None:
    files = _seed(store)
    seen: list[tuple[list[str], list[tuple[str, str, str]]]] = []

    def record(nodes, edges, min_size, adj=None):
        seen.append((
            [node.qualified_name for node in nodes],
            [(edge.source_qualified, edge.target_qualified, edge.kind) for edge in edges],
        ))
        return []

    monkeypatch.setattr(communities_module, "_detect_leiden", record)
    monkeypatch.setattr(communities_module, "_detect_file_based", record)

    detect_communities(store, min_size=2)
    _restore_at_tail(store, files)
    detect_communities(store, min_size=2)

    (first_nodes, first_edges), (second_nodes, second_edges) = seen
    assert first_nodes == sorted(first_nodes)
    assert first_edges == sorted(first_edges)
    assert second_nodes == first_nodes
    assert second_edges == first_edges


def test_file_based_communities_survive_rows_moving_to_the_tail(store, monkeypatch) -> None:
    monkeypatch.setattr(communities_module, "_load_igraph", lambda: False)
    files = _seed(store)
    full_build = _partition(store)
    _restore_at_tail(store, files)
    assert _partition(store) == full_build


@pytest.mark.skipif(not IGRAPH_AVAILABLE, reason="igraph not installed")
def test_leiden_communities_survive_rows_moving_to_the_tail(store) -> None:
    files = _seed(store)
    full_build = _partition(store)
    assert len(full_build) >= 2
    _restore_at_tail(store, files)
    assert _partition(store) == full_build
