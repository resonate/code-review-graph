"""Round 11 loop 9 task B: dead_code reasons for rows that are probably still in use.

Each category has its own closed reason, the row stays in the list (nothing is hidden),
``counts_by_reason`` tallies it, and a plain unused function stays ``no_callers``.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import patch

from code_review_graph.graph import GraphStore
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.refactor import DEAD_CODE_REASONS
from code_review_graph.tools.refactor_tools import refactor_func

NEW_REASONS = {
    "decorated_function_check_registration",
    "nested_function_check_value_use",
    "prototype_method_check_instance_dispatch",
    "bean_accessor_check_reflection",
    "subclass_method_check_base_dispatch",
}


def _fn(store, f, name, start, end=None, language="python", parent=None, params="()",
        extra=None):
    store.upsert_node(NodeInfo(
        kind="Function", name=name, file_path=f, line_start=start, line_end=end or start + 1,
        language=language, parent_name=parent, params=params, extra=extra or {}))


def _build(tmp: str) -> GraphStore:
    store = GraphStore(str(Path(tmp) / "g.db"))
    py = str(Path(tmp) / "svc" / "mod.py")
    js = str(Path(tmp) / "web" / "lib.js")
    java = str(Path(tmp) / "src" / "Bean.java")
    for f, lang in ((py, "python"), (js, "javascript"), (java, "java")):
        store.upsert_node(NodeInfo(
            kind="File", name=f, file_path=f, line_start=1, line_end=500, language=lang))
    # true positive
    _fn(store, py, "plain_unused", 5, 8)
    # decorated with a non-framework decorator
    _fn(store, py, "registered", 10, 13, extra={"decorators": ["my_registry.add"]})
    # nested: an outer function spans it
    _fn(store, py, "outer", 20, 40)
    _fn(store, py, "body", 25, 30)
    # JavaScript prototype method
    _fn(store, js, "Lexer.prototype.mode", 5, 9, language="javascript")
    # Java: a short bean accessor, a long getter-named method, a setter with two params
    store.upsert_node(NodeInfo(
        kind="Class", name="Bean", file_path=java, line_start=1, line_end=90, language="java"))
    _fn(store, java, "getName", 3, 5, language="java", parent="Bean")
    _fn(store, java, "setName", 6, 8, language="java", parent="Bean", params="(String n)")
    _fn(store, java, "getHeavyThing", 10, 40, language="java", parent="Bean")
    _fn(store, java, "setBoth", 42, 44, language="java", parent="Bean", params="(int a, int b)")
    # method of a subclass
    store.upsert_node(NodeInfo(
        kind="Class", name="Child", file_path=py, line_start=50, line_end=80,
        language="python"))
    store.upsert_node(NodeInfo(
        kind="Class", name="Base", file_path=py, line_start=90, line_end=95, language="python"))
    store.upsert_edge(EdgeInfo(
        kind="INHERITS", source=f"{py}::Child", target=f"{py}::Base", file_path=py, line=50))
    _fn(store, py, "Child.hook", 55, 58, parent="Child")
    # method of a class with no base: stays no_callers
    store.upsert_node(NodeInfo(
        kind="Class", name="Solo", file_path=py, line_start=100, line_end=120,
        language="python"))
    _fn(store, py, "Solo.helper", 105, 108, parent="Solo")
    store.commit()
    return store


def _run(tmp, store, **kw):
    with patch("code_review_graph.tools.refactor_tools._get_store",
               return_value=(store, Path(tmp))):
        return refactor_func(mode="dead_code", repo_root=tmp, **kw)


def _rows():
    with tempfile.TemporaryDirectory() as tmp:
        store = _build(tmp)
        res = _run(tmp, store)
        store.close()
    return res, {r["name"]: r["reason"] for r in res["dead_code"]}


def test_new_reasons_are_in_the_closed_set():
    assert NEW_REASONS <= set(DEAD_CODE_REASONS)
    assert DEAD_CODE_REASONS[0] == "no_callers"


def test_each_category_gets_its_own_reason():
    _res, reasons = _rows()
    assert reasons["registered"] == "decorated_function_check_registration"
    assert reasons["body"] == "nested_function_check_value_use"
    assert reasons["Lexer.prototype.mode"] == "prototype_method_check_instance_dispatch"
    assert reasons["getName"] == "bean_accessor_check_reflection"
    assert reasons["setName"] == "bean_accessor_check_reflection"
    assert reasons["Child.hook"] == "subclass_method_check_base_dispatch"


def test_true_positives_stay_no_callers():
    _res, reasons = _rows()
    for name in ("plain_unused", "outer", "Solo.helper", "getHeavyThing", "setBoth"):
        assert reasons[name] == "no_callers", name


def test_rows_are_kept_and_counted_not_hidden():
    res, reasons = _rows()
    assert res["total"] == len(reasons) == sum(res["counts_by_reason"].values())
    for reason in NEW_REASONS:
        assert res["counts_by_reason"][reason] >= 1, reason
    assert {r["reason"] for r in res["dead_code"]} <= set(DEAD_CODE_REASONS)
