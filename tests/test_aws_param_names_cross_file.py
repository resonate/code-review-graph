"""A call whose resource is a parameter is named from callers in OTHER files (round 10, task B).

``lib.py`` holds ``def list_all(bucket)`` that reads ``Bucket=bucket``; ``app.py`` imports it and
calls it. ``app.py`` names no SDK, so the build never reads it and wrote no caller row: the
post-build pass reads those call lines late with the build's caller rules. Every caller must pass
a static value; a non-static one, a test caller, a splat, a missing argument or a cap leaves the
row ``name_is_parameter``. Nothing is invented.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from code_review_graph import aws_param_names
from code_review_graph.graph import GraphStore
from code_review_graph.parser import CodeParser

LIB = '''import boto3

s3 = boto3.client("s3")


def list_all(bucket, prefix="p/"):
    return s3.list_objects_v2(Bucket=bucket, Prefix=prefix)
'''

ONE = '''from lib import list_all

BUCKET = "bucket-const"


def run():
    list_all(BUCKET)
'''

TWO = '''from lib import list_all


def other():
    list_all("bucket-two")
    list_all(bucket="bucket-three")
'''

DYNAMIC = '''from lib import list_all


def third(name):
    list_all(name)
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


def _run(tmp_path: Path, files: dict[str, str], function: str = "list_all") -> dict[str, Any]:
    store = _store(tmp_path, files)
    try:
        aws_param_names.resolve_param_names(store._conn, repo_root=str(tmp_path.resolve()))
        rows = store._conn.execute(
            "SELECT extra FROM edges WHERE kind = 'REFERENCES' AND json_valid(extra) "
            "AND json_extract(extra, '$.parameter_function') = ?", (function,),
        ).fetchall()
        assert len(rows) == 1
        return json.loads(rows[0][0])
    finally:
        store.close()


def test_single_caller_in_another_file_names_the_call(tmp_path: Path) -> None:
    info = _run(tmp_path, {"lib.py": LIB, "app.py": ONE})
    assert list(info["resolved_names"].values()) == ["bucket-const"]
    assert list(info["resolved_names"]) == ["app.run:7"]
    assert info["target_source"] == "parameter_callers"
    assert info["cross_file_sites"] == 1 and info["call_sites"] == 1
    assert info["bound_via"].endswith("lib.py::list_all(bucket)")
    assert info["confidence"] == 0.4 and info["unresolved"] is True


def test_several_callers_in_two_files_all_static(tmp_path: Path) -> None:
    info = _run(tmp_path, {"lib.py": LIB, "app.py": ONE, "more.py": TWO})
    assert sorted(info["resolved_names"].values()) == [
        "bucket-const", "bucket-three", "bucket-two",
    ]
    assert info["cross_file_sites"] == 3 and info["call_sites"] == 3


def test_one_non_static_caller_leaves_the_row_unresolved(tmp_path: Path) -> None:
    info = _run(tmp_path, {"lib.py": LIB, "app.py": ONE, "dyn.py": DYNAMIC})
    assert "resolved_names" not in info and "cross_file_sites" not in info
    assert info["unresolved_reason"] == "name_is_parameter" and info["confidence"] == 0.6


def test_a_splat_or_a_missing_argument_is_not_guessed(tmp_path: Path) -> None:
    for call in ("list_all(*a)", "list_all()"):
        info = _run(tmp_path / call[9:11], {
            "lib.py": LIB, "app.py": ONE.replace("list_all(BUCKET)", call),
        })
        assert "resolved_names" not in info


def test_a_test_file_caller_is_never_read_late(tmp_path: Path) -> None:
    info = _run(tmp_path, {"lib.py": LIB, "tests/test_lib.py": ONE})
    assert "resolved_names" not in info


def test_a_cross_file_cycle_terminates_unresolved(tmp_path: Path) -> None:
    lib = LIB + '''

def again(name):
    from app import run
    run(name)
'''
    app = '''from lib import list_all, again


def run(bucket):
    list_all(bucket)
    again("x")
'''
    info = _run(tmp_path, {"lib.py": lib, "app.py": app})
    assert "resolved_names" not in info


def test_the_late_site_cap_leaves_the_row_unresolved(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(aws_param_names, "MAX_LATE_SITES", 1)
    info = _run(tmp_path, {"lib.py": LIB, "app.py": ONE, "more.py": TWO})
    assert "resolved_names" not in info


def test_without_a_repo_root_nothing_is_read_late(tmp_path: Path) -> None:
    store = _store(tmp_path, {"lib.py": LIB, "app.py": ONE})
    try:
        aws_param_names.resolve_param_names(store._conn)
        row = store._conn.execute(
            "SELECT extra FROM edges WHERE json_extract(extra, '$.parameter_function') = 'list_all'"
        ).fetchone()
        assert "resolved_names" not in json.loads(row[0])
    finally:
        store.close()


def test_same_name_callers_in_two_files_keep_both_names(tmp_path: Path) -> None:
    other = ONE.replace("bucket-const", "bucket-other")
    info = _run(tmp_path, {"lib.py": LIB, "app.py": ONE, "web/app.py": other})
    assert sorted(info["resolved_names"].values()) == ["bucket-const", "bucket-other"]
    assert sorted(info["resolved_names"]) == ["app.run:7", "web.app.run:7"]


def test_the_late_pass_is_idempotent_and_resets(tmp_path: Path) -> None:
    store = _store(tmp_path, {"lib.py": LIB, "app.py": ONE})
    root = str(tmp_path.resolve())
    try:
        aws_param_names.resolve_param_names(store._conn, repo_root=root)
        q = ("SELECT extra FROM edges WHERE json_extract(extra, '$.parameter_function') "
             "= 'list_all'")
        first = store._conn.execute(q).fetchone()[0]
        aws_param_names.resolve_param_names(store._conn, repo_root=root)
        assert store._conn.execute(q).fetchone()[0] == first
        (tmp_path / "app.py").write_text(DYNAMIC, encoding="utf-8")
        nodes, edges = CodeParser(tmp_path.resolve()).parse_file(tmp_path.resolve() / "app.py")
        store.store_file_nodes_edges(str(tmp_path.resolve() / "app.py"), nodes, edges)
        store.resolve_bare_call_targets()
        aws_param_names.resolve_param_names(store._conn, repo_root=root)
        after = json.loads(store._conn.execute(q).fetchone()[0])
        assert "resolved_names" not in after and "cross_file_sites" not in after
    finally:
        store.close()
