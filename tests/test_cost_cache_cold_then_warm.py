# ruff: noqa: F811
"""Round 11: ``_cost.cache`` reads cold on the first call and warm on the repeat.

``cost_of`` used to say ``cold`` whenever any registered cache missed, so a repeat served from
a stored answer still read cold when a small helper cache (route or path splitting) missed.
The caches that hold a finished answer decide now, and the bridge scores kept in the graph's
``metadata`` table are counted too (a bridge call reported ``none`` both times).
"""

from __future__ import annotations

import pytest

from code_review_graph import query_cache
from code_review_graph.analysis_snapshot import RESULTS
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, get_db_path
from code_review_graph.tools import (
    analysis_tools,
    community_tools,
    flows_tools,
    query,
    refactor_tools,
)
from code_review_graph.tools.arg_aliases import cost_of

from .test_pr_blast_radius import git, registry, write  # noqa: F401

SOURCE = """def alpha():
    return beta()


def beta():
    return gamma()


def gamma():
    return delta()


def delta():
    return 1


def orphan_unused():
    return 2
"""


@pytest.fixture
def repo(tmp_path, registry):
    api = (tmp_path / "api").resolve()
    api.mkdir()
    git(api, "init", "-q", "-b", "main")
    write(api, "m.py", SOURCE)
    write(api, "n.py", "from m import alpha\n\n\ndef run():\n    return alpha()\n")
    git(api, "add", "-A")
    git(api, "commit", "-q", "-m", "base")
    with GraphStore(get_db_path(api)) as store:
        full_build(api, store)
    # The first stats call on a graph creates its embeddings table, and the build left frames
    # in the write-ahead log; both move the file's state once, after the call has taken its
    # cache key. Do that now so the first measured call and its repeat see one state.
    query.list_graph_stats(repo_root=str(api))
    RESULTS.clear()
    return api


def _cost(call):
    """What ``_offload`` reports for one call: the global delta and this call's ledger."""
    before = query_cache.snapshot()
    token = query_cache.start_ledger()
    try:
        call()
        used = query_cache.delta(before, query_cache.snapshot())
        return cost_of(0.01, used, query_cache.ledger_use())["cache"]
    finally:
        query_cache.end_ledger(token)


def _tools(root):
    r = str(root)
    return {
        "impact_radius": lambda: query.get_impact_radius(changed_files=["m.py"], repo_root=r),
        "graph_stats": lambda: query.list_graph_stats(repo_root=r),
        "flows": lambda: flows_tools.list_flows(repo_root=r),
        "architecture": lambda: community_tools.get_architecture_overview_func(repo_root=r),
        "dead_code": lambda: refactor_tools.refactor_func(mode="dead_code", repo_root=r),
        "suggested_questions": lambda: analysis_tools.get_suggested_questions_func(repo_root=r),
        "hubs": lambda: analysis_tools.get_hub_nodes_func(repo_root=r),
        "bridges": lambda: analysis_tools.get_bridge_nodes_func(repo_root=r),
        "surprising": lambda: analysis_tools.get_surprising_connections_func(repo_root=r),
    }


@pytest.mark.parametrize("name", [
    "impact_radius", "graph_stats", "flows", "architecture", "dead_code",
    "suggested_questions", "hubs", "bridges", "surprising",
])
def test_a_cached_answer_reads_cold_then_warm_never_none(repo, name):
    call = _tools(repo)[name]
    first, second = _cost(call), _cost(call)
    assert first != "none", f"{name} served a cached answer and reported none"
    assert (first, second) == ("cold", "warm"), name


def test_a_repeat_with_a_missing_helper_cache_still_reads_warm():
    assert cost_of(0.1, {"analysis_results": (1, 0, 3), "refactor.path_segments": (5, 9, 9)})[
        "cache"] == "warm"


def test_a_result_cache_miss_reads_cold_even_when_helpers_hit():
    assert cost_of(0.1, {"analysis_results": (0, 1, 3), "refactor.path_segments": (50, 0, 9)})[
        "cache"] == "cold"


def test_helper_caches_decide_when_no_result_cache_was_asked():
    assert cost_of(0.1, {"normalize_route": (5, 2, 9)})["cache"] == "cold"
    assert cost_of(0.1, {"normalize_route": (5, 0, 9)})["cache"] == "warm"
    assert cost_of(0.1, {})["cache"] == "none"


def test_an_overlapping_call_does_not_turn_this_calls_hit_into_cold():
    # Process-wide counters saw another call's analysis miss; this call's ledger saw a hit.
    shared = {"analysis_results": (1, 1, 3)}
    ledger = {"analysis_results": (1, 0, 0)}
    assert cost_of(0.1, shared, ledger)["cache"] == "warm"
    assert cost_of(0.1, shared)["cache"] == "cold"


def test_the_bridge_score_cache_is_a_registered_result_cache():
    assert "bridge_scores" in query_cache.snapshot()
    assert query_cache.is_result_cache("bridge_scores")
    assert query_cache.is_result_cache("analysis_results")
    assert not query_cache.is_result_cache("normalize_route")
