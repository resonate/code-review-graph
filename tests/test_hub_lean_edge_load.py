"""The hub ranking loads only the edge columns it reads; the ranking must not change."""

from __future__ import annotations

import itertools

import pytest

from code_review_graph.analysis import find_hub_nodes
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.parser import EdgeInfo, NodeInfo, normalize_file_path
from code_review_graph.tools import get_hub_nodes_func
from code_review_graph.tools.analysis_tools import _load_hub_edges


@pytest.fixture
def repo(tmp_path):
    (tmp_path / ".code-review-graph").mkdir()
    with GraphStore(get_db_path(tmp_path)) as s:
        s.set_metadata("repo_root", str(tmp_path))
        s.root = tmp_path
        yield s


def _f(repo, rel):
    return normalize_file_path(repo.root / rel)


def _calls(repo, source, target, **extra):
    repo.upsert_edge(EdgeInfo("CALLS", source, target, source.split("::")[0], 3, extra=extra))


def _fn(repo, name, rel, parent=None, **kw):
    file = _f(repo, rel)
    repo.upsert_node(NodeInfo("Function", name, file, 1, 5, "java", parent_name=parent, **kw))
    return f"{file}::{parent + '.' if parent else ''}{name}"


def _build(repo):
    # name-matched edges to a name three classes share, one typed-receiver edge, bare names
    inserts = [_fn(repo, "insert", f"src/Dao{i}.java", parent=f"Dao{i}") for i in range(3)]
    real = _fn(repo, "place", "src/Order.java", parent="Order")
    for i in range(12):
        c = _fn(repo, f"c{i}", f"src/C{i}.java")
        _calls(repo, c, inserts[0], bare_call_target="insert")
        _calls(repo, c, real, bare_call_target="place", receiver_class="Order")
        _calls(repo, c, f"bare{i}")
        # a value that merely mentions the key must not count as the key
        _calls(repo, c, inserts[1], note="bare_call_target")
    # a data type (enum) with callers, a generated file, a test file, a config-ish node
    enum_file = _f(repo, "src/Color.java")
    repo.upsert_node(NodeInfo(
        "Class", "Color", enum_file, 1, 20, "java",
        extra={"type_form": "enum"},
    ))
    gen = _fn(repo, "build", "build/generated/Gen.java", parent="Gen")
    tst = _fn(repo, "helper", "src/test/java/HelperTest.java", parent="HelperTest")
    for i in range(8):
        c = _fn(repo, f"u{i}", f"src/U{i}.java")
        for target in (f"{enum_file}::Color", gen, tst):
            repo.upsert_edge(EdgeInfo("REFERENCES", c, target, c.split("::")[0], 4))
    repo.upsert_edge(EdgeInfo("INHERITS", real, "Base", _f(repo, "src/Order.java"), 1))
    repo.commit()


FLAGS = list(itertools.product((False, True), repeat=5))


@pytest.mark.parametrize("rank_by", ["resolved", "total"])
def test_lean_edges_rank_exactly_like_full_edges(repo, rank_by):
    _build(repo)
    nodes = repo.get_all_nodes(exclude_files=True)
    lean = _load_hub_edges(repo)
    full = repo.get_all_edges()
    assert len(lean) == len(full)

    saw_matched = saw_data_type = False
    for tests, leaf, config, generated, data in FLAGS:
        kw = dict(
            top_n=10**9, include_tests=tests, exclude_leaf_primitives=leaf,
            include_config=config, include_generated=generated,
            exclude_data_types=data, rank_by=rank_by,
        )
        old_stats: dict[str, int] = {}
        new_stats: dict[str, int] = {}
        old = find_hub_nodes(repo, stats=old_stats, **kw)
        new = find_hub_nodes(repo, nodes=nodes, edges=lean, stats=new_stats, **kw)
        assert new == old
        assert new_stats == old_stats
        saw_matched |= any(r["unresolved_degree"] and r["resolved_degree"] for r in old)
        saw_data_type |= any(r["data_type"] for r in old)
    assert saw_matched and saw_data_type


@pytest.mark.parametrize("rank_by", ["resolved", "total"])
def test_tool_output_matches_reference_ranking(repo, rank_by):
    _build(repo)
    for tests, generated, data in itertools.product((False, True), repeat=3):
        reference = find_hub_nodes(
            repo, top_n=10**9, include_tests=tests, include_config=False,
            include_generated=generated, exclude_data_types=data, rank_by=rank_by,
        )
        out = get_hub_nodes_func(
            repo_root=str(repo.root), top_n=100, include_tests=tests,
            include_generated=generated, exclude_data_types=data, rank_by=rank_by,
        )
        assert out["total"] == len(reference)
        assert [h["qualified_name"] for h in out["hub_nodes"]] == [
            r["qualified_name"] for r in reference[:100]
        ]
        assert out["hub_nodes"] == reference[:100]
        # a second call is served from the per-graph-state cache with the same bytes
        assert get_hub_nodes_func(
            repo_root=str(repo.root), top_n=100, include_tests=tests,
            include_generated=generated, exclude_data_types=data, rank_by=rank_by,
        ) == out
