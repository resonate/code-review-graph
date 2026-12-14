"""A Java overload that delegates to a sibling overload is not a self-call.

Round 14 (task B, defect 1). ``get(id)`` calling ``get(id, false)`` shares its
name with the caller, so at parse time it looks like recursion and was bound to
the caller itself (a wrong EXTRACTED self-edge that also hid the callers of the
other overload). The collided definitions of a Java name are overloads, so the
call now waits for the settle pass, which picks the overload by argument count.
Real recursion still binds to the method itself when its arity names it.
"""

from __future__ import annotations

import json
from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.tools.build import build_or_update_graph


def _build(root: Path, files: dict[str, str]) -> GraphStore:
    root = root.resolve()
    (root / ".code-review-graph").mkdir(parents=True, exist_ok=True)
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    result = build_or_update_graph(full_rebuild=True, repo_root=str(root))
    assert result["status"] == "ok", result
    return GraphStore(get_db_path(root))


def _call_at(store: GraphStore, line: int) -> dict:
    rows = store._conn.execute(
        "SELECT source_qualified, target_qualified, extra, confidence_tier FROM edges "
        "WHERE kind = 'CALLS' AND line = ?",
        (line,),
    ).fetchall()
    assert len(rows) == 1, [dict(r) for r in rows]
    row = rows[0]
    return {
        "source": row["source_qualified"],
        "target": row["target_qualified"],
        "extra": json.loads(row["extra"] or "{}"),
        "tier": row["confidence_tier"],
    }


def _params(store: GraphStore, qualified: str) -> str:
    row = store._conn.execute(
        "SELECT params FROM nodes WHERE qualified_name = ?", (qualified,),
    ).fetchone()
    return row["params"]


METRICS = """\
package p;

public class Metrics {
    public String getMetrics(String id) {
        return getMetrics(id, false);
    }

    public String getMetrics(String id, boolean force) {
        return id + force;
    }
}
"""


def test_a_delegating_overload_calls_the_other_overload_not_itself(tmp_path):
    store = _build(tmp_path, {"src/p/Metrics.java": METRICS})
    try:
        row = _call_at(store, 5)
        target_params = _params(store, row["target"])
        source_params = _params(store, row["source"])
    finally:
        store.close()

    assert row["source"] != row["target"]
    assert source_params == "(String id)"
    assert target_params == "(String id, boolean force)"
    assert row["extra"]["overload_by_arity"] is True


def test_the_longer_overload_gets_the_delegating_call_as_a_caller(tmp_path):
    store = _build(tmp_path, {"src/p/Metrics.java": METRICS})
    try:
        callers = [
            row["source_qualified"]
            for row in store._conn.execute(
                "SELECT e.source_qualified FROM edges e JOIN nodes n "
                "ON n.qualified_name = e.target_qualified "
                "WHERE e.kind = 'CALLS' AND n.params = '(String id, boolean force)'"
            )
        ]
    finally:
        store.close()

    assert len(callers) == 1
    assert callers[0].endswith("Metrics.getMetrics")


def test_real_recursion_in_an_overloaded_method_still_binds_to_itself(tmp_path):
    store = _build(tmp_path, {
        "src/p/Sum.java": (
            "package p;\n\n"
            "public class Sum {\n"
            "    public int sum(int n) {\n"
            "        return n == 0 ? 0 : n + sum(n - 1);\n"
            "    }\n"
            "\n"
            "    public int sum(int a, int b) {\n"
            "        return a + b;\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        row = _call_at(store, 5)
    finally:
        store.close()

    assert row["source"] == row["target"]
    assert row["extra"]["overload_by_arity"] is True


def test_recursion_beside_a_same_arity_overload_stays_ambiguous(tmp_path):
    store = _build(tmp_path, {
        "src/p/Walk.java": (
            "package p;\n\n"
            "public class Walk {\n"
            "    public int walk(int n) {\n"
            "        return walk(n - 1);\n"
            "    }\n"
            "\n"
            "    public int walk(String s) {\n"
            "        return s.length();\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        row = _call_at(store, 5)
    finally:
        store.close()

    assert row["tier"] == "AMBIGUOUS"
    assert row["source"] != row["target"]
    assert len(row["extra"]["ambiguous_targets"]) == 2


def test_a_single_definition_calling_itself_is_still_recursion(tmp_path):
    store = _build(tmp_path, {
        "src/p/Fact.java": (
            "package p;\n\n"
            "public class Fact {\n"
            "    public int fact(int n) {\n"
            "        return n <= 1 ? 1 : n * fact(n - 1);\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        row = _call_at(store, 5)
    finally:
        store.close()

    assert row["source"] == row["target"]
