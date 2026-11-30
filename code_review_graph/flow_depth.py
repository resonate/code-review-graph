"""Per-step depth of a stored flow, worked out when the flow is read.

A flow is stored as its steps in breadth-first order, without the distance of each
step from the entry. This module gives every step that distance again: the fewest
edges from the flow's entry to the step, walking only edges whose two ends are both
steps of the flow.

The tracer walks breadth-first, so every step on a shortest path to a step is a step
of the same flow, and the distance over the flow's own steps is the distance the
tracer saw.

Edges walked, as the tracer walks them:

* stored ``CALLS`` edges (``depth_source`` ``calls``);
* for a Step Functions state, ``TRANSITIONS_TO`` and the derived ``REFERENCES`` to
  what a Task runs; for Terraform, the module edges the tracer derives. A step whose
  shortest path needs one of these has ``depth_source`` ``flow_edges``.

Nothing is written, and the index is not read differently: this is query-side only.
"""

from __future__ import annotations

import logging
import sqlite3
from collections import deque
from typing import Any

from .flows import _ASL_FLOW_RESOLUTIONS, build_hcl_flow_graph
from .graph import GraphStore

logger = logging.getLogger(__name__)

#: A flow with more steps than this gets no depths: the reply says so instead.
MAX_DEPTH_STEPS = 5000

_SQL_BATCH = 450

#: ``depth_source`` values, per step.
SOURCE_ENTRY = "entry"
SOURCE_CALLS = "calls"
SOURCE_FLOW_EDGES = "flow_edges"
SOURCE_UNAVAILABLE = "unavailable"

DEPTH_SOURCES = (SOURCE_ENTRY, SOURCE_CALLS, SOURCE_FLOW_EDGES, SOURCE_UNAVAILABLE)

#: What the per-step fields mean, returned with every flow that has steps.
DEPTH_FIELDS_NOTE = (
    "Each step's depth is the fewest edges from the flow's entry to that step, over the "
    "flow's own steps, computed from stored edges when the flow is read. depth_source says "
    "which edges: 'entry' (the entry itself, depth 0), 'calls' (CALLS edges only), "
    "'flow_edges' (the shortest path also needs a Step Functions transition or a Terraform "
    "module edge), 'unavailable' (no path found; depth is null)."
)


def _bfs(entry: str, adjacency: dict[str, list[str]]) -> dict[str, int]:
    depths = {entry: 0}
    queue: deque[str] = deque([entry])
    while queue:
        current = queue.popleft()
        for target in adjacency.get(current, ()):
            if target not in depths:
                depths[target] = depths[current] + 1
                queue.append(target)
    return depths


def _step_nodes(store: GraphStore, node_ids: list[int]) -> dict[int, tuple[str, str]]:
    """node id -> (qualified name, language) for the given ids."""
    found: dict[int, tuple[str, str]] = {}
    for i in range(0, len(node_ids), _SQL_BATCH):
        batch = node_ids[i:i + _SQL_BATCH]
        rows = store._conn.execute(
            "SELECT id, qualified_name, language FROM nodes "
            f"WHERE id IN ({','.join('?' * len(batch))})",  # nosec B608
            batch,
        ).fetchall()
        for row in rows:
            found[int(row[0])] = (row[1], row[2] or "")
    return found


def _edges_among(
    store: GraphStore, sources: list[str], members: set[str], where: str, params: tuple,
) -> dict[str, list[str]]:
    """Edges from *sources* to *members* matching the fixed *where* text, by source."""
    adjacency: dict[str, list[str]] = {}
    for i in range(0, len(sources), _SQL_BATCH):
        batch = sources[i:i + _SQL_BATCH]
        rows = store._conn.execute(
            "SELECT source_qualified, target_qualified FROM edges "
            f"WHERE source_qualified IN ({','.join('?' * len(batch))}) "  # nosec B608
            # No ORDER BY: a shortest distance does not depend on edge order, and sorting
            # by id makes SQLite walk every edge of the kind instead of the source index.
            f"AND {where}",
            (*batch, *params),
        ).fetchall()
        for row in rows:
            if row[1] in members:
                adjacency.setdefault(row[0], []).append(row[1])
    return adjacency


def _hcl_edges(store: GraphStore, members: set[str]) -> dict[str, list[str]]:
    """The Terraform module edges the tracer derives, kept to the flow's steps."""
    rows = store._conn.execute("SELECT * FROM nodes WHERE language = 'hcl'").fetchall()
    graph = build_hcl_flow_graph(store, [store._row_to_node(r) for r in rows])
    return {
        source: [t for t in targets if t in members]
        for source, targets in graph.edges.items()
        if source in members
    }


def step_depths(store: GraphStore, path_ids: list[int]) -> dict[str, Any]:
    """Depth of every step of a flow whose stored path is *path_ids* (entry first).

    Returns ``{"depths": {node_id: (depth or None, depth_source)}, "computed": bool,
    "reason": str or None}``. ``computed`` is False, with a reason and an empty
    ``depths``, when the flow is larger than :data:`MAX_DEPTH_STEPS` or its entry is
    no longer in the graph.
    """
    if not path_ids:
        return {"depths": {}, "computed": False, "reason": "the flow has no steps"}
    if len(path_ids) > MAX_DEPTH_STEPS:
        return {
            "depths": {}, "computed": False,
            "reason": (
                f"the flow has {len(path_ids)} steps, more than the {MAX_DEPTH_STEPS} "
                "for which depths are computed"
            ),
        }
    nodes = _step_nodes(store, list(dict.fromkeys(path_ids)))
    entry = nodes.get(path_ids[0])
    if entry is None:
        return {
            "depths": {}, "computed": False,
            "reason": "the flow's entry node is no longer in the graph",
        }
    members = {qn for qn, _ in nodes.values()}
    sources = sorted(members)

    calls = _edges_among(store, sources, members, "kind = 'CALLS'", ())
    by_calls = _bfs(entry[0], calls)

    by_all = by_calls
    if len(by_calls) < len(members):
        # Only now are the tracer's other edges worth reading.
        extra: dict[str, list[str]] = {}
        asl_sources = sorted(qn for qn, lang in nodes.values() if lang == "asl")
        if asl_sources:
            labels = _ASL_FLOW_RESOLUTIONS
            extra = _edges_among(
                store, asl_sources, members,
                "(kind = 'TRANSITIONS_TO' OR (kind = 'REFERENCES' AND json_valid(extra) "
                f"AND json_extract(extra, '$.resolution') IN ({','.join('?' * len(labels))})))",
                tuple(labels),
            )
        if any(lang == "hcl" for _, lang in nodes.values()):
            for source, targets in _hcl_edges(store, members).items():
                extra.setdefault(source, []).extend(targets)
        if extra:
            merged = {source: list(targets) for source, targets in calls.items()}
            for source, targets in extra.items():
                merged.setdefault(source, []).extend(targets)
            by_all = _bfs(entry[0], merged)

    depths: dict[int, tuple[int | None, str]] = {}
    for node_id, (qn, _lang) in nodes.items():
        depth = by_all.get(qn)
        if depth is None:
            depths[node_id] = (None, SOURCE_UNAVAILABLE)
        elif depth == 0:
            depths[node_id] = (0, SOURCE_ENTRY)
        elif by_calls.get(qn) == depth:
            depths[node_id] = (depth, SOURCE_CALLS)
        else:
            depths[node_id] = (depth, SOURCE_FLOW_EDGES)
    return {"depths": depths, "computed": True, "reason": None}


def attach_step_depths(store: GraphStore, flow: dict[str, Any]) -> None:
    """Add ``depth`` and ``depth_source`` to every step of *flow*, and say what is missing.

    Works on the whole flow, before it is cut into pages, so the counts are for the
    flow and not for one page. Adds to the flow: ``step_depth_note``;
    ``steps_without_depth`` (a count) and ``step_depth_unavailable_reason`` when any
    step has no depth; ``step_depth_max`` when depths were computed.
    """
    steps = flow.get("steps") or []
    path_ids = [int(i) for i in flow.get("path") or []]
    try:
        result = step_depths(store, path_ids)
    except sqlite3.Error as exc:
        logger.warning("flow step depths: could not read the edges: %s", exc)
        result = {
            "depths": {}, "computed": False,
            "reason": "the flow's edges could not be read",
        }
    depths = result["depths"]
    missing = 0
    deepest = 0
    for step in steps:
        depth, source = depths.get(step.get("node_id"), (None, SOURCE_UNAVAILABLE))
        step["depth"] = depth
        step["depth_source"] = source
        if depth is None:
            missing += 1
        else:
            deepest = max(deepest, depth)
    if not steps:
        return
    flow["step_depth_note"] = DEPTH_FIELDS_NOTE
    if result["computed"]:
        flow["step_depth_max"] = deepest
    if missing:
        flow["steps_without_depth"] = missing
        flow["step_depth_unavailable_reason"] = result["reason"] or (
            "no path from the flow's entry to these steps over the edges stored now "
            "(the graph may have changed since the flow was traced)"
        )
