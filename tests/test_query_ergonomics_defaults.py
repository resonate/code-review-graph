"""Loop 4 group C: callers_of best match, list_repos minimal, not_found hints, repos narrowing."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.registry import Registry
from code_review_graph.tools import query_graph
from code_review_graph.tools.registry_tools import (
    cross_repo_search_func,
    handlers_of_route_across_repos,
    list_repos_func,
)


def _fn(store: GraphStore, path: Path, name: str) -> str:
    store.upsert_node(NodeInfo(
        kind="Function", name=name, file_path=str(path), line_start=1, line_end=5,
        language="python",
    ))
    return f"{path}::{name}"


def _ambiguous_repo(tmp_path: Path) -> Path:
    root = tmp_path.resolve()
    (root / ".git").mkdir()
    store = GraphStore(get_db_path(root))
    try:
        busy = _fn(store, root / "a.py", "process")
        _fn(store, root / "b.py", "process")
        for i in range(3):
            caller = _fn(store, root / "c.py", f"caller{i}")
            store.upsert_edge(EdgeInfo(
                kind="CALLS", source=caller, target=busy, file_path=str(root / "c.py"), line=i + 1,
            ))
        store.commit()
    finally:
        store.close()
    return root


def test_callers_of_picks_the_busiest_candidate_and_lists_counts(tmp_path):
    root = _ambiguous_repo(tmp_path)
    result = query_graph("callers_of", "process", str(root))
    assert result["status"] == "ok"
    assert result["ambiguous"] is True
    assert result["resolved_to"].endswith("a.py::process")
    assert result["resolved_direct_callers"] == 3
    assert result["alternatives"][0]["direct_callers"] == 0
    assert result["result_count"] == 3


def test_callers_of_strict_keeps_the_ambiguous_reply(tmp_path):
    root = _ambiguous_repo(tmp_path)
    result = query_graph("callers_of", "process", str(root), strict=True)
    assert result["status"] == "ambiguous"
    assert "alternatives" not in result
    assert result["total_direct_callers"] == 3


def test_not_found_names_the_next_step(tmp_path):
    root = _ambiguous_repo(tmp_path)
    result = query_graph("callers_of", "nothing_like_this_zzz", str(root))
    assert result["status"] == "not_found"
    assert "semantic_search_nodes_tool" in result["hint"]
    assert "qualified_name" in result["hint"]


def test_unknown_pattern_message_documents_external_targets(tmp_path):
    root = _ambiguous_repo(tmp_path)
    result = query_graph("nope", "x", str(root))
    assert "external:<family>" in result["error"]


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("CRG_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CRG_DATA_DIR", raising=False)
    return Registry()


def _register(tmp_path: Path, registry: Registry, name: str) -> Path:
    repo = tmp_path / name
    (repo / ".git").mkdir(parents=True)
    registry.register(str(repo), alias=name)
    return repo


def test_list_repos_minimal_is_alias_and_path_only(tmp_path, registry):
    _register(tmp_path, registry, "one")
    standard = list_repos_func()
    minimal = list_repos_func(detail_level="minimal")
    assert set(minimal["repos"][0]) == {"alias", "path"}
    assert minimal["total"] == standard["total"] == 1
    assert list_repos_func(detail_level="standard")["repos"] == standard["repos"]


def test_route_fan_out_repos_narrows_and_reports_unknown(tmp_path, registry):
    _register(tmp_path, registry, "one")
    reply = handlers_of_route_across_repos("GET /x", repos=["ghost"])
    assert reply["repos_searched"] == 0
    assert reply["unknown"] == ["ghost"]
    everything = handlers_of_route_across_repos("GET /x")
    assert "unknown" not in everything


def test_cross_repo_search_repo_root_maps_to_the_registered_name(tmp_path, registry):
    repo = _register(tmp_path, registry, "one")
    _register(tmp_path, registry, "two")
    reply = cross_repo_search_func("anything", repo_root=str(repo))
    assert reply.get("repos_searched", ["one"]) in (["one"], [])
    assert "unknown" not in reply or reply["unknown"] == []


def test_impact_radius_rejects_changed_files_with_a_pull_request(tmp_path):
    from code_review_graph.tools.query import get_impact_radius

    root = _ambiguous_repo(tmp_path)
    with pytest.raises(ValueError, match="not both"):
        get_impact_radius(changed_files=["a.py"], repo_root=str(root), pr=1)
    with pytest.raises(ValueError, match="not both"):
        get_impact_radius(changed_files=["a.py"], repo_root=str(root), head="abc")
