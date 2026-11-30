"""A cross-community row says how many of its edges are calls.

``edge_count`` counts edges of every kind (an INHERITS or IMPORTS_FROM link counts like a
call), so it is not call coupling. ``call_edges`` is the CALLS part, and the reply says what
each number counts.
"""

from __future__ import annotations

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.tools import community_tools


def _edge(a: int, b: int, kind: str) -> dict:
    return {
        "source_community": a, "target_community": b, "edge_kind": kind,
        "source": f"s{a}", "target": f"t{b}",
    }


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".code-review-graph").mkdir()
    with GraphStore(get_db_path(tmp_path)) as store:
        store.set_metadata("repo_root", str(tmp_path))
        store.commit()
    fake = {
        "communities": [
            {"id": i, "name": f"c{i}", "size": 10 - i, "cohesion": 0.5, "members": []}
            for i in (1, 2, 3)
        ],
        "cross_community_edges": (
            [_edge(1, 2, "CALLS")] * 3 + [_edge(2, 1, "CALLS")] + [_edge(1, 2, "INHERITS")] * 2
            + [_edge(1, 3, "INHERITS")] * 2 + [_edge(3, 1, "IMPORTS_FROM")]
            + [_edge(2, 3, "CALLS")]
        ),
        "warnings": ["High coupling (6 edges) between 'c1' and 'c2'"],
    }
    monkeypatch.setattr(community_tools, "get_architecture_overview", lambda *a, **k: fake)
    return tmp_path


def _rows(reply: dict) -> dict[tuple[str, str], dict]:
    return {
        (r["source_community"], r["target_community"]): r
        for r in reply["cross_community_edges"]
    }


def test_a_minimal_row_carries_call_edges_next_to_the_total(repo):
    reply = community_tools.get_architecture_overview_func(repo_root=str(repo))
    rows = _rows(reply)
    mixed = rows[("c1", "c2")]
    assert mixed["edge_count"] == 6            # unchanged: every kind, both directions
    assert mixed["call_edges"] == 4
    assert mixed["kind_counts"] == {"CALLS": 4, "INHERITS": 2}
    assert mixed["top_kinds"] == ["CALLS", "INHERITS"]


def test_a_pair_joined_only_by_inheritance_has_no_call_edges(repo):
    rows = _rows(community_tools.get_architecture_overview_func(repo_root=str(repo)))
    row = rows[("c1", "c3")]
    assert row["edge_count"] == 3
    assert row["call_edges"] == 0
    assert row["kind_counts"] == {"INHERITS": 2, "IMPORTS_FROM": 1}


def test_a_pair_joined_only_by_calls_has_equal_numbers(repo):
    row = _rows(community_tools.get_architecture_overview_func(repo_root=str(repo)))[("c2", "c3")]
    assert row["edge_count"] == row["call_edges"] == 1


def test_the_reply_says_what_the_numbers_count(repo):
    reply = community_tools.get_architecture_overview_func(repo_root=str(repo))
    assert reply["cross_community_edges_total"] == 3          # pair rows, as before
    assert reply["cross_community_all_kinds_edges_total"] == 10
    assert reply["cross_community_call_edges_total"] == 5
    assert "every kind except TESTED_BY: 10, of which CALLS: 5" in reply["summary"]
    note = reply["edge_count_note"]
    assert "every kind" in note and "call_edges" in note and "High coupling" in note
    # The warning text clients already read is not rewritten.
    assert reply["warnings"] == ["High coupling (6 edges) between 'c1' and 'c2'"]


def test_totals_are_for_every_row_not_for_the_page(repo):
    reply = community_tools.get_architecture_overview_func(repo_root=str(repo), max_results=1)
    assert len(reply["cross_community_edges"]) == 1
    assert reply["cross_community_all_kinds_edges_total"] == 10
    assert reply["cross_community_call_edges_total"] == 5


def test_standard_detail_counts_the_call_rows(repo):
    reply = community_tools.get_architecture_overview_func(
        repo_root=str(repo), detail_level="standard",
    )
    assert reply["cross_community_edges_total"] == 10
    assert reply["cross_community_call_edges_total"] == 5
    assert all("edge_kind" in r and "call_edges" not in r for r in reply["cross_community_edges"])
    assert "edge_kind" in reply["edge_count_note"]
    assert "of which CALLS: 5" in reply["summary"]
