"""A src-layout alias call binds only to a unique module copy (round 12).

``import pkg.mod as m`` in ``svc/tests`` may reach ``svc/src/pkg/mod.py`` for
its CALLS, but never when another package ships the same module name: the
IMPORTS_FROM edge stays bare for the Python resolver (which flags the
ambiguity), and the alias call must not be pinned to one arbitrary copy.
"""

from __future__ import annotations

from tests.test_python_src_layout_alias_calls import _build, _calls

_TEST = "import pkg.mod as m\n\ndef test_run():\n    m.run()\n"
_MOD = "def run():\n    return 1\n"


def test_two_src_copies_leave_alias_call_unbound(tmp_path) -> None:
    store = _build(tmp_path, {
        "svc/src/pkg/__init__.py": "",
        "svc/src/pkg/mod.py": _MOD,
        "other/src/pkg/__init__.py": "",
        "other/src/pkg/mod.py": _MOD,
        "svc/tests/test_mod.py": _TEST,
    })
    assert "mod.py::run" not in _calls(store, "test_run")


def test_single_src_copy_binds_alias_call_and_import_stays_bare(tmp_path) -> None:
    store = _build(tmp_path, {
        "svc/src/pkg/__init__.py": "",
        "svc/src/pkg/mod.py": _MOD,
        "svc/tests/test_mod.py": _TEST,
    })
    assert _calls(store, "test_run") == {"mod.py::run"}
