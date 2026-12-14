"""A default ``callees_of`` page with ``resolution=all`` stops at a character budget.

A handler with thousands of call sites used to answer 100 rows plus 100 edges, about 65 000
characters. The page is now cut at ``_MAX_CALLEES_PAGE_CHARS`` and the rest read with
``next_cursor``; an explicit ``max_results`` is honoured as before.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.tools import query_graph
from code_review_graph.tools.query import _MAX_CALLEES_PAGE_CHARS

CALLS = 3000


@pytest.fixture()
def repo(tmp_path: Path) -> dict:
    root = tmp_path
    (root / ".code-review-graph").mkdir()
    path = (root / "src" / "main" / "java" / "com" / "example" / "Handler.java").as_posix()
    with GraphStore(root / ".code-review-graph" / "graph.db") as store:
        store.upsert_node(NodeInfo(
            kind="File", name=path, file_path=path, line_start=1, line_end=9000,
            language="java",
        ))
        for i in range(CALLS + 1):
            store.upsert_node(NodeInfo(
                kind="Function", name="callee%04d" % i if i else "handle", file_path=path,
                line_start=10 + i * 3, line_end=12 + i * 3, language="java",
                params="(String firstArgument, int secondArgument)",
            ))
        qn = f"{path}::handle"
        for i in range(1, CALLS + 1):
            store.upsert_edge(EdgeInfo(
                kind="CALLS", source=qn, target=f"{path}::callee{i:04d}", file_path=path,
                line=5000 + i,
            ))
        store.commit()
        store.refresh_target_resolution()
    return {"root": str(root), "qn": qn}


def size(reply: dict) -> int:
    return len(json.dumps(reply))


def test_default_page_is_cut_by_size_and_says_so(repo):
    reply = query_graph(
        pattern="callees_of", target=repo["qn"], repo_root=repo["root"], resolution="all",
    )
    shown = len(reply["results"])
    assert 0 < shown < 100
    assert len(reply["edges"]) == shown
    assert reply["result_count"] == reply["results_total"] == reply["edges_total"] == CALLS
    assert reply["results_truncated"] is True and reply["edges_truncated"] is True
    assert reply["size_capped"] is True
    assert reply["results_omitted"] == CALLS - shown
    assert reply["next_cursor"]
    assert size(reply) < _MAX_CALLEES_PAGE_CHARS + 3000


def test_next_cursor_continues_where_the_size_cut_stopped(repo):
    first = query_graph(
        pattern="callees_of", target=repo["qn"], repo_root=repo["root"], resolution="all",
    )
    second = query_graph(
        pattern="callees_of", target=repo["qn"], repo_root=repo["root"], resolution="all",
        cursor=first["next_cursor"],
    )
    names = [r["name"] for r in first["results"]] + [r["name"] for r in second["results"]]
    assert len(set(names)) == len(names)
    assert [r["name"] for r in second["results"]][0] not in {r["name"] for r in first["results"]}


def test_explicit_max_results_is_not_size_capped(repo):
    reply = query_graph(
        pattern="callees_of", target=repo["qn"], repo_root=repo["root"], resolution="all",
        max_results=100,
    )
    assert len(reply["results"]) == 100
    assert "size_capped" not in reply
    assert size(reply) > _MAX_CALLEES_PAGE_CHARS


def test_a_small_answer_has_the_new_fields_and_no_cap(repo):
    reply = query_graph(
        pattern="callees_of", target=repo["qn"], repo_root=repo["root"], resolution="all",
        max_results=5,
    )
    assert reply["results_total"] == CALLS and reply["results_truncated"] is True
    assert "size_capped" not in reply
