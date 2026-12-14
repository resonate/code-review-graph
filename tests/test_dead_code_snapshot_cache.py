"""refactor_tool dead_code: one computation per graph state, replies unchanged.

Pins the snapshot cache in ``tools/refactor_tools.py`` and the per-file / per-target
memoisation in ``refactor.find_dead_code``.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest

import code_review_graph.tools.refactor_tools as rt
from code_review_graph.analysis_snapshot import RESULTS
from code_review_graph.graph import GraphStore
from code_review_graph.graph_counts import graph_stamp
from code_review_graph.paging import make_scope, paginate
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.refactor import (
    DEAD_CODE_CONFIDENCE,
    dead_code_reasons,
    find_dead_code,
    source_signature,
)


def _fn(store, path, name, line, kind="Function"):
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
    for sub in ("src/a.py", "src/b.py", "src/card.stories.py", "src/gen.py"):
        (root / sub).write_text("x = 1\n", encoding="utf-8")
    for i in range(12):
        path = (root / ("src/a.py" if i % 2 else "src/b.py")).as_posix()
        _fn(store, path, f"unused{i:02d}", i * 3 + 1)
    for i in range(4):  # test-support symbols
        _fn(store, (root / "src/card.stories.py").as_posix(), f"support{i}", i * 3 + 1)
    gen = (root / "src/gen.py").as_posix()
    _fn(store, gen, "plain_dead", 1)
    # A called function and a class reached only through a dotted member call.
    a = (root / "src/a.py").as_posix()
    _fn(store, a, "called", 100)
    _fn(store, a, "Widget", 200, kind="Class")
    _fn(store, a, "caller", 300)
    store.upsert_edge(EdgeInfo(kind="CALLS", source=f"{a}::caller", target="called",
                               file_path=a, line=301))
    for line in (302, 303):  # same target on several edges
        store.upsert_edge(EdgeInfo(kind="CALLS", source=f"{a}::caller",
                                   target="mod.Widget.make", file_path=a, line=line))
    store.commit()
    yield root, store
    store.close()
    RESULTS.clear()
    shutil.rmtree(tmp, ignore_errors=True)


def _old_path(root, store, size, cursor=None, **filters):
    """What the tool did before the cache: find_dead_code, paginate, annotate."""
    all_dead = find_dead_code(store, root=root, **filters)
    page = paginate(
        all_dead, size, rt._MAX_REFACTOR_RESULTS, cursor,
        scope=make_scope("refactor_tool", mode="dead_code",
                         kind=filters.get("kind"), file_pattern=filters.get("file_pattern")),
        stamp=graph_stamp(store),
    )
    dead = [{**r, "reason": reason}
            for r, reason in zip(page.items, dead_code_reasons(store, page.items))]
    return {
        "dead_code": dead, "total": page.total,
        "test_support_total": sum(1 for d in all_dead if d.get("test_support")),
        "confidence": DEAD_CODE_CONFIDENCE, "truncated": page.truncated,
        **page.fields(),
    }


def _call(root, **kw):
    return rt.refactor_func(mode="dead_code", repo_root=str(root), **kw)


def _same(new, old):
    for key, value in old.items():
        assert new[key] == value, key


def test_pages_match_uncached_logic(repo):
    root, store = repo
    old_cursor = new_cursor = None
    seen = []
    while True:
        old = _old_path(root, store, 5, old_cursor)
        new = _call(root, max_results=5, cursor=new_cursor)
        _same(new, old)
        seen += [r["qualified_name"] for r in new["dead_code"]]
        old_cursor, new_cursor = old.get("next_cursor"), new.get("next_cursor")
        if not new_cursor:
            break
    assert len(seen) == new["total"] == len(set(seen)) >= 16
    assert new["test_support_total"] == 4
    names = {q.rsplit("::", 1)[-1] for q in seen}
    assert "Widget" not in names and "called" not in names
    assert {"unused00", "support0", "plain_dead"} <= names


@pytest.mark.parametrize("filters", [{"kind": "Class"}, {"file_pattern": "stories"}])
def test_filters_are_part_of_the_key(repo, filters):
    root, store = repo
    full = _call(root, max_results=150)
    filtered = _call(root, max_results=150, **filters)
    _same(filtered, _old_path(root, store, 150, **filters))
    assert filtered["total"] < full["total"]
    again = _call(root, max_results=150)
    assert again["dead_code"] == full["dead_code"]


def test_one_computation_for_pages_and_sizes(repo, monkeypatch):
    root, _ = repo
    calls = []
    real = rt.find_dead_code
    monkeypatch.setattr(rt, "find_dead_code", lambda *a, **k: calls.append(1) or real(*a, **k))
    first = _call(root, max_results=3)
    _call(root, max_results=3, cursor=first["next_cursor"])
    _call(root, max_results=7)
    assert len(calls) == 1


def test_graph_change_misses(repo, monkeypatch):
    root, store = repo
    before = _call(root, max_results=150)["total"]
    _fn(store, (root / "src/b.py").as_posix(), "brand_new_dead", 500)
    store.commit()
    assert _call(root, max_results=150)["total"] == before + 1


def test_source_edit_not_seen_by_graph_is_honoured(repo):
    root, _ = repo
    gen = root / "src/gen.py"
    first = _call(root, max_results=150)
    assert any(r["name"] == "plain_dead" for r in first["dead_code"])
    gen.write_text("# Generated from X.g4 by ANTLR 4.13\nx = 1\n", encoding="utf-8")
    os.utime(gen, ns=(1, 1))
    second = _call(root, max_results=150)
    assert not any(r["name"] == "plain_dead" for r in second["dead_code"])
    assert second["total"] == first["total"] - 1


def test_source_signature_tracks_files(tmp_path):
    f = tmp_path / "f.txt"
    missing = str(tmp_path / "none")
    f.write_text("a")
    one = source_signature([str(f), missing])
    f.write_text("ab")
    assert source_signature([str(f), missing]) != one
