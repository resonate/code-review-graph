# ruff: noqa: F811
"""Loop 4: get_review_context also reports next_cursor at the top level."""

from __future__ import annotations

from .test_paging_review import _context, repo  # noqa: F401


def test_top_level_next_cursor_mirrors_the_nested_one(repo):
    first = _context(repo, max_files=5)
    assert first["next_cursor"] == first["context"]["next_cursor"]
    nxt = _context(repo, max_files=5, cursor=first["next_cursor"])
    assert nxt["status"] == "ok"


def test_last_page_has_no_top_level_cursor(repo):
    whole = _context(repo, max_files=100)
    assert "next_cursor" not in whole
    assert "next_cursor" not in whole["context"]
