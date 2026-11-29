# ruff: noqa: F811
"""Round 14: the pull-request radius says how many added files it read, and what it skipped.

``files_not_indexed_read`` joins ``files_not_indexed`` so that ``unmatched_files_total`` is
their sum; the hint names the real read cap; ``size_capped`` stays absent at minimal.
"""

from __future__ import annotations

import pytest

from code_review_graph.tools import query
from code_review_graph.tools.query import get_impact_radius

from .test_pr_blast_radius import git, pull_request, registry, run, write  # noqa: F401


def impact(api, **args):
    return get_impact_radius(repo_root=str(api), **args)


@pytest.mark.parametrize("detail", ["minimal", "standard", "compact"])
def test_read_added_files_are_counted_next_to_the_unread(pull_request, detail, monkeypatch):
    result = impact(pull_request, head="pr", base="main", detail_level=detail)
    read = result["files_not_indexed_read"]
    assert read >= 1
    assert result["unmatched_files_total"] == result.get("files_not_indexed", 0) + read


def test_with_nothing_read_the_old_equality_holds(pull_request, monkeypatch):
    monkeypatch.setattr(query, "MAX_ADDED_FILES_RESOLVED", 0)
    result = impact(pull_request, head="pr", base="main", detail_level="standard")
    assert "files_not_indexed_read" not in result
    assert result["files_not_indexed"] == result["unmatched_files_total"]


def test_the_hint_names_the_real_cap_and_the_counts(pull_request, monkeypatch):
    monkeypatch.setattr(query, "MAX_ADDED_FILES_RESOLVED", 0)
    for cap in (0, 7):
        monkeypatch.setattr(query, "MAX_ADDED_FILES_RESOLVED", cap)
        for i in range(10):
            git(pull_request, "checkout", "-q", "pr")
            write(pull_request, f"extra{i}.js", "const a = 1;\n")
        git(pull_request, "add", "-A")
        git(pull_request, "commit", "-q", "-m", "more", "--allow-empty")
        git(pull_request, "checkout", "-q", "main")
        hint = impact(pull_request, head="pr", base="main")["hint"]
        assert "pr_blast_radius_tool" in hint
        assert f"first {cap} added files" in hint
        assert "added_files_total" in hint and "added_files_skipped" in hint


def test_size_capped_is_absent_at_minimal_on_purpose():
    # ``size_budget`` is None at minimal, so the size cut can never happen there.
    import inspect

    source = inspect.getsource(query.query_graph)
    assert 'minimal_response["size_capped"]' not in source
