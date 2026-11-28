"""callers_of best-match ranking: file_hint restriction, close calls, summary (round 9, task B)."""

from __future__ import annotations

from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.tools import query_graph


def _fn(store: GraphStore, path: Path, name: str) -> str:
    store.upsert_node(NodeInfo(
        kind="Function", name=name, file_path=str(path), line_start=1, line_end=5,
        language="python",
    ))
    return f"{path}::{name}"


def _repo(tmp_path: Path, counts: dict[str, int]) -> Path:
    """One ``refresh`` per file in *counts*, each with that many distinct callers."""
    root = tmp_path.resolve()
    (root / ".git").mkdir()
    store = GraphStore(get_db_path(root))
    try:
        for rel, n in counts.items():
            target = _fn(store, root / rel, "refresh")
            for i in range(n):
                caller = _fn(store, root / "callers.py", f"c_{rel.replace('/', '_')}_{i}")
                store.upsert_edge(EdgeInfo(
                    kind="CALLS", source=caller, target=target,
                    file_path=str(root / "callers.py"), line=i + 1,
                ))
        store.commit()
    finally:
        store.close()
    return root


def test_file_hint_keeps_best_match_inside_hinted_files(tmp_path):
    root = _repo(tmp_path, {"oauth/a.py": 9, "billing/a.py": 2, "billing/b.py": 1})
    result = query_graph("callers_of", "refresh", str(root), file_hint="billing/")
    assert result["resolved_to"] == "billing/a.py::refresh"
    assert result["alternatives_total"] == 1
    assert [a["file"].split(":")[0] for a in result["alternatives"]] == ["billing/b.py"]
    assert result["file_hint_matched"] is True


def test_file_hint_matching_nothing_is_reported(tmp_path):
    root = _repo(tmp_path, {"oauth/a.py": 5, "billing/a.py": 1})
    result = query_graph("callers_of", "refresh", str(root), file_hint="nowhere/")
    assert result["resolved_to"] == "oauth/a.py::refresh"
    assert result["file_hint_matched"] is False
    assert "matched none" in result["summary"]


def test_close_top_two_makes_ambiguity_prominent(tmp_path):
    root = _repo(tmp_path, {"a.py": 4, "b.py": 3, "c.py": 0})
    result = query_graph("callers_of", "refresh", str(root))
    assert result["ambiguous"] is True and result["ambiguity_close"] is True
    assert result["resolved_to"] == "a.py::refresh"
    callers = [a["direct_callers"] for a in result["alternatives"]]
    assert callers == sorted(callers, reverse=True) == [3, 0]
    assert all(a["reason"] for a in result["alternatives"])
    assert "resolved to a.py::refresh of 3 matches; alternatives listed" in result["summary"]
    assert "similar direct callers" in result["summary"]


def test_clear_winner_is_not_flagged_close(tmp_path):
    root = _repo(tmp_path, {"a.py": 6, "b.py": 1})
    result = query_graph("callers_of", "refresh", str(root))
    assert result["ambiguity_close"] is False
    assert "similar direct callers" not in result["summary"]
    assert "ambiguous" not in result["summary"].lower()


def test_strict_is_unchanged_with_a_hint(tmp_path):
    root = _repo(tmp_path, {"oauth/a.py": 5, "billing/a.py": 1, "billing/b.py": 1})
    result = query_graph(
        "callers_of", "refresh", str(root), file_hint="billing/", strict=True,
    )
    assert result["status"] == "ambiguous"
    assert "alternatives" not in result
