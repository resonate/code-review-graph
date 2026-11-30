"""get_flow_tool gives every step its depth from the flow's entry.

A flow is stored as its steps in breadth-first order only. The depth of each step is
worked out from stored edges when the flow is read (``flow_depth``), and the reply says
which steps have none.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_review_graph import flow_depth
from code_review_graph.flows import store_flows, trace_flows
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, get_db_path
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.tools import flows_tools

from .asl_links_helpers import build_repo, state


def _func(store: GraphStore, name: str, path: str = "app.py") -> int:
    return store.upsert_node(
        NodeInfo(
            kind="Function", name=name, file_path=path, line_start=1, line_end=5,
            language="python",
        ),
        file_hash="h",
    )


def _edge(store: GraphStore, source: str, target: str, kind: str = "CALLS") -> None:
    store.upsert_edge(EdgeInfo(
        kind=kind, source=f"app.py::{source}", target=f"app.py::{target}",
        file_path="app.py", line=3,
    ))


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """main -> a, b; a -> c; b -> c; c -> d; a -> main (a cycle); x is called by nobody."""
    (tmp_path / ".git").mkdir()
    store = GraphStore(get_db_path(tmp_path))
    for name in ("main", "a", "b", "c", "d"):
        _func(store, name)
    for source, target in (("main", "a"), ("main", "b"), ("a", "c"), ("b", "c"), ("c", "d"),
                           ("a", "main")):
        _edge(store, source, target)
    # Not a call: it must not shorten any depth.
    _edge(store, "main", "d", kind="REFERENCES")
    store.commit()
    store_flows(store, trace_flows(store))
    store.close()
    monkeypatch.setattr(
        flows_tools, "_get_store", lambda repo_root=None: (GraphStore(get_db_path(tmp_path)),
                                                           tmp_path),
    )
    return tmp_path


def _steps(reply: dict) -> dict[str, tuple]:
    return {s["name"]: (s["depth"], s["depth_source"]) for s in reply["flow"]["steps"]}


def test_every_step_has_its_shortest_call_depth(repo: Path) -> None:
    reply = flows_tools.get_flow(flow_name="main", repo_root=str(repo))
    assert reply["status"] == "ok"
    assert _steps(reply) == {
        "main": (0, "entry"),
        "a": (1, "calls"), "b": (1, "calls"),
        "c": (2, "calls"),
        "d": (3, "calls"),
    }
    flow = reply["flow"]
    assert flow["step_depth_max"] == flow["depth"] == 3
    assert "steps_without_depth" not in flow
    assert "Depth could not be computed" not in reply["summary"]
    assert "depth_source" in flow["step_depth_note"]


def test_depth_sources_are_a_closed_set(repo: Path) -> None:
    reply = flows_tools.get_flow(flow_name="main", repo_root=str(repo))
    assert {s["depth_source"] for s in reply["flow"]["steps"]} <= set(flow_depth.DEPTH_SOURCES)


def test_depths_are_for_the_whole_flow_on_every_page(repo: Path) -> None:
    first = flows_tools.get_flow(flow_name="main", repo_root=str(repo), max_steps=2)
    second = flows_tools.get_flow(
        flow_name="main", repo_root=str(repo), max_steps=2, cursor=first["next_cursor"],
    )
    third = flows_tools.get_flow(
        flow_name="main", repo_root=str(repo), max_steps=2, cursor=second["next_cursor"],
    )
    seen = {**_steps(first), **_steps(second), **_steps(third)}
    assert seen["d"] == (3, "calls") and seen["c"] == (2, "calls")
    assert third["flow"]["step_depth_max"] == 3


def test_a_step_no_longer_reachable_says_so(repo: Path) -> None:
    """The call that led to ``d`` went away after the flow was traced."""
    with GraphStore(get_db_path(repo)) as store:
        store._conn.execute(
            "DELETE FROM edges WHERE kind = 'CALLS' AND target_qualified = 'app.py::d'"
        )
        store.commit()
    reply = flows_tools.get_flow(flow_name="main", repo_root=str(repo))
    steps = _steps(reply)
    assert steps["d"] == (None, "unavailable")
    assert steps["c"] == (2, "calls")
    flow = reply["flow"]
    assert flow["steps_without_depth"] == 1
    assert "no path" in flow["step_depth_unavailable_reason"]
    assert "Depth could not be computed for 1 of 5 steps" in reply["summary"]


def test_a_flow_over_the_bound_gets_no_depths_and_says_why(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(flow_depth, "MAX_DEPTH_STEPS", 3)
    reply = flows_tools.get_flow(flow_name="main", repo_root=str(repo))
    flow = reply["flow"]
    assert all(s["depth"] is None and s["depth_source"] == "unavailable" for s in flow["steps"])
    assert flow["steps_without_depth"] == 5
    assert "more than the 3" in flow["step_depth_unavailable_reason"]
    assert "step_depth_max" not in flow
    assert "Depth could not be computed for 5 of 5 steps" in reply["summary"]


def test_the_stored_flow_depth_is_unchanged(repo: Path) -> None:
    with GraphStore(get_db_path(repo)) as store:
        stored = store._conn.execute("SELECT depth, path_json FROM flows").fetchall()
    before = [tuple(r) for r in stored]
    flows_tools.get_flow(flow_name="main", repo_root=str(repo))
    with GraphStore(get_db_path(repo)) as store:
        after = [tuple(r) for r in store._conn.execute("SELECT depth, path_json FROM flows")]
    assert before == after


def test_a_state_machine_flow_uses_its_transitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "repo"
    store = build_repo(root)
    try:
        store_flows(store, trace_flows(store))
        flow_id = store._conn.execute("SELECT id FROM flows WHERE name = 'orders'").fetchone()[0]
        stored_depth = store._conn.execute(
            "SELECT depth FROM flows WHERE id = ?", (flow_id,)
        ).fetchone()[0]
    finally:
        store.close()
    resolved = root.resolve()
    db = root / ".code-review-graph" / "graph.db"
    monkeypatch.setattr(
        flows_tools, "_get_store", lambda repo_root=None: (GraphStore(db), resolved),
    )
    reply = flows_tools.get_flow(flow_id=flow_id, repo_root=str(resolved), max_steps=200)
    flow = reply["flow"]
    prefix = resolved.as_posix() + "/"
    by_qn = {s["qualified_name"].replace(prefix, ""): s for s in flow["steps"]}
    assert by_qn[state("Validate")]["depth"] == 0
    assert by_qn[state("Validate")]["depth_source"] == "entry"
    handler = by_qn["python-lambdas/validateOrder/validate_order.py::handler"]
    helper = by_qn["python-lambdas/validateOrder/validate_order.py::helper"]
    # The handler is reached over the state's derived reference, its helper by a call
    # after that: neither depth comes from CALLS edges alone.
    assert handler["depth_source"] == helper["depth_source"] == "flow_edges"
    assert helper["depth"] == handler["depth"] + 1
    assert "steps_without_depth" not in flow
    assert flow["step_depth_max"] == stored_depth


def test_a_terraform_flow_uses_its_module_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "modules" / "a").mkdir(parents=True)
    (tmp_path / "main.tf").write_text(
        'module "a" {\n  source = "./modules/a"\n}\n\nresource "example_bucket" "root" {}\n',
        encoding="utf-8",
    )
    (tmp_path / "modules" / "a" / "main.tf").write_text(
        'resource "example_queue" "q" {}\n', encoding="utf-8",
    )
    db = tmp_path / ".code-review-graph" / "graph.db"
    store = GraphStore(db)
    try:
        full_build(tmp_path, store)
        store_flows(store, trace_flows(store))
        row = store._conn.execute(
            "SELECT id, depth FROM flows WHERE name LIKE 'terraform:%'"
        ).fetchone()
        flow_id, stored_depth = row[0], row[1]
    finally:
        store.close()
    monkeypatch.setattr(
        flows_tools, "_get_store", lambda repo_root=None: (GraphStore(db), tmp_path.resolve()),
    )
    reply = flows_tools.get_flow(flow_id=flow_id, repo_root=str(tmp_path), max_steps=200)
    flow = reply["flow"]
    depths = {s["name"]: (s["depth"], s["depth_source"]) for s in flow["steps"]}
    assert flow["steps"][0]["depth_source"] == "entry"
    assert depths["module.a"] == (1, "flow_edges")
    assert depths["resource.example_bucket.root"] == (1, "flow_edges")
    assert depths["resource.example_queue.q"] == (3, "flow_edges")
    assert "steps_without_depth" not in flow
    assert flow["step_depth_max"] == stored_depth == 3


def test_step_depths_reports_a_missing_entry(tmp_path: Path) -> None:
    with GraphStore(tmp_path / "g.db") as store:
        result = flow_depth.step_depths(store, [999])
    assert result["computed"] is False
    assert "entry node" in result["reason"]
