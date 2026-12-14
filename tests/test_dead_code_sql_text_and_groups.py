"""Round 19 package T2: SQL rows, the optional text check and ``group_by`` in dead_code.

SQL tables and routines carry their own reasons and kind groups and can be left out or
asked for alone; ``check_text`` attaches bounded ``git grep`` evidence to the page's rows
and says ``unavailable`` when it cannot run; ``group_by`` returns bounded top counts.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from code_review_graph import dead_code_text
from code_review_graph.graph import GraphStore
from code_review_graph.parser import NodeInfo
from code_review_graph.refactor import (
    DEAD_CODE_REASONS,
    DEAD_CODE_SQL_CONFIDENCE,
    DEAD_CODE_SQL_REASONS,
    find_dead_code,
)
from code_review_graph.tools.refactor_tools import refactor_func

JAVA = "src/main/java/A.java"
USER = "src/main/java/Queries.java"
TEST = "src/test/java/ATest.java"
SQL = "db/schema.sql"

SOURCES = {
    JAVA: (
        "class A {\n"
        "  void plainOrphan() {\n"
        "    plainOrphan();\n"
        "  }\n"
        "  void quietOrphan() {}\n"
        "  void ab() {}\n"
        "}\n"
    ),
    USER: (
        "class Queries {\n"
        '  String q = "select * from ACCOUNTS";\n'
        '  String m = "plainOrphan";\n'
        '  String other = "plainOrphanX refresh_totals_v2";\n'
        "}\n"
    ),
    TEST: 'class ATest { String n = "plainOrphan quietOrphan"; }\n',
    SQL: (
        "CREATE TABLE accounts (id int);\n"
        "CREATE FUNCTION refresh_totals() RETURNS void AS $$\n"
        "  SELECT 1;\n"
        "$$;\n"
        "SELECT refresh_totals();\n"
    ),
}


def _node(store, root, rel, kind, name, start, end, language, extra=None):
    store.upsert_node(NodeInfo(
        kind=kind, name=name, file_path=str(root / rel), line_start=start, line_end=end,
        language=language, extra=extra or {}))


def _make(root: Path, git: bool = True, extra_functions: int = 0) -> None:
    for rel, text in SOURCES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (root / ".code-review-graph").mkdir(exist_ok=True)
    if git:
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(["git", "-C", str(root), "add", "--", *SOURCES], check=True)
    store = GraphStore(str(root / "g.db"))
    for rel, language in ((JAVA, "java"), (SQL, "sql")):
        _node(store, root, rel, "File", str(root / rel), 1, 99, language)
    _node(store, root, JAVA, "Function", "plainOrphan", 2, 4, "java")
    _node(store, root, JAVA, "Function", "quietOrphan", 5, 5, "java")
    _node(store, root, JAVA, "Function", "ab", 6, 6, "java")
    _node(store, root, SQL, "Class", "accounts", 1, 1, "sql", {"sql_kind": "table"})
    _node(store, root, SQL, "Function", "refresh_totals", 2, 4, "sql")
    for i in range(extra_functions):
        _node(store, root, JAVA, "Function", f"extraOrphan{i:03d}", 100 + i, 100 + i, "java")
    store.commit()
    store.close()


def _run(root: Path, **kw):
    store = GraphStore(str(root / "g.db"))
    with patch("code_review_graph.tools.refactor_tools._get_store",
               return_value=(store, root)):
        return refactor_func(mode="dead_code", repo_root=str(root), **kw)


def _by_name(res):
    return {r["name"]: r for r in res["dead_code"]}


# -- SQL reasons, kind groups, exclusion ------------------------------------------------


def test_sql_table_and_routine_get_their_own_reason_and_kind_group(tmp_path):
    _make(tmp_path, git=False)
    res = _run(tmp_path)
    rows = _by_name(res)
    assert rows["accounts"]["reason"] == "sql_object_check_code_usage"
    assert rows["refresh_totals"]["reason"] == "sql_routine"
    assert rows["plainOrphan"]["reason"] == "no_callers"
    assert DEAD_CODE_SQL_REASONS <= set(DEAD_CODE_REASONS)
    assert DEAD_CODE_REASONS[0] == "no_callers"
    assert {r["reason"] for r in rows.values()} <= set(DEAD_CODE_REASONS)
    assert res["counts_by_kind_group"] == {"function": 3, "sql_table": 1, "sql_routine": 1}
    assert res["sql_objects_total"] == 2
    assert res["confidence_sql"] == DEAD_CODE_SQL_CONFIDENCE
    assert "not linked to the code" in res["summary"]


def test_default_rows_are_still_every_find_dead_code_row(tmp_path):
    _make(tmp_path, git=False)
    store = GraphStore(str(tmp_path / "g.db"))
    raw = [r["qualified_name"] for r in find_dead_code(store, root=tmp_path)]
    store.close()
    res = _run(tmp_path)
    assert [r["qualified_name"] for r in res["dead_code"]] == raw
    assert "sql_excluded" not in res
    assert "text_check" not in res and "groups" not in res


def test_exclude_sql_drops_sql_rows_and_recounts(tmp_path):
    _make(tmp_path, git=False)
    res = _run(tmp_path, exclude_sql=True)
    assert set(_by_name(res)) == {"plainOrphan", "quietOrphan", "ab"}
    assert res["total"] == 3
    assert res["counts_by_kind_group"] == {"function": 3}
    assert sum(res["counts_by_reason"].values()) == 3
    assert not DEAD_CODE_SQL_REASONS & set(res["counts_by_reason"])
    assert res["sql_excluded"] == 2 and res["sql_objects_total"] == 2
    assert "confidence_sql" not in res
    assert "2 SQL table(s) or routine(s) left out" in res["summary"]


def test_kind_sql_keeps_only_sql_rows(tmp_path):
    _make(tmp_path, git=False)
    res = _run(tmp_path, kind="sql")
    assert set(_by_name(res)) == {"accounts", "refresh_totals"}
    assert res["counts_by_kind_group"] == {"sql_table": 1, "sql_routine": 1}
    assert set(res["counts_by_reason"]) == DEAD_CODE_SQL_REASONS
    # kind="sql" wins over the exclusion flag.
    both = _run(tmp_path, kind="SQL", exclude_sql=True)
    assert set(_by_name(both)) == {"accounts", "refresh_totals"}
    assert "sql_excluded" not in both


def test_exclude_sql_pages_with_its_own_cursor(tmp_path):
    _make(tmp_path, git=False)
    first = _run(tmp_path, exclude_sql=True, max_results=2)
    assert first["truncated"] and len(first["dead_code"]) == 2
    rest = _run(tmp_path, exclude_sql=True, max_results=2, cursor=first["next_cursor"])
    names = [r["name"] for r in first["dead_code"] + rest["dead_code"]]
    assert sorted(names) == ["ab", "plainOrphan", "quietOrphan"]
    # The cursor belongs to the filtered list: the unfiltered one refuses it.
    assert _run(tmp_path, max_results=2, cursor=first["next_cursor"])["status"] == "error"


# -- text check ---------------------------------------------------------------------------


def test_check_text_is_off_by_default_and_counts_outside_mentions(tmp_path):
    _make(tmp_path)
    plain = _run(tmp_path)
    assert all("text_mentions" not in r for r in plain["dead_code"])

    res = _run(tmp_path, check_text=True)
    rows = _by_name(res)
    assert res["text_check"] == "ok"
    # The string in Queries.java counts; the body's own recursion, the test file and
    # ``plainOrphanX`` (not a whole word) do not.
    assert rows["plainOrphan"]["text_mentions"] == 1
    assert rows["plainOrphan"]["text_samples"] == [f"{USER}:3"]
    assert rows["quietOrphan"]["text_mentions"] == 0
    assert rows["quietOrphan"]["text_samples"] == []
    # SQL names match without regard to case; the CREATE line is the definition.
    assert rows["accounts"]["text_mentions"] == 1
    assert rows["accounts"]["text_samples"] == [f"{USER}:2"]
    # A call below the routine's body in its own file is a mention; ``_v2`` is not.
    assert rows["refresh_totals"]["text_mentions"] == 1
    assert rows["refresh_totals"]["text_samples"] == [f"{SQL}:5"]
    # A two-letter name is not searched.
    assert "text_mentions" not in rows["ab"]
    assert res["text_rows_checked"] == 4 and res["text_rows_skipped"] == 1
    assert "whole word" in res["text_check_note"]
    # Everything else in the reply is what the plain call returns.
    for key in ("total", "counts_by_reason", "counts_by_kind_group", "summary"):
        assert res[key] == plain[key]


def test_check_text_can_include_test_files(tmp_path):
    _make(tmp_path)
    rows = _by_name(_run(tmp_path, check_text=True, text_include_tests=True))
    assert rows["plainOrphan"]["text_mentions"] == 2
    assert rows["quietOrphan"]["text_samples"] == [f"{TEST}:1"]


def test_check_text_fields_survive_minimal_detail(tmp_path):
    _make(tmp_path)
    rows = _by_name(_run(tmp_path, check_text=True, detail_level="minimal"))
    assert rows["plainOrphan"]["text_mentions"] == 1
    assert "qualified_name" not in rows["plainOrphan"]


def test_check_text_checks_at_most_fifty_rows(tmp_path):
    _make(tmp_path, extra_functions=60)
    res = _run(
        tmp_path, check_text=True, max_results=65, exclude_sql=True, detail_level="minimal",
    )
    assert len(res["dead_code"]) == 63
    assert res["text_check_max_rows"] == dead_code_text.MAX_TEXT_CHECK_ROWS == 50
    assert res["text_rows_checked"] == 49  # 50 rows less the two-letter name
    assert res["text_rows_skipped"] == 14
    assert all("text_mentions" not in r for r in res["dead_code"][50:])


def test_check_text_without_git_is_unavailable_and_changes_nothing_else(tmp_path):
    _make(tmp_path, git=False)
    plain = _run(tmp_path)
    res = _run(tmp_path, check_text=True)
    assert res["text_check"] == "unavailable"
    assert res["text_check_reason"] == "no_git_directory"
    assert res["dead_code"] == plain["dead_code"]
    extra = set(res) - set(plain)
    assert extra == {"text_check", "text_check_reason"}


def test_check_text_timeout_is_unavailable_and_changes_nothing_else(tmp_path, monkeypatch):
    _make(tmp_path)
    plain = _run(tmp_path)
    monkeypatch.setattr(
        dead_code_text, "_git_grep_argv",
        lambda names, ignore_case: [sys.executable, "-c", "import time; time.sleep(60)"],
    )
    monkeypatch.setattr(dead_code_text, "TEXT_CHECK_TIMEOUT_SECONDS", 0.3)
    res = _run(tmp_path, check_text=True)
    assert res["text_check"] == "unavailable"
    assert res["text_check_reason"] == "timeout"
    assert res["dead_code"] == plain["dead_code"]


def test_check_text_git_failure_is_unavailable(tmp_path, monkeypatch):
    _make(tmp_path)
    monkeypatch.setattr(
        dead_code_text, "_git_grep_argv",
        lambda names, ignore_case: [sys.executable, "-c", "raise SystemExit(128)"],
    )
    res = _run(tmp_path, check_text=True)
    assert (res["text_check"], res["text_check_reason"]) == ("unavailable", "git_failed")
    assert all("text_mentions" not in r for r in res["dead_code"])


def test_check_text_output_cap_reports_partial(tmp_path, monkeypatch):
    _make(tmp_path)
    monkeypatch.setattr(dead_code_text, "MAX_TEXT_MATCHES", 1)
    res = _run(tmp_path, check_text=True, exclude_sql=True)
    assert (res["text_check"], res["text_check_reason"]) == ("partial", "output_capped")
    assert all(r.get("text_mentions", 0) <= 1 for r in res["dead_code"])


def test_git_grep_is_a_literal_argument_list():
    argv = dead_code_text._git_grep_argv(["-rf", "a b"], ignore_case=True)
    assert argv[0] == "git" and "grep" in argv
    assert {"-F", "-w", "-i"} <= set(argv)
    # Every name follows its own -e, so one that starts with a dash is never an option.
    assert argv[argv.index("-rf") - 1] == "-e" and argv[argv.index("a b") - 1] == "-e"
    assert argv.index("--") > argv.index("a b")


def test_search_name_takes_the_last_part_and_refuses_non_identifiers():
    assert dead_code_text.search_name({"name": "Widget.prototype.render"}) == "render"
    assert dead_code_text.search_name({"name": "ok"}) is None
    assert dead_code_text.search_name({"name": "a-b c"}) is None
    assert dead_code_text.search_name({}) is None


def test_check_text_does_not_change_its_input_rows(tmp_path):
    _make(tmp_path)
    rows = [{"name": "plainOrphan", "relative_path": JAVA, "line": 2, "language": "java"}]
    before = [dict(r) for r in rows]
    out = dead_code_text.check_text(tmp_path, rows, [(2, 4)])
    assert rows == before
    assert out["results"][0]["text_mentions"] == 1
    # Without a span only the definition line is left out: the recursion now counts.
    assert dead_code_text.check_text(tmp_path, rows)["results"][0]["text_mentions"] == 2


# -- group_by -----------------------------------------------------------------------------


@pytest.mark.parametrize("group_by, top", [
    ("reason", {"key": "no_callers", "count": 3}),
    ("file", {"key": JAVA, "count": 3}),
    ("name", {"key": "ab", "count": 1}),
])
def test_group_by_counts_the_whole_list(tmp_path, group_by, top):
    _make(tmp_path, git=False)
    res = _run(tmp_path, group_by=group_by, max_results=1)
    assert len(res["dead_code"]) == 1
    assert res["group_by"] == group_by
    assert res["groups"][0] == top
    assert sum(g["count"] for g in res["groups"]) == res["total"]
    assert res["groups_total"] == res["groups_shown"] == len(res["groups"])


def test_group_by_name_counts_repeats_and_is_bounded(tmp_path):
    _make(tmp_path, git=False, extra_functions=30)
    store = GraphStore(str(tmp_path / "g.db"))
    for rel in ("src/main/java/B.java", "src/main/java/C.java"):
        _node(store, tmp_path, rel, "Function", "plainOrphan", 2, 4, "java")
    store.commit()
    store.close()
    res = _run(tmp_path, group_by="name")
    assert res["groups"][0] == {"key": "plainOrphan", "count": 3}
    assert res["groups_shown"] == len(res["groups"]) == dead_code_text.MAX_GROUPS
    assert res["groups_total"] == 35
    # Groups follow the filter.
    sql = _run(tmp_path, group_by="reason", kind="sql")
    assert {g["key"] for g in sql["groups"]} == DEAD_CODE_SQL_REASONS


def test_group_by_rejects_an_unknown_value(tmp_path):
    _make(tmp_path, git=False)
    res = _run(tmp_path, group_by="kind; rm")
    assert res["status"] == "error"
    assert "rm" not in res["error"] and "name, file, reason" in res["error"]
    with pytest.raises(ValueError):
        dead_code_text.group_rows([], "kind")
