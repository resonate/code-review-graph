"""Tools 2, 3, 5, 6, 9: query / search / stats helpers."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import subprocess
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, cast

from ..amqp_join import EXCHANGE_PREFIX, PUBLISH_KINDS, link_kind
from ..analysis import is_generated_file
from ..analysis_snapshot import cached_on_snapshot
from ..aws_sdk_links import merge_resolved_names
from ..config_keys import normalize_spring_config_key
from ..config_values import config_value_fields
from ..constants import (
    GIT_TIMEOUT,
    IMPORT_CONTEXT_KEY,
    IMPORT_CONTEXT_TYPE_ONLY,
    IMPORT_SCOPE_KEY,
    MAX_IMPACT_NODES,
    QUERY_PATTERNS,
    SPRING_FEIGN_EDGE_KIND,
)
from ..context_history import CallInfo
from ..context_savings import attach_context_savings, estimate_file_tokens
from ..embeddings import EmbeddingStore
from ..errors import ChangeDiscoveryError, GraphStoreError
from ..graph import (
    IMPACT_RESOLUTIONS,
    QUERY_RESOLUTIONS,
    RESOLUTION_ALL,
    RESOLUTION_DIRECT,
    RESOLUTION_UNRESOLVED,
    GraphEdge,
    GraphNode,
    GraphStore,
    _compatible_edge_languages,
    _sanitize_name,
    edge_to_dict,
    import_scope_ancestors,
    node_to_dict,
)
from ..graph_counts import graph_stamp
from ..hints import generate_hints, get_session
from ..impact_units import (
    MODULE_UNIT_NODES_KEY,
    MODULE_UNITS_KEY,
    WORKFLOW_USERS_KEY,
    extend_with_module_units,
    extend_with_workflow_users,
    module_link_files,
    module_unit_sentence,
    uses_path_of,
    workflow_users_in_registry,
)
from ..incremental import (
    discover_review_changes,
    followed_files,
    get_db_path,
    path_within_repo,
)
from ..page_summary import page_row_fields, page_row_sentence, paged_fields, paged_sentence
from ..paging import CursorError, Page, make_scope, paginate, shown_range
from ..parser import (
    _TEST_RUNNER_NAMES,
    EXTENSION_TO_LANGUAGE,
    is_dockerfile_name,
    is_test_file,
    normalize_file_path,
    repo_relative_path,
)
from ..search import hybrid_search
from ..uncertainty import (
    empty_impact_confidence,
    empty_query_confidence,
    empty_search_confidence,
    guessed_calls_confidence,
)
from ..vector_read import (
    ReadOnlyEmbeddingStore,
    reading_vectors_only,
    vector_table_ready,
    vectors_readable_as_stored,
)
from ._common import (
    _BUILTIN_CALL_NAMES,
    _bounded,
    _error_response,
    _get_store,
    _graph_has_file_under_root,
    _resolve_graph_file_paths,
    _resolve_root,
    _unmatched_file_warning,
    _validate_positive_int,
)
from .change_scope import discover_changes_with_scope, record_explicit_scope, scoped
from .path_resolve import resolve_graph_file_paths_with_unmatched
from .query_extras import (
    AUTO_RESOLVE_PATTERNS,
    ENDPOINT_DIRECTIONS,
    collapse_companion_twins,
    companion_twins,
    endpoint_label,
    is_exact_match,
    java_class_importers,
    match_route_endpoints,
    query_endpoints,
    resolution_sentence,
    resolve_best,
)

logger = logging.getLogger(__name__)

# Hard ceilings for the impact response, so its size is a constant rather
# than a function of the repository. ``edges`` and ``changed_nodes`` had no
# ceiling at all, and ``max_results`` is not exposed on the MCP tool, so a
# single changed file of cli/cli returned 1,361 connecting edges and one of
# kubernetes returned 500 impacted nodes -- 138k and 189k tokens against a
# documented 12k budget for this tool. The numbers are ``get_review_context``'s
# own, because it caps the same three lists of the same radius for the same
# reason. ``total_impacted``, ``nodes_omitted``, ``edges_omitted`` and
# ``changed_nodes_omitted`` still report the full counts.
_MAX_IMPACT_NODES_SHOWN = 100
_MAX_IMPACT_EDGES = 150
_MAX_IMPACT_FILES = 200

# Hard ceilings for the other query tools. A caller may lower a bound but not ask
# for a reply that dwarfs the client: at a huge ``limit`` these returned 1.8M
# tokens on this repository. They bound the work as well as the reply, so a small
# request stays cheap. A minimal row is about a third of a full one, so its
# ceiling has to be lower than three times the full one for minimal to cost less.
_MAX_SEARCH_RESULTS_STANDARD = 100
_MAX_SEARCH_RESULTS_MINIMAL = 5
_MAX_LARGE_FUNCTIONS_STANDARD = 100
_MAX_LARGE_FUNCTIONS_MINIMAL = 25
_MAX_TRAVERSAL_TOKEN_BUDGET = 10_000
# Search ranks this many times what it shows. ``total`` counts that window, so a
# full window means "at least this many", not the size of the whole graph.
_SEARCH_WINDOW_FACTOR = 3

# Source snippets attached to search hits when include_source is set. Without
# them a caller only gets names and line numbers, so it has to open the files
# itself and the graph query becomes additive rather than a substitute.
_MAX_SEARCH_SOURCE_LINES = 240
_MAX_SEARCH_SOURCE_LINES_PER_NODE = 60

# Expanding a hit to its callers and callees costs more lines, but it is what
# turns a search result into an answer: "how does X work" is nearly always
# answered by X plus the code on either side of it. Without this the caller
# reads those files itself and the graph has saved nothing.
_MAX_EXPANDED_SOURCE_LINES = 700
_MAX_EXPANDED_HITS = 3
_MAX_NEIGHBORS_PER_HIT = 4

# Lines alone do not bound a reply: one minified line can be megabytes.
_MAX_SEARCH_SOURCE_CHARS = 80_000
_MAX_SEARCH_SOURCE_CHARS_PER_NODE = 12_000

# _sanitize_name cuts names sent to clients to this length.
_SANITIZED_NAME_MAX = 256

# ---------------------------------------------------------------------------
# Tool 2: get_impact_radius
# ---------------------------------------------------------------------------

# The patterns live in constants, so the CLI can list them without this import.
_QUERY_PATTERNS = QUERY_PATTERNS

_JAVA_FQN_PART = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")
#: A test block's name, such as ``it:adds@L12``, which ends in its line number.
_TEST_BLOCK_NAME = re.compile(r"@L\d+$")
_MAX_DOTTED_TARGET_CANDIDATES = 100
#: Characters of ``results`` plus ``edges`` a default ``callees_of`` page may hold. A row with
#: its edge is about 600 characters, so the 100-row page cap alone allowed ~65 000; rows past
#: the budget are left for ``next_cursor``. An explicit ``max_results`` is never size-capped.
_MAX_CALLEES_PAGE_CHARS = 40_000
_MAX_BARE_TARGET_CANDIDATES = 20

#: Patterns whose rows describe one edge, so a call site can be attached and
#: the answer can be split by how certain that edge's target attribution is.
_CALL_SITE_PATTERNS = frozenset({"callers_of", "callees_of", "references_to"})

#: Rows ``detail_level="minimal"`` shows when the caller gives no ``max_results``.
_MINIMAL_DEFAULT_ROWS = 5

#: Bare call names that are the JDK, a stream pipeline or a language builtin
#: rather than project code. ``callees_of`` counts them apart when it hides
#: bare-name call sites, so the reader sees how much of the noise they were.
_WELL_KNOWN_CALL_NAMES = frozenset(_BUILTIN_CALL_NAMES | {
    # java.util.stream / Optional / collections / String
    "stream", "parallelStream", "toList", "collect", "mapToInt", "mapToLong",
    "mapToObj", "mapToDouble", "sorted", "distinct", "limit", "skip", "peek",
    "anyMatch", "allMatch", "noneMatch", "findAny", "joining", "toSet", "toMap",
    "groupingBy", "counting", "summingInt", "asList", "singletonList", "emptyList",
    "emptyMap", "ofNullable", "orElse", "orElseGet", "orElseThrow", "ifPresent",
    "isPresent", "isEmpty", "size", "length", "add", "addAll", "put", "putAll",
    "putIfAbsent", "containsKey", "contains", "remove", "removeIf", "iterator",
    "hasNext", "getKey", "getValue", "entrySet", "keySet", "equals", "hashCode",
    "getClass", "append", "format", "valueOf", "compareTo", "isBlank",
    "equalsIgnoreCase", "requireNonNull", "println", "print", "builder", "build",
    "getOrDefault", "computeIfAbsent", "merge", "copyOf", "unmodifiableList",
    # Python builtins and common container methods
    "len", "str", "int", "float", "bool", "list", "dict", "tuple", "range",
    "enumerate", "zip", "isinstance", "getattr", "setattr", "hasattr",
    "sum", "open", "super", "extend", "items", "lower", "upper", "strip",
    "lstrip", "rstrip", "isoformat", "dumps", "loads", "getLogger",
})


#: A ``path::name`` target whose left side reads as a file (a separator or an extension).
_FILE_HINT_PREFIX = re.compile(r"[\\/]|\.[A-Za-z0-9]{1,8}$")


def _direct_caller_counts(
    store: GraphStore, candidates: list[GraphNode],
) -> dict[str, int]:
    """Distinct callers bound to each candidate by a CALLS edge (bare-name matches excluded)."""
    counts: dict[str, int] = {}
    for candidate in candidates:
        counts[candidate.qualified_name] = len({
            edge.source_qualified
            for edge in store.iter_edges_by_target(candidate.qualified_name)
            if edge.kind == "CALLS"
        })
    return counts


_NOT_FOUND_HINT = (
    "Next step: find the exact symbol with semantic_search_nodes_tool (query = the name), "
    "then pass its qualified_name (file/path::name) as target."
)


def _ambiguity_reason(
    candidates: list[GraphNode], target: str, pattern: str, strict: bool,
    file_hint: str | None,
) -> str:
    """Why no candidate was chosen, so "ambiguous" is never a bare verdict."""
    name = _sanitize_name(target)
    exact = sum(1 for candidate in candidates if is_exact_match(candidate, target))
    if not exact:
        return (
            f"no node is named exactly '{name}'; the candidates only contain it, and a "
            "partial match is never picked for you"
        )
    reason = f"{exact} node(s) are named exactly '{name}'"
    if strict and pattern in AUTO_RESOLVE_PATTERNS:
        reason += "; strict=true returns the candidates instead of the best match"
    elif pattern not in AUTO_RESOLVE_PATTERNS:
        reason += f"; {pattern} does not pick a best match"
    if file_hint:
        reason += f"; file_hint '{_sanitize_name(file_hint)}' did not leave exactly one"
    return reason


#: Candidates one ambiguous ``callers_of`` summary names; the rest are counted.
AMBIGUOUS_SUMMARY_CANDIDATES = 10


def _ambiguous_callers_summary(
    target: str, candidate_count: int, counts: dict[str, int], ranked: list[dict[str, Any]],
    reason: str = "", relative_to: Path | None = None,
) -> str:
    """One sentence that cannot be read as "no callers" when the name is shared.

    Names up to ``AMBIGUOUS_SUMMARY_CANDIDATES`` candidates, the ones with the most direct
    callers first (ties keep the match-quality order), and says how many more there are.
    With *relative_to* (the compact reply) a name is written from the repository root, which
    a target also accepts (``path/file::name``); ``candidates`` holds the full names.
    """
    named = _summary_candidates(counts, ranked)
    prefix = f"{relative_to.as_posix().rstrip('/')}/" if relative_to is not None else ""

    def short(name: str) -> str:
        return name[len(prefix):] if prefix and name.startswith(prefix) else name

    shown = ", ".join(
        f"{_sanitize_name(short(str(row.get('qualified_name'))))}: "
        f"{counts.get(str(row.get('qualified_name')), 0)}"
        for row in named
    )
    more = max(candidate_count, len(ranked)) - len(named)
    return (
        f"AMBIGUOUS, not 'no callers': '{_sanitize_name(target)}' matches {candidate_count} "
        f"node(s){f' ({reason})' if reason else ''} and no rows are returned until one is "
        f"chosen. Direct callers per candidate ({len(named)} of "
        f"{max(candidate_count, len(ranked))} shown): "
        f"{shown}{f', and {more} more' if more > 0 else ''}. Re-run with a qualified_name "
        "from candidates (or file_hint)."
    )


def _summary_candidates(
    counts: dict[str, int], ranked: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """The candidates an ambiguous ``callers_of`` summary names, most direct callers first."""
    return sorted(
        ranked, key=lambda row: -counts.get(str(row.get("qualified_name")), 0),
    )[:AMBIGUOUS_SUMMARY_CANDIDATES]


def _ambiguous_candidate_counts(
    candidate_count: int, counts: dict[str, int], ranked: list[dict[str, Any]],
) -> dict[str, int]:
    """``candidates_total`` and ``candidates_shown`` (named in the summary) of that reply."""
    return {
        "candidates_total": max(candidate_count, len(ranked)),
        "candidates_shown": len(_summary_candidates(counts, ranked)),
    }


def _is_well_known_call(name: str) -> bool:
    """Whether a bare call target is a JDK, stream or builtin name."""
    return "::" not in name and name.rsplit(".", 1)[-1] in _WELL_KNOWN_CALL_NAMES

#: Patterns that can ask who points at something outside the repository.
_EXTERNAL_TARGET_PATTERNS = frozenset(
    {"callers_of", "references_to", "importers_of", "listeners_of", "publishers_of"}
)


def _is_external_target(pattern: str, target: str) -> bool:
    """Whether *target* names a unit outside the graph, such as ``external:aws-lambda:x``.

    Parsers record a call to code that is not in the repository as an edge to
    ``external:<kind>:<name>``. No node has that name, so it is read from the
    edges that end there instead of being searched for as a symbol.
    """
    return pattern in _EXTERNAL_TARGET_PATTERNS and target.startswith(("external:", "kafka:"))


#: Where a Spring application event's edges end: ``event::<package>.<Class>``.
_EVENT_PREFIX = "event::"
_JAVA_TYPE_KINDS = frozenset({"Class", "Interface", "Enum", "Record", "Type"})


def _spring_event_end(node: Any) -> str | None:
    """The ``event::`` end that a Java type's publish and listen edges point at.

    ``publishEvent(new X())`` and ``@EventListener`` write ``event::<package>.X``, never
    the class node's own qualified name, so a query on the class has to look there too.
    The package is what the parser recorded for the class (``java_package``); a nested
    class adds its owner, the way ``new Outer.Inner()`` is written.
    """
    if node is None or getattr(node, "language", None) != "java":
        return None
    if getattr(node, "kind", None) not in _JAVA_TYPE_KINDS:
        return None
    package = (getattr(node, "extra", None) or {}).get("java_package")
    if not isinstance(package, str) or not package:
        return None
    owner = getattr(node, "parent_name", None)
    simple = f"{owner}.{node.name}" if owner else node.name
    return f"{_EVENT_PREFIX}{package}.{simple}"


def _read_asl_conditions(
    store: Any, root: Path, file_path: str,
) -> dict[tuple[int, int], str | None] | None:
    """The Choice-rule tests of one indexed ASL file, or ``None`` when they cannot be trusted.

    The file must lie inside the repository and hash to what the graph indexed; otherwise a
    rule's line and index could name a different rule than the edge was built from.
    """
    import hashlib

    from ..asl_parse import _MAX_ASL_BYTES, read_choice_conditions
    from ..parser import CodeParser

    try:
        path = Path(file_path).resolve()
        path.relative_to(root.resolve())
        if path.stat().st_size > _MAX_ASL_BYTES:
            return None
        data = path.read_bytes()
        row = store._conn.execute(
            "SELECT file_hash FROM nodes WHERE kind = 'File' AND file_path = ?", (file_path,),
        ).fetchone()
        if not row or not row[0] or hashlib.sha256(data).hexdigest() != row[0]:
            return None
        return read_choice_conditions(data, CodeParser()._get_parser("json"))
    except (OSError, ValueError):
        return None


def _choice_condition(
    store: Any, root: Path, cache: dict[str, dict[tuple[int, int], str | None] | None],
    edge: Any,
) -> tuple[str | None, str | None]:
    """``(test, reason)`` for a ``choice`` edge: one of the two is ``None``.

    *cache* holds each file's table, so a file is read once however many edges ask.
    """
    index = edge.extra.get("index")
    if edge.extra.get("via") != "choice" or not isinstance(index, int):
        return None, None
    if edge.file_path not in cache:
        cache[edge.file_path] = _read_asl_conditions(store, root, edge.file_path)
    table = cache[edge.file_path]
    if table is None:
        return None, "the file changed since it was indexed, or cannot be read"
    text = table.get((edge.line, index))
    return (text, None) if text else (None, "the rule's test is not readable")


def _amqp_edge_fields(edge: Any) -> dict[str, Any]:
    """The AMQP keys of a publisher or listener edge, sanitised for output.

    ``routing_key`` (publisher), ``binding_key`` (listener, may hold ``*`` and ``#``) and
    ``queue`` are strings read from a repository, so each goes through ``_sanitize_name``.
    """
    return {
        key: _sanitize_name(value)
        for key in ("routing_key", "binding_key", "queue")
        if isinstance(value := edge.extra.get(key), str) and value
    }


class _RowWindow:
    """A stand-in for a whole list of *total* rows of which only some are in memory.

    ``paginate`` measures a list and slices it. These tools stop collecting rows once
    the page is full, so the list only ever holds the rows from *start* on; this gives
    ``paginate`` the same two operations without building the rows before the page.
    """

    def __init__(self, rows: list[Any], total: int, start: int = 0) -> None:
        self._rows, self._total, self._start = rows, total, start

    def __len__(self) -> int:
        return self._total

    def __getitem__(self, window: slice) -> list[Any]:
        low = max((window.start or 0) - self._start, 0)
        high = None if window.stop is None else max(window.stop - self._start, 0)
        return self._rows[low:high]


def _window_page(
    rows: list[Any], total: int, start: int, limit: int, hard_cap: int,
    cursor: str | None, scope: str, stamp: str,
) -> Page:
    """The page of a list of *total* rows when only ``rows`` (from *start*) were read."""
    return paginate(
        cast("list[Any]", _RowWindow(rows, total, start)), limit, hard_cap, cursor,
        scope=scope, stamp=stamp,
    )


def _cursor_offset(cursor: str | None, scope: str, stamp: str) -> int:
    """Where *cursor* points, refused if it is not for this query and graph.

    Needed before the rows are read, so the read can stop at the end of the page.
    """
    if not cursor:
        return 0
    return _window_page([], 2**62, 0, 1, 1, cursor, scope, stamp).offset


def _member_name(qualified: str) -> str:
    """The last name of a qualified name: ``run`` of ``a/b.py::Job.run``."""
    return qualified.rsplit("::", 1)[-1].rsplit(".", 1)[-1]


#: Members of a class or file whose callers ``tests_for`` reads, at most.
_MAX_TEST_CALLER_TARGETS = 200


def _test_file_callers(
    store: GraphStore, root: Path, node: GraphNode | None, qn: str, seen: set[str],
) -> list[tuple[GraphNode, list[GraphEdge]]]:
    """Test files that call *qn* outside any function, not in *seen*, with their call sites.

    Only ``CALLS`` edges bound to the node count (a bare name proves nothing). A class or
    file target also answers for the functions it holds. A caller that is itself one of the
    targets is left out. Rows are ordered by file and first call line.
    """
    targets = [qn]
    if node is not None and node.kind in ("Class", "File"):
        pending = [qn]
        known = {qn}
        while pending and len(targets) < _MAX_TEST_CALLER_TARGETS:
            for edge in store.iter_edges_by_source(pending.pop()):
                if edge.kind != "CONTAINS" or edge.target_qualified in known:
                    continue
                known.add(edge.target_qualified)
                targets.append(edge.target_qualified)
                pending.append(edge.target_qualified)
    target_set = set(targets)
    by_caller: dict[str, list[GraphEdge]] = {}
    for target_qn in targets[:_MAX_TEST_CALLER_TARGETS]:
        # ``test("name") { ... }`` in a suite is the test framework's call. Where the graph
        # bound it to a production function that happens to be called ``test`` (through a
        # wildcard import), the row would be wrong, so such a name gets no rows here.
        if _member_name(target_qn) in _TEST_RUNNER_NAMES:
            continue
        for edge in store.iter_edges_by_target(target_qn):
            if (
                edge.kind != "CALLS"
                or edge.target_resolution == RESOLUTION_UNRESOLVED
                or edge.source_qualified in seen
                or edge.source_qualified in target_set
                or not is_test_file(edge.file_path, root)
            ):
                continue
            by_caller.setdefault(edge.source_qualified, []).append(edge)
    rows: list[tuple[GraphNode, list[GraphEdge]]] = []
    for source, sites in by_caller.items():
        caller = store.get_node(source)
        # Only the file itself: a call written at file level, or in a suite body the
        # parser gives no node of its own. A helper function of a test file is not a
        # test; the tests that call it are found through it already.
        if caller is None or caller.kind != "File" or not is_test_file(caller.file_path, root):
            continue
        sites.sort(key=lambda e: (e.file_path, e.line))
        rows.append((caller, sites))
    rows.sort(key=lambda row: (row[1][0].file_path, row[1][0].line, row[0].qualified_name))
    return rows


def _attach_call_site(
    result: dict[str, Any], edge: GraphEdge,
) -> dict[str, Any]:
    """Record where the call is written, not just who writes it.

    Every edge carries a file and a line. Without them on the row a reading
    agent has a caller's name and must open the file to find the call, which
    is the file read the graph exists to avoid.

    ``file`` is present only when the call is written somewhere other than the
    row's own ``file_path``: a repeated path is the single most expensive
    string in a row, and the reader already has it on the same object, so
    omitting the duplicate is lossless. Where the two differ -- a header, a
    generated file, a mixin applied elsewhere -- the path is spelled out, so a
    call is never silently mislocated. Read it as
    ``call_site.get("file", row["file_path"])``.
    """
    call_site: dict[str, Any] = {"line": edge.line}
    if edge.file_path != result.get("file_path"):
        call_site["file"] = edge.file_path
    result["call_site"] = call_site
    return result


def _interleave_call_sites(
    sites: list[tuple[str, dict[str, Any], GraphEdge]],
) -> list[tuple[dict[str, Any], GraphEdge]]:
    """Order call sites so every distinct node is seen before any repeat.

    One row per call site is what makes repeated calls visible, but it would
    let a caller that calls the target forty times consume the whole
    ``max_results`` window and hide every other caller. Emitting the first
    call site of each node, then the second of each, keeps the truncated
    prefix as wide as the un-truncated answer while still reporting repeats.
    Within a round, calls bound to a real node come before guesses, or a few
    bare ``len`` calls would fill the window and hide the real callee. The rest
    of the order is first-seen, so the result stays deterministic.
    """
    seen_order: dict[str, int] = {}
    occurrence: dict[str, int] = {}
    keyed: list[tuple[int, bool, int, int, dict[str, Any], GraphEdge]] = []
    for index, (key, result, edge) in enumerate(sites):
        seen_order.setdefault(key, len(seen_order))
        round_index = occurrence.get(key, 0)
        occurrence[key] = round_index + 1
        is_guess = result.get("target_resolution") == RESOLUTION_UNRESOLVED
        keyed.append((round_index, is_guess, seen_order[key], index, result, edge))
    keyed.sort(key=lambda item: item[:4])
    return [(result, edge) for _, _, _, _, result, edge in keyed]


def _test_is_named_after(test: GraphNode, name: str) -> bool:
    """Whether a naming-convention hit really is named after *name*.

    A test block's name holds free text, so ``it "tests json output"`` also hits
    a search for ``test_json``. Only its file can speak for a block.
    """
    if not _TEST_BLOCK_NAME.search(test.name):
        return True
    word = re.escape(name.lower())
    return bool(
        re.search(rf"(?:^|[^a-z0-9]){word}(?:[^a-z0-9]|$)", Path(test.file_path).name.lower())
    )


def _looks_like_java_method_fqn(target: str) -> bool:
    """Return whether *target* has a package/Class/method-like shape."""
    if "::" in target:
        return False
    parts = target.split(".")
    if len(parts) < 2 or not all(_JAVA_FQN_PART.fullmatch(part) for part in parts):
        return False
    # Two segments are accepted only for the conventional Class.method form;
    # this keeps ordinary dotted filenames/modules on the legacy path.
    return len(parts) >= 3 or parts[-2][:1].isupper()


def _java_fqn_candidates(store: GraphStore, target: str) -> list[GraphNode] | None:
    """Resolve Java FQNs using language plus class/file evidence.

    ``None`` means that the target is not Java-FQN-shaped. An empty list means
    it is shaped like one but no safe match exists, so callers must not fall
    back to an unrelated globally unique method name.
    """
    if not _looks_like_java_method_fqn(target):
        return None

    parts = target.split(".")
    class_name, method_name = parts[-2:]
    matches: list[GraphNode] = []
    for candidate in store.search_nodes(
        method_name, limit=_MAX_DOTTED_TARGET_CANDIDATES,
    ):
        if candidate.language.lower() != "java" or candidate.name != method_name:
            continue
        parent_name = candidate.parent_name or ""
        parent_match = parent_name.rsplit(".", 1)[-1] == class_name
        file_match = Path(candidate.file_path).stem == class_name
        qualified_tail = candidate.qualified_name.rsplit("::", 1)[-1]
        qualified_match = qualified_tail.endswith(f"{class_name}.{method_name}")
        if parent_match or file_match or qualified_match:
            matches.append(candidate)
    return matches


def _namespaced_member_candidates(store: GraphStore, target: str) -> list[GraphNode]:
    """Resolve ``Class.method`` to a Ruby or C# method whose type sits in a namespace.

    Ruby and C# symbols carry the whole namespace (``Billing.Base.audit``,
    ``Lib.Service.Run``), so the exact qualified-tail lookup misses the short
    form people actually type.
    """
    method_name = target.rsplit(".", 1)[-1]
    return [
        candidate
        for candidate in store.search_nodes(
            method_name, limit=_MAX_DOTTED_TARGET_CANDIDATES,
        )
        if candidate.language.lower() in ("ruby", "csharp")
        and candidate.name == method_name
        and candidate.qualified_name.endswith(f".{target}")
    ]


def _exact_name_candidates(
    store: GraphStore, root: Path, target: str,
) -> tuple[list[GraphNode], int]:
    """Return the nodes a bare *target* names exactly, and the tests set aside.

    The full-text index tokenises, so ``hybrid_search`` also hits every
    ``test_hybrid_search_*``. A name written in full means that name. A test or
    test helper with the same name gives way to the real symbol; when only test
    symbols have the name, they are the answer.
    """
    exact = store.get_nodes_by_name(target)
    real = [
        candidate
        for candidate in exact
        if not candidate.is_test and not is_test_file(candidate.file_path, root)
    ]
    if real:
        return real, len(exact) - len(real)
    return exact, 0


def _names_target(node: GraphNode, target: str) -> bool:
    """Whether a full-text hit for *target* is the thing *target* names.

    True for the node's own name or qualified name, and for a path written by its tail
    (``ship/main.tf`` names ``.../modules/ship/main.tf``). False for everything else the
    full-text index returns: it stems words and also covers signatures and docstrings,
    so a name the graph does not hold (``Serializable``) comes back as the one function
    whose docstring mentions it, and ``Left`` as ``nullSafeLeftLookup``. That node is
    another symbol; answering from it turns "not indexed" into "indexed, no inheritors".
    """
    if node.name == target or node.qualified_name == target:
        return True
    tail = normalize_file_path(target).lstrip("/")
    for path in (node.qualified_name, node.file_path if node.kind == "File" else ""):
        if tail and path.endswith(f"/{tail}"):
            return True
    return False


def _sole_fuzzy_match(
    store: GraphStore, target: str, limit: int,
) -> tuple[list[GraphNode], list[GraphNode]]:
    """Full-text candidates for a name no node has, and the near miss to offer instead.

    Several partial matches are a list to choose from, as before. A single one used to
    be taken as the target; it is now only answered from when it is what the target
    names (:func:`_names_target`), and otherwise returned second, as a hint.
    """
    found = store.search_nodes(target, limit=limit)
    if len(found) == 1 and not _names_target(found[0], target):
        return [], found
    return found, []


def _selectable_qualified_name(node: GraphNode, root: Path) -> str:
    """Return a qualified name that still selects *node* when sent back.

    A long checkout path can push a name past the cut ``_sanitize_name`` makes,
    and a cut name selects nothing. ``query_graph`` also reads a name relative
    to the repo root, which is much shorter.
    """
    qualified = node.qualified_name
    prefix = f"{normalize_file_path(root)}/"
    if len(qualified) > _SANITIZED_NAME_MAX and qualified.startswith(prefix):
        qualified = qualified[len(prefix):]
    return _sanitize_name(qualified)


def _rank_disambiguation_candidates(
    candidates: list[GraphNode], target: str, root: Path,
) -> list[dict[str, Any]]:
    """Return deterministic, sanitized candidates ordered by match quality."""
    target_lower = target.lower()

    def score(node: GraphNode) -> tuple[int, str]:
        if node.qualified_name == target:
            rank = 0
        elif node.name == target:
            rank = 1
        elif target_lower in node.qualified_name.lower():
            rank = 2
        else:
            rank = 3
        return rank, node.qualified_name

    return [
        {
            **node_to_dict(node),
            "qualified_name": _selectable_qualified_name(node, root),
        }
        for node in sorted(candidates, key=score)
    ]


#: Added files whose calls are resolved against the base graph in one request; the rest
#: stay under ``files_not_indexed`` and ``added_files_skipped`` counts them. The scope also
#: parses no more than this many added files (and no modified file).
MAX_ADDED_FILES_RESOLVED = 50
#: Existing callees listed per added file (``callees_total`` is the full count).
MAX_ADDED_CALLEES_SHOWN = 25
#: Call sites named per callee.
_MAX_ADDED_CALL_SITES = 5
#: Rows and callees per row listed for each detail level (``callees_total`` is the full count).
_ADDED_ROWS_SHOWN = {"minimal": (5, 3), "compact": (10, 3), "standard": (50, 10)}


def _name_tail(name: str) -> str:
    return re.split(r"::|\.", name)[-1]


def _imports_file(imports: list[str], file_path: str) -> bool:
    """Whether one of the added file's import targets names the file at *file_path*."""
    stem = os.path.splitext(file_path)[0]
    for target in imports:
        if target == file_path:
            return True
        if "/" in target or os.sep in target:
            continue
        dotted = target.rstrip("*").rstrip(".").replace(".", "/")
        if dotted and (stem.endswith("/" + dotted) or os.path.dirname(file_path).endswith(
            "/" + dotted,
        ) and target.endswith("*")):
            return True
    return False


def _resolve_added_files(
    store: Any, added_files: list[Any], root: Path | None = None, unread: int = 0,
) -> dict[str, Any]:
    """What the files a pull request adds call that already exists in the base graph.

    A symbol an added file defines has no caller in the base graph, so nothing is said about
    who reaches it. The useful question is the other way round: which existing functions the
    new code calls. A callee is listed only when something justifies it:

    * the parser bound the call to a symbol through an import or a typed receiver (the
      target arrives qualified);
    * a call with no receiver (``foo(x)``, ``this.foo``, ``self.foo``) to the one function of
      that name in the file's own directory, in a file it imports, or in a class it extends;
      a method of another class is not callable that way and is not a candidate;
    * ``Type.foo(x)`` where ``Type`` declares the one ``foo`` and is in the same directory or
      imported.

    A call on a variable or an expression (``node.accept(v)``) has an unknown receiver type
    and is never matched by name. A test-file function is never a callee of production code,
    and a name too common to mean anything (``new_code`` rule) is never matched. Everything
    else is counted: ``ambiguous_calls`` when several functions share the name,
    ``unresolved_calls`` otherwise. At most ``MAX_ADDED_FILES_RESOLVED`` files are read.
    """
    from ..new_code import _GENERIC, _MIN_NAME
    by_name: dict[str, list[Any]] = {}

    def candidates(name: str, include_tests: bool) -> list[Any]:
        key = f"{name}\0{include_tests}"
        if key not in by_name:
            by_name[key] = [
                n for n in store.get_nodes_by_name(name)
                if n.kind == "Function" and (
                    include_tests or not (
                        n.is_test or is_test_file(n.file_path, root)
                    )
                )
            ]
        return by_name[key]

    rows: list[dict[str, Any]] = []
    for entry in added_files[:MAX_ADDED_FILES_RESOLVED]:
        path, calls = entry[0], entry[1]
        imports = list(entry[2]) if len(entry) > 2 else []
        is_test = bool(entry[3]) if len(entry) > 3 else False
        bases = set(entry[4]) if len(entry) > 4 else set()
        own_dir = os.path.dirname(str(root / path)) if root is not None else os.path.dirname(path)
        callees: dict[str, dict[str, Any]] = {}
        unresolved = ambiguous = 0

        own_ext = os.path.splitext(path)[1]

        def near(node: Any) -> bool:
            # Beside the added file counts only in the same kind of file: a Python call is
            # not bound to a function that lives in a neighbouring template or script.
            beside = os.path.dirname(node.file_path) == own_dir and (
                os.path.splitext(node.file_path)[1] == own_ext
            )
            return beside or _imports_file(imports, node.file_path)

        for call in calls:
            caller, target, line = call[0], call[1], call[2]
            form = call[3] if len(call) > 3 else ""
            receiver = call[4] if len(call) > 4 else ""
            match = ""
            node = None
            pool: list[Any] = []
            if "::" in target:
                found = store.get_node(target)
                if found is not None and found.kind == "Function" and (
                    is_test or not (found.is_test or is_test_file(found.file_path, root))
                ):
                    node, match = found, "qualified_name"
            else:
                name = _name_tail(target)
                if len(name) >= _MIN_NAME and name.lower() not in _GENERIC and form in (
                    "bare", "self", "receiver", "",
                ):
                    pool = candidates(name, is_test)
                if form in ("bare", "self") and pool:
                    # Bare calls reach a module-level function, or a method of a base class.
                    fits = [n for n in pool if n.parent_name is None or n.parent_name in bases]
                    inherited = [n for n in fits if n.parent_name in bases]
                    nearby = [n for n in fits if near(n)]
                    if len(inherited) == 1 and len({n.qualified_name for n in fits}) == 1:
                        node, match = inherited[0], "inherited"
                    elif len(nearby) == 1:
                        node = nearby[0]
                        match = "same_package" if os.path.dirname(
                            node.file_path) == own_dir and os.path.splitext(
                                node.file_path)[1] == own_ext else "imported"
                elif form == "receiver" and receiver[:1].isupper() and pool:
                    typed = [n for n in pool if n.parent_name == receiver and near(n)]
                    if len(typed) == 1:
                        node, match = typed[0], "static_receiver"
            if node is None:
                if len({n.qualified_name for n in pool}) > 1:
                    ambiguous += 1
                else:
                    unresolved += 1
                continue
            row = callees.get(node.qualified_name)
            if row is None:
                row = callees[node.qualified_name] = {
                    **node_to_dict(node),
                    "source": "added_file",
                    "match": match,
                    "call_count": 0,
                    "called_from": [],
                }
            row["call_count"] += 1
            if len(row["called_from"]) < _MAX_ADDED_CALL_SITES:
                row["called_from"].append({"caller": caller, "line": line})
        ordered = sorted(
            callees.values(), key=lambda r: (-r["call_count"], r["qualified_name"]),
        )
        rows.append({
            "path": path,
            "source": "added_file",
            "callees": ordered[:MAX_ADDED_CALLEES_SHOWN],
            "callees_total": len(ordered),
            "unresolved_calls": unresolved,
            "ambiguous_calls": ambiguous,
        })
    total = len(added_files) + unread
    return {
        "rows": rows,
        "paths": {r["path"] for r in rows},
        "total": total,
        "skipped": max(0, total - MAX_ADDED_FILES_RESOLVED),
    }


def _flag_pr_files(
    response: dict[str, Any], unmatched_files: list[str], pull_request: bool,
    added: dict[str, Any] | None, detail_level: str = "standard",
) -> None:
    """Report the added files of a pull request, then flag what is still not indexed.

    Without added files this is exactly :func:`_flag_pr_files_not_indexed`. With them, the
    ``added_files`` rows say what the new code calls, and only files that are neither in
    the graph nor read stay under ``files_not_indexed``. The list is bounded by detail level
    (``_ADDED_ROWS_SHOWN``); a file with no callees and no unresolved or ambiguous call (a
    ``.yml`` or ``.gradle`` file) is counted in ``added_files_without_symbols`` instead.
    ``files_not_indexed_read`` counts the unmatched added files that were read (at most
    ``MAX_ADDED_FILES_RESOLVED``), so ``unmatched_files_total`` is ``files_not_indexed`` plus
    ``files_not_indexed_read``; it is absent when no added file was read.
    """
    if pull_request and added and added["rows"]:
        max_rows, max_callees = _ADDED_ROWS_SHOWN.get(detail_level, _ADDED_ROWS_SHOWN["standard"])
        with_calls = [
            r for r in added["rows"]
            if r["callees_total"] or r["unresolved_calls"] or r["ambiguous_calls"]
        ]
        with_calls.sort(key=lambda r: -r["callees_total"])
        shown = [
            {**r, "callees": r["callees"][:max_callees]} for r in with_calls[:max_rows]
        ]
        response["added_files"] = shown
        response["added_files_total"] = added["total"]
        response["added_files_with_callees"] = sum(1 for r in added["rows"] if r["callees_total"])
        without = len(added["rows"]) - len(with_calls)
        if without:
            response["added_files_without_symbols"] = without
        if added["skipped"]:
            response["added_files_skipped"] = added["skipped"]
        read = sum(1 for f in unmatched_files if f in added["paths"])
        if read:
            # ``unmatched_files_total`` = ``files_not_indexed`` + ``files_not_indexed_read``.
            response["files_not_indexed_read"] = read
        unmatched_files = [f for f in unmatched_files if f not in added["paths"]]
    _flag_pr_files_not_indexed(response, unmatched_files, pull_request)


def _flag_pr_files_not_indexed(
    response: dict[str, Any], unmatched_files: list[str], pull_request: bool,
) -> None:
    """Say, machine-readably, that a pull-request radius skipped files the graph lacks.

    The graph holds the base tree, so a file the pull request adds has no nodes and the
    radius silently covers less than the diff. ``pr_blast_radius_tool`` parses every changed
    file in memory, so added files count there; this radius reads only the first
    ``MAX_ADDED_FILES_RESOLVED`` added files (``added_files_total``, ``added_files_skipped``),
    so added files beyond that are not counted. No change when every file is indexed.
    """
    if not pull_request or not unmatched_files:
        return
    count = len(unmatched_files)
    sample = unmatched_files[:5]
    shown = ", ".join(sample) + (f" (+{count - len(sample)} more)" if count > len(sample) else "")
    response["files_not_indexed"] = count
    response.setdefault("warnings", []).append(
        f"{count} changed file(s) of this pull request are not in the graph and are not "
        f"part of this radius (first {len(sample)}: {shown})"
    )
    response["hint"] = (
        "Use pr_blast_radius_tool for this pull request: it parses every changed file in "
        f"memory. This radius read only the first {MAX_ADDED_FILES_RESOLVED} added files (see "
        "added_files_total and added_files_skipped), so added files beyond that are not "
        "counted."
    )


def _compact_impact_response(
    result: dict[str, Any], root: Path, changed_files: list[str],
    unmatched_files: list[str], max_files: int, resolution: str,
    unresolved_call_sites: int,
    cursor: str | None = None, scope: str = "", stamp: str = "",
) -> dict[str, Any]:
    """Project the radius onto files without serializing its graph records."""
    def requested_path(path: str) -> str:
        # The caller named this file, so show it as named, made relative to
        # the repository when it was given as an absolute path inside it.
        relative = repo_relative_path(path, root)
        return path if relative is None else relative

    def graph_path(path: str) -> str:
        relative = repo_relative_path(path, root)
        if relative is None:
            # A graph may include an external file: retain its identity.
            return path
        stored_relative = repo_relative_path(path) is not None
        if stored_relative and not (root / relative).exists():
            # A cwd-relative graph path (``fixtures/repo/src/app.py`` for root
            # ``.../fixtures/repo``) starts with the root's trailing parts.
            # Only a path the graph stored relative gets this: an absolute
            # one under the root is exact already, and a file deleted since
            # the build must not lose a directory that shares the root's name
            # (``django/x.py`` in a checkout called ``django``).
            parts = relative.split("/")
            for k in range(min(len(root.parts), len(parts) - 1), 0, -1):
                if tuple(parts[:k]) == root.parts[-k:]:
                    return "/".join(parts[k:])
        return relative

    # The graph already ranks nodes best-first. Keep each file's first
    # appearance, rather than using impacted_files' unordered set order.
    file_set = set(result["impacted_files"])
    ranked_files = list(dict.fromkeys(
        node.file_path for node in result["impacted_nodes"]
        if node.file_path in file_set
    ))
    ranked_set = set(ranked_files)
    ranked_files.extend(sorted(file_set - ranked_set))
    page = paginate(
        ranked_files, max_files, _MAX_IMPACT_FILES, cursor, scope=scope, stamp=stamp,
    )
    shown, total, cut = page.items, page.total, page.truncated
    # The changed-file list is the caller's own, and a whole-repo diff makes
    # it as long as the repository: it gets the same display limit.
    changed_shown, changed_total, changed_cut = _bounded(
        changed_files, max_files, _MAX_IMPACT_FILES,
    )
    unmatched_shown, unmatched_total, unmatched_cut = _bounded(
        unmatched_files, max_files, _MAX_IMPACT_FILES,
    )
    return {
        "status": "ok",
        "summary": (
            f"Showing {page.offset + 1}-{page.offset + len(shown)} of {total}"
            " impacted files (best-first)."
            if page.offset and shown
            else f"Showing {len(shown)} of {total} impacted files (best-first)."
        ),
        "changed_files": [requested_path(path) for path in changed_shown],
        "changed_file_count": changed_total,
        "changed_files_omitted": changed_total - len(changed_shown),
        # Changed files the graph has no nodes for, so a short radius is not
        # read as a small one.
        "unmatched_files": [requested_path(path) for path in unmatched_shown],
        "unmatched_files_total": unmatched_total,
        "unmatched_files_truncated": unmatched_cut,
        "impacted_files": [graph_path(path) for path in shown],
        "impacted_file_count": total,
        "impacted_files_omitted": total - len(shown),
        "total_impacted": result["total_impacted"],
        "truncated": result["truncated"] or cut or changed_cut or unmatched_cut,
        "resolution": resolution,
        "unresolved_call_sites": unresolved_call_sites,
        **page.fields(),
    }


# How sure a hop is, strongest first, by how it was bound. This ranks first:
# graphs built before #984 was fixed store 1.0 even on an edge that names no node,
# so the stored score only breaks ties within a level.
_HOP_CERTAINTY = ("direct", "unique_name", "shared_name")
_HOP_DIRECT, _HOP_UNIQUE_NAME, _HOP_SHARED_NAME = range(len(_HOP_CERTAINTY))

# TESTED_BY stays out: "A is tested by a test that calls B" is no route from A to B.
_ROUTE_EDGE_KINDS = frozenset({
    "CALLS", "REFERENCES", "INHERITS", "IMPLEMENTS", "IMPORTS_FROM", "CONTAINS",
    "TRANSITIONS_TO",
})
_NAME_MATCH_EDGE_KINDS = frozenset({"CALLS", "REFERENCES", "INHERITS", "IMPLEMENTS"})
# A bare name more symbols than this share says nothing about any one of them.
_MAX_NAME_MATCH_CANDIDATES = 10
_MAX_ROUTE_VISITS = 200_000
_MAX_ROUTE_HOPS = 30


_Hop = tuple[str, int, GraphEdge]
_Route = list[tuple[str, str, int, GraphEdge]]
# Resolver candidate lists and the totals they record, under these keys.
_CANDIDATE_KEYS = (
    ("ambiguous_targets", "ambiguous_target_count"),
    ("unresolved_targets", "unresolved_target_count"),
)


class _RouteGraph:
    """The graph as hops, read only as far as the search walks.

    Nodes and outgoing edges come from indexed lookups when first reached.
    ``nodes.name`` has no index, so the bare-name table is read once, and only
    when a route has to guess at a name.
    """

    def __init__(self, store: GraphStore, root: Path) -> None:
        self._store = store
        self._root = root
        self._nodes: dict[str, GraphNode | None] = {}
        self._by_name: dict[str, list[GraphNode]] | None = None
        self._direct: dict[str, list[_Hop]] = {}
        self._all: dict[str, list[_Hop]] = {}
        self._edges: dict[str, list[GraphEdge]] = {}

    def node(self, qualified_name: str) -> GraphNode | None:
        if qualified_name not in self._nodes:
            self._nodes[qualified_name] = self._store.get_node(qualified_name)
        return self._nodes[qualified_name]

    def _is_test(self, node: GraphNode) -> bool:
        return node.is_test or is_test_file(node.file_path, self._root)

    def _edges_from(self, qualified_name: str) -> list[GraphEdge]:
        if qualified_name not in self._edges:
            self._edges[qualified_name] = [
                edge
                for edge in self._store.iter_edges_by_source(qualified_name)
                if edge.kind in _ROUTE_EDGE_KINDS
                # ``if TYPE_CHECKING:`` and ``import type`` never run, so they
                # are no route, as import cycles already hold.
                and not (
                    edge.kind == "IMPORTS_FROM"
                    and edge.extra.get(IMPORT_CONTEXT_KEY) == IMPORT_CONTEXT_TYPE_ONLY
                )
            ]
        return self._edges[qualified_name]

    def _named(self, name: str) -> list[GraphNode]:
        if self._by_name is None:
            self._by_name = defaultdict(list)
            for node in self._store.get_all_nodes(exclude_files=True):
                self._by_name[node.name].append(node)
        return self._by_name.get(name, [])

    def _name_matches(self, edge: GraphEdge, source: GraphNode) -> list[GraphNode]:
        """The nodes a bare edge target could mean, by the rules callers_of uses."""
        name = edge.target_qualified
        if name in _BUILTIN_CALL_NAMES or "::" in name:
            return []
        languages = _compatible_edge_languages(source.language) if source.language else None
        matches = [
            candidate
            for candidate in self._named(name)
            if candidate.kind != "File"
            and not self._is_test(candidate)
            and (languages is None or candidate.language in languages)
            and GraphStore.receiver_evidence_admits(edge.extra, candidate)
        ]
        return matches if len(matches) <= _MAX_NAME_MATCH_CANDIDATES else []

    def _guessed_hops(self, edge: GraphEdge, source: GraphNode) -> list[_Hop]:
        if edge.kind not in _NAME_MATCH_EDGE_KINDS:
            return []
        for key, count_key in _CANDIDATE_KEYS:
            named = edge.extra.get(key)
            if isinstance(named, list):
                # The resolver declined to pick: these are its candidates. The
                # stored list is cut at 20, so its recorded total counts too.
                recorded = edge.extra.get(count_key)
                total = max(len(named), recorded if isinstance(recorded, int) else 0)
                if total > _MAX_NAME_MATCH_CANDIDATES:
                    return []
                hops: list[_Hop] = []
                for candidate in named:
                    node = self.node(candidate) if isinstance(candidate, str) else None
                    if node is not None and not self._is_test(node):
                        hops.append((node.qualified_name, _HOP_SHARED_NAME, edge))
                return hops
        matches = self._name_matches(edge, source)
        certainty = _HOP_UNIQUE_NAME if len(matches) == 1 else _HOP_SHARED_NAME
        return [(match.qualified_name, certainty, edge) for match in matches]

    @staticmethod
    def _ordered(hops: list[_Hop]) -> list[_Hop]:
        return sorted(hops, key=lambda hop: (hop[1], hop[0], hop[2].line))

    def hops_from(self, qualified_name: str, weakest_allowed: int) -> list[_Hop]:
        """Every hop out of a node, in a fixed order, strongest first.

        Name guesses are worked out only once a search allows them.
        """
        if qualified_name not in self._direct:
            direct: list[_Hop] = []
            for edge in self._edges_from(qualified_name):
                node = self.node(edge.target_qualified)
                if node is not None:
                    direct.append((node.qualified_name, _HOP_DIRECT, edge))
            self._direct[qualified_name] = self._ordered(direct)
        if weakest_allowed == _HOP_DIRECT:
            return self._direct[qualified_name]
        if qualified_name not in self._all:
            source = self.node(qualified_name)
            guessed: list[_Hop] = []
            if source is not None:
                for edge in self._edges_from(qualified_name):
                    if self.node(edge.target_qualified) is None:
                        guessed.extend(self._guessed_hops(edge, source))
            self._all[qualified_name] = self._ordered(self._direct[qualified_name] + guessed)
        return self._all[qualified_name]

    def _search(
        self, source: str, target: str, weakest_allowed: int,
    ) -> tuple[_Route | None, bool]:
        """Breadth-first search; also say whether it stopped at the visit limit."""
        came_from: dict[str, tuple[str, int, GraphEdge] | None] = {source: None}
        queue = deque([source])
        visits = 0
        while queue and visits < _MAX_ROUTE_VISITS:
            visits += 1
            current = queue.popleft()
            for next_name, certainty, edge in self.hops_from(current, weakest_allowed):
                if certainty > weakest_allowed or next_name in came_from:
                    continue
                came_from[next_name] = (current, certainty, edge)
                if next_name == target:
                    route: _Route = []
                    step = next_name
                    while (entry := came_from[step]) is not None:
                        route.append((entry[0], step, entry[1], entry[2]))
                        step = entry[0]
                    return route[::-1], True
                queue.append(next_name)
        return None, not queue

    def route(self, source: str, target: str) -> tuple[_Route | None, bool]:
        """The route whose weakest hop is strongest; the shortest of those.

        Trying each level in turn means a longer route through bound edges is
        preferred to a shorter one that guesses at a name. A level that stops at
        the visit limit has not ruled out a stronger route, so the search ends
        there and says it is incomplete rather than settle for a weaker one.
        """
        for weakest_allowed in range(len(_HOP_CERTAINTY)):
            route, complete = self._search(source, target, weakest_allowed)
            if route is not None or not complete:
                return route, complete
        return None, True


def _route_endpoint_candidates(
    store: GraphStore, root: Path, graph: _RouteGraph, name: str,
) -> tuple[list[GraphNode], int]:
    """Return the nodes *name* could mean and how many there are in all."""
    for key in (name, normalize_file_path(root / name)):
        if (node := graph.node(key)) is not None:
            return [node], 1
    exact = store.get_nodes_by_name(name)
    real = [
        candidate
        for candidate in exact
        if not candidate.is_test and not is_test_file(candidate.file_path, root)
    ]
    candidates = sorted(real or exact, key=lambda node: node.qualified_name)
    if candidates:
        return candidates, len(candidates)
    if java_candidates := _java_fqn_candidates(store, name):
        return java_candidates, len(java_candidates)
    if "." in name:
        tail = store.search_nodes_by_qualified_tail(
            name, limit=_MAX_DOTTED_TARGET_CANDIDATES,
        )
        if tail:
            return tail, store.count_nodes_by_qualified_tail(name)
    named, _closest = _sole_fuzzy_match(store, name, 20)
    return named, store.count_search_nodes(name) if named else 0


def _unresolved_route_endpoint(
    store: GraphStore,
    root: Path,
    name: str,
    which: str,
    candidates: list[GraphNode],
    count: int,
    minimal: bool,
) -> dict[str, Any]:
    """Say which end of a route could not be pinned down, and why."""
    if not candidates:
        response: dict[str, Any] = {
            "status": "not_found",
            "endpoint": which,
            "summary": f"No node found matching {which} '{name}'.",
            "hint": _NOT_FOUND_HINT,
        }
        note = empty_query_confidence(store, root, "path_to", name, None)
        if note:
            response["confidence"] = note
        return response
    ranked = _rank_disambiguation_candidates(candidates[:20], name, root)
    if minimal:
        ranked = [
            {key: row[key] for key in ("qualified_name", "kind")} for row in ranked[:5]
        ]
    response = {
        "status": "ambiguous",
        "endpoint": which,
        "summary": (
            f"{which} '{name}' matches {count} node(s). "
            "Re-run with a qualified_name from candidates."
        ),
        "candidates": ranked,
        "candidate_count": count,
        "candidates_truncated": count > len(ranked),
        "hint": f"Use a qualified_name from candidates as {which}.",
    }
    if not minimal:
        response["disambiguation"] = ranked
    return response


def _query_external_targets(
    store: GraphStore, prefix: str, minimal: bool, limit: int, root: Path | None = None,
) -> dict[str, Any]:
    """List the ``external:`` targets edges point at, with who reaches each and how.

    *prefix* narrows the list (``external:rabbitmq``, ``external:aws-s3``,
    ``external:db-table``); empty or ``external:`` lists every family. Rows come largest
    first: the target, its family, the edge kinds that reach it with counts, how many
    distinct sources reach it, up to three of them, and whether any edge is unresolved.
    A target whose edges carry AMQP keys also lists up to five ``routing_keys`` (publishers)
    and ``binding_keys`` (listeners).
    An AWS target (or a name resolved from configuration) that a Terraform ``declare`` edge
    names gets ``matched`` and ``declared_by`` (``repo``, ``file``, ``line``): the declaration
    in this graph, else the first one in another registered repository.
    """
    prefix = (prefix or "").strip()
    if prefix and not prefix.startswith("external:"):
        return {
            "status": "error",
            "error": "external_targets takes a prefix that starts with 'external:', "
                     "for example external:rabbitmq, or an empty target for every family.",
        }
    like_prefix = prefix or "external:"
    rows = store._conn.execute(
        "SELECT target_qualified, kind, source_qualified, "
        "COALESCE(json_extract(CASE WHEN json_valid(extra) THEN extra ELSE '{}' END, "
        "'$.unresolved'), 0), "
        "CASE WHEN json_valid(extra) THEN json_extract(extra, '$.resolved_names') END, "
        "file_path, line, "
        "CASE WHEN json_valid(extra) AND json_extract(extra, '$.sdk') = 'terraform' "
        "AND json_extract(extra, '$.operation') = 'declare' THEN 1 ELSE 0 END, "
        "CASE WHEN json_valid(extra) THEN json_extract(extra, '$.routing_key') END, "
        "CASE WHEN json_valid(extra) THEN json_extract(extra, '$.binding_key') END "
        "FROM edges WHERE substr(target_qualified, 1, ?) = ?",
        (len(like_prefix), like_prefix),
    ).fetchall()
    grouped: dict[str, dict[str, Any]] = {}
    for (
        target, kind, source, unresolved, resolved_names, file_path, line, declares,
        routing_key, binding_key,
    ) in rows:
        entry = grouped.setdefault(
            target,
            {"kinds": {}, "sources": {}, "unresolved": False, "names": {},
             "routing_keys": {}, "binding_keys": {}},
        )
        if isinstance(routing_key, str) and routing_key:
            entry["routing_keys"][routing_key] = True
        if isinstance(binding_key, str) and binding_key:
            entry["binding_keys"][binding_key] = True
        if declares and "declared_by" not in entry:
            entry["declared_by"] = _declared_in_graph(file_path, line, root)
        if resolved_names:
            merge_resolved_names(entry["names"], resolved_names)
        entry["kinds"][kind] = entry["kinds"].get(kind, 0) + 1
        entry["sources"][source] = True
        if unresolved:
            entry["unresolved"] = True
    ordered = sorted(
        grouped.items(),
        key=lambda item: (-sum(item[1]["kinds"].values()), item[0]),
    )
    families: dict[str, int] = {}
    results: list[dict[str, Any]] = []
    for target, entry in ordered:
        family = target.split(":", 2)[1] if target.count(":") >= 1 else target
        families[family] = families.get(family, 0) + 1
        if len(results) >= limit:
            continue
        sources = [src.split("::", 1)[-1] for src in list(entry["sources"])[:3]]
        results.append({
            "target": target, "family": family, "edge_kinds": entry["kinds"],
            "source_count": len(entry["sources"]), "sources": sources,
            "unresolved": entry["unresolved"],
            **({"names": entry["names"]} if entry["names"] else {}),
            **({"routing_keys": [_sanitize_name(k) for k in list(entry["routing_keys"])[:5]]}
               if entry["routing_keys"] else {}),
            **({"binding_keys": [_sanitize_name(k) for k in list(entry["binding_keys"])[:5]]}
               if entry["binding_keys"] else {}),
            **({"matched": True, "declared_by": entry["declared_by"]}
               if "declared_by" in entry else {}),
        })
    _add_declared_by(results, root)
    total = len(ordered)
    scope = prefix or "external:"
    return {
        "status": "ok", "pattern": "external_targets", "target": prefix,
        "description": _QUERY_PATTERNS["external_targets"],
        "summary": f"{total} external target(s) under {scope}"
                   + (f", showing {len(results)}" if total > len(results) else "") + ".",
        "result_count": total, "results_omitted": total - len(results),
        "families": families, "results": results,
        **({"_hint": "pass a family prefix such as external:rabbitmq to narrow"}
           if not prefix and not minimal else {}),
    }


def _declared_in_graph(file_path: str, line: Any, root: Path | None) -> dict[str, Any]:
    """Where this graph's own Terraform ``declare`` edge sits (file relative to the root)."""
    file = file_path
    if root is not None:
        try:
            file = str(Path(file_path).relative_to(root))
        except ValueError:
            pass
    return {
        "repo": " ".join(_sanitize_name(root.name).split()) if root is not None else None,
        "file": " ".join(_sanitize_name(file).split()), "line": line,
    }


def _add_declared_by(results: list[dict[str, Any]], root: Path | None) -> None:
    """Mark AWS targets another registered repo declares, and every target a declaration names.

    Looks only at the rows shown, in the other registered repos' graphs, read-only. A failure
    to read the registry leaves the rows as they are.
    """
    from .. import infra_join

    wanted: dict[str, list[str]] = {}
    for row in results:
        target = row["target"]
        if row["family"].startswith("aws-") and "declared_by" not in row:
            names = [target] + [
                f"{target.rsplit(':', 1)[0]}:{name}"
                for found in row.get("names", {}).values() for name in found
            ]
            wanted[target] = names
    if not wanted:
        return
    try:
        from ..registry import Registry

        repos = Registry().list_repos()
    except (OSError, ValueError, KeyError):
        return
    if not repos:
        return
    flat = sorted({n for names in wanted.values() for n in names if not n.endswith(":?")})
    found = infra_join.declared_by_for(repos, flat, skip=root)
    for row in results:
        for name in wanted.get(row["target"], ()):
            if name in found:
                row["declared_by"] = found[name]
                row["matched"] = True
                break


def _query_route(
    store: GraphStore, root: Path, target: str, to: str, minimal: bool,
) -> dict[str, Any]:
    """Answer ``path_to``: how *target* reaches *to*, and how sure that is."""
    graph = _RouteGraph(store, root)
    ends: list[GraphNode] = []
    for name, which in ((target, "target"), (to, "to")):
        candidates, count = _route_endpoint_candidates(store, root, graph, name)
        if len(candidates) != 1:
            return _unresolved_route_endpoint(
                store, root, name, which, candidates, count, minimal,
            )
        ends.append(candidates[0])
    start, finish = ends
    root_prefix = f"{normalize_file_path(root)}/"

    def relative(path: str) -> str:
        return _sanitize_name(path.removeprefix(root_prefix))

    def label(node: GraphNode) -> str:
        """The qualified name from the repository root: ``pkg/a.py::First.run``.

        A bare name would make ``First.run`` and ``Second.run`` both read ``run``.
        """
        return relative(node.qualified_name)

    response: dict[str, Any] = {
        "status": "ok",
        "pattern": "path_to",
        "target": start.qualified_name,
        "to": finish.qualified_name,
        "description": _QUERY_PATTERNS["path_to"],
        "result_count": 0,
        "results_omitted": 0,
        "results": [],
    }
    if start.qualified_name == finish.qualified_name:
        response["summary"] = "target and to are the same node, so there are no hops."
        return response

    route, complete = graph.route(start.qualified_name, finish.qualified_name)
    if route is None and not complete:
        response["search_incomplete"] = True
        response["summary"] = (
            f"The search stopped after {_MAX_ROUTE_VISITS} nodes without reaching "
            f"'{label(finish)}', so a route may still exist. Try nearer ends."
        )
        return response
    if route is None:
        response["summary"] = (
            f"No route from '{label(start)}' to '{label(finish)}' through calls, "
            "references, inheritance, imports or containment. Callbacks and dynamic "
            "dispatch are not in the graph, so this does not prove there is none."
        )
        if graph.route(finish.qualified_name, start.qualified_name)[0] is not None:
            response["reverse_route_exists"] = True
            response["summary"] += " There is a route the other way: swap target and to."
        note = empty_query_confidence(store, root, "path_to", target, start)
        if note:
            response["confidence"] = note
        return response

    def hop_row(source: str, destination: str, certainty: int, edge: GraphEdge) -> dict[str, Any]:
        if minimal:
            row: dict[str, Any] = {
                "from": relative(source),
                "to": relative(destination),
                "kind": edge.kind,
                "line": edge.line,
                "certainty": _HOP_CERTAINTY[certainty],
            }
            # The call site is in the source's own file unless this says otherwise.
            source_node = graph.node(source)
            if source_node is not None and edge.file_path != source_node.file_path:
                row["file"] = relative(edge.file_path)
            return row
        row = {
            "from": _sanitize_name(source),
            "to": _sanitize_name(destination),
            "kind": edge.kind,
            "file_path": edge.file_path,
            "line": edge.line,
            "certainty": _HOP_CERTAINTY[certainty],
        }
        if edge.confidence < 1.0:
            row["confidence"] = round(edge.confidence, 2)
        return row

    # How the hop was bound first; the stored score only breaks a tie.
    weakest = max(route, key=lambda hop: (hop[2], -hop[3].confidence))
    weakest_name = _HOP_CERTAINTY[weakest[2]]
    response["result_count"] = len(route)
    response["results_omitted"] = max(0, len(route) - _MAX_ROUTE_HOPS)
    response["results"] = [hop_row(*hop) for hop in route[:_MAX_ROUTE_HOPS]]
    response["certainty"] = weakest_name
    response["weakest_hop"] = hop_row(*weakest)
    response["summary"] = (
        f"'{label(start)}' reaches '{label(finish)}' in {len(route)} hop(s); "
        f"weakest hop: {weakest_name}."
    )
    return response


def _workflow_targets(abs_files: list[str], root: Path) -> dict[str, str]:
    """Changed GitHub Actions workflow and action files -> the ``uses:`` path that names each."""
    targets: dict[str, str] = {}
    for path in abs_files:
        relative = repo_relative_path(path, root)
        uses_path = uses_path_of(relative) if relative else None
        if uses_path is not None:
            targets[path] = uses_path
    return targets


def _workflow_users(
    root: Path, targets: dict[str, str], result: dict[str, Any],
) -> dict[str, Any] | None:
    """Who uses the changed workflows and actions: here, and in the other registered repos."""
    if not targets:
        return None
    users: dict[str, Any] = {"in_this_repo": len(result.get(WORKFLOW_USERS_KEY) or ())}
    try:
        others = workflow_users_in_registry(root, sorted(set(targets.values())))
    except Exception:  # the count is an extra; the radius must still be answered
        logger.debug("Could not count workflow users in other repos", exc_info=True)
        others = None
    if others is None:
        users["other_repos"] = None
        users["note"] = (
            "this repo is not in the multi-repo registry, so users in other repos are "
            "not counted; a `uses:` reference from another repo is never in this graph"
        )
        return users
    target_repo = _sanitize_name(str(others.pop("target_repo")))
    for row in others["repos"]:
        row["repo"] = _sanitize_name(str(row["repo"]))
    users["other_repos"] = others
    if others["total"]:
        users["note"] = (
            f"{others['total']} reference(s) in {others['repo_count']} other registered "
            "repo(s) use a changed workflow or action"
            + ("" if others["complete"] else " (at least: the time budget ran out)")
            + f'; list them with cross_repo_requests_tool origin="workflow" '
            f'target_repo="{target_repo}"'
        )
    return users


def _impact_risk(
    abs_files: list[str], total_impacted: int, workflow_users: dict[str, Any] | None,
) -> str:
    """The risk band of a radius; users of a changed workflow in other repos count too."""
    if not abs_files:
        return "unknown"
    others = (workflow_users or {}).get("other_repos") or {}
    total = total_impacted + int(others.get("total") or 0)
    return "high" if total > 20 else "medium" if total > 5 else "low"


def _attach_impact_units(
    reply: dict[str, Any], result: dict[str, Any], root: Path,
    workflow_users: dict[str, Any] | None,
) -> None:
    """Report the dependents found outside the edge traversal, and correct the all-clear.

    ``terraform_module_units`` names each module folder whose users were added;
    ``workflow_users`` counts the ``uses:`` references to a changed workflow or action. A
    ``confidence`` that calls the empty radius a real absence is replaced when other repos
    use the file, or when that could not be checked.
    """
    def shown(path: str) -> str:
        relative = repo_relative_path(path, root)
        return _sanitize_name(path if relative is None else relative)

    notes = result.get(MODULE_UNITS_KEY)
    if notes:
        reply[MODULE_UNITS_KEY] = [
            {
                "module": shown(note["module"]),
                "linked_through": [shown(path) for path in note["linked_through"]],
                "dependents_added": note["dependents_added"],
                "files_added": note["files_added"],
            }
            for note in notes
        ]
        reply["summary"] += "\n" + module_unit_sentence(notes)
    if workflow_users is None:
        return
    reply["workflow_users"] = dict(workflow_users)
    references = result.get(WORKFLOW_USERS_KEY) or []
    if references:
        rows, total, _cut = _bounded(references, 10, 10)
        reply["workflow_users"]["references"] = [
            {"file": shown(r["file"]), "line": r["line"], "uses": shown(r["uses"])}
            for r in rows
        ]
        reply["workflow_users"]["references_omitted"] = total - len(rows)
    note = workflow_users.get("note")
    if not note:
        return
    reply["summary"] += "\n  - Workflow users: " + note
    others = workflow_users.get("other_repos")
    if "confidence" in reply and (others is None or others.get("total")):
        reply["confidence"] = (
            "the impacted count covers this repo only: " + note
        )[:300]


def extend_impact_with_units(
    store: GraphStore, root: Path, abs_files: list[str], found: dict[str, Any] | None,
    max_depth: int = 2, max_nodes: int = MAX_IMPACT_NODES,
) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
    """*found* plus the dependents ``get_impact_radius_tool`` adds beyond the edge traversal.

    A changed ``.tf`` file of a module folder that is used through another of its files,
    and a changed GitHub Actions workflow or action, have dependents no edge leads to.
    *found* is the radius of *abs_files* at *max_depth* the caller already has, or
    ``None`` to have it traversed here, which happens only when a changed file is of one
    of the two kinds. Returns the radius with those dependents added, the reply fields
    (``terraform_module_units``, ``workflow_users``, and ``impact_risk``: the ``risk``
    band ``get_impact_radius_tool`` gives the same files at this depth) and the summary
    lines that go with them. With no such file the radius comes back as given, with
    ``{}`` and ``""``.
    """
    workflow_targets = _workflow_targets(abs_files, root)
    try:
        module_links = module_link_files(store, abs_files)
    except sqlite3.Error:
        logger.debug("Could not read Terraform module folders", exc_info=True)
        module_links = {}
    if not workflow_targets and not module_links:
        return found, {}, ""
    if found is None:
        found = store.get_impact_radius(abs_files, max_depth=max_depth, max_nodes=max_nodes)
    found = extend_with_module_units(
        store, found, abs_files, max_depth, max_nodes, RESOLUTION_ALL,
    )
    if workflow_targets:
        found = extend_with_workflow_users(
            store, found, workflow_targets, {root.name}, max_nodes,
        )
    workflow_users = _workflow_users(root, workflow_targets, found)
    fields: dict[str, Any] = {"summary": ""}
    _attach_impact_units(fields, found, root, workflow_users)
    del fields["summary"]
    if not fields:
        return found, {}, ""
    lines: list[str] = []
    units = fields.get(MODULE_UNITS_KEY)
    if units:
        lines.append(
            f"  - Terraform module users: {sum(u['dependents_added'] for u in units)} node(s) "
            f"in {sum(u['files_added'] for u in units)} file(s) depend on the module folder "
            "of a changed file through another file of that folder (terraform_module_units)"
        )
    note = (workflow_users or {}).get("note")
    if note:
        lines.append("  - Workflow users: " + note)
    fields["impact_risk"] = _impact_risk(abs_files, found["total_impacted"], workflow_users)
    return found, fields, "\n".join(lines)


def impact_unit_fields(
    store: GraphStore, root: Path, abs_files: list[str], max_depth: int = 2,
) -> tuple[dict[str, Any], str]:
    """The reply fields and summary lines of :func:`extend_impact_with_units`.

    For the tools that report a change without running the impact traversal
    (``pr_blast_radius_tool``, ``detect_changes_tool``); ``({}, "")`` when no changed file
    is a module ``.tf`` file or a workflow or action, in which case nothing is traversed.
    """
    _found, fields, lines = extend_impact_with_units(store, root, abs_files, None, max_depth)
    return fields, lines


@scoped
def get_impact_radius(
    changed_files: list[str] | None = None,
    max_depth: int = 2,
    max_results: int = MAX_IMPACT_NODES,
    repo_root: str | None = None,
    base: str = "HEAD~1",
    detail_level: str = "standard",
    resolution: str = RESOLUTION_ALL,
    max_files: int = 25,
    cursor: str | None = None,
    pr: int | None = None,
    head: str | None = None,
) -> dict[str, Any]:
    """Analyze the blast radius of changed files.

    Args:
        changed_files: Explicit list of changed file paths (relative to repo root).
                       If omitted, auto-detects from git diff.
        max_depth: How many hops to traverse in the graph (default: 2).
        max_results: Maximum impacted nodes to return (default:
            ``CRG_MAX_IMPACT_NODES``, or 500).
        repo_root: Repository root path. Auto-detected if omitted.
        base: Git ref for auto-detecting changes (default: HEAD~1).
        detail_level: "standard" (full output), "minimal" (summary only),
                      or "compact" (ranked file paths and counts, no node/edge records).
        max_files: Compact-mode file display limit (default: 25, hard ceiling: 200).
                   Independent of max_results, so it does not shrink the traversal.
        resolution: "all" (default) traverses every edge; "direct" refuses to
            traverse a CALLS/REFERENCES edge whose target was never bound to
            an indexed node.
        cursor: ``next_cursor`` from the previous reply, to read the next page.
            "standard" pages ``impacted_nodes`` (page size ``max_results``, at
            most 100; the traversal grows to reach the page, so ``max_results``
            is no longer a limit on how far a caller can read). "compact" pages
            ``impacted_files`` (page size ``max_files``) among the files of the
            ``max_results`` nodes traversed. The other lists stay capped as
            before and are repeated on every page. Not supported with "minimal".
            A cursor is refused if the changed files, depth, resolution, detail
            level or graph differ from the call that made it.
        pr: A pull request number whose changed files are analysed, as detect_changes reads it.
            Not combined with changed_files.
        head: A head commit or branch whose changes against ``base`` are analysed. Not
            combined with changed_files.

    Returns:
        Changed nodes, impacted nodes, impacted files, connecting edges,
        plus ``truncated`` flag and ``total_impacted`` count. ``next_cursor``
        is present when more impacted nodes (files, in compact) remain, and a
        page after the first adds ``offset``. An impacted node
        that calls or references the changed code directly also carries the
        ``call_site`` it does so at, and ``unresolved_call_sites`` counts the
        call sites that name a changed symbol but were never bound to it.
        ``terraform_module_units`` is present when a changed ``.tf`` file's module
        folder is used through another of its files: the users of that file are in
        the radius (``reached_through`` on their nodes). ``workflow_users`` is
        present when a changed file is a GitHub Actions workflow or action: the
        ``uses:`` references to it in this repo (also in the radius) and, when the
        repo is registered, their count in the other registered repos, which also
        raises ``risk``.
    """
    if max_results is not None and (isinstance(max_results, bool) or max_results < 1):
        raise ValueError("max_results must be an integer greater than or equal to 1")
    if isinstance(max_files, bool) or not isinstance(max_files, int) or max_files < 1:
        raise ValueError("max_files must be an integer greater than or equal to 1")
    if resolution not in IMPACT_RESOLUTIONS:
        raise ValueError(
            f"resolution must be one of {list(IMPACT_RESOLUTIONS)}, got {resolution!r}"
        )
    if cursor and detail_level == "minimal":
        raise ValueError(
            'cursor is not supported with detail_level="minimal", which is a summary; '
            'use "standard" or "compact"'
        )
    if (pr is not None or head) and changed_files is not None:
        raise ValueError("give changed_files or a pull request (pr/head), not both")

    stage_ms: dict[str, int] = {}
    added_info: dict[str, Any] | None = None
    t_call = t_lap = time.perf_counter()

    def lap(stage: str) -> None:
        nonlocal t_lap
        now = time.perf_counter()
        stage_ms[stage] = stage_ms.get(stage, 0) + int((now - t_lap) * 1000)
        t_lap = now

    pr_commits: dict[str, Any] = {}

    def with_stage_ms(reply: dict[str, Any]) -> dict[str, Any]:
        lap("build_reply")
        if pr_commits:
            # Which commits a ``pr`` / ``head`` scope compared, so the call can be repeated.
            from .pr_tools import compared_sentence

            reply.update(pr_commits)
            if isinstance(reply.get("summary"), str):
                reply["summary"] += compared_sentence(pr_commits)
        stage_ms["total"] = int((time.perf_counter() - t_call) * 1000)
        reply["stage_ms"] = dict(stage_ms)
        return reply

    store, root = _get_store(repo_root)
    lap("store_open")
    try:
        if pr is not None or head:
            from .review import PullRequestScopeNotes, _pull_request_scope

            scope_notes = PullRequestScopeNotes()
            scope_notes.added_limit = MAX_ADDED_FILES_RESOLVED
            changed_files, base = _pull_request_scope(
                store, root, pr, head, base, max_depth, scope_notes,
            )
            pr_commits.update(scope_notes.commits)
            added_info = (
                _resolve_added_files(
                    store, scope_notes.added_files, root, scope_notes.added_unread,
                )
                if scope_notes.added_files else None
            )
        elif changed_files is None:
            changed_files, base = discover_changes_with_scope(
                root, base, discover=discover_review_changes,
            )
        else:
            record_explicit_scope("changed_files", len(changed_files))

        lap("scope")
        if pr is not None or head:
            for key, value in scope_notes.timings.items():
                stage_ms[f"scope_{key}"] = value
        if cursor and not changed_files:
            raise CursorError(
                "cursor was made for a different query (no changed files now); "
                "call again without a cursor to start over"
            )
        if not changed_files:
            if detail_level == "compact":
                return _compact_impact_response(
                    {"impacted_files": [], "impacted_nodes": [],
                     "total_impacted": 0, "truncated": False},
                    root, [], [], max_files, resolution, 0,
                )
            return {
                "status": "ok",
                "summary": "No changed files detected.",
                "changed_nodes": [],
                "impacted_nodes": [],
                "impacted_files": [],
                "truncated": False,
                "total_impacted": 0,
            }

        # Resolve user-facing paths to the file paths stored in the graph.
        original_tokens = estimate_file_tokens(root, changed_files)
        history_call = CallInfo(
            data_dir=store.db_path.parent, tool="get_impact_radius_tool",
            detail_level=detail_level, files=len(changed_files), depth=max_depth,
        )
        abs_files, unmatched_files = resolve_graph_file_paths_with_unmatched(
            store, root, changed_files,
        )
        lap("resolve_paths")
        shown_unmatched, unmatched_total, unmatched_cut = _bounded(
            unmatched_files, 5 if detail_level == "minimal" else max_results, _MAX_IMPACT_FILES,
        )
        # What decides which rows the list holds. Standard pages the whole
        # impacted set, so the traversal budget stays out of it; compact pages
        # the files of the nodes the budget reached, so it belongs in it.
        scope = make_scope(
            "get_impact_radius_tool", changed_files=sorted(changed_files),
            max_depth=max_depth, resolution=resolution, detail_level=detail_level,
            max_results=max_results if detail_level == "compact" else None,
        )
        stamp = graph_stamp(store)
        node_cap = max_results
        if detail_level != "compact":
            # Rank order is fixed (score, then qualified name), so the first
            # ``offset + page`` nodes are the same whatever the cap: reach
            # as far as this page needs.
            node_cap = max(
                max_results,
                _cursor_offset(cursor, scope, stamp)
                + min(max_results, _MAX_IMPACT_NODES_SHOWN),
            )

        traverse_ms: dict[str, int] = {}
        workflow_targets = _workflow_targets(abs_files, root)

        def traverse() -> tuple[dict[str, Any], int]:
            t0 = time.perf_counter()
            found = store.get_impact_radius(
                abs_files, max_depth=max_depth, max_nodes=node_cap,
                resolution=resolution,
            )
            # Dependents no edge leads to: users of a Terraform module folder that is linked
            # through another of its files, and files of this repo whose ``uses:`` string
            # names a changed workflow or action. Graph reads only, so they are kept with
            # the traversal.
            found = extend_with_module_units(
                store, found, abs_files, max_depth, node_cap, resolution,
            )
            if workflow_targets:
                found = extend_with_workflow_users(
                    store, found, workflow_targets, {root.name}, node_cap,
                )
            t1 = time.perf_counter()
            unresolved = store.count_unresolved_call_sites({
                n.name for n in found["changed_nodes"] if n.kind != "File"
            })
            traverse_ms["traverse"] = int((t1 - t0) * 1000)
            traverse_ms["unresolved_count"] = int((time.perf_counter() - t1) * 1000)
            return found, unresolved

        # The traversal is the cost (graph reads only; the temp tables it fills belong to the
        # connection). Same seeds, depth, node budget and resolution give the same answer on
        # an unchanged graph, so the result and the unresolved-call-site count are kept.
        result, unresolved_call_sites = cached_on_snapshot(
            store, "impact_radius",
            (tuple(abs_files), max_depth, node_cap, resolution), traverse,
        )
        lap("snapshot_and_traverse")
        # Parts of the call that computed the answer; empty on a repeat call served from
        # the cache.
        stage_ms.update(traverse_ms)
        workflow_users = _workflow_users(root, workflow_targets, result)
        if workflow_targets:
            lap("workflow_users")

        if detail_level == "compact":
            compact_response = _compact_impact_response(
                result, root, changed_files, unmatched_files, max_files, resolution,
                unresolved_call_sites,
                cursor=cursor, scope=scope, stamp=stamp,
            )
            # The file projection used to drop the two facts a reader acts on first:
            # the risk band and how many nodes the change itself touches.
            compact_total = result["total_impacted"]
            compact_response["risk"] = _impact_risk(abs_files, compact_total, workflow_users)
            compact_response["changed_node_count"] = len(result["changed_nodes"])
            if not result["impacted_nodes"]:
                language = next(
                    (n.language for n in result["changed_nodes"] if n.language), None,
                )
                confidence = empty_impact_confidence(
                    store, root, changed_files, abs_files, language,
                )
                if confidence:
                    compact_response["confidence"] = confidence
            _attach_impact_units(compact_response, result, root, workflow_users)
            _flag_pr_files(
                compact_response, unmatched_files, pr is not None or bool(head), added_info,
                detail_level,
            )
            attach_context_savings(
                compact_response, original_tokens=original_tokens, call=history_call,
            )
            return with_stage_ms(compact_response)

        impact_scores = result.get("impact_scores", {})
        changed_dicts = [node_to_dict(n) for n in result["changed_nodes"]]
        # Where a node reaches the changed code in one hop, say where: the
        # connecting edge already carries the file and line, and it is the
        # first thing a reviewer needs after "this is impacted". A node
        # further out has no single call site, so it gets none.
        changed_qns = {n.qualified_name for n in result["changed_nodes"]}
        direct_sites: dict[str, list[Any]] = {}
        for edge in result["edges"]:
            if (
                edge.kind in ("CALLS", "REFERENCES")
                and edge.target_qualified in changed_qns
                and edge.source_qualified not in changed_qns
            ):
                direct_sites.setdefault(edge.source_qualified, []).append(edge)
        impacted_dicts = []
        module_unit_nodes = result.get(MODULE_UNIT_NODES_KEY) or ()
        impact_page = _window_page(
            result["impacted_nodes"], result["total_impacted"], 0,
            max_results, _MAX_IMPACT_NODES_SHOWN, cursor, scope, stamp,
        )
        shown_impacted = impact_page.items
        for node in shown_impacted:
            node_dict = node_to_dict(node)
            score = impact_scores.get(node.qualified_name)
            if score is not None:
                node_dict["impact_score"] = score
            if node.qualified_name in module_unit_nodes:
                node_dict["reached_through"] = "terraform_module_folder"
            node_sites = direct_sites.get(node.qualified_name)
            if node_sites:
                # One site per node, plus a count: the blast radius is a list
                # of what to look at, not the full call-site listing that
                # query_graph("callers_of") returns.
                first = min(node_sites, key=lambda e: (e.file_path, e.line))
                _attach_call_site(node_dict, first)
                if len(node_sites) > 1:
                    node_dict["call_site_count"] = len(node_sites)
            impacted_dicts.append(node_dict)
        # Edges that touch the changed code are kept first: a truncated list
        # has to keep the part that explains the radius rather than whichever
        # rows happened to sort first.
        ordered_edges = sorted(
            result["edges"],
            key=lambda e: (
                e.source_qualified not in changed_qns
                and e.target_qualified not in changed_qns,
            ),
        )
        shown_edges, edges_total, _edges_cut = _bounded(
            ordered_edges, max_results, _MAX_IMPACT_EDGES,
        )
        edge_dicts = [edge_to_dict(e) for e in shown_edges]
        edges_omitted = edges_total - len(edge_dicts)
        changed_dicts, changed_total, _cn_cut = _bounded(
            changed_dicts, max_results, _MAX_IMPACT_NODES_SHOWN,
        )
        changed_nodes_omitted = changed_total - len(changed_dicts)
        shown_files, files_total, _files_cut = _bounded(
            result["impacted_files"], max_results, _MAX_IMPACT_FILES,
        )
        files_omitted = files_total - len(shown_files)
        # The traversal joins qualified names, so a call site that only ever
        # names the changed symbol is unreachable and silently absent above.
        # ``unresolved_call_sites`` (counted with the traversal) is what stops an
        # empty-looking radius reading as proof.
        # ``truncated`` has to mean "there is more", whichever cap bit.
        truncated = (
            impact_page.truncated
            or edges_omitted > 0
            or changed_nodes_omitted > 0
            or files_omitted > 0
        )
        total_impacted = result["total_impacted"]
        risk = _impact_risk(abs_files, total_impacted, workflow_users)

        summary_parts = [
            f"Blast radius for {len(changed_files)} changed file(s):",
            f"  - {len(result['changed_nodes'])} nodes directly changed",
            f"  - {total_impacted} nodes impacted (within {max_depth} hops)",
            f"  - {files_total} additional files affected",
        ]
        if unmatched_files:
            summary_parts.append(_unmatched_file_warning(unmatched_files))
        if impact_page.offset and impacted_dicts:
            summary_parts.append(
                f"  - Impacted nodes {impact_page.offset + 1}-"
                f"{impact_page.offset + len(impacted_dicts)} of {total_impacted}"
            )
        elif len(impacted_dicts) < total_impacted:
            summary_parts.append(
                f"  - Results truncated: showing {len(impacted_dicts)}"
                f" of {total_impacted} impacted nodes"
            )
        if edges_omitted or changed_nodes_omitted or files_omitted:
            summary_parts.append(
                f"  - Also truncated: {edges_omitted} edges,"
                f" {changed_nodes_omitted} changed nodes,"
                f" {files_omitted} impacted files omitted"
            )

        # "Nothing is impacted" and "nothing about these files is indexed"
        # look identical to a reader without this marker.
        confidence = None
        if not impacted_dicts:
            changed_language = next(
                (n.language for n in result["changed_nodes"] if n.language), None,
            )
            confidence = empty_impact_confidence(
                store, root, changed_files, abs_files, changed_language,
            )

        if detail_level == "minimal":
            # The full count, not the displayed one: the risk band must not
            # change because a display cap trimmed the list.
            key_entities = [
                n["name"] for n in impacted_dicts[:5]
            ]
            minimal_response = {
                "status": "ok",
                "summary": "\n".join(summary_parts),
                "risk": risk,
                "unmatched_files": shown_unmatched,
                "unmatched_files_total": unmatched_total,
                "unmatched_files_truncated": unmatched_cut,
                "impacted_file_count": len(result["impacted_files"]),
                "key_entities": key_entities,
                "truncated": truncated or unmatched_cut,
                "nodes_omitted": max(0, total_impacted - len(impacted_dicts)),
                # One integer, and the only thing in this response that says
                # the radius has a blind spot at all.
                "unresolved_call_sites": unresolved_call_sites,
            }
            if confidence:
                minimal_response["confidence"] = confidence
            _attach_impact_units(minimal_response, result, root, workflow_users)
            _flag_pr_files(
                minimal_response, unmatched_files, pr is not None or bool(head), added_info,
                detail_level,
            )
            attach_context_savings(
                minimal_response, original_tokens=original_tokens, call=history_call,
            )
            return with_stage_ms(minimal_response)

        response: dict[str, Any] = {
            "status": "ok",
            "risk": risk,
            "unmatched_files": shown_unmatched,
            "unmatched_files_total": unmatched_total,
            "unmatched_files_truncated": unmatched_cut,
            "summary": "\n".join(summary_parts),
            "changed_files": changed_files,
            "changed_nodes": changed_dicts,
            "changed_nodes_omitted": changed_nodes_omitted,
            "impacted_nodes": impacted_dicts,
            "impacted_files": shown_files,
            "impacted_files_omitted": files_omitted,
            "edges": edge_dicts,
            "edges_omitted": edges_omitted,
            "truncated": truncated or unmatched_cut,
            "total_impacted": total_impacted,
            "nodes_omitted": max(0, total_impacted - len(impacted_dicts)),
            "resolution": resolution,
            "unresolved_call_sites": unresolved_call_sites,
            **impact_page.fields(),
        }
        if confidence:
            response["confidence"] = confidence
        _attach_impact_units(response, result, root, workflow_users)
        _flag_pr_files(
            response, unmatched_files, pr is not None or bool(head), added_info,
            detail_level,
        )
        attach_context_savings(response, original_tokens=original_tokens, call=history_call)
        return with_stage_ms(response)
    except ChangeDiscoveryError as exc:
        # Distinct from the "no changed files" answer above, and deliberately
        # so: that one is an all-clear a client will act on. Git that could
        # not be run, or that overran the discovery budget, says nothing
        # about the working tree (#262).
        return _error_response(str(exc))
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Tool 3: query_graph
# ---------------------------------------------------------------------------


def _attach_resolution_notes(
    response: dict[str, Any],
    ambiguity: dict[str, Any],
    route_endpoints: list[GraphNode],
    java_importers: dict[str, Any],
) -> None:
    """Add how the target was read: a best pick, a route match, Java class-level rows."""
    if ambiguity:
        response.update(ambiguity)
        response["summary"] += " -- " + resolution_sentence(ambiguity)
    if route_endpoints:
        response["matched_endpoints"] = [endpoint_label(n) for n in route_endpoints[:10]]
        response["matched_endpoints_total"] = len(route_endpoints)
        response["matched_endpoints_truncated"] = len(route_endpoints) > 10
    if java_importers:
        response["importers_level"] = java_importers["level"]
        response["java_classes"] = java_importers["classes"]
        response["java_classes_total"] = java_importers.get(
            "classes_total", len(java_importers["classes"]),
        )
        response["note"] = java_importers["note"]


def _asl_states_of(store: GraphStore, machine: GraphNode) -> list[GraphNode]:
    """Every state of a machine in file order: top-level, and inside Parallel and Map."""
    states: list[GraphNode] = []
    pending = [machine.qualified_name]
    seen = set(pending)
    while pending:
        for edge in store.iter_edges_by_source(pending.pop()):
            if edge.kind != "CONTAINS" or edge.target_qualified in seen:
                continue
            seen.add(edge.target_qualified)
            child = store.get_node(edge.target_qualified)
            if child is not None and child.kind == "Function":
                states.append(child)
                pending.append(child.qualified_name)
    states.sort(key=lambda n: (n.line_start or 0, n.name))
    return states


def _state_label(qualified: str) -> str:
    """``<machine>/<state path>`` of a state's qualified name, without the file path."""
    return qualified.split("::", 1)[1] if "::" in qualified else qualified


def _compact_state_edge(edge: dict[str, Any], forward: bool) -> dict[str, Any]:
    """One transition for minimal mode: the other state, how it is reached, and where."""
    row: dict[str, Any] = {
        "target": _state_label(str(edge["target" if forward else "source"])),
        "via": edge.get("via"),
    }
    if edge.get("condition"):
        row["condition"] = edge["condition"]
    if edge.get("conditions"):
        row["conditions"] = edge["conditions"]
    if edge.get("line") is not None:
        row["line"] = edge["line"]
    return row


def query_graph(
    pattern: str,
    target: str,
    repo_root: str | None = None,
    detail_level: str = "standard",
    max_results: int | None = None,
    resolution: str | None = None,
    to: str | None = None,
    cursor: str | None = None,
    file_hint: str | None = None,
    direction: str | None = None,
    strict: bool = False,
    routing_key: str | None = None,
    hide_unresolved: bool = False,
) -> dict[str, Any]:
    """Run a predefined graph query.

    Args:
        pattern: Query pattern. One of: callers_of, references_to, callees_of,
                 imports_of, importers_of, children_of, tests_for, inheritors_of,
                 next_states_of, previous_states_of, triggers_of, triggered_by,
                 publishers_of, listeners_of, handlers_of, endpoints_for, requests_of,
                 requesters_of, consumers_of, advises, advised_by, file_summary, path_to,
                 external_targets (the target is an optional 'external:<family>' prefix),
                 endpoints (the target is an optional substring of "<METHOD> <route>").
        target: The node name, qualified name, or file path to query about.
        repo_root: Repository root path. Auto-detected if omitted.
        detail_level: "standard" (full output) or "minimal" (summary only).
        max_results: Maximum results to return. Default: 100, or 5 in minimal mode. An
            explicit value is honoured in both modes; rows beyond the cap are counted in
            ``results_omitted`` and read with ``next_cursor``.
        resolution: For callers_of/callees_of/references_to, filter rows by how
            certain the edge's target attribution is. "all" keeps both, "direct"
            keeps only calls bound to an indexed node, and "unresolved" keeps only
            the bare-name matches. Omitted, callees_of answers "direct" (a callee
            list is mostly bare-name noise otherwise) and the reply says how many
            call sites that hid; callers_of and references_to answer "all".
        hide_unresolved: For callees_of: also hide every call site that is only a
            bare-name match, and every bare call to a well-known JDK, stream or
            builtin name (``map``, ``stream``, ``get``, ``len``...). The reply
            counts what was hidden in ``hidden_call_sites``.
        to: For path_to, the node, qualified name or file to reach. A route is one
            answer, so max_results and the minimal cap do not cut it.
        cursor: ``next_cursor`` from the previous reply, to read the next page of
            rows (the page size is ``max_results``, or five in minimal mode,
            and may change between pages). Rows keep the order the graph yields
            them, and a cursor is refused if the pattern, target, resolution or
            graph differ from the call that made it. Not available for path_to.
        file_hint: A substring of a file path (case-insensitive). When a bare name matches
            several symbols and the hint leaves exactly one, that one is used; a hint that
            leaves none or several keeps the "ambiguous" answer.
        direction: For endpoints, ``inbound``, ``outbound`` or ``simulator`` (omit for all).
            The direction is derived at query time; the reply's ``direction_signal`` says how.
        strict: For callers_of, handlers_of and references_to (the patterns that answer with
            a best match; the others ignore it), keep the "ambiguous" answer (candidates, no
            rows) when a name matches several nodes. By default the best match answers, with
            ``ambiguous: true``, ``resolved_to`` and one-line ``alternatives``.
        routing_key: For publishers_of and listeners_of on an AMQP exchange
            (``external:rabbitmq:<exchange>``), keep only the rows linked to this key.
            ``listeners_of`` takes a publisher's routing key and keeps the listeners whose
            ``binding_key`` matches it; ``publishers_of`` takes a binding key (it may hold
            the wildcards ``*`` and ``#``) and keeps the publishers whose ``routing_key``
            matches it. Words split on ``.``; ``*`` is exactly one word and ``#`` zero or
            more. A wildcard is applied only in a binding key that contains one, otherwise
            keys compare exactly, and the exchange type is never inferred. Each kept row says
            how it matched in ``matched_via``: ``exact_key``, ``topic_pattern`` (only through a
            wildcard: not an exact match) or ``key_unknown`` (the edge records no key).

    Returns:
        Matching nodes and their aligned edges, with total and omitted counts.
        ``next_cursor`` is present when more rows remain, and a page after the
        first adds ``offset``.
        A default (no ``max_results``) standard ``callees_of`` page also stops at about
        40 000 characters of rows and edges, whichever comes first with the 100-row cap:
        ``size_capped`` is then true, ``results_total``/``edges_total`` are the full counts,
        ``results_truncated``/``edges_truncated`` say rows remain, and ``next_cursor`` reads
        them. An explicit ``max_results`` is not size-capped, and ``detail_level="minimal"``
        never sets ``size_capped`` (it has no size budget, only its row cap).

        For callers_of, callees_of and references_to each row also carries the
        ``call_site`` it was found at, one row per call site rather than one
        per node, plus a ``resolution_split`` saying how much of the answer is
        certain.

        handlers_of also takes a route (``POST /v1/items``, ``/v1/items/{id}``); importers_of
        on a Java file lists class-level importers (``import_level``).

        ``next_states_of`` and ``previous_states_of`` in minimal mode add a compact ``edges`` list
        (``target``, ``via``, ``condition``, ``line``).

        ``children_of`` on a Step Functions ``*.asl.json`` file lists the states of its machine
        (nested ones included) and adds a ``note``.

        ``tests_for`` also returns ``tests_direct`` and ``tests_inferred``: how many of the
        ``result_count`` tests are traced links and how many carry ``inferred_by`` (guessed
        from a callee's test, an ambiguous call or a naming convention).
    """
    if max_results is not None and (isinstance(max_results, bool) or max_results < 1):
        raise ValueError("max_results must be an integer greater than or equal to 1")
    if resolution is not None and resolution not in QUERY_RESOLUTIONS:
        raise ValueError(
            f"resolution must be one of {list(QUERY_RESOLUTIONS)}, got {resolution!r}"
        )
    # A callee list is mostly bare-name noise (``map``, ``get``, ``stream``), so
    # an unstated resolution means "direct" there; every other pattern keeps "all".
    resolution_defaulted = resolution is None and pattern == "callees_of"
    if resolution is None:
        resolution = RESOLUTION_DIRECT if resolution_defaulted else RESOLUTION_ALL
    if direction is not None and direction not in (*ENDPOINT_DIRECTIONS, "all"):
        raise ValueError(
            f"direction must be one of {[*ENDPOINT_DIRECTIONS, 'all']}, got {direction!r}"
        )
    routing_key = routing_key or None
    if routing_key is not None and (
        pattern not in ("publishers_of", "listeners_of")
        or "::" in target
        or (target.startswith(("external:", "kafka:")) and not target.startswith(EXCHANGE_PREFIX))
    ):
        raise ValueError(
            "routing_key applies only to publishers_of and listeners_of on an AMQP "
            f"exchange target ({EXCHANGE_PREFIX}<exchange>)"
        )

    store, root = _get_store(repo_root)
    try:
        if pattern not in _QUERY_PATTERNS:
            return {
                "status": "error",
                "error": (
                    f"Unknown pattern '{pattern}'. "
                    f"Available: {list(_QUERY_PATTERNS.keys())}. external_targets takes an "
                    "optional 'external:<family>' prefix as target; endpoints takes an "
                    "optional substring of \"<METHOD> <route>\"."
                ),
            }

        minimal = detail_level == "minimal"
        if pattern == "path_to":
            if cursor:
                raise ValueError("path_to returns one route and has no pages")
            if not to:
                return {
                    "status": "error",
                    "error": "path_to needs to: the node or file to reach.",
                }
            return _query_route(store, root, target, to, minimal)
        # Minimal mode is a peek unless the caller sized the page themselves.
        capped_by_default = minimal and max_results is None
        response_limit = (
            max_results if max_results is not None else _MINIMAL_DEFAULT_ROWS if minimal else 100
        )
        if pattern == "external_targets":
            if cursor:
                raise ValueError("external_targets has no pages; narrow it with a prefix")
            return _query_external_targets(store, target, minimal, response_limit, root)
        if pattern == "endpoints":
            return query_endpoints(
                store, root, target, direction, minimal, response_limit, cursor,
                _QUERY_PATTERNS["endpoints"],
            )
        # The target as asked, before it is resolved: it is what the rows answer.
        scope_args: dict[str, Any] = {
            "pattern": pattern, "target": target, "resolution": resolution,
        }
        if strict:
            scope_args["strict"] = True
        if file_hint:
            scope_args["file_hint"] = file_hint
        if routing_key is not None:
            scope_args["routing_key"] = routing_key
        if hide_unresolved:
            scope_args["hide_unresolved"] = True
        page_scope = make_scope("query_graph_tool", **scope_args)
        page_stamp = graph_stamp(store)
        page_offset = _cursor_offset(cursor, page_scope, page_stamp)
        results: list[dict[str, Any]] = []
        edges_out: list[dict[str, Any]] = []
        total_results = 0
        handler_as_target = False
        children_note: str | None = None
        # Results matched by a name or an unpinned call, not a traced edge.
        inferred_results = 0
        size_budget = (
            _MAX_CALLEES_PAGE_CHARS
            if pattern == "callees_of" and max_results is None and not minimal else None
        )
        size_state = {"used": 0, "cut": False}
        # (dedupe key, row, edge) for the call-site patterns, collected before
        # emission so repeats can be interleaved behind first sightings.
        call_sites: list[tuple[str, dict[str, Any], GraphEdge]] = []

        def add_result(result: dict[str, Any], edge: Any | None = None) -> None:
            """Count every logical result but retain only the bounded prefix."""
            nonlocal total_results, inferred_results
            total_results += 1
            if result.get("inferred_by"):
                inferred_results += 1
            if total_results <= page_offset or len(results) >= response_limit:
                return
            if size_state["cut"]:
                return
            edge_dict: dict[str, Any] | None = None
            if edge is not None:
                edge_dict = edge_to_dict(edge)
                if pattern == "callees_of" and "candidates" not in result:
                    # The first row of a target spells its candidates; every
                    # repeat call site used to carry up to twenty names again,
                    # which is what made one answer tens of kilobytes. The
                    # counts stay on every edge.
                    edge_dict.pop("ambiguous_targets", None)
                    edge_dict.pop("unresolved_targets", None)
            if size_budget is not None:
                cost = len(json.dumps(result, default=str)) + (
                    len(json.dumps(edge_dict, default=str)) if edge_dict is not None else 0
                )
                if results and size_state["used"] + cost > size_budget:
                    size_state["cut"] = True
                    return
                size_state["used"] += cost
            results.append(result)
            if edge_dict is not None:
                edges_out.append(edge_dict)

        # One row per call site means the same node is looked up once per
        # call, so memoize what used to be deduplicated away.
        node_cache: dict[str, GraphNode | None] = {}

        def lookup_node(qualified: str) -> GraphNode | None:
            if qualified not in node_cache:
                node_cache[qualified] = store.get_node(qualified)
            return node_cache[qualified]

        # Call sites kept out of the answer, counted so the reply can say so.
        hidden_sites = {"unresolved": 0, "well_known": 0}

        def add_call_site(
            key: str, result: dict[str, Any], edge: GraphEdge, certain: bool,
        ) -> None:
            """Stage one call site, marking the uncertain ones."""
            if not certain:
                result["target_resolution"] = RESOLUTION_UNRESOLVED
            if not certain and (
                resolution == RESOLUTION_DIRECT
                or (hide_unresolved and pattern == "callees_of")
            ):
                hidden_sites["unresolved"] += 1
                if pattern == "callees_of" and _is_well_known_call(
                    str(edge.target_qualified),
                ):
                    hidden_sites["well_known"] += 1
                return
            if resolution == RESOLUTION_UNRESOLVED and certain:
                return
            call_sites.append((key, _attach_call_site(result, edge), edge))

        # For callers_of, skip common builtins early (bare names only)
        # "Who calls .map()?" returns hundreds of useless hits.
        # Qualified names (e.g. "utils.py::map") bypass this filter.
        if (
            pattern == "callers_of"
            and target in _BUILTIN_CALL_NAMES
            and "::" not in target
        ):
            return {
                "status": "ok", "pattern": pattern, "target": target,
                "description": _QUERY_PATTERNS[pattern],
                "summary": (
                    f"'{target}' is a common builtin "
                    "— callers_of skipped to avoid noise."
                ),
                "result_count": 0,
                "results_omitted": 0,
                "results": [], "edges": [],
            }

        # Resolve target - try as-is, then as absolute path, then search.
        # file_summary targets are paths, so skip broad node search.
        node = None
        same_name_tests = 0
        route_endpoints: list[GraphNode] = []
        ambiguity: dict[str, Any] = {}
        # Nodes whose longer name contains an unmatched target: a hint, never the answer.
        closest_nodes: list[GraphNode] = []
        java_importers: dict[str, Any] = {}
        raw_config_target = pattern == "consumers_of" and "::" not in target
        external_target = _is_external_target(pattern, target)
        if pattern != "file_summary" and not raw_config_target and not external_target:
            node = store.get_node(target)
            if not node:
                # Only the path part is a path: the symbol in ``a.xsl::match=/``
                # must keep the slash that normalising would strip.
                target_path, separator, symbol = target.partition("::")
                abs_target = f"{normalize_file_path(root / target_path)}{separator}{symbol}"
                node = store.get_node(abs_target)
            if not node and pattern in ("handlers_of", "requesters_of"):
                # A route-shaped target names Endpoint nodes only. requesters_of reads the
                # outbound (client) ones too, which are what requests point at.
                matched = match_route_endpoints(
                    store, target, any_role=pattern == "requesters_of",
                )
                if matched is not None:
                    if not matched:
                        return {
                            "status": "not_found",
                            "summary": f"No endpoint matches route '{_sanitize_name(target)}'.",
                        }
                    route_endpoints = matched
                    node = matched[0]
            if not node and not file_hint and "::" in target:
                # ``path/File.java::name`` is the symbol written with its file: the
                # path is the same hint the file_hint parameter takes.
                hint_path, _, hint_symbol = target.partition("::")
                if hint_symbol and _FILE_HINT_PREFIX.search(hint_path):
                    file_hint, target = hint_path, hint_symbol
            if not node:
                exact_candidates: list[GraphNode] = []
                qualified_tail_candidates = []
                if "." in target:
                    # Nested type paths are exact indexed tails but also look
                    # Java-shaped; recognize the exact node before the Java
                    # FQN guard, without changing bare-name disambiguation.
                    qualified_tail_candidates = (
                        store.search_nodes_by_qualified_tail(
                            target, limit=_MAX_DOTTED_TARGET_CANDIDATES,
                        )
                    )
                java_candidates = _java_fqn_candidates(store, target)
                if java_candidates:
                    # Established behavior: a Java-shaped target that has real
                    # Java matches resolves against Java, and the unfiltered
                    # tail lookup never gets to displace it.
                    candidates = java_candidates
                elif qualified_tail_candidates:
                    # No Java match. An exact qualified-tail hit is a structural
                    # match on the whole symbol path, not the fuzzy global-name
                    # fallback the Java guard exists to block, so it is safe to
                    # use here. This is what makes C# nested paths such as
                    # ``Details.QueryHandler.Handle`` addressable (#934); they
                    # are Java-FQN-shaped and have no Java candidates.
                    candidates = qualified_tail_candidates
                elif java_candidates is not None:
                    # Java-shaped with no safe match: do not fall back to a
                    # fuzzy search. A namespaced Ruby or C# method is an exact
                    # match on the type and method, so it is still safe.
                    candidates = _namespaced_member_candidates(store, target)
                else:
                    exact_candidates, same_name_tests = _exact_name_candidates(
                        store, root, target,
                    )
                    candidates = exact_candidates
                    if not candidates:
                        candidates, closest_nodes = _sole_fuzzy_match(
                            store, target, _MAX_BARE_TARGET_CANDIDATES,
                        )
                if (
                    pattern in ("inheritors_of", "publishers_of", "listeners_of")
                    and "::" not in target
                ):
                    # A class and its constructor share one name; for these patterns the
                    # type is what was asked about, so the constructor is not a rival.
                    exact_type_candidates = [
                        candidate
                        for candidate in candidates
                        if candidate.name == target
                        and candidate.kind
                        in {"Class", "Interface", "Type", "Struct", "Enum", "Trait"}
                    ]
                    if exact_type_candidates:
                        candidates = exact_type_candidates
                # A Scala class or trait and its companion object are one target.
                collapsed = collapse_companion_twins(candidates)
                twins_collapsed = len(candidates) - len(collapsed)
                candidates = collapsed
                hint_narrowed = False
                hint_matched = True
                if file_hint and len(candidates) > 1:
                    # A hint only ever decides when it leaves exactly one candidate.
                    needle = file_hint.replace("\\", "/").lower()
                    hinted = [
                        c for c in candidates
                        if needle in normalize_file_path(c.file_path).lower()
                    ]
                    if len(hinted) == 1:
                        candidates = hinted
                    elif hinted and pattern == "callers_of" and not strict:
                        # callers_of: the best match must lie in the hinted files.
                        candidates = hinted
                        hint_narrowed = True
                    elif not hinted and pattern == "callers_of" and not strict:
                        hint_matched = False
                if len(candidates) == 1:
                    node = candidates[0]
                    target = node.qualified_name
                elif len(candidates) > 1:
                    # Count the population the candidates were drawn from, not
                    # the truncated slice, so candidates_truncated stays honest
                    # when more than _MAX_DOTTED_TARGET_CANDIDATES nodes match.
                    if java_candidates:
                        candidate_count = len(candidates)
                    elif qualified_tail_candidates:
                        candidate_count = max(
                            store.count_nodes_by_qualified_tail(target) - twins_collapsed,
                            len(candidates),
                        )
                    elif java_candidates is not None:
                        candidate_count = len(candidates)
                    elif exact_candidates:
                        candidate_count = len(candidates)
                        candidates = candidates[:_MAX_BARE_TARGET_CANDIDATES]
                    else:
                        candidate_count = max(
                            store.count_search_nodes(target) - twins_collapsed,
                            len(candidates),
                        )
                    if hint_narrowed:
                        candidate_count = len(candidates)
                    if not strict and pattern in AUTO_RESOLVE_PATTERNS:
                        best = resolve_best(
                            store, candidates, target, pattern, root,
                            candidate_count, file_hint,
                        )
                        if best is not None:
                            node, ambiguity = best
                            target = node.qualified_name
                            if file_hint and pattern == "callers_of":
                                ambiguity["file_hint"] = _sanitize_name(file_hint)
                                ambiguity["file_hint_matched"] = hint_matched
                    ranked = (
                        [] if node else _rank_disambiguation_candidates(candidates, target, root)
                    )
                    why_ambiguous = "" if node else _ambiguity_reason(
                        candidates, target, pattern, strict, file_hint,
                    )
                    if node is None and minimal:
                        # Names only, once: the agent needs one of these to
                        # re-run the query, not a full row for each.
                        shortlist = [
                            {key: row[key] for key in ("qualified_name", "kind")}
                            for row in ranked[:response_limit]
                        ]
                        truncated = candidate_count > len(shortlist)
                        caller_fields: dict[str, Any] = {}
                        summary_text = (
                            f"'{target}' matches {candidate_count} node(s). "
                            "Re-run with a qualified_name from candidates."
                        )
                        if pattern == "callers_of":
                            counts = _direct_caller_counts(store, candidates)
                            caller_fields["total_direct_callers"] = sum(counts.values())
                            caller_fields.update(_ambiguous_candidate_counts(
                                candidate_count, counts, ranked,
                            ))
                            summary_text = _ambiguous_callers_summary(
                                target, candidate_count, counts, ranked, why_ambiguous,
                                relative_to=root,
                            )
                        return {
                            "status": "ambiguous",
                            "ambiguous_because": why_ambiguous,
                            "summary": summary_text,
                            **caller_fields,
                            "candidates": shortlist,
                            "candidate_count": candidate_count,
                            "candidates_truncated": truncated,
                            "hint": (
                                "Use a qualified_name from candidates as the "
                                "target parameter."
                                + (
                                    " detail_level='standard' lists more."
                                    if truncated
                                    else ""
                                )
                            ),
                        }
                    if node is None:
                        caller_fields = {}
                        summary_text = (
                            f"'{target}' matches {candidate_count} node(s). "
                            "Re-run with a qualified_name from disambiguation."
                        )
                        if pattern == "callers_of":
                            counts = _direct_caller_counts(store, candidates)
                            for ranked_row in ranked:
                                ranked_row["direct_callers"] = counts.get(
                                    str(ranked_row.get("qualified_name")), 0,
                                )
                            caller_fields["total_direct_callers"] = sum(counts.values())
                            caller_fields.update(_ambiguous_candidate_counts(
                                candidate_count, counts, ranked,
                            ))
                            summary_text = _ambiguous_callers_summary(
                                target, candidate_count, counts, ranked, why_ambiguous,
                            )
                        return {
                            "status": "ambiguous",
                            "ambiguous_because": why_ambiguous,
                            "summary": summary_text,
                            **caller_fields,
                            # Preserve the established key while adding the clearer
                            # agent-facing name introduced by #458.
                            "candidates": ranked,
                            "disambiguation": ranked,
                            "candidate_count": candidate_count,
                            "candidates_truncated": candidate_count > len(candidates),
                            "hint": (
                                "Use a qualified_name from disambiguation as the "
                                "target parameter."
                            ),
                        }

        if (
            not node
            and pattern in ("publishers_of", "listeners_of")
            and not external_target
            and "::" not in target
        ):
            # A bare exchange name (``api.e.topic.vertical``) or an event type written in
            # full (``com.acme.OrderPlaced``): both are edge ends, never nodes, so after
            # the symbol search found nothing read the name as the end of an edge.
            for channel in (EXCHANGE_PREFIX + target, _EVENT_PREFIX + target):
                if store._conn.execute(
                    "SELECT 1 FROM edges WHERE target_qualified = ? LIMIT 1", (channel,),
                ).fetchone():
                    target, external_target = channel, True
                    break

        if not node and pattern not in ("consumers_of", "file_summary") and not external_target:
            # This branch, not the empty-result path below, is where an
            # unresolved target actually lands for most patterns, so the
            # not-indexed marker has to be attached here too.
            unresolved: dict[str, Any] = {
                "status": "not_found",
                "summary": f"No node found matching '{target}'.",
                "hint": _NOT_FOUND_HINT,
            }
            if closest_nodes:
                unresolved["closest"] = [
                    _sanitize_name(_selectable_qualified_name(close, root))
                    for close in closest_nodes
                ]
                unresolved["summary"] += (
                    " No node has that name; 'closest' is the one node whose text mentions it."
                )
            unresolved_note = empty_query_confidence(store, root, pattern, target, None)
            if unresolved_note:
                unresolved["confidence"] = unresolved_note
            return unresolved

        qn = node.qualified_name if node else target
        # A Scala class or trait answers together with its companion object: the pair is
        # two nodes in the index and one type to the reader.
        twins = companion_twins(store, node)
        twin_qns = [qn, *(twin.qualified_name for twin in twins)]
        if routing_key is not None and not qn.startswith(EXCHANGE_PREFIX):
            raise ValueError(
                "routing_key applies only to publishers_of and listeners_of on an AMQP "
                f"exchange target ({EXCHANGE_PREFIX}<exchange>)"
            )

        if pattern == "callers_of":
            # Sources reached through the qualified target. A source found
            # here is proven, so the bare-name fallback below must not also
            # claim it; repeated calls from one source stay separate rows.
            seen_sources: set[str] = set()
            for e in (e for one in twin_qns for e in store.iter_edges_by_target(one)):
                if e.kind == "CALLS":
                    caller = lookup_node(e.source_qualified)
                    if caller:
                        seen_sources.add(e.source_qualified)
                        add_call_site(
                            e.source_qualified, node_to_dict(caller), e,
                            certain=True,
                        )
            # Fallback: CALLS edges store unqualified target names
            # (e.g. "generateTestCode") while qn is fully qualified
            # (e.g. "file.ts::generateTestCode"). Search by plain name too.
            if node:
                cpp_overload_count = (
                    store.count_nodes_by_name(
                        node.name,
                        language="cpp",
                        kinds=("Function", "Test"),
                    )
                    if node.language == "cpp"
                    else 0
                )
                for e in store.iter_edges_by_target_name(
                    node.name,
                    language=node.language or None,
                ):
                    # A C++ overload set deliberately keeps the target bare.
                    # Its candidates support disambiguation, but do not prove
                    # that any one exact overload was called.
                    if (
                        "ambiguous_targets" in e.extra
                        or "unresolved_targets" in e.extra
                        or (node.language == "cpp" and e.extra.get("receiver"))
                    ):
                        continue
                    if cpp_overload_count > 1:
                        continue
                    # A bare target plus a matching name is not evidence that
                    # this node was called: `some_dict.get(...)` writes the
                    # target `get`. Where the parser recorded what the
                    # receiver is, hold the fallback to the same rule the
                    # endpoint resolver applies. See: #997
                    if not store.receiver_evidence_admits(e.extra, node):
                        continue
                    if e.source_qualified in seen_sources:
                        continue
                    caller = lookup_node(e.source_qualified)
                    if caller:
                        add_call_site(
                            e.source_qualified, node_to_dict(caller), e,
                            certain=False,
                        )

        elif pattern == "references_to":
            seen_reference_sources: set[str] = set()
            for e in (e for one in twin_qns for e in store.iter_edges_by_target(one)):
                if e.kind != "REFERENCES":
                    continue
                source = lookup_node(e.source_qualified)
                if source:
                    seen_reference_sources.add(e.source_qualified)
                    add_call_site(
                        e.source_qualified, node_to_dict(source), e, certain=True,
                    )
            # Fallback: a module that imports the symbol through a specifier
            # the parser cannot resolve (npm workspace alias, tsconfig path
            # mapping) stores the REFERENCES target as a bare name rather than
            # "<file>::<Symbol>". Without this pass those dependents are
            # dropped silently, which reads as proof of absence. Only merge
            # when the bare name identifies exactly one node, so a name shared
            # by two symbols is never attributed to both. A Scala companion pair is
            # one symbol.
            if node and store.count_nodes_by_name(node.name) == 1 + len(twins):
                for e in store.iter_edges_by_target_name(
                    node.name,
                    kind="REFERENCES",
                    language=node.language or None,
                ):
                    if (
                        "ambiguous_targets" in e.extra
                        or e.source_qualified in seen_reference_sources
                        or not store.receiver_evidence_admits(e.extra, node)
                    ):
                        continue
                    source = lookup_node(e.source_qualified)
                    if source:
                        add_call_site(
                            e.source_qualified, node_to_dict(source), e,
                            certain=False,
                        )

        elif pattern == "callees_of":
            # The candidate list for an unresolved target is the same list at
            # every call site, so it is spelled out once per target.
            described_targets: set[str] = set()
            for e in (e for one in twin_qns for e in store.iter_edges_by_source(one)):
                if e.kind != "CALLS":
                    continue
                callee = lookup_node(e.target_qualified)
                if callee:
                    add_call_site(
                        e.target_qualified, node_to_dict(callee), e, certain=True,
                    )
                elif (
                    isinstance(e.extra.get("ambiguous_targets"), list)
                    or isinstance(e.extra.get("unresolved_targets"), list)
                    or "::" not in e.target_qualified
                    or (node is not None and node.language == "cpp")
                ):
                    unresolved = (
                        e.extra.get("ambiguous_targets")
                        or e.extra.get("unresolved_targets")
                    )
                    result: dict[str, Any] = {
                        "kind": "Function",
                        "name": e.target_qualified,
                        "qualified_name": e.target_qualified,
                    }
                    first_sighting = e.target_qualified not in described_targets
                    described_targets.add(e.target_qualified)
                    if isinstance(unresolved, list) and first_sighting:
                        candidate_resolution = (
                            "ambiguous"
                            if e.extra.get("ambiguous_targets")
                            else "unresolved"
                        )
                        result["resolution"] = candidate_resolution
                        result["candidates"] = [
                            _sanitize_name(candidate)
                            for candidate in unresolved[:20]
                            if isinstance(candidate, str)
                        ]
                        candidate_count = e.extra.get(
                            f"{candidate_resolution}_target_count",
                        )
                        if not isinstance(candidate_count, int):
                            candidate_count = len(unresolved)
                        result["candidate_count"] = candidate_count
                        result["candidates_truncated"] = bool(
                            e.extra.get(
                                f"{candidate_resolution}_targets_truncated",
                            )
                            or candidate_count > len(result["candidates"])
                        )
                    add_call_site(
                        e.target_qualified, result, e, certain=False,
                    )

        elif pattern == "imports_of":
            for e in store.iter_edges_by_source(qn):
                if e.kind == "IMPORTS_FROM":
                    row: dict[str, Any] = {"import_target": e.target_qualified}
                    scope = e.extra.get(IMPORT_SCOPE_KEY)
                    if scope:
                        # The target is a directory, not a file: say so
                        # rather than let a reader take it for a path that
                        # should have a node.
                        row["import_target_kind"] = scope
                    add_result(row, e)

        elif pattern == "importers_of":
            # Find edges where target matches this file.
            # Use resolve() to canonicalize the path, matching how
            # _resolve_module_to_file stores edge targets.
            abs_target = (
                target if external_target
                else str((root / target).resolve()) if node is None
                else node.file_path
            )
            seen_importers: set[str] = set()
            java_file = not external_target and abs_target.endswith(".java")
            for e in store.iter_edges_by_target(abs_target):
                if e.kind == "IMPORTS_FROM":
                    if e.source_qualified in seen_importers:
                        continue
                    seen_importers.add(e.source_qualified)
                    file_row = {"importer": e.source_qualified, "file": e.file_path}
                    if java_file:
                        file_row["import_level"] = "class"
                    add_result(file_row, e)
            # A Go import names a package and a Ruby ``require_all`` names a
            # tree, so those edges target a DIRECTORY. One edge per import
            # rather than one per file in the package is what keeps the graph
            # linear in imports; expanding the directory here is the other
            # half of that trade. See IMPORT_SCOPE_KEY in constants.py.
            for directory, scopes in (
                () if external_target else import_scope_ancestors(abs_target)
            ):
                for e in store.iter_edges_by_target(directory):
                    if e.kind != "IMPORTS_FROM":
                        continue
                    if e.extra.get(IMPORT_SCOPE_KEY) not in scopes:
                        continue
                    if e.source_qualified in seen_importers:
                        continue
                    seen_importers.add(e.source_qualified)
                    add_result({
                        "importer": e.source_qualified,
                        "file": e.file_path,
                        "via_package": directory,
                    }, e)
            # Java imports are by class, not by file. The build binds an import to
            # the file when it can; what it could not bind (another source root, a
            # nested or static member import) and `pkg.*` wildcards keep the dotted
            # name. Read those by the classes the file declares, and say they are
            # class-level. A row found by the file path is class-level too: the
            # import named a class of this file.
            if java_file:
                java_rows, java_classes = java_class_importers(store, abs_target)
                if java_classes:
                    java_importers = {
                        "level": "class", "classes": java_classes[:10],
                        "classes_total": len(java_classes),
                        "note": "Java imports are by class; rows are the importers of the "
                                "classes this file declares (import_level: class, or "
                                "package_wildcard for 'pkg.*').",
                    }
                for java_edge, level, imported in java_rows:
                    if java_edge.source_qualified in seen_importers:
                        continue
                    seen_importers.add(java_edge.source_qualified)
                    add_result({
                        "importer": java_edge.source_qualified,
                        "file": java_edge.file_path,
                        "import_level": level,
                        "imported": _sanitize_name(imported),
                    }, java_edge)
            # C# fallback: `using X.Y;` directives produce IMPORTS_FROM edges
            # whose target is the raw namespace string, not a file path, so
            # the path lookup above misses them. Resolve the target file's
            # declared namespace(s) and also search edges by namespace.
            # See: #310
            if node is not None and node.language == "csharp":
                declared_ns: list[str] = []
                for n in store.iter_nodes_by_file(node.file_path):
                    if n.kind == "File":
                        declared_ns = list(
                            n.extra.get("csharp_namespaces", []) or []
                        )
                        break
                for ns in declared_ns:
                    for e in store.iter_edges_by_target(ns):
                        if e.kind != "IMPORTS_FROM":
                            continue
                        if e.source_qualified in seen_importers:
                            continue
                        seen_importers.add(e.source_qualified)
                        add_result({
                            "importer": e.source_qualified,
                            "file": e.file_path,
                        }, e)

        elif pattern == "children_of":
            machines: list[GraphNode] = []
            for e in (e for one in twin_qns for e in store.iter_edges_by_source(one)):
                if e.kind == "CONTAINS":
                    child = store.get_node(e.target_qualified)
                    if child:
                        if node.kind == "File" and node.language == "asl":
                            machines.append(child)
                        else:
                            add_result(node_to_dict(child))
            if machines:
                # A state machine file holds one machine, and the machine holds the
                # states: answer with the states, nested ones included.
                machines.sort(key=lambda m: m.line_start or 0)
                if len(machines) == 1:
                    states = _asl_states_of(store, machines[0])
                    for state in states:
                        add_result(node_to_dict(state))
                    children_note = (
                        f"{len(states)} state(s) of machine '{_sanitize_name(machines[0].name)}'; "
                        f"children_of on '{_sanitize_name(machines[0].qualified_name)}' "
                        "lists its top-level states only."
                    )
                else:
                    for machine in machines:
                        row = node_to_dict(machine)
                        row["state_count"] = len(_asl_states_of(store, machine))
                        add_result(row)
                    children_note = (
                        f"{len(machines)} state machines in this file: run children_of "
                        "on a machine's qualified_name to list its states."
                    )

        elif pattern == "tests_for":
            # Keep the normal sanitized node response while adding the
            # direct/indirect marker returned by the bounded store lookup.
            seen: set[str] = set()
            for match in (m for one in twin_qns for m in store.get_transitive_tests(one)):
                test_qn = match.get("qualified_name")
                if not isinstance(test_qn, str) or test_qn in seen:
                    continue
                test = store.get_node(test_qn)
                if test:
                    result = node_to_dict(test)
                    result["indirect"] = bool(match.get("indirect", False))
                    if result["indirect"]:
                        result["hops"] = match.get("hops")
                        if match.get("route") == "callee":
                            # It tests something this node calls, which says
                            # the node runs tested code, not that it is
                            # tested. Labelled so it is not read as coverage.
                            result["inferred_by"] = "callee_test"
                            via = store.get_node(str(match.get("via")))
                            if via:
                                result["via"] = _sanitize_name(via.name)
                    add_result(result)
                    seen.add(test_qn)
            # A PHP test may reach this through the container, as in
            # ``app(Service::class)->run()``, with a call the graph could not
            # pin to one class. Name it, labelled, so the answer says the link
            # is a guess (#850).
            for test_qn in store.get_ambiguous_call_tests(qn):
                test = store.get_node(test_qn)
                if test is None or test_qn in seen or not test.is_test:
                    continue
                result = node_to_dict(test)
                result["indirect"] = False
                result["inferred_by"] = "ambiguous_call"
                add_result(result)
                seen.add(test_qn)
            # A test does not have to be a Test node: a Scala suite body, a spec
            # written at file level and a test script are the File node of a test
            # file. A bound call from one is a test of the target, named with its
            # call site and labelled, since the graph did not parse it as a test.
            for caller, sites in _test_file_callers(store, root, node, qn, seen):
                result = node_to_dict(caller)
                result["indirect"] = False
                result["inferred_by"] = "test_file_caller"
                _attach_call_site(result, sites[0])
                if len(sites) > 1:
                    result["call_site_count"] = len(sites)
                add_result(result)
                seen.add(caller.qualified_name)
            # Also search by naming convention
            name = node.name if node else target
            cpp_overload_set = bool(
                node
                and node.language == "cpp"
                and store.count_nodes_by_name(
                    node.name,
                    language="cpp",
                    kinds=("Function", "Test"),
                ) > 1
            )
            test_nodes = []
            if not cpp_overload_set:
                test_nodes = store.search_nodes(f"test_{name}", limit=10)
                test_nodes += store.search_nodes(f"Test{name}", limit=10)
                # Java, Kotlin and Ruby name a test class after the class it
                # tests, with the word last. The search also hits every method of
                # such a class, and a method called ``Query`` says nothing about
                # a struct called ``QueryTest``, so this holds for classes alone.
                if node and node.kind == "Class":
                    for suffix in ("Test", "Tests", "IT", "Spec"):
                        test_nodes += [
                            t for t in store.search_nodes(f"{name}{suffix}", limit=10)
                            if t.name == f"{name}{suffix}" and t.kind == "Class"
                        ]
            for t in test_nodes:
                if (
                    t.qualified_name not in seen
                    and t.is_test
                    and _test_is_named_after(t, name)
                ):
                    result = node_to_dict(t)
                    result["indirect"] = False
                    result["inferred_by"] = "naming_convention"
                    add_result(result)
                    seen.add(t.qualified_name)

        elif pattern == "inheritors_of":
            bound_children: set[str] = set()
            for e in (e for one in twin_qns for e in store.iter_edges_by_target(one)):
                if e.kind in ("INHERITS", "IMPLEMENTS"):
                    child = store.get_node(e.source_qualified)
                    if child:
                        bound_children.add(child.qualified_name)
                        add_result(node_to_dict(child), e)
            # Fallback: INHERITS/IMPLEMENTS edges store unqualified base names
            # (e.g. "Animal") while qn is fully qualified
            # (e.g. "sample.dart::Animal"). Search by plain name too. See: #87
            # Java and Scala edges name the class node where the file says
            # which class is meant; the ones left bare beside those are
            # subtypes nothing ties to this class, so they carry the caveat.
            if node and (not bound_children or node.language in ("java", "scala")):
                # Ambiguity is measured on the indexed name alone: several
                # declarations answer to this bare base name. Which one it
                # binds to is #943's work — file namespaces and imports cannot
                # prove it — so caveat the matches instead of guessing.
                languages = (
                    _compatible_edge_languages(node.language) if node.language else (None,)
                )
                ambiguous_base = sum(
                    store.count_nodes_by_name(node.name, language=language, kinds=("Class", "Type"))
                    for language in languages
                ) > 1 + len(twins)
                for kind in ("INHERITS", "IMPLEMENTS"):
                    for e in store.iter_edges_by_target_name(
                        node.name, kind=kind, language=node.language or None,
                    ):
                        child = store.get_node(e.source_qualified)
                        if child and child.qualified_name not in bound_children:
                            child_result = node_to_dict(child)
                            if ambiguous_base or bound_children:
                                child_result["inferred_by"] = "bare_name"
                            add_result(child_result, e)

        elif pattern in ("next_states_of", "previous_states_of"):
            # A Step Functions state and the states it hands over to, or the
            # states that hand over to it. Only TRANSITIONS_TO edges count.
            forward = pattern == "next_states_of"
            edges = (
                store.get_edges_by_source(qn) if forward else store.get_edges_by_target(qn)
            )
            seen_states: set[str] = set()
            # A Choice rule's test is not in the graph (definitions are indexed value-free);
            # it is read from the file, and only while the file is the one that was indexed.
            conditions_by_file: dict[str, dict[tuple[int, int], str | None] | None] = {}

            def rule_condition(edge: Any) -> tuple[str | None, str | None]:
                """``(test, reason)`` for a ``choice`` edge: one of the two is ``None``."""
                return _choice_condition(store, root, conditions_by_file, edge)

            conditions_by_state: dict[str, list[str]] = {}
            for edge in edges:
                if edge.kind != "TRANSITIONS_TO":
                    continue
                text, _reason = rule_condition(edge)
                if text:
                    state_key = edge.target_qualified if forward else edge.source_qualified
                    kept = conditions_by_state.setdefault(state_key, [])
                    if text not in kept and len(kept) < 5:
                        kept.append(text)
            for edge in edges:
                if edge.kind != "TRANSITIONS_TO":
                    continue
                other_qn = edge.target_qualified if forward else edge.source_qualified
                # A Choice rule and its Default can name the same state.
                if other_qn in seen_states:
                    continue
                seen_states.add(other_qn)
                other = store.get_node(other_qn)
                before = len(edges_out)
                if other:
                    add_result(node_to_dict(other), edge)
                else:
                    edges_out.append(edge_to_dict(edge))
                if len(edges_out) > before:
                    # Carry only the transition fields the parser lists.
                    for key in ("via", "index", "error_equals", "default"):
                        if key in edge.extra:
                            edges_out[-1][key] = edge.extra[key]
                    own, reason = rule_condition(edge)
                    if own:
                        edges_out[-1]["condition"] = own
                    elif reason:
                        edges_out[-1]["condition_unavailable"] = reason
                    rules = conditions_by_state.get(other_qn, [])
                    if rules and (len(rules) > 1 or not own):
                        edges_out[-1]["conditions"] = rules

        elif pattern == "triggers_of":
            for edge in store.get_edges_by_source(qn):
                if edge.kind != "TRIGGERS":
                    continue
                triggered = store.get_node(edge.target_qualified)
                if triggered:
                    add_result(node_to_dict(triggered), edge)
                else:
                    edges_out.append(edge_to_dict(edge))

        elif pattern == "triggered_by":
            for edge in store.get_edges_by_target(qn):
                if edge.kind != "TRIGGERS":
                    continue
                trigger = store.get_node(edge.source_qualified)
                if trigger:
                    add_result(node_to_dict(trigger), edge)
                else:
                    edges_out.append(edge_to_dict(edge))

        elif pattern in ("publishers_of", "listeners_of"):
            edge_kinds = PUBLISH_KINDS if pattern == "publishers_of" else ("HANDLES",)
            amqp_channel = qn.startswith(EXCHANGE_PREFIX)
            # A Java event class is reached through the node, but its edges end at
            # ``event::<package>.<Class>``, so both ends are read.
            ends = [qn]
            event_end = _spring_event_end(node)
            if event_end and event_end != qn:
                ends.append(event_end)
            for end in ends:
                for edge in store.get_edges_by_target(end):
                    if edge.kind not in edge_kinds:
                        continue
                    amqp_fields: dict[str, Any] = {}
                    if amqp_channel:
                        amqp_fields = _amqp_edge_fields(edge)
                        if routing_key is not None:
                            # The listener's binding key is the pattern; for publishers_of
                            # the key asked for is the binding key and the publisher's is
                            # the subject.
                            if pattern == "listeners_of":
                                how = link_kind(edge.extra.get("binding_key"), routing_key)
                            else:
                                how = link_kind(routing_key, edge.extra.get("routing_key"))
                            if how is None:
                                continue
                            amqp_fields["matched_via"] = how
                    source = store.get_node(edge.source_qualified)
                    if source:
                        add_result(
                            _attach_call_site({**node_to_dict(source), **amqp_fields}, edge),
                            edge,
                        )
                    else:
                        edges_out.append({**edge_to_dict(edge), **amqp_fields})

        elif pattern == "advises":
            for edge in store.get_edges_by_source(qn):
                if edge.kind != "CALLS" or not edge.extra.get("aop_resolved"):
                    continue
                target_node = store.get_node(edge.target_qualified)
                if target_node:
                    add_result(node_to_dict(target_node), edge)
                else:
                    edges_out.append(edge_to_dict(edge))

        elif pattern == "advised_by":
            for edge in store.get_edges_by_target(qn):
                if edge.kind != "CALLS" or not edge.extra.get("aop_resolved"):
                    continue
                advice_node = store.get_node(edge.source_qualified)
                if advice_node:
                    add_result(node_to_dict(advice_node), edge)
                else:
                    edges_out.append(edge_to_dict(edge))

        elif pattern == "handlers_of":
            seen_handlers: set[str] = set()
            for endpoint_node in route_endpoints or [None]:
                served = endpoint_node.qualified_name if endpoint_node else qn
                for edge in store.get_edges_by_target(served):
                    if edge.kind != "HANDLES":
                        continue
                    handler = store.get_node(edge.source_qualified)
                    if handler:
                        key = f"{edge.source_qualified}|{served}"
                        if key in seen_handlers:
                            continue
                        seen_handlers.add(key)
                        row_out = node_to_dict(handler)
                        if endpoint_node is not None:
                            row_out["endpoint"] = endpoint_label(endpoint_node)
                        add_result(row_out, edge)
                    else:
                        edges_out.append(edge_to_dict(edge))
            if total_results == 0 and node is not None and node.kind != "Endpoint":
                # The target is a handler, not an endpoint: answer with the
                # endpoints it serves, as a reader who named it expects.
                for edge in store.get_edges_by_source(qn):
                    if edge.kind != "HANDLES":
                        continue
                    endpoint = store.get_node(edge.target_qualified)
                    if endpoint and endpoint.kind == "Endpoint":
                        add_result(node_to_dict(endpoint), edge)
                        handler_as_target = True

        elif pattern == "endpoints_for":
            for edge in store.get_edges_by_source(qn):
                if edge.kind != "HANDLES":
                    continue
                endpoint = store.get_node(edge.target_qualified)
                if endpoint and endpoint.kind == "Endpoint":
                    add_result(node_to_dict(endpoint), edge)
                elif endpoint is None:
                    edges_out.append(edge_to_dict(edge))

        elif pattern == "requests_of":
            for edge in store.get_edges_by_source(qn):
                if edge.kind != SPRING_FEIGN_EDGE_KIND:
                    continue
                endpoint = store.get_node(edge.target_qualified)
                if endpoint and endpoint.kind == "Endpoint":
                    add_result(node_to_dict(endpoint), edge)
                elif endpoint is None:
                    edges_out.append(edge_to_dict(edge))

        elif pattern == "requesters_of":
            seen_requesters: set[str] = set()
            for endpoint_node in route_endpoints or [None]:
                requested = endpoint_node.qualified_name if endpoint_node else qn
                for edge in store.get_edges_by_target(requested):
                    if edge.kind != SPRING_FEIGN_EDGE_KIND:
                        continue
                    if route_endpoints:
                        key = f"{edge.source_qualified}|{requested}"
                        if key in seen_requesters:
                            continue
                        seen_requesters.add(key)
                    requester = store.get_node(edge.source_qualified)
                    if requester:
                        row_out = node_to_dict(requester)
                        if endpoint_node is not None and len(route_endpoints) > 1:
                            row_out["endpoint"] = endpoint_label(endpoint_node)
                        add_result(row_out, edge)
                    else:
                        edges_out.append(edge_to_dict(edge))

        elif pattern == "consumers_of":
            raw_key = node.name if node else target.removeprefix("config:")
            raw_key = raw_key.removesuffix(".*")
            key = normalize_spring_config_key(raw_key)
            seen_config_sources: set[str] = set()
            for edge in store.get_config_consumers(key):
                consumer = store.get_node(edge.source_qualified)
                if consumer and consumer.qualified_name not in seen_config_sources:
                    add_result(node_to_dict(consumer), edge)
                    seen_config_sources.add(consumer.qualified_name)
                elif consumer is None:
                    edges_out.append(edge_to_dict(edge))

        elif pattern == "file_summary":
            graph_paths = _resolve_graph_file_paths(store, root, [target])
            for graph_path in graph_paths:
                for n in store.iter_nodes_by_file(graph_path):
                    row_out = node_to_dict(n)
                    if n.kind == "ConfigProperty":
                        row_out.update(config_value_fields(n.name, n.extra))
                    add_result(row_out)

        resolution_split: dict[str, int] | None = None
        distinct_nodes = 0
        if pattern in _CALL_SITE_PATTERNS:
            resolution_split = {RESOLUTION_DIRECT: 0, RESOLUTION_UNRESOLVED: 0}
            distinct_keys: set[str] = set()
            for key, row, _edge in call_sites:
                distinct_keys.add(key)
                bucket = (
                    RESOLUTION_UNRESOLVED
                    if row.get("target_resolution") == RESOLUTION_UNRESOLVED
                    else RESOLUTION_DIRECT
                )
                resolution_split[bucket] += 1
            distinct_nodes = len(distinct_keys)
            for row, edge in _interleave_call_sites(call_sites):
                add_result(row, edge)

        page = _window_page(
            results, total_results, page_offset, response_limit, response_limit,
            cursor, page_scope, page_stamp,
        )
        results_omitted = max(0, total_results - len(results))
        if pattern in _CALL_SITE_PATTERNS:
            summary = (
                f"Found {total_results} call site(s) across {distinct_nodes} "
                f"node(s) for {pattern}('{target}')"
            )
        else:
            summary = (
                f"Found {total_results} result(s) "
                f"for {pattern}('{target}')"
            )
        if page_offset:
            summary += (
                f" — showing {page_offset + 1}-{page_offset + len(results)}"
                if results else f" — none shown (offset {page_offset})"
            ) + f", {results_omitted} omitted"
        elif results_omitted:
            summary += f" — showing {len(results)}, {results_omitted} omitted"
        # The same three facts as the fields: how many rows exist, how many are here, and
        # that a cursor reads the rest.
        row_fields = page_row_fields(len(results), total_results, page_offset, page.next_cursor)
        summary += page_row_sentence(len(results), total_results, page_offset, page.next_cursor)
        paging_hint: str | None = None
        if size_state["cut"]:
            summary += (
                f" (page cut at about {_MAX_CALLEES_PAGE_CHARS} characters; "
                "max_results sets a page size without that cap)"
            )
        if results_omitted and page.next_cursor is not None:
            paging_hint = (
                f"{results_omitted} more row(s): pass cursor=<next_cursor> for the next page "
                "or a larger max_results"
                + (
                    f" (minimal mode shows {_MINIMAL_DEFAULT_ROWS} unless max_results is given)"
                    if capped_by_default else ""
                )
            )
        hidden_total = hidden_sites["unresolved"]
        if hidden_total:
            why = f"{hidden_total} name-matched call site(s) hidden" + (
                " by default" if resolution_defaulted else ""
            )
            if hidden_sites["well_known"]:
                why += f", {hidden_sites['well_known']} JDK/stream/builtin names among them"
            summary += f" ({why}; pass resolution='all' to see them)"
        if routing_key is not None:
            summary += f" linked to routing key '{_sanitize_name(routing_key)}'"
        if same_name_tests:
            summary += f" — skipped {same_name_tests} same-named test symbol(s)"
        if pattern == "tests_for" and inferred_results:
            # Say it where it is read first: a guessed test link is not a
            # traced one, and an agent should not report it as coverage.
            summary += f"; {inferred_results} of them guesses (see inferred_by)"
        if pattern == "tests_for":
            tests_inferred = inferred_results
            tests_direct = total_results - inferred_results
            summary += f" ({tests_direct} direct, {tests_inferred} inferred)"

        # A zero here is the dangerous direction: agents read it as "none
        # exist" and either conclude wrongly or fall back to grepping the
        # repository. One capped sentence prevents both. The same field tells
        # a reader when part of a non-empty answer is only name matches, unless
        # they filtered by resolution and so already know.
        confidence: str | None = None
        if total_results == 0 and hidden_total:
            confidence = (
                f"0 shown, but {hidden_total} name-matched call site(s) were hidden, so "
                "this is not 'no calls': pass resolution='all' to see them"
            )
        elif total_results == 0:
            confidence = empty_query_confidence(store, root, pattern, target, node)
        elif handler_as_target:
            confidence = (
                f"'{_sanitize_name(node.name if node else target)}' is a handler, not an "
                "endpoint: handlers_of takes an endpoint, so these rows are the endpoints "
                "it serves (what endpoints_for returns)"
            )
        elif resolution == RESOLUTION_ALL:
            confidence = guessed_calls_confidence(resolution_split)

        if detail_level == "minimal":
            result_fields: tuple[str, ...] = ("name", "kind", "file_path", "indirect")
            if pattern in ("inheritors_of", "tests_for"):
                # Present only on the rows that are guesses, so a traced row
                # pays nothing for it.
                result_fields += ("inferred_by",)
            if pattern == "tests_for":
                # Only indirect rows carry the length of the route and, for a
                # callee's test, the callee.
                result_fields += ("hops", "via")
            if pattern in _CALL_SITE_PATTERNS:
                # The line is what turns a name into a location, and it costs
                # one integer. ``target_resolution`` appears only on the rows
                # that are guesses, so certain rows pay nothing for it.
                result_fields += ("call_site", "target_resolution")
            if pattern == "imports_of":
                result_fields += ("import_target", "import_target_kind")
            elif pattern == "importers_of":
                result_fields += ("importer", "file", "import_level")
            if pattern in ("handlers_of", "requesters_of"):
                result_fields += ("endpoint",)
            if pattern in ("publishers_of", "listeners_of"):
                result_fields += (
                    "matched_via", "routing_key", "binding_key", "queue", "call_site",
                )
            minimal_results = [
                {
                    k: r[k]
                    for k in result_fields
                    if k in r
                }
                # A row none of the shared fields describe is kept whole, so a
                # pattern with its own row shape never comes back as ``{}``.
                or r
                for r in results
            ]
            minimal_response: dict[str, Any] = {
                "status": "ok",
                "pattern": pattern,
                "target": target,
                "description": _QUERY_PATTERNS[pattern],
                "summary": summary,
                "result_count": total_results,
                "results_omitted": results_omitted,
                "results": minimal_results,
                **page.fields(),
                **row_fields,
            }
            if pattern == "callees_of":
                # The same totals the standard reply carries: a minimal page cut at 5 rows
                # must say so without making the caller compare counts.
                minimal_response["results_total"] = total_results
                minimal_response["results_truncated"] = results_omitted > 0
                # No ``size_capped`` here by design: ``size_budget`` is None at "minimal"
                # (the page is already 5 rows), so ``size_state["cut"]`` can never be set.
            if pattern in ("next_states_of", "previous_states_of"):
                # The names alone say which states, not how they are reached: keep the
                # branch's kind, test and line, without the ids, confidence and long paths.
                minimal_response["edges"] = [
                    _compact_state_edge(e, pattern == "next_states_of") for e in edges_out
                ]
            if pattern == "tests_for":
                minimal_response["tests_direct"] = tests_direct
                minimal_response["tests_inferred"] = tests_inferred
            if twins:
                minimal_response["companion_objects"] = [
                    _sanitize_name(twin.qualified_name) for twin in twins
                ]
            if resolution_split is not None:
                minimal_response["distinct_nodes"] = distinct_nodes
                minimal_response["resolution_split"] = resolution_split
            if hidden_total:
                minimal_response["hidden_call_sites"] = dict(hidden_sites)
            if paging_hint:
                minimal_response["paging_hint"] = paging_hint
            if confidence:
                minimal_response["confidence"] = confidence
            _attach_resolution_notes(
                minimal_response, ambiguity, route_endpoints, java_importers,
            )
            if children_note:
                minimal_response["note"] = children_note
            return minimal_response

        response: dict[str, Any] = {
            "status": "ok",
            "pattern": pattern,
            "target": target,
            "description": _QUERY_PATTERNS[pattern],
            "summary": summary,
            "result_count": total_results,
            "results_omitted": results_omitted,
            "results": results,
            "edges": edges_out,
            **page.fields(),
            **row_fields,
        }
        if pattern == "callees_of":
            response["results_total"] = total_results
            response["results_truncated"] = results_omitted > 0
            response["edges_total"] = total_results
            response["edges_truncated"] = results_omitted > 0
            if size_state["cut"]:
                response["size_capped"] = True
        if pattern == "tests_for":
            response["tests_direct"] = tests_direct
            response["tests_inferred"] = tests_inferred
        if twins:
            # The Scala companion object(s) read together with the class or trait.
            response["companion_objects"] = [
                _sanitize_name(twin.qualified_name) for twin in twins
            ]
        if resolution_split is not None:
            response["distinct_nodes"] = distinct_nodes
            response["resolution_split"] = resolution_split
        if hidden_total:
            response["hidden_call_sites"] = dict(hidden_sites)
        if paging_hint:
            response["paging_hint"] = paging_hint
        if confidence:
            response["confidence"] = confidence
        _attach_resolution_notes(response, ambiguity, route_endpoints, java_importers)
        if children_note:
            response["note"] = children_note
        return response
    finally:
        store.close()


def _has_stored_embeddings(db_path: Path) -> bool:
    """Whether the graph file holds at least one vector, asked without writing to it.

    ``True`` also when the question cannot be answered (no file yet, an unreadable one),
    so the caller keeps the writable open it always made.
    """
    try:
        if not db_path.is_file():
            return True
        sidecar = any(
            db_path.with_name(db_path.name + suffix).exists() for suffix in ("-wal", "-shm")
        )
        uri = f"{db_path.resolve().as_uri()}?mode=ro" + ("" if sidecar else "&immutable=1")
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'embeddings'",
            ).fetchone() is None:
                return False
            return conn.execute("SELECT 1 FROM embeddings LIMIT 1").fetchone() is not None
        finally:
            conn.close()
    except (OSError, ValueError, sqlite3.Error):
        return True


def _open_search_store(repo_root: str | None) -> tuple[GraphStore, Path]:
    """Open the graph for a search: read-only unless the vector table needs a write.

    The same checks as ``_get_store``. A graph a read-only open cannot serve (an older
    schema, which needs a migration) is opened the usual, writable way.
    """
    from ..incremental import assert_graph_serves_root

    root = _resolve_root(repo_root)
    probe_path = get_db_path(root, read_only=True)
    # Stored vectors in the current table shape are read through a read-only connection
    # (``vector_read``); only a table that still needs its migration, or a file that cannot
    # be probed, keeps the writable open.
    if _has_stored_embeddings(probe_path) and not vectors_readable_as_stored(probe_path):
        return _get_store(repo_root)
    try:
        store = GraphStore(probe_path, read_only=True)
    except GraphStoreError:
        return _get_store(repo_root)
    try:
        if not _graph_has_file_under_root(store, root):
            assert_graph_serves_root(root, store)
    except BaseException:
        store.close()
        raise
    return store, root


# ---------------------------------------------------------------------------
# Tool 5: semantic_search_nodes
# ---------------------------------------------------------------------------


class _SourceBudget:
    """Hands out source snippets until a shared line budget runs out.

    One budget is shared by the hits and by any neighbours expanded from
    them, so a response cannot grow without bound no matter how many edges a
    hot symbol has. Files are read once and reused.
    """

    def __init__(
        self, root: Path, total: int, per_node: int, followed: set[str] | None = None,
    ) -> None:
        self._root = root
        self._followed = followed or set()
        self._left = total
        self._chars_left = _MAX_SEARCH_SOURCE_CHARS
        self._per_node = per_node
        self._files: dict[str, list[str]] = {}
        self.omitted = 0

    @property
    def exhausted(self) -> bool:
        return self._left <= 0 or self._chars_left <= 0

    def _lines(self, raw_path: str) -> list[str]:
        lines = self._files.get(raw_path)
        if lines is not None:
            return lines
        path = Path(raw_path)
        if not path.is_absolute():
            path = self._root / path
        try:
            # The graph stores paths it parsed from inside the repo, but a
            # stale row must never be able to read outside it. A file behind
            # a followed symlinked folder is read through its in-repo path.
            if not path_within_repo(self._root, path, self._followed):
                raise ValueError("outside the repository")
            text = path.read_text(encoding="utf-8", errors="replace")
            # Notebook nodes are numbered in the parser's joined-up code cells,
            # so slicing the file by those numbers returns the wrong text.
            if path.suffix.lower() == ".ipynb" or (
                text.split("\n", 1)[0] == "# Databricks notebook source"
            ):
                lines = []
            else:
                # Not splitlines(): it also breaks on form feeds and U+2028,
                # which the parser does not count, so later lines would shift.
                lines = text.split("\n")
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            logger.warning(
                "Could not read %s for a source snippet: %s", raw_path, exc,
            )
            lines = []
        self._files[raw_path] = lines
        return lines

    def attach(
        self, target: dict[str, Any], raw_path: Any, start: Any, end: Any,
    ) -> bool:
        """Attach ``source`` to *target*; return whether anything was added."""
        if not raw_path or not start or not end or end < start:
            return False
        if self.exhausted:
            self.omitted += 1
            return False
        lines = self._lines(raw_path)
        if not lines:
            return False
        span = min(end - start + 1, self._per_node, self._left)
        if span <= 0:
            self.omitted += 1
            return False
        snippet = lines[start - 1:start - 1 + span]
        if not snippet:
            return False
        text = "\n".join(snippet)
        char_cap = min(_MAX_SEARCH_SOURCE_CHARS_PER_NODE, self._chars_left)
        cut = len(text) > char_cap
        if cut:
            text = text[:char_cap]
        target["source"] = text
        target["source_lines"] = [start, start + text.count("\n")]
        if cut or end - start + 1 > len(snippet):
            target["source_truncated"] = True
        self._left -= len(snippet)
        self._chars_left -= len(text)
        return True


def _neighbor_entry(node: GraphNode) -> dict[str, Any]:
    return {
        "name": _sanitize_name(node.name),
        "qualified_name": _sanitize_name(node.qualified_name),
        "kind": node.kind,
        "file_path": node.file_path,
        "line_start": node.line_start,
        "line_end": node.line_end,
    }


def _stored_qualified_name(store: GraphStore, hit: dict[str, Any]) -> str | None:
    """Return the name edges are keyed on; a hit's own may be cut for display."""
    qname = hit.get("qualified_name")
    if not qname or len(qname) < _SANITIZED_NAME_MAX:
        return qname
    for node in store.get_nodes_by_file(hit.get("file_path") or ""):
        if (
            node.line_start == hit.get("line_start")
            and _sanitize_name(node.qualified_name) == qname
        ):
            return node.qualified_name
    return qname


def _attach_neighbors(
    results: list[dict[str, Any]],
    store: GraphStore,
    budget: _SourceBudget,
) -> None:
    """Attach each top hit's direct callers and callees, with their source.

    A question about how a symbol works is usually answered by the symbol
    plus what calls it and what it calls, so returning those here is what
    stops the caller opening the same files by hand.
    """
    for hit in results[:_MAX_EXPANDED_HITS]:
        qname = _stored_qualified_name(store, hit)
        if not qname:
            continue
        try:
            incoming = store.get_edges_by_target(qname)
            outgoing = store.get_edges_by_source(qname)
        except Exception as exc:  # noqa: BLE001 - a bad row must not fail search
            logger.warning("Neighbour lookup failed for %s: %s", qname, exc)
            continue

        for key, edges, attr in (
            ("callers", incoming, "source_qualified"),
            ("callees", outgoing, "target_qualified"),
        ):
            seen: set[str] = set()
            entries: list[dict[str, Any]] = []
            for edge in edges:
                if edge.kind != "CALLS":
                    continue
                if len(entries) >= _MAX_NEIGHBORS_PER_HIT:
                    break
                if budget.exhausted:
                    # A hot symbol can have thousands of edges; stop looking
                    # them up once nothing more can be returned.
                    budget.omitted += 1
                    break
                other = getattr(edge, attr, None)
                if not other or other in seen or other == qname:
                    continue
                seen.add(other)
                node = store.get_node(other)
                if node is None:
                    continue
                entry = _neighbor_entry(node)
                if budget.attach(
                    entry, node.file_path, node.line_start, node.line_end,
                ):
                    entries.append(entry)
            if entries:
                hit[key] = entries


def semantic_search_nodes(
    query: str,
    kind: str | None = None,
    limit: int = 20,
    repo_root: str | None = None,
    context_files: list[str] | None = None,
    model: str | None = None,
    provider: str | None = None,
    detail_level: str = "standard",
    include_source: bool = False,
    expand_neighbors: bool = False,
    max_source_lines: int = _MAX_SEARCH_SOURCE_LINES_PER_NODE,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Search for nodes by name, keyword, or semantic similarity.

    Uses hybrid search (FTS5 BM25 + vector embeddings merged via Reciprocal
    Rank Fusion) as the primary search path, with graceful fallback to
    keyword matching.

    Args:
        query: Search string to match against node names and qualified names.
        kind: Optional filter by node kind (File, Class, Function, Type, Test).
        limit: Maximum results to return (default: 20, at most 100, or 5
            with detail_level "minimal").
        repo_root: Repository root path. Auto-detected if omitted.
        context_files: Optional list of file paths. Nodes in these files
            receive a relevance boost.
        detail_level: "standard" (full output) or "minimal" (summary only).
        include_source: Attach the source of each hit, so the caller can
            answer from the response instead of opening the files itself.
            Off by default: it costs tokens, and a caller that only wants
            locations should not pay for them.
        expand_neighbors: With include_source, also return the direct callers
            and callees of the top hits, each with their own source. This is
            what lets a caller answer "how does X work" from one response
            instead of opening those files itself.
        max_source_lines: Per-node snippet cap when include_source is set.
            The response is additionally capped in total.
        cursor: ``next_cursor`` from the previous reply, to read the next page of
            the ranking. Search ranks a window three times ``limit`` rows long
            and the window sets the ranking, so paging reads that window and the
            page size must stay the same. A cursor is refused if the query, kind,
            ``context_files``, model, provider, limit or graph differ, or if the
            ranking itself has changed (for example embeddings were added).

    Returns:
        Ranked list of matching nodes. ``total`` and ``result_count`` count the
        matches that were ranked, ``results_omitted`` those not on this page, and
        ``total_is_lower_bound`` says there may be more than were ranked.
        ``next_cursor`` is present when ranked rows remain, and a page after the
        first adds ``offset``.
    """
    _validate_positive_int(limit, "limit")
    shown_limit = min(
        limit,
        _MAX_SEARCH_RESULTS_MINIMAL if detail_level == "minimal"
        else _MAX_SEARCH_RESULTS_STANDARD,
    )
    window = shown_limit * _SEARCH_WINDOW_FACTOR

    # A writable open lets the vector side create its table, and its close checkpoints
    # frames left in the WAL: either moves the graph's file state and so drops every
    # cache keyed on it. A search writes nothing, so open read-only: with no vector
    # stored it is the keyword search it would have been, and stored vectors are read
    # through a read-only connection (the query is embedded in memory).
    store, root = _open_search_store(repo_root)
    try:
        mode_out: list[str] = []
        with reading_vectors_only():
            ranked = hybrid_search(
                store, query, kind=kind, limit=window, context_files=context_files,
                model=model, provider=provider, _out_mode=mode_out, repo_root=root,
            )
        # The window decides the ranking (boosts reorder what it holds), and the
        # vector side can change without the graph changing, so the cursor is
        # tied to the window size and to the ranked order itself.
        page = paginate(
            ranked, shown_limit, shown_limit, cursor,
            scope=make_scope(
                "semantic_search_nodes_tool", query=query, kind=kind, window=window,
                context_files=sorted(context_files) if context_files else None,
                model=model, provider=provider,
            ),
            stamp=graph_stamp(
                store, mode_out[0] if mode_out else "keyword",
                [row["qualified_name"] for row in ranked],
            ),
        )
        results, total, truncated = page.items, page.total, page.truncated
        lower_bound = total >= window
        bounds: dict[str, Any] = {
            "result_count": total,
            "total": total,
            "truncated": truncated,
            "results_omitted": total - len(results),
            **page.fields(),
        }
        if lower_bound:
            bounds["total_is_lower_bound"] = True

        search_mode = mode_out[0] if mode_out else "keyword"

        if detail_level != "minimal":
            for hit in results:
                if hit.get("kind") == "ConfigProperty":
                    config_node = store.get_node(hit["qualified_name"])
                    if config_node is not None:
                        hit.update(config_value_fields(config_node.name, config_node.extra))

        source_omitted = 0
        if include_source and results and detail_level != "minimal":
            per_node = min(
                max(int(max_source_lines), 1),
                _MAX_SEARCH_SOURCE_LINES_PER_NODE,
            )
            budget = _SourceBudget(
                root,
                _MAX_EXPANDED_SOURCE_LINES if expand_neighbors
                else _MAX_SEARCH_SOURCE_LINES,
                per_node,
                followed_files(store),
            )
            # Expansion was asked for, so lower-ranked hits must not spend the
            # budget before the top hits' callers and callees get any of it.
            top = results[:_MAX_EXPANDED_HITS] if expand_neighbors else results
            for hit in top:
                budget.attach(
                    hit, hit.get("file_path"),
                    hit.get("line_start"), hit.get("line_end"),
                )
            if expand_neighbors:
                _attach_neighbors(results, store, budget)
            for hit in results[len(top):]:
                budget.attach(
                    hit, hit.get("file_path"),
                    hit.get("line_start"), hit.get("line_end"),
                )
            source_omitted = budget.omitted

        total_text = f"{total}+" if lower_bound else str(total)
        summary = f"Found {total_text} node(s) matching '{query}'" + (
            f" (kind={kind})" if kind else ""
        ) + shown_range(page)

        # Zero hits can mean "no such symbol" or "never indexed"/"stale index";
        # only the marker distinguishes them.
        confidence = (
            empty_search_confidence(store, root, query) if not results else None
        )

        if detail_level == "minimal":
            minimal_results = [
                {
                    k: r[k]
                    for k in ("name", "kind", "file_path", "score")
                    if k in r
                }
                for r in results
            ]
            minimal_response: dict[str, Any] = {
                "status": "ok",
                "query": query,
                "search_mode": search_mode,
                "summary": summary,
                "results": minimal_results,
                **bounds,
            }
            if confidence:
                minimal_response["confidence"] = confidence
            return minimal_response

        result: dict[str, object] = {
            "status": "ok",
            "query": query,
            "search_mode": search_mode,
            "summary": summary,
            "results": results,
            **bounds,
        }
        if source_omitted:
            result["source_omitted"] = source_omitted
        if confidence:
            result["confidence"] = confidence
        result["_hints"] = generate_hints(
            "semantic_search_nodes_tool", result, get_session()
        )
        return result
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Tool 6: list_graph_stats
# ---------------------------------------------------------------------------


_MAX_EXTENSIONS_SEEN = 10


def _empty_graph_reason(root: Path, last_updated: str | None) -> dict[str, Any] | None:
    """Why a graph holds 0 files, from the files Git tracks, or ``None`` when Git cannot say.

    "0 files" reads as a broken index. Most often the repository simply holds no file of
    a type the parser reads (data, documents, binaries): say so and list the extensions
    seen. When it does hold such files, say how many, since then the graph is what is
    missing. One ``git ls-files``; nothing is read or written.
    """
    try:
        listed = subprocess.run(  # nosec B603 B607 - fixed argv, no shell
            ["git", "ls-files", "-z", "--", "."], capture_output=True, cwd=str(root),
            timeout=GIT_TIMEOUT, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if listed.returncode != 0:
        return None
    files = [os.fsdecode(record) for record in listed.stdout.split(b"\0") if record]
    seen: dict[str, int] = {}
    parsed = 0
    parsed_seen: dict[str, int] = {}
    for name in files:
        suffix = Path(name).suffix.lower() or "(no extension)"
        seen[suffix] = seen.get(suffix, 0) + 1
        if suffix in EXTENSION_TO_LANGUAGE or is_dockerfile_name(Path(name).name):
            parsed += 1
            parsed_seen[suffix] = parsed_seen.get(suffix, 0) + 1

    def top(counts: dict[str, int]) -> dict[str, int]:
        ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        return {_sanitize_name(key): count for key, count in ranked[:_MAX_EXTENSIONS_SEEN]}

    def spelled(counts: dict[str, int]) -> str:
        shown = ", ".join(f"{key} {count}" for key, count in top(counts).items())
        more = len(counts) - min(len(counts), _MAX_EXTENSIONS_SEEN)
        return shown + (f" (+{more} more)" if more else "")

    out: dict[str, Any] = {"tracked_files": len(files), "extensions_seen": top(seen)}
    if not files:
        out["empty_reason"] = "Git tracks no file under this root, so there is nothing to index"
    elif not parsed:
        out["empty_reason"] = (
            f"none of the {len(files)} tracked file(s) is of a type the parser reads "
            f"(extensions seen: {spelled(seen)}), so an empty graph is the correct result"
        )
    else:
        state = (
            "the graph has never been built" if not last_updated
            else "the last build indexed none of them (ignore rules, or a failed build)"
        )
        out["empty_reason"] = (
            f"{parsed} of {len(files)} tracked file(s) are of a parsed type "
            f"({spelled(parsed_seen)}) but {state}; run `code-review-graph build`"
        )
    return out


def list_graph_stats(repo_root: str | None = None) -> dict[str, Any]:
    """Get aggregate statistics about the knowledge graph.

    Args:
        repo_root: Repository root path. Auto-detected if omitted.

    Returns:
        Total nodes, edges, breakdown by kind, languages, and last update time.
    """
    # Counting is a read. A writable open checkpoints frames left in the WAL when it
    # closes, which moves the file state every cache is keyed on, so the graph is opened
    # read-only whenever the vector table is already there to count. Without the table
    # the writable open stays: it creates the (empty) table, as it always has.
    if vector_table_ready(get_db_path(_resolve_root(repo_root), read_only=True)):
        store, root = _open_search_store(repo_root)
    else:
        store, root = _get_store(repo_root)
    try:
        def compute() -> tuple[Any, dict[str, int]]:
            return store.get_stats(), store.count_calls_by_classification()

        # Group-by scans of every node and edge (and a JSON scan of the CALLS edges): once per
        # graph state, on an in-memory copy. Embeddings are read live below.
        stats, calls_by_resolution = cached_on_snapshot(store, "graph_stats", (), compute)

        summary_parts = [
            f"Graph statistics for {root.name}:",
            f"  Files: {stats.files_count}",
            f"  Total nodes: {stats.total_nodes}",
            f"  Total edges: {stats.total_edges}",
            f"  Languages: {', '.join(stats.languages) if stats.languages else 'none'}",
            f"  Last updated: {stats.last_updated or 'never'}",
            "(counts by kind: nodes_by_kind and edges_by_kind)",
        ]

        # CALLS is the largest edge kind and the one a reader trusts most, so
        # say up front how much of it is bound to a node and how much is a
        # bare name the query layer can only match by name.
        summary_parts.append("")
        summary_parts.append(
            "CALLS by target resolution: "
            f"{calls_by_resolution['direct']} direct, "
            f"{calls_by_resolution['unresolved']} unresolved, "
            f"{calls_by_resolution['external']} external (builtins and "
            "third-party code, never in the repository)"
        )

        # Add embedding info if available
        emb_store = (
            ReadOnlyEmbeddingStore(store.db_path) if store.read_only
            else EmbeddingStore(get_db_path(root))
        )
        try:
            emb_count = emb_store.count()
            summary_parts.append("")
            summary_parts.append(f"Embeddings: {emb_count} nodes embedded")
            if not emb_store.available:
                summary_parts.append(
                    "  (install sentence-transformers for semantic search)"
                )
        finally:
            emb_store.close()

        empty = _empty_graph_reason(root, stats.last_updated) if not stats.files_count else None
        if empty:
            summary_parts.insert(2, f"  Why 0 files: {empty['empty_reason']}")

        return {
            "status": "ok",
            **(empty or {}),
            "summary": "\n".join(summary_parts),
            "total_nodes": stats.total_nodes,
            "total_edges": stats.total_edges,
            "nodes_by_kind": stats.nodes_by_kind,
            "edges_by_kind": stats.edges_by_kind,
            "calls_by_resolution": calls_by_resolution,
            "languages": stats.languages,
            "files_count": stats.files_count,
            "last_updated": stats.last_updated,
            "embeddings_count": emb_count,
        }
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Tool 9: find_large_functions
# ---------------------------------------------------------------------------


#: What ``find_large_functions`` ranks when ``kind`` is not given: callables only. A File
#: node is its file's size and a Class node that spans its file repeats it, so listing them
#: by default fills the top of the list with the same file twice.
_LARGE_DEFAULT_KINDS = ("Function",)
_LARGE_KNOWN_KINDS = frozenset({
    "Function", "Class", "File", "Test", "Type", "YamlPath", "DocSection", "JsonPath",
})
#: Mock, fixture and story directories and generated or baseline files: sized by hand-written
#: data, not by logic a reviewer would split. Left out unless ``include_tests`` is true.
_NON_PRODUCTION_PATH_RE = re.compile(
    r"(^|/)(__mocks__|mocks?|msw|fixtures?|__generated__|generated)/"
    r"|(^|/)(\.?git-?hooks|\.husky)/"
    r"|\.(stories|generated|min)\.|_pb2(_grpc)?\.py$|baseline[^/]*\.sql$",
    re.IGNORECASE,
)


def _large_kinds(kind: str | None, include_tests: bool) -> tuple[str, ...]:
    """The node kinds to rank: ``kind`` (comma separated) or the callable default."""
    if kind:
        kinds = tuple(k.strip() for k in kind.split(",") if k.strip())
        if kinds:
            return kinds
    return _LARGE_DEFAULT_KINDS + (("Test",) if include_tests else ())


def _is_non_production_file(path: str, root: str | Path) -> bool:
    """Whether *path* is a test, mock, story or generated file."""
    if is_test_file(path, root):
        return True
    return bool(
        _NON_PRODUCTION_PATH_RE.search(repo_relative_path(path, root) or path)
        or is_generated_file(path, str(root))
    )


def find_large_functions(
    min_lines: int = 50,
    kind: str | None = None,
    file_path_pattern: str | None = None,
    limit: int = 50,
    repo_root: str | None = None,
    detail_level: str = "standard",
    cursor: str | None = None,
    include_tests: bool = False,
) -> dict[str, Any]:
    """Find functions, or the node kinds you name, exceeding a line-count threshold.

    Useful for identifying decomposition targets, code-quality audits,
    and enforcing size limits during code review. By default only functions and
    methods are ranked (a File node is just its file's size, and a Class that spans
    its file repeats it), and test, mock, story and generated files are left out.

    Args:
        min_lines: Minimum line count to flag (default: 50).
        kind: Override the default: one node kind or a comma separated list, e.g.
            "Class", "File" or "Function,Class". When File and Class are both
            requested, a class that spans its whole file is dropped in favour of the
            File node.
        file_path_pattern: Filter by file path substring (e.g. "components/").
        limit: Maximum results (default: 50, at most 100, or 25 with
            detail_level "minimal").
        repo_root: Repository root path. Auto-detected if omitted.
        detail_level: "standard" (full rows) or "minimal" (fewer, smaller rows, and a
            summary that does not repeat them).
        cursor: ``next_cursor`` from the previous reply, to read the next page
            (the page size is ``limit`` and may change between pages). A cursor
            is refused if ``min_lines``, ``kind``, ``file_path_pattern``,
            ``include_tests`` or the graph differ from the call that made it.
        include_tests: Also rank Test nodes and nodes in test, mock, story and
            generated files. Default: false.

    Returns:
        Oversized nodes with line counts, ordered largest first and equal sizes
        by id. ``total``, ``total_found`` and ``result_count`` are the count
        before the cut. ``next_cursor`` is present when more rows remain, and a
        page after the first adds ``offset``.
    """
    _validate_positive_int(limit, "limit")
    minimal = detail_level == "minimal"
    shown_limit = min(
        limit,
        _MAX_LARGE_FUNCTIONS_MINIMAL if minimal else _MAX_LARGE_FUNCTIONS_STANDARD,
    )
    kinds = _large_kinds(kind, include_tests)

    store, root = _get_store(repo_root)
    try:
        def compute() -> list[Any]:
            candidates = []
            for k in kinds:
                candidates.extend(store.get_nodes_by_size(
                    min_lines=min_lines, kind=k, file_path_pattern=file_path_pattern,
                    limit=-1,
                ))
            if not include_tests:
                candidates = [
                    n for n in candidates
                    if n.kind != "Test" and not n.is_test
                    and not _is_non_production_file(n.file_path, root)
                ]
            if "File" in kinds and "Class" in kinds:
                file_lines = {n.file_path: _lines(n) for n in candidates if n.kind == "File"}
                candidates = [
                    n for n in candidates
                    if not (
                        n.kind == "Class" and n.file_path in file_lines
                        and _lines(n) >= file_lines[n.file_path] - 1
                    )
                ]
            candidates.sort(key=lambda n: (-_lines(n), n.id))
            return candidates

        def _lines(n: Any) -> int:
            return n.line_end - n.line_start + 1 if n.line_start and n.line_end else 0

        # A scan of the whole nodes table; the ranked list is kept per graph state, so each
        # cursor page reads it instead of scanning again. Only the path of a node decides
        # which are test or generated files (no file is read), and ``root`` is in the key.
        candidates = cached_on_snapshot(
            store, "find_large_functions",
            (min_lines, kinds, file_path_pattern, include_tests, str(root)), compute,
        )
        total = len(candidates)

        scope = make_scope(
            "find_large_functions_tool", min_lines=min_lines, kind=kind,
            file_path_pattern=file_path_pattern, include_tests=include_tests,
        )
        stamp = graph_stamp(store)
        page = paginate(
            candidates, shown_limit, shown_limit, cursor, scope=scope, stamp=stamp,
        )

        results = []
        for n in page.items:
            d = node_to_dict(n)
            d["line_count"] = _lines(n)
            # Make file_path relative for readability
            try:
                d["relative_path"] = str(Path(n.file_path).relative_to(root))
            except ValueError:
                d["relative_path"] = n.file_path
            results.append(d)

        kind_label = ",".join(kinds)
        summary_parts = [
            f"Found {total} {kind_label} node(s) with >= {min_lines} lines"
            + (f" matching '{file_path_pattern}'" if file_path_pattern else "")
            + shown_range(page)
            + paged_sentence(page)
            + (":" if not minimal else "; see results."),
        ]
        if not minimal:
            for r in results[:10]:
                summary_parts.append(
                    f"  {r['line_count']:>4} lines | {r['kind']:>8} | "
                    f"{r['name']} ({r['relative_path']}:{r['line_start']})"
                )
            if len(results) > 10:
                summary_parts.append(f"  ... and {len(results) - 10} more")

        if minimal:
            results = [
                {
                    key: row[key]
                    for key in ("name", "kind", "relative_path", "line_start", "line_count")
                    if key in row
                }
                for row in results
            ]

        return {
            "status": "ok",
            "summary": "\n".join(summary_parts),
            "total_found": total,
            "total": total,
            "result_count": total,
            "results_omitted": total - len(results),
            "truncated": page.truncated,
            "min_lines": min_lines,
            "kind": kind_label,
            "include_tests": include_tests,
            "results": results,
            **page.fields(),
            **paged_fields(page),
        }
    finally:
        store.close()


# -------------------------------------------------------------------
# traverse_graph: free-form BFS / DFS traversal
# -------------------------------------------------------------------


def traverse_graph_func(
    query: str,
    mode: str = "bfs",
    depth: int = 3,
    token_budget: int = 2000,
    repo_root: str | None = None,
    cursor: str | None = None,
) -> dict[str, Any]:
    """BFS/DFS traversal from best-matching node.

    Args:
        query: Search string to find the starting node.
        mode: "bfs" (breadth-first) or "dfs" (depth-first).
        depth: Max traversal depth (1-6). Default: 3.
        token_budget: Approximate token limit for results, at most 10,000. The
            walk stops when it runs out, so a small budget does little work and
            ``truncated`` means there was more.
        repo_root: Repository root path.
        cursor: ``next_cursor`` from the previous reply. The walk is the same, in
            the same order; the cursor skips the nodes already returned and the
            budget applies to the page. ``next_cursor`` is present exactly when
            ``truncated`` is true and the page held a node (a budget too small
            for one node returns none). A cursor is refused if the query, mode,
            depth, start node or graph differ from the call that made it.
    """
    _validate_positive_int(token_budget, "token_budget")
    token_budget = min(token_budget, _MAX_TRAVERSAL_TOKEN_BUDGET)

    store, root = _get_store(repo_root)
    try:
        result_ids: list[int] = []
        search_mode: list[str] = []
        results = hybrid_search(
            store, query, limit=1, _out_ids=result_ids, _out_mode=search_mode,
        )
        # Search cuts a long qualified name, so find the node by its id.
        start = store.get_node_by_id(result_ids[0]) if result_ids else None
        if not results or start is None:
            return {
                "error": f"No node matching '{query}'",
                "nodes": [],
            }

        start_qn = start.qualified_name
        depth = max(1, min(depth, 6))
        # The start node is the search's answer, which the graph alone does not
        # fix (the vector side can change), so it belongs to the query.
        scope = make_scope(
            "traverse_graph_tool", query=query, mode=mode, depth=depth, start=start_qn,
        )
        stamp = graph_stamp(store)
        offset = _cursor_offset(cursor, scope, stamp)
        listed = 0

        # BFS / DFS traversal
        visited: dict[str, int] = {}  # qn -> depth
        queue: list[tuple[str, int]] = [
            (start_qn, 0),
        ]
        traversal: list[dict] = []
        approx_tokens = 0

        while queue:
            if mode == "bfs":
                current_qn, cur_depth = queue.pop(0)
            else:
                current_qn, cur_depth = queue.pop()

            # DFS can reach a node late by a long path first. Reaching it again
            # by a shorter one must still expand it, or what lies past it is
            # missed, but it is only listed once.
            seen_at = visited.get(current_qn)
            if seen_at is not None and seen_at <= cur_depth:
                continue
            if cur_depth > depth:
                continue

            visited[current_qn] = cur_depth
            node = store.get_node(current_qn)
            if not node:
                continue

            if seen_at is None:
                listed += 1
            if seen_at is None and listed > offset:
                entry = {
                    "name": _sanitize_name(node.name),
                    "qualified_name": node.qualified_name,
                    "kind": node.kind,
                    "file": node.file_path,
                    "depth": cur_depth,
                }
                approx_tokens += len(str(entry)) // 4
                if approx_tokens > token_budget:
                    break

                traversal.append(entry)

            # Get neighbours
            out_edges = store.get_edges_by_source(
                current_qn
            )
            in_edges = store.get_edges_by_target(
                current_qn
            )
            next_depth = cur_depth + 1
            for e in out_edges:
                tgt = e.target_qualified
                if visited.get(tgt, next_depth + 1) > next_depth:
                    queue.append((tgt, next_depth))
            for e in in_edges:
                src = e.source_qualified
                if visited.get(src, next_depth + 1) > next_depth:
                    queue.append((src, next_depth))

        if offset and listed <= offset:
            raise CursorError(
                "cursor points past the end of the list; call again without a cursor "
                "to start over"
            )
        # The walk has no known length: a cut one has at least the node that did
        # not fit. A budget that fits no node cannot advance, so it gets no cursor.
        more = approx_tokens > token_budget and bool(traversal)
        page = _window_page(
            traversal, offset + len(traversal) + (1 if more else 0), offset,
            len(traversal), len(traversal), cursor, scope, stamp,
        )
        # A cut walk has no known length, so ``rows_total`` is null then; a walk that ended
        # on a later page knows it (the rows before this page plus this page).
        walk_total = None if more else offset + len(traversal)
        walk_rows = (len(traversal), walk_total, offset, page.next_cursor)
        return {
            "summary": (
                f"Walked {len(traversal)} node(s) from '{_sanitize_name(start_qn)}' "
                f"({mode}, max_depth {depth})" + page_row_sentence(*walk_rows)
            ),
            "start_node": _sanitize_name(start_qn),
            # The start node is a search answer; the embedding side is skipped without a
            # word when it is unavailable, so which paths picked it explains a changed walk.
            "start_found_by": search_mode[0] if search_mode else "none",
            "mode": mode,
            "max_depth": depth,
            "token_budget": token_budget,
            "nodes_visited": len(traversal),
            "traversal": traversal,
            "truncated": approx_tokens > token_budget,
            **page.fields(),
            **page_row_fields(*walk_rows),
            "next_tool_suggestions": [
                "query_graph_tool callers_of"
                " -- focused relationship query",
                "get_impact_radius_tool"
                " -- blast radius analysis",
            ],
        }
    finally:
        store.close()
