# ruff: noqa: F811
"""Round 16 (Q1): a zero must say what it is a zero of, and replies must not drop facts.

* ``references_to`` reads REFERENCES only: a method with bound CALLS answered "this 0 is a
  real absence". The note now names the in-edges the target has and the pattern that reads
  them. SQL nodes, HCL blocks asked for callees and GitHub Actions workflow files are kinds
  the graph does not link, and say so instead.
* A name the graph does not hold resolved to an unrelated node whose docstring mentioned
  it. Such a name is now "not indexed".
* ``pr_blast_radius_tool`` reports ``stage_ms`` and the not-indexed counts; compact impact
  replies keep the risk band and the changed-node count; an ambiguous reply says why; a
  0-file stats reply says why; a semantic search does not move the graph's file state.
"""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

import pytest

from code_review_graph import pr_blast_radius as pbr
from code_review_graph import pr_scope_cache, repo_cache
from code_review_graph.graph import GraphStore
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.search import rebuild_fts_index
from code_review_graph.tools.pr_tools import pr_blast_radius_func
from code_review_graph.tools.query import (
    get_impact_radius,
    list_graph_stats,
    query_graph,
    semantic_search_nodes,
)
from code_review_graph.uncertainty import MAX_CONFIDENCE_CHARS

from .test_pr_blast_radius import pull_request, registry  # noqa: F401
from .test_pr_blast_radius import run as run_pr


def _node(store: GraphStore, kind: str, name: str, path: Path, language: str, **more) -> None:
    store.upsert_node(NodeInfo(
        kind=kind, name=path.as_posix() if kind == "File" else name,
        file_path=path.as_posix(), line_start=1, line_end=3, language=language, **more,
    ))


def _edge(store: GraphStore, kind: str, source: str, target: str, path: Path) -> None:
    store.upsert_edge(EdgeInfo(
        kind=kind, source=source, target=target, file_path=path.as_posix(), line=2,
    ))


@pytest.fixture()
def repo(tmp_path):
    """Scala, SQL, HCL and workflow nodes with the edges each language really gets."""
    root = (tmp_path / "repo").resolve()
    (root / ".git").mkdir(parents=True)
    (root / ".code-review-graph").mkdir()
    scala = root / "ConfigParser.scala"
    caller = root / "App.scala"
    sql = root / "db" / "tables.sql"
    tf = root / "modules" / "ship" / "main.tf"
    used = root / ".github" / "workflows" / "claude_assistant.yml"
    user = root / ".github" / "workflows" / "claude.yml"
    with GraphStore(root / ".code-review-graph" / "graph.db") as store:
        for path, language in (
            (scala, "scala"), (caller, "scala"), (sql, "sql"), (tf, "hcl"),
            (used, "yaml"), (user, "yaml"),
        ):
            _node(store, "File", "", path, language)
        _node(store, "Function", "parse", scala, "scala", parent_name="ConfigParser")
        _node(store, "Function", "main", caller, "scala")
        _node(
            store, "Function", "copyOnExecutors", caller, "scala",
            extra={"docstring": "Copies the jar to executors; the closure must be Serializable."},
        )
        _node(store, "Class", "ad_media_plan", sql, "sql")
        _node(store, "Function", "monitor_wrapper", sql, "sql")
        _node(store, "Class", "resource.aws_sqs_queue.ship", tf, "hcl")
        _node(store, "Class", "data.aws_caller_identity.current", tf, "hcl")
        _edge(
            store, "CALLS", f"{caller.as_posix()}::main",
            f"{scala.as_posix()}::ConfigParser.parse", caller,
        )
        # SQL files only ever get bare-name imports: nothing ends at an SQL node.
        _edge(store, "IMPORTS_FROM", sql.as_posix(), "ad_media_plan", sql)
        _edge(
            store, "REFERENCES", f"{tf.as_posix()}::resource.aws_sqs_queue.ship",
            f"{tf.as_posix()}::data.aws_caller_identity.current", tf,
        )
        _edge(
            store, "IMPORTS_FROM", user.as_posix(),
            "external:github-actions:acme/templates/.github/workflows/claude_assistant.yml",
            user,
        )
        store.commit()
        rebuild_fts_index(store)
    return root


def _ask(repo: Path, pattern: str, target: str, **more):
    return query_graph(pattern=pattern, target=target, repo_root=str(repo), **more)


# ------------------------------------------------------------------ what the zero is of


def test_references_to_a_called_method_names_the_calls_and_the_pattern(repo):
    reply = _ask(repo, "references_to", "ConfigParser.parse")
    assert reply["result_count"] == 0
    note = reply["confidence"]
    assert "real absence" not in note
    assert "1 CALLS in-edge(s)" in note and "use callers_of" in note
    assert len(note) <= MAX_CONFIDENCE_CHARS
    assert _ask(repo, "callers_of", "ConfigParser.parse")["result_count"] == 1


def test_callers_of_a_referenced_block_points_at_references_to(repo):
    note = _ask(repo, "callers_of", "data.aws_caller_identity.current")["confidence"]
    assert "1 REFERENCES in-edge(s)" in note and "use references_to" in note


def test_inheritors_of_a_called_function_keeps_the_confirmed_wording(repo):
    note = _ask(repo, "inheritors_of", "ConfigParser.parse")["confidence"]
    assert "in-edge" not in note and "is indexed" in note


def test_a_node_with_no_in_edges_keeps_the_confirmed_wording(repo):
    note = _ask(repo, "references_to", "main")["confidence"]
    assert "in-edge" not in note
    assert "is indexed" in note


@pytest.mark.parametrize("pattern", ["callers_of", "references_to", "inheritors_of"])
@pytest.mark.parametrize("target", ["ad_media_plan", "monitor_wrapper"])
def test_sql_tables_and_routines_say_they_are_not_linked(repo, pattern, target):
    note = _ask(repo, pattern, target)["confidence"]
    assert "is SQL" in note and "not linked" in note
    assert "real absence" not in note and "is indexed and" not in note
    assert len(note) <= MAX_CONFIDENCE_CHARS


def test_sql_wording_stops_once_the_graph_links_an_sql_node(repo):
    sql = repo / "db" / "tables.sql"
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        _edge(
            store, "CALLS", f"{sql.as_posix()}::monitor_wrapper",
            f"{sql.as_posix()}::ad_media_plan", sql,
        )
        store.commit()
    note = _ask(repo, "references_to", "monitor_wrapper")["confidence"]
    assert "is SQL" not in note


def test_callees_of_an_hcl_block_counts_its_references(repo):
    reply = _ask(repo, "callees_of", "resource.aws_sqs_queue.ship")
    assert reply["result_count"] == 0
    note = reply["confidence"]
    assert "is HCL" in note and "1 outgoing link(s) are REFERENCES" in note
    assert "real absence" not in note


def test_callees_of_an_hcl_file_counts_the_references_of_its_blocks(repo):
    note = _ask(repo, "callees_of", "modules/ship/main.tf")["confidence"]
    assert "is HCL" in note and "1 outgoing link(s)" in note


def test_an_hcl_block_with_no_reference_keeps_the_confirmed_wording(repo):
    note = _ask(repo, "callees_of", "data.aws_caller_identity.current")["confidence"]
    assert "is HCL" not in note


@pytest.mark.parametrize("pattern", ["importers_of", "references_to"])
def test_a_workflow_file_says_uses_links_are_not_file_edges(repo, pattern):
    reply = _ask(repo, pattern, ".github/workflows/claude_assistant.yml")
    assert reply["result_count"] == 0
    note = reply["confidence"]
    assert "not file edges" in note and "(1 here name this file)" in note
    assert "cross_repo_requests_tool origin=workflow" in note
    assert len(note) <= MAX_CONFIDENCE_CHARS


def test_the_external_workflow_target_still_lists_its_user(repo):
    reply = _ask(
        repo, "importers_of",
        "external:github-actions:acme/templates/.github/workflows/claude_assistant.yml",
    )
    assert reply["result_count"] == 1


# ------------------------------------------------------------------ unknown names


@pytest.mark.parametrize(
    "pattern", ["inheritors_of", "callers_of", "references_to", "tests_for", "children_of"],
)
def test_a_name_only_a_docstring_mentions_is_not_indexed(repo, pattern):
    """``Serializable`` is no node's name; the full-text index finds it in a docstring."""
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        assert [n.name for n in store.search_nodes("Serializable")] == ["copyOnExecutors"]
    reply = _ask(repo, pattern, "Serializable")
    assert reply["status"] == "not_found"
    assert "not indexed" in reply["confidence"]
    assert "target" not in reply and "result_count" not in reply
    # The one node that mentions the name is offered, never answered from.
    assert [name.rsplit("::", 1)[-1] for name in reply["closest"]] == ["copyOnExecutors"]


def test_path_to_does_not_start_from_a_docstring_match(repo):
    reply = _ask(repo, "path_to", "Serializable", to="main")
    assert reply["status"] == "not_found"


def test_a_name_that_is_only_part_of_a_longer_one_is_not_answered_from(repo):
    """``Left`` is not ``nullSafeLeftLookup``: the longer name is offered, never used."""
    reply = _ask(repo, "inheritors_of", "copyOnExec")
    assert reply["status"] == "not_found"
    assert "not indexed" in reply["confidence"]
    assert [name.rsplit("::", 1)[-1] for name in reply["closest"]] == ["copyOnExecutors"]
    assert "closest" in reply["summary"]


def test_a_sole_match_is_used_only_when_it_is_what_the_target_names(repo):
    from code_review_graph.tools.query import _names_target

    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        tf_file = store.get_node((repo / "modules" / "ship" / "main.tf").as_posix())
        function = store.get_nodes_by_name("copyOnExecutors")[0]
    assert _names_target(tf_file, "ship/main.tf")
    assert _names_target(tf_file, "main.tf")
    assert not _names_target(tf_file, "tf")
    assert _names_target(function, "copyOnExecutors")
    assert _names_target(function, "App.scala::copyOnExecutors")
    assert not _names_target(function, "Executors")
    assert not _names_target(function, "copyonexecutors")


def test_several_partial_matches_are_still_a_list_to_choose_from(repo):
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        _node(store, "Function", "copy_jar", repo / "App.scala", "scala")
        _node(store, "Function", "copy_conf", repo / "App.scala", "scala")
        store.commit()
        rebuild_fts_index(store)
    reply = _ask(repo, "callers_of", "copy")
    assert reply["status"] == "ambiguous"
    assert "no node is named exactly 'copy'" in reply["ambiguous_because"]


# ------------------------------------------------------------------ ambiguous says why


def _twin_repo(repo: Path) -> None:
    other = repo / "Other.scala"
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        _node(store, "File", "", other, "scala")
        _node(store, "Function", "main", other, "scala")
        _node(store, "Function", "mainLoop", other, "scala")
        store.commit()
        rebuild_fts_index(store)


@pytest.mark.parametrize("detail_level", ["standard", "minimal"])
def test_a_strict_ambiguous_callers_reply_says_why(repo, detail_level):
    _twin_repo(repo)
    reply = _ask(repo, "callers_of", "main", strict=True, detail_level=detail_level)
    assert reply["status"] == "ambiguous"
    assert "2 node(s) are named exactly 'main'" in reply["ambiguous_because"]
    assert "strict=true" in reply["ambiguous_because"]
    assert reply["summary"].startswith("AMBIGUOUS, not 'no callers'")
    assert reply["ambiguous_because"] in reply["summary"]
    assert reply["candidates"]


def test_candidates_that_only_approximate_the_name_say_so(repo):
    from code_review_graph.tools.query import _ambiguity_reason

    _twin_repo(repo)
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        nodes = store.get_nodes_by_name("main")
    reason = _ambiguity_reason(nodes, "Main", "callers_of", False, None)
    assert "no node is named exactly 'Main'" in reason
    hinted = _ambiguity_reason(nodes, "main", "callers_of", False, "scala")
    assert "file_hint 'scala' did not leave exactly one" in hinted


def test_a_pattern_without_a_best_match_says_so(repo):
    _twin_repo(repo)
    reply = _ask(repo, "children_of", "main")
    assert reply["status"] == "ambiguous"
    assert "children_of does not pick a best match" in reply["ambiguous_because"]


# ------------------------------------------------------------------ reply gaps


def test_pr_blast_radius_reports_stage_ms_and_the_files_it_read(pull_request):
    reply = run_pr(pull_request)
    assert reply["status"] == "ok"
    stages = reply["stage_ms"]
    assert {"store_open", "scope", "scope_fetch", "scope_diff", "scope_parse", "build_reply",
            "total"} <= stages.keys()
    assert all(isinstance(value, int) and value >= 0 for value in stages.values())
    assert stages["total"] >= stages["scope"]
    # routes.js and the migration are added by the pull request: the graph lacks both.
    read = reply.get("files_not_indexed_read", 0)
    assert read >= 1
    assert read + reply.get("files_not_indexed", 0) == 2


def test_pr_blast_radius_omits_the_counts_when_every_file_is_indexed(pull_request):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q",
         "--allow-empty", "-m", "empty"],
        cwd=pull_request, check=True,
    )
    reply = pr_blast_radius_func(repo_root=str(pull_request))
    assert reply["status"] == "ok" and "stage_ms" in reply
    assert "files_not_indexed_read" not in reply and "files_not_indexed" not in reply


def test_compact_impact_keeps_the_risk_band_and_the_changed_node_count(pull_request):
    args = {"changed_files": ["server.js"], "repo_root": str(pull_request)}
    standard = get_impact_radius(**args)
    compact = get_impact_radius(**args, detail_level="compact")
    assert compact["risk"] == standard["risk"]
    assert compact["changed_node_count"] == len(standard["changed_nodes"]) > 0
    assert "changed_nodes" not in compact


def test_stats_of_a_repo_with_only_unparsed_file_types_says_why(tmp_path, registry):
    root = (tmp_path / "data").resolve()
    root.mkdir()
    for name in ("a.csv", "b.csv", "notes.xyz"):
        (root / name).write_text("x\n", encoding="utf-8")
    for args in (("init", "-q"), ("add", "-A")):
        subprocess.run(["git", *args], cwd=root, check=True)
    (root / ".code-review-graph").mkdir()
    GraphStore(root / ".code-review-graph" / "graph.db").close()
    reply = list_graph_stats(repo_root=str(root))
    assert reply["files_count"] == 0
    assert reply["tracked_files"] == 3
    assert reply["extensions_seen"] == {".csv": 2, ".xyz": 1}
    assert "none of the 3 tracked file(s) is of a type the parser reads" in reply["empty_reason"]
    assert ".csv 2" in reply["empty_reason"]
    assert "Why 0 files:" in reply["summary"]


def test_stats_of_an_unbuilt_repo_with_source_says_to_build(tmp_path, registry):
    root = (tmp_path / "src").resolve()
    root.mkdir()
    (root / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    for args in (("init", "-q"), ("add", "-A")):
        subprocess.run(["git", *args], cwd=root, check=True)
    (root / ".code-review-graph").mkdir()
    GraphStore(root / ".code-review-graph" / "graph.db").close()
    reply = list_graph_stats(repo_root=str(root))
    assert "1 of 1 tracked file(s) are of a parsed type" in reply["empty_reason"]
    assert "never been built" in reply["empty_reason"]


def test_stats_of_a_graph_with_files_gives_no_reason(repo):
    reply = list_graph_stats(repo_root=str(repo))
    assert reply["files_count"] > 0
    assert "empty_reason" not in reply and "Why 0 files" not in reply["summary"]


# ------------------------------------------------------------------ search writes nothing


def _file_state(db: Path) -> tuple:
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return (
            conn.execute("PRAGMA page_count").fetchone()[0],
            conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name = 'embeddings'",
            ).fetchone()[0],
            repo_cache._graph_marker(db),
        )
    finally:
        conn.close()


def test_a_search_leaves_the_graph_file_state_alone(repo):
    db = repo / ".code-review-graph" / "graph.db"
    before = _file_state(db)
    assert before[1] == 0, "the fixture graph must start without an embeddings table"
    found = semantic_search_nodes(query="copyOnExecutors", repo_root=str(repo))
    assert found["status"] == "ok" and found["total"] >= 1
    assert _file_state(db) == before


def test_a_graph_with_stored_vectors_is_still_opened_for_vector_search(repo, monkeypatch):
    from code_review_graph.tools import query as query_module

    db = repo / ".code-review-graph" / "graph.db"
    assert query_module._has_stored_embeddings(db) is False
    opened: list[bool] = []
    real = query_module.GraphStore

    def spy(path, **kwargs):
        opened.append(bool(kwargs.get("read_only")))
        return real(path, **kwargs)

    monkeypatch.setattr(query_module, "GraphStore", spy)
    semantic_search_nodes(query="parse", repo_root=str(repo))
    assert opened == [True]
    monkeypatch.setattr(query_module, "_has_stored_embeddings", lambda path: True)
    opened.clear()
    semantic_search_nodes(query="parse", repo_root=str(repo))
    assert opened == [], "with vectors stored the usual writable open is used"


def test_a_missing_graph_file_is_not_probed_as_empty(tmp_path):
    from code_review_graph.tools.query import _has_stored_embeddings

    assert _has_stored_embeddings(tmp_path / "absent.db") is True


# ------------------------------------------------------------------ head probe memo


@pytest.fixture()
def probes(monkeypatch):
    """Count ``ls-remote`` probes and answer them from a list."""
    pr_scope_cache.clear_remote_sha_memo()
    calls: list[str] = []
    answers: list[str | None] = []

    def fake(repo, ref):
        calls.append(ref)
        return answers.pop(0)

    monkeypatch.setattr(pbr, "remote_ref_sha", fake)
    monkeypatch.setattr(pbr, "_validated_origin_url", lambda repo, what: f"url-of-{repo}")
    yield calls, answers
    pr_scope_cache.clear_remote_sha_memo()


def test_the_head_probe_is_asked_once_inside_the_ttl(probes):
    calls, answers = probes
    answers += ["a" * 40]
    first = pr_scope_cache._remote_ref_sha("repo", "refs/pull/7/head")
    second = pr_scope_cache._remote_ref_sha("repo", "refs/pull/7/head")
    assert first == second == "a" * 40
    assert calls == ["refs/pull/7/head"]


def test_the_head_probe_is_kept_per_origin_and_pull_request(probes):
    calls, answers = probes
    answers += ["a" * 40, "b" * 40, "c" * 40]
    assert pr_scope_cache._remote_ref_sha("repo", "refs/pull/7/head") == "a" * 40
    assert pr_scope_cache._remote_ref_sha("repo", "refs/pull/8/head") == "b" * 40
    assert pr_scope_cache._remote_ref_sha("other", "refs/pull/7/head") == "c" * 40
    assert len(calls) == 3


def test_a_failed_head_probe_is_never_remembered(probes):
    calls, answers = probes
    answers += [None, "a" * 40]
    assert pr_scope_cache._remote_ref_sha("repo", "refs/pull/7/head") is None
    assert pr_scope_cache._remote_ref_sha("repo", "refs/pull/7/head") == "a" * 40
    assert len(calls) == 2


def test_the_head_probe_is_asked_again_after_the_ttl(probes, monkeypatch):
    calls, answers = probes
    answers += ["a" * 40, "b" * 40]
    clock = [100.0]
    monkeypatch.setattr(pr_scope_cache.time, "monotonic", lambda: clock[0])
    assert pr_scope_cache._remote_ref_sha("repo", "refs/pull/7/head") == "a" * 40
    clock[0] += pr_scope_cache.REMOTE_SHA_TTL + 0.1
    assert pr_scope_cache._remote_ref_sha("repo", "refs/pull/7/head") == "b" * 40
    assert len(calls) == 2


def test_an_unusable_origin_is_not_keyed(probes, monkeypatch):
    calls, answers = probes
    answers += ["a" * 40, "a" * 40]

    def refuse(repo, what):
        raise pbr.PullRequestError("no origin")

    monkeypatch.setattr(pbr, "_validated_origin_url", refuse)
    pr_scope_cache._remote_ref_sha("repo", "refs/pull/7/head")
    pr_scope_cache._remote_ref_sha("repo", "refs/pull/7/head")
    assert len(calls) == 2
