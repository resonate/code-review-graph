"""Graph analysis: hub detection, bridge nodes, knowledge gaps, import cycles,
surprise scoring, suggested questions."""

from __future__ import annotations

import logging
import os
import re
import time
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any

from .constants import (
    IMPORT_CONTEXT_DEFERRED,
    IMPORT_CONTEXT_KEY,
    IMPORT_CONTEXT_PARENT_PACKAGE,
    IMPORT_CONTEXT_TYPE_ONLY,
    env_int,
)
from .graph import (
    RESOLUTION_UNRESOLVED,
    GraphEdge,
    GraphNode,
    GraphStore,
    _sanitize_name,
)
from .migrations import TARGET_RESOLUTION_KINDS
from .parser import is_test_file, normalize_file_path, repo_relative_path
from .query_cache import CountedCache

logger = logging.getLogger(__name__)

# How much of one import cycle is spelled out. A cycle can hold hundreds of files
# and each row carries paths, so the rest is told as a count.
_MAX_CYCLE_FILES = 10
_MAX_CYCLE_HOPS = 10
# The untested-hotspot list stops here; the tool never shows more.
_MAX_UNTESTED_HOTSPOTS = 20
# Files a package manager writes, whatever the ecosystem names them.
_LOCKFILE_NAMES = frozenset({
    "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml",
    "poetry.lock", "uv.lock", "pipfile.lock", "cargo.lock", "gemfile.lock",
    "composer.lock", "go.sum", "gradle.lockfile", "packages.lock.json", "flake.lock",
})
_LOCKFILE_SUFFIXES = (".lock", ".lock.hcl", ".lockfile", "-lock.json", "-lock.yaml")
# Folders that hold tooling around the code, not the code.
_NON_CODE_DIRS = frozenset({".storybook", ".github"})


#: Kinds that describe a configuration or data document, not code. A key in a JSON or YAML
#: file, a Liquid output or a Spring property is often a leaf by nature, so it is never a
#: knowledge gap just because nothing links to it.
CONFIG_DOCUMENT_KINDS = frozenset({"JsonPath", "YamlPath", "Output", "ConfigProperty"})


def _is_test_node(node: Any, repo_root: str | None) -> bool:
    """Whether *node* is test code: a Test node, a flagged one, or one in a test file."""
    return bool(
        node.kind == "Test"
        or node.is_test
        or is_test_file(node.file_path, repo_root)
    )


#: Directories and file names of generated code (jOOQ, protobuf, ``__generated__`` and the
#: like). ``find_large_functions`` leaves the same paths out of its ranking.
_GENERATED_PATH_RE = re.compile(
    r"(^|/)(__generated__|generated)/|\.generated\.|_pb2(_grpc)?\.py$",
    re.IGNORECASE,
)


def is_generated_file(path: str, repo_root: str | None = None) -> bool:
    """Whether *path* is generated code, judged on the path under the repository root."""
    relative = repo_relative_path(path, repo_root) if repo_root else None
    return bool(_GENERATED_PATH_RE.search(relative or path.replace("\\", "/")))


def _is_non_code(node: GraphNode) -> bool:
    """Is this node documentation, a lockfile entry or tooling, not code?

    Such nodes are isolated or unreferenced by nature (an HTML anchor, a provider
    pinned in ``.terraform.lock.hcl``, a Storybook mock, a Dockerfile stage), so
    listing them as gaps tells the reader nothing.
    """
    if node.kind == "DocSection" or node.name.startswith("stage:"):
        return True
    parts = node.file_path.replace("\\", "/").lower().split("/")
    base = parts[-1]
    return (
        base in _LOCKFILE_NAMES
        or base.endswith(_LOCKFILE_SUFFIXES)
        or base.startswith("dockerfile")
        or base.endswith(".dockerfile")
        or base == "containerfile"
        or any(part in _NON_CODE_DIRS for part in parts[:-1])
    )




def _is_constructor(node: GraphNode) -> bool:
    """Is this a constructor: a function named for the class that holds it?

    Java, Kotlin, C# and Scala write constructors that way, and the parser flags
    Java's. Frameworks (Guice, Spring) call them, so no call edge names them.
    """
    if node.kind != "Function":
        return False
    if node.extra.get("java_constructor"):
        return True
    return bool(node.parent_name) and node.name == node.parent_name.rsplit(".", 1)[-1]


_DUNDER_METHOD = re.compile(r"^__\w+__$")


def _is_runtime_called_dunder(node: GraphNode) -> bool:
    """Is this a ``__init__``, ``__repr__`` or other dunder method of a class?

    The interpreter calls these, so no call edge names them and "nothing calls it" says
    nothing about them.
    """
    return (
        node.kind == "Function"
        and bool(node.parent_name)
        and bool(_DUNDER_METHOD.match(node.name))
    )


def _is_untestable_here(node: GraphNode) -> bool:
    """Is this a node no test can cover by design: a config document key or a Step
    Functions state or machine (an ASL file is run by AWS, not called by a test)?
    """
    return node.kind in CONFIG_DOCUMENT_KINDS or node.language == "asl"


# Edges that say a node builds on another one.
_OUTGOING_USE_KINDS = frozenset({"CALLS", "REFERENCES"})


def _is_bare_name_edge(edge: GraphEdge, known: set[str]) -> bool:
    """Is this call or reference bound to nothing but a bare name?

    ``unresolved`` is what ``query_graph_tool`` counts as a guess: no node answers
    to the target, so it is a name like ``get`` or ``parse`` that says nothing
    about which symbol was meant. A graph that stores no verdict falls back to the
    same node-existence test.
    """
    if edge.target_resolution is not None:
        return edge.target_resolution == RESOLUTION_UNRESOLVED
    return edge.kind in TARGET_RESOLUTION_KINDS and edge.target_qualified not in known


#: Ceiling on the weight of a call bound to a node by its bare name alone when other
#: non-test definitions share that name (every ``x.get()`` lands on one ``get``). The
#: weight is ``min(this, 1 / definitions)``: the more nodes share the name, the less a
#: name match says about which one was meant.
NAME_MATCHED_EDGE_WEIGHT = 0.25
#: Edge ``extra`` keys: the resolver bound the edge from a bare name, and the parser
#: saw a receiver whose class is known (that one is real evidence, not a name match).
_NAME_BOUND_KEY = "bare_call_target"
_RECEIVER_CLASS_KEY = "receiver_class"


def _shared_definition_names(nodes: list[GraphNode]) -> dict[str, int]:
    """Names that more than one non-test, non-File node defines, with how many do."""
    counts = Counter(
        n.name for n in nodes if n.kind != "File" and not n.is_test and n.kind != "Test"
    )
    return {name: c for name, c in counts.items() if c > 1}


def _name_matched_weight(definitions: int) -> float:
    """Weight of a name-matched edge to a name that *definitions* nodes share."""
    return min(NAME_MATCHED_EDGE_WEIGHT, 1.0 / max(definitions, 1))


def _is_name_matched_edge(
    edge: GraphEdge, node_map: dict[str, GraphNode], shared: dict[str, int] | set[str],
) -> bool:
    """Is this CALLS edge a resolver's pick by bare name, to a name many symbols share?

    Mirror of :func:`_name_matched_edges_sql`.
    """
    if edge.kind != "CALLS" or _NAME_BOUND_KEY not in edge.extra:
        return False
    if _RECEIVER_CLASS_KEY in edge.extra:
        return False
    target = node_map.get(edge.target_qualified)
    return target is not None and target.name in shared


def _name_matched_edges_sql(store: GraphStore) -> set[tuple[str, str]]:
    """``(source, target)`` pairs whose every edge is a name-matched call.

    Same predicate as :func:`_is_name_matched_edge`, in SQL so the betweenness graph
    needs no extra Python pass over the edges.
    """
    matched = (
        "o.kind = 'CALLS' AND o.extra LIKE '%\"bare_call_target\"%' "
        "AND o.extra NOT LIKE '%\"receiver_class\"%'"
    )
    import sqlite3

    try:
        rows = store._conn.execute(  # noqa: S608  # nosec B608 - constant text
        "SELECT DISTINCT e.source_qualified, e.target_qualified FROM edges e "
        "JOIN nodes t ON t.qualified_name = e.target_qualified "
        "WHERE e.kind = 'CALLS' AND e.extra LIKE '%\"bare_call_target\"%' "
        "AND e.extra NOT LIKE '%\"receiver_class\"%' "
        "AND t.name IN (SELECT name FROM nodes WHERE kind != 'File' AND is_test = 0 "
        "AND kind != 'Test' GROUP BY name HAVING COUNT(*) > 1) "
        "AND NOT EXISTS (SELECT 1 FROM edges o "
        "WHERE o.source_qualified = e.source_qualified "
        f"AND o.target_qualified = e.target_qualified AND NOT ({matched}))"
        ).fetchall()
    except sqlite3.Error:
        return set()
    return {(r[0], r[1]) for r in rows}


def _traced_edges(
    edges: list[GraphEdge], known: set[str],
) -> tuple[list[GraphEdge], dict[str, int]]:
    """The edges that name a node, and how many bare-name edges touch each node."""
    traced: list[GraphEdge] = []
    bare: dict[str, int] = Counter()
    for e in edges:
        if _is_bare_name_edge(e, known):
            bare[e.source_qualified] += 1
            bare[e.target_qualified] += 1
        else:
            traced.append(e)
    return traced, bare


_PY_ENUM_BASES = frozenset({"Enum", "IntEnum", "StrEnum", "Flag", "IntFlag", "ReprEnum"})
_PY_DATA_BASES = {"NamedTuple": "namedtuple", "TypedDict": "typeddict", "BaseModel": "pydantic"}
_LOMBOK_DATA_ANNOTATIONS = frozenset({
    "Data", "Value", "Getter", "Setter", "Builder", "SuperBuilder", "AllArgsConstructor",
    "NoArgsConstructor", "RequiredArgsConstructor", "ToString", "EqualsAndHashCode",
    "With", "Jacksonized",
})
_VALUE_METHODS = frozenset({"equals", "hashCode", "toString", "canEqual", "builder", "toBuilder"})
_ACCESSOR_RE = re.compile(r"^(get|set|is)[A-Z0-9_]")


def _annotation_name(text: str) -> str:
    """``@lombok.Data(x=1)`` -> ``Data``."""
    return text.lstrip("@").split("(", 1)[0].rsplit(".", 1)[-1].strip()


def _arity(params: str | None) -> int:
    """Number of parameters in a ``(T a, Map<K, V> b)`` signature text."""
    inner = (params or "").strip().strip("()").strip()
    if not inner:
        return 0
    depth = 0
    count = 1
    for ch in inner:
        if ch in "<[(":
            depth += 1
        elif ch in ">])":
            depth -= 1
        elif ch == "," and depth == 0:
            count += 1
    return count


def _is_accessor(method: tuple[str, str | None]) -> bool:
    """A value method, a no-argument ``get``/``is`` or a one-argument ``set``.

    The argument count keeps a static ``isStreamTag(type)`` helper from passing as one.
    """
    name, params = method
    if name in _VALUE_METHODS:
        return True
    if not _ACCESSOR_RE.match(name):
        return False
    return _arity(params) == (1 if name.startswith("set") else 0)


def data_type_label(
    node: GraphNode,
    methods: list[tuple[str, str | None]] | None = None,
    bases: set[str] | None = None,
) -> str | None:
    """Why *node* is a data carrier, or None when it is not one (or cannot be told).

    Decided from what the parser recorded (``extra['type_form']``, ``decorators``,
    ``java_kind``, ``ts_data_shape``), the base names of its INHERITS edges and the
    names of its methods, never from the class name. A class with a method other than
    an accessor (Java) or a non-dunder method (Python, Kotlin, C#) is never a data type,
    so Lombok annotations alone do not decide it. *methods* are ``(name, params)`` pairs.
    A Java class with neither Lombok annotations nor an accessor (an exception, a constants
    holder) is not one. Enums always are. Labels: ``enum``,
    ``record``, ``data_class``, ``lombok_data``, ``pojo``, ``dataclass``, ``namedtuple``,
    ``typeddict``, ``pydantic``, ``interface``, ``type_alias``.
    """
    if node.kind != "Class":
        return None
    extra = node.extra or {}
    methods = methods or []
    bases = bases or set()
    form = extra.get("type_form")
    if form == "enum" or (node.language == "python" and bases & _PY_ENUM_BASES):
        return "enum"
    if node.language in ("typescript", "tsx"):
        if extra.get("ts_data_shape"):
            return "interface" if extra.get("typescript_kind") == "interface_declaration" \
                else "type_alias"
        return None
    if form in ("record", "data_class"):
        return form if all(_is_accessor(m) for m in methods) else None
    if node.language == "python":
        if any(not (m[0].startswith("__") and m[0].endswith("__")) for m in methods):
            return None
        decorators = {_annotation_name(d) for d in extra.get("decorators") or []}
        if "dataclass" in decorators:
            return "dataclass"
        return next((label for b, label in _PY_DATA_BASES.items() if b in bases), None)
    if node.language == "java" and extra.get("java_kind") == "concrete":
        if extra.get("spring_stereotype"):
            return None
        members = [m for m in methods if m[0] != node.name]
        behavior = [m for m in members if not _is_accessor(m)]
        annotations = {_annotation_name(a) for a in extra.get("decorators") or []}
        lombok = bool(annotations & _LOMBOK_DATA_ANNOTATIONS)
        if behavior or not (lombok or members):
            return None
        return "lombok_data" if lombok else "pojo"
    return None


def _class_members(nodes: list[GraphNode], raw_edges: list[GraphEdge]) -> tuple[
    dict[tuple[str, str], list[tuple[str, str | None]]], dict[str, set[str]],
]:
    """Method (name, params) pairs per (file, class scope) and INHERITS base names per class."""
    methods: dict[tuple[str, str], list[tuple[str, str | None]]] = defaultdict(list)
    for n in nodes:
        # A compiler-written member (``builder()``, a record accessor) is not behaviour.
        if n.kind == "Function" and n.parent_name and not (n.extra or {}).get("synthesized"):
            methods[(n.file_path, n.parent_name)].append((n.name, n.params))
    bases: dict[str, set[str]] = defaultdict(set)
    for e in raw_edges:
        if e.kind == "INHERITS":
            bases[e.source_qualified].add(re.split(r"[.:]", e.target_qualified)[-1])
    return methods, bases


#: Orderings ``find_hub_nodes`` offers; the first is the default.
HUB_RANK_BY = ("resolved", "total")


def find_hub_nodes(
    store: GraphStore,
    top_n: int = 10,
    include_tests: bool = True,
    exclude_leaf_primitives: bool = False,
    include_config: bool = True,
    *,
    nodes: list[GraphNode] | None = None,
    edges: list[GraphEdge] | None = None,
    include_generated: bool = True,
    stats: dict[str, int] | None = None,
    exclude_data_types: bool = False,
    rank_by: str = "resolved",
) -> list[dict]:
    """Find the most connected nodes (highest in+out degree), excluding File nodes.

    Test nodes are left out unless *include_tests* is true, before ranking.
    Config document nodes (``$`` of a JSON file, YAML paths, outputs, properties) are
    left out the same way unless *include_config* is true: one of them is touched by
    every key beneath it and says nothing about structure.

    Edges that are only a bare-name match (an unresolved call target such as
    ``get`` or ``parse``) are not counted: they inflate whichever symbol makes
    many calls and say nothing about structure. ``resolution_split`` tells how
    many edges of each kind touch the node.

    With *exclude_leaf_primitives*, nodes that call or reference no indexed
    non-test node are skipped: a design-system component resolves correctly and
    still tells a reviewer nothing.

    Calls a resolver bound to a node by bare name alone (``x.get()`` landing on the one
    ``get`` in reach) count ``min(NAME_MATCHED_EDGE_WEIGHT, 1 / n)`` when ``n > 1``
    non-test definitions share that name, so a name defined on many classes is damped
    harder than one defined twice. Ranking uses ``ranking_degree`` (weighted);
    ``total_degree`` stays the raw count.

    Every row carries ``resolved_degree`` (traced edges that are not name matches),
    ``unresolved_degree`` (bare-name edges plus name-matched calls to a shared name) and
    ``resolved_share`` (``resolved / (resolved + unresolved)``). *rank_by* ``"resolved"``
    (default) orders by ``resolved_degree``, so a generic name such as ``insert`` or
    ``execute`` that only looks hot through name collisions drops; ``"total"`` keeps the
    older order by the damped ``ranking_degree``. Ties fall back to the other measure and
    then to the qualified name.

    Generated code (see ``is_generated_file``) is left out unless *include_generated* is true;
    a *stats* dict receives ``generated_excluded``, the number of nodes that cost.

    With *exclude_data_types*, data carriers (see ``data_type_label``: enums, records,
    Lombok or accessor-only Java classes, dataclasses, TS interfaces and type aliases
    with no methods) are left out before ranking and counted in ``stats['data_types_excluded']``.
    Every row carries ``data_type``, the label or None, whether or not they are left out.

    Returns list of dicts with: name, qualified_name, kind, file,
    in_degree, out_degree, total_degree, ranking_degree, community_id, data_type,
    resolution_split
    (``direct``: edges counted, ``bare_name``: edges left out)
    """
    if rank_by not in HUB_RANK_BY:
        raise ValueError(f"rank_by must be one of {list(HUB_RANK_BY)}, got {rank_by!r}")
    # Get all non-File nodes
    if nodes is None:
        nodes = store.get_all_nodes(exclude_files=True)
    node_map = {n.qualified_name: n for n in nodes}
    raw_edges = store.get_all_edges() if edges is None else edges
    edges, bare = _traced_edges(raw_edges, set(node_map))
    methods_of, bases_of = _class_members(nodes, raw_edges)
    in_degree: dict[str, int] = Counter()
    out_degree: dict[str, int] = Counter()
    weighted: dict[str, float] = Counter()
    name_matched: dict[str, int] = Counter()
    shared = _shared_definition_names(nodes)
    builds_on: set[str] = set()
    for e in edges:
        out_degree[e.source_qualified] += 1
        in_degree[e.target_qualified] += 1
        w = 1.0
        if _is_name_matched_edge(e, node_map, shared):
            w = _name_matched_weight(shared[node_map[e.target_qualified].name])
            name_matched[e.source_qualified] += 1
            name_matched[e.target_qualified] += 1
        weighted[e.source_qualified] += w
        weighted[e.target_qualified] += w
        if e.kind in _OUTGOING_USE_KINDS:
            target = node_map.get(e.target_qualified)
            if target is not None and not target.is_test:
                builds_on.add(e.source_qualified)
    community_map = store.get_all_community_ids()
    repo = store.get_repo_root() if not (include_tests and include_generated) else None
    root = None if include_tests else repo
    generated_excluded = 0
    data_types_excluded = 0

    scored: list[dict[str, Any]] = []
    for n in nodes:
        if not include_tests and _is_test_node(n, root):
            continue
        if not include_config and n.kind in CONFIG_DOCUMENT_KINDS:
            continue
        qn = n.qualified_name
        ind = in_degree.get(qn, 0)
        outd = out_degree.get(qn, 0)
        total = ind + outd
        if total == 0:
            continue
        if exclude_leaf_primitives and qn not in builds_on:
            continue
        if not include_generated and is_generated_file(n.file_path, repo):
            generated_excluded += 1
            continue
        data_type = None
        if n.kind == "Class":
            scope = f"{n.parent_name}.{n.name}" if n.parent_name else n.name
            data_type = data_type_label(
                n, methods_of.get((n.file_path, scope)), bases_of.get(qn),
            )
        if exclude_data_types and data_type:
            data_types_excluded += 1
            continue
        nm = name_matched.get(qn, 0)
        unresolved = bare.get(qn, 0) + nm
        resolved = total - nm
        scored.append({
            "name": _sanitize_name(n.name),
            "qualified_name": n.qualified_name,
            "kind": n.kind,
            "parent_name": _sanitize_name(n.parent_name) if n.parent_name else None,
            "file": n.file_path,
            "in_degree": ind,
            "out_degree": outd,
            "total_degree": total,
            "ranking_degree": round(weighted.get(qn, 0.0), 2),
            "resolved_degree": resolved,
            "unresolved_degree": unresolved,
            "resolved_share": (
                round(resolved / (resolved + unresolved), 2) if resolved + unresolved else 0.0
            ),
            "community_id": community_map.get(qn),
            "data_type": data_type,
            "bare_name_edges": bare.get(qn, 0),
            "resolution_split": {"direct": total, "bare_name": bare.get(qn, 0)},
        })

    # Equal degrees are ordered by qualified name, so a ranking read in pages never
    # repeats or skips a node.
    if rank_by == "resolved":
        scored.sort(key=lambda x: (
            -x["resolved_degree"], -x["ranking_degree"], x["qualified_name"],
        ))
    else:
        scored.sort(key=lambda x: (-x["ranking_degree"], x["qualified_name"]))
    if stats is not None:
        stats["generated_excluded"] = generated_excluded
        stats["data_types_excluded"] = data_types_excluded
    return scored[:top_n]


#: Above this many nodes betweenness is estimated from ``_BETWEENNESS_SAMPLE`` pivots.
_BETWEENNESS_EXACT_LIMIT = 5000
_BETWEENNESS_SAMPLE = 500
#: Seed of the pivot draw. Fixed, so a ranking read in pages is not redrawn between pages.
_BETWEENNESS_SEED = 0
#: Set to ``networkx`` to score a large graph with networkx's own sampler (slower, and the
#: exact figures the tool gave before igraph was used).
_BETWEENNESS_ENGINE_ENV = "CRG_BETWEENNESS_ENGINE"
_BRIDGE_CACHE_KEY = "bridge_scores"
#: Bump when the scoring changes, so an older cached result is never served.
_BRIDGE_CACHE_VERSION = 2


def _bridge_cache_signature(store: GraphStore) -> list[Any]:
    """What the betweenness scores depend on: the nodes, the edges and which are bare names.

    Cheap (two aggregate scans, no rows loaded). Any insert, delete or rewrite of a
    node or edge moves the count, the highest id, the newest ``updated_at`` or the number
    of unresolved edges, so a changed graph never reads another graph's scores.
    """
    conn = store._conn
    nodes = conn.execute(
        "SELECT COUNT(*), MAX(id), MAX(updated_at) FROM nodes"
    ).fetchone()
    edges = conn.execute(
        "SELECT COUNT(*), MAX(id), MAX(updated_at), "
        "COALESCE(SUM(target_resolution = 'unresolved'), 0) FROM edges"
    ).fetchone()
    engine = os.environ.get(_BETWEENNESS_ENGINE_ENV, "").lower() == "networkx"
    return [_BRIDGE_CACHE_VERSION, engine, tuple(nodes), tuple(edges)]


def _compute_betweenness(store: GraphStore) -> dict[str, float]:
    """Betweenness of every node over the resolved edges (see :func:`find_bridge_nodes`)."""
    import networkx as nx

    # A call to a bare name is no path: through it, every caller of ``get`` would sit
    # next to every other, and the shortest paths between regions would run through names.
    # Name-matched calls (see NAME_MATCHED_EDGE_WEIGHT) are dropped for the same reason.
    full = store._build_networkx_graph()
    name_matched = _name_matched_edges_sql(store)
    nxg = full.edge_subgraph(
        (u, v) for u, v, d in full.edges(data=True)
        if not d.get("unresolved_target") and (u, v) not in name_matched
    ).copy()
    try:
        n_nodes = nxg.number_of_nodes()
        if n_nodes == 0:
            return {}
        if n_nodes <= _BETWEENNESS_EXACT_LIMIT:
            return dict(nx.betweenness_centrality(nxg, normalized=True))
        k = min(_BETWEENNESS_SAMPLE, n_nodes)
        scores = _sampled_betweenness_igraph(nxg, k)
        if scores is None:
            scores = nx.betweenness_centrality(
                nxg, k=k, normalized=True, seed=_BETWEENNESS_SEED,
            )
        return dict(scores)
    finally:
        del nxg, full
        store.shrink_memory(clear_nx_cache=True)


def _networkx_excludes_pivot_self_pairs() -> bool:
    """Which of networkx's two sampled-rescaling rules this install follows."""
    import inspect

    from networkx.algorithms.centrality import betweenness as nx_betweenness

    return "sampled_nodes" in inspect.signature(nx_betweenness._rescale).parameters


def _sampled_betweenness_igraph(nxg: Any, k: int) -> dict[str, float] | None:
    """Sampled betweenness from igraph's C code, or ``None`` when igraph is missing.

    Draws the same *k* pivots as ``networkx.betweenness_centrality(k=k, seed=0)`` and
    scales the sums the same way, so it estimates the same quantity: the scores agree
    with networkx to float precision (1e-12; only the summation order differs). networkx
    runs a pure-Python BFS per pivot, which is the cost this avoids.
    """
    from .communities import IGRAPH_AVAILABLE

    if not IGRAPH_AVAILABLE or os.environ.get(_BETWEENNESS_ENGINE_ENV, "").lower() == "networkx":
        return None
    try:
        import random

        import igraph as ig

        nodes = list(nxg)
        n = len(nodes)
        if n < 3:
            return None
        index = {qn: i for i, qn in enumerate(nodes)}
        pivots = random.Random(_BETWEENNESS_SEED).sample(nodes, k)
        graph = ig.Graph(
            n=n, edges=[(index[u], index[v]) for u, v in nxg.edges()], directed=True,
        )
        raw = graph.betweenness(directed=True, sources=[index[qn] for qn in pivots])
        pivot_set = set(pivots)
        if _networkx_excludes_pivot_self_pairs():
            # networkx >= 3.5: a pivot cannot count itself as an end of a pair, so its
            # sum is divided by k - 1 where every other node's is divided by k.
            other = 1.0 / (k * (n - 2))
            source = 1.0 / ((k - 1) * (n - 2)) if k > 1 else float("nan")
            return {
                qn: raw[i] * (source if qn in pivot_set else other)
                for i, qn in enumerate(nodes)
            }
        scale = n / (k * (n - 1) * (n - 2))
        return {qn: raw[i] * scale for i, qn in enumerate(nodes)}
    except Exception as exc:  # igraph API drift must never break the tool
        logger.warning("igraph betweenness failed, using networkx: %s", exc)
        return None


#: Counts the stored betweenness scores (``metadata``) used or recomputed, so ``_cost.cache``
#: says ``warm`` for a bridge or suggested-questions call answered from them.
BRIDGE_SCORES = CountedCache("bridge_scores")


def _betweenness_scores(store: GraphStore) -> dict[str, float]:
    """Positive betweenness scores of the graph, computed once per graph state.

    A tool call opens a fresh store, so nothing in memory survives between calls; the
    scores are kept in the ``metadata`` table beside the graph, keyed by
    :func:`_bridge_cache_signature`. ``find_bridge_nodes`` and
    ``generate_suggested_questions`` read the same entry. A graph that cannot be written
    (read-only, locked by the indexer) just computes every time.
    """
    import json
    import sqlite3

    signature = _bridge_cache_signature(store)
    try:
        cached = store.get_metadata(_BRIDGE_CACHE_KEY)
        if cached:
            payload = json.loads(cached)
            if payload.get("signature") == json.loads(json.dumps(signature)):
                scores_ = {str(qn): float(s) for qn, s in payload["scores"].items()}
                BRIDGE_SCORES.hit()
                return scores_
    except (ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
        logger.warning("Ignoring unreadable bridge score cache", exc_info=True)

    BRIDGE_SCORES.miss()
    scores = {qn: s for qn, s in _compute_betweenness(store).items() if s > 0}
    try:
        store.set_metadata(
            _BRIDGE_CACHE_KEY, json.dumps({"signature": signature, "scores": scores}),
        )
    except sqlite3.Error as exc:
        logger.warning("Could not cache bridge scores: %s", exc)
    return scores


def find_bridge_nodes(
    store: GraphStore, top_n: int = 10, include_tests: bool = True,
    include_config: bool = True,
    include_generated: bool = True,
    stats: dict[str, int] | None = None,
) -> list[dict]:
    """Find nodes with highest betweenness centrality.

    These are architectural chokepoints that sit on shortest paths
    between many node pairs. If they break, multiple communities
    lose connectivity. Test nodes are left out unless *include_tests* is true; they still
    count as paths while betweenness is computed, and are dropped before ranking.
    Config document nodes are dropped the same way unless *include_config* is true, and
    generated code unless *include_generated* is true (counted in ``stats``).

    Returns list of dicts with: name, qualified_name, kind, file,
    betweenness, community_id
    """
    bc = _betweenness_scores(store)
    if not bc:
        return []

    community_map = store.get_all_community_ids()
    node_map = {
        n.qualified_name: n
        for n in store.get_all_nodes(exclude_files=True)
    }

    repo = store.get_repo_root() if not (include_tests and include_generated) else None
    root = None if include_tests else repo
    generated_excluded = 0
    results = []
    for qn, score in bc.items():
        if score <= 0 or qn not in node_map:
            continue
        n = node_map[qn]
        if n.kind == "File":
            continue
        if not include_tests and _is_test_node(n, root):
            continue
        if not include_config and n.kind in CONFIG_DOCUMENT_KINDS:
            continue
        if not include_generated and is_generated_file(n.file_path, repo):
            generated_excluded += 1
            continue
        results.append({
            "name": _sanitize_name(n.name),
            "qualified_name": n.qualified_name,
            "kind": n.kind,
            "file": n.file_path,
            "betweenness": round(score, 6),
            "community_id": community_map.get(qn),
        })

    # Equal scores are ordered by qualified name, so a ranking read in pages never
    # repeats or skips a node.
    results.sort(key=lambda x: (-float(x["betweenness"]), str(x["qualified_name"])))  # type: ignore[arg-type]
    if stats is not None:
        stats["generated_excluded"] = generated_excluded
    return results[:top_n]


def _shortest_loop(adjacency: dict[str, set[str]], start: str) -> list[str]:
    """Return the fewest files that lead from *start* back to itself."""
    came_from: dict[str, str] = {}
    queue = deque([start])
    while queue:
        current = queue.popleft()
        for neighbour in sorted(adjacency.get(current, ())):
            if neighbour == start:
                loop = [current]
                while loop[-1] != start:
                    loop.append(came_from[loop[-1]])
                return loop[::-1]
            if neighbour not in came_from:
                came_from[neighbour] = current
                queue.append(neighbour)
    return [start]


def find_import_cycles(
    store: GraphStore,
    edges: list[GraphEdge] | None = None,
    repo_root: Path | None = None,
) -> list[dict]:
    """Find groups of files that import each other, worst first.

    Only imports that run count: one under ``if TYPE_CHECKING`` or written
    ``import type`` never does. Only imports that name a file count too, so Go
    packages, which the compiler already keeps free of cycles, and C# namespaces
    are not followed.

    Returns list of dicts with: name (one loop, written out), size (files in the
    group), load_time (the loop can fail as the files load; False means every
    loop has an import that runs late), files, loop_length, and cycle (that
    loop's imports with their lines). Paths are relative to *repo_root* when it
    is given. Long lists are cut: size and loop_length keep the real counts.
    """
    import networkx as nx

    files = set(store.get_all_files())
    all_imports: dict[tuple[str, str], int] = {}
    load_imports: dict[tuple[str, str], int] = {}
    for edge in store.get_all_edges() if edges is None else edges:
        source, target = edge.source_qualified, edge.target_qualified
        if (
            edge.kind != "IMPORTS_FROM"
            or source == target
            or source not in files
            or target not in files
        ):
            continue
        context = edge.extra.get(IMPORT_CONTEXT_KEY)
        if context in (IMPORT_CONTEXT_TYPE_ONLY, IMPORT_CONTEXT_PARENT_PACKAGE):
            continue
        pair = (source, target)
        all_imports[pair] = min(all_imports.get(pair, edge.line), edge.line)
        if context != IMPORT_CONTEXT_DEFERRED:
            load_imports[pair] = min(load_imports.get(pair, edge.line), edge.line)

    groups = [
        group
        for group in nx.strongly_connected_components(nx.DiGraph(list(all_imports)))
        if len(group) > 1
    ]
    if not groups:
        return []
    load_groups = sorted(
        (
            group
            for group in nx.strongly_connected_components(nx.DiGraph(list(load_imports)))
            if len(group) > 1
        ),
        key=lambda group: (-len(group), min(group)),
    )

    prefix = f"{normalize_file_path(repo_root)}/" if repo_root else ""

    def short(path: str) -> str:
        """Drop the repository's own folder: it would repeat in every row."""
        return _sanitize_name(path.removeprefix(prefix))

    def adjacency(imports: dict[tuple[str, str], int]) -> dict[str, set[str]]:
        result: dict[str, set[str]] = defaultdict(set)
        for source, target in imports:
            result[source].add(target)
        return result

    all_adjacency = adjacency(all_imports)
    load_adjacency = adjacency(load_imports)

    cycles: list[dict] = []
    for group in groups:
        # A loop that runs at load is the one that can fail, so show it first.
        load_group = next((g for g in load_groups if g <= group), None)
        if load_group is not None:
            loop = _shortest_loop(load_adjacency, min(load_group))
        else:
            loop = _shortest_loop(all_adjacency, min(group))
        hops = list(zip(loop, loop[1:] + loop[:1]))
        cycles.append({
            "name": _sanitize_name(" -> ".join(short(path) for path in [*loop, loop[0]])),
            "size": len(group),
            "load_time": load_group is not None,
            "files": [short(path) for path in sorted(group)[:_MAX_CYCLE_FILES]],
            "loop_length": len(loop),
            "cycle": [
                {
                    "file": short(source),
                    "line": load_imports.get((source, target), all_imports[(source, target)]),
                    "imports": short(target),
                }
                for source, target in hops[:_MAX_CYCLE_HOPS]
            ],
        })
    cycles.sort(key=lambda c: (not c["load_time"], -c["size"], c["name"]))
    return cycles


#: Hotspot candidates whose test coverage is looked up together.
_COVERAGE_CHUNK = 256


def _covered_names(store: GraphStore, names: list[str]) -> set[str]:
    """The *names* for which ``store.get_transitive_tests(name, include_callee_routes=False)``
    finds a test.

    Same answer as asking each name on its own. What a name's own call spends most of its
    time on is the walk through test helpers (two grouped queries per call); here that walk
    runs once for every name that no direct test covers. A class is asked together with the
    members it contains, as ``get_transitive_tests`` does.
    """
    seeds_of: dict[str, list[str]] = {name: [name] for name in names}
    for start in range(0, len(names), 450):
        batch = names[start:start + 450]
        marks = ",".join("?" for _ in batch)
        classes = [
            row["qualified_name"] for row in store._conn.execute(  # nosec B608
                f"SELECT qualified_name FROM nodes WHERE kind = 'Class' "
                f"AND qualified_name IN ({marks})", batch,
            ).fetchall()
        ]
        for cls in classes:
            for row in store._conn.execute(
                "SELECT target_qualified FROM edges "
                "WHERE source_qualified = ? AND kind = 'CONTAINS'", (cls,),
            ).fetchall():
                seeds_of[cls].append(row["target_qualified"])
    covered: set[str] = set()
    pending: list[str] = []
    for name in names:
        if store.get_transitive_tests(
            name, include_helper_routes=False, include_callee_routes=False,
        ):
            covered.add(name)
        else:
            pending.append(name)
    if pending:
        every = list(dict.fromkeys(seed for name in pending for seed in seeds_of[name]))
        routes = store._get_test_helper_routes(
            every, 2, env_int("CRG_MAX_TRANSITIVE_FRONTIER", 50), store.get_repo_root(),
        )
        covered.update(
            name for name in pending
            if any(routes.get(seed, {}).get("tests") for seed in seeds_of[name])
        )
    return covered


def find_knowledge_gaps(
    store: GraphStore,
    repo_root: Path | None = None,
    max_isolated: int | None = 50,
    max_untested: int | None = _MAX_UNTESTED_HOTSPOTS,
    include_tests: bool = True,
    include_non_code: bool = False,
    *,
    nodes: list[GraphNode] | None = None,
    edges: list[GraphEdge] | None = None,
    include_generated: bool = True,
    stats: dict[str, int] | None = None,
    exclude_data_types: bool = False,
) -> dict[str, list[dict]]:
    """Identify structural weaknesses in the codebase graph.

    Documentation sections, lockfile entries, Dockerfile stages and anything under
    ``.storybook`` or ``.github`` are left out of ``isolated_nodes`` and
    ``untested_hotspots`` unless *include_non_code* is set. So are constructors
    held by their class: a framework such as Guice calls them, so nothing in the
    graph does. A constructor with no CONTAINS edge is still reported.

    Returns dict with categories:
    - isolated_nodes: degree <= 1, disconnected from graph
    - thin_communities: fewer than 3 members
    - untested_hotspots: high-degree nodes with no TESTED_BY edges
    - single_file_communities: entire community in one file
    - import_cycles: files that import each other (see find_import_cycles)

    Configuration-document nodes (``CONFIG_DOCUMENT_KINDS``) are never isolated nodes. They and
    Step Functions (ASL) states and machines are left out of ``untested_hotspots`` unless
    *include_non_code* is set, since no test covers them by design. Dunder methods of a class
    (``__init__``, ``__repr__``) are left out of ``isolated_nodes`` for the same flag: the
    interpreter calls them, so no edge names them.
    Unless *include_tests* is true, test nodes are left out of the node lists and a
    community made only of test nodes is left out of the community lists.

    Generated code (see ``is_generated_file``) is left out of ``isolated_nodes`` and
    ``untested_hotspots`` unless *include_generated* is true. A *stats* dict receives
    ``generated_isolated_excluded`` and ``generated_hotspot_candidates_excluded`` (hotspot
    candidates are counted before their test coverage is looked up).

    Isolated nodes and untested hotspots are cut at *max_isolated* and *max_untested*
    (``None`` keeps every row, for a caller that pages). Every list has a fixed order.

    With *exclude_data_types*, data carriers (see ``data_type_label``) are left out of
    ``untested_hotspots`` before ranking; ``stats['data_types_excluded']`` counts them.
    """
    if edges is None:
        edges = store.get_all_edges()
    # Table order made explicit: the isolated list is read in node id order.
    all_nodes = sorted(
        store.get_all_nodes(exclude_files=True) if nodes is None else nodes,
        key=lambda n: n.id,
    )
    community_map = store.get_all_community_ids()
    test_root = None if include_tests else store.get_repo_root()
    test_qns = {n.qualified_name for n in all_nodes if _is_test_node(n, test_root)}
    nodes = all_nodes if include_tests else [
        n for n in all_nodes if n.qualified_name not in test_qns
    ]

    # Build degree map
    degree: dict[str, int] = Counter()
    contained: set[str] = set()
    for e in edges:
        degree[e.source_qualified] += 1
        degree[e.target_qualified] += 1
        if e.kind == "CONTAINS":
            contained.add(e.target_qualified)

    def expected(n: GraphNode) -> bool:
        """Never a gap: non-code, or a constructor its class contains (wired by a framework)."""
        if (n.extra or {}).get("synthesized"):
            # Written by the compiler (Lombok, a record, an enum): no source to test or use.
            return True
        if include_non_code:
            return False
        return _is_non_code(n) or (_is_constructor(n) and n.qualified_name in contained)

    repo = store.get_repo_root() if not (include_tests and include_generated) else None
    generated_isolated = 0
    generated_candidates = 0

    # 1. Isolated nodes (degree <= 1, not File)
    isolated = []
    for n in nodes:
        d = degree.get(n.qualified_name, 0)
        # A config key is never a gap, except a non-code one (a lockfile entry) that
        # include_non_code asked for.
        config_key = n.kind in CONFIG_DOCUMENT_KINDS and not (
            include_non_code and _is_non_code(n)
        )
        runtime_dunder = (
            not include_non_code and _is_runtime_called_dunder(n) and n.qualified_name in contained
        )
        if d <= 1 and not config_key and not expected(n) and not runtime_dunder:
            if not include_generated and is_generated_file(n.file_path, repo):
                generated_isolated += 1
                continue
            isolated.append({
                "name": _sanitize_name(n.name),
                "qualified_name": n.qualified_name,
                "kind": n.kind,
                "file": n.file_path,
                "degree": d,
            })

    # 2. Build community sizes and file maps from node data
    comm_sizes: Counter[int] = Counter()
    comm_files: dict[int, set[str]] = defaultdict(set)
    # Communities are structural, so their size counts every member; but a community
    # whose members are all tests says nothing about production code.
    comm_prod: set[int] = set()
    comm_test: set[int] = set()
    comm_code: set[int] = set()
    for n in all_nodes:
        cid = community_map.get(n.qualified_name)
        if cid is not None:
            comm_sizes[cid] += 1
            comm_files[cid].add(n.file_path)
            (comm_test if n.qualified_name in test_qns else comm_prod).add(cid)
            if n.kind not in CONFIG_DOCUMENT_KINDS:
                comm_code.add(cid)

    # Thin communities (< 3 members). A community made only of JSON or YAML
    # paths is one config document, which is a single file by nature.
    communities = sorted(
        (c for c in store.get_communities_list()
         if include_tests
         or int(c["id"]) not in comm_test - comm_prod),
        key=lambda c: int(c["id"]),
    )
    thin = []
    for c in communities:
        cid = int(c["id"])
        if cid not in comm_code and comm_sizes.get(cid, 0) > 0:
            continue
        size = comm_sizes.get(cid, 0)
        if size < 3:
            thin.append({
                "community_id": cid,
                "name": str(c["name"]),
                "size": size,
            })

    # 3. Untested hotspots (degree >= 5, no covering test). "Tested" is what
    # tests_for answers: a direct test, or one that reaches the node through
    # test helpers. A test of something the node merely calls is not coverage.
    # A hotspot is ranked like a hub: by the edges that name a node.
    named: dict[str, int] = Counter()
    for e in _traced_edges(edges, {n.qualified_name for n in nodes})[0]:
        named[e.source_qualified] += 1
        named[e.target_qualified] += 1
    candidates = [
        n for n in nodes
        if named.get(n.qualified_name, 0) >= 5 and not n.is_test
        and not expected(n)
        and (include_non_code or not _is_untestable_here(n))
    ]
    if not include_generated:
        kept = [n for n in candidates if not is_generated_file(n.file_path, repo)]
        generated_candidates = len(candidates) - len(kept)
        candidates = kept
    data_types_excluded = 0
    if exclude_data_types:
        methods_of, bases_of = _class_members(all_nodes, edges)
        kept = [
            n for n in candidates
            if not (
                n.kind == "Class" and data_type_label(
                    n,
                    methods_of.get((n.file_path, f"{n.parent_name}.{n.name}" if n.parent_name
                                    else n.name)),
                    bases_of.get(n.qualified_name),
                )
            )
        ]
        data_types_excluded = len(candidates) - len(kept)
        candidates = kept
    candidates.sort(key=lambda n: (-named.get(n.qualified_name, 0), n.qualified_name))
    untested_hotspots: list[dict] = []
    covered: set[str] = set()
    settled = 0
    for i, n in enumerate(candidates):
        if max_untested is not None and len(untested_hotspots) >= max_untested:
            break
        if i >= settled:
            # Look coverage up for a chunk at a time, never for more candidates than
            # the rows still wanted.
            size = _COVERAGE_CHUNK
            if max_untested is not None:
                size = min(size, max(1, max_untested - len(untested_hotspots)))
            chunk = candidates[i:i + size]
            covered |= _covered_names(store, [c.qualified_name for c in chunk])
            settled = i + len(chunk)
        if n.qualified_name in covered:
            continue
        untested_hotspots.append({
            "name": _sanitize_name(n.name),
            "qualified_name": n.qualified_name,
            "kind": n.kind,
            "file": n.file_path,
            "degree": named[n.qualified_name],
        })

    # 4. Single-file communities
    single_file = []
    for c in communities:
        cid = int(c["id"])
        files = comm_files.get(cid, set())
        size = comm_sizes.get(cid, 0)
        if cid not in comm_code:
            continue
        if len(files) == 1 and size >= 3:
            single_file.append({
                "community_id": cid,
                "name": str(c["name"]),
                "size": size,
                "file": next(iter(files)),
            })

    if stats is not None:
        stats["generated_isolated_excluded"] = generated_isolated
        stats["generated_hotspot_candidates_excluded"] = generated_candidates
        stats["data_types_excluded"] = data_types_excluded
    return {
        "isolated_nodes": isolated[:max_isolated],
        "thin_communities": thin,
        "untested_hotspots": untested_hotspots[:max_untested],
        "single_file_communities": single_file,
        "import_cycles": find_import_cycles(store, edges, repo_root),
    }


def find_surprising_connections(
    store: GraphStore, top_n: int = 15, include_tests: bool = True,
    *,
    nodes: list[GraphNode] | None = None,
    edges: list[GraphEdge] | None = None,
    include_generated: bool = True,
    stats: dict[str, int] | None = None,
) -> list[dict]:
    """Find edges with high surprise scores.

    Detects unexpected architectural coupling based on:
    - Cross-community: source and target in different communities
    - Cross-language: different file languages
    - Peripheral-to-hub: low-degree node to high-degree node
    - Cross-file-type: test calling production or vice versa
    - Non-standard edge kind for the node types

    Unless *include_tests* is true, an edge with a test node at either end is dropped
    before scoring and ranking, and likewise an edge with a generated-code node at either end
    unless *include_generated* is true (counted in ``stats["generated_excluded"]``).

    Equal scores are ordered by the combined degree of the two endpoints (the busier pair
    first), then by name. Each row carries ``combined_degree`` and ``group_count``: how many
    ranked edges leave the same source for the same target class (or file) with the same
    edge kind, so ``A.create`` calling three ``B.can*`` methods reads as one family of 3.
    No row is dropped for belonging to a family.
    """
    if nodes is None:
        nodes = store.get_all_nodes(exclude_files=True)
    repo = store.get_repo_root() if not (include_tests and include_generated) else None
    generated_excluded = 0
    community_map = store.get_all_community_ids()

    node_map = {n.qualified_name: n for n in nodes}
    root = None if include_tests else store.get_repo_root()
    # A bare-name match is no coupling, and one call made in five places is one
    # row, not five: rank each (source, target, kind) once.
    unique_edges: list[GraphEdge] = []
    row_keys: set[tuple[str, str, str]] = set()
    traced, _bare = _traced_edges(
        store.get_all_edges() if edges is None else edges, set(node_map),
    )
    for e in traced:
        key = (e.source_qualified, e.target_qualified, e.kind)
        if key not in row_keys:
            row_keys.add(key)
            unique_edges.append(e)
    edges = unique_edges

    # A class holding its method, or a JSON key holding its child, is how the
    # code is laid out, never a coupling. Leave those edges out of the candidates
    # (and so out of the totals). Degrees still count them: they are real links.
    parent_of: dict[str, str] = {}
    for e in edges:
        if e.kind == "CONTAINS":
            parent_of.setdefault(e.target_qualified, e.source_qualified)
    for qn, node in node_map.items():
        if node.parent_name and qn not in parent_of:
            owner = f"{node.file_path}::{node.parent_name}"
            if owner in node_map:
                parent_of[qn] = owner

    def _is_ancestor(ancestor: str, qn: str) -> bool:
        seen: set[str] = set()
        while qn in parent_of and qn not in seen:
            seen.add(qn)
            qn = parent_of[qn]
            if qn == ancestor:
                return True
        return False

    # Build degree map from every traced edge, as the hub ranking counts them.
    degree: dict[str, int] = Counter()
    for e in traced:
        degree[e.source_qualified] += 1
        degree[e.target_qualified] += 1

    edges = [
        e for e in edges
        if e.kind != "CONTAINS"
        and not _is_ancestor(e.source_qualified, e.target_qualified)
        and not _is_ancestor(e.target_qualified, e.source_qualified)
    ]

    # Median degree for peripheral detection
    degrees = [d for d in degree.values() if d > 0]
    if not degrees:
        return []
    median_deg = sorted(degrees)[len(degrees) // 2]
    high_deg_threshold = max(median_deg * 3, 10)

    scored_edges: list[tuple[int, dict[str, Any]]] = []
    for e in edges:
        src = node_map.get(e.source_qualified)
        tgt = node_map.get(e.target_qualified)
        if not src or not tgt:
            continue
        if src.kind == "File" or tgt.kind == "File":
            continue
        if not include_tests and (_is_test_node(src, root) or _is_test_node(tgt, root)):
            continue
        if not include_generated and (
            is_generated_file(src.file_path, repo) or is_generated_file(tgt.file_path, repo)
        ):
            generated_excluded += 1
            continue

        score = 0.0
        reasons = []

        # Cross-community (+0.3)
        src_cid = community_map.get(e.source_qualified)
        tgt_cid = community_map.get(e.target_qualified)
        if (src_cid is not None
                and tgt_cid is not None
                and src_cid != tgt_cid):
            score += 0.3
            reasons.append("cross-community")

        # Cross-language (+0.2)
        src_lang = (
            src.file_path.rsplit(".", 1)[-1]
            if "." in src.file_path else ""
        )
        tgt_lang = (
            tgt.file_path.rsplit(".", 1)[-1]
            if "." in tgt.file_path else ""
        )
        if src_lang and tgt_lang and src_lang != tgt_lang:
            score += 0.2
            reasons.append("cross-language")

        # Peripheral-to-hub (+0.2)
        src_deg = degree.get(e.source_qualified, 0)
        tgt_deg = degree.get(e.target_qualified, 0)
        if ((src_deg <= 2 and tgt_deg >= high_deg_threshold)
                or (tgt_deg <= 2
                    and src_deg >= high_deg_threshold)):
            score += 0.2
            reasons.append("peripheral-to-hub")

        # Cross-file-type: test <-> non-test (+0.15)
        if src.is_test != tgt.is_test and e.kind == "CALLS":
            score += 0.15
            reasons.append("cross-test-boundary")

        # Non-standard edge kind (+0.15)
        if e.kind == "CALLS" and src.kind == "Type":
            score += 0.15
            reasons.append("unusual-edge-kind")

        if score > 0:
            scored_edges.append((e.id, {
                "source": _sanitize_name(src.name),
                "source_qualified": e.source_qualified,
                "target": _sanitize_name(tgt.name),
                "target_qualified": e.target_qualified,
                "source_file": src.file_path,
                "target_file": tgt.file_path,
                "edge_kind": e.kind,
                "surprise_score": round(score, 2),
                "reasons": reasons,
                "source_community": src_cid,
                "target_community": tgt_cid,
                "combined_degree": src_deg + tgt_deg,
            }))

    # Equal scores are ordered by endpoints, edge kind and edge id (two edges can join
    # the same pair), so a ranking read in pages never repeats or skips an edge.
    scored_edges.sort(key=lambda item: (
        -float(item[1]["surprise_score"]), -int(item[1]["combined_degree"]),
        item[1]["source_qualified"],
        item[1]["target_qualified"], item[1]["edge_kind"], item[0],
    ))
    families: Counter[tuple[str, str, str]] = Counter()
    keyed: list[tuple[tuple[str, str, str], dict[str, Any]]] = []
    for _, row in scored_edges:
        tgt = node_map[row["target_qualified"]]
        family = (
            row["source_qualified"],
            tgt.parent_name or row["target_file"],
            row["edge_kind"],
        )
        families[family] += 1
        keyed.append((family, row))
    for family, row in keyed:
        row["group_count"] = families[family]
    if stats is not None:
        stats["generated_excluded"] = generated_excluded
    return [row for _, row in keyed[:top_n]]


def generate_suggested_questions(
    store: GraphStore, include_tests: bool = True,
    include_generated: bool = True,
    stats: dict[str, int] | None = None,
) -> list[dict]:
    """Auto-generate review questions from graph analysis.

    Categories:
    - bridge_node: Why does X connect communities A and B?
    - isolated_node: Is X dead code or dynamically invoked?
    - low_cohesion: Should community X be split?
    - hub_risk: Does hub node X have adequate test coverage?
    - surprising: Why does A call B across community boundary?

    Generated code is left out of every source unless *include_generated* is true; a
    *stats* dict receives ``generated_excluded``, the nodes and edges that dropped out.
    """
    questions = []
    sub: dict[str, int] = {}
    excluded = 0
    stage_ms: dict[str, int] = {}
    lap_start = time.perf_counter()

    def _lap(stage: str) -> None:
        nonlocal lap_start
        now = time.perf_counter()
        stage_ms[stage] = int((now - lap_start) * 1000)
        lap_start = now
        if stats is not None:
            stats[f"ms_{stage}"] = stage_ms[stage]

    # One load of the nodes and edges feeds every analysis below.
    all_nodes = store.get_all_nodes(exclude_files=True)
    all_edges = store.get_all_edges()
    _lap("load")

    # Bridge node questions
    bridges = find_bridge_nodes(
        store, top_n=3, include_tests=include_tests, include_config=False,
        include_generated=include_generated, stats=sub,
    )
    excluded += sub.get("generated_excluded", 0)
    _lap("bridge")
    for b in bridges:
        questions.append({
            "category": "bridge_node",
            "question": (
                f"'{b['name']}' is a critical connector "
                f"between multiple code regions. Is it "
                f"adequately tested and documented?"
            ),
            "target": b["qualified_name"],
            "priority": "high",
        })

    # Hub risk questions
    hubs = find_hub_nodes(
        store, top_n=3, include_tests=include_tests, include_config=False,
        nodes=all_nodes, edges=all_edges,
        include_generated=include_generated, stats=sub,
    )
    excluded += sub.get("generated_excluded", 0)
    tested = {
        e.source_qualified
        for e in all_edges if e.kind == "TESTED_BY"
    }
    _lap("hub")
    for h in hubs:
        if h["qualified_name"] not in tested:
            questions.append({
                "category": "hub_risk",
                "question": (
                    f"Hub node '{h['name']}' has "
                    f"{h['total_degree']} connections but no "
                    f"direct test coverage. Should it be "
                    f"tested?"
                ),
                "target": h["qualified_name"],
                "priority": "high",
            })

    # Surprising connection questions
    surprises = find_surprising_connections(
        store, top_n=3, include_tests=include_tests, nodes=all_nodes, edges=all_edges,
        include_generated=include_generated, stats=sub,
    )
    excluded += sub.get("generated_excluded", 0)
    _lap("surprise")
    for s in surprises:
        if "cross-community" in s["reasons"]:
            questions.append({
                "category": "surprising_connection",
                "question": (
                    f"'{s['source']}' (community "
                    f"{s['source_community']}) calls "
                    f"'{s['target']}' (community "
                    f"{s['target_community']}). Is this "
                    f"coupling intentional?"
                ),
                "target": s["source_qualified"],
                "priority": "medium",
            })

    # Knowledge gap questions
    gaps = find_knowledge_gaps(
        store, include_tests=include_tests, nodes=all_nodes, edges=all_edges,
        include_generated=include_generated, stats=sub,
    )
    excluded += sub.get("generated_isolated_excluded", 0) + sub.get(
        "generated_hotspot_candidates_excluded", 0,
    )
    _lap("gaps")
    logger.info(
        "suggested_questions stage_ms=%s nodes=%d edges=%d",
        stage_ms, len(all_nodes), len(all_edges),
    )
    if stats is not None:
        stats["generated_excluded"] = excluded

    for c in gaps["thin_communities"][:2]:
        questions.append({
            "category": "thin_community",
            "question": (
                f"Community '{c['name']}' has only "
                f"{c['size']} member(s). Should it be "
                f"merged with a neighbor?"
            ),
            "target": f"community:{c['community_id']}",
            "priority": "low",
        })

    for h in gaps["untested_hotspots"][:2]:
        questions.append({
            "category": "untested_hotspot",
            "question": (
                f"'{h['name']}' has {h['degree']} "
                f"connections but no test coverage. "
                f"Is this a risk?"
            ),
            "target": h["qualified_name"],
            "priority": "medium",
        })

    return questions
