"""One name per idea across the MCP tools, with the old names kept as deprecated aliases.

Loop 4 (schema and argument unification). Covers the alias folding in
``tools/arg_aliases.py``, the new canonical parameters in ``main.py``, the
``deprecated_params_used`` and ``_cost`` reply fields, the ``repos`` narrowing of a route
lookup, the ``pr``/``head`` forwarding rule, and the enums that mirror server-side validators.
"""

from __future__ import annotations

import asyncio
import typing

import pytest

from code_review_graph import main as crg_main
from code_review_graph.constants import QUERY_PATTERNS
from code_review_graph.graph import IMPACT_RESOLUTIONS, QUERY_RESOLUTIONS
from code_review_graph.tools import arg_aliases as aa
from code_review_graph.tools.query_extras import ENDPOINT_DIRECTIONS


def _fn(tool):
    return getattr(tool, "fn", None) or tool


@pytest.fixture
def capture(monkeypatch):
    """Replace implementation functions in main with recorders; returns the call log."""
    calls: dict[str, dict] = {}

    def install(name: str, reply: dict | None = None):
        def impl(*args, **kwargs):
            calls[name] = kwargs if not args else {"_args": args, **kwargs}
            return dict(reply or {"status": "ok"})

        monkeypatch.setattr(crg_main, name, impl)

    monkeypatch.setattr(crg_main, "with_provenance", lambda result, repo_root=None: result)
    monkeypatch.setattr(crg_main, "_resolve_repo_root", lambda root: root)
    monkeypatch.setattr(crg_main, "_multi_repo", False)
    return calls, install


# ------------------------------------------------------------------ helpers


def test_pick_prefers_canonical_and_records_alias():
    used: list[str] = []
    assert aa.pick(7, 3, alias_name="limit", used=used) == 7
    assert used == ["limit"]


def test_pick_alias_default_is_not_reported():
    used: list[str] = []
    assert aa.pick(None, 20, alias_name="limit", used=used, alias_default=20) == 20
    assert used == []
    assert aa.pick(None, 5, alias_name="limit", used=used, alias_default=20) == 5
    assert used == ["limit"]


def test_pick_legacy_alias_wins_when_asked():
    assert aa.pick(9, 4, alias_name="limit", used=[], alias_wins=True) == 4


def test_only_if_set_skips_none_and_names_a_missing_parameter():
    def impl(a, pr=None):
        return a

    assert aa.only_if_set(impl, pr=None) == {}
    assert aa.only_if_set(impl, pr=4) == {"pr": 4}
    with pytest.raises(ValueError, match="head"):
        aa.only_if_set(impl, head="x")


def test_stamp_copies_and_adds_fields_only_when_there_are_any():
    original = {"status": "ok"}
    assert aa.stamp(original, [], None) is original
    stamped = aa.stamp(original, ["limit", "limit"], {"work_ms": 3})
    assert stamped == {
        "status": "ok", "deprecated_params_used": ["limit"], "_cost": {"work_ms": 3},
    }
    assert original == {"status": "ok"}


def test_cost_of_reports_cache_state_and_stays_small():
    # Loop 6 D: no cache asked is "none", not an absent key (the tool has no cache).
    assert aa.cost_of(0.0123, {}) == {"work_ms": 12, "cache": "none"}
    assert aa.cost_of(0.5, {"a": (3, 0, 9)})["cache"] == "warm"
    assert aa.cost_of(0.5, {"a": (3, 1, 9)})["cache"] == "cold"
    assert len(str(aa.cost_of(12.345, {"a": (1, 1, 1)}))) < 80


# ------------------------------------------------------------------ aliases through the tools


@pytest.mark.asyncio
async def test_hub_nodes_max_results_wins_and_top_n_is_reported(capture):
    calls, install = capture
    install("get_hub_nodes_func")
    tool = _fn(crg_main.get_hub_nodes_tool)

    reply = await tool(top_n=4)
    assert calls["get_hub_nodes_func"]["top_n"] == 4
    assert reply["deprecated_params_used"] == ["top_n"]

    reply = await tool(max_results=6, top_n=4)
    assert calls["get_hub_nodes_func"]["top_n"] == 6

    reply = await tool()
    assert calls["get_hub_nodes_func"]["top_n"] == 10
    assert "deprecated_params_used" not in reply


@pytest.mark.asyncio
async def test_semantic_search_find_large_and_list_flows_take_max_results(capture):
    calls, install = capture
    for name in ("semantic_search_nodes", "find_large_functions", "list_flows"):
        install(name)
    await _fn(crg_main.semantic_search_nodes_tool)(query="q", max_results=7)
    assert calls["semantic_search_nodes"]["limit"] == 7
    await _fn(crg_main.find_large_functions_tool)(max_results=8, file_pattern="src/")
    assert calls["find_large_functions"]["limit"] == 8
    assert calls["find_large_functions"]["file_path_pattern"] == "src/"
    reply = await _fn(crg_main.find_large_functions_tool)(file_path_pattern="old/")
    assert calls["find_large_functions"]["file_path_pattern"] == "old/"
    assert reply["deprecated_params_used"] == ["file_path_pattern"]
    await _fn(crg_main.list_flows_tool)(max_results=9)
    assert calls["list_flows"]["limit"] == 9


@pytest.mark.asyncio
async def test_depth_and_files_limit_aliases(capture):
    calls, install = capture
    install("traverse_graph_func")
    install("pr_blast_radius_func")
    await _fn(crg_main.traverse_graph_tool)(query="q", max_depth=5)
    assert calls["traverse_graph_func"]["depth"] == 5
    reply = await _fn(crg_main.traverse_graph_tool)(query="q", depth=2)
    assert calls["traverse_graph_func"]["depth"] == 2
    assert reply["deprecated_params_used"] == ["depth"]

    reply = await _fn(crg_main.pr_blast_radius_tool)(max_depth=4, max_files=11)
    assert calls["pr_blast_radius_func"]["depth"] == 4
    assert calls["pr_blast_radius_func"]["files_limit"] == 11
    assert "deprecated_params_used" not in reply
    reply = await _fn(crg_main.pr_blast_radius_tool)(files_limit=12, depth=5)
    assert reply["deprecated_params_used"] == ["depth", "files_limit"]


@pytest.mark.asyncio
async def test_cross_repo_tools_take_max_results_per_repo_and_repo_root(capture):
    calls, install = capture
    install("cross_repo_search_func")
    install("cross_repo_requests_func")
    await _fn(crg_main.cross_repo_search_tool)(
        query="q", max_results_per_repo=3, repo_root="/x/some-repo",
    )
    assert calls["cross_repo_search_func"]["limit"] == 3
    assert calls["cross_repo_search_func"]["repos"] == ["some-repo"]
    reply = await _fn(crg_main.cross_repo_search_tool)(query="q", limit=5, repos=["a"])
    assert calls["cross_repo_search_func"]["limit"] == 5
    assert calls["cross_repo_search_func"]["repos"] == ["a"]
    assert reply["deprecated_params_used"] == ["limit"]

    reply = await _fn(crg_main.cross_repo_requests_tool)(max_results_per_repo=2)
    assert calls["cross_repo_requests_func"]["limit"] == 2
    assert "deprecated_params_used" not in reply


@pytest.mark.asyncio
async def test_query_graph_limit_still_wins_over_max_results(capture):
    calls, install = capture
    install("query_graph")
    reply = await _fn(crg_main.query_graph_tool)(
        pattern="callers_of", target="x", repo_root="/r", max_results=9, limit=2,
    )
    assert calls["query_graph"]["max_results"] == 2
    assert reply["deprecated_params_used"] == ["limit"]


def test_list_repos_alias(monkeypatch):
    seen = {}

    def fake(limit=50, cursor=None):
        seen.update(limit=limit, cursor=cursor)
        return {"status": "ok"}

    monkeypatch.setattr(crg_main, "list_repos_func", fake)
    reply = _fn(crg_main.list_repos_tool)(max_results=4)
    assert seen["limit"] == 4 and "deprecated_params_used" not in reply
    reply = _fn(crg_main.list_repos_tool)(limit=7)
    assert seen["limit"] == 7 and reply["deprecated_params_used"] == ["limit"]
    # "minimal" is ignored by a function that does not take it yet, not an error
    assert _fn(crg_main.list_repos_tool)(detail_level="minimal")["status"] == "ok"


# ------------------------------------------------------------------ pr / head forwarding


@pytest.mark.asyncio
async def test_pr_and_head_forwarded_only_when_set(capture):
    calls, install = capture
    for name in ("get_impact_radius", "get_review_context", "get_affected_flows_func"):
        install(name)
    tools = {
        "get_impact_radius": crg_main.get_impact_radius_tool,
        "get_review_context": crg_main.get_review_context_tool,
        "get_affected_flows_func": crg_main.get_affected_flows_tool,
    }
    for name, tool in tools.items():
        await _fn(tool)()
        assert "pr" not in calls[name] and "head" not in calls[name], name
        await _fn(tool)(pr=12, head="abc")
        assert calls[name]["pr"] == 12 and calls[name]["head"] == "abc", name


@pytest.mark.asyncio
async def test_pr_on_an_implementation_without_it_is_a_clear_error(monkeypatch):
    monkeypatch.setattr(crg_main, "with_provenance", lambda result, repo_root=None: result)
    monkeypatch.setattr(crg_main, "_resolve_repo_root", lambda root: root)

    def old_impl(changed_files=None, base="HEAD~1", repo_root=None, detail_level="standard",
                 max_flows=50):
        return {"status": "ok"}

    monkeypatch.setattr(crg_main, "get_affected_flows_func", old_impl)
    assert (await _fn(crg_main.get_affected_flows_tool)())["status"] == "ok"
    with pytest.raises(ValueError, match="pr"):
        await _fn(crg_main.get_affected_flows_tool)(pr=3)


# ------------------------------------------------------------------ query_graph repos


@pytest.mark.asyncio
async def test_route_fan_out_forwards_repos_only_when_set(monkeypatch):
    from code_review_graph.tools import registry_tools

    seen: list[dict] = []

    def fake(target, detail_level="standard", max_results=None, repos=None):
        seen.append({"max_results": max_results, "repos": repos})
        return {"status": "ok", "repos_matched": []}

    monkeypatch.setattr(registry_tools, "handlers_of_route_across_repos", fake)
    tool = _fn(crg_main.query_graph_tool)
    await tool(pattern="handlers_of", target="POST /v1/items", repo_root="*")
    assert seen[-1]["repos"] is None
    reply = await tool(pattern="handlers_of", target="POST /v1/items", repos=["a", "b"], limit=3)
    assert seen[-1] == {"max_results": 3, "repos": ["a", "b"]}
    assert reply["deprecated_params_used"] == ["limit"]


@pytest.mark.asyncio
async def test_route_fan_out_without_repos_param_still_works_on_an_older_function(monkeypatch):
    from code_review_graph.tools import registry_tools

    def old(target, detail_level="standard", max_results=None):
        return {"status": "ok"}

    monkeypatch.setattr(registry_tools, "handlers_of_route_across_repos", old)
    tool = _fn(crg_main.query_graph_tool)
    reply = await tool(pattern="handlers_of", target="GET /v1/x", repo_root="*")
    assert reply["status"] == "ok"


@pytest.mark.asyncio
async def test_repos_is_refused_outside_a_route_lookup():
    from fastmcp.exceptions import ToolError

    tool = _fn(crg_main.query_graph_tool)
    with pytest.raises(ToolError, match="repos applies only"):
        await tool(pattern="callers_of", target="x", repos=["a"])
    with pytest.raises(ToolError, match="repos applies only"):
        await tool(pattern="callers_of", target="x", repo_root="/r", repos=["a"])


# ------------------------------------------------------------------ _cost


@pytest.mark.asyncio
async def test_reply_carries_a_small_cost_field(capture):
    calls, install = capture
    install("list_graph_stats")
    reply = await _fn(crg_main.list_graph_stats_tool)()
    cost = reply["_cost"]
    assert isinstance(cost["work_ms"], int)
    assert cost["cache"] in ("warm", "cold", "none")
    assert len(str(cost)) < 80


# ------------------------------------------------------------------ schema


def _schemas():
    return {t.name: t.parameters["properties"] for t in asyncio.run(crg_main.mcp.list_tools())}


def test_new_canonical_parameters_are_appended_after_the_old_ones():
    listed = asyncio.run(crg_main.mcp.list_tools())
    tools = {t.name: list(t.parameters["properties"]) for t in listed}
    expected_tail = {
        "get_hub_nodes_tool": ["max_results"],
        "get_bridge_nodes_tool": ["max_results"],
        "get_surprising_connections_tool": ["max_results"],
        "semantic_search_nodes_tool": ["max_results"],
        "find_large_functions_tool": ["max_results", "file_pattern"],
        "list_flows_tool": ["max_results"],
        "list_repos_tool": ["max_results"],
        "traverse_graph_tool": ["max_depth"],
        "pr_blast_radius_tool": ["max_depth", "max_files"],
        "get_impact_radius_tool": ["pr", "head"],
        "get_review_context_tool": ["pr", "head"],
        "get_affected_flows_tool": ["pr", "head"],
        "query_graph_tool": ["repos"],
        "cross_repo_search_tool": ["max_results_per_repo", "repo_root"],
        "cross_repo_requests_tool": ["max_results_per_repo"],
    }
    for name, tail in expected_tail.items():
        assert tools[name][-len(tail):] == tail, name


def test_deprecated_alias_text_starts_with_the_marker():
    schemas = _schemas()
    for tool, param, canonical in (
        ("get_hub_nodes_tool", "top_n", "max_results"),
        ("semantic_search_nodes_tool", "limit", "max_results"),
        ("find_large_functions_tool", "file_path_pattern", "file_pattern"),
        ("traverse_graph_tool", "depth", "max_depth"),
        ("pr_blast_radius_tool", "files_limit", "max_files"),
        ("cross_repo_search_tool", "limit", "max_results_per_repo"),
        ("cross_repo_requests_tool", "limit", "max_results_per_repo"),
        ("query_graph_tool", "limit", "max_results"),
    ):
        assert schemas[tool][param]["description"].startswith(f"Deprecated alias of {canonical}"), (
            tool, param,
        )


def test_no_schema_maximum_was_added():
    for name, props in _schemas().items():
        for param, spec in props.items():
            assert "maximum" not in spec and "minimum" not in spec, (name, param)


def _literal_values(annotation) -> set[str]:
    args = typing.get_args(annotation)
    values: set[str] = set()
    for arg in args:
        if typing.get_origin(arg) is typing.Literal:
            values |= set(typing.get_args(arg))
        elif isinstance(arg, str):
            values.add(arg)
    return values


def test_enums_equal_the_validators_sets():
    assert _literal_values(crg_main.QueryPatternName) == set(QUERY_PATTERNS)
    assert _literal_values(crg_main.QueryResolutionName) == set(QUERY_RESOLUTIONS)
    assert _literal_values(crg_main.ImpactResolutionName) == set(IMPACT_RESOLUTIONS)
    assert _literal_values(crg_main.EndpointDirectionName) == {*ENDPOINT_DIRECTIONS, "all"}
    from code_review_graph.analysis import HUB_RANK_BY
    from code_review_graph.tools import registry_tools

    assert _literal_values(crg_main.HubRankByName) == set(HUB_RANK_BY)
    assert _literal_values(crg_main.MatchModeName) == set(registry_tools._MATCH_MODES)
    assert _literal_values(crg_main.RefactorModeName) == {"rename", "dead_code", "suggest"}
    with pytest.raises(ValueError) as err:
        registry_tools.cross_repo_requests_func(origin="no_such_origin")
    for origin in _literal_values(crg_main.CrossRepoOriginName):
        assert origin in str(err.value)
    assert len(_literal_values(crg_main.CrossRepoOriginName)) == 10


def test_schema_enums_are_present_where_a_validator_refuses():
    schemas = _schemas()
    assert set(schemas["query_graph_tool"]["pattern"]["enum"]) == set(QUERY_PATTERNS)
    assert "enum" in schemas["refactor_tool"]["mode"]
    assert "enum" in schemas["get_hub_nodes_tool"]["rank_by"]
    assert "enum" in schemas["cross_repo_search_tool"]["match"]
    # detail_level is never validated server side, so it stays a free string
    assert all("enum" not in props.get("detail_level", {}) for props in _schemas().values())


# ------------------------------------------------------------------ text


def _doc(tool) -> str:
    return next(t.description for t in asyncio.run(crg_main.mcp.list_tools()) if t.name == tool)


def test_text_fixes():
    schemas = _schemas()
    assert "Default: 100" in schemas["get_review_context_tool"]["max_results"]["description"]
    assert "Default: 50" not in schemas["get_review_context_tool"]["max_results"]["description"]
    for tool in ("get_impact_radius_tool", "get_review_context_tool", "get_affected_flows_tool"):
        assert "takes no ``pr`` or ``head``" not in _doc(tool)
    refactor = _doc("refactor_tool")
    assert "apply_refactor_tool (when that tool is enabled" in refactor
    assert "150" in schemas["refactor_tool"]["max_results"]["description"]
    assert "max_results_applied" in schemas["refactor_tool"]["max_results"]["description"]
    assert "embed_graph_tool" not in _doc("semantic_search_nodes_tool")
    assert "external_targets" in _doc("query_graph_tool")
    assert "take tens of seconds" in " ".join(_doc("query_graph_tool").split())
    assert "any user question about the plugin" not in _doc("get_docs_section_tool")
    assert "cross-repo-origins" in _doc("get_docs_section_tool")
    assert "unlike" in schemas["cross_repo_requests_tool"]["include_tests"]["description"].lower()
    assert "every other tool defaults" in schemas["get_architecture_overview_tool"][
        "detail_level"]["description"]
    dead = [
        n for n, props in schemas.items()
        if props.get("detail_level", {}).get("description") == "Deprecated, ignored."
    ]
    assert "get_flow_tool" in dead and "pr_blast_radius_tool" in dead
    assert "list_repos_tool" not in dead  # "minimal" is real there


def test_origin_text_moved_to_the_docs_section():
    origin = _schemas()["cross_repo_requests_tool"]["origin"]["description"]
    assert len(origin) < 1200
    from code_review_graph.tools.docs import get_docs_section

    section = get_docs_section("cross-repo-origins")
    text = section.get("content") or section.get("section") or str(section)
    needles = ("stepfunction", "awssdk", "amqp", "consumers", "trigger", "not_declared_in_registry")
    for needle in needles:
        assert needle in text, needle
