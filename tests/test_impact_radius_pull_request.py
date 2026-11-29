# ruff: noqa: F811
"""get_impact_radius reads a pull request's files through pr/head, as detect_changes does."""

from __future__ import annotations

import pytest

from code_review_graph.tools.query import get_impact_radius
from code_review_graph.tools.review import detect_changes_func

from .test_pr_blast_radius import git, pull_request, registry, run, write  # noqa: F401


def impact(api, **args):
    return get_impact_radius(repo_root=str(api), **args)


def test_head_resolves_the_same_files_as_detect_changes(pull_request):
    detect = detect_changes_func(repo_root=str(pull_request), head="pr", base="main")
    result = impact(pull_request, head="pr", base="main", detail_level="standard")
    assert result["status"] == "ok"
    assert "routes.js" in detect["changed_files"]
    resolved = {n["file_path"].rsplit("/", 1)[-1] for n in result["changed_nodes"]}
    assert "server.js" in resolved
    assert resolved <= {p.rsplit("/", 1)[-1] for p in detect["changed_files"]}


def test_pull_request_scope_is_the_one_detect_changes_uses(pull_request, monkeypatch):
    seen = {}
    from code_review_graph.tools import review

    real = review._pull_request_scope

    def spy(store, root, pr, head, base, max_depth, notes):
        out = real(store, root, pr, head, base, max_depth, notes)
        seen["args"] = (pr, head, base, max_depth)
        seen["files"] = out[0]
        return out

    monkeypatch.setattr(review, "_pull_request_scope", spy)
    result = impact(pull_request, head="pr", base="main", max_depth=3)
    assert result["status"] == "ok"
    assert seen["args"] == (None, "pr", "main", 3)
    detect = detect_changes_func(repo_root=str(pull_request), head="pr", base="main")
    assert sorted(seen["files"]) == sorted(detect["changed_files"])


def test_changed_files_and_a_pull_request_together_are_refused(pull_request):
    with pytest.raises(ValueError, match="not both"):
        impact(pull_request, head="pr", changed_files=["server.js"])
    with pytest.raises(ValueError, match="not both"):
        impact(pull_request, pr=1, changed_files=["server.js"])


def test_a_missing_head_is_an_error(pull_request):
    with pytest.raises(ValueError):
        impact(pull_request, head="no-such-ref")


def test_the_default_call_is_unchanged(pull_request):
    explicit = impact(pull_request, changed_files=["server.js"])
    again = impact(pull_request, changed_files=["server.js"], pr=None, head=None)
    assert explicit["status"] == "ok"
    # stage_ms is timing metadata that differs on every call (round 10).
    explicit.pop("stage_ms"), again.pop("stage_ms")
    assert explicit == again
