"""Tool 32: pr_blast_radius_func."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Optional

from .. import feign_links as fl
from .. import pr_blast_radius as pbr
from .. import pr_change_kind as pck
from ..endpoint_index import attach as attach_endpoints
from ..errors import ChangeDiscoveryError
from ..graph import _sanitize_name
from ..incremental import get_changed_files
from ..paging import CursorError, Page, content_stamp, make_scope, paginate_groups, shown_range
from ..pr_scope_cache import cached_pull_request
from ._common import _error_response, _get_store, _validate_positive_int
from .change_scope import (
    KIND_LAST_COMMIT,
    LAST_COMMIT_REASON,
    build_scope,
    record_explicit_scope,
    record_scope,
    resolve_last_commit,
    scoped,
)
from .path_resolve import resolve_graph_file_paths_with_unmatched

logger = logging.getLogger(__name__)

_MAX_FILES_SHOWN = 50
#: Most file rows one page may hold, whatever ``files_limit`` asks for.
_MAX_FILES_PER_PAGE = 200
_CONTINUATION_NOTE = (
    "later page: files, contract_changes, endpoints, same_file_endpoints, config_changes, "
    "external_callers and schema_changes each continue where the previous page stopped; "
    "external_info is on the first page only"
)
#: The lists that page with ``files``, in the order of ``lists`` in ``_build_result``.
_PAGED_LISTS = (
    "contract_changes", "endpoints", "same_file_endpoints", "config_changes",
    "external_callers", "schema_changes",
)
_MAX_NAMES_PER_FILE = 12
_MAX_DEPTH = 6
_CONFIG_CHANGES = ("added", "changed", "removed")


def _config_rows(reports: list[pbr.FileReport]) -> list[dict[str, Any]]:
    """Every config path a pull request adds, changes or removes, one row each."""
    rows: list[dict[str, Any]] = []
    for report in reports:
        for change, node in report.config:
            rows.append({
                "file": _sanitize_name(report.path), "change": change, "kind": node.kind,
                "path": _sanitize_name(node.name), "line": node.line_start,
                "value_type": _sanitize_name(str(node.extra.get("value_type") or "")),
            })
    return rows


def _config_summary(rows: list[dict[str, Any]]) -> str:
    counts = {k: sum(1 for r in rows if r["change"] == k) for k in _CONFIG_CHANGES}
    return (
        f" {len(rows)} config path(s) changed ({counts['added']} added, "
        f"{counts['changed']} changed, {counts['removed']} removed)."
    )


def _names(values: list[str]) -> list[str]:
    shown = [_sanitize_name(v) for v in dict.fromkeys(values)]
    return shown[:_MAX_NAMES_PER_FILE]


def _route_key(server: fl.ServerEndpoint) -> tuple[str, str]:
    return (server.http_method.upper(), fl.normalize_route(server.route))


def _endpoint_row(server: fl.ServerEndpoint, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "http_method": _sanitize_name(server.http_method),
        "route": _sanitize_name(server.route),
        "file": _sanitize_name(server.file) if server.file else None,
        "line": server.line,
    }
    row.update(extra)
    return row


def _own_entry(all_repos: list[dict[str, Any]], root: Path) -> Optional[int]:
    for index, entry in enumerate(all_repos):
        try:
            if Path(entry["path"]).resolve() == root.resolve():
                return index
        except OSError:
            continue
    return None


def _external_callers(
    root: Path, affected: list[fl.ServerEndpoint],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Client calls in the other registered repos that reach one of *affected*.

    Reads every other repo's stored endpoint index (``endpoint_index.py``), the same data
    ``cross_repo_requests_tool`` joins. Returns ``(rows, info)``; ``info`` says how many repos
    were read and how many could not be.
    """
    from ..registry import Registry
    from .registry_tools import _load_endpoints, _repo_label, endpoint_loads

    info: dict[str, Any] = {"repos_read": 0, "unreadable": 0}
    if not affected:
        return [], info
    loads_before = endpoint_loads()
    calls_scanned = 0
    all_repos = Registry().list_repos()
    own = _own_entry(all_repos, root)
    index = fl.ServerIndex(affected)
    own_names = {fl.normalize_service_name(root.name)}
    if own is not None:
        own_names.add(fl.normalize_service_name(_repo_label(all_repos[own])))
    rows: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for position, entry in enumerate(all_repos):
        if position == own:
            continue
        clients, _servers, why, _source = _load_endpoints(entry)
        if why:
            info["unreadable"] += 1
            continue
        info["repos_read"] += 1
        calls_scanned += len(clients)
        for call in clients:
            if fl.unmatchable_reason(call) is not None:
                continue
            if call.origin == "js":
                result = fl.link_js_call(call, index)
            elif call.service and fl.normalize_service_name(call.service) in own_names:
                result = fl.link_call(call, affected)
            else:
                continue
            if result.status not in (fl.MATCHED, fl.AMBIGUOUS):
                continue
            key = (call.repo, call.file, call.line, call.http_method, call.route)
            if key in seen:
                continue
            seen.add(key)
            target = result.candidates[0] if result.candidates else None
            rows.append({
                "client_repo": _sanitize_name(call.repo),
                "file": _sanitize_name(call.file) if call.file else None,
                "line": call.line,
                "origin": call.origin,
                "http_method": _sanitize_name(call.http_method),
                "route": _sanitize_name(call.route),
                "status": result.status,
                "confidence": result.confidence,
                "reaches": _sanitize_name(f"{target.http_method} {target.route}")
                if target else None,
            })
    rows.sort(key=lambda r: (r["client_repo"], r["file"] or "", r["line"] or 0))
    # Cost of the join: client calls looked at, and repos read from their graph because the
    # in-process memo had no current copy (approximate while other calls run).
    info["calls_scanned"] = calls_scanned
    info["repos_reread"] = max(0, endpoint_loads() - loads_before)
    return rows, info


def resolved_commit_fields(
    loaded: dict[str, Any], base_arg: str | None, last_commit: bool = False,
) -> dict[str, Any]:
    """The commits one comparison used, so a caller can repeat it exactly.

    ``base_resolved`` and ``head_resolved`` are the full commit ids of the two sides.
    ``merge_base`` is the commit they last share (null when Git cannot say, as in a shallow
    clone); ``compared_from`` names the side the changed files were diffed from: the merge
    base when Git has it, else the base itself. ``base_kind`` says what ``base`` was:
    ``branch`` (a branch name was passed), ``commit`` (a commit id was passed, or the last
    commit's parent was used) or ``default`` (nothing was passed: the remote's default
    branch).
    """
    base_sha = loaded.get("base_ref")
    common = loaded.get("merge_base")
    if last_commit:
        kind = "commit"
    elif not base_arg:
        kind = "default"
    elif pbr._COMMIT_RE.fullmatch(base_arg) or pbr._ABBREVIATED_SHA.fullmatch(base_arg):
        # The same test ``_fetch_base`` uses to read ``base`` as a commit id first.
        kind = "commit"
    else:
        kind = "branch"
    return {
        "base_resolved": base_sha,
        "head_resolved": loaded.get("head_sha"),
        "merge_base": common,
        "compared_from": "merge_base" if common and loaded.get("merge_based", True) else "base",
        "base_kind": kind,
    }


def compared_sentence(fields: dict[str, Any]) -> str:
    """One sentence naming the commits compared (short ids; the fields hold the full ones)."""
    base, head = fields.get("base_resolved"), fields.get("head_resolved")
    if not base or not head:
        return ""
    common = fields.get("merge_base")
    kind = {
        "default": "the default branch", "branch": "the base branch",
        "commit": "the base commit",
    }.get(str(fields.get("base_kind")), "the base")
    shared = (
        f"merge base {str(common)[:12]}" if common
        else "no merge base known, so the two were compared directly"
    )
    return f"\nCompared head {str(head)[:12]} with {kind} at {str(base)[:12]} ({shared})."


def _base_fields(loaded: dict[str, Any], base_given: bool, last_commit: bool) -> dict[str, Any]:
    """The base the pull request was compared with: ``base_sha`` and ``base_ref`` (read-only Git).

    ``base_sha`` is the commit the files were compared against. ``base_ref`` is the branch
    name: the one the caller passed, else the remote's default branch as Git records it
    locally (``base_ref_source`` says which). Git does not record which branch a pull request
    targets, only GitHub does, so a pull request into a non-default branch needs ``base``
    to be named. With the last commit as scope there is no base branch: ``base_ref`` is null.
    """
    sha = loaded.get("base_ref")
    name = _sanitize_name(str(loaded.get("base_name") or ""))
    out: dict[str, Any] = {"base_sha": sha}
    if last_commit:
        out.update(
            base_ref=None,
            base_ref_reason="no pull request or head was given: the last commit was compared "
                            "with its parent, so there is no base branch",
        )
    elif not name:
        out.update(base_ref=None, base_ref_reason="Git did not give a base branch name")
    else:
        out["base_ref"] = name
        out["base_ref_source"] = "requested" if base_given else "default_branch"
        if not base_given:
            out["base_ref_note"] = (
                "the remote's default branch; Git does not record the branch a pull request "
                "targets, so pass base for a pull request into another branch"
            )
    return out


@scoped
def pr_blast_radius_func(
    pr: int | None = None,
    head: str | None = None,
    base: str | None = None,
    depth: int = pbr.DEFAULT_DEPTH,
    include_external: bool = True,
    repo_root: str | None = None,
    files_limit: int = _MAX_FILES_SHOWN,
    cursor: str | None = None,
    max_depth: int | None = None,
    max_files: int | None = None,
) -> dict[str, Any]:
    """Blast radius of a pull request from its changed files, reached through the base graph.

    [REVIEW] The graph holds the default branch, so a pull request's new files are not in it.
    This reads only the files the pull request touches, straight from Git, parses them in memory
    and compares them with the base graph: which symbols changed, were added or were removed,
    what reaches the changed ones, the routes added or removed, the endpoints affected, the
    client calls in other registered repos that reach those endpoints, migrations the pull
    request adds, and changed members no test names. Nothing is written to the graph.

    Args:
        pr: A pull request number. The server fetches ``refs/pull/<pr>/head`` from the
            checkout's ``origin`` into a temporary repository that is removed afterwards.
        head: A ref or commit to read the new files from, when no ``pr`` is given.
            A full commit SHA, or a branch the checkout lacks, is fetched from origin first.
        base: The branch the pull request merges into (a branch name, or with ``pr`` a
            full 40-character commit SHA, fetched by value; an abbreviated SHA the checkout
            lacks cannot be fetched, so pass a branch). Default: the remote's default
            branch. With no ``pr`` and no ``head`` the last commit (HEAD~1..HEAD) is used
            and ``scope`` says so; ``base`` then widens the range. A stacked pull request
            should name its parent branch; the result then also says how many files differ
            from the default branch.
        depth: Hops the reach walk follows from a changed symbol (default 4, at most 6).
        include_external: Join the affected endpoints to the client calls of the other
            registered repos (default True).
        repo_root: Repository root path. Auto-detected if omitted.
        files_limit: File rows per page (default 50, at most 200).
        max_depth: Canonical name for ``depth``; wins when both are given.
        max_files: Canonical name for ``files_limit``; wins when both are given.
        cursor: The ``next_cursor`` of a previous reply, to read the next page of ``files``.
            Refused for other ``pr``, ``head``, ``base``, ``depth`` or ``include_external``
            values, or when the changed files differ now. A later page leaves out the other
            lists (see ``continuation_note``).
    """
    if max_depth is not None:
        depth = max_depth
    if max_files is not None:
        files_limit = max_files
    _validate_positive_int(depth, "max_depth" if max_depth is not None else "depth")
    _validate_positive_int(
        files_limit, "max_files" if max_files is not None else "files_limit",
    )
    depth = min(depth, _MAX_DEPTH)
    scope = make_scope(
        "pr_blast_radius_tool", pr=pr, head=head, base=base, depth=depth,
        include_external=include_external,
    )
    t_call = time.perf_counter()
    cpu_call = time.thread_time()
    store, root = _get_store(repo_root)
    # ``*_cpu`` is this thread's CPU time for the same stage as the wall time beside it: the
    # difference is time spent waiting (a network file system, a subprocess, another process).
    stage_ms: dict[str, int] = {
        "store_open": int((time.perf_counter() - t_call) * 1000),
        "store_open_cpu": int((time.thread_time() - cpu_call) * 1000),
    }

    def with_stage_ms(reply: dict[str, Any]) -> dict[str, Any]:
        """The same timing field ``get_impact_radius_tool`` returns (milliseconds)."""
        stage_ms["total"] = int((time.perf_counter() - t_call) * 1000)
        reply["stage_ms"] = dict(stage_ms)
        return reply

    head_given = bool(head)
    try:
        if pr is None and not head:
            # No pull request named: review the last commit, as every change tool does.
            parent, head, scope_notes = resolve_last_commit(root)
            if base is None and scope_notes:
                if cursor:
                    raise CursorError(
                        "cursor was made for a different query (nothing to compare now); "
                        "call again without a cursor to start over"
                    )
                # No parent commit to compare with, so there is no base to read the old
                # files from; say so instead of guessing.
                files = get_changed_files(root, parent, require_vcs=True)
                record_scope(build_scope(
                    KIND_LAST_COMMIT, base=parent, head=head, files_considered=len(files),
                    reason=LAST_COMMIT_REASON + "; reviewing the last commit",
                    analysed=False,
                ))
                return with_stage_ms({
                    "status": "ok",
                    "summary": (
                        f"Nothing to compare: {scope_notes[0]} A blast radius needs a parent "
                        "commit; use get_impact_radius_tool or pass changed_files, pr or head."
                    ),
                    "already_merged": False, "files": [], "total_files": 0,
                    "notes": scope_notes,
                    "base_sha": None, "base_ref": None,
                    "base_ref_reason": "there is no parent commit to compare with",
                    "base_resolved": None, "head_resolved": None, "merge_base": None,
                    "base_kind": "commit",
                })
            last_commit = base is None
            base = base or parent
        else:
            last_commit = False
        base_given = base is not None and not last_commit
        t_scope, cpu_scope = time.perf_counter(), time.thread_time()
        loaded = load_pull_request(store, str(root), pr, head, base, depth)
        stage_ms["scope"] = int((time.perf_counter() - t_scope) * 1000)
        stage_ms["scope_cpu"] = int((time.thread_time() - cpu_scope) * 1000)
        # Parts of the load: fetch, diff, parse; a repeat served from the cache reports
        # them as 0 with ``ls_remote`` and ``cached``.
        for key, value in (loaded.get("timings") or {}).items():
            stage_ms[f"scope_{key}"] = value
        base_info = _base_fields(loaded, base_given, last_commit)
        base_info.update(resolved_commit_fields(loaded, base, last_commit))
        if loaded.get("scope_cache"):
            # Why the scope was or was not served from the cache (see ``pr_scope_cache``).
            base_info["scope_cache"] = loaded["scope_cache"]
        if last_commit:
            # The parent commit is not a branch the caller named, so the "stacked pull
            # request" comparison with the default branch does not apply.
            loaded["notes"] = [
                n for n in loaded["notes"] if not n.startswith("Compared with the base branch")
            ]
        if not last_commit:
            source = "pull_request" if pr is not None else ("head" if head_given else "base")
            record_explicit_scope(
                source, len(loaded["changes"]), base=loaded["base_ref"],
                head=loaded["head_sha"],
            )
        else:
            record_scope(build_scope(
                KIND_LAST_COMMIT, base=loaded["base_ref"], head=loaded["head_sha"],
                files_considered=len(loaded["changes"]),
                reason=LAST_COMMIT_REASON + "; reviewing the last commit",
            ))
        if loaded["found"] is None:
            if cursor:
                raise CursorError(
                    "cursor was made for a different query (no files differ now); "
                    "call again without a cursor to start over"
                )
            return with_stage_ms({
                "status": "ok",
                "summary": no_change_summary(
                    loaded, "No files differ between the base and the head.",
                ),
                "already_merged": loaded["already_merged"],
                "files": [], "total_files": 0, "notes": loaded["notes"],
                **base_info,
            })
        t_build, cpu_build = time.perf_counter(), time.thread_time()
        result = _build_result(
            root, loaded["found"], loaded["changes"], loaded["notes"], include_external, depth,
            files_limit=files_limit, cursor=cursor, scope=scope, stages=stage_ms,
        )
        result.update(base_info)
        if loaded.get("stacked") and not last_commit:
            result["stacked"] = True
        t_part = time.perf_counter()
        _attach_history_percentiles(result, str(root), loaded["base_ref"])
        stage_ms["build_history"] = int((time.perf_counter() - t_part) * 1000)
        result["summary"] += compared_sentence(base_info)
        t_part = time.perf_counter()
        result.update(_not_indexed_counts(store, root, loaded["found"]["files"]))
        stage_ms["build_not_indexed"] = int((time.perf_counter() - t_part) * 1000)
        t_part = time.perf_counter()
        if not cursor:
            _attach_unit_dependents(store, root, loaded["changes"], result)
            _attach_name_links(
                store, root, loaded["changes"], loaded["found"]["files"], result,
                include_external,
            )
        stage_ms["build_units"] = int((time.perf_counter() - t_part) * 1000)
        stage_ms["build_reply"] = int((time.perf_counter() - t_build) * 1000)
        stage_ms["build_reply_cpu"] = int((time.thread_time() - cpu_build) * 1000)
        return with_stage_ms(result)
    except pbr.PullRequestError as exc:
        return {"status": "error", "error": _sanitize_name(str(exc))}
    except ChangeDiscoveryError as exc:
        return _error_response(str(exc))
    finally:
        store.close()


def _attach_unit_dependents(
    store: Any, root: Path, changes: list[pbr.FileChange], result: dict[str, Any],
) -> None:
    """Add the dependents the symbol walk cannot reach, as ``get_impact_radius_tool`` does.

    The walk starts from changed symbols and follows edges. The users of a Terraform module
    are linked to one file of its folder only, and a ``uses:`` reference to a workflow or
    action is a string, so a pull request that changes a module's variables file or a
    reusable workflow read as reaching nothing. ``terraform_module_units``,
    ``workflow_users`` and ``impact_risk`` report those dependents (see
    ``impact_unit_fields``); they are absent when no changed file is of either kind.
    """
    from ..parser import normalize_file_path
    from .query import impact_unit_fields

    paths = list(dict.fromkeys(
        path for change in changes for path in (change.path, change.old_path) if path
    ))
    try:
        fields, lines = impact_unit_fields(
            store, root, [normalize_file_path(root / path) for path in paths],
        )
    except Exception as exc:  # noqa: BLE001 - an extra; the report is still useful
        logger.warning("Module and workflow dependents could not be read: %s", exc)
        return
    if not fields:
        return
    result.update(fields)
    if lines:
        result["summary"] += "\n" + lines


def _attach_name_links(
    store: Any, root: Path, changes: list[pbr.FileChange], reports: list[pbr.FileReport],
    result: dict[str, Any], include_external: bool,
) -> None:
    """Add ``terraform_name_links``: the other units that name what a changed ``.tf`` file names.

    A policy, role or other resource is looked up or attached by name or ARN, so the unit that
    does it is no caller of the unit that declares it and the symbol walk reaches neither from
    the other. The join is by exact name across this repo and, with *include_external*, the
    other registered repos (see ``terraform_name_links``). Absent when no changed file names
    a resource.
    """
    from .. import terraform_name_links as tnl
    from ..registry import Registry

    paths = list(dict.fromkeys(
        path for change in changes for path in (change.path, change.old_path) if path
    ))
    if not any(path.endswith(".tf") for path in paths):
        return
    try:
        block = tnl.changed_file_links(
            store, root, paths, [row for report in reports for row in report.terraform_rows],
            Registry().list_repos(), other_repos=include_external,
        )
    except Exception as exc:  # noqa: BLE001 - an extra; the report is still useful
        logger.warning("Terraform name links could not be read: %s", exc)
        return
    if block is None or not block["names"]:
        return
    result["terraform_name_links"] = block
    result["summary"] += "\n" + tnl.summary_line(block)


def _not_indexed_counts(
    store: Any, root: Path, reports: list[pbr.FileReport],
) -> dict[str, int]:
    """How many changed files the graph has no nodes for, as ``get_impact_radius_tool`` says it.

    ``files_not_indexed_read`` counts the ones this call read and parsed from Git (they are
    part of the answer although the graph lacks them); ``files_not_indexed`` the ones it
    could not parse, so nothing of theirs is in the answer. Both are absent at zero, and a
    deleted file is in neither: it has nothing to read.
    """
    live = [r for r in reports if r.status != "deleted"]
    # The same path matching ``get_impact_radius_tool`` uses, so the two tools agree. It
    # returns the unmatched paths made safe to print, so compare them in that form.
    _matched, unmatched = resolve_graph_file_paths_with_unmatched(
        store, root, [r.path for r in live],
    )
    missing = set(unmatched)
    absent = [r for r in live if _sanitize_name(r.path).replace("\n", " ") in missing]
    read = sum(1 for r in absent if r.parsed)
    unread = len(absent) - read
    out: dict[str, int] = {}
    if read:
        out["files_not_indexed_read"] = read
    if unread:
        out["files_not_indexed"] = unread
    return out


def no_change_summary(loaded: dict[str, Any], default: str) -> str:
    """The answer for a pull request with no changed files: say when it is already merged."""
    if not loaded.get("already_merged"):
        return default
    base = _sanitize_name(str(loaded.get("base_name") or "")) or "the base"
    return (
        f"Pull request already merged into {base}; the graph already includes it "
        "(its head commit is an ancestor of the base, so no file differs)."
    )


def load_pull_request(
    store: Any, repo: str, pr: int | None, head: str | None, base: str | None, depth: int,
    *, added_only: bool = False, added_limit: int | None = None,
) -> dict[str, Any]:
    """Fetch a pull request's files and compare them with the base graph in memory.

    Shared by ``pr_blast_radius_tool`` and ``detect_changes_tool``. Returns ``found`` (the
    :func:`pbr.analyse` result, or None when no file differs), ``changes``, ``notes``,
    ``base_ref`` and ``head_sha``. Raises :class:`pbr.PullRequestError`.

    Whatever is fetched lives in a scratch repository that is removed before this returns,
    so the checkout gains no refs and no objects. Everything later code needs from Git (the
    changed files, their ranges and bytes) is read inside it and returned as plain data.

    *added_only* is for a caller that needs the changed paths and the files the pull request
    adds, not the symbol comparison (``get_impact_radius_tool``): files of other statuses are
    not parsed and the graph is not walked. *added_limit* caps how many added files are parsed.

    The result is cached per head and base commit and graph state (:mod:`pr_scope_cache`); a
    hit reports ``timings["fetch"] == 0``.
    """
    if pr is None and not head:
        raise pbr.PullRequestError("give a pull request number (pr) or a head ref (head)")

    def load() -> dict[str, Any]:
        with pbr.scratch_session(repo):
            return _load_pull_request(
                store, repo, pr, head, base, depth, added_only, added_limit,
            )

    try:
        # Round 14: a repeat for the same head, base and graph skips the fetch and the parse.
        return cached_pull_request(
            store, repo, pr, head, base, depth, added_only, added_limit, load,
        )
    except pbr.PullRequestError as exc:
        logger.warning(
            "pull request load failed repo=%r pr=%r head=%r base=%r error=%r",
            repo, pr, head, base, str(exc)[:500],
        )
        raise


def _load_pull_request(
    store: Any, repo: str, pr: int | None, head: str | None, base: str | None, depth: int,
    added_only: bool = False, added_limit: int | None = None,
) -> dict[str, Any]:
    notes: list[str] = []
    t_start = time.perf_counter()
    if pr is not None:
        base_ref, head_sha = pbr.fetch_pull_request(repo, pr, base)
    else:
        head_sha = pbr.ensure_commit(repo, head or "", "head")
        base_ref = pbr.ensure_commit(repo, base or pbr.default_branch(repo), "base")
    t_fetched = time.perf_counter()
    changes, merge_based = pbr.changed_files(repo, base_ref, head_sha)
    if len(changes) > pbr.MAX_CHANGED_FILES:
        notes.append(
            f"{len(changes)} files changed; only the first {pbr.MAX_CHANGED_FILES} were read."
        )
        changes = changes[:pbr.MAX_CHANGED_FILES]
    if not merge_based:
        notes.append(
            "Git has no merge base for the base and head (a shallow clone): the files are "
            "compared directly, so changes made on the base since they diverged can show up."
        )
    common = pbr.merge_base(repo, base_ref, head_sha)
    base_name = base or pbr.default_branch(repo)
    out: dict[str, Any] = {
        "found": None, "changes": changes, "notes": notes,
        "base_ref": base_ref, "head_sha": head_sha,
        # The head is an ancestor of the base (or is it): the graph, built at the base,
        # already holds everything the pull request holds.
        "already_merged": common is not None and common == head_sha,
        "merge_base": common, "merge_based": merge_based,
        "base_name": base_name,
        # Milliseconds: ``fetch`` (refs and objects), ``diff`` (file list, merge base),
        # ``parse`` (reads, in-memory parse, graph comparison).
        "timings": {"fetch": int((t_fetched - t_start) * 1000)},
    }
    if not changes:
        return out
    t_diff, cpu_diff = time.perf_counter(), time.thread_time()
    ranges = {} if added_only else pbr.diff_ranges(repo, base_ref, head_sha, merge_based)
    sizes = pbr.blob_sizes(repo, head_sha, [c.path for c in changes if c.status != "deleted"])
    head_reader = pbr.git_file_reader(repo, head_sha)
    base_reader = pbr.git_file_reader(repo, (common if merge_based and common else base_ref))
    # One Git process per side for the files analyse will read, not one per file.
    live = [c for c in changes if c.status != "deleted"]
    if added_only:
        wanted = [c.path for c in live if c.status == "added"]
        if added_limit is not None:
            # Some added files may fail to parse, so read a little past the limit.
            wanted = wanted[:added_limit + 20]
        head_reader.prime(wanted[:pbr.MAX_PARSED_FILES])
    else:
        head_reader.prime(
            [c.path for c in live[:pbr.MAX_PARSED_FILES]]
            + [c.path for c in live[pbr.MAX_PARSED_FILES:] if pbr.is_migration(c.path)]
        )
        base_reader.prime(
            [c.old_path or c.path for c in changes if pbr.is_config_file(c.path)][
                :pbr.MAX_CONFIG_FILES
            ]
        )
    out["found"] = pbr.analyse(
        store, repo, changes, ranges, head_reader, depth=depth, sizes=sizes,
        read_base=None if added_only else base_reader,
        added_only=added_only, added_limit=added_limit,
    )
    if not added_only:
        try:
            out["found"]["churn"] = pbr.diff_numstat(repo, base_ref, head_sha, merge_based)
        except pbr.PullRequestError:
            out["found"]["churn"] = None
        out["found"]["repo_lines"] = store.code_line_total()
    out["timings"]["diff"] = int((t_diff - t_fetched) * 1000)
    out["timings"]["parse"] = int((time.perf_counter() - t_diff) * 1000)
    # This thread's CPU time over the same span; the rest of ``parse`` is waiting on Git
    # reads and the file system. ``cached_pull_request`` reports 0 for a hit.
    out["timings"]["parse_cpu"] = int((time.thread_time() - cpu_diff) * 1000)
    stacked = _stacked_note(repo, base_ref, head_sha, base)
    if stacked:
        notes.append(stacked)
        out["stacked"] = True
    return out


def _attach_history_percentiles(result: dict[str, Any], repo: str, base_ref: str) -> None:
    """``size.p90``: the repository's 90th percentile of lines and files changed over its last
    merged pull requests, when Git history has enough of them."""
    try:
        p90 = pck.size_percentiles(pbr.recent_change_sizes(repo, base_ref))
    except Exception as exc:  # noqa: BLE001 - the percentiles are optional context
        logger.warning("Repository size history could not be read: %s", exc)
        return
    if p90 and isinstance(result.get("size"), dict):
        result["size"]["p90"] = p90


def _stacked_note(repo: str, base_ref: str, head: str, base_given: Optional[str]) -> Optional[str]:
    if not base_given:
        return None
    try:
        default = pbr.resolve_commit(repo, pbr.default_branch(repo), "base")
    except pbr.PullRequestError:
        return None
    if base_ref == default:
        return None
    try:
        out = pbr._git(repo, "diff", "--name-only", f"{default}...{head}", "--")
    except pbr.PullRequestError:
        return None
    count = len([line for line in out.splitlines() if line])
    return (
        f"Compared with the base branch you named. Against the default branch "
        f"{count} files differ, because this pull request sits on top of other changes."
    )


def _handler_callers(
    reports: list[Any], touched: list[fl.ServerEndpoint], callers_by_route: dict[str, int],
) -> dict[tuple[str, str], int]:
    """``(file, symbol)`` to the callers in other repositories of the endpoints that symbol is
    the handler of, for each signature-changed symbol. A symbol no touched endpoint sits inside
    maps to 0. Only endpoint calls are seen."""
    result: dict[tuple[str, str], int] = {}
    for report in reports:
        for name, (first, last) in (getattr(report, "signature_spans", None) or {}).items():
            total = 0
            for server in touched:
                where = server.file or ""
                if not (where == report.path or where.endswith("/" + report.path)
                        or report.path.endswith("/" + where)):
                    continue
                if server.line is not None and first <= server.line <= last:
                    total += callers_by_route.get(
                        _sanitize_name(f"{server.http_method} {server.route}"), 0)
            result[(report.path, name)] = total
    return result


def _count_kinds(reports: list[Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for report in reports:
        kind = pck.file_kind(report.path, report.is_test_file)
        counts[kind] = counts.get(kind, 0) + 1
    return counts


_MAX_UNTESTED_MEMBERS = 500


def _untested_members(reports: list[Any]) -> list[str]:
    """``file::symbol`` of each changed function no test names, at most 500."""
    names = [f"{r.path}::{name}" for r in reports for name in r.untested]
    return names[:_MAX_UNTESTED_MEMBERS]


def _build_result(
    root: Path, found: dict[str, Any], changes: list[pbr.FileChange], notes: list[str],
    include_external: bool, depth: int,
    files_limit: int = _MAX_FILES_SHOWN, cursor: str | None = None, scope: str = "",
    stages: dict[str, int] | None = None,
) -> dict[str, Any]:
    reports = found["files"]
    head_servers = attach_endpoints(root.name, root, ([], found["endpoints_head"]))[1]
    base_servers = attach_endpoints(root.name, root, ([], found["endpoints_base"]))[1]
    reached_servers = attach_endpoints(root.name, root, ([], found["endpoints_reached"]))[1]
    touched_servers = attach_endpoints(root.name, root, ([], found["endpoints_touched"]))[1]

    head_keys = {_route_key(s): s for s in head_servers}
    base_keys = {_route_key(s): s for s in base_servers}
    contract = (
        [_endpoint_row(head_keys[k], change="route added") for k in head_keys if k not in base_keys]
        + [_endpoint_row(base_keys[k], change="route removed")
           for k in base_keys if k not in head_keys]
    )
    # Affected: a route the pull request adds or removes, an endpoint whose handler it adds
    # or changes (or whose own lines it edits), and an endpoint a changed symbol reaches.
    # The other endpoints of a changed file are listed apart: nothing about them changed.
    affected: dict[tuple[str, str], fl.ServerEndpoint] = {}
    for server in [
        *(head_keys[k] for k in head_keys if k not in base_keys),
        *(base_keys[k] for k in base_keys if k not in head_keys),
        *touched_servers, *reached_servers,
    ]:
        affected.setdefault(_route_key(server), server)
    same_file = [
        _endpoint_row(s) for s in head_servers if _route_key(s) not in affected
    ]

    external: list[dict[str, Any]] = []
    external_info: dict[str, Any] = {}
    if include_external:
        t_external, cpu_external = time.perf_counter(), time.thread_time()
        try:
            external, external_info = _external_callers(root, list(affected.values()))
        except Exception as exc:  # noqa: BLE001 - the rest of the report is still useful
            logger.warning("External callers could not be read: %s", exc)
            notes.append("The other repos' endpoints could not be read, so external callers "
                         "are missing.")
        if stages is not None:
            stages["build_external"] = int((time.perf_counter() - t_external) * 1000)
            stages["build_external_cpu"] = int((time.thread_time() - cpu_external) * 1000)
    callers_by_route: dict[str, int] = {}
    for caller in external:
        reaches = caller["reaches"] or ""
        callers_by_route[reaches] = callers_by_route.get(reaches, 0) + 1

    endpoints = [
        _endpoint_row(s, external_callers=callers_by_route.get(
            _sanitize_name(f"{s.http_method} {s.route}"), 0))
        for s in affected.values()
    ]
    config_rows = _config_rows(reports)
    files = []
    for report in sorted(reports, key=lambda r: (-r.reached, r.path)):
        row: dict[str, Any] = {
            "file": _sanitize_name(report.path), "status": report.status,
            "changed_symbols": _names(report.changed), "added_symbols": len(report.added),
            "removed_symbols": _names(report.removed), "reached": report.reached,
            "reached_tests": report.reached_tests,
            "same_repo_files": report.same_repo_files,
        }
        row["kind"] = pck.file_kind(report.path, report.is_test_file)
        if report.untested:
            row["untested"] = _names(report.untested)
        if report.note:
            row["note"] = report.note
        if report.config:
            row["config_changes"] = {
                kind: sum(1 for change, _n in report.config if change == kind)
                for kind in _CONFIG_CHANGES
            }
        files.append(row)

    if found.get("reach_truncated"):
        notes.append("The reach walks hit the per-request visit limit, so `reached` counts are "
                     "lower bounds.")
    unparsed = sum(1 for r in reports if not r.parsed)
    if unparsed:
        notes.append(f"{unparsed} file(s) could not be parsed (see each file's note); they "
                     "are listed but contribute no symbols.")
    if any(r.config_truncated for r in reports):
        notes.append("Config paths are capped per file, in all, and in the number of config "
                     "files compared; the list is not complete.")
    if any(s.file and s.file.endswith(".py") for s in head_servers):
        notes.append("Python routes are read from the changed files only; a router prefix set "
                     "in a file this pull request does not touch is not applied.")
    totals = {
        "files": len(changes),
        "parsed": found["parsed_files"],
        "symbols_changed": sum(len(r.changed) for r in reports),
        "symbols_added": sum(len(r.added) for r in reports),
        "symbols_removed": sum(len(r.removed) for r in reports),
        "reached": sum(r.reached for r in reports),
        "reached_tests": sum(r.reached_tests for r in reports),
        "endpoints": len(endpoints),
        "same_file_endpoints": len(same_file),
        "external_callers": len(external),
        "config_paths_changed": len(config_rows),
    }
    schema_rows = [
        {key: _sanitize_name(value) for key, value in row.items()} for row in found["schema"]
    ]
    # The files and the six lists page together, one cursor for all, each by at most
    # ``files_limit`` rows a page (the way ``detect_changes_tool`` pages its lists). The rows
    # are rebuilt on every call, so the stamp is a digest of the rows themselves: a cursor is
    # only honoured while every row of every list is still the same.
    parsed_reports = [r for r in reports if r.parsed]
    parsed_paths = {r.path for r in parsed_reports}
    churn = found.get("churn")
    size_info = pck.size_signal(
        totals=totals,
        churn=None if churn is None else {p: v for p, v in churn.items() if p in parsed_paths},
        changed_file_lines=sum(r.lines for r in parsed_reports),
        repo_lines=int(found.get("repo_lines") or 0),
        reached_files=sum(r.same_repo_files for r in reports),
        lower_bound=bool(found.get("reach_truncated")),
    )
    change_kind = pck.classify_change(
        reports=reports, route_rows=contract, schema_rows=schema_rows, config_rows=config_rows,
        callers_by_route=callers_by_route,
        handler_callers=_handler_callers(reports, found["endpoints_touched"], callers_by_route),
    )
    lists = [files, contract, endpoints, same_file, config_rows, external, schema_rows]
    size = min(files_limit, _MAX_FILES_PER_PAGE)
    both = paginate_groups(
        lists, size, len(lists) * size, len(lists) * _MAX_FILES_PER_PAGE, cursor,
        scope=scope, stamp=content_stamp(lists),
    )
    page = Page(list(both.groups[0]), len(files), both.group_offsets[0], both.next_cursor)
    files_more = page.offset + len(page.items) < page.total
    result: dict[str, Any] = {
        "status": "ok",
        "summary": (
            f"{totals['files']} files: {totals['symbols_changed']} symbols changed, "
            f"{totals['symbols_added']} added, {totals['symbols_removed']} removed; "
            f"{totals['endpoints']} endpoints affected, {totals['external_callers']} "
            "external callers."
            + (_config_summary(config_rows) if config_rows else "")
            + (
                f" {len(same_file)} other endpoint(s) in changed files are not affected "
                "(see same_file_endpoints)."
                if same_file else ""
            )
            + (f" Files{shown_range(page).lstrip(',')}." if files_more or page.offset else "")
            + f" Size: {size_info['band']}. Change: {change_kind['kind']}."
        ),
        "depth": depth,
        "totals": totals,
        "size": size_info,
        "change_kind": change_kind,
        "file_kinds": _count_kinds(reports),
        "untested_members": _untested_members(reports),
        "untested_members_total": sum(len(r.untested) for r in reports),
        "files": page.items,
        "files_total": page.total,
        "files_truncated": files_more,
        **page.fields(),
        "notes": notes,
    }
    for index, name in enumerate(_PAGED_LISTS, start=1):
        shown = list(both.groups[index])
        result[name] = shown
        result[f"{name}_total"] = len(lists[index])
        result[f"{name}_truncated"] = both.group_offsets[index] + len(shown) < len(lists[index])
    if any(r.config_truncated for r in reports):
        result["config_changes_truncated"] = True
    if cursor:
        result["continuation_note"] = _CONTINUATION_NOTE
    else:
        result["external_info"] = external_info
    return result
