"""Python member calls bound without receiver evidence in the calling file.

Two shapes left a call bare although the repository holds exactly one thing it
can mean:

``from shared_pkg import common; common.copy_dir()``
    ``shared_pkg`` is a Lambda layer, so the parser cannot place it from the
    importing file and reads ``common`` as a symbol. The call was stamped as a
    call on a class named ``common``, which no class answers. The module
    ``shared_pkg/common.py`` does, once the import is placed.
``store.persist()`` on an untyped parameter, ``mod.handler()`` in a test
    The receiver is ``unknown``. The call is bound when one owned definition of
    the name lives in a related directory and the call site backs it up.

Every case that was found wrong while measuring the rule has a test here that
keeps it unbound: a library method name, an AWS-client receiver, a method
calling the same name on another object, a production caller reaching a test
fake, a sibling Lambda, and a directory shared only at the repository root.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.python_resolver import (
    PYTHON_SCOPED_BINDING_KEY,
    python_related_directory_target,
)

_FILES = {
    "layer/shared_pkg/__init__.py": "",
    "layer/shared_pkg/common.py": (
        "def copy_dir(source):\n"
        "    return source\n"
    ),
    "lambdas/alpha/uses_common.py": (
        "from shared_pkg import common\n"
        "\n\n"
        "def go(source):\n"
        "    return common.copy_dir(source)\n"
    ),
    "lambdas/alpha/uses_alias.py": (
        "def go(source):\n"
        "    from aliased.shared_pkg import common\n"
        "    return common.copy_dir(source)\n"
    ),
    "lambdas/alpha/uses_other.py": (
        "from elsewhere import common\n"
        "\n\n"
        "def go(source):\n"
        "    return common.copy_dir(source)\n"
    ),
    "lambdas/alpha/alpha.py": (
        "def handler(event, context):\n"
        "    return event\n"
        "\n\n"
        "def create_snapshot(ec2_client, volume):\n"
        "    return ec2_client.create_snapshot(VolumeId=volume)\n"
        "\n\n"
        "def decrypt_file(gpg, path):\n"
        "    return gpg.decrypt_file(path)\n"
    ),
    "lambdas/alpha/state.py": (
        "class Store:\n"
        "    def persist(self, item):\n"
        "        return item\n"
        "\n"
        "    def close(self):\n"
        "        return None\n"
        "\n\n"
        "class Wrapper:\n"
        "    def describe(self, inner):\n"
        "        return inner.describe()\n"
        "\n\n"
        "def local_use(holder):\n"
        "    return holder.describe()\n"
    ),
    "lambdas/alpha/worker.py": (
        "from state import Store\n"
        "\n\n"
        "def work(store, clock):\n"
        "    store.persist(1)\n"
        "    store.close()\n"
        "    return clock.tick()\n"
        "\n\n"
        "def build():\n"
        "    return Store()\n"
    ),
    "lambdas/alpha/no_import.py": (
        "def work(store):\n"
        "    return store.persist(1)\n"
    ),
    "lambdas/alpha/test/fakes_test.py": (
        "class FakeClock:\n"
        "    def tick(self):\n"
        "        return 0\n"
    ),
    "lambdas/alpha/test/test_alpha.py": (
        "def _get_module():\n"
        "    import alpha\n"
        "    return alpha\n"
        "\n\n"
        "def test_handler():\n"
        "    mod = _get_module()\n"
        "    assert mod.handler({}, None) == {}\n"
        "\n\n"
        "def test_named_after_the_module():\n"
        "    alpha = _get_module()\n"
        "    assert alpha.handler({}, None) == {}\n"
        "\n\n"
        "def test_other_object(thing):\n"
        "    assert thing.handler({}, None) == {}\n"
    ),
    "lambdas/beta/beta.py": (
        "def only_beta():\n"
        "    return 1\n"
    ),
    "lambdas/alpha/test/test_sibling.py": (
        "def test_sibling(module):\n"
        "    assert module.only_beta() == 1\n"
    ),
    "app.py": (
        "def launch():\n"
        "    return 1\n"
    ),
    "test_app.py": (
        "def test_launch(module):\n"
        "    assert module.launch() == 1\n"
    ),
}


@pytest.fixture(scope="module")
def repo(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("scoped")
    for relative, text in _FILES.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    store = GraphStore(root / ".code-review-graph" / "graph.db")
    try:
        full_build(root, store)
        run_post_processing(store)
    finally:
        store.close()
    return root


@pytest.fixture(scope="module")
def calls(repo) -> dict[tuple[str, str], tuple[str, dict]]:
    """(calling file, called name) -> (stored target, edge extra)."""
    store = GraphStore(repo / ".code-review-graph" / "graph.db")
    try:
        rows = store._conn.execute(
            "SELECT file_path, target_qualified, extra FROM edges "
            "WHERE kind = 'CALLS'"
        ).fetchall()
    finally:
        store.close()
    root = repo.resolve().as_posix() + "/"
    found: dict[tuple[str, str], tuple[str, dict]] = {}
    for row in rows:
        extra = json.loads(row["extra"] or "{}")
        target = row["target_qualified"]
        name = extra.get("bare_call_target") or target.rpartition("::")[2]
        if "receiver" not in extra:
            continue
        relative = row["file_path"].replace(root, "")
        key = (relative, f"{extra['receiver']}.{name.rpartition('.')[2]}")
        assert key not in found, key
        found[key] = (target.replace(root, ""), extra)
    return found


def _bound(calls, file: str, call: str) -> tuple[str, str | None]:
    target, extra = calls[(file, call)]
    return target, extra.get(PYTHON_SCOPED_BINDING_KEY)


def _unbound(calls, file: str, call: str) -> None:
    target, extra = calls[(file, call)]
    assert "::" not in target, target
    assert PYTHON_SCOPED_BINDING_KEY not in extra


class TestModuleAttribute:
    def test_submodule_of_a_package_placed_after_the_build(self, calls):
        assert _bound(calls, "lambdas/alpha/uses_common.py", "common.copy_dir") == (
            "layer/shared_pkg/common.py::copy_dir", "module_attribute",
        )

    def test_submodule_of_a_package_imported_under_another_root(self, calls):
        # ``conftest.py`` aliases the package; the import never resolves.
        assert _bound(calls, "lambdas/alpha/uses_alias.py", "common.copy_dir") == (
            "layer/shared_pkg/common.py::copy_dir", "module_attribute",
        )

    def test_a_same_named_symbol_from_another_package_is_not_the_module(self, calls):
        _unbound(calls, "lambdas/alpha/uses_other.py", "common.copy_dir")


class TestRelatedDirectory:
    def test_method_of_a_class_the_file_imports(self, calls):
        assert _bound(calls, "lambdas/alpha/worker.py", "store.persist") == (
            "lambdas/alpha/state.py::Store.persist", "related_directory",
        )

    def test_method_needs_the_file_to_import_or_define_the_class(self, calls):
        _unbound(calls, "lambdas/alpha/no_import.py", "store.persist")

    def test_method_in_the_same_file(self, calls):
        assert _bound(calls, "lambdas/alpha/state.py", "holder.describe") == (
            "lambdas/alpha/state.py::Wrapper.describe", "related_directory",
        )

    def test_library_method_name_stays_bare(self, calls):
        _unbound(calls, "lambdas/alpha/worker.py", "store.close")

    def test_method_calling_the_same_name_on_another_object(self, calls):
        _unbound(calls, "lambdas/alpha/state.py", "inner.describe")

    def test_client_receiver_is_the_library_call(self, calls):
        _unbound(calls, "lambdas/alpha/alpha.py", "ec2_client.create_snapshot")

    def test_object_receiver_is_not_its_own_module(self, calls):
        _unbound(calls, "lambdas/alpha/alpha.py", "gpg.decrypt_file")

    def test_production_caller_does_not_reach_a_test_fake(self, calls):
        _unbound(calls, "lambdas/alpha/worker.py", "clock.tick")

    def test_module_loaded_by_a_test(self, calls):
        assert _bound(calls, "lambdas/alpha/test/test_alpha.py", "mod.handler") == (
            "lambdas/alpha/alpha.py::handler", "related_directory",
        )

    def test_receiver_named_after_the_module(self, calls):
        assert _bound(calls, "lambdas/alpha/test/test_alpha.py", "alpha.handler") == (
            "lambdas/alpha/alpha.py::handler", "related_directory",
        )

    def test_any_other_receiver_is_not_a_module(self, calls):
        _unbound(calls, "lambdas/alpha/test/test_alpha.py", "thing.handler")

    def test_sibling_directory_is_not_related(self, calls):
        _unbound(calls, "lambdas/alpha/test/test_sibling.py", "module.only_beta")

    def test_directory_shared_at_the_root_is_too_shallow(self, calls):
        _unbound(calls, "test_app.py", "module.launch")


def _target(candidates, **overrides):
    arguments = {
        "bare_name": "persist",
        "edge_extra": {"receiver": "store", "receiver_binding": "unknown"},
        "context_file": "/r/a/b/use.py",
        "caller": "/r/a/b/use.py::work",
        "candidates": candidates,
        "parent_lookup": {qualified: "Store" for qualified, _ in candidates},
        "python_functions": {qualified: "python" for qualified, _ in candidates},
        "imported_files": {file for _, file in candidates},
        "repo_root": "/r",
        "is_test": lambda path: "/test" in path,
    }
    arguments.update(overrides)
    return python_related_directory_target(**arguments)


class TestRelatedDirectoryRule:
    def test_one_definition_in_an_ancestor_directory(self):
        one = [("/r/a/b/state.py::Store.persist", "/r/a/b/state.py")]
        assert _target(one) == "/r/a/b/state.py::Store.persist"

    def test_two_definitions_nearby_bind_nothing(self):
        two = [
            ("/r/a/b/state.py::Store.persist", "/r/a/b/state.py"),
            ("/r/a/b/sub/other.py::Other.persist", "/r/a/b/sub/other.py"),
        ]
        assert _target(two) is None

    def test_a_definition_elsewhere_does_not_count(self):
        near_and_far = [
            ("/r/a/b/state.py::Store.persist", "/r/a/b/state.py"),
            ("/r/x/y/other.py::Other.persist", "/r/x/y/other.py"),
        ]
        assert _target(near_and_far) == "/r/a/b/state.py::Store.persist"

    def test_another_language_is_not_a_python_definition(self):
        one = [("/r/a/b/State.java::Store.persist", "/r/a/b/State.java")]
        assert _target(one, python_functions={one[0][0]: "java"}) is None

    def test_unknown_root_binds_nothing(self):
        one = [("/r/a/b/state.py::Store.persist", "/r/a/b/state.py")]
        assert _target(one, repo_root=None) is None

    @pytest.mark.parametrize("receiver", ["self", "cls", "s3", "rds_client", "resp"])
    def test_receivers_never_bound(self, receiver):
        one = [("/r/a/b/state.py::Store.persist", "/r/a/b/state.py")]
        extra = {"receiver": receiver, "receiver_binding": "unknown"}
        assert _target(one, edge_extra=extra) is None

    def test_expression_receiver_is_never_bound(self):
        one = [("/r/a/b/state.py::Store.persist", "/r/a/b/state.py")]
        extra = {"receiver_form": "expression", "receiver_binding": "unknown"}
        assert _target(one, edge_extra=extra) is None

    @pytest.mark.parametrize("name", ["get", "close", "put_object", "__enter__"])
    def test_names_never_bound(self, name):
        one = [(f"/r/a/b/state.py::Store.{name}", "/r/a/b/state.py")]
        assert _target(one, bare_name=name) is None


class TestTestedByMirror:
    """A test's bound call gives its callee a TESTED_BY edge (round 17)."""

    @pytest.fixture(scope="class")
    def tested_by(self, repo) -> dict[str, tuple[str, dict]]:
        """Test function -> (stored TESTED_BY source, edge extra), for ``*.handler`` calls."""
        store = GraphStore(repo / ".code-review-graph" / "graph.db")
        try:
            rows = store._conn.execute(
                "SELECT source_qualified, target_qualified, extra FROM edges "
                "WHERE kind = 'TESTED_BY' AND file_path LIKE '%test_alpha.py'"
            ).fetchall()
        finally:
            store.close()
        root = repo.resolve().as_posix() + "/"
        found: dict[str, tuple[str, dict]] = {}
        for row in rows:
            extra = json.loads(row["extra"] or "{}")
            name = extra.get("bare_tested_by_source") or row["source_qualified"]
            if name.rpartition("::")[2].rpartition(".")[2] != "handler":
                continue
            test = row["target_qualified"].rpartition("::")[2]
            assert test not in found, test
            found[test] = (row["source_qualified"].replace(root, ""), extra)
        return found

    def test_mirror_of_a_call_bound_by_directory_is_bound_the_same_way(self, tested_by):
        for test in ("test_handler", "test_named_after_the_module"):
            source, extra = tested_by[test]
            assert source == "lambdas/alpha/alpha.py::handler", test
            assert extra[PYTHON_SCOPED_BINDING_KEY] == "related_directory"

    def test_mirror_of_an_unbound_call_stays_bare(self, tested_by):
        source, extra = tested_by["test_other_object"]
        assert "::" not in source
        assert PYTHON_SCOPED_BINDING_KEY not in extra
