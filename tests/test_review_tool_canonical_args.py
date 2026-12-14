# ruff: noqa: F811
"""Loop 4: pr/head on review tools, top-level next_cursor, kind lists, canonical names."""

from __future__ import annotations

import inspect

import pytest

from code_review_graph.tools import analysis_tools, flows_tools, pr_tools
from code_review_graph.tools.review import (
    detect_changes_func,
    get_affected_flows_func,
    get_review_context,
)

from .test_pr_blast_radius import git, pull_request, registry, run, write  # noqa: F401


def test_review_context_pr_matches_detect_changes_files(pull_request):
    detect = detect_changes_func(repo_root=str(pull_request), head="pr", base="main")
    result = get_review_context(repo_root=str(pull_request), head="pr", base="main")
    assert result["status"] == "ok"
    assert "routes.js" in detect["changed_files"]
    assert result["summary"].startswith("Review context for")


def test_review_context_pr_and_changed_files_are_refused(pull_request):
    result = get_review_context(
        repo_root=str(pull_request), head="pr", changed_files=["server.js"],
    )
    assert result["status"] == "error"


def test_review_context_missing_head_is_an_error(pull_request):
    result = get_review_context(repo_root=str(pull_request), head="no-such-ref")
    assert result["status"] == "error"


def test_affected_flows_accepts_head(pull_request):
    result = get_affected_flows_func(repo_root=str(pull_request), head="pr", base="main")
    assert result["status"] == "ok"
    assert "routes.js" in result["changed_files"]


def test_affected_flows_pr_and_changed_files_are_refused(pull_request):
    result = get_affected_flows_func(
        repo_root=str(pull_request), head="pr", changed_files=["server.js"],
    )
    assert result["status"] == "error"


def test_new_parameters_are_last_and_default_to_none():
    for func, names in (
        (get_review_context, ("pr", "head")),
        (get_affected_flows_func, ("pr", "head")),
        (analysis_tools.get_hub_nodes_func, ("max_results",)),
        (analysis_tools.get_bridge_nodes_func, ("max_results",)),
        (analysis_tools.get_surprising_connections_func, ("max_results",)),
        (flows_tools.list_flows, ("max_results",)),
        (pr_tools.pr_blast_radius_func, ("max_depth", "max_files")),
    ):
        params = list(inspect.signature(func).parameters.values())
        assert [p.name for p in params[-len(names):]] == list(names)
        assert all(p.default is None for p in params[-len(names):])


@pytest.mark.parametrize(
    "func", [
        analysis_tools.get_hub_nodes_func,
        analysis_tools.get_bridge_nodes_func,
        analysis_tools.get_surprising_connections_func,
    ],
)
def test_max_results_is_the_canonical_name_for_top_n(pull_request, func):
    root = str(pull_request)
    both = func(repo_root=root, top_n=5, max_results=1)
    canonical = func(repo_root=root, max_results=1)
    old = func(repo_root=root, top_n=1)
    assert both["status"] == "ok"
    key = next(k for k, v in canonical.items() if isinstance(v, list) and k != "_hints")
    assert both[key] == canonical[key] == old[key]
    assert len(canonical[key]) <= 1


def test_list_flows_max_results_and_kind_list(pull_request):
    root = str(pull_request)
    base = flows_tools.list_flows(repo_root=root)
    one = flows_tools.list_flows(repo_root=root, max_results=1, limit=50)
    assert len(one["flows"]) <= 1
    assert one["total"] == base["total"]
    both = flows_tools.list_flows(repo_root=root, kind="Function,Test")
    single = flows_tools.list_flows(repo_root=root, kind="Function")
    assert both["total"] >= single["total"]


def test_pr_blast_radius_accepts_canonical_names(pull_request):
    result = pr_tools.pr_blast_radius_func(
        head="pr", base="main", repo_root=str(pull_request), max_depth=1, max_files=1,
    )
    assert result["status"] == "ok"
