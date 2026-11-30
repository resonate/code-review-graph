"""Tools 17, 18: refactor_func, apply_refactor_func."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from ..analysis_snapshot import cached_on_snapshot
from ..dead_code_text import (
    GROUP_BY_VALUES,
    MAX_TEXT_CHECK_ROWS,
    group_rows,
)
from ..dead_code_text import check_text as run_text_check
from ..graph_counts import graph_stamp
from ..hints import generate_hints, get_session
from ..incremental import find_project_root
from ..paging import make_scope, paginate, shown_range
from ..refactor import (
    DEAD_CODE_CONFIDENCE,
    DEAD_CODE_SQL_CONFIDENCE,
    DEAD_CODE_SQL_KIND_GROUPS,
    annotate_dead_code,
    apply_refactor,
    dead_code_kind_group,
    find_dead_code,
    is_sql_dead_code_row,
    rename_edit_list,
    rename_preview,
    source_signature,
    suggest_refactorings,
)
from ._common import (
    _get_store,
    _validate_positive_int,
    _validate_repo_root,
)

# ---------------------------------------------------------------------------
# Tool 17: refactor_tool  [REFACTOR]
# ---------------------------------------------------------------------------

# Hard ceiling. Dead-code and suggestion lists grow with the repository:
# an uncapped ``dead_code`` sweep returned ~47k tokens on this repo alone.
_MAX_REFACTOR_RESULTS = 150


def _dead_code_rows(
    store: Any, kind: str | None, file_pattern: str | None, root: Any,
) -> list[dict[str, Any]]:
    """Every dead-code row, computed once per graph state and reused by every page.

    The key holds ``kind``, ``file_pattern`` and ``root`` (the arguments that change the
    row set) plus the graph path and file state (added by ``cached_on_snapshot``).
    ``find_dead_code`` also reads source files that are not in the graph: JS/TS sources,
    the first lines of each candidate file (ANTLR header) and the repo-root config files.
    It reports every path it looked at, and the cached entry stores their size and mtime.
    A hit is used only while those still match; otherwise the rows are recomputed on the
    live store and not cached, so the reply equals the uncached one even after a source
    edit that the graph has not seen.
    """
    def compute() -> tuple[list[dict[str, Any]], set[str], Any]:
        reads: set[str] = set()
        rows = find_dead_code(
            store, kind=kind, file_pattern=file_pattern, root=root, source_reads=reads,
        )
        return rows, reads, source_signature(reads)

    rows, reads, signature = cached_on_snapshot(
        store, "dead_code", (kind, file_pattern, str(root)), compute,
    )
    if source_signature(reads) != signature:
        return find_dead_code(store, kind=kind, file_pattern=file_pattern, root=root)
    return rows

def _annotate_and_count(
    store: Any, rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, int], int]:
    """Annotated copies of *rows* plus the whole-list counts (reason, kind group, test support)."""
    all_dead = annotate_dead_code(store, rows)
    counts_by_reason: dict[str, int] = {}
    counts_by_kind_group: dict[str, int] = {}
    for row in all_dead:
        counts_by_reason[row["reason"]] = counts_by_reason.get(row["reason"], 0) + 1
        group = dead_code_kind_group(row)
        counts_by_kind_group[group] = counts_by_kind_group.get(group, 0) + 1
    test_support_total = sum(1 for d in rows if d.get("test_support"))
    return all_dead, counts_by_reason, counts_by_kind_group, test_support_total


def _dead_code_annotated(
    store: Any, kind: str | None, file_pattern: str | None, root: Any,
) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, int], int]:
    """Annotated dead-code rows and their counts, computed once per graph state.

    Same key arguments, source-signature recheck and fallback as :func:`_dead_code_rows`,
    under its own cache name. The cached rows and count dicts are shared: callers must not
    change them (the reply copies the count dicts).
    """
    def compute() -> tuple[Any, ...]:
        reads: set[str] = set()
        rows = find_dead_code(
            store, kind=kind, file_pattern=file_pattern, root=root, source_reads=reads,
        )
        return (*_annotate_and_count(store, rows), reads, source_signature(reads))

    all_dead, by_reason, by_group, support, reads, signature = cached_on_snapshot(
        store, "dead_code_annotated", (kind, file_pattern, str(root)), compute,
    )
    if source_signature(reads) != signature:
        rows = find_dead_code(store, kind=kind, file_pattern=file_pattern, root=root)
        return _annotate_and_count(store, rows)
    return all_dead, by_reason, by_group, support


_MINIMAL_DEAD_FIELDS = (
    "name", "kind", "relative_path", "line", "test_support", "reason",
    "text_mentions", "text_samples",
)
#: ``kind`` value that keeps only SQL tables, views and routines (not a node kind).
_KIND_SQL = "sql"
_TEXT_CHECK_NOTE = (
    "text_mentions counts lines of tracked files that hold the name as a whole word, "
    "outside the symbol's own definition and (unless text_include_tests) outside test "
    "files. 0 means no text use was found, not proof that there is none."
)


def _count_rows(
    rows: list[dict[str, Any]],
) -> tuple[dict[str, int], dict[str, int], int]:
    """Reason counts, kind-group counts and the test-support total of annotated *rows*."""
    by_reason: dict[str, int] = {}
    by_group: dict[str, int] = {}
    for row in rows:
        by_reason[row["reason"]] = by_reason.get(row["reason"], 0) + 1
        group = dead_code_kind_group(row)
        by_group[group] = by_group.get(group, 0) + 1
    return by_reason, by_group, sum(1 for row in rows if row.get("test_support"))


def _attach_text_check(
    store: Any, root: Any, dead: list[dict[str, Any]], include_tests: bool,
    result: dict[str, Any],
) -> list[dict[str, Any]]:
    """Run the text check on the page's rows; return row copies with its fields.

    The reply always gets ``text_check`` (``ok``, ``partial`` or ``unavailable``). When it
    is unavailable the rows come back unchanged.
    """
    try:
        checked_root = _validate_repo_root(root)
    except ValueError:
        result["text_check"] = "unavailable"
        result["text_check_reason"] = "no_git_directory"
        return dead
    spans: list[Any] = []
    for row in dead[:MAX_TEXT_CHECK_ROWS]:
        node = store.get_node(str(row.get("qualified_name") or ""))
        spans.append(
            (node.line_start or 0, node.line_end or node.line_start or 0) if node else None
        )
    outcome = run_text_check(checked_root, dead, spans, include_tests=include_tests)
    result["text_check"] = outcome["status"]
    if outcome.get("reason"):
        result["text_check_reason"] = outcome["reason"]
    if outcome["status"] == "unavailable":
        return dead
    result["text_rows_checked"] = outcome["checked"]
    result["text_rows_skipped"] = outcome["skipped"] + max(len(dead) - MAX_TEXT_CHECK_ROWS, 0)
    result["text_check_max_rows"] = MAX_TEXT_CHECK_ROWS
    result["text_check_note"] = _TEXT_CHECK_NOTE
    return [
        {**row, **outcome["results"][index]} if index in outcome["results"] else row
        for index, row in enumerate(dead)
    ]
# A standard dead-code page stops once its rows would pass this many characters of JSON
# (about 40k, a few thousand tokens), whatever ``max_results`` allows. The rest comes
# through ``next_cursor``. Minimal rows are short enough to need no such stop.
_DEAD_STANDARD_PAGE_CHARS = 40_000


def _rows_within_budget(rows: list[dict[str, Any]], offset: int, wanted: int) -> int:
    """How many of ``rows[offset:offset + wanted]`` fit the standard page budget (at least 1)."""
    used = 0
    count = 0
    for row in rows[offset:offset + wanted]:
        used += len(json.dumps(row, default=str, separators=(",", ":"))) + 1
        if count and used > _DEAD_STANDARD_PAGE_CHARS:
            break
        count += 1
    return max(count, 1)
_MINIMAL_SUGGESTION_FIELDS = ("type", "description", "symbols")
_MINIMAL_EDIT_FIELDS = ("file", "line", "confidence")


def _project(rows: list[dict[str, Any]], fields: tuple[str, ...]) -> list[dict[str, Any]]:
    """Keep only *fields* on each row, dropping keys the row does not have."""
    return [{k: r[k] for k in fields if k in r} for r in rows]


def _digest(edits: list[dict[str, Any]]) -> str:
    """Short digest of a rename's edit list, to tell a changed list from the same one."""
    text = json.dumps(edits, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _echo_cap(result: dict[str, Any], clamped: bool) -> None:
    """Say so when the caller's max_results was cut down to the ceiling."""
    if clamped:
        result["max_results_applied"] = _MAX_REFACTOR_RESULTS


def refactor_func(
    mode: str = "rename",
    old_name: str | None = None,
    new_name: str | None = None,
    kind: str | None = None,
    file_pattern: str | None = None,
    repo_root: str | None = None,
    max_results: int = 50,
    detail_level: str = "standard",
    cursor: str | None = None,
    exclude_sql: bool = False,
    check_text: bool = False,
    text_include_tests: bool = False,
    group_by: str | None = None,
) -> dict[str, Any]:
    """Unified refactoring entry point.

    [REFACTOR] Supports three modes:
    - ``rename``: Preview renaming a symbol (requires *old_name* and
      *new_name*).
    - ``dead_code``: Find unreferenced functions/classes.
    - ``suggest``: Get community-driven refactoring suggestions.

    Args:
        mode: One of ``"rename"``, ``"dead_code"``, or ``"suggest"``.
        old_name: (rename mode) Current symbol name.
        new_name: (rename mode) Desired new name.
        kind: (dead_code mode) Optional node kind filter; ``"sql"`` keeps only SQL
            tables, views and routines.
        exclude_sql: (dead_code mode) Leave SQL tables, views and routines out of the
            rows and counts. ``sql_objects_total`` still says how many there are.
        check_text: (dead_code mode) Search the repo's tracked files for the name of each
            row on the page (at most 50) and attach ``text_mentions`` and ``text_samples``.
        text_include_tests: (dead_code mode) Count mentions in test files too.
        group_by: (dead_code mode) ``name``, ``file`` or ``reason``: add the top counts of
            the whole list as ``groups``.
        file_pattern: (dead_code mode) Optional file path substring filter.
        repo_root: Repository root path. Auto-detected if omitted.
        max_results: Maximum edits/symbols/suggestions to include in the
            response (default 50, capped at 150). ``total`` always reports
            the untruncated count. The stored rename preview keeps every
            edit, so ``apply_refactor_tool`` still applies the full set.
        detail_level: "standard" (default) returns full records; "minimal"
            keeps only the identifying fields per record.
        cursor: ``next_cursor`` from the previous reply, to read the next
            page of the same mode and arguments. Omit it for the first page.
            A cursor is opaque and only valid for the same graph. Paging only
            reads: a later rename page issues no new ``refactor_id`` and
            applies nothing; apply with the id the first page returned,
            before it expires.

    Returns:
        Mode-specific results dict with ``total`` and ``truncated``. When
        ``max_results`` or the ceiling cut the list, ``next_cursor`` is the
        ``cursor`` that returns the next page; a later page adds ``offset``.
    """
    valid_modes = {"rename", "dead_code", "suggest"}
    if mode not in valid_modes:
        return {
            "status": "error",
            "error": (
                f"Invalid mode '{mode}'. "
                f"Must be one of: {', '.join(sorted(valid_modes))}"
            ),
        }
    _validate_positive_int(max_results, "max_results")
    clamped = max_results > _MAX_REFACTOR_RESULTS
    if mode == "dead_code" and group_by is not None and group_by not in GROUP_BY_VALUES:
        return {
            "status": "error",
            "error": "Invalid group_by. Must be one of: " + ", ".join(GROUP_BY_VALUES),
        }

    store, root = _get_store(repo_root)
    try:
        if mode == "rename":
            if not old_name or not new_name:
                return {
                    "status": "error",
                    "error": (
                        "rename mode requires both old_name and new_name."
                    ),
                }
            # A cursor only reads: it recomputes the edits and registers nothing,
            # so it can neither mint a refactor_id nor extend an expiry.
            preview = (
                rename_edit_list(store, old_name, new_name) if cursor
                else rename_preview(store, old_name, new_name)
            )
            if preview is None:
                return {
                    "status": "not_found",
                    "summary": f"No node found matching '{old_name}'.",
                }
            # Page only the response copy. ``preview`` is the object held in
            # the pending-refactor registry, so apply_refactor still writes
            # every edit; slicing it here would silently drop real edits.
            # The stamp covers the edits themselves, which also depend on
            # source files the graph stamp does not see.
            page = paginate(
                preview["edits"], max_results, _MAX_REFACTOR_RESULTS, cursor,
                scope=make_scope(
                    "refactor_tool", mode=mode, old_name=old_name, new_name=new_name,
                ),
                stamp=graph_stamp(store, _digest(preview["edits"])),
            )
            edits, total = page.items, page.total
            if detail_level == "minimal":
                edits = _project(edits, _MINIMAL_EDIT_FIELDS)
            if cursor:
                note = (
                    "No new refactor_id is issued by a later page; apply with "
                    "the one from the first page."
                )
            else:
                note = (
                    f"Use apply_refactor_tool(refactor_id='{preview['refactor_id']}') "
                    "to apply."
                )
            result = {
                "status": "ok",
                "summary": (
                    f"Rename preview: {old_name} -> {new_name}, "
                    f"{total} edit(s)" + shown_range(page) + ". " + note
                ),
                **preview,
                "edits": edits,
                "total": total,
                "truncated": page.truncated,
                **page.fields(),
            }
            _echo_cap(result, clamped)
            result["_hints"] = generate_hints(
                "refactor_tool", result, get_session()
            )
            return result

        elif mode == "dead_code":
            only_sql = isinstance(kind, str) and kind.lower() == _KIND_SQL
            all_dead, by_reason, by_group, test_support_total = _dead_code_annotated(
                store, None if only_sql else kind, file_pattern, root,
            )
            sql_objects_total = sum(
                count for group, count in by_group.items()
                if group in DEAD_CODE_SQL_KIND_GROUPS
            )
            if only_sql or exclude_sql:
                # ``kind="sql"`` wins when both are given: the caller asked for SQL rows.
                all_dead = [r for r in all_dead if is_sql_dead_code_row(r) == only_sql]
                by_reason, by_group, test_support_total = _count_rows(all_dead)
            counts_by_reason = dict(by_reason)
            counts_by_kind_group = dict(by_group)
            # The scope gains a key only for a non-default filter, so a cursor made
            # without one stays valid.
            scope_args: dict[str, Any] = {
                "mode": mode, "kind": kind, "file_pattern": file_pattern,
            }
            if exclude_sql and not only_sql:
                scope_args["exclude_sql"] = True
            scope = make_scope("refactor_tool", **scope_args)
            stamp = graph_stamp(store)
            limit = max_results
            size_capped = False
            if detail_level != "minimal":
                start = paginate(
                    all_dead, max_results, _MAX_REFACTOR_RESULTS, cursor,
                    scope=scope, stamp=stamp,
                )
                fits = _rows_within_budget(all_dead, start.offset, len(start.items))
                if fits < len(start.items):
                    limit, size_capped = fits, True
            page = paginate(
                all_dead, limit, _MAX_REFACTOR_RESULTS, cursor, scope=scope, stamp=stamp,
            )
            dead, total = page.items, page.total
            text_fields: dict[str, Any] = {}
            if check_text:
                dead = _attach_text_check(store, root, dead, text_include_tests, text_fields)
            if detail_level == "minimal":
                dead = _project(dead, _MINIMAL_DEAD_FIELDS)
            sql_shown = sum(
                count for group, count in counts_by_kind_group.items()
                if group in DEAD_CODE_SQL_KIND_GROUPS
            )
            summary = f"Found {total} dead code symbol(s)" + shown_range(page) + "."
            if sql_shown:
                summary += (
                    f" {sql_shown} are SQL tables or routines, which are not linked to the"
                    " code that uses them: search the code for the name (exclude_sql=true"
                    " leaves them out)."
                )
            elif exclude_sql and sql_objects_total and not only_sql:
                summary += f" {sql_objects_total} SQL table(s) or routine(s) left out."
            result = {
                "status": "ok",
                "summary": summary,
                "dead_code": dead,
                "total": total,
                "test_support_total": test_support_total,
                "counts_by_reason": counts_by_reason,
                "counts_by_kind_group": counts_by_kind_group,
                "confidence": DEAD_CODE_CONFIDENCE,
                "sql_objects_total": sql_objects_total,
                "truncated": page.truncated,
                **page.fields(),
            }
            if sql_shown:
                result["confidence_sql"] = DEAD_CODE_SQL_CONFIDENCE
            if exclude_sql and not only_sql:
                result["sql_excluded"] = sql_objects_total
            result.update(text_fields)
            if group_by:
                result.update(group_rows(all_dead, group_by))
            _echo_cap(result, clamped)
            if size_capped:
                # The page ended early to stay near the size budget; say how many rows
                # it holds and that next_cursor continues from there.
                result["size_capped"] = True
                result["max_results_applied"] = len(dead)
            result["_hints"] = generate_hints(
                "refactor_tool", result, get_session()
            )
            return result

        else:  # suggest
            page = paginate(
                suggest_refactorings(store), max_results, _MAX_REFACTOR_RESULTS, cursor,
                scope=make_scope("refactor_tool", mode=mode), stamp=graph_stamp(store),
            )
            suggestions, total = page.items, page.total
            if detail_level == "minimal":
                suggestions = _project(suggestions, _MINIMAL_SUGGESTION_FIELDS)
            result = {
                "status": "ok",
                "summary": (
                    f"Generated {total} refactoring suggestion(s)"
                    + shown_range(page) + "."
                ),
                "suggestions": suggestions,
                "total": total,
                "truncated": page.truncated,
                **page.fields(),
            }
            _echo_cap(result, clamped)
            result["_hints"] = generate_hints(
                "refactor_tool", result, get_session()
            )
            return result

    except Exception as exc:
        return {"status": "error", "error": str(exc)}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Tool 18: apply_refactor_tool  [REFACTOR]
# ---------------------------------------------------------------------------


def apply_refactor_func(
    refactor_id: str,
    repo_root: str | None = None,
    dry_run: bool = False,
    max_diff_files: int = 25,
) -> dict[str, Any]:
    """Apply a previously previewed refactoring to source files.

    [REFACTOR] Validates the refactor_id, checks expiry, ensures all edit
    paths are within the repo root, then performs exact string replacements.

    Args:
        refactor_id: ID returned by a prior ``refactor_tool(mode="rename")``
            call.
        repo_root: Repository root path. Auto-detected if omitted.
        dry_run: If True, return a unified diff of what would change
            without touching disk. The refactor_id remains valid so the
            user can review the diff, then call again with ``dry_run=False``
            to actually write the changes. See: #176
        max_diff_files: Maximum per-file diffs to include in a dry run
            (default 25, capped at 150). Renaming a widely-used symbol
            produces one diff per touched file; ``would_modify`` still
            lists every file that would change, and the write path is
            never affected.

    Returns:
        Status with count of applied edits and modified files. When
        ``dry_run=True`` the response additionally contains ``would_modify``
        (list of file paths), ``diffs`` (map of file -> unified-diff
        string), and ``diffs_truncated``.
    """
    _validate_positive_int(max_diff_files, "max_diff_files")

    try:
        root = (
            _validate_repo_root(Path(repo_root))
            if repo_root
            else find_project_root()
        )
    except (RuntimeError, ValueError) as exc:
        return {"status": "error", "error": str(exc)}

    result = apply_refactor(refactor_id, root, dry_run=dry_run)

    diffs = result.get("diffs")
    if isinstance(diffs, dict) and diffs:
        limit = min(max_diff_files, _MAX_REFACTOR_RESULTS)
        if len(diffs) > limit:
            kept = sorted(diffs)[:limit]
            result["diffs"] = {path: diffs[path] for path in kept}
            result["diffs_total"] = len(diffs)
            result["diffs_truncated"] = True
    return result
