# ruff: noqa: F811
"""Round 9 (loop 6, task A): pull-request scope is explicit about what it left out.

``get_impact_radius_tool`` with ``pr``/``head`` reads graph-indexed files only, so a file the
pull request adds is skipped; the reply now says so (``files_not_indexed``, ``warnings``,
``hint`` naming ``pr_blast_radius_tool``). ``pr_blast_radius_tool`` reports the base it
compared with (``base_sha``, ``base_ref``, or ``base_ref: null`` with ``base_ref_reason``).
"""

from __future__ import annotations

import pytest

from code_review_graph.tools import query
from code_review_graph.tools.pr_tools import pr_blast_radius_func
from code_review_graph.tools.query import get_impact_radius

from .test_pr_blast_radius import git, pull_request, registry, run, write  # noqa: F401


def impact(api, **args):
    return get_impact_radius(repo_root=str(api), **args)


@pytest.mark.parametrize("detail", ["minimal", "standard", "compact"])
def test_unindexed_pr_files_are_flagged_in_every_detail_level(pull_request, detail, monkeypatch):
    # Round 11: a pull request's added files are now read (``added_files``), so files the
    # radius still cannot see are the ones past the read cap. A cap of 0 leaves them unread.
    monkeypatch.setattr(query, "MAX_ADDED_FILES_RESOLVED", 0)
    result = impact(pull_request, head="pr", base="main", detail_level=detail)
    assert result["status"] == "ok"
    assert result["files_not_indexed"] >= 1
    assert result["files_not_indexed"] == result["unmatched_files_total"]
    assert any("routes.js" in w and "not in the graph" in w for w in result["warnings"])
    assert "pr_blast_radius_tool" in result["hint"]


def test_the_warning_samples_only_the_first_few_paths(pull_request, monkeypatch):
    monkeypatch.setattr(query, "MAX_ADDED_FILES_RESOLVED", 0)  # round 11: leave added files unread
    for i in range(8):
        git(pull_request, "checkout", "-q", "pr")
        write(pull_request, f"extra{i}.js", "const a = 1;\n")
    git(pull_request, "add", "-A")
    git(pull_request, "commit", "-q", "-m", "more")
    git(pull_request, "checkout", "-q", "main")
    result = impact(pull_request, head="pr", base="main", detail_level="minimal")
    assert result["files_not_indexed"] >= 9
    assert "more)" in result["warnings"][0]
    assert result["warnings"][0].count(".js") <= 6


def test_no_warning_when_every_pr_file_is_indexed(pull_request):
    git(pull_request, "checkout", "-q", "-b", "small", "main")
    write(pull_request, "server.js", "function loadItems() {\n  return [2];\n}\n")
    git(pull_request, "add", "-A")
    git(pull_request, "commit", "-q", "-m", "small")
    git(pull_request, "checkout", "-q", "main")
    result = impact(pull_request, head="small", base="main", detail_level="standard")
    assert "files_not_indexed" not in result
    assert "warnings" not in result
    assert "hint" not in result


def test_changed_files_scope_is_unchanged(pull_request):
    result = impact(pull_request, changed_files=["server.js", "nowhere.js"])
    assert result["unmatched_files_total"] == 1
    assert "files_not_indexed" not in result
    assert "warnings" not in result


def test_pr_blast_radius_reports_the_requested_base(pull_request):
    result = run(pull_request)
    assert result["base_ref"] == "main"
    assert result["base_ref_source"] == "requested"
    assert result["base_sha"] == git(pull_request, "rev-parse", "main")
    assert "base_ref_note" not in result


def test_pr_blast_radius_names_the_default_branch_when_base_is_omitted(pull_request):
    git(pull_request, "update-ref", "refs/remotes/origin/main", "main")
    git(pull_request, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    result = pr_blast_radius_func(repo_root=str(pull_request), head="pr")
    assert result["status"] == "ok"
    assert result["base_ref"] == "origin/main"
    assert result["base_ref_source"] == "default_branch"
    assert "base_ref_note" in result
    assert result["base_sha"] == git(pull_request, "rev-parse", "main")


def test_a_repository_with_one_commit_has_no_base(pull_request):
    result = pr_blast_radius_func(repo_root=str(pull_request))
    assert result["status"] == "ok"
    assert result["base_ref"] is None and result["base_sha"] is None
    assert "no parent" in result["base_ref_reason"]


def test_the_last_commit_scope_has_no_base_branch(pull_request):
    write(pull_request, "later.js", "const a = 1;\n")
    git(pull_request, "add", "-A")
    git(pull_request, "commit", "-q", "-m", "later")
    result = pr_blast_radius_func(repo_root=str(pull_request))
    assert result["status"] == "ok"
    assert result["base_ref"] is None
    assert "parent" in result["base_ref_reason"]
    assert result["base_sha"]


def test_an_empty_comparison_still_carries_the_base(pull_request):
    result = run(pull_request, head="main", base="main")
    assert result["total_files"] == 0
    assert result["base_ref"] == "main"
    assert result["base_sha"] == git(pull_request, "rev-parse", "main")
