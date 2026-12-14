"""Replies name what they compared and how much of a list they hold (round 19, package T4).

* ``pr_blast_radius_tool`` and ``get_impact_radius_tool`` with ``pr``/``head`` return the
  commits compared: ``base_resolved``, ``head_resolved``, ``merge_base`` and ``base_kind``.
* A strict (ambiguous) ``callers_of`` summary names up to ten candidates and counts the rest.
* A minimal hub row says the owning class and the bare-name edge count.
* A partial page says ``rows_total``, ``rows_shown`` and ``next_cursor`` in the summary too.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_review_graph import page_summary
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, get_db_path
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.registry import Registry
from code_review_graph.tools import query_graph
from code_review_graph.tools.analysis_tools import get_hub_nodes_func
from code_review_graph.tools.pr_tools import pr_blast_radius_func
from code_review_graph.tools.query import (
    AMBIGUOUS_SUMMARY_CANDIDATES,
    get_impact_radius,
    traverse_graph_func,
)

from .test_pr_blast_radius import git, write

# --------------------------------------------------------------------------------------
# Item 5: the commits a pull-request comparison used
# --------------------------------------------------------------------------------------


@pytest.fixture
def three_commits(tmp_path, monkeypatch):
    """``main`` of three commits and a PR-style head branched from the second."""
    monkeypatch.setenv("CRG_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CRG_DATA_DIR", raising=False)
    Registry()
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    shas = []
    for number in (1, 2, 3):
        write(repo, "app.py", f"def run():\n    return {number}\n")
        write(repo, f"only{number}.py", f"def only{number}():\n    return {number}\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", f"c{number}")
        shas.append(git(repo, "rev-parse", "HEAD"))
    git(repo, "checkout", "-q", "-b", "pr", shas[1])
    write(repo, "feature.py", "def feature():\n    return 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "feature")
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    with GraphStore(get_db_path(repo)) as store:
        full_build(repo, store)
    return {"repo": repo, "c1": shas[0], "c2": shas[1], "c3": shas[2], "head": head}


def blast(world, **args):
    result = pr_blast_radius_func(repo_root=str(world["repo"]), include_external=False, **args)
    assert result["status"] == "ok", result
    return result


def test_a_branch_base_reports_both_commits_and_the_merge_base(three_commits):
    result = blast(three_commits, head="pr", base="main")
    assert result["base_kind"] == "branch"
    assert result["base_resolved"] == three_commits["c3"] == result["base_sha"]
    assert result["head_resolved"] == three_commits["head"]
    assert result["merge_base"] == three_commits["c2"]
    assert result["compared_from"] == "merge_base"
    # Only the pull request's own file: main's third commit is not part of it.
    assert [row["file"] for row in result["files"]] == ["feature.py"]
    assert f"merge base {three_commits['c2'][:12]}" in result["summary"]
    assert f"head {three_commits['head'][:12]}" in result["summary"]


def test_a_commit_base_is_accepted_and_named_as_a_commit(three_commits):
    result = blast(three_commits, head="pr", base=three_commits["c1"])
    assert result["base_kind"] == "commit"
    assert result["base_resolved"] == three_commits["c1"]
    assert result["merge_base"] == three_commits["c1"]
    assert result["head_resolved"] == three_commits["head"]
    # Against the first commit the second commit's changes count too.
    assert {row["file"] for row in result["files"]} == {"app.py", "only2.py", "feature.py"}
    assert "the base commit at " + three_commits["c1"][:12] in result["summary"]


def test_an_abbreviated_commit_the_checkout_has_is_a_commit_base(three_commits):
    result = blast(three_commits, head="pr", base=three_commits["c2"][:10])
    assert result["base_kind"] == "commit"
    assert result["base_resolved"] == three_commits["c2"]
    assert [row["file"] for row in result["files"]] == ["feature.py"]


def test_an_omitted_base_is_the_default_branch(three_commits):
    result = blast(three_commits, head="pr")
    assert result["base_kind"] == "default"
    assert result["base_resolved"] == three_commits["c3"]
    assert result["merge_base"] == three_commits["c2"]
    assert "the default branch at " + three_commits["c3"][:12] in result["summary"]


def test_the_last_commit_scope_names_its_parent_commit(three_commits):
    result = blast(three_commits)
    assert result["base_kind"] == "commit"
    assert result["base_resolved"] == three_commits["c2"]
    assert result["head_resolved"] == three_commits["c3"]
    assert result["merge_base"] == three_commits["c2"]


def test_an_empty_comparison_still_names_the_commits(three_commits):
    result = blast(three_commits, head="main", base="main")
    assert result["files"] == []
    assert result["base_resolved"] == result["head_resolved"] == three_commits["c3"]
    assert result["base_kind"] == "branch"


def test_a_pull_request_number_with_a_commit_base(three_commits, tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    repo = three_commits["repo"]
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-q", "origin", "main")
    git(repo, "push", "-q", "origin", "pr:refs/pull/7/head")
    result = blast(three_commits, pr=7, base=three_commits["c1"])
    assert result["base_kind"] == "commit"
    assert result["base_resolved"] == three_commits["c1"]
    assert result["head_resolved"] == three_commits["head"]
    assert result["merge_base"] == three_commits["c1"]
    by_branch = blast(three_commits, pr=7, base="main")
    assert by_branch["base_kind"] == "branch"
    assert by_branch["base_resolved"] == three_commits["c3"]
    assert by_branch["merge_base"] == three_commits["c2"]


@pytest.mark.parametrize("detail", ["minimal", "standard", "compact"])
def test_impact_radius_names_the_commits_of_a_head_scope(three_commits, detail):
    result = get_impact_radius(
        repo_root=str(three_commits["repo"]), head="pr", base=three_commits["c1"],
        detail_level=detail,
    )
    assert result["status"] == "ok", result
    assert result["base_kind"] == "commit"
    assert result["base_resolved"] == three_commits["c1"]
    assert result["head_resolved"] == three_commits["head"]
    assert result["merge_base"] == three_commits["c1"]
    assert "Compared head " + three_commits["head"][:12] in result["summary"]


def test_impact_radius_default_base_is_named_default(three_commits):
    result = get_impact_radius(repo_root=str(three_commits["repo"]), head="pr")
    assert result["base_kind"] == "default"
    assert result["base_resolved"] == three_commits["c3"]
    assert result["merge_base"] == three_commits["c2"]


def test_impact_radius_without_a_pull_request_has_no_commit_fields(three_commits):
    result = get_impact_radius(repo_root=str(three_commits["repo"]), changed_files=["app.py"])
    assert "base_resolved" not in result and "base_kind" not in result
    assert "Compared head" not in result["summary"]


# --------------------------------------------------------------------------------------
# Item 6: the ambiguous callers_of summary
# --------------------------------------------------------------------------------------


def _function(store: GraphStore, path: Path, name: str, parent: str | None = None) -> str:
    store.upsert_node(NodeInfo(
        kind="Function", name=name, file_path=str(path), line_start=1, line_end=5,
        language="python", parent_name=parent,
    ))
    return f"{path}::{parent + '.' if parent else ''}{name}"


def _call(store: GraphStore, src: str, dst: str, line: int = 1) -> None:
    store.upsert_edge(EdgeInfo(kind="CALLS", source=src, target=dst, file_path="x.py", line=line))


def _shared_name_repo(tmp_path: Path, candidates: int) -> tuple[Path, list[str]]:
    """*candidates* functions named ``setup``; candidate ``i`` has ``i`` direct callers."""
    root = tmp_path.resolve()
    (root / ".git").mkdir()
    with GraphStore(get_db_path(root)) as store:
        targets = [_function(store, root / f"m{i:02d}.py", "setup") for i in range(candidates)]
        for index, target in enumerate(targets):
            for caller in range(index):
                _call(store, _function(store, root / "use.py", f"use_{index}_{caller}"), target)
        store.commit()
    return root, targets


@pytest.mark.parametrize("detail", ["standard", "minimal"])
def test_the_summary_names_ten_candidates_and_counts_the_rest(tmp_path, detail):
    root, targets = _shared_name_repo(tmp_path, 17)
    result = query_graph(
        "callers_of", "setup", str(root), strict=True, detail_level=detail, max_results=50,
    )
    assert result["status"] == "ambiguous"
    assert result["candidates_total"] == result["candidate_count"] == 17
    assert result["candidates_shown"] == AMBIGUOUS_SUMMARY_CANDIDATES == 10
    assert result["total_direct_callers"] == sum(range(17))
    summary = result["summary"]
    assert "(10 of 17 shown)" in summary
    assert ", and 7 more." in summary
    # The ten with the most direct callers are the ones named.
    for index in range(7, 17):
        assert f"m{index:02d}.py::setup: {index}" in summary
    # The compact reply writes the names from the repository root; the full reply in full.
    assert (f"{root}/m16.py::setup" in summary) is (detail == "standard")
    if detail == "minimal":
        assert " m16.py::setup: 16" in summary
    for index in range(7):
        assert f"m{index:02d}.py::setup" not in summary
    assert summary.index("m16.py") < summary.index("m07.py")


def test_a_short_candidate_list_is_named_whole(tmp_path):
    root, _targets = _shared_name_repo(tmp_path, 3)
    result = query_graph("callers_of", "setup", str(root), strict=True)
    assert result["candidates_total"] == result["candidates_shown"] == 3
    assert "(3 of 3 shown)" in result["summary"]
    assert "more" not in result["summary"].split("Direct callers per candidate")[1]


def test_other_patterns_carry_no_caller_candidate_counts(tmp_path):
    root, _targets = _shared_name_repo(tmp_path, 3)
    result = query_graph("callees_of", "setup", str(root), strict=True)
    assert result["status"] == "ambiguous"
    assert "candidates_shown" not in result


# --------------------------------------------------------------------------------------
# Item 7: hub rows and partial pages
# --------------------------------------------------------------------------------------


def _hub_repo(tmp_path: Path) -> Path:
    root = tmp_path.resolve()
    (root / ".git").mkdir()
    with GraphStore(get_db_path(root)) as store:
        store.upsert_node(NodeInfo(
            kind="Class", name="Store", file_path=str(root / "store.py"), line_start=1,
            line_end=50, language="python",
        ))
        hub = _function(store, root / "store.py", "save", parent="Store")
        for index in range(12):
            caller = _function(store, root / "use.py", f"use_{index}")
            _call(store, caller, hub, line=index + 1)
        for index in range(3):
            # Calls the hub makes to names no indexed node has: bare-name edges.
            store.upsert_edge(EdgeInfo(
                kind="CALLS", source=hub, target=f"unknown_{index}", file_path="store.py",
                line=10 + index,
            ))
        store.commit()
    return root


def test_a_minimal_hub_row_says_the_class_and_the_bare_name_edges(tmp_path):
    root = _hub_repo(tmp_path)
    result = get_hub_nodes_func(repo_root=str(root), detail_level="minimal", top_n=1)
    row = result["hub_nodes"][0]
    assert row["name"] == "save"
    assert row["kind"] == "Function"
    assert row["parent_name"] == "Store"
    assert row["bare_name_edges"] == 3
    assert row["total_degree"] == 12
    standard = get_hub_nodes_func(repo_root=str(root), top_n=1)["hub_nodes"][0]
    assert standard["bare_name_edges"] == standard["resolution_split"]["bare_name"] == 3
    assert standard["parent_name"] == "Store"


def test_a_hub_that_is_no_member_has_a_null_parent(tmp_path):
    root = _hub_repo(tmp_path)
    rows = get_hub_nodes_func(repo_root=str(root), detail_level="minimal", top_n=50)["hub_nodes"]
    free = next(row for row in rows if row["name"] == "use_0")
    assert free["parent_name"] is None
    assert free["bare_name_edges"] == 0


def test_a_first_page_of_hubs_says_the_three_facts_in_the_summary(tmp_path):
    root = _hub_repo(tmp_path)
    first = get_hub_nodes_func(repo_root=str(root), top_n=5)
    assert first["rows_shown"] == 5
    assert first["rows_total"] == first["total"]
    assert first["next_cursor"]
    assert f"rows_shown=5 of rows_total={first['total']}" in first["summary"]
    assert "next_cursor" in first["summary"]
    whole = get_hub_nodes_func(repo_root=str(root), top_n=100)
    assert "rows_total" not in whole and "rows_shown" not in whole
    assert "rows_shown" not in whole["summary"]


@pytest.mark.parametrize("detail", ["standard", "minimal"])
def test_a_first_page_of_callers_says_the_three_facts(tmp_path, detail):
    root = _hub_repo(tmp_path)
    target = f"{root / 'store.py'}::Store.save"
    first = query_graph(
        "callers_of", target, str(root), max_results=5, detail_level=detail, resolution="direct",
    )
    assert first["status"] == "ok"
    assert (first["rows_total"], first["rows_shown"]) == (12, 5)
    assert first["result_count"] == 12 and first["results_omitted"] == 7
    assert "rows_shown=5 of rows_total=12" in first["summary"]
    assert "pass next_cursor as cursor" in first["summary"]
    second = query_graph(
        "callers_of", target, str(root), max_results=5, detail_level=detail, resolution="direct",
        cursor=first["next_cursor"],
    )
    assert (second["rows_total"], second["rows_shown"], second["offset"]) == (12, 5, 5)
    assert "from offset 5" in second["summary"]
    last = query_graph(
        "callers_of", target, str(root), max_results=5, detail_level=detail, resolution="direct",
        cursor=second["next_cursor"],
    )
    assert last["rows_shown"] == 2 and "next_cursor" not in last
    assert "last page, no next_cursor" in last["summary"]


def test_a_first_page_of_callees_says_the_three_facts(tmp_path):
    root = tmp_path.resolve()
    (root / ".git").mkdir()
    with GraphStore(get_db_path(root)) as store:
        source = _function(store, root / "a.py", "main")
        for index in range(9):
            _call(store, source, _function(store, root / "b.py", f"step_{index}"), index + 1)
        store.commit()
    first = query_graph("callees_of", f"{root / 'a.py'}::main", str(root), max_results=4)
    assert (first["rows_total"], first["rows_shown"]) == (9, 4)
    assert first["results_total"] == 9 and first["results_truncated"] is True
    assert "rows_shown=4 of rows_total=9" in first["summary"]
    assert "next_cursor" in first["summary"] and first["next_cursor"]


def test_a_whole_list_of_callers_is_unchanged(tmp_path):
    root = _hub_repo(tmp_path)
    result = query_graph(
        "callers_of", f"{root / 'store.py'}::Store.save", str(root), resolution="direct",
    )
    assert result["result_count"] == 12 and len(result["results"]) == 12
    assert "rows_total" not in result and "rows_shown" not in result
    assert "rows_shown" not in result["summary"]


def test_a_cut_walk_says_its_length_is_not_known(tmp_path):
    root = _hub_repo(tmp_path)
    cut = traverse_graph_func("save", repo_root=str(root), token_budget=120)
    assert cut["truncated"] is True and cut["next_cursor"]
    assert cut["rows_shown"] == cut["nodes_visited"] == len(cut["traversal"])
    assert cut["rows_total"] is None and cut["rows_total_known"] is False
    assert "rows_total is not known" in cut["summary"]
    assert "pass next_cursor as cursor" in cut["summary"]
    whole = traverse_graph_func("save", repo_root=str(root), token_budget=10000)
    assert whole["truncated"] is False
    assert "rows_total" not in whole and "rows_shown" not in whole["summary"]
    assert whole["summary"].startswith(f"Walked {whole['nodes_visited']} node(s) from ")


def test_page_row_helpers():
    assert page_summary.page_row_fields(3, 3) == {}
    assert page_summary.page_row_sentence(3, 3) == ""
    assert page_summary.page_row_fields(55, 104, 0, "c") == {"rows_total": 104, "rows_shown": 55}
    assert page_summary.page_row_sentence(55, 104, 0, "c") == (
        " [rows_shown=55 of rows_total=104; pass next_cursor as cursor for the next page]"
    )
    assert "no next_cursor: raise max_results" in page_summary.page_row_sentence(5, 9)
    assert page_summary.page_row_fields(2, None, 0, "c") == {
        "rows_total": None, "rows_shown": 2, "rows_total_known": False,
    }
