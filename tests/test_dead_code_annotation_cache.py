"""refactor_tool dead_code: annotation and counts are computed once per graph state."""

from __future__ import annotations

import copy
import os
import shutil
import tempfile
from pathlib import Path

import pytest

import code_review_graph.refactor as refactor_mod
import code_review_graph.tools.refactor_tools as rt
from code_review_graph.analysis_snapshot import RESULTS
from code_review_graph.graph import GraphStore
from code_review_graph.parser import EdgeInfo, NodeInfo


def _node(store, path, name, line, kind="Function"):
    store.upsert_node(NodeInfo(
        kind=kind, name=name, file_path=path, line_start=line, line_end=line + 1,
        language="python",
    ))


@pytest.fixture
def repo():
    RESULTS.clear()
    tmp = tempfile.mkdtemp()
    root = Path(tmp).resolve()
    (root / ".git").mkdir()
    (root / ".code-review-graph").mkdir()
    (root / "src").mkdir()
    store = GraphStore(str(root / ".code-review-graph" / "graph.db"))
    for sub in ("src/a.py", "src/card.stories.py"):
        (root / sub).write_text("x = 1\n", encoding="utf-8")
    a = (root / "src/a.py").as_posix()
    for i in range(14):
        _node(store, a, f"unused{i:02d}", i * 3 + 1)
    for i in range(3):
        _node(store, (root / "src/card.stories.py").as_posix(), f"support{i}", i * 3 + 1)
    # A dotted method whose parent type has an implementor.
    _node(store, a, "Iface", 200, kind="Class")
    _node(store, a, "Iface.run", 210)
    _node(store, a, "Impl", 220, kind="Class")
    store.upsert_edge(EdgeInfo(kind="IMPLEMENTS", source=f"{a}::Impl", target=f"{a}::Iface",
                               file_path=a, line=220))
    store.commit()
    yield root, store, a
    store.close()
    RESULTS.clear()
    shutil.rmtree(tmp, ignore_errors=True)


def _call(root, **kw):
    return rt.refactor_func(mode="dead_code", repo_root=str(root), **kw)


def _spy(monkeypatch):
    calls = []
    real = refactor_mod.dead_code_reasons
    monkeypatch.setattr(
        refactor_mod, "dead_code_reasons", lambda *a, **k: calls.append(1) or real(*a, **k),
    )
    return calls


def _walk(root, size=4):
    rows, cursor, last = [], None, None
    while True:
        last = _call(root, max_results=size, cursor=cursor)
        rows += last["dead_code"]
        cursor = last.get("next_cursor")
        if not cursor:
            return rows, last


def test_repeat_calls_do_not_reannotate(repo, monkeypatch):
    root, _, _ = repo
    calls = _spy(monkeypatch)
    first = _call(root, max_results=5)
    second = _call(root, max_results=5, cursor=first["next_cursor"])
    _call(root, max_results=5)
    assert len(calls) == 1
    assert first["counts_by_reason"] == second["counts_by_reason"]
    assert first["counts_by_reason"]["interface_method_declaration_check_implementation"] == 1


def test_source_edit_invalidates(repo, monkeypatch):
    root, _, _ = repo
    calls = _spy(monkeypatch)
    _call(root, max_results=5)
    _call(root, max_results=5)
    assert len(calls) == 1
    src = root / "src" / "a.py"
    stat = src.stat()
    src.write_text("x = 1\n# edited so the size changes\n", encoding="utf-8")
    os.utime(src, (stat.st_atime, stat.st_mtime + 10))
    _call(root, max_results=5)
    assert len(calls) == 2


def test_cursor_walk_same_with_and_without_cache(repo):
    root, _, _ = repo
    cached_rows, cached_last = _walk(root)
    cached_counts = (cached_last["counts_by_reason"], cached_last["counts_by_kind_group"],
                     cached_last["test_support_total"], cached_last["total"])
    RESULTS.clear()
    original = rt.cached_on_snapshot
    rt.cached_on_snapshot = lambda store, name, args, compute: compute()
    try:
        plain_rows, plain_last = _walk(root)
    finally:
        rt.cached_on_snapshot = original
    assert cached_rows == plain_rows and len(cached_rows) >= 15
    assert cached_counts == (plain_last["counts_by_reason"], plain_last["counts_by_kind_group"],
                             plain_last["test_support_total"], plain_last["total"])
    assert sum(cached_counts[0].values()) == cached_counts[3]


def test_cached_rows_are_not_mutated(repo):
    root, store, _ = repo
    first = _call(root, max_results=150)
    first["counts_by_reason"]["no_callers"] = -1  # a caller editing its reply
    first["dead_code"][0]["name"] = "tampered"
    again = _call(root, max_results=150)
    assert again["counts_by_reason"]["no_callers"] > 0
    assert again["dead_code"][0]["name"] != "tampered"
    base = rt._dead_code_rows(store, None, None, root)
    assert all("reason" not in row for row in base)
    before = copy.deepcopy(base)
    _call(root, max_results=150)
    assert rt._dead_code_rows(store, None, None, root) == before
