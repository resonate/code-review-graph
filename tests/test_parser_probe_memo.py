"""The parser remembers a file's resolved path and VCS boundary instead of walking the disk again.

Import resolution asks for both once per import in a file. Each ask used to be a walk of lstat
calls (and ``.git``/``.svn`` probes up every parent when the parser has no repository root),
which on a network file system is most of the wait in a pull request's parse.
"""

from __future__ import annotations

import os
from pathlib import Path

from code_review_graph.parser import CodeParser


def _repo(tmp_path: Path) -> Path:
    root = tmp_path.resolve() / "repo"
    (root / ".git").mkdir(parents=True)
    source = root / "src" / "main" / "java" / "acme" / "Order.java"
    source.parent.mkdir(parents=True)
    source.write_text("package acme;\nclass Order {}\n")
    return source


def test_a_repeat_resolve_of_one_file_touches_no_disk(tmp_path, monkeypatch):
    source = _repo(tmp_path)
    parser = CodeParser()
    first = parser._resolved_file(str(source))
    expected = source.resolve()
    calls: list[str] = []
    real = os.lstat

    def counting(path, *args, **kwargs):
        calls.append(str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", counting)
    again = parser._resolved_file(str(source))
    assert calls == []
    assert again == first == expected


def test_the_boundary_is_found_once_per_file_and_matches_the_uncached_answer(tmp_path):
    source = _repo(tmp_path)
    parser = CodeParser()
    boundary = parser._import_repo_boundary(str(source))
    assert boundary == source.parents[4]  # the directory holding .git
    assert (tmp_path.resolve() / "repo" / ".git").is_dir()
    assert str(source) in parser._boundary_cache
    assert parser._import_repo_boundary(str(source)) == boundary


def test_a_configured_repo_root_is_returned_as_it_always_was(tmp_path):
    source = _repo(tmp_path)
    root = source.parents[4]
    parser = CodeParser(root)
    assert parser._import_repo_boundary(str(source)) == root.resolve()
    assert parser._boundary_cache == {}  # nothing to remember: no probing was done


def test_clear_caches_drops_the_memos(tmp_path):
    source = _repo(tmp_path)
    parser = CodeParser()
    parser._import_repo_boundary(str(source))
    parser._resolved_file(str(source))
    assert parser._resolved_file_cache and parser._boundary_cache
    parser.clear_caches(release_memory=False)
    assert not parser._resolved_file_cache and not parser._boundary_cache


def test_java_source_roots_are_unchanged(tmp_path):
    source = _repo(tmp_path)
    test_dir = source.parents[3] / "test" / "java" / "acme"
    test_dir.mkdir(parents=True)
    test_file = test_dir / "OrderTest.java"
    test_file.write_text("package acme;\nclass OrderTest {}\n")
    parser = CodeParser()
    own, siblings = parser._java_source_roots(str(test_file))
    assert own == source.parents[3] / "test" / "java"
    assert siblings == [source.parents[3] / "main" / "java"]
    again = parser._java_source_roots(str(test_file))
    assert again == (own, siblings)
