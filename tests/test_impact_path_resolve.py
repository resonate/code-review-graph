"""The impact-radius path resolver matches the old one with one preload (loop 7, round A).

``get_impact_radius`` used to scan the nodes table twice per changed file. The
resolver in ``tools/path_resolve.py`` reads the distinct paths once and must
return exactly what ``_common._resolve_graph_file_paths_with_unmatched`` does.
"""

from __future__ import annotations

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.parser import NodeInfo
from code_review_graph.tools._common import _resolve_graph_file_paths_with_unmatched as old
from code_review_graph.tools.path_resolve import resolve_graph_file_paths_with_unmatched as new


@pytest.fixture
def graph(tmp_path):
    store = GraphStore(tmp_path / "graph.db")
    root = tmp_path / "repo"
    rels = [
        "src/app.py", "lib/src/app.py", "src/Mixed/Case.py", "util.py", "pkg/util.py",
        "a_b.py", "aXb.py", "100%.py", "other/deep/mod.py",
    ]
    for rel in rels:
        p = (root / rel).as_posix()
        store.upsert_node(NodeInfo("File", p, p, 1, 3, "python"))
        store.upsert_node(NodeInfo("Function", "f", p, 1, 3, "python"))
    # A graph built with repo-relative paths as well.
    store.upsert_node(NodeInfo("File", "rel/only.py", "rel/only.py", 1, 3, "python"))
    store.commit()
    yield store, root
    store.close()


CASES = [
    ["src/app.py"],
    ["extra/leading/src/app.py"],
    ["{root}/src/app.py"],
    ["util.py"],
    ["nope.py"],
    ["nope.py", "nope.py", "src/app.py"],
    ["src/mixed/case.py"],
    ["SRC/MIXED/CASE.PY"],
    ["app.py"],
    ["a_b.py", "100%.py"],
    ["rel/only.py"],
    ["src\\app.py"],
    ["/elsewhere/src/app.py"],
    ["bad\nname.py"],
    [],
]


@pytest.mark.parametrize("files", CASES, ids=[str(c) for c in CASES])
def test_new_resolver_matches_old_output_and_order(graph, files):
    store, root = graph
    files = [f.format(root=root.as_posix()) for f in files]
    assert new(store, root, files) == old(store, root, files)


def test_unmatched_list_and_total_are_reported(graph):
    store, root = graph
    resolved, unmatched = new(store, root, ["src/app.py", "ghost.py", "ghost.py", "x/y.py"])
    assert unmatched == ["ghost.py", "x/y.py"]
    assert (root / "src/app.py").as_posix() in resolved


def test_a_suffix_of_another_path_matches_every_path_ending_with_it(graph):
    store, root = graph
    resolved, _ = new(store, root, ["src/app.py"])
    assert {(root / "src/app.py").as_posix(), (root / "lib/src/app.py").as_posix()} <= set(resolved)


def test_one_preload_and_no_per_file_like_query(graph):
    store, root = graph
    seen: list[str] = []

    class Spy:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args):
            seen.append(sql)
            return self._conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    real = store._conn
    store._conn = Spy(real)
    try:
        new(store, root, [f"src/f{i}.py" for i in range(50)] + ["src/app.py"])
    finally:
        store._conn = real
    assert len(seen) == 1
    assert "DISTINCT file_path" in seen[0]
    assert not any("LIKE" in s for s in seen)


def test_the_graph_paths_are_read_once_while_the_graph_is_unchanged(graph, monkeypatch):
    """Reading them touches the whole nodes index, which is slow on a network disk."""
    from code_review_graph.tools import path_resolve

    store, root = graph
    path_resolve.clear_graph_paths_memo()
    queries: list[str] = []
    real = store._conn

    class Spy:
        def execute(self, sql, *args):
            queries.append(sql)
            return real.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(real, name)

    monkeypatch.setattr(store, "_conn", Spy())
    first = new(store, root, ["src/app.py", "nope.py"])
    second = new(store, root, ["src/app.py", "nope.py"])
    assert first == second
    assert sum("DISTINCT file_path" in q for q in queries) == 1


def test_a_changed_graph_is_read_again(graph):
    from code_review_graph.tools import path_resolve

    store, root = graph
    path_resolve.clear_graph_paths_memo()
    before = new(store, root, ["brand/new.py"])
    assert before == ([], ["brand/new.py"])
    p = (root / "brand/new.py").as_posix()
    store.upsert_node(NodeInfo("File", p, p, 1, 3, "python"))
    store.commit()
    assert new(store, root, ["brand/new.py"]) == ([p], [])
