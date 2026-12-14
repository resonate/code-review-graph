"""Schema and reply consistency fixes (round 9, loop 6, task D).

Covers: ``strict`` documented for exactly the patterns that honour it, ``list_repos_tool``
carrying ``_cost`` and dropping ``data_dir`` from standard rows, ``_cost.cache`` on every
reply, ``callees_of`` minimal totals, the ``cross_repo_requests_tool`` status filter's
``counts_by_reason`` and the path-base sentence in the ``query_graph_tool`` description.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

from code_review_graph import main as crg_main
from code_review_graph.graph import GraphStore
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.registry import Registry
from code_review_graph.tools import arg_aliases as aa
from code_review_graph.tools import query_graph
from code_review_graph.tools.query_extras import AUTO_RESOLVE_PATTERNS
from code_review_graph.tools.registry_tools import cross_repo_requests_func

from .test_asl_cross_repo_links import make_repo
from .test_not_found_reasons import machine


def _fn(tool):
    return getattr(tool, "fn", None) or tool


def _tool(name):
    return next(t for t in asyncio.run(crg_main.mcp.list_tools()) if t.name == name)


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("CRG_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CRG_DATA_DIR", raising=False)
    return Registry()


# 1. strict ------------------------------------------------------------------------------


def test_strict_text_names_every_pattern_that_honours_it():
    text = _tool("query_graph_tool").parameters["properties"]["strict"]["description"]
    lead = text.split("By default")[0]
    claimed = set(re.findall(r"\b[a-z]+_(?:of|to|for)\b", lead))
    assert claimed == set(AUTO_RESOLVE_PATTERNS)


def test_strict_is_honoured_only_by_the_auto_resolve_patterns():
    assert AUTO_RESOLVE_PATTERNS == {"handlers_of", "references_to", "callers_of"}


# 2 and 3. _cost on list_repos_tool, cache uniform ----------------------------------------


def test_cost_of_says_none_when_no_cache_was_asked():
    assert aa.cost_of(0.01, {})["cache"] == "none"
    assert aa.cost_of(0.01, {"a": (2, 0, 1)})["cache"] == "warm"
    assert aa.cost_of(0.01, {"a": (2, 1, 1)})["cache"] == "cold"


def test_list_repos_reply_carries_cost_with_cache_none(registry, tmp_path):
    make_repo(tmp_path, registry, "alpha", {"a.py": "x = 1\n"})
    reply = _fn(crg_main.list_repos_tool)()
    assert isinstance(reply["_cost"]["work_ms"], int)
    assert reply["_cost"]["cache"] == "none"


# 6. data_dir ------------------------------------------------------------------------------


def test_list_repos_standard_drops_data_dir_and_full_keeps_it(registry, tmp_path):
    make_repo(tmp_path, registry, "alpha", {"a.py": "x = 1\n"})
    entry = registry.list_repos()[0]
    external = tmp_path / "external-data"
    external.mkdir()
    registry.set_data_dir(entry["path"], str(external))
    assert "data_dir" in Registry().list_repos()[0]

    tool = _fn(crg_main.list_repos_tool)
    standard = tool()["repos"][0]
    assert "data_dir" not in standard
    assert standard["path"] == entry["path"]
    assert tool(detail_level="minimal")["repos"][0] == {
        "alias": entry.get("alias"), "path": entry["path"],
    }
    full = tool(detail_level="full")["repos"][0]
    assert full["data_dir"] == str(external.resolve())


# 4. callees_of minimal totals ---------------------------------------------------------------


@pytest.fixture()
def callee_repo(tmp_path: Path) -> dict:
    root = tmp_path / "r"
    (root / ".code-review-graph").mkdir(parents=True)
    path = (root / "Handler.java").as_posix()
    with GraphStore(root / ".code-review-graph" / "graph.db") as store:
        store.upsert_node(NodeInfo(
            kind="File", name=path, file_path=path, line_start=1, line_end=900,
            language="java",
        ))
        for i in range(8):
            store.upsert_node(NodeInfo(
                kind="Function", name="callee%d" % i if i else "handle", file_path=path,
                line_start=10 + i * 3, line_end=12 + i * 3, language="java",
            ))
        qn = f"{path}::handle"
        for i in range(1, 8):
            store.upsert_edge(EdgeInfo(
                kind="CALLS", source=qn, target=f"{path}::callee{i}", file_path=path,
                line=50 + i,
            ))
        store.commit()
        store.refresh_target_resolution()
    return {"root": str(root), "qn": qn}


def test_callees_of_minimal_carries_totals_and_truncation(callee_repo):
    reply = query_graph(
        pattern="callees_of", target=callee_repo["qn"], repo_root=callee_repo["root"],
        detail_level="minimal", resolution="all",
    )
    assert len(reply["results"]) == 5
    assert reply["results_total"] == 7
    assert reply["results_truncated"] is True
    assert "size_capped" not in reply
    assert "edges" not in reply


def test_callees_of_minimal_not_truncated_when_everything_fits(callee_repo):
    reply = query_graph(
        pattern="callees_of", target=callee_repo["qn"], repo_root=callee_repo["root"],
        detail_level="minimal", resolution="all", max_results=50,
    )
    assert reply["results_total"] == 7
    assert reply["results_truncated"] is False


def test_other_minimal_patterns_do_not_gain_callee_fields(callee_repo):
    reply = query_graph(
        pattern="callers_of", target=callee_repo["qn"], repo_root=callee_repo["root"],
        detail_level="minimal",
    )
    assert "results_total" not in reply and "results_truncated" not in reply


# 5. status filter and counts_by_reason --------------------------------------------------------


@pytest.fixture
def world(tmp_path, registry):
    make_repo(tmp_path, registry, "machines", {
        "flow.asl.json": machine(
            ("sns", "pipeline-fail-qa-topic"), ("sns", "OpsTeam"),
            ("sns", "nowhere-topic"), ("sns", "plain-topic"),
        ),
    })
    make_repo(tmp_path, registry, "infra", {
        "sns.tf": (
            'data "aws_sns_topic" "pipeline_fail_qa_topic" {\n  name = "x"\n}\n'
            'module "opsteam" {\n  source = "./sns"\n  name = "OpsTeam"\n}\n'
            'resource "aws_sns_topic" "plain_topic" {\n  name = "p"\n}\n'
        ),
    })


def test_status_filter_counts_by_reason_describes_the_filtered_rows(world):
    reply = cross_repo_requests_func(
        origin="stepfunction", status="data_source_only", max_results=100,
    )
    assert reply["counts_by_reason"] == {"data_source_only": 1}
    assert reply["counts_by_reason_unfiltered"] == {
        "data_source_only": 1, "declared_via_module": 1, "not_declared_in_registry": 1,
    }
    assert reply["counts"] == {"not_found": 3, "matched": 1}


def test_unfiltered_call_has_no_unfiltered_key(world):
    reply = cross_repo_requests_func(origin="stepfunction", max_results=100)
    assert "counts_by_reason_unfiltered" not in reply
    assert sum(reply["counts_by_reason"].values()) == 3


# 7. path base -------------------------------------------------------------------------------


def test_query_graph_description_states_the_path_base():
    doc = _tool("query_graph_tool").description
    assert "absolute" in doc and "repo-relative" in doc and "alternatives" in doc
