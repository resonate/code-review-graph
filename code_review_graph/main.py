"""MCP server entry point for Code Review Graph.

Run as: code-review-graph serve
Communicates via stdio (standard MCP transport), or use
``code-review-graph serve --http`` for Streamable HTTP on localhost (port 5555
by default). The HTTP transport validates ``Host`` and ``Origin`` so the loopback
endpoint cannot be driven cross-origin (e.g. via DNS rebinding); see
``code_review_graph.http_origin_guard``.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Optional

import anyio.to_thread
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.prompts import Message

from . import __version__
from . import incremental as _incremental
from .constants import MAX_IMPACT_NODES, env_int

# The graph store and incremental module load with the server anyway (the
# watch thread needs both), so only the tool and prompt modules are deferred.
from .graph import GraphStore, _sanitize_name
from .incremental import find_project_root, get_db_path, start_watch_thread
from .registry import Registry

if TYPE_CHECKING:
    from .tools import (
        apply_refactor_func,
        build_or_update_graph,
        cross_repo_requests_func,
        cross_repo_search_func,
        detect_changes_func,
        embed_graph,
        find_large_functions,
        generate_wiki_func,
        get_affected_flows_func,
        get_architecture_overview_func,
        get_bridge_nodes_func,
        get_community_func,
        get_flow,
        get_hub_nodes_func,
        get_impact_radius,
        get_knowledge_gaps_func,
        get_minimal_context,
        get_review_context,
        get_suggested_questions_func,
        get_surprising_connections_func,
        get_wiki_page_func,
        list_communities_func,
        list_flows,
        list_graph_stats,
        pr_blast_radius_func,
        query_graph,
        refactor_func,
        run_postprocess,
        semantic_search_nodes,
        traverse_graph_func,
    )

_LAZY_TOOL_NAMES = frozenset({
    "apply_refactor_func",
    "build_or_update_graph",
    "cross_repo_requests_func",
    "cross_repo_search_func",
    "detect_changes_func",
    "embed_graph",
    "find_large_functions",
    "generate_wiki_func",
    "get_affected_flows_func",
    "get_architecture_overview_func",
    "get_bridge_nodes_func",
    "get_community_func",
    "get_docs_section",
    "get_flow",
    "get_hub_nodes_func",
    "get_impact_radius",
    "get_knowledge_gaps_func",
    "get_minimal_context",
    "get_review_context",
    "get_suggested_questions_func",
    "get_surprising_connections_func",
    "get_wiki_page_func",
    "list_communities_func",
    "list_flows",
    "list_graph_stats",
    "list_repos_func",
    "query_graph",
    "refactor_func",
    "run_postprocess",
    "pr_blast_radius_func",
    "semantic_search_nodes",
    "traverse_graph_func",
    "with_provenance",
})

_LAZY_PROMPT_NAMES = frozenset({
    "architecture_map_prompt",
    "debug_issue_prompt",
    "onboard_developer_prompt",
    "pre_merge_check_prompt",
    "review_changes_prompt",
})


def _resolve_attr(name: str):
    g = globals()
    if name in g:
        return g[name]
    return __getattr__(name)


def __getattr__(name: str):
    if name == "with_provenance":
        # The cached stamp (query-only module); ``tools.with_provenance`` is the uncached one.
        from .provenance_cache import with_provenance as _cached_with_provenance
        globals()[name] = _cached_with_provenance
        return _cached_with_provenance
    if name in _LAZY_TOOL_NAMES:
        from . import tools as _tools_mod
        val = getattr(_tools_mod, name)
        globals()[name] = val
        return val
    if name in _LAZY_PROMPT_NAMES:
        from . import prompts as _prompts_mod
        val = getattr(_prompts_mod, name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

logger = logging.getLogger(__name__)

# Values a server-side validator already refuses (the same sets, so the schema only says
# early what the tool would answer anyway). ``tests/test_tool_argument_aliases.py`` pins that
# each one equals the validator's own set.
QueryPatternName = Literal[
    "callers_of", "references_to", "callees_of", "imports_of", "importers_of", "children_of",
    "tests_for", "inheritors_of", "next_states_of", "previous_states_of", "triggers_of",
    "triggered_by", "publishers_of", "listeners_of", "advises", "advised_by", "handlers_of",
    "endpoints_for", "requests_of", "requesters_of", "consumers_of", "file_summary", "path_to",
    "endpoints", "external_targets",
]
QueryResolutionName = Literal["all", "direct", "unresolved"]
ImpactResolutionName = Literal["all", "direct"]
EndpointDirectionName = Literal["inbound", "outbound", "simulator", "all"]
RefactorModeName = Literal["rename", "dead_code", "suggest"]
CrossRepoOriginName = Literal[
    "feign", "js", "terraform", "workflow", "stepfunction", "awssdk", "amqp", "trigger",
    "external", "consumers",
]
MatchModeName = Literal["fuzzy", "exact"]
HubRankByName = Literal["resolved", "total"]


def _pick(
    canonical: Any, alias: Any, alias_name: str, used: list[str],
    alias_default: Any = None, alias_wins: bool = False,
) -> Any:
    """``arg_aliases.pick``, imported when a tool runs (see ``tools/arg_aliases.py``)."""
    from .tools.arg_aliases import pick

    return pick(
        canonical, alias, alias_name=alias_name, used=used,
        alias_default=alias_default, alias_wins=alias_wins,
    )


def _extras(func: Callable[..., Any], **candidates: Any) -> dict[str, Any]:
    """Keyword arguments to forward to *func* only when the caller set them."""
    from .tools.arg_aliases import only_if_set

    return only_if_set(func, **candidates)


# Set once by ``main()`` before the server starts and only read after that, so
# concurrent HTTP requests can share them. Nothing per request is kept here.
_default_repo_root: str | None = None
#: ``serve --http --multi-repo``: every call must name a registered repo.
_multi_repo: bool = False


def _resolve_repo_root(repo_root: Optional[str]) -> Optional[str]:
    """Resolve repo_root for a tool call.

    Order of precedence:
    1. Explicit ``repo_root`` passed by the MCP client (highest).
    2. ``--repo`` CLI flag passed to ``code-review-graph serve``
       (captured in ``_default_repo_root``).
    3. None — the underlying impl will fall back to the server's cwd.

    With ``serve --http --multi-repo`` there is no fallback at all: see
    ``_registered_repo_root``.

    All MCP tools that accept ``repo_root`` should use this helper so
    ``serve --repo <X>`` applies consistently, including
    ``get_docs_section_tool``. See: #222.
    """
    if _multi_repo:
        return _registered_repo_root(repo_root)
    return repo_root if repo_root else _default_repo_root


def _registered_repo_root(repo_root: Optional[str]) -> str:
    """Return the registered repository a ``--multi-repo`` call names.

    One HTTP server shared by several repositories must never guess which one
    a call means. Falling back to ``--repo`` or the server's working directory
    answered a call from a repository the client never named (#607), so a
    missing, relative or unregistered ``repo_root`` is refused with a message
    that says what to pass instead.

    The registry is read on every call, so ``register`` and ``unregister``
    apply without a restart. This check comes on top of
    ``_validate_repo_root``, which every tool body still runs.
    """
    if not repo_root:
        raise ToolError(
            "repo_root is required. This server serves several repositories "
            "(serve --multi-repo), so every call must name one: pass the "
            "absolute path of a registered repository. list_repos_tool lists them."
        )
    candidate = Path(repo_root)
    if not candidate.is_absolute():
        raise ToolError(
            "repo_root must be an absolute path on this server, got: "
            f"{_sanitize_name(repo_root)}"
        )
    try:
        wanted = candidate.resolve()
        registered = Registry().list_repos()
    except (OSError, RuntimeError, ValueError) as exc:  # a NUL byte, a symlink loop
        raise ToolError(f"repo_root cannot be checked: {exc}") from exc

    wanted_key = os.path.normcase(str(wanted))
    for entry in registered:
        path = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(path, str) or not path:
            continue
        try:
            known = Path(path).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if os.path.normcase(str(known)) == wanted_key:
            return str(known)
    raise ToolError(
        f"repo_root is not a registered repository: {_sanitize_name(str(wanted))}. "
        "This server only serves registered repositories: run "
        "`code-review-graph register <path>` to add one, or call list_repos_tool "
        "to see them."
    )


#: Appended to the message a tool returns when ``CRG_TOOL_TIMEOUT`` cuts it
#: short. ``detect_changes_tool`` keeps its own, which names the two knobs that
#: actually bound change analysis.
#:
#: Deliberately hedged about argument names: this one message is shared by
#: every bounded tool, and several of them (``list_graph_stats_tool``,
#: ``get_architecture_overview_tool``) accept none of the three. Advice that
#: names a parameter the caller cannot pass is worse than no advice.
_TIMEOUT_HINT = (
    "Narrow the request with whichever of changed_files, max_depth or "
    "max_results this tool accepts, or increase CRG_TOOL_TIMEOUT."
)
_DETECT_CHANGES_TIMEOUT_HINT = (
    "Reduce scope with CRG_MAX_CHANGED_FUNCS / CRG_MAX_TRANSITIVE_FRONTIER, "
    "or increase CRG_TOOL_TIMEOUT."
)


async def _run_off_loop(work: Callable[[], dict]) -> dict:
    """Run *work* on a worker thread, on the same limiter FastMCP uses.

    ``anyio.to_thread.run_sync``, not ``asyncio.to_thread``, and the
    difference is not cosmetic. A plain ``def`` tool body is dispatched by
    FastMCP through anyio's default thread limiter (40 slots). Rewriting these
    tools as ``async def`` takes them off that limiter and onto
    ``asyncio.to_thread``'s default executor, which is capped at
    ``min(32, os.cpu_count() + 4)`` -- 8 slots on a 4-core Windows box. Making
    the server *more* likely to queue was the opposite of the point, so the
    offload stays on the limiter it came from.

    ``abandon_on_cancel=True`` keeps the semantics ``asyncio.wait_for`` needs:
    without it, cancelling the await blocks until the thread finishes anyway
    and the timeout below could never fire.
    """
    return await anyio.to_thread.run_sync(work, abandon_on_cancel=True)


def _log_tool_error(tool_name: str, root: str | None, result: Any) -> None:
    """Log a tool's ``status: error`` reply so a failed call shows up in the server's logs."""
    if isinstance(result, dict) and result.get("status") == "error":
        logger.warning(
            "tool error tool=%s repo_root=%r error=%r",
            tool_name, root, str(result.get("error", ""))[:500],
        )


class _StderrHandler(logging.StreamHandler):
    """A stream handler that writes to whatever ``sys.stderr`` is at the time of each record."""

    @property
    def stream(self):
        return sys.stderr

    @stream.setter
    def stream(self, value) -> None:
        pass


# ``serve`` runs the server without the CLI's ``logging.basicConfig``, so the root logger has no
# handler and level WARNING there: an INFO line of ``code_review_graph.*`` never reaches the
# container log. The timing lines and the cache warm-up lines (start, per-origin time, summary)
# are the INFO lines operators need, so those loggers carry their own stderr handler and do not
# depend on how the process configured logging. Other loggers keep their levels. (stderr, not
# stdout, so the stdio transport's protocol stream is untouched.)
class _StderrUnlessRootHandled(_StderrHandler):
    """Writes only while the root logger has no handler, so a configured process (the CLI's
    ``basicConfig``, pytest's capture) still gets each record once, through the root."""

    def emit(self, record: logging.LogRecord) -> None:
        if not logging.getLogger().handlers:
            super().emit(record)


def _own_stderr_logger(name: str, *, propagate: bool = False) -> logging.Logger:
    own = logging.getLogger(name)
    own.setLevel(logging.INFO)
    own.propagate = propagate
    if not own.handlers:
        handler = _StderrHandler() if not propagate else _StderrUnlessRootHandled()
        handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        own.addHandler(handler)
    return own


timing_logger = _own_stderr_logger("code_review_graph.timing")
warmup_logger = _own_stderr_logger("code_review_graph.cross_repo_warmup", propagate=True)


_SENSITIVE_ARG = re.compile(r"token|secret|password|key|auth|cursor", re.IGNORECASE)
_ARG_VALUE_CHARS = 40
_ARG_TOTAL_CHARS = 200


def summarize_args(args: dict[str, Any]) -> str:
    """One-token ``key=value,key=value`` summary of a tool call's arguments for the timing line.

    Scalars only (a list or dict shows as ``[n]``); each value is cut at 40 characters and the
    whole at 200; whitespace in a value becomes ``_`` so the field stays one token. A key that
    looks like a credential or a paging cursor never has its value logged: ``cursor=<set>`` when
    present, ``<redacted>`` for the others. Unset (None, empty) arguments are left out.
    """
    parts: list[str] = []
    for name, value in args.items():
        if value is None or value == "" or name.startswith("_"):
            continue
        if _SENSITIVE_ARG.search(name):
            shown = "<set>" if "cursor" in name.lower() else "<redacted>"
        elif isinstance(value, (str, int, float, bool)):
            shown = re.sub(r"\s+", "_", str(value))[:_ARG_VALUE_CHARS]
        elif isinstance(value, (list, tuple, set, dict)):
            shown = f"[{len(value)}]"
        else:
            continue
        parts.append(f"{name}={shown}")
    return ",".join(parts)[:_ARG_TOTAL_CHARS] or "-"


def _caller_args(depth: int = 2) -> str:
    """Summarise the parameters of the function *depth* frames up (the tool that called us)."""
    try:
        frame = sys._getframe(depth)
        code = frame.f_code
        names = code.co_varnames[: code.co_argcount + code.co_kwonlyargcount]
        return summarize_args({n: frame.f_locals[n] for n in names if n in frame.f_locals})
    except Exception:
        return "-"


def _log_tool_timing(
    tool_name: str, root: str | None, started: float, stages: dict[str, float], status: str,
    caches: dict[str, tuple[int, int, int]] | None = None, args: str = "-",
) -> None:
    """One ``tool timing`` line per call: queue wait, body, provenance stamp and the total.

    *started* is when the call reached the server; *stages* holds ``perf_counter`` marks the
    worker thread took (``begin``, ``work_done``, ``end``). ``queue_ms`` is the wait for a
    worker slot, so a slow call that was mostly queued shows up as that, not as slow work.
    A call over ``CRG_SLOW_TOOL_SECONDS`` (default 120) is logged at WARNING as ``slow tool``.
    *args* is ``summarize_args`` of the calling tool's parameters (new fields go last).
    *caches* is what the registered caches (``query_cache``) were asked during the call, as
    ``name:hits/misses/size``; the counters are process-wide, so overlapping calls share them.
    """
    from .query_cache import format_delta

    now = time.perf_counter()
    begin = stages.get("begin", now)
    work_done = stages.get("work_done", stages.get("end", now))
    end = stages.get("end", now)
    total = now - started
    slow = total >= env_int("CRG_SLOW_TOOL_SECONDS", 120)
    timing_logger.log(
        logging.WARNING if slow else logging.INFO,
        "%s tool=%s repo_root=%r status=%s total_ms=%d queue_ms=%d work_ms=%d provenance_ms=%d "
        "caches=%s args=%s",
        "slow tool" if slow else "tool timing", tool_name, root, status,
        total * 1000, (begin - started) * 1000, (work_done - begin) * 1000,
        (end - work_done) * 1000, format_delta(caches or {}), args,
    )


def _cache_use(before: list[dict[str, tuple[int, int, int]]]) -> dict[str, tuple[int, int, int]]:
    """What the registered caches were asked since *before* was taken (empty if never taken)."""
    from .query_cache import delta, snapshot

    return delta(before[0], snapshot()) if before else {}


async def _offload(
    tool_name: str,
    work: Callable[[], dict],
    root: str | None,
    *,
    provenance: bool = True,
    bounded: bool = True,
    timeout_hint: str = _TIMEOUT_HINT,
    deprecated: list[str] | None = None,
) -> dict:
    """Run one blocking tool body off the event loop, optionally bounded.

    Every MCP tool that reaches Git discovery, a BFS traversal, FTS, an
    embedding provider or any other multi-second work goes through here. Two
    things happen, and both matter for #262, where a tool call that is quick
    from the CLI comes back to an MCP client as error -32001:

    1. The work stays off the stdio event loop, so the server can still answer
       other requests while it runs. FastMCP's own ``run_in_thread`` default
       does this for sync tool functions today, but that is a library default
       inside a ``>=3.2.4,<4`` range, and it is not a promise this server's
       responsiveness should rest on. See #46, #136.
    2. ``CRG_TOOL_TIMEOUT``, when set above 0, bounds the call. A bounded call
       answers -- with ``status: error`` and a message naming the tool and the
       budget -- where an unbounded one just stops responding until the client
       gives up. That is the difference between a diagnosable result and
       -32001.

    Unset or 0 leaves every call unbounded, which is the historical behaviour
    and stays the default.

    Args:
        tool_name: The registered tool name, used in the timeout message.
        work: Zero-argument callable returning the tool's result dict. It runs
            on a worker thread.
        root: Resolved repository root, passed to ``with_provenance``.
        provenance: Whether to stamp the result with graph provenance. The
            stamp reads SQLite and spawns ``git rev-parse``, so it runs on the
            worker thread too, never on the event loop.
        bounded: Whether ``CRG_TOOL_TIMEOUT`` applies. **Default True, and the
            four long-running tools plus ``apply_refactor_tool`` pass False.**

            A timeout here cancels the *await*, never the thread: there is no
            way to interrupt a running parse, embed, or file rewrite from
            outside. For a read-only query that is harmless -- the abandoned
            worker computes a result nobody reads. For a tool that writes, it
            is not: ``build_or_update_graph_tool`` would report failure to the
            client while its worker kept writing ``graph.db``, and the natural
            retry would run a second concurrent update against the same
            database. ``apply_refactor_tool`` would report failure with the
            rename already applied to disk, and its retry would fail again
            with "not found or expired", leaving a modified tree and two
            errors.

            These tools were also unbounded before this helper existed, and
            ``CRG_TOOL_TIMEOUT`` is exactly what #262 tells a user to set to
            keep review calls responsive. Letting that knob quietly abort
            their builds would make the documented remedy a new bug.
        timeout_hint: Advice appended to the timeout message.
        deprecated: Names of deprecated parameter aliases the call used. The body fills it
            while it runs; the reply then carries ``deprecated_params_used``.

    A reply also carries ``_cost``: ``work_ms`` (the body's run time) and ``cache`` (``warm``
    when every registered cache ask hit, ``cold`` when one missed, ``none`` when none was asked).
    """
    started = time.perf_counter()
    call_args = _caller_args()  # before the first await, while the tool's frame is still live
    stages: dict[str, float] = {}
    outcome = ["ok"]
    cache_before: list[dict[str, tuple[int, int, int]]] = []

    def run_fn() -> Any:
        try:
            return _run_logged()
        except Exception as exc:
            outcome[0] = "raised"
            logger.error(
                "tool raised tool=%s repo_root=%r error=%r", tool_name, root, str(exc)[:500],
            )
            raise

    def _run_logged() -> Any:
        # Resolve lazy attributes inside the worker: on a cold call the import
        # pulls in _common, the parser and the grammar package, which would
        # otherwise block the event loop before the timeout even starts.
        # Module __getattr__ never serves a bare global lookup, so every lazy
        # name the tool body reads must be in globals() before it runs.
        from .query_cache import snapshot, start_ledger

        start_ledger()
        cache_before.append(snapshot())
        stages["begin"] = time.perf_counter()
        for name in getattr(getattr(work, "__code__", None), "co_names", ()):
            if name in _LAZY_TOOL_NAMES and name not in globals():
                _resolve_attr(name)
        result = work()
        stages["work_done"] = time.perf_counter()
        _log_tool_error(tool_name, root, result)
        if isinstance(result, dict) and result.get("status") == "error":
            outcome[0] = "error"
        if provenance:
            result = _resolve_attr("with_provenance")(result, root)
        from .query_cache import ledger_use
        from .tools.arg_aliases import cost_of, stamp

        result = stamp(
            result, deprecated,
            cost_of(
                stages["work_done"] - stages["begin"], _cache_use(cache_before), ledger_use(),
            ),
        )
        stages["end"] = time.perf_counter()
        return result

    tool_timeout = env_int("CRG_TOOL_TIMEOUT", 0)
    try:
        if not bounded or tool_timeout <= 0:
            return await _run_off_loop(run_fn)
        return await asyncio.wait_for(_run_off_loop(run_fn), timeout=tool_timeout)
    except asyncio.TimeoutError:
        outcome[0] = "timeout"
        message = f"{tool_name} timed out after {tool_timeout}s. {timeout_hint}"
        logger.warning(
            "tool timed out tool=%s repo_root=%r after=%ss", tool_name, root, tool_timeout,
        )
        error_response = {
            "status": "error",
            "error": message,
            "summary": message,
        }
        if not provenance:
            return error_response
        return await _run_off_loop(
            lambda: _resolve_attr("with_provenance")(error_response, root)
        )
    finally:
        _log_tool_timing(
            tool_name, root, started, stages, outcome[0], _cache_use(cache_before), call_args,
        )


# What an agent reads before it loads any of these tools: with deferred tool
# loading (Claude Code's default once many tools are installed) it sees the
# tool names and this text, nothing else, while Grep's description is always
# in context. So this text decides when the graph gets picked over text
# search. It routes by question type rather than introducing the server as a
# code-review tool, which kept agents on Grep for callers, importers and
# covering tests everywhere outside a review. Claude Code truncates server
# instructions at 2,048 characters.
SERVER_INSTRUCTIONS = (
    "Code knowledge graph of this repo (Tree-sitter AST + call / import / test edges). "
    "Use it whenever the question is about RELATIONSHIPS between pieces of code, in any "
    "phase of work - coding, debugging, planning, brainstorming, refactoring, review - "
    "not only code review:\n"
    "- who calls / references symbol X -> query_graph_tool pattern=callers_of / "
    "references_to\n"
    "- which files import module or file X -> query_graph_tool pattern=importers_of\n"
    "- which tests cover X -> query_graph_tool pattern=tests_for\n"
    "- what breaks if X changes (blast radius) -> get_impact_radius_tool\n"
    "- what a diff or branch touches -> detect_changes_tool, get_review_context_tool\n"
    "- how modules depend on each other -> get_architecture_overview_tool, "
    "list_communities_tool\n"
    "- follow an execution flow -> list_flows_tool, get_flow_tool\n"
    "Graph answers include dependents reached through re-exports and barrel files that "
    "never spell the name, which text search silently misses.\n"
    "For plain text - string literals, log messages, env var names, comments, config "
    "keys - use Grep; the graph does not index text."
)

# Added to the instructions under ``serve --http --multi-repo``, so a client
# learns before its first call that every call must name a repository.
MULTI_REPO_INSTRUCTIONS = (
    "\nThis server serves several repositories: pass repo_root, the absolute "
    "path of a registered repository, on every call. list_repos_tool lists them."
)

mcp = FastMCP(
    "code-review-graph",
    version=__version__,
    instructions=SERVER_INSTRUCTIONS,
)


@mcp.custom_route("/health", methods=["GET"])
async def health(_request: Any) -> Any:
    """Liveness probe for load balancers: 200 with a tiny body, never touching a graph.

    Served by the HTTP transport only. It needs no credentials and none of the MCP
    ``Accept`` headers, so a plain health check gets 200 instead of the 406 that
    ``GET /mcp`` answers.
    """
    from starlette.responses import JSONResponse

    return JSONResponse({"status": "ok"})


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False})
async def build_or_update_graph_tool(
    full_rebuild: bool = False,
    repo_root: Optional[str] = None,
    base: Optional[str] = None,
    postprocess: str = "full",
    recurse_submodules: Optional[bool] = None,
    embedding_provider: Optional[str] = None,
    embedding_model: Optional[str] = None,
) -> dict:
    """Build or incrementally update the code knowledge graph.

    Call this first to initialize the graph, or after making changes.
    By default performs an incremental update (only changed files).
    Set full_rebuild=True to re-parse every file.

    Only one build runs per repository at a time. When a commit hook or an
    editor-save hook is already building, this returns
    immediately with ``status="contended"``, ``skipped=true`` and the
    ``holder_pid`` that owns the work, rather than queueing a second parse of
    the same files behind it; retry once that build finishes. From a shell,
    ``code-review-graph update --wait`` blocks instead of skipping.

    Args:
        full_rebuild: If True, re-parse all files. Default: False (incremental).
        repo_root: Repository root path. Auto-detected from current directory if omitted.
        base: Git ref to diff against for incremental updates. When omitted,
            resolves automatically to the commit the graph was last built at,
            so one update catches everything since the last sync (not just the
            latest commit). Pass an explicit ref to override.
        postprocess: Post-processing level: "full" (default), "minimal" (signatures+FTS only),
                     or "none" (skip all post-processing). Use "minimal" for faster builds.
        recurse_submodules: If True, include files from git submodules.
            When None (default), falls back to CRG_RECURSE_SUBMODULES env var.
        embedding_provider: Exact provider for an explicit post-build embedding
            refresh. Must be supplied with embedding_model. Default: disabled.
            Refreshes an existing index only: on a graph with no embeddings
            the result sets embeddings_refresh_skipped; run embed_graph_tool first.
        embedding_model: Exact model for an explicit post-build embedding
            refresh. Must be supplied with embedding_provider. Default: disabled.
    """
    # The blocking full_build / incremental_update work runs on a worker
    # thread via _offload so the stdio event loop stays responsive. Without
    # it, long builds deadlocked on Windows because ProcessPoolExecutor (used
    # by parallel parsing) interacted badly with the sync handler blocking the
    # only event-loop thread. See #46, #136, #262. (Kept out of the docstring:
    # it ships to the model every session and says nothing about when to call.)
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "build_or_update_graph_tool",
        lambda: build_or_update_graph(
            full_rebuild=full_rebuild, repo_root=root, base=base,
            postprocess=postprocess, recurse_submodules=recurse_submodules,
            embedding_provider=embedding_provider,
            embedding_model=embedding_model,
        ),
        root,
        # Writes graph.db for as long as the repository takes. A timeout
        # cannot stop the worker, only stop waiting for it. See _offload.
        bounded=False,
    )


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False})
async def run_postprocess_tool(
    flows: bool = True,
    communities: bool = True,
    fts: bool = True,
    repo_root: Optional[str] = None,
    embedding_provider: Optional[str] = None,
    embedding_model: Optional[str] = None,
) -> dict:
    """Run post-processing on existing graph (flows, communities, FTS index).

    Use after building with postprocess="none" or "minimal", or to re-run
    expensive steps independently. Signatures are always computed.

    Takes the same per-repository write lock as ``build_or_update_graph_tool``.
    When a build, update or another postprocess is already running, this
    returns immediately with ``status="contended"``, ``skipped=true`` and the
    ``holder_pid``, instead of recomputing derived data for a graph that is
    still being written; retry once that write finishes.

    Args:
        flows: Run flow detection. Default: True.
        communities: Run community detection. Default: True.
        fts: Rebuild FTS index. Default: True.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        embedding_provider: Exact provider for an explicit embedding refresh.
            Must be supplied with embedding_model. Default: disabled.
            Refreshes an existing index only: on a graph with no embeddings
            the result sets embeddings_refresh_skipped; run embed_graph_tool first.
        embedding_model: Exact model for an explicit embedding refresh.
            Must be supplied with embedding_provider. Default: disabled.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "run_postprocess_tool",
        lambda: run_postprocess(
            flows=flows, communities=communities, fts=fts, repo_root=root,
            embedding_provider=embedding_provider,
            embedding_model=embedding_model,
        ),
        root,
        # Writes graph.db for as long as the repository takes. A timeout
        # cannot stop the worker, only stop waiting for it. See _offload.
        bounded=False,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_minimal_context_tool(
    task: str = "",
    changed_files: Optional[list[str]] = None,
    repo_root: Optional[str] = None,
    base: str = "HEAD~1",
    detail_level: str = "standard",
) -> dict:
    """Get ultra-compact context for any task (~100 tokens). Always call this first.

    Returns graph stats, risk score, top communities/flows, and suggested
    next tools in a single compact response. Use this as the entry point
    before any other graph tool to minimize token usage. Returns
    ``status: not_ready`` with a build suggestion when the graph is missing,
    empty, or known to have been built at a different Git commit.

    Args:
        task: What you are doing (e.g. "review PR #42", "debug login timeout").
        changed_files: Explicit list of changed files. Auto-detected if omitted.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        base: Git ref for diff comparison. Default: HEAD~1.
        detail_level: Deprecated, ignored.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_minimal_context_tool",
        lambda: get_minimal_context(
            task=task, changed_files=changed_files,
            repo_root=root, base=base, skip_discovery=_multi_repo,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_impact_radius_tool(
    changed_files: Optional[list[str]] = None,
    max_depth: int = 2,
    max_results: int = MAX_IMPACT_NODES,
    repo_root: Optional[str] = None,
    base: str = "HEAD~1",
    detail_level: str = "standard",
    resolution: ImpactResolutionName = "all",
    max_files: int = 25,
    cursor: Optional[str] = None,
    pr: Optional[int] = None,
    head: Optional[str] = None,
) -> dict:
    """Analyze the blast radius of changed files in the codebase.

    Shows which functions, classes, and files are impacted by changes.
    Auto-detects changed files from git if not specified.

    An impacted node that calls or references the changed code directly also
    carries the ``call_site`` (file and line) it does so at, and
    ``unresolved_call_sites`` counts call sites that name a changed symbol but
    were never bound to it, so an empty radius is not mistaken for proof.

    Scope: no ``pr``, ``head``, ``base`` or ``changed_files`` reviews the last commit
    (HEAD~1..HEAD). The reply has a ``scope`` object and a ``note`` on how to widen it.

    With ``pr`` or ``head`` the radius reads the first 50 files the pull request adds
    (``added_files_total``, ``added_files_skipped``); ``unmatched_files_total`` is
    ``files_not_indexed`` (not in the graph, not read) plus ``files_not_indexed_read`` (added
    files that were read). Use pr_blast_radius_tool to count every added file. A repeat of
    the same pull request at the same head is answered from a cache (``scope_fetch`` 0 in
    ``stage_ms``, ``_cost.cache`` warm).

    Args:
        changed_files: List of changed file paths (relative to repo root). Auto-detected if omitted.
        max_depth: Number of hops to traverse in the dependency graph. Default: 2.
        max_results: How many impacted nodes to traverse to. Default: the
            CRG_MAX_IMPACT_NODES setting, or 500. Each list in the response also
            has a fixed ceiling (100 nodes, 150 edges, 200 files) so the response
            size does not grow with the repository; the omitted counts report
            the rest.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        base: Git ref for auto-detecting changes. Default: HEAD~1.
        detail_level: "standard" for graph records, "minimal" for a summary,
            "compact" for ranked repo-relative file paths without node/edge records
            (it keeps ``risk`` and ``changed_node_count``).
        max_files: File display limit in compact mode (default 25). Values above 200 are
            clamped to 200. Does not reduce the traversal budget set by max_results.
        resolution: "all" (default) or "direct" to traverse only calls bound to an indexed node.
        cursor: The ``next_cursor`` of a previous reply, to read the next page of
            ``impacted_nodes`` ("standard", page size ``max_results``, at most 100)
            or ``impacted_files`` ("compact", page size ``max_files``). The other
            lists stay capped and repeat on every page. Not for "minimal".
            Omit it for the first page.
        pr: Pull request number: reads its changed files as detect_changes_tool does. base
            then names the branch it merges into. Default: none.
        head: A ref or commit to read the changed files from instead of pr. Default: none.

    Returns the impact radius; ``next_cursor`` is present when more impacted
    nodes (files, in compact) remain.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_impact_radius_tool",
        lambda: get_impact_radius(
            changed_files=changed_files, max_depth=max_depth,
            max_results=max_results,
            repo_root=root, base=base, detail_level=detail_level,
            resolution=resolution, max_files=max_files, cursor=cursor,
            **_extras(get_impact_radius, pr=pr, head=head),
        ),
        root,
    )


async def _route_across_repos(
    target: str, cursor: Optional[str], detail_level: str,
    max_results: Optional[int], limit: Optional[int] = None,
    repos: Optional[list[str]] = None,
) -> dict:
    """``handlers_of`` on a route, asked of every registered repo (no single graph's provenance).

    *repos* narrows the repos asked; it is forwarded only when set.
    """
    if cursor:
        raise ToolError("a route lookup across repos has no pages; pass repo_root for one repo")
    from .tools.registry_tools import handlers_of_route_across_repos

    used: list[str] = []
    return await _offload(
        "query_graph_tool",
        lambda: handlers_of_route_across_repos(
            target, detail_level=detail_level,
            max_results=_pick(max_results, limit, "limit", used, alias_wins=True),
            **_extras(handlers_of_route_across_repos, repos=repos or None),
        ),
        None,
        provenance=False,
        deprecated=used,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def query_graph_tool(
    pattern: QueryPatternName,
    target: str,
    repo_root: Optional[str] = None,
    detail_level: str = "standard",
    max_results: Optional[int] = None,
    resolution: Optional[QueryResolutionName] = None,
    to: Optional[str] = None,
    cursor: Optional[str] = None,
    limit: Optional[int] = None,
    file_hint: Optional[str] = None,
    direction: Optional[EndpointDirectionName] = None,
    strict: bool = False,
    routing_key: Optional[str] = None,
    hide_unresolved: bool = False,
    repos: Optional[list[str]] = None,
) -> dict:
    """Run a predefined graph query to explore code relationships.

    Available patterns:
    - callers_of: Find functions that call the target
    - references_to: Find nodes that reference the target
    - callees_of: Find functions called by the target
    - imports_of: Find what the target imports
    - importers_of: Find files that import the target. For a Java file, rows are the class-level
      importers of the classes it declares (``import_level``: class or package_wildcard)
    - children_of: Find nodes contained in a file or class
    - tests_for: Find tests for the target
    - inheritors_of: Find classes inheriting from the target
    - next_states_of: Find the Step Functions states a state hands over to
    - previous_states_of: Find the Step Functions states that hand over to a state
    - triggers_of: Find methods invoked by a scheduler or other trigger
    - triggered_by: Find schedulers or other triggers that invoke the target
    - publishers_of: Find methods that publish an event; for an AMQP exchange
      (``external:rabbitmq:<exchange>``) rows carry ``routing_key``
    - listeners_of: Find methods that listen for an event; for an AMQP exchange rows carry
      ``binding_key`` and ``queue``. ``routing_key`` links the two sides with AMQP topic
      matching (see below). Rows of both carry ``call_site`` (``line``, and ``file`` when
      it is not the row's ``file_path``), also with ``detail_level="minimal"``
    - advises: Find methods an AOP advice targets via its pointcut
    - advised_by: Find AOP advice methods that intercept the target
    - handlers_of: Find methods that handle an endpoint; the target may be a route such as
      "POST /v1/items" or "/v1/items/{id}"
    - endpoints_for: Find endpoints handled by a method
    - requests_of: Find outbound HTTP endpoints a client method requests
    - requesters_of: Find client methods that request an outbound endpoint; the target may be
      a route such as "GET /v2/items", matched against Endpoint nodes only
    - consumers_of: Find classes that consume a Spring configuration property
    - file_summary: Get all nodes in a file; a ``ConfigProperty`` row also carries ``value``,
      ``value_truncated`` and ``doc_profiles`` where present (never a secret-looking one)
    - path_to: Find how the target reaches ``to``, one row per hop
    - endpoints: List Endpoint nodes, one compact line each (method, path, owner, file:line,
      direction) plus ``direction_counts``. ``target`` is an optional substring of
      "<METHOD> <route>" (empty lists all); ``direction`` keeps inbound, outbound or simulator.
      Direction is derived at query time and ``direction_signal`` says how.
    - external_targets: List the external targets (queues, topics, buckets, tables) the code
      reaches; ``target`` is an optional prefix such as ``external:rabbitmq``

    handlers_of with a route and no repo_root asks every registered repo: this can take tens of
    seconds. Pass repo_root when you know the repo, or ``repos`` to narrow the search.

    callers_of, callees_of and references_to return one row per call site, each
    carrying the ``call_site`` (file and line) the call is written at, plus a
    ``resolution_split`` saying how many of those call sites are bound to an
    indexed node and how many are bare-name matches. When some are bare-name
    matches, ``confidence`` says so in one short sentence.

    path_to picks the route whose weakest hop is strongest. Each hop's
    ``certainty`` says how it was bound: ``direct`` to that node, ``unique_name``
    through a bare name one symbol has, or ``shared_name`` through one several
    share. ``weakest_hop`` names the hop to check first.

    Paths: result rows carry absolute ``file_path`` values, while ``resolved_to`` and
    ``alternatives`` use repo-relative paths (relative to ``repo_root``).

    Args:
        pattern: Query pattern name (see above).
        target: Node name, qualified name, or file path to query. A full name
            that one non-test symbol has resolves to it; otherwise the answer
            is "ambiguous" and lists qualified names to choose from (for callers_of the summary
            starts "AMBIGUOUS, not 'no callers'" and gives each candidate's direct callers);
            ``ambiguous_because`` says why none was chosen. A name no node has is
            ``not_found``; ``closest`` then names the one node whose text mentions it.
            ``path/File.java::name`` also works: when no node has that exact qualified name,
            the path before ``::`` is used as ``file_hint``.
        repo_root: Repository root path. Auto-detected if omitted. For handlers_of with a route
            (``POST /v1/items``) it may be omitted on a multi-repo server, or ``"*"``: every
            registered repo is asked and the reply lists ``repos_matched`` (rows carry ``repo``).
            Any other query still needs one repo. Without repo_root that route search can take
            tens of seconds; narrow it with ``repos``.
        detail_level: "standard" for full output, "minimal" for a compact summary: no
            ``edges``, and 5 rows unless ``max_results`` is given; ``size_capped`` is never set
            there (minimal has no size budget, only the row cap). Default: standard.
        max_results: Maximum results to return. Default: 100 (5 with detail_level="minimal").
            An explicit value is honoured in both modes and caps ``edges`` as well; rows beyond
            it are counted in ``results_omitted`` and read with ``next_cursor``.
        resolution: "all", "direct" for only calls bound to an indexed node, or
            "unresolved" for only the bare-name matches. Omitted: callees_of answers
            "direct" (a callee list is mostly bare-name noise: map, stream, get) and the
            reply's summary/``hidden_call_sites`` say how many name-matched call sites that
            hid; pass "all" for the old behaviour. callers_of and references_to default to "all".
        hide_unresolved: For callees_of: also hide every bare-name call site and every bare call
            to a well-known JDK, stream or builtin name. ``hidden_call_sites`` counts what was
            hidden (``unresolved``, and ``well_known`` among them); the summary says why.
        to: For path_to, the node name, qualified name, or file path to reach.
        cursor: The ``next_cursor`` of a previous reply, to read the next page of
            rows. Omit it for the first page. Not available for path_to.
        limit: Deprecated alias of max_results; wins when both are given.
        file_hint: A substring of a file path (case-insensitive). When a bare name matches
            several symbols and the hint leaves exactly one, that one is used; otherwise the
            answer is "ambiguous" as usual. ``tests_for`` replies carry ``tests_direct`` and
            ``tests_inferred`` counts.
        direction: For endpoints only: "inbound", "outbound" or "simulator". Default: all.
        strict: For callers_of, handlers_of and references_to (the patterns that answer with
            a best match; other patterns ignore it). By default a name that matches several nodes
            answers with the best match (exact name, file_hint file, kind, in-degree) plus
            ``ambiguous: true``, ``resolved_to`` and ``alternatives`` with a reason each. Set
            true to get the "ambiguous" candidates list and no rows instead.
        routing_key: For publishers_of and listeners_of on ``external:rabbitmq:<exchange>`` only.
            ``listeners_of`` takes a publisher's routing key and keeps the listeners whose
            ``binding_key`` matches it; ``publishers_of`` takes a binding key (it may hold ``*``
            or ``#``) and keeps the publishers whose ``routing_key`` matches it. Words split on
            ``.``; ``*`` is exactly one word, ``#`` zero or more. A wildcard counts only in a
            binding key that contains one, otherwise keys compare exactly; the exchange type is
            never inferred. Each row's ``matched_via`` is ``exact_key``, ``topic_pattern`` (matched
            only through a wildcard, not exact) or ``key_unknown`` (no key recorded on the edge).
            An empty result for an exchange the graph has no AMQP edges for says so in
            ``confidence``: it is not evidence about brokers.
        repos: Only for handlers_of with a route and no repo_root: aliases or folder names of the
            registered repos to ask, instead of every one. Default: all.

    Returns matching nodes and edges; ``next_cursor`` is present when more rows remain.
    """
    repos = repos or None
    if repo_root == "*" or (not repo_root and (_multi_repo or repos)):
        from .tools.query_extras import parse_route_target

        is_route = pattern == "handlers_of" and parse_route_target(target) is not None
        if is_route:
            return await _route_across_repos(
                target, cursor, detail_level, max_results, limit, repos,
            )
        if repos:
            raise ToolError(
                "repos applies only to handlers_of with a route such as 'POST /v1/items'; "
                "pass repo_root for any other query."
            )
        if repo_root == "*":
            raise ToolError(
                "repo_root='*' (every registered repo) is only supported for handlers_of "
                "with a route such as 'POST /v1/items'; pass one repo's absolute path "
                "for any other query."
            )
    if repos:
        raise ToolError("repos applies only to a route lookup across repos; omit repo_root")
    root = _resolve_repo_root(repo_root)
    used: list[str] = []
    return await _offload(
        "query_graph_tool",
        lambda: query_graph(
            pattern=pattern, target=target, repo_root=root,
            detail_level=detail_level,
            max_results=_pick(max_results, limit, "limit", used, alias_wins=True),
            resolution=resolution, to=to, cursor=cursor, file_hint=file_hint,
            direction=direction, strict=strict, routing_key=routing_key,
            hide_unresolved=hide_unresolved,
        ),
        root,
        deprecated=used,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def transitions_of_tool(
    machine: str,
    repo_root: Optional[str] = None,
    detail_level: str = "standard",
    max_results: int = 200,
    cursor: Optional[str] = None,
) -> dict:
    """Every transition of one Step Functions state machine in a single call.

    Use it instead of one ``query_graph_tool next_states_of`` call per state: it returns all
    the edges of the machine, nested Parallel and Map states included, in file order.

    Args:
        machine: A machine name, its qualified name (``<file>::<machine>``) or its
            ``*.asl.json`` definition file. A name that matches several machines answers
            ``ambiguous`` with their qualified names.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        detail_level: "standard" (default): rows ``{from, to, kind, condition?, line, errors?}``.
            "minimal": the same rows as one string each, ``"from -> to | kind | condition |
            Lline"``.
        max_results: Rows per page. Default: 200. Values above 500 are clamped to 500.
        cursor: The ``next_cursor`` of the previous reply, to read the next page.

    ``kind`` is Next, Choice, Default, Catch, Branch or Map. A Choice row's ``condition`` is
    read from the file while it is the one that was indexed; otherwise the reply's ``note`` says
    how many were left out. ``state_count`` and ``transition_count`` cover the whole machine.
    """
    # Imported here, not through the tools package: that package is on the index build's
    # import path, and this is query-side only.
    from .tools.asl_tools import transitions_of_func

    root = _resolve_repo_root(repo_root)
    return await _offload(
        "transitions_of_tool",
        lambda: transitions_of_func(
            machine=machine, repo_root=root, detail_level=detail_level,
            max_results=max_results, cursor=cursor,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_review_context_tool(
    changed_files: Optional[list[str]] = None,
    max_depth: int = 2,
    include_source: bool = True,
    max_lines_per_file: int = 200,
    repo_root: Optional[str] = None,
    base: str = "HEAD~1",
    detail_level: str = "standard",
    max_results: int = 100,
    max_files: int = 25,
    cursor: Optional[str] = None,
    pr: Optional[int] = None,
    head: Optional[str] = None,
) -> dict:
    """Generate a focused, token-efficient review context for code changes.

    Combines impact analysis with source snippets and review guidance.
    Use this for comprehensive code reviews.

    Scope: no ``pr``, ``head``, ``base`` or ``changed_files`` reviews the last commit
    (HEAD~1..HEAD). The reply has a ``scope`` object and a ``note`` on how to widen it.

    Args:
        changed_files: Files to review. Auto-detected from git diff if omitted.
        max_depth: Impact radius depth. Default: 2.
        include_source: Include source code snippets. Default: True.
        max_lines_per_file: Max source lines per file. Default: 200.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        base: Git ref for change detection. Default: HEAD~1.
        detail_level: "standard" for full output, "minimal" for
            token-efficient summary. Default: standard.
        max_results: Maximum graph nodes per list and edges to return.
            Default: 100. Each list reports its untruncated ``*_total``.
        max_files: Maximum files listed and given source snippets.
            Default: 25. Snippets share an 800-line budget.
        cursor: The ``next_cursor`` of a previous reply (``context.next_cursor``),
            to read the next page of changed files. Only valid for the same base,
            changed files, depth and detail level on the same graph.
        pr: Pull request number: reads its changed files as detect_changes_tool does. base
            then names the branch it merges into. Default: none.
        head: A ref or commit to read the changed files from instead of pr. Default: none.

    Returns:
        The review context. When more changed files remain, ``context.next_cursor``
        is the ``cursor`` for the next page; only the changed files and their
        snippets are paged, the graph lists are on the first page.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_review_context_tool",
        lambda: get_review_context(
            changed_files=changed_files, max_depth=max_depth,
            include_source=include_source, max_lines_per_file=max_lines_per_file,
            repo_root=root, base=base, detail_level=detail_level,
            max_results=max_results, max_files=max_files, cursor=cursor,
            **_extras(get_review_context, pr=pr, head=head),
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def semantic_search_nodes_tool(
    query: str,
    kind: Optional[str] = None,
    limit: int = 20,
    repo_root: Optional[str] = None,
    model: Optional[str] = None,
    provider: Optional[str] = None,
    detail_level: str = "standard",
    include_source: bool = False,
    expand_neighbors: bool = False,
    max_source_lines: int = 60,
    cursor: Optional[str] = None,
    max_results: Optional[int] = None,
) -> dict:
    """Search for code entities by name, keyword, or semantic similarity.

    Uses vector embeddings for semantic search when they were built for the repo with the
    given provider ("local" needs sentence-transformers, "openai" / "google" / "minimax" /
    "voyage" need their env vars). Otherwise it falls back to FTS5 / keyword matching.

    Args:
        query: Search string to match against node names.
        kind: Optional filter: File, Class, Function, Type, Test, YamlPath,
              DocSection, Variable, Output, or JsonPath. Liquid Output nodes
              are found only by asking for that kind.
        limit: Deprecated alias of max_results. Default: 20.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        model: Embedding model for query vectors. Must match the model the repo's embeddings
               were built with. Falls back to CRG_EMBEDDING_MODEL env var
               (local), CRG_OPENAI_MODEL (openai), or CRG_VOYAGE_MODEL (voyage).
        provider: Embedding provider: "local" (default), "openai", "google",
                  "minimax", or "voyage". Must match the provider the embeddings
                  were built with.
        detail_level: "standard" for full output, "minimal" for compact summary. Default: standard.
        include_source: Return the source of each hit alongside its location,
                        so you can answer without opening the files. Costs
                        tokens; leave off when you only need locations.
                        Ignored when detail_level is "minimal". Default: False.
        expand_neighbors: With include_source, also return each top hit's direct
                          callers and callees with their source, so one call
                          answers "how does X work". Default: False.
        max_source_lines: With include_source, the most lines per snippet
                          (1-60). Default: 60.
        cursor: The ``next_cursor`` of a previous reply, to read the next page of
            the ranking. Search ranks three times ``limit`` rows, and paging
            reads that window, so keep ``limit`` and the other arguments the
            same; a cursor is refused if the ranking changed. Omit it for the
            first page.
        max_results: Maximum results. Default: 20. Values above 100 are clamped to 100 (5 with
            detail_level "minimal"). ``total`` counts the matches ranked.

    Returns ranked nodes; ``next_cursor`` is present when ranked rows remain.
    A ``ConfigProperty`` hit also carries ``value`` (as stored at index time: at most 200
    characters, ``value_truncated`` when cut; secret-looking keys and values are never shown)
    and ``doc_profiles`` when its YAML document is profile-bound; not with ``minimal``.
    """
    root = _resolve_repo_root(repo_root)
    used: list[str] = []
    return await _offload(
        "semantic_search_nodes_tool",
        lambda: semantic_search_nodes(
            query=query, kind=kind,
            limit=_pick(max_results, limit, "limit", used, alias_default=20),
            repo_root=root,
            model=model, provider=provider, detail_level=detail_level,
            include_source=include_source, expand_neighbors=expand_neighbors,
            max_source_lines=max_source_lines, cursor=cursor,
        ),
        root,
        deprecated=used,
    )


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True})
async def embed_graph_tool(
    repo_root: Optional[str] = None,
    model: Optional[str] = None,
    provider: Optional[str] = None,
) -> dict:
    """Compute vector embeddings for all graph nodes to enable semantic search.

    Afterwards semantic_search_nodes_tool ranks by vector similarity instead
    of keyword matching. Changing the model or provider re-embeds every node.
    The local provider needs: pip install "code-review-graph[embeddings]".

    Args:
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        model: Embedding model. Local: a HuggingFace ID or path (default
               all-MiniLM-L6-v2); openai / google / voyage: that provider's
               model ID. Falls back to CRG_EMBEDDING_MODEL, CRG_OPENAI_MODEL
               or CRG_VOYAGE_MODEL.
        provider: "local" (default), "openai", "google", "minimax", or
                  "voyage". "openai" accepts any OpenAI-compatible endpoint
                  and needs CRG_OPENAI_BASE_URL + CRG_OPENAI_API_KEY;
                  "voyage" needs VOYAGE_API_KEY.
    """
    # The blocking sentence-transformers / Gemini / HTTP inference runs on a
    # worker thread via _offload so the stdio event loop stays responsive.
    # Without it, embedding a large graph silently hangs the MCP server on
    # Windows. See #46, #136, #262. (Kept out of the docstring: it ships to
    # the model in every session and tells it nothing about when to call.)
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "embed_graph_tool",
        lambda: embed_graph(
            repo_root=root, model=model, provider=provider,
        ),
        root,
        bounded=False,  # writes embeddings; minutes is normal. See _offload.
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def list_graph_stats_tool(
    repo_root: Optional[str] = None,
    detail_level: str = "standard",
) -> dict:
    """Get aggregate statistics about the code knowledge graph.

    Shows total nodes, edges, languages, files, and last update time.
    Useful for checking if the graph is built and up to date. With 0 files,
    ``empty_reason`` says why (for example no tracked file of a parsed type, with
    ``extensions_seen``).

    Args:
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        detail_level: Deprecated, ignored.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "list_graph_stats_tool",
        lambda: list_graph_stats(repo_root=root),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
def get_docs_section_tool(
    section_name: str,
    repo_root: Optional[str] = None,
    detail_level: str = "standard",
) -> dict:
    """Get a specific section from the LLM-optimized documentation reference.

    Returns only the requested section content for minimal token usage.
    Use it for questions about how code-review-graph itself is used, configured or
    troubleshot, not for questions about the code of a repository.

    One of the two tools that stay synchronous: it reads one bundled
    Markdown file and touches neither the graph database nor Git, so there
    is nothing here that can hold the event loop for seconds. See
    ``_offload`` for the tools that do.

    Available sections: usage, review-delta, review-pr, commands, legal,
    watch, embeddings, languages, troubleshooting, cross-repo-origins
    (every ``origin`` of cross_repo_requests_tool with its filters and statuses).

    Args:
        section_name: The section to retrieve (e.g. "review-delta", "usage").
        repo_root: Repository root path. Optional: the reference is bundled
            with the server, so a ``--multi-repo`` server answers without one.
            A repo's own copy of the docs is preferred when one is named.
        detail_level: Deprecated, ignored.
    """
    # The section is bundled Markdown, so a multi-repo server has no repository to
    # choose and must not demand one; a named repo is still checked against the registry.
    root = None if (_multi_repo and not repo_root) else _resolve_repo_root(repo_root)
    return _resolve_attr("get_docs_section")(section_name=section_name, repo_root=root)


@mcp.tool(annotations={"readOnlyHint": True})
async def find_large_functions_tool(
    min_lines: int = 50,
    kind: Optional[str] = None,
    file_path_pattern: Optional[str] = None,
    limit: int = 50,
    repo_root: Optional[str] = None,
    detail_level: str = "standard",
    cursor: Optional[str] = None,
    include_tests: bool = False,
    max_results: Optional[int] = None,
    file_pattern: Optional[str] = None,
) -> dict:
    """Find functions and methods exceeding a line-count threshold.

    Useful for decomposition audits, code quality checks, and enforcing
    size limits during code review. Results are ordered by line count. By
    default only functions and methods are ranked, and test, mock, story and
    generated files are left out.

    Args:
        min_lines: Minimum line count to flag. Default: 50.
        kind: Override the default (Function): one kind or a comma separated list
            of Function, Class, File, Test, YamlPath, DocSection or JsonPath.
            A class that spans its whole file is dropped when File is also asked for.
        file_path_pattern: Deprecated alias of file_pattern.
        limit: Deprecated alias of max_results. Default: 50.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        detail_level: "standard" for full rows, "minimal" for fewer, smaller rows.
            Default: standard.
        cursor: The ``next_cursor`` of a previous reply, to read the next page.
            Omit it for the first page.
        include_tests: Also rank Test nodes and nodes in test, mock, story and
            generated files. Default: false.
        max_results: Maximum results. Default: 50. Values above 100 are clamped to 100 (25 with
            detail_level "minimal"). ``total`` always counts every match.
        file_pattern: Filter by file path substring (e.g. "components/").

    Returns oversized nodes; ``next_cursor`` is present when more remain.
    """
    root = _resolve_repo_root(repo_root)
    used: list[str] = []
    return await _offload(
        "find_large_functions_tool",
        lambda: find_large_functions(
            min_lines=min_lines, kind=kind,
            file_path_pattern=_pick(file_pattern, file_path_pattern, "file_path_pattern", used),
            limit=_pick(max_results, limit, "limit", used, alias_default=50),
            repo_root=root, detail_level=detail_level, cursor=cursor,
            include_tests=include_tests,
        ),
        root,
        deprecated=used,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def list_flows_tool(
    sort_by: str = "criticality",
    limit: int = 50,
    kind: Optional[str] = None,
    detail_level: str = "standard",
    repo_root: Optional[str] = None,
    cursor: Optional[str] = None,
    entry_kind: Optional[str] = None,
    group_duplicates: bool = True,
    max_results: Optional[int] = None,
) -> dict:
    """List execution flows in the codebase, sorted by criticality.

    Each flow represents a call chain starting from an entry point
    (HTTP handler, CLI command, test function, etc.). Use this to
    understand the main execution paths through the codebase. A Java flow
    is named Class.method and has an entry_kind: http, scheduler,
    queue_listener, event, main or other.

    Args:
        sort_by: Sort column: criticality, depth, node_count, file_count, or name.
        limit: Deprecated alias of max_results. Default: 50.
        kind: Node kind of the flow's entry point (e.g. "Test", "Function"); see entry_kind
            for how the flow starts.
        detail_level: "standard" (default) returns full flow data; "minimal"
                      returns only name, qualified_name, file, flow_key, criticality,
                      node_count, entry_kind and group_size per flow (``flow_key`` is
                      what get_flow_tool takes).
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        cursor: The ``next_cursor`` of a previous reply, to read the next page.
            Omit it for the first page.
        entry_kind: Filter by how the flow starts: http, scheduler,
            queue_listener, event, main or other.
        group_duplicates: Merge flows with the same call tree below the entry
            (a public and an admin controller calling one service method) into
            one flow that lists every entry point. Default: True. When merging removed
            flows, ``total_before_grouping`` and the summary give the count without it;
            False lists one row per entry point.
        max_results: Maximum flows to return. Default: 50.
    """
    root = _resolve_repo_root(repo_root)
    used: list[str] = []
    return await _offload(
        "list_flows_tool",
        lambda: list_flows(
            repo_root=root, sort_by=sort_by,
            limit=_pick(max_results, limit, "limit", used, alias_default=50),
            kind=kind,
            detail_level=detail_level, cursor=cursor, entry_kind=entry_kind,
            group_duplicates=group_duplicates,
        ),
        root,
        deprecated=used,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_flow_tool(
    flow_id: Optional[int] = None,
    flow_name: Optional[str] = None,
    include_source: bool = False,
    repo_root: Optional[str] = None,
    max_steps: int = 50,
    max_source_lines: int = 400,
    cursor: Optional[str] = None,
    flow_key: Optional[str] = None,
    detail_level: str = "standard",
) -> dict:
    """Get detailed information about a single execution flow.

    Returns the full call path with each step's function name, file, and
    line numbers. Optionally includes source code snippets for each step.

    Provide flow_id (from list_flows_tool), flow_key or flow_name to search by name.
    Flow ids are renumbered when the graph is reindexed (flow #323 became #1); every flow
    in list_flows_tool, get_flow_tool and get_affected_flows_tool also carries ``flow_key``
    (its entry node's qualified name, relative to the repository) and ``file``, which stay
    the same across a reindex.

    Args:
        flow_id: Database ID of the flow. Not stable across a reindex.
        flow_key: The stable ``flow_key`` of a flow. Used when flow_id is not given and
            before flow_name; no match is ``not_found``.
        flow_name: Name to search for (partial match). Ignored if flow_id or flow_key given.
        include_source: Include source code snippets for each step. Default: False.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        max_steps: Maximum steps to return; flow.total_steps reports the
            full count. Default: 50.
        max_source_lines: Total source lines across all steps when
            include_source is set. Default: 400.
        cursor: The ``next_cursor`` of a previous reply, to read the next
            steps of the same flow. Omit it for the first page.
        detail_level: Deprecated, ignored.

    Returns:
        The flow with its steps. When more steps remain the reply carries
        ``next_cursor``; a page after the first adds ``offset``.
        Each step has ``depth`` (fewest edges from the flow's entry, over the flow's
        own steps, computed from stored edges) and ``depth_source``: ``entry``,
        ``calls`` (CALLS edges only), ``flow_edges`` (the path also needs a Step
        Functions transition or a Terraform module edge) or ``unavailable`` (depth is
        null; ``flow.steps_without_depth`` and the summary then say how many and why).
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_flow_tool",
        lambda: get_flow(
            flow_id=flow_id, flow_name=flow_name,
            include_source=include_source, repo_root=root,
            max_steps=max_steps, max_source_lines=max_source_lines,
            cursor=cursor, flow_key=flow_key,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_affected_flows_tool(
    changed_files: Optional[list[str]] = None,
    base: str = "HEAD~1",
    repo_root: Optional[str] = None,
    detail_level: str = "standard",
    max_flows: int = 50,
    pr: Optional[int] = None,
    head: Optional[str] = None,
) -> dict:
    """Find execution flows affected by changed files.

    Identifies which execution flows pass through nodes in the changed files.
    Useful during code review to understand which user-facing or critical paths
    are impacted by a change. Auto-detects changed files from git if not specified.

    Scope: no ``pr``, ``head``, ``base`` or ``changed_files`` reviews the last commit
    (HEAD~1..HEAD). The reply has a ``scope`` object and a ``note`` on how to widen it.

    Args:
        changed_files: List of changed file paths (relative to repo root). Auto-detected if omitted.
        base: Git ref for auto-detecting changes. Default: HEAD~1.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        detail_level: "standard" for full step details, "minimal" for per-flow
            metadata only. Default: standard.
        max_flows: Maximum flows to return; total reports the full count.
            Default: 50. Pass 0 for no caller limit. Standard mode
            additionally caps visible flows at 25 and minimal mode at 500,
            because a standard flow costs ~980 tokens against ~18 minimal.
        pr: Pull request number: reads its changed files as detect_changes_tool does. base
            then names the branch it merges into. Default: none.
        head: A ref or commit to read the changed files from instead of pr. Default: none.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_affected_flows_tool",
        lambda: get_affected_flows_func(
            changed_files=changed_files, base=base, repo_root=root,
            detail_level=detail_level, max_flows=max_flows,
            **_extras(get_affected_flows_func, pr=pr, head=head),
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def list_communities_tool(
    sort_by: str = "size",
    min_size: int = 0,
    detail_level: str = "standard",
    repo_root: Optional[str] = None,
    max_results: int = 50,
    max_members: int = 10,
    cursor: Optional[str] = None,
    include_config: bool = False,
) -> dict:
    """List detected code communities in the codebase.

    Each community represents a cluster of related code entities (functions,
    classes) detected via the Leiden algorithm or file-based grouping.
    Use this to understand the high-level structure of the codebase.

    Args:
        sort_by: Sort column: size, cohesion, or name.
        min_size: Minimum community size to include. Default: 0.
        detail_level: "standard" (default) returns full community data;
                      "minimal" returns only name, size, and cohesion
                      per community.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        max_results: Maximum communities to return; total reports the full
            count. Default: 50.
        max_members: Maximum member names listed per community in standard
            mode. Each community's size still reports its true member
            count. Default: 10.
        cursor: The ``next_cursor`` of a previous reply, to read the next page.
            Omit it for the first page.
        include_config: Also list the communities made only of JSON and YAML
            document nodes. Default: false, because data files make hundreds
            of equal slices that bury the code; ``config_communities_hidden``
            reports how many were left out. A cursor made with one value is
            refused for the other.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "list_communities_tool",
        lambda: list_communities_func(
            repo_root=root, sort_by=sort_by, min_size=min_size,
            detail_level=detail_level, max_results=max_results,
            max_members=max_members, cursor=cursor, include_config=include_config,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_community_tool(
    community_name: Optional[str] = None,
    community_id: Optional[int] = None,
    include_members: bool = False,
    repo_root: Optional[str] = None,
    max_members: int = 25,
    cursor: Optional[str] = None,
    detail_level: str = "standard",
) -> dict:
    """Get detailed information about a single code community.

    Returns community metadata including size, cohesion, dominant language,
    and member list. Optionally includes full node details for each member.

    Provide either community_id (from list_communities_tool) or community_name
    to search by name.

    Args:
        community_name: Name to search for (partial match). Ignored if community_id given.
        community_id: Database ID of the community.
        include_members: Include full member node details. Default: False.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        max_members: Maximum member entries to include; the community's
            size still reports its true member count and
            members_truncated marks the cut. Default: 25.
        cursor: The ``next_cursor`` of a previous reply, to read the next
            members of the same community. Omit it for the first page.
        detail_level: Deprecated, ignored.

    Returns:
        The community. When more members remain the reply carries
        ``next_cursor``; a page after the first adds ``offset``.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_community_tool",
        lambda: get_community_func(
            community_name=community_name, community_id=community_id,
            include_members=include_members, repo_root=root,
            max_members=max_members, cursor=cursor,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_architecture_overview_tool(
    repo_root: Optional[str] = None,
    detail_level: str = "minimal",
    max_results: int = 100,
    max_members: int = 10,
    cursor: Optional[str] = None,
    include_config: bool = False,
) -> dict:
    """Generate an architecture overview based on community structure.

    Builds a high-level view of the codebase architecture by analyzing
    community boundaries and cross-community coupling. Includes warnings
    for high coupling between communities.

    Args:
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        detail_level: "minimal" (the default here; every other tool defaults to "standard")
                      drops community member lists and aggregates cross-community
                      edges to one row per community pair (typical reduction: 600KB -> <5KB);
                      "standard" returns full per-edge detail.
        max_results: Maximum communities (largest first), cross-community rows
            and warnings to return; ``communities_total`` and
            ``cross_community_edges_total`` report the full counts. Default: 100.
        max_members: Maximum member names per community in standard mode.
            Default: 10.
        cursor: The ``next_cursor`` of a previous reply, to read the next
            communities, cross-community rows and warnings together. Omit it
            for the first page.
        include_config: Also include the communities made only of JSON and YAML
            document nodes, with the coupling rows and warnings about them.
            Default: false; ``config_communities_hidden`` reports how many were
            left out. A cursor made with one value is refused for the other.

    Returns:
        The overview. When more communities, cross-community rows or warnings
        remain the reply carries ``next_cursor``; a page after the first adds
        ``offset``.
        In minimal mode each cross-community row has ``edge_count``, the edges of
        EVERY kind between the two communities (CALLS, IMPORTS_FROM, INHERITS,
        REFERENCES and so on; only TESTED_BY is left out), and ``call_edges``, the
        CALLS edges among them: use ``call_edges`` for call coupling. ``kind_counts``
        gives the count per kind. The number in a "High coupling (N edges)" warning is
        the all-kinds count; ``edge_count_note`` repeats this in the reply.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_architecture_overview_tool",
        lambda: get_architecture_overview_func(
            repo_root=root,
            detail_level=detail_level,
            max_results=max_results,
            max_members=max_members,
            cursor=cursor,
            include_config=include_config,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def detect_changes_tool(
    base: str = "HEAD~1",
    changed_files: Optional[list[str]] = None,
    include_source: bool = False,
    max_depth: int = 2,
    repo_root: Optional[str] = None,
    detail_level: str = "standard",
    max_results: int = 25,
    max_flows: int = 20,
    cursor: Optional[str] = None,
    pr: Optional[int] = None,
    head: Optional[str] = None,
) -> dict:
    """Detect changes and produce risk-scored, priority-ordered review guidance.

    Primary tool for code review. Maps git diffs to affected functions,
    YAML paths, flows, communities, and test coverage gaps. Returns risk
    scores and prioritized review items. Functions and classes the diff
    deleted are listed in removed_symbols with what still uses them.
    Replaces get_review_context for change-aware reviews.

    Args:
        base: Git ref to diff against. Default: HEAD~1.
        changed_files: List of changed file paths (relative to repo root). Auto-detected if omitted.
        include_source: Include source code snippets for changed functions. Default: False.
        max_depth: Impact radius depth for BFS traversal. Default: 2.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        detail_level: "standard" for full output, "minimal" for
            token-efficient summary. Default: standard.
        max_results: Maximum changed functions, YAML paths, test gaps, and changed files
            to return; the matching *_total fields report the full counts.
            Default: 25.
        max_flows: Maximum affected flows to embed. Embedded flows carry
            per-flow metadata only — use get_affected_flows_tool for step
            detail. Default: 20.
        cursor: The ``next_cursor`` of a previous reply, to read the next page of
            changed functions (for a pull request, of its added and removed symbols
            too). Only valid for the same base, changed files, depth and detail
            level on the same graph.
        pr: Pull request number. Reads the PR's changed files from refs/pull/<pr>/head,
            parses them in memory and scores them against the graph, so new files are
            covered. base then names the branch the PR merges into. Default: none.
        head: A ref or commit to read the changed files from instead of pr.
            A full commit SHA, or a branch the checkout lacks, is fetched from origin first.

    Returns:
        The risk-scored analysis. When more changed functions remain,
        ``next_cursor`` is the ``cursor`` for the next page; the other lists
        are on the first page only. For a pull request, ``pull_request`` lists
        at most ``max_results`` added and removed symbols a page, and the same
        ``next_cursor`` reads the next page of both lists. ``pull_request.new_code``
        scores the production code the pull request adds (it has no callers yet) from
        the tests added with it, new endpoints, size and security-looking names; the
        overall ``risk_score`` is the higher of that and the changed symbols' score,
        and ``risk_breakdown`` shows both.

        Scope: a call that names no ``pr``, ``head``, ``base`` or ``changed_files`` reviews
        the last commit (HEAD~1..HEAD; the whole commit in a one-commit repository), and the
        reply carries a ``scope`` object (``kind: "last_commit"``, ``base``, ``head``,
        ``files_considered``, ``reason``) and a ``note`` saying how to widen it. A named
        change reports ``scope.kind: "explicit"``. Every change tool follows this rule.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "detect_changes_tool",
        lambda: detect_changes_func(
            base=base, changed_files=changed_files,
            include_source=include_source, max_depth=max_depth,
            repo_root=root, detail_level=detail_level,
            max_results=max_results, max_flows=max_flows, cursor=cursor,
            pr=pr, head=head,
        ),
        root,
        timeout_hint=_DETECT_CHANGES_TIMEOUT_HINT,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def refactor_tool(
    mode: RefactorModeName = "rename",
    old_name: Optional[str] = None,
    new_name: Optional[str] = None,
    kind: Optional[str] = None,
    file_pattern: Optional[str] = None,
    repo_root: Optional[str] = None,
    max_results: int = 50,
    detail_level: str = "standard",
    cursor: Optional[str] = None,
    exclude_sql: bool = False,
    check_text: bool = False,
    text_include_tests: bool = False,
    group_by: Optional[str] = None,
) -> dict:
    """Graph-powered refactoring operations.

    Unified entry point for rename previews, dead code detection, and
    refactoring suggestions.

    Modes:
    - rename: Preview renaming a symbol. Returns an edit list and a refactor_id for
      apply_refactor_tool (when that tool is enabled on this server). Requires old_name
      and new_name.
    - dead_code: Find unreferenced functions/classes (no callers, tests, or
      importers, and not entry points). Rows carry a ``reason`` and the reply a
      ``confidence`` sentence on what the graph cannot see (dynamic dispatch, reflection,
      framework wiring); treat rows as candidates and check them. ``no_callers`` is the
      general reason; ``decorated_function_check_registration``,
      ``nested_function_check_value_use``, ``prototype_method_check_instance_dispatch``,
      ``bean_accessor_check_reflection`` and ``subclass_method_check_base_dispatch`` mark
      rows probably still in use, as do three for Java classes a framework finds by name:
      ``service_loader_provider_check_meta_inf``, ``jpa_entity_check_query_strings`` and
      ``spring_data_impl_check_repository_interface``. They stay in the list;
      ``counts_by_reason`` tallies them. SQL tables and views (``sql_object_check_code_usage``)
      and routines (``sql_routine``) are not linked to the code that uses them, so search
      the code for the name; ``counts_by_kind_group`` has them as ``sql_table`` and
      ``sql_routine`` and ``sql_objects_total`` is their sum.
    - suggest: Get community-driven refactoring suggestions (move misplaced
      functions, remove dead code).

    Args:
        mode: Operation mode: "rename", "dead_code", or "suggest".
        old_name: (rename) Current symbol name to rename.
        new_name: (rename) Desired new name for the symbol.
        kind: (dead_code) Optional filter: Function or Class, or "sql" for only SQL
            tables, views and routines.
        exclude_sql: (dead_code) Leave SQL tables, views and routines out of the rows
            and counts. Default: False.
        check_text: (dead_code) Also search the repo's tracked files (literal whole
            word, git grep) for the name of each row on the page, at most 50 rows: rows
            gain ``text_mentions`` and up to 3 ``text_samples`` (file:line), not counting
            the symbol's own definition or test files. ``text_check`` says ok, partial
            or unavailable (with ``text_check_reason``). Default: False.
        text_include_tests: (dead_code) With check_text, count test files too.
        group_by: (dead_code) "name", "file" or "reason": adds ``groups``, the top 20
            counts over the whole list, and ``groups_total``.
        file_pattern: (dead_code) Filter by file path substring (same meaning as in
            find_large_functions_tool).
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        max_results: Maximum edits/symbols/suggestions in the response;
            total reports the full count. Default: 50. Values above 150 are clamped to 150;
            the reply echoes ``max_results_applied``. The stored rename preview keeps
            every edit, so applying it (apply_refactor_tool, when enabled) applies them all.
        detail_level: "standard" for full records, "minimal" for
            identifying fields only. Default: standard.
        cursor: The ``next_cursor`` of a previous reply, to read the next
            page of the same mode and arguments. Omit it for the first page.
            Paging only reads: a later rename page applies nothing and issues
            no new refactor_id; use the id from the first page.

    Returns:
        Mode-specific results with ``total`` and ``truncated``. When the list
        was cut, ``next_cursor`` is the ``cursor`` that returns the next page.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "refactor_tool",
        lambda: refactor_func(
            mode=mode, old_name=old_name, new_name=new_name,
            kind=kind, file_pattern=file_pattern, repo_root=root,
            max_results=max_results, detail_level=detail_level, cursor=cursor,
            exclude_sql=exclude_sql, check_text=check_text,
            text_include_tests=text_include_tests, group_by=group_by,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": True})
async def apply_refactor_tool(
    refactor_id: str,
    repo_root: Optional[str] = None,
    dry_run: bool = False,
    max_diff_files: int = 25,
) -> dict:
    """Apply a previously previewed refactoring to source files.

    Takes a refactor_id from a prior refactor_tool(mode="rename") call and
    applies the exact string replacements to the target files. Previews
    expire after 10 minutes.

    Security: All edit paths are validated to be within the repo root.
    Only exact string replacements are performed (no regex, no eval).

    Args:
        refactor_id: The refactor ID from refactor_tool's response.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        dry_run: If True, return a unified diff of what would change
            without touching any files. The refactor_id remains valid so
            the same preview can be applied in a follow-up call without
            dry_run. Use this for a human-in-the-loop review before
            committing changes to disk. See: #176
        max_diff_files: Maximum per-file diffs to include in a dry run.
            would_modify still lists every file. Default: 25.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "apply_refactor_tool",
        lambda: apply_refactor_func(
            refactor_id=refactor_id, repo_root=root,
            dry_run=dry_run, max_diff_files=max_diff_files,
        ),
        root,
        # Rewrites source files. Reporting a timeout while the rename lands
        # anyway leaves the caller a modified tree and a retry that cannot
        # work: the refactor id is consumed. See _offload.
        bounded=False,
    )


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True})
async def generate_wiki_tool(
    repo_root: Optional[str] = None,
    force: bool = False,
) -> dict:
    """Generate a markdown wiki from the code community structure.

    Creates a wiki page for each detected community and an index page.
    Pages are written to .code-review-graph/wiki/ inside the repository.
    Only regenerates pages whose content has changed unless force=True.

    Args:
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        force: If True, regenerate all pages even if content unchanged. Default: False.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "generate_wiki_tool",
        lambda: generate_wiki_func(
            repo_root=root, force=force,
        ),
        root,
        bounded=False,  # writes the wiki tree; minutes is normal. See _offload.
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_wiki_page_tool(
    community_name: str,
    repo_root: Optional[str] = None,
    max_chars: int = 20000,
    detail_level: str = "standard",
) -> dict:
    """Retrieve a specific wiki page by community name.

    Returns the markdown content of the wiki page for the given community.
    The wiki must have been generated first via generate_wiki_tool.

    Args:
        community_name: Community name to look up.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        max_chars: Maximum characters of page content to return;
            total_chars reports the real length. Default: 20000.
        detail_level: Deprecated, ignored.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_wiki_page_tool",
        lambda: get_wiki_page_func(
            community_name=community_name, repo_root=root,
            max_chars=max_chars,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_hub_nodes_tool(
    top_n: int = 10,
    repo_root: Optional[str] = None,
    detail_level: str = "standard",
    cursor: Optional[str] = None,
    include_tests: bool = False,
    exclude_leaf_primitives: bool = False,
    include_config: bool = False,
    include_generated: bool = False,
    exclude_data_types: bool = False,
    rank_by: HubRankByName = "resolved",
    max_results: Optional[int] = None,
) -> dict:
    """Find the most connected nodes in the codebase (architectural hotspots).

    Hub nodes have the highest total degree (in + out edges). Changes to
    them have disproportionate blast radius. Excludes File nodes.

    Args:
        top_n: Deprecated alias of max_results. Default: 10.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        detail_level: "standard" for full node data, "minimal" for name, kind,
            parent_name (owning class), degree counts and bare_name_edges. Default: standard.
        cursor: The ``next_cursor`` of a previous reply, to read the next page.
            Omit it for the first page.
        include_tests: Include test methods and test files. Default: false,
            so tests are left out before ranking, totals and paging. A cursor
            made with one value is refused for the other.
        exclude_leaf_primitives: Skip nodes that call or reference no indexed
            non-test node, such as design-system components that many files
            use. Default: false.
        include_config: Include JSON, YAML, output and property document
            nodes. Default: false, so they are left out before ranking, totals
            and paging. A cursor made with one value is refused for the other.
        include_generated: Include generated code such as jOOQ or protobuf output.
            Default: false, so generated files are left out before ranking, totals
            and paging; ``generated_excluded`` says how many that removed. A cursor
            made with one value is refused for the other.
        exclude_data_types: Skip data carriers: enums, Lombok or accessor-only Java
            classes, records, data classes, Python dataclass/NamedTuple/TypedDict/pydantic
            models without non-dunder methods, TS interfaces and type aliases without
            methods. Default: false. Left out before ranking, totals and paging;
            ``data_types_excluded`` says how many that removed and each row's ``data_type``
            says why it is data-like. A cursor made with one value is refused for the other.
        rank_by: "resolved" (default) orders by ``resolved_degree``, the edges bound to an
            indexed node, so a generic name (insert, put, execute) that only looks hot through
            name collisions drops. "total" orders by ``ranking_degree`` (name-matched edges
            damped). A cursor made with one value is refused for the other.
        max_results: Number of top hubs to return. Default: 10. Values above 100 are
            clamped to 100.

    Each row carries ``resolved_degree``, ``unresolved_degree`` and ``resolved_share``. Rows are
    ordered by ``resolved_degree`` (``ranking_degree`` with rank_by="total"), so the raw
    ``total_degree`` shown beside it is not strictly descending.
    """
    root = _resolve_repo_root(repo_root)
    used: list[str] = []
    return await _offload(
        "get_hub_nodes_tool",
        lambda: get_hub_nodes_func(
            repo_root=root, top_n=_pick(max_results, top_n, "top_n", used, alias_default=10),
            detail_level=detail_level, cursor=cursor,
            include_tests=include_tests,
            exclude_leaf_primitives=exclude_leaf_primitives,
            include_config=include_config, include_generated=include_generated,
            exclude_data_types=exclude_data_types, rank_by=rank_by,
        ),
        root,
        deprecated=used,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_bridge_nodes_tool(
    top_n: int = 10,
    repo_root: Optional[str] = None,
    detail_level: str = "standard",
    cursor: Optional[str] = None,
    include_tests: bool = False,
    include_config: bool = False,
    include_generated: bool = False,
    max_results: Optional[int] = None,
) -> dict:
    """Find architectural chokepoints via betweenness centrality.

    Bridge nodes sit on shortest paths between many node pairs.
    If they break, multiple code regions lose connectivity.
    Uses sampling approximation for graphs > 5000 nodes.

    Args:
        top_n: Deprecated alias of max_results. Default: 10.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        detail_level: "standard" for full node data, "minimal" for name,
            kind, and betweenness only. Default: standard.
        cursor: The ``next_cursor`` of a previous reply, to read the next page.
            Omit it for the first page.
        include_tests: Include test methods and test files. Default: false,
            so tests are left out before ranking, totals and paging. A cursor
            made with one value is refused for the other.
        include_config: Include JSON, YAML, output and property document
            nodes. Default: false, so they are left out before ranking, totals
            and paging. A cursor made with one value is refused for the other.
        include_generated: Include generated code such as jOOQ or protobuf output.
            Default: false, so generated files are left out before ranking, totals
            and paging; ``generated_excluded`` says how many that removed. A cursor
            made with one value is refused for the other.
        max_results: Number of top bridges to return. Default: 10. Values above 100 are
            clamped to 100.

    Returns:
        Ranked bridges. When more remain the reply carries ``next_cursor``.
    """
    root = _resolve_repo_root(repo_root)
    used: list[str] = []
    return await _offload(
        "get_bridge_nodes_tool",
        lambda: get_bridge_nodes_func(
            repo_root=root, top_n=_pick(max_results, top_n, "top_n", used, alias_default=10),
            detail_level=detail_level, cursor=cursor,
            include_tests=include_tests, include_config=include_config,
            include_generated=include_generated,
        ),
        root,
        deprecated=used,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_knowledge_gaps_tool(
    repo_root: Optional[str] = None,
    max_per_category: int = 15,
    detail_level: str = "standard",
    cursor: Optional[str] = None,
    include_tests: bool = False,
    include_non_code: bool = False,
    include_generated: bool = False,
    exclude_data_types: bool = False,
) -> dict:
    """Identify structural weaknesses in the codebase graph.

    Finds isolated nodes (disconnected), thin communities (< 3 members),
    untested hotspots (high-degree nodes without test coverage), single-file
    communities, and import cycles (files that import each other; load_time
    says whether a loop can fail as the files load).

    Args:
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        max_per_category: Maximum entries per gap category; summary and
            total_gaps still report the untruncated counts. Default: 15.
        detail_level: "standard" for full gap records, "minimal" to drop
            file paths. Default: standard.
        cursor: The ``next_cursor`` of a previous reply, to read the next rows
            of every category together. Omit it for the first page.
        include_tests: Include test nodes. Default: false, so tests are left
            out of every category before totals and paging. Config-document
            nodes (JsonPath, YamlPath, Output, ConfigProperty) are never
            listed as isolated. A cursor made with one value is refused for
            the other.

        include_non_code: Also report documentation sections, lockfile entries,
            Dockerfile stages and .storybook/.github files as isolated nodes
            and untested hotspots, and also config document keys and Step
            Functions (ASL) states as untested hotspots and the dunder methods
            of a class (``__init__``, ``__repr__``) as isolated nodes.
            Default: false.
        include_generated: Include generated code such as jOOQ or protobuf output.
            Default: false, so generated files are left out before ranking, totals
            and paging; ``generated_excluded`` says how many that removed. A cursor
            made with one value is refused for the other.
        exclude_data_types: Leave data carriers (enums, records, Lombok or accessor-only
            Java classes, dataclasses, data-only TS types) out of the untested hotspots,
            as ``get_hub_nodes_tool`` does; ``data_types_excluded`` counts them.
            Default: false (the same default as ``get_hub_nodes_tool``). A cursor made
            with one value is refused for the other.

    Returns:
        Gaps by category. When any category has more rows the reply carries
        ``next_cursor``; a page after the first adds ``offset``.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_knowledge_gaps_tool",
        lambda: get_knowledge_gaps_func(
            repo_root=root, max_per_category=max_per_category,
            detail_level=detail_level, cursor=cursor,
            include_tests=include_tests, include_non_code=include_non_code,
            include_generated=include_generated, exclude_data_types=exclude_data_types,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_surprising_connections_tool(
    top_n: int = 15,
    repo_root: Optional[str] = None,
    detail_level: str = "standard",
    cursor: Optional[str] = None,
    include_tests: bool = False,
    include_generated: bool = False,
    max_results: Optional[int] = None,
) -> dict:
    """Find unexpected architectural coupling via composite surprise scoring.

    Scores edges by: cross-community (+0.3), cross-language (+0.2),
    peripheral-to-hub (+0.2), cross-test-boundary (+0.15), and
    unusual edge kinds (+0.15).

    Args:
        top_n: Deprecated alias of max_results. Default: 15.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        detail_level: "standard" for full edge records, "minimal" for
            source, target, kind, and score only. Default: standard.
        cursor: The ``next_cursor`` of a previous reply, to read the next page.
            Omit it for the first page.
        include_tests: Include test methods and test files. Default: false,
            so tests are left out before ranking, totals and paging. A cursor
            made with one value is refused for the other.
        include_generated: Include generated code such as jOOQ or protobuf output.
            Default: false, so generated files are left out before ranking, totals
            and paging; ``generated_excluded`` says how many that removed. A cursor
            made with one value is refused for the other.
        max_results: Number of top surprises to return. Default: 15. Values above 100 are
            clamped to 100.

    Returns:
        Ranked surprising edges. Equal scores are ordered by combined endpoint degree,
        and ``group_count`` counts repeated source -> target-class families without
        dropping rows. When more remain the reply carries
        ``next_cursor``.
    """
    root = _resolve_repo_root(repo_root)
    used: list[str] = []
    return await _offload(
        "get_surprising_connections_tool",
        lambda: get_surprising_connections_func(
            repo_root=root, top_n=_pick(max_results, top_n, "top_n", used, alias_default=15),
            detail_level=detail_level, cursor=cursor,
            include_tests=include_tests, include_generated=include_generated,
        ),
        root,
        deprecated=used,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_suggested_questions_tool(
    repo_root: Optional[str] = None,
    include_tests: bool = False,
    detail_level: str = "standard",
    include_generated: bool = False,
) -> dict:
    """Auto-generate review questions from graph analysis.

    Produces prioritized questions about: bridge nodes needing tests,
    untested hub nodes, surprising cross-community coupling, thin
    communities, and untested hotspots.

    Args:
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        include_tests: Include test nodes. Default: false, so the questions
            are about production code.
        detail_level: Deprecated, ignored.
        include_generated: Include generated code such as jOOQ or protobuf output.
            Default: false; ``generated_excluded`` says how many nodes and edges that removed.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_suggested_questions_tool",
        lambda: get_suggested_questions_func(
            repo_root=root, include_tests=include_tests, include_generated=include_generated,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def traverse_graph_tool(
    query: str,
    mode: str = "bfs",
    depth: int = 3,
    token_budget: int = 2000,
    repo_root: Optional[str] = None,
    cursor: Optional[str] = None,
    detail_level: str = "standard",
    max_depth: Optional[int] = None,
) -> dict:
    """BFS/DFS traversal from best-matching node with token budget.

    Free-form graph exploration: finds the node best matching your
    query, then traverses outward via BFS or DFS up to the given
    depth, collecting connected nodes within the token budget.

    Args:
        query: Fuzzy search string; the single best-matching node is the start (no ambiguity
            report; use query_graph_tool with an exact target when that matters).
        mode: Traversal mode: "bfs" (breadth-first) or "dfs"
            (depth-first). Default: bfs.
        depth: Deprecated alias of max_depth.
        token_budget: Approximate token limit for results, at most 10000.
            The walk stops when it runs out. Default: 2000.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        cursor: The ``next_cursor`` of a previous reply, to read the next
            ``token_budget`` of the same walk. Omit it for the first page.
        detail_level: Deprecated, ignored.
        max_depth: Max traversal depth (1-6). Default: 3.

    Returns the traversal; ``next_cursor`` is present when the walk was cut.
    """
    root = _resolve_repo_root(repo_root)
    used: list[str] = []
    return await _offload(
        "traverse_graph_tool",
        lambda: traverse_graph_func(
            query=query, mode=mode,
            depth=_pick(max_depth, depth, "depth", used, alias_default=3),
            token_budget=token_budget,
            repo_root=root or "", cursor=cursor,
        ),
        root,
        deprecated=used,
    )


@mcp.tool(annotations={"readOnlyHint": True})
def list_repos_tool(
    detail_level: str = "standard",
    limit: int = 50,
    cursor: Optional[str] = None,
    max_results: Optional[int] = None,
) -> dict:
    """List the registered repositories in the multi-repo registry, one page at a time.

    Returns the repos registered at ~/.code-review-graph/registry.json.
    Use the CLI 'register' command to add repos.

    Stays synchronous: one small JSON read, no graph database and no Git.

    Args:
        detail_level: "standard" (default), "minimal" (alias and path per repo only) or "full"
            (adds ``data_dir``, the external graph directory, when a repo has one).
        limit: Deprecated alias of max_results. Maximum repositories in one reply. Default: 50.
        max_results: Maximum repositories in one reply. Default: 50. Values above 100 are
            clamped to 100. ``total`` always counts every registered repository.
        cursor: The ``next_cursor`` of a previous reply, to read the next page.
            Omit it for the first page.

    Returns the repos (``path`` is absolute); ``next_cursor`` is present when more remain.
    """
    from .tools.arg_aliases import cost_of, stamp

    started = time.perf_counter()
    used: list[str] = []
    impl = _resolve_attr("list_repos_func")
    result = impl(
        limit=_pick(max_results, limit, "limit", used, alias_default=50), cursor=cursor,
        # Forwarded only for "minimal" and "full" and only to a function that takes it.
        **({"detail_level": detail_level}
           if detail_level in ("minimal", "full")
           and "detail_level" in inspect.signature(impl).parameters else {}),
    )
    # The registry read has no query cache, so ``_cost.cache`` is "none", as on every reply.
    return stamp(result, used, cost_of(time.perf_counter() - started, {}))


@mcp.tool(annotations={"readOnlyHint": True})
async def cross_repo_search_tool(
    query: str,
    kind: Optional[str] = None,
    limit: int = 20,
    max_results: int = 50,
    repos: Optional[list[str]] = None,
    cursor: Optional[str] = None,
    detail_level: str = "standard",
    include_fuzzy: bool = False,
    include_repo_list: bool = False,
    match: MatchModeName = "fuzzy",
    max_results_per_repo: Optional[int] = None,
    repo_root: Optional[str] = None,
) -> dict:
    """Search for code entities across registered repositories.

    Runs hybrid search on each searched repo's graph database and merges the
    results. Scores are not comparable between repos, so rows are ordered by
    match tier first, then by repository-local rank, then registry order. Every
    row has ``match``: ``exact`` (name equals the query), ``exact_ci`` (same
    ignoring case), ``qualified`` (the qualified name ends with the query, as in
    ``Class.method``), ``prefix``, ``tokens`` (every word of the query is in the
    name) or ``fuzzy``. Up to ``max_results_per_repo`` results per searched repo may be
    returned, and a repo's exact match is never cut by it. A call has a time
    budget (``CRG_CROSS_REPO_BUDGET_SECONDS``, default 300, 0 = unlimited): when it
    is spent no new repo is started, the ones left come back in ``skipped_repos``
    and ``truncated`` is set. Register repos first with the CLI 'register' command.

    Args:
        query: Search string to match against node names.
        kind: Optional filter: File, Class, Function, Type, Test, YamlPath,
            DocSection, or JsonPath.
        limit: Deprecated alias of max_results_per_repo. Default: 20.
        max_results: Maximum merged results across searched repos; total
            reports the untruncated merged count. Default: 50.
        repos: Optional repo aliases or folder names to search. Default: every
            registered repo. Use it when the registry spans unrelated products
            and only some of them can answer the question. Matching is exact
            and case-sensitive, and paths are not accepted (see repo_root). Names matching no
            registry entry come back in ``unknown``; a name matching several
            entries selects all of them and is listed in ``ambiguous``.
        cursor: The ``next_cursor`` of a previous reply, to read the next merged
            results. Omit it for the first page. Only valid for the same query,
            kind, limit and repos while the merged results are unchanged.
        detail_level: Deprecated, ignored.
        include_fuzzy: When an ``exact``, ``exact_ci`` or ``qualified`` match exists,
            ``fuzzy`` and ``tokens`` rows are hidden and counted in ``fuzzy_dropped``.
            Pass True to keep them. Default: False.
        include_repo_list: ``repos_searched_total`` is always the number of repos searched.
            ``repos_searched`` (the names) is returned only for 10 repos or fewer, or when this
            is True. ``skipped_repos`` is always listed in full. Default: False.
        match: ``"fuzzy"`` (default, as before) or ``"exact"`` (only ``exact``, ``exact_ci``
            and ``qualified`` rows). The reply's ``exact`` is ``"found"`` or ``"none"`` and
            the summary says ``exact: none``. With ``"fuzzy"`` and no exact hit, ``fuzzy``
            rows sharing fewer than half of the query's words are dropped and at most 10 are
            kept; ``fuzzy_dropped`` counts what was hidden and ``include_fuzzy=True``
            returns everything.
        max_results_per_repo: Maximum results per searched repo. Default: 20.
        repo_root: Shorthand for ``repos=[<folder name>]`` when ``repos`` is not given, as
            cross_repo_requests_tool takes it. Names the one repo to search.

    Returns:
        Merged results. When more remain the reply carries ``next_cursor``; a
        page after the first adds ``offset``. A repo that has more matches than
        ``max_results_per_repo`` is named in ``repos_capped`` (``repos_capped_total``); then
        ``total`` is a lower bound (``total_is_lower_bound``, ``Found N+`` in the
        summary) and ``truncated`` is set. Raise ``max_results_per_repo`` to see them.
    """
    if repo_root and not repos:
        repos = [Path(repo_root).name]
    used: list[str] = []
    return await _offload(
        "cross_repo_search_tool",
        lambda: cross_repo_search_func(
            query=query, kind=kind,
            limit=_pick(max_results_per_repo, limit, "limit", used, alias_default=20),
            max_results=max_results,
            repos=repos, cursor=cursor, include_fuzzy=include_fuzzy,
            include_repo_list=include_repo_list, match=match,
        ),
        None,
        provenance=False,
        deprecated=used,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def cross_repo_requests_tool(
    repos: Optional[list[str]] = None,
    service: Optional[str] = None,
    route: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 20,
    max_results: int = 50,
    origin: Optional[CrossRepoOriginName] = None,
    cursor: Optional[str] = None,
    repo_root: Optional[str] = None,
    detail_level: str = "standard",
    include_repo_list: bool = False,
    path_prefix: Optional[str] = None,
    source: Optional[str] = None,
    machine: Optional[str] = None,
    include_tests: bool = True,
    max_results_per_repo: Optional[int] = None,
) -> dict:
    """Join outbound Spring Feign and JS/TS HTTP calls to the endpoints they reach in other repos.

    Spring ``RestTemplate`` calls with a literal ``http://<service>/<path>`` URL are listed
    with the Feign calls and joined the same way (a ``resttemplate`` ``client_kind``).
    Lists the Feign client calls of the registered repos and, for each, the
    controller endpoint in the repo its service name points at, found by HTTP
    method and route. Read-only; the join is computed on every call from each
    repo's stored endpoint index (or its graph when it has none).
    A call is ``matched`` (one endpoint), ``ambiguous`` (several),
    ``case_mismatch`` (no exact route, but one that differs only in letter
    case: a low-confidence lead, not a match), ``method_not_served`` (JS/TS: the route is
    served only with other HTTP methods), ``prefix_mismatch`` (JS/TS: same last two segments
    under another prefix, a lead), ``no_route_match``,
    ``no_target_repo`` (no registered repo carries the service name) or
    ``unmatchable`` with a ``reason`` (placeholder service name, absolute
    ``url``, ``URI`` argument, or a route piece that could not be resolved).
    Nothing is guessed.
    ``unmatchable`` reasons: ``service_unresolved``, ``url_from_argument``, ``url_literal``,
    ``route_dynamic``, ``placeholder_in_route``, and for JavaScript ``non_literal_url``,
    ``absolute_url``, ``method_dynamic``. A JavaScript ``no_route_match`` has a ``reason``:
    ``no_servers_indexed``, ``no_endpoint_under_base_path`` (nothing registered starts with the
    call's first path segment), ``variable_segments_unmatched`` or
    ``route_missing_under_served_base``; a Feign ``no_route_match`` has
    ``served_by_caller_repo`` when the calling repo itself serves that method and route (the
    client's name probably points at the wrong repo). ``counts_by_reason`` tallies the JavaScript
    ones, the Feign ``served_by_caller_repo`` and ``no_target_reason`` values,
    and ``status`` accepts each reason.
    A JavaScript call with no other match may still be ``matched`` at low
    confidence (reason ``variable_matches_literal``) when its variable stands
    against a fixed server segment.

    JavaScript and TypeScript calls (axios, fetch, jQuery, Ember ajax and Ember
    Data) have no service name and are matched by method and route against the
    endpoints of every other registered repo; each row has an ``origin`` of
    ``feign`` or ``js``. A match through a catch-all route such as a Next.js
    ``[...path]`` proxy, or through a naming convention, has ``confidence``
    ``low``.
    A ``matched`` row with more than one entry in ``candidates`` (``candidates_total``
    above 1) also has ``multiple_candidates: true``; ``status`` is unchanged.
    ``multiple_candidates_total`` and the summary count such rows.

    A call has a time budget (``CRG_CROSS_REPO_BUDGET_SECONDS``, default 300,
    0 = unlimited). When it is spent no further client repo is started; those
    left come back in ``skipped_repos``, ``truncated`` is set, and ``counts`` and
    ``total`` leave them out.

    Args:
        repos: Optional aliases or folder names of the client repos to list
            calls from. Default: every registered repo. Targets are always
            looked up across the whole registry. Names matching no entry come
            back in ``unknown``; names matching several are in ``ambiguous``.
        service: Only calls to this Feign service name (exact).
        route: Only calls whose route equals this or lies below it.
        status: Only rows with this status.
        limit: Deprecated alias of max_results_per_repo. Default: 20.
        max_results: Maximum rows overall. Default: 50. Values above 100 are clamped to 100.
            ``counts`` and ``total`` cover every call that passed the filters. For
            ``amqp`` it also bounds the separate ``queues`` list a page; ``queues_total``
            gives the full count, ``queues_truncated`` says whether more remain, and
            ``next_cursor`` reads the next page of the exchanges and the queues together.
        origin: Which join to list: ``feign`` or ``js`` (HTTP calls to endpoints; default: both),
            ``terraform`` (remote module sources), ``workflow`` (GitHub Actions ``uses``),
            ``stepfunction`` (what Task states call), ``awssdk`` (AWS resources application code
            uses), ``trigger`` (what invokes a Lambda, queue or state machine), ``amqp``
            (RabbitMQ publishers and listeners), ``external`` (HTTP hosts no registered repo
            serves) or ``consumers`` (reverse lookup of a queue, bucket, parameter, table or
            secret name). ``service``, ``route`` and ``status`` mean something different for
            each: get_docs_section_tool(section_name="cross-repo-origins") lists them.
        cursor: The ``next_cursor`` of a previous reply, to read the next page of
            the same query. Omit it for the first page.
        repo_root: Shorthand for ``repos=[<folder name>]`` when ``repos`` is not given, as
            every other tool takes ``repo_root``. Names the calling repo.
        detail_level: Deprecated, ignored.
        include_repo_list: Feign/JS: ``repos_searched_total`` is always the count of repos read;
            ``repos_searched`` (the names) is returned only for 10 repos or fewer, or when this
            is True. ``skipped_repos`` is always listed in full. Default: False.
        path_prefix: ``awssdk`` and ``stepfunction`` only. Keep rows whose ``file`` is this
            repo-relative path or lies below it (``mcp/``). Applied before paging.
        source: ``awssdk`` only. Keep rows whose ``source`` symbol equals this, ends with it
            after a ``.``, or lies below it. Applied before paging.
        machine: ``stepfunction`` only. Keep rows of this state machine (exact name), applied
            before paging.
        include_tests: ``awssdk`` only (unlike the ``include_tests`` of other tools, the
            default here is True). Every row has ``is_test``. True keeps test rows and changes
            no count; False hides them and the reply's ``tests_hidden`` and summary say how
            many. A cursor is tied to all four filters. The four are refused for other origins.
        max_results_per_repo: Maximum rows per client repo. Default: 20.
    """
    if repo_root and not repos:
        repos = [Path(repo_root).name]
    used: list[str] = []
    return await _offload(
        "cross_repo_requests_tool",
        lambda: cross_repo_requests_func(
            repos=repos, service=service, route=route, status=status,
            limit=_pick(max_results_per_repo, limit, "limit", used, alias_default=20),
            max_results=max_results, origin=origin, cursor=cursor,
            include_repo_list=include_repo_list, path_prefix=path_prefix, source=source,
            machine=machine, include_tests=include_tests,
        ),
        None,
        provenance=False,
        deprecated=used,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def pr_blast_radius_tool(
    pr: Optional[int] = None,
    head: Optional[str] = None,
    base: Optional[str] = None,
    depth: int = 4,
    include_external: bool = True,
    repo_root: Optional[str] = None,
    files_limit: int = 50,
    cursor: Optional[str] = None,
    detail_level: str = "standard",
    max_depth: Optional[int] = None,
    max_files: Optional[int] = None,
) -> dict:
    """Blast radius of a pull request, read from its changed files and the base graph.

    The graph holds the default branch, so a pull request's new files are not in it. This
    reads only the files the pull request touches, straight from Git, parses them in memory
    and compares them with the base graph. Nothing is written to the graph. It reports, per
    file, the symbols changed, added and removed and what reaches the changed ones; the
    routes the pull request adds or removes; the endpoints affected; the client calls in
    the other registered repos that reach them; migrations the pull request adds; and
    changed members no test names. A stacked pull request should pass its parent branch as
    ``base``; the result then also says how many files differ from the default branch.

    Scope: with no ``pr`` and no ``head`` this reviews the last commit (HEAD~1..HEAD), and
    ``base`` widens the range (for example ``base="HEAD~20"``). The reply carries a
    ``scope`` object (``kind``, ``base``, ``head``, ``files_considered``, ``reason``) and a
    ``note`` on how to widen it. A named pull request or head reports ``scope.kind:
    "explicit"``. In a one-commit repository there is no parent to compare with and the
    reply says so. Every change tool follows this rule.

    Args:
        pr: A pull request number. The server fetches ``refs/pull/<pr>/head`` from the
            checkout's ``origin`` into a temporary repository that is removed afterwards.
        head: A ref or commit to read the new files from, when no ``pr`` is given.
            A full commit SHA, or a branch the checkout lacks, is fetched from origin first.
        base: The branch the pull request merges into. Default: the remote's default branch.
            With no ``pr`` and no ``head`` it is the start of the range ending at HEAD.
            A commit id works too. The reply says what was compared: ``base_resolved``,
            ``head_resolved`` and ``merge_base`` (full commit ids) and ``base_kind``
            (``branch``, ``commit`` or ``default``).
        depth: Deprecated alias of max_depth.
        include_external: Join the affected endpoints to the client calls of the other
            registered repos. Default: True.
        repo_root: Absolute path of a registered repo (list_repos_tool). Required on the
            multi-repo server; otherwise auto-detected.
        detail_level: Deprecated, ignored.
        files_limit: Deprecated alias of max_files. Default: 50.
        cursor: The ``next_cursor`` of a previous reply, to read the next page of ``files``
            and of every list above (``offset`` is the index of the first file row, set
            after the first page). Refused for other ``pr``, ``head``, ``base``, ``depth``
            or ``include_external``, or if the rows differ now. A later page says so in
            ``continuation_note`` and leaves out ``external_info``.
        max_depth: Hops the reach walk follows from a changed symbol. Default: 4. Values
            above 6 are clamped to 6.
        max_files: Rows per list per page: ``files`` and each of ``contract_changes``,
            ``endpoints``, ``same_file_endpoints``, ``config_changes``,
            ``external_callers`` and ``schema_changes``. Default: 50. Values above 200 are
            clamped to 200. Each list's ``*_total`` is the full count and its ``*_truncated``
            says whether more remain.

    Returns the blast radius; ``next_cursor`` is present while any list has more rows.
    ``size`` grades this pull request alone (``band`` small to very_large, its ``drivers``, the
    raw ``fan_out`` and ``lines`` numbers with their share of the changed files and of the
    repo's code); ``change_kind`` reads it as ``breaking``, ``additive`` or ``internal`` with a
    reason per rule that fired. Neither is relative to the repo's history.
    ``stage_ms`` times the call (``scope_fetch``, ``scope_diff``, ``scope_parse``; a cached
    repeat reports them 0). ``files_not_indexed_read`` counts changed files the graph lacks
    that were read from Git, ``files_not_indexed`` those that could not be parsed.
    """
    root = _resolve_repo_root(repo_root)
    used: list[str] = []
    return await _offload(
        "pr_blast_radius_tool",
        lambda: pr_blast_radius_func(
            pr=pr, head=head, base=base,
            depth=_pick(max_depth, depth, "depth", used, alias_default=4),
            include_external=include_external, repo_root=root,
            files_limit=_pick(max_files, files_limit, "files_limit", used, alias_default=50),
            cursor=cursor,
        ),
        root,
        deprecated=used,
    )


@mcp.prompt()
def review_changes(base: str = "HEAD~1") -> list[Message]:
    """Pre-commit review workflow using detect_changes, affected_flows, and test gaps.

    Produces a structured code review with risk levels and actionable findings.

    Args:
        base: Git ref to diff against. Default: HEAD~1.
    """
    return _resolve_attr("review_changes_prompt")(base=base)


@mcp.prompt()
def architecture_map() -> list[Message]:
    """Architecture documentation using communities, flows, and Mermaid diagrams.

    Generates a comprehensive architecture map with module summaries and coupling warnings.
    """
    return _resolve_attr("architecture_map_prompt")()


@mcp.prompt()
def debug_issue(description: str = "") -> list[Message]:
    """Guided debugging using search, flow tracing, and recent changes.

    Systematic debugging workflow that traces execution paths and identifies root causes.

    Args:
        description: Description of the issue to debug.
    """
    return _resolve_attr("debug_issue_prompt")(description=description)


@mcp.prompt()
def onboard_developer() -> list[Message]:
    """New developer orientation using stats, architecture, and critical flows.

    Creates an onboarding guide covering codebase structure, key modules, and patterns.
    """
    return _resolve_attr("onboard_developer_prompt")()


@mcp.prompt()
def pre_merge_check(base: str = "HEAD~1") -> list[Message]:
    """PR readiness check with risk scoring, test gaps, and dead code detection.

    Produces a merge readiness report with risk assessment and recommendations.

    Args:
        base: Git ref to diff against. Default: HEAD~1.
    """
    return _resolve_attr("pre_merge_check_prompt")(base=base)


def _apply_tool_filter(tools: str | None = None) -> None:
    """Remove tools not listed in the allow-list.

    Accepts a comma-separated string of tool names to keep.  When set,
    every registered MCP tool whose name is **not** in the list is
    removed via ``FastMCP.remove_tool()``.

    The allow-list can be supplied in two ways (first match wins):

    1. ``tools`` argument (from ``serve --tools ...``).
    2. ``CRG_TOOLS`` environment variable.

    When neither is set, all tools remain available.

    This is useful for token-constrained environments: CRG exposes 28+
    tools by default (~8k description tokens per LLM turn).  Filtering
    to a working set of 5-10 tools can reduce overhead by 70-85%.

    Example::

        # via CLI
        code-review-graph serve --tools query_graph_tool,semantic_search_nodes_tool

        # via env var
        CRG_TOOLS=query_graph_tool,semantic_search_nodes_tool
    """
    import asyncio

    raw = tools or os.environ.get("CRG_TOOLS")
    if not raw:
        return
    allowed = {t.strip() for t in raw.split(",") if t.strip()}
    if not allowed:
        return
    # FastMCP >=3 exposes tool enumeration via the async ``list_tools``
    # method.  ``_apply_tool_filter`` is typically called from
    # ``main()`` before the MCP event loop starts, but tests may invoke
    # it from within a running event loop — in that case ``asyncio.run``
    # raises ``RuntimeError``.  Fall back to running the coroutine on a
    # dedicated short-lived loop in a worker thread.  Earlier code path
    # relied on ``mcp._tool_manager._tools`` which is a private
    # attribute that was removed in fastmcp>=3.0.
    def _list_tool_names() -> list[str]:
        coro_factory = mcp.list_tools
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return [t.name for t in asyncio.run(coro_factory())]
        import concurrent.futures

        def _runner() -> list[str]:
            return [t.name for t in asyncio.run(coro_factory())]

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(_runner).result()

    for name in _list_tool_names():
        if name not in allowed:
            mcp.local_provider.remove_tool(name)



def main(
    repo_root: str | None = None,
    tools: str | None = None,
    auto_watch: bool = False,
    *,
    transport: str = "stdio",
    host: str | None = None,
    port: int | None = None,
    multi_repo: bool = False,
) -> None:
    """Run the MCP server (stdio or HTTP).

    On Windows, Python 3.8+ defaults to ``ProactorEventLoop``, which
    interacts poorly with ``concurrent.futures.ProcessPoolExecutor``
    (used by ``full_build``) over a stdio MCP transport — the combination
    produces silent hangs on ``build_or_update_graph_tool`` and
    ``embed_graph_tool``. Switching to ``WindowsSelectorEventLoopPolicy``
    before fastmcp starts its loop avoids the deadlock.
    See: #46, #136

    Args:
        repo_root: Default repository root for all tool calls.
        tools: Comma-separated list of tool names to expose.
            Falls back to ``CRG_TOOLS`` env var.  When unset, all
            tools are available.
        auto_watch: Start filesystem watcher in a background daemon thread
            while the MCP server runs.
        transport: ``"stdio"`` (default) or ``"streamable-http"`` for local HTTP.
        host: Bind address when using HTTP (required for HTTP; set by CLI).
        port: Port when using HTTP (required for HTTP; set by CLI).
        multi_repo: Serve every registered repository over HTTP. Each call
            must then name one in ``repo_root``; there is no default (#607).
    """
    global _default_repo_root, _multi_repo
    root: Path | None = None
    if multi_repo:
        if transport != "streamable-http":
            raise ValueError("multi_repo needs the HTTP transport (serve --http)")
        if repo_root:
            raise ValueError(
                "multi_repo serves the repositories in the registry and takes no repo_root"
            )
        if auto_watch:
            raise ValueError(
                "multi_repo cannot auto-watch; the daemon "
                "(code-review-graph daemon) watches several repositories"
            )
        if os.environ.get("CRG_DATA_DIR", "").strip():
            raise ValueError(
                "multi_repo cannot be combined with CRG_DATA_DIR, which would put "
                "every repository's graph in one database; use per-repository "
                "Registry data_dir entries instead"
            )
        _default_repo_root = None
        if not Registry().list_repos():
            logger.warning(
                "No repositories are registered, so every call will be refused "
                "until one is: code-review-graph register <path>"
            )
    else:
        root = Path(repo_root) if repo_root else find_project_root()
        _default_repo_root = str(root)
    _apply_tool_filter(tools)

    previous_stdio_state = _incremental._MCP_STDIO_ACTIVE
    _incremental._MCP_STDIO_ACTIVE = transport == "stdio"
    previous_instructions = mcp.instructions
    _multi_repo = multi_repo
    if multi_repo:
        mcp.instructions = SERVER_INSTRUCTIONS + MULTI_REPO_INSTRUCTIONS
    watch_store: GraphStore | None = None
    watch_thread: threading.Thread | None = None
    watch_stop = threading.Event()
    warmer = None
    try:
        if multi_repo:
            from .cross_repo_warmup import start_git_warmup, start_warmup

            warmer = start_warmup()
            start_git_warmup()
        if auto_watch and root is not None:
            from .postprocessing import run_post_processing

            watch_store = GraphStore(get_db_path(root))
            watch_thread = start_watch_thread(
                root, watch_store, daemon=True,
                on_files_updated=run_post_processing, stop_event=watch_stop,
            )
            if watch_thread is None:
                logger.warning("Auto-watch was requested but could not be started")

        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
            # Pre-warm sentence-transformers on the main thread before fastmcp's
            # event loop starts. Lazy-loading ``torch`` + tokenizers inside an
            # executor worker thread deadlocks ``semantic_search_nodes_tool`` on
            # Windows stdio MCP (DLL init / OpenMP thread-pool registration grabs
            # locks the loop needs). #385 added ``asyncio.to_thread`` to peer
            # tools but cannot fix this case — the dangerous initialization has
            # to happen on the main thread before any worker thread is spawned.
            from .embeddings import prewarm_local_embeddings

            prewarm_local_embeddings()

        if transport == "stdio":
            # Stdio MCP must keep stdout strictly JSON-RPC. FastMCP's banner/update
            # notices corrupt the handshake stream on clients like Codex CLI.
            mcp.run(transport="stdio", show_banner=False)
        elif transport == "streamable-http":
            if host is None or port is None:
                raise ValueError("streamable-http transport requires host and port")
            # Validate Host/Origin on the loopback HTTP endpoint. Without it a web
            # page the user visits can point a hostname it controls at 127.0.0.1
            # (DNS rebinding) and drive the tools, which read the user's code.
            # Non-browser MCP clients send no Origin and are unaffected; see
            # code_review_graph.http_origin_guard.
            from .http_access_log import build_client_log_middleware
            from .http_origin_guard import build_http_middleware

            mcp.run(
                transport="streamable-http",
                host=host,
                port=port,
                middleware=[
                    *build_client_log_middleware(),
                    *build_http_middleware(host, port),
                ],
            )
        else:
            raise ValueError(f"unsupported transport: {transport!r}")
    finally:
        try:
            if warmer is not None:
                warmer.stop()
            if watch_thread is not None:
                watch_stop.set()
                # watch() joins its debouncer before returning. A timed join
                # could leave it using the store after close(), so wait until
                # all watcher work has actually finished (#1121).
                watch_thread.join()
            if watch_store is not None:
                watch_store.close()
        finally:
            _incremental._MCP_STDIO_ACTIVE = previous_stdio_state
            _multi_repo = False
            mcp.instructions = previous_instructions


if __name__ == "__main__":
    main()
