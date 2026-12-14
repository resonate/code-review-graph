"""Impact traversal pins its edge joins to the source/target indexes (round 10, task A).

The first two branches of the per-hop candidate query joined ``edges`` plainly
and scanned the whole table on every hop. They now use ``CROSS JOIN ... INDEXED
BY idx_edges_source_kind / idx_edges_target_kind``. The rows must not change,
and a graph without either index must fall back to the plain text.
"""

from __future__ import annotations

import sqlite3

import pytest

from code_review_graph.graph import GraphStore, _impact_candidate_sql
from code_review_graph.parser import EdgeInfo, NodeInfo

PARAMS = (
    0.5, 0.6, '%"aop_resolved"%', "outgoing", "incoming", "outgoing",
    0.5, 0.6, '%"aop_resolved"%', "outgoing", "incoming", "incoming",
    0.5, 0.6, "incoming", "incoming", 0.05,
)


def _build(path: str) -> GraphStore:
    store = GraphStore(path)
    files = [f"/r/{n}.py" for n in "abcd"]
    for f in files:
        store.upsert_node(NodeInfo(
            kind="File", name=f, file_path=f, line_start=1, line_end=9,
            language="python",
        ))
        store.upsert_node(NodeInfo(
            kind="Function", name="fn", file_path=f, line_start=2, line_end=5,
            language="python",
        ))
    for src, dst in zip(files, files[1:]):
        store.upsert_edge(EdgeInfo(
            kind="CALLS", source=f"{src}::fn", target=f"{dst}::fn",
            file_path=src, line=3,
        ))
        store.upsert_edge(EdgeInfo(
            kind="IMPORTS_FROM", source=src, target=dst, file_path=src, line=1,
        ))
    store.commit()
    return store


def _canon(result: dict) -> tuple:
    return (
        sorted(n.qualified_name for n in result["changed_nodes"]),
        [n.qualified_name for n in result["impacted_nodes"]],
        sorted(result["impacted_files"]),
        sorted((e.kind, e.source_qualified, e.target_qualified) for e in result["edges"]),
        result["total_impacted"],
        sorted(result["impact_scores"].items()),
    )


def _plan(store: GraphStore, sql: str) -> list[str]:
    return [
        r["detail"]
        for r in store._conn.execute("EXPLAIN QUERY PLAN " + sql, PARAMS)
    ]


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "g.db")


def test_pinned_sql_names_both_indexes_and_plain_sql_does_not():
    pinned = _impact_candidate_sql("")
    assert "INDEXED BY idx_edges_source_kind" in pinned
    assert pinned.count("INDEXED BY idx_edges_target_kind") == 2
    plain = _impact_candidate_sql("", pin_indexes=False)
    assert "INDEXED BY" not in plain
    assert "CROSS JOIN" not in plain


def test_pinned_plan_never_scans_edges(db):
    store = _build(db)
    try:
        store.get_impact_radius(["/r/d.py"])  # creates the temp tables
        plan = _plan(store, _impact_candidate_sql(""))
    finally:
        store.close()
    assert not any(line.startswith("SCAN e") for line in plan), plan
    assert any("idx_edges_source_kind" in line for line in plan), plan
    assert any("idx_edges_target_kind" in line for line in plan), plan


@pytest.mark.parametrize("depth", [1, 2, 3])
@pytest.mark.parametrize("guard", ["all", "direct"])
def test_pinned_traversal_matches_unpinned_rows(db, monkeypatch, depth, guard):
    store = _build(db)
    try:
        pinned = _canon(store.get_impact_radius(
            ["/r/d.py"], max_depth=depth, resolution=guard))
        monkeypatch.setattr(
            "code_review_graph.graph._impact_candidate_sql",
            lambda g, pin_indexes=True: _impact_candidate_sql(g, pin_indexes=False),
        )
        plain = _canon(store.get_impact_radius(
            ["/r/d.py"], max_depth=depth, resolution=guard))
    finally:
        store.close()
    assert pinned == plain
    assert pinned[4] > 0


@pytest.mark.parametrize(
    "dropped", ["idx_edges_source_kind", "idx_edges_target_kind"]
)
def test_missing_index_falls_back_to_unpinned_sql(db, dropped):
    store = _build(db)
    try:
        expected = _canon(store.get_impact_radius(["/r/d.py"], max_depth=3))
        store._conn.execute(f"DROP INDEX {dropped}")
        store._conn.commit()
        try:
            got = _canon(store.get_impact_radius(["/r/d.py"], max_depth=3))
        except sqlite3.OperationalError as exc:  # pragma: no cover - the regression
            pytest.fail(f"traversal raised on a graph without {dropped}: {exc}")
    finally:
        store.close()
    assert got == expected
