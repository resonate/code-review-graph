"""A call whose resource is a parameter is named by the static values every caller passes.

``def get_results(bucket): s3.list_objects_v2(Bucket=bucket)`` called as ``get_results("a")`` and
``get_results("b")`` names ``a`` and ``b`` (per call site, ``target_source: parameter_callers``).
One caller that passes a variable, a call the graph sees but no caller row covers, or a function
nobody calls leaves the row ``name_is_parameter``. A parameter handed on from another function's
parameter is followed one more hop, never more.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from code_review_graph import aws_param_names
from code_review_graph.graph import GraphStore
from code_review_graph.parser import CodeParser

ALL_STATIC = '''import boto3

s3 = boto3.client("s3")
DEV = "bucket-dev"


def list_all(bucket, prefix):
    return s3.list_objects_v2(Bucket=bucket, Prefix=prefix)


def get_results(bucket):
    return list_all(bucket, "p/")


def main():
    get_results(DEV)
    get_results("bucket-prod")
'''

ONE_DYNAMIC = ALL_STATIC + '''

def other(name):
    get_results(name)
'''

NEVER_CALLED = '''import boto3

s3 = boto3.client("s3")


def lonely(bucket):
    return s3.list_objects_v2(Bucket=bucket)
'''

THREE_HOPS = ALL_STATIC.replace(
    "def main():", "def top(bucket):\n    get_results(bucket)\n\n\ndef main():",
) + '''
    top("bucket-three")
'''


def _store(tmp_path: Path, files: dict[str, str]) -> GraphStore:
    root = tmp_path.resolve()
    (root / ".git").mkdir(parents=True, exist_ok=True)
    parser = CodeParser(root)
    store = GraphStore(root / "graph.db")
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
        nodes, edges = parser.parse_file(root / rel)
        store.store_file_nodes_edges(str(root / rel), nodes, edges)
    store.resolve_bare_call_targets()
    return store


def _sink(store: GraphStore, function: str) -> dict[str, Any]:
    rows = store._conn.execute(
        "SELECT extra FROM edges WHERE kind = 'REFERENCES' AND json_valid(extra) "
        "AND json_extract(extra, '$.parameter_function') = ?", (function,),
    ).fetchall()
    assert len(rows) == 1
    return json.loads(rows[0][0])


def _resolve(tmp_path: Path, text: str, function: str) -> dict[str, Any]:
    store = _store(tmp_path, {"mod.py": text})
    try:
        aws_param_names.resolve_param_names(store._conn)
        return _sink(store, function)
    finally:
        store.close()


def test_every_caller_static_names_the_call_per_site(tmp_path: Path) -> None:
    store = _store(tmp_path, {"mod.py": ALL_STATIC})
    try:
        result = aws_param_names.resolve_param_names(store._conn)
        assert result["resolved"] == 1
        direct = _sink(store, "list_all")
        assert sorted(direct["resolved_names"].values()) == ["bucket-dev", "bucket-prod"]
        assert direct["target_source"] == "parameter_callers"
        assert direct["call_sites"] == 1 and direct["confidence"] == 0.3
        assert direct["unresolved"] is True
    finally:
        store.close()


def test_two_hops_are_followed_and_the_caller_rows_say_so(tmp_path: Path) -> None:
    store = _store(tmp_path, {"mod.py": ALL_STATIC})
    try:
        rows = store._conn.execute(
            "SELECT extra FROM edges WHERE json_extract(extra, '$.target_source') = 'parameter'"
        ).fetchall()
        infos = [json.loads(r[0]) for r in rows]
        assert {i["resource"] for i in infos} == {"bucket-dev", "bucket-prod"}
        hop2 = [i for i in infos if i.get("hops") == 2]
        assert hop2 and hop2[0]["via_parameter"] == "get_results(bucket)"
        assert hop2[0]["confidence"] == 0.3
    finally:
        store.close()


def test_one_caller_with_a_variable_leaves_the_row_unresolved(tmp_path: Path) -> None:
    info = _resolve(tmp_path, ONE_DYNAMIC, "list_all")
    assert "resolved_names" not in info
    assert info["unresolved_reason"] == "name_is_parameter" and info["confidence"] == 0.6


def test_a_function_nobody_calls_stays_unresolved(tmp_path: Path) -> None:
    info = _resolve(tmp_path, NEVER_CALLED, "lonely")
    assert "resolved_names" not in info and info["unresolved_reason"] == "name_is_parameter"


def test_a_third_hop_is_not_followed(tmp_path: Path) -> None:
    info = _resolve(tmp_path, THREE_HOPS, "list_all")
    assert "resolved_names" not in info


def test_the_pass_is_idempotent_and_clears_when_a_caller_changes(tmp_path: Path) -> None:
    store = _store(tmp_path, {"mod.py": ALL_STATIC})
    try:
        aws_param_names.resolve_param_names(store._conn)
        first = _sink(store, "list_all")
        aws_param_names.resolve_param_names(store._conn)
        assert _sink(store, "list_all") == first
        store._conn.execute(
            "DELETE FROM edges WHERE json_extract(extra, '$.target_source') = 'parameter'"
        )
        aws_param_names.resolve_param_names(store._conn)
        after = _sink(store, "list_all")
        assert "resolved_names" not in after and after["confidence"] == 0.6
    finally:
        store.close()


def test_rows_that_were_resolved_are_unchanged(tmp_path: Path) -> None:
    literal = '\n\ndef lit():\n    s3.get_object(Bucket="x-lit", Key="k")\n'
    store = _store(tmp_path, {"mod.py": ALL_STATIC + literal})
    try:
        before = store._conn.execute(
            "SELECT line, extra FROM edges WHERE json_extract(extra, '$.resource') = 'x-lit'"
        ).fetchall()
        aws_param_names.resolve_param_names(store._conn)
        after = store._conn.execute(
            "SELECT line, extra FROM edges WHERE json_extract(extra, '$.resource') = 'x-lit'"
        ).fetchall()
        assert [tuple(r) for r in before] == [tuple(r) for r in after] and before
        assert json.loads(after[0][1])["confidence"] == 1.0
    finally:
        store.close()
