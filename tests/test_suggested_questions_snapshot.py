"""get_suggested_questions_tool: runs on an in-memory copy, once per graph state.

On a 116k-edge graph the knowledge-gap stage inside the tool issued tens of thousands of
statements against the file and took 100 s of 113 s; the standalone gaps tool, which runs on an
in-memory copy, took 3.7 s. The questions themselves must not change.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pytest

import code_review_graph.analysis_snapshot as snap
import code_review_graph.tools.analysis_tools as at
from code_review_graph.analysis import generate_suggested_questions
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
    (root / "src/a.py").write_text("x = 1\n", encoding="utf-8")
    a = (root / "src/a.py").as_posix()
    for i in range(12):
        _node(store, a, f"fn{i:02d}", i * 3 + 1)
    for i in range(1, 12):
        store.upsert_edge(EdgeInfo(
            kind="CALLS", source=f"{a}::fn00", target=f"{a}::fn{i:02d}", file_path=a, line=i,
        ))
    store.commit()
    yield root, store
    store.close()
    RESULTS.clear()
    shutil.rmtree(tmp, ignore_errors=True)


def _call(root, **kw):
    return at.get_suggested_questions_func(repo_root=str(root), **kw)


def test_questions_equal_the_direct_analysis(repo):
    root, store = repo
    reply = _call(root)
    direct = generate_suggested_questions(store, include_tests=False, include_generated=False)
    assert reply["questions"] == direct
    assert reply["count"] == len(direct)


def test_the_analysis_runs_on_an_in_memory_copy(repo, monkeypatch):
    root, _ = repo
    used = []
    real = snap.in_memory_snapshot

    def spy(store):
        used.append(1)
        return real(store)

    monkeypatch.setattr(snap, "in_memory_snapshot", spy)
    _call(root)
    assert used, "the analysis must go through in_memory_snapshot"


def test_a_repeat_call_does_not_recompute(repo, monkeypatch):
    root, _ = repo
    calls = []
    real = at.generate_suggested_questions
    monkeypatch.setattr(
        at, "generate_suggested_questions", lambda *a, **k: calls.append(1) or real(*a, **k),
    )
    first = _call(root)
    second = _call(root)
    assert len(calls) == 1
    assert first["questions"] == second["questions"]


def test_a_different_flag_is_a_different_result(repo, monkeypatch):
    root, _ = repo
    calls = []
    real = at.generate_suggested_questions
    monkeypatch.setattr(
        at, "generate_suggested_questions", lambda *a, **k: calls.append(1) or real(*a, **k),
    )
    _call(root, include_tests=False)
    _call(root, include_tests=True)
    assert len(calls) == 2


def test_the_reply_reports_stage_timings(repo):
    root, _ = repo
    stages = _call(root)["stage_ms"]
    for name in ("store_open", "load", "bridge", "hub", "surprise", "gaps", "generate_total"):
        assert name in stages and stages[name] >= 0
