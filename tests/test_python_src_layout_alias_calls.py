"""Calls through ``import pkg.mod as m`` reach a ``src/``-layout package (round 12, task 9).

The package lives in ``svc/src/pkg``; its test in ``svc/tests`` imports it by
name. The walk up from the test never meets ``svc/src``, so the aliased module
used to stay unresolved and ``m.run()`` was left a bare name.
"""

from __future__ import annotations

from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build


def _build(tmp_path: Path, files: dict[str, str]) -> GraphStore:
    (tmp_path / ".git").mkdir()
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    store = GraphStore(tmp_path / ".code-review-graph" / "graph.db")
    full_build(tmp_path, store)
    store.resolve_bare_call_targets()
    store.commit()
    return store


def _calls(store: GraphStore, caller: str) -> set[str]:
    return {
        r["target_qualified"].rsplit("/", 1)[-1]
        for r in store._conn.execute(
            "SELECT target_qualified FROM edges WHERE kind='CALLS' "
            "AND source_qualified LIKE ?", (f"%::{caller}",),
        )
    }


def test_aliased_module_call_resolves_in_src_layout(tmp_path: Path) -> None:
    store = _build(tmp_path, {
        "svc/src/pkg/__init__.py": "",
        "svc/src/pkg/mod.py": "def run():\n    return 1\n\ndef other():\n    return 2\n",
        "svc/tests/test_mod.py": (
            "import pkg.mod as m\n\ndef test_run():\n    m.run()\n"
        ),
    })
    assert _calls(store, "test_run") == {"mod.py::run"}


def test_standard_library_name_never_binds_to_src(tmp_path: Path) -> None:
    store = _build(tmp_path, {
        "svc/src/json/__init__.py": "",
        "svc/src/json/mod.py": "def dumps():\n    return 1\n",
        "svc/tests/test_x.py": "import json.mod as m\n\ndef test_x():\n    m.dumps()\n",
    })
    assert "mod.py::dumps" not in _calls(store, "test_x")


def test_nearest_src_wins_and_missing_module_stays_bare(tmp_path: Path) -> None:
    store = _build(tmp_path, {
        "a/src/pkg/__init__.py": "",
        "a/src/pkg/mod.py": "def run():\n    return 1\n",
        "a/tests/test_a.py": "import pkg.mod as m\n\ndef test_a():\n    m.run()\n",
        "b/tests/test_b.py": "import pkg.mod as m\n\ndef test_b():\n    m.run()\n",
    })
    assert _calls(store, "test_a") == {"mod.py::run"}
    assert "mod.py::run" not in _calls(store, "test_b")
