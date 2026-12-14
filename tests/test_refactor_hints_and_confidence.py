"""Loop 4 group B: refactor hints keyed by mode, dead_code confidence, cap echo."""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import patch

from code_review_graph.graph import GraphStore
from code_review_graph.hints import SessionState, generate_hints
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.refactor import DEAD_CODE_CONFIDENCE
from code_review_graph.tools.refactor_tools import refactor_func


def _steps(result):
    return " ".join(s["suggestion"] for s in generate_hints(
        "refactor_tool", result, SessionState())["next_steps"])


def test_dead_code_and_suggest_hints_do_not_mention_rename():
    assert "rename" not in _steps({"dead_code": []})
    assert "rename" not in _steps({"suggestions": []})
    assert "rename" in _steps({"edits": []})


def test_empty_related_and_warnings_omitted():
    hints = generate_hints("refactor_tool", {"dead_code": []}, SessionState())
    assert set(hints) == {"next_steps"}


def test_warnings_kept_when_present():
    hints = generate_hints("detect_changes_tool", {"risk_score": 0.9}, SessionState())
    assert hints["warnings"]


def _store_with_dead(tmp: str) -> GraphStore:
    store = GraphStore(str(Path(tmp) / "g.db"))
    f = str(Path(tmp) / "A.java")
    store.upsert_node(NodeInfo(
        kind="File", name=f, file_path=f, line_start=1, line_end=9, language="java"))
    store.upsert_node(NodeInfo(
        kind="Class", name="Repo", file_path=f, line_start=1, line_end=9, language="java"))
    store.upsert_node(NodeInfo(
        kind="Function", name="orphan", file_path=f, line_start=2, line_end=3,
        language="java", parent_name="Repo"))
    store.upsert_node(NodeInfo(
        kind="Class", name="RepoImpl", file_path=f, line_start=5, line_end=9, language="java"))
    store.upsert_edge(EdgeInfo(
        kind="IMPLEMENTS", source=f"{f}::RepoImpl", target=f"{f}::Repo", file_path=f, line=5))
    store.commit()
    return store


def _run(tmp, **kw):
    store = _store_with_dead(tmp)
    with patch("code_review_graph.tools.refactor_tools._get_store",
               return_value=(store, Path(tmp))):
        return refactor_func(mode="dead_code", repo_root=tmp, **kw)


def test_dead_code_confidence_once_and_reasons():
    with tempfile.TemporaryDirectory() as tmp:
        res = _run(tmp)
    assert res["confidence"] == DEAD_CODE_CONFIDENCE
    for term in ("XImpl", "META-INF/services", "HQL/JPQL", "reflection"):
        assert term in res["confidence"]
    assert all("confidence" not in r for r in res["dead_code"])
    reasons = {r["name"]: r["reason"] for r in res["dead_code"]}
    assert reasons["orphan"] == "interface_method_declaration_check_implementation"
    assert "max_results_applied" not in res


def test_max_results_applied_echoed_when_clamped():
    with tempfile.TemporaryDirectory() as tmp:
        res = _run(tmp, max_results=9999)
    assert res["max_results_applied"] == 150
    with tempfile.TemporaryDirectory() as tmp:
        store = _store_with_dead(tmp)
        with patch("code_review_graph.tools.refactor_tools._get_store",
                   return_value=(store, Path(tmp))):
            s = refactor_func(mode="suggest", repo_root=tmp, max_results=500)
    assert s["max_results_applied"] == 150
