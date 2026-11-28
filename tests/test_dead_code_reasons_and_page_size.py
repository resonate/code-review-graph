"""Round 9 loop 6 task C: dead_code reasons, kind groups, and a bounded standard page.

Every row carries one reason from a closed set, SQL routines are counted apart,
``counts_by_reason`` / ``counts_by_kind_group`` describe the whole list, and a standard
page stops near 40k characters (``size_capped``) while ``next_cursor`` keeps paging.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from code_review_graph.graph import GraphStore
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.refactor import DEAD_CODE_REASONS
from code_review_graph.tools.refactor_tools import refactor_func


def _fn(store, f, name, line, language, parent=None):
    store.upsert_node(NodeInfo(
        kind="Function", name=name, file_path=f, line_start=line, line_end=line + 1,
        language=language, parent_name=parent))


def _file(store, f, language):
    store.upsert_node(NodeInfo(
        kind="File", name=f, file_path=f, line_start=1, line_end=99, language=language))


def _build(tmp: str, extra_functions: int = 0) -> GraphStore:
    store = GraphStore(str(Path(tmp) / "g.db"))
    java = str(Path(tmp) / "src" / "A.java")
    sql = str(Path(tmp) / "db" / "routines.sql")
    helper = str(Path(tmp) / "src" / "e2e" / "Helper.java")
    _file(store, java, "java")
    _file(store, sql, "sql")
    _file(store, helper, "java")
    store.upsert_node(NodeInfo(
        kind="Class", name="Repo", file_path=java, line_start=1, line_end=9, language="java"))
    store.upsert_node(NodeInfo(
        kind="Class", name="RepoImpl", file_path=java, line_start=5, line_end=9,
        language="java"))
    store.upsert_edge(EdgeInfo(
        kind="IMPLEMENTS", source=f"{java}::RepoImpl", target=f"{java}::Repo",
        file_path=java, line=5))
    _fn(store, java, "declared", 2, "java", parent="Repo")
    _fn(store, java, "plainOrphan", 20, "java")
    _fn(store, sql, "refresh_totals", 3, "sql")
    _fn(store, sql, "audit_trigger", 30, "sql")
    _fn(store, helper, "buildFixture", 3, "java")
    for i in range(extra_functions):
        _fn(store, java, f"orphan_with_a_fairly_long_descriptive_name_{i:04d}", 100 + 3 * i,
            "java")
    store.commit()
    return store


def _run(tmp, store=None, **kw):
    store = store or _build(tmp)
    with patch("code_review_graph.tools.refactor_tools._get_store",
               return_value=(store, Path(tmp))):
        return refactor_func(mode="dead_code", repo_root=tmp, **kw)


def test_rows_get_a_reason_from_the_closed_set_and_kind_group():
    with tempfile.TemporaryDirectory() as tmp:
        res = _run(tmp)
    rows = {r["name"]: r for r in res["dead_code"]}
    assert rows["plainOrphan"]["reason"] == "no_callers"
    assert rows["declared"]["reason"] == "interface_method_declaration_check_implementation"
    assert rows["refresh_totals"]["reason"] == "sql_routine"
    assert rows["audit_trigger"]["reason"] == "sql_routine"
    assert rows["buildFixture"]["reason"] == "test_support_code"
    assert {r["reason"] for r in rows.values()} <= set(DEAD_CODE_REASONS)


def test_counts_by_reason_and_kind_group_cover_the_whole_list():
    with tempfile.TemporaryDirectory() as tmp:
        res = _run(tmp, max_results=1)
    assert len(res["dead_code"]) == 1
    assert sum(res["counts_by_reason"].values()) == res["total"]
    assert res["counts_by_reason"]["sql_routine"] == 2
    assert res["counts_by_kind_group"]["sql_routine"] == 2
    assert sum(res["counts_by_kind_group"].values()) == res["total"]


def test_rows_keep_find_dead_code_order_and_keys_plus_reason():
    from code_review_graph.refactor import find_dead_code

    with tempfile.TemporaryDirectory() as tmp:
        store = _build(tmp)
        raw = find_dead_code(store, root=Path(tmp))
        res = _run(tmp, store=store)
    assert [r["qualified_name"] for r in res["dead_code"]] == [r["qualified_name"] for r in raw]
    assert all({k: v for k, v in r.items() if k != "reason"} == o
               for r, o in zip(res["dead_code"], raw))


def test_minimal_rows_keep_reason_and_counts_stay():
    with tempfile.TemporaryDirectory() as tmp:
        res = _run(tmp, detail_level="minimal")
    assert all("reason" in r for r in res["dead_code"])
    assert res["counts_by_reason"]["sql_routine"] == 2


def test_standard_page_stays_near_40k_chars_and_cursor_reads_the_rest():
    with tempfile.TemporaryDirectory() as tmp:
        store = _build(tmp, extra_functions=400)
        first = _run(tmp, store=store, max_results=150)
        size = len(json.dumps(first["dead_code"]))
        assert size < 45_000
        assert first["size_capped"] is True
        assert first["max_results_applied"] == len(first["dead_code"]) < 150
        assert first["truncated"] and first["next_cursor"]
        seen = [r["qualified_name"] for r in first["dead_code"]]
        cursor = first["next_cursor"]
        while cursor:
            page = _run(tmp, store=_build_same(tmp), max_results=150, cursor=cursor)
            seen += [r["qualified_name"] for r in page["dead_code"]]
            cursor = page.get("next_cursor")
    assert len(seen) == len(set(seen)) == first["total"]


def _build_same(tmp: str) -> GraphStore:
    return GraphStore(str(Path(tmp) / "g.db"))


def test_small_page_is_not_size_capped():
    with tempfile.TemporaryDirectory() as tmp:
        res = _run(tmp, max_results=150)
    assert "size_capped" not in res
    assert "max_results_applied" not in res
