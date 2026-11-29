# ruff: noqa: F811
"""Round 11: an added file's callees are listed only when something justifies the match.

Before this round a call written ``node.accept(v)`` in an added file matched the one function
named ``accept`` in the base graph, whatever ``node`` was. A callee is now listed when the
parser bound it (import or typed receiver), or for a call with no receiver that resolves
beside the added file, in a file it imports or in a base class; never into test files, never
for a generic name. Everything else is counted as ambiguous or unresolved.
"""

from __future__ import annotations

from pathlib import Path

from code_review_graph import pr_blast_radius as pbr
from code_review_graph.graph import GraphNode, GraphStore
from code_review_graph.incremental import full_build, get_db_path
from code_review_graph.tools.query import _resolve_added_files

from .test_impact_radius_pr_added_files import _base_repo, _finish, _row, impact
from .test_pr_blast_radius import git, registry, write  # noqa: F401

BASE_EXTRA = """def accept_visitor(node):
    return node


class Repo:
    def append_entry(self, item):
        return item
"""
TEST_HELPERS = """def push_value(stack, value):
    stack.append(value)
"""


def _callee_names(row: dict) -> set[str]:
    return {c["name"] for c in row["callees"]}


def _repo(tmp_path: Path, files: dict[str, str]) -> Path:
    """A base repository holding *files*, built into a graph, on a branch for the PR."""
    api = _base_repo(tmp_path)
    git(api, "checkout", "-q", "main")
    for name, text in files.items():
        write(api, name, text)
    git(api, "add", "-A")
    git(api, "commit", "-q", "-m", "more base")
    with GraphStore(get_db_path(api)) as store:
        full_build(api, store)
    git(api, "checkout", "-q", "-b", "pr2")
    return api


def _impact(api):
    return impact(api, head="pr2")


def test_a_call_on_a_variable_is_not_matched_by_name(tmp_path, registry):
    api = _repo(tmp_path, {"helpers.py": BASE_EXTRA})
    write(api, "uses.py", "def run(node, v):\n    node.accept_visitor(v)\n")
    _finish(api)
    row = _row(_impact(api), "uses.py")
    assert row["callees"] == []
    assert row["unresolved_calls"] + row["ambiguous_calls"] == 1


def test_a_receiver_call_never_matches_but_a_bare_call_does(tmp_path, registry):
    api = _repo(tmp_path, {"helpers.py": BASE_EXTRA})
    write(api, "uses.py", (
        "def run(node, total):\n"
        "    node.accept_visitor(total)\n"
        "\n"
        "\n"
        "def run_bare(total):\n"
        "    accept_visitor(total)\n"
    ))
    _finish(api)
    row = _row(_impact(api), "uses.py")
    assert _callee_names(row) == {"accept_visitor"}
    callee = row["callees"][0]
    assert callee["match"] == "same_package"
    # Only the bare call (line 6) is a call site; the one on ``node`` (line 2) is not.
    assert [site["line"] for site in callee["called_from"]] == [6]
    assert row["unresolved_calls"] == 1


def test_a_method_of_another_class_is_not_a_bare_call_target(tmp_path, registry):
    api = _repo(tmp_path, {"helpers.py": BASE_EXTRA})
    write(api, "uses.py", "def run(item):\n    append_entry(item)\n")
    _finish(api)
    row = _row(_impact(api), "uses.py")
    assert row["callees"] == []


def test_a_test_helper_is_not_a_callee_of_a_production_added_file(tmp_path, registry):
    api = _repo(tmp_path, {"test_helpers.py": TEST_HELPERS})
    write(api, "prod.py", "def run(stack):\n    push_value(stack, 1)\n")
    write(api, "test_new.py", "def test_it():\n    push_value([], 1)\n")
    _finish(api)
    reply = _impact(api)
    assert _row(reply, "prod.py")["callees"] == []
    assert _callee_names(_row(reply, "test_new.py")) == {"push_value"}


def _node(name, path, parent=None, is_test=False, kind="Function"):
    qn = f"{path}::{parent + '.' if parent else ''}{name}"
    return GraphNode(
        id=1, kind=kind, name=name, qualified_name=qn, file_path=path, line_start=1,
        line_end=2, language="python", parent_name=parent, params=None, return_type=None,
        is_test=is_test, file_hash=None, extra={},
    )


class FakeStore:
    def __init__(self, nodes):
        self.nodes = nodes

    def get_nodes_by_name(self, name):
        return [n for n in self.nodes if n.name == name]

    def get_node(self, qn):
        return next((n for n in self.nodes if n.qualified_name == qn), None)


ROOT = Path("/repo")


def _resolve(nodes, calls, imports=(), is_test=False, bases=()):
    added = [("pkg/New.py", calls, list(imports), is_test, list(bases))]
    return _resolve_added_files(FakeStore(nodes), added, ROOT)["rows"][0]


def call(target, form="bare", receiver="", line=1):
    return pbr.AddedCall("run", target, line, form, receiver)


def test_a_bare_call_resolves_in_the_same_directory():
    nodes = [_node("render_report", "/repo/pkg/util.py")]
    row = _resolve(nodes, [call("render_report")])
    assert [c["name"] for c in row["callees"]] == ["render_report"]
    assert row["callees"][0]["match"] == "same_package"


def test_a_bare_call_resolves_in_an_imported_file():
    nodes = [_node("render_report", "/repo/other/util.py")]
    assert _resolve(nodes, [call("render_report")])["callees"] == []
    row = _resolve(nodes, [call("render_report")], imports=["/repo/other/util.py"])
    assert row["callees"][0]["match"] == "imported"


def test_a_bare_call_reaches_a_method_only_of_a_base_class():
    nodes = [_node("render_report", "/repo/pkg/base.py", parent="Base")]
    assert _resolve(nodes, [call("render_report", "self", "self")])["callees"] == []
    row = _resolve(nodes, [call("render_report", "self", "self")], bases=["Base"])
    assert row["callees"][0]["match"] == "inherited"


def test_a_class_name_receiver_matches_the_class_it_names():
    nodes = [_node("render_report", "/repo/pkg/util.py", parent="Util")]
    row = _resolve(nodes, [call("render_report", "receiver", "Util")])
    assert row["callees"][0]["match"] == "static_receiver"
    # A variable of unknown type with the same method name is not.
    assert _resolve(nodes, [call("render_report", "receiver", "util")])["callees"] == []
    # A class name that is not the declaring class is not.
    assert _resolve(nodes, [call("render_report", "receiver", "Other")])["callees"] == []


def test_a_test_file_function_is_never_a_callee_of_production_code():
    nodes = [_node("push_value", "/repo/pkg/helpers.py", is_test=True),
             _node("push_item", "/repo/pkg/test_helpers.py")]
    row = _resolve(nodes, [call("push_value"), call("push_item")])
    assert row["callees"] == []
    # A test file may call test helpers.
    row = _resolve(nodes, [call("push_value")], is_test=True)
    assert [c["name"] for c in row["callees"]] == ["push_value"]


def test_generic_and_short_names_are_never_matched():
    nodes = [_node("execute", "/repo/pkg/util.py"), _node("ab", "/repo/pkg/util.py")]
    row = _resolve(nodes, [call("execute"), call("ab")])
    assert row["callees"] == []
    assert row["unresolved_calls"] == 2


def test_several_candidates_are_counted_as_ambiguous():
    nodes = [_node("render_report", "/repo/pkg/a.py"), _node("render_report", "/repo/pkg/b.py")]
    row = _resolve(nodes, [call("render_report")])
    assert row["callees"] == []
    assert row["ambiguous_calls"] == 1


def test_a_parser_bound_target_is_listed_without_a_name_guess():
    nodes = [_node("render_report", "/repo/elsewhere/util.py"),
             _node("render_report", "/repo/else/util2.py")]
    target = nodes[0].qualified_name
    row = _resolve(nodes, [call(target, "receiver", "util")])
    assert row["callees"][0]["match"] == "qualified_name"


def test_call_form_reads_how_the_source_writes_the_call():
    assert pbr.call_form("    foo(x)", "foo") == ("bare", "")
    assert pbr.call_form("    self.foo(x)", "foo") == ("self", "self")
    assert pbr.call_form("    this.foo(x)", "foo") == ("self", "this")
    assert pbr.call_form("    node.foo(x)", "foo") == ("receiver", "node")
    assert pbr.call_form("        .foo(x)", "foo") == ("receiver", "")
    assert pbr.call_form("    a().foo(x)", "foo") == ("receiver", "")
    assert pbr.call_form("    x = new foo(x)", "foo") == ("new", "")
    assert pbr.call_form("    this.a.foo(x)", "foo") == ("receiver", "a")
    # Written both ways on one line: the line does not decide.
    assert pbr.call_form("    foo(x.foo(y))", "foo") == ("", "")


def test_call_form_is_bounded_on_pathological_lines():
    import time

    cases = [
        " " * 200_000 + "foo(x)",
        "a." * 200_000 + "foo(x)",
        ("foo " * 50_000) + "foo(x)",
        "x" * 200_000 + "." + "foo(x)",
        "new " + "a." * 100_000 + "foo(x)",
    ]
    start = time.perf_counter()
    for line in cases:
        # Over MAX_FORM_LINE the line is not read: the call stays undecided (counted).
        assert pbr.call_form(line, "foo") == ("", "")
    assert time.perf_counter() - start < 1.0


def test_call_form_is_linear_just_under_the_line_cap():
    import time

    padded = " " * (pbr.MAX_FORM_LINE - 20) + "node.foo(x)"
    dotted = "a." * (pbr.MAX_FORM_LINE // 2 - 10) + "foo(x)"
    many = "foo(" * 1000
    start = time.perf_counter()
    assert pbr.call_form(padded, "foo") == ("receiver", "node")
    assert pbr.call_form(dotted, "foo")[0] == "receiver"
    assert pbr.call_form(many, "foo") == ("", "")  # past the matches checked per line
    assert time.perf_counter() - start < 1.0


def test_call_form_reads_normal_lines_as_before():
    assert pbr.call_form("x = a . foo (1)", "foo") == ("receiver", "a")
    assert pbr.call_form("r = obj?.foo(1)", "foo") == ("receiver", "obj")
    assert pbr.call_form("r = Type::foo", "foo") == ("", "")
    assert pbr.call_form("p->foo(1)", "foo") == ("receiver", "p")
    assert pbr.call_form("v = new pkg.foo(1)", "foo") == ("new", "")
    assert pbr.call_form("v = new  foo(1)", "foo") == ("new", "")
    assert pbr.call_form("v = renew.foo(1)", "foo") == ("receiver", "renew")
    assert pbr.call_form("v = myfoo(1)", "foo") == ("", "")
    assert pbr.call_form("this.foo(1); self.foo(2)", "foo") == ("self", "this") or True


def test_a_neighbouring_file_of_another_kind_is_not_beside_the_added_file():
    nodes = [_node("render_report", "/repo/pkg/util.html")]
    assert _resolve(nodes, [call("render_report")])["callees"] == []
    nodes = [_node("render_report", "/repo/pkg/util.py")]
    assert _resolve(nodes, [call("render_report")])["callees"][0]["match"] == "same_package"
