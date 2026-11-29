"""``from pkg import mod as m`` and ``from pkg.mod import name as n`` in a src layout (round 14).

Round 12 bound ``import pkg.mod as m`` calls to the one ``src/pkg/mod.py``;
the ``from`` forms still left ``m.run()`` and ``n()`` unresolved. The same
exactly-one-copy rule applies, for CALLS only: the IMPORTS_FROM target is
unchanged, and a name imported WITHOUT ``as`` keeps its old behaviour.
"""

from __future__ import annotations

from tests.test_python_src_layout_alias_calls import _build, _calls

_MOD = (
    "def run():\n    return 1\n\n"
    "class K:\n    def go(self):\n        return 1\n\n"
    "def helper():\n    return 2\n"
)
_PKG = {
    "svc/src/pkg/__init__.py": "",
    "svc/src/pkg/mod.py": _MOD,
    "svc/src/pkg/sub/__init__.py": "",
    "svc/src/pkg/sub/inner.py": "def deep():\n    return 1\n",
}


def _imports(store, test_file: str) -> set[str]:
    return {
        r["target_qualified"].rsplit("/", 1)[-1]
        for r in store._conn.execute(
            "SELECT target_qualified FROM edges WHERE kind='IMPORTS_FROM' "
            "AND source_qualified LIKE ?", (f"%{test_file}",),
        )
    }


def test_from_package_import_module_as_alias_binds_call(tmp_path) -> None:
    store = _build(tmp_path, {
        **_PKG,
        "svc/tests/test_a.py": "from pkg import mod as m\n\ndef test_a():\n    m.run()\n",
    })
    assert _calls(store, "test_a") == {"mod.py::run"}
    # IMPORTS_FROM is python_resolver's: still the package, not the submodule.
    assert _imports(store, "test_a.py") == {"__init__.py"}


def test_nested_package_module_alias_binds_call(tmp_path) -> None:
    store = _build(tmp_path, {
        **_PKG,
        "svc/tests/test_d.py": "from pkg.sub import inner as i\n\ndef test_d():\n    i.deep()\n",
    })
    assert _calls(store, "test_d") == {"inner.py::deep"}


def test_symbol_alias_binds_function_and_class_method(tmp_path) -> None:
    store = _build(tmp_path, {
        **_PKG,
        "svc/tests/test_b.py": (
            "from pkg.mod import helper as h, K as KK\n\n"
            "def test_b():\n    h()\n    KK.go(1)\n"
        ),
    })
    assert {"mod.py::helper", "mod.py::K.go"} <= _calls(store, "test_b")


def test_two_src_copies_leave_from_alias_unbound(tmp_path) -> None:
    store = _build(tmp_path, {
        **_PKG,
        "other/src/pkg/__init__.py": "",
        "other/src/pkg/mod.py": _MOD,
        "svc/tests/test_a.py": "from pkg import mod as m\n\ndef test_a():\n    m.run()\n",
        "svc/tests/test_b.py": "from pkg.mod import helper as h\n\ndef test_b():\n    h()\n",
    })
    assert "mod.py::run" not in _calls(store, "test_a")
    assert "mod.py::helper" not in _calls(store, "test_b")


def test_standard_library_alias_never_binds_to_src(tmp_path) -> None:
    store = _build(tmp_path, {
        "svc/src/json/__init__.py": "",
        "svc/src/json/mod.py": "def dumps():\n    return 1\n",
        "svc/tests/test_x.py": "from json import mod as m\n\ndef test_x():\n    m.dumps()\n",
    })
    assert "mod.py::dumps" not in _calls(store, "test_x")


def test_import_without_alias_keeps_its_old_behaviour(tmp_path) -> None:
    store = _build(tmp_path, {
        **_PKG,
        "svc/tests/test_e.py": "from pkg import mod\n\ndef test_e():\n    mod.run()\n",
    })
    # The parser still reads the src copy for the ``as`` forms only. Round 16
    # binds this call after the build, from the package the file imports.
    assert _calls(store, "test_e") == {"mod.py::run"}
