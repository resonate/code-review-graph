"""``_direct_callers`` must use the target index even without ANALYZE statistics."""

from __future__ import annotations

from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.tools import query_graph
from code_review_graph.tools.query_extras import _direct_callers

OLD_SQL = (
    "SELECT COUNT(DISTINCT source_qualified) FROM edges "
    "WHERE kind = 'CALLS' AND target_qualified = ?"
)
NEW_SQL = OLD_SQL.replace("WHERE kind", "WHERE +kind")


def _node(store: GraphStore, path: Path, name: str, is_test: bool = False) -> str:
    store.upsert_node(NodeInfo(
        kind="Test" if is_test else "Function", name=name, file_path=str(path),
        line_start=1, line_end=5, language="python", is_test=is_test,
    ))
    return f"{path}::{name}"


def _call(store: GraphStore, src: str, dst: str, kind: str = "CALLS") -> None:
    store.upsert_edge(EdgeInfo(kind=kind, source=src, target=dst, file_path="x.py", line=1))


def _build(tmp_path: Path):
    root = tmp_path.resolve()
    (root / ".git").mkdir()
    store = GraphStore(get_db_path(root))
    targets = [
        _node(store, root / "a.py", "process"),
        _node(store, root / "b.py", "process"),
        _node(store, root / "tests" / "test_c.py", "process", is_test=True),
    ]
    callers = [_node(store, root / "u.py", f"caller_{i}") for i in range(6)]
    tests = [_node(store, root / "tests" / "test_u.py", f"test_use_{i}", is_test=True)
             for i in range(3)]
    for caller in callers[:4]:
        _call(store, caller, targets[0])
    _call(store, callers[0], targets[0])  # duplicate source counts once
    for caller in callers[2:]:
        _call(store, caller, targets[1])
    for test in tests:
        _call(store, test, targets[2])
    _call(store, callers[5], targets[0], kind="REFERENCES")  # not a CALLS edge
    store.commit()
    return root, store, targets


def test_query_plan_uses_target_index_without_analyze(tmp_path):
    _, store, targets = _build(tmp_path)
    try:
        tables = store._conn.execute(
            "SELECT name FROM sqlite_master WHERE name = 'sqlite_stat1'").fetchall()
        assert tables == []
        plan = " ".join(
            row[-1] for row in store._conn.execute(
                "EXPLAIN QUERY PLAN " + NEW_SQL, (targets[0],)).fetchall())
        assert "idx_edges_target_kind" in plan
    finally:
        store.close()


def test_counts_match_the_old_query(tmp_path):
    _, store, targets = _build(tmp_path)
    try:
        for target in targets + ["missing::process"]:
            old = store._conn.execute(OLD_SQL, (target,)).fetchone()[0]
            assert _direct_callers(store, target) == old
        assert [_direct_callers(store, t) for t in targets] == [4, 4, 3]
    finally:
        store.close()


def test_callers_of_ambiguity_still_lists_every_candidate(tmp_path):
    root, store, targets = _build(tmp_path)
    store.close()
    result = query_graph("callers_of", "process", str(root), strict=True)
    assert result["status"] == "ambiguous"
    # test symbols are not offered as candidates for a production-looking name
    assert result["candidate_count"] == 2
    assert {c["qualified_name"] for c in result["disambiguation"]} == set(targets[:2])
