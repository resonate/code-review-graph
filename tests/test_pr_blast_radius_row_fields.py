"""Fields that let a caller grade ``pr_blast_radius_tool`` without guessing.

Each breaking or additive symbol row says whether the symbol is private; a changed signature or
a removed route says how many callers in other repositories reach it; each file row says whether
it is a test, a document, a dependency file or code; the reply carries exact per-rule counts and
the repository's 90th percentile of lines and files changed.
"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

from code_review_graph import pr_blast_radius as pbr
from code_review_graph import pr_change_kind as pck


def _report(path="a.py", **kw):
    base = dict(
        path=path, reached=3, signature_changed=[], added=[], removed_callers={},
        is_test_file=False, private_names=set(),
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _classify(reports, **kw):
    return pck.classify_change(
        reports=reports, route_rows=kw.get("route_rows", []), schema_rows=[], config_rows=[],
        callers_by_route=kw.get("callers_by_route", {}),
        handler_callers=kw.get("handler_callers"),
    )


def test_file_kind_reads_the_path():
    assert pck.file_kind("tests/test_a.py", True) == "test"
    assert pck.file_kind("README.md") == "doc"
    assert pck.file_kind("docs/guide.html") == "doc"
    assert pck.file_kind("requirements-dev.txt") == "dependency"
    assert pck.file_kind("package-lock.json") == "dependency"
    assert pck.file_kind("src/main/Foo.java") == "code"
    assert pck.file_kind(".github/workflows/ci.yml") == "code"


def test_signature_row_says_private_and_outside_consumers():
    report = _report(signature_changed=["_helper", "handler"], private_names={"_helper"})
    kind = _classify([report], handler_callers={("a.py", "handler"): 2, ("a.py", "_helper"): 0})
    rows = {row["what"]: row for row in kind["breaking"]}
    assert rows["_helper"]["private"] is True and rows["_helper"]["outside_consumers"] == 0
    assert rows["handler"]["private"] is False and rows["handler"]["outside_consumers"] == 2


def test_without_handler_data_the_row_has_no_outside_field():
    kind = _classify([_report(signature_changed=["f"])])
    assert "outside_consumers" not in kind["breaking"][0]
    assert kind["breaking"][0]["private"] is False


def test_route_removed_carries_outside_consumers_and_removed_symbols_do_not():
    kind = _classify(
        [_report(removed_callers={"gone": 1})],
        route_rows=[
            {"change": "route removed", "http_method": "GET", "route": "/x", "file": "r.py"},
        ],
        callers_by_route={"/x": 4},
    )
    by_rule = {row["rule"]: row for row in kind["breaking"]}
    assert by_rule["route removed"]["outside_consumers"] == 4
    assert "outside_consumers" not in by_rule["symbol removed, still used"]


def test_added_rows_say_private_and_counts_are_exact_past_the_cap():
    count = pck.MAX_REASONS + 10
    names = [f"f{i}" for i in range(count)]
    kind = _classify([_report(added=names, private_names={"f0"})])
    assert len(kind["additive"]) == pck.MAX_REASONS
    assert kind["additive_total"] == count
    assert kind["additive_by_rule"] == {"symbol added": count}
    assert kind["additive"][0]["private"] is True and kind["additive"][1]["private"] is False


def test_untested_members_lists_up_to_cap_and_names_files():
    from code_review_graph.tools import pr_tools

    reports = [
        SimpleNamespace(path="a.py", untested=["f", "g"]),
        SimpleNamespace(path="b.py", untested=[f"h{i}" for i in range(600)]),
    ]
    listed = pr_tools._untested_members(reports)
    assert len(listed) == pr_tools._MAX_UNTESTED_MEMBERS
    assert listed[:2] == ["a.py::f", "a.py::g"]


def test_size_percentiles_need_enough_history():
    assert pck.size_percentiles([(10, 1)] * (pck.MIN_HISTORY - 1)) == {}
    history = [(i, i) for i in range(1, 101)]
    assert pck.size_percentiles(history) == {"n": 100, "lines": 90, "files": 90}


def test_private_symbol_by_language():
    def sym(name, language, modifiers=None):
        return SimpleNamespace(name=name, language=language, modifiers=modifiers)

    assert pbr.is_private_symbol(sym("_x", "python"))
    assert not pbr.is_private_symbol(sym("__init__", "python"))
    assert pbr.is_private_symbol(sym("run", "java", "private static"))
    assert not pbr.is_private_symbol(sym("run", "java", "public"))
    assert not pbr.is_private_symbol(sym("run", "java"))
    assert pbr.is_private_symbol(sym("helper", "go"))
    assert not pbr.is_private_symbol(sym("Helper", "go"))
    assert pbr.is_private_symbol(sym("#secret", "typescript"))


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_recent_change_sizes_reads_first_parent_history(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    for index in range(25):
        (repo / f"f{index}.txt").write_text("x\n" * (index + 1))
        (repo / "package-lock.json").write_text("l\n" * (index + 1))
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", f"c{index}")
    sizes = pbr.recent_change_sizes(str(repo), "main")
    assert len(sizes) == 25
    # the lock file is not counted: each commit adds one file of index+1 lines
    assert sorted(sizes)[-1] == (25, 1)
    assert pck.size_percentiles(sizes)["n"] == 25


def test_handler_callers_match_the_endpoint_inside_the_changed_function():
    from code_review_graph.tools import pr_tools

    inside = SimpleNamespace(file="src/Api.java", line=12, http_method="POST", route="/v1/run")
    elsewhere = SimpleNamespace(file="src/Api.java", line=90, http_method="GET", route="/v1/other")
    report = _report("src/Api.java", signature_spans={"run": (10, 20), "helper": (50, 60)})
    result = pr_tools._handler_callers(
        [report], [inside, elsewhere], {"POST /v1/run": 2, "GET /v1/other": 7},
    )
    assert result == {("src/Api.java", "run"): 2, ("src/Api.java", "helper"): 0}
