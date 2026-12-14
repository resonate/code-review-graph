"""Optional text cross-check and grouping for ``refactor_tool mode=dead_code`` rows.

The graph has no edge for a name used only inside a string: an HQL/JPQL query, a log or
config value, a reflection lookup, a SQL table named from Java. :func:`check_text` runs a
bounded literal whole-word search (``git grep -w -F``, a few names per call, one time
budget for all calls) over the repository's tracked files for the names of at most
:data:`MAX_TEXT_CHECK_ROWS` rows and reports, per row, how many
lines mention the name outside the symbol's own definition (and outside test files unless
asked) plus up to :data:`MAX_TEXT_SAMPLES` ``file:line`` samples, other files first.

It never uses a shell: git is started with an argument list, a timeout and a cap on the
output it reads. It reads only: no graph row and no file changes. When the repository has
no ``.git``, git fails or the search times out, the result says ``unavailable`` with a
reason and no row is touched. Query-side only: nothing here runs during a build.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Optional, Union

from .graph import _sanitize_name
from .parser import is_test_file

logger = logging.getLogger(__name__)

#: The most rows one reply checks. Rows after these are left without ``text_mentions``.
MAX_TEXT_CHECK_ROWS = 50
#: The most ``file:line`` samples per row.
MAX_TEXT_SAMPLES = 3
#: Seconds one search may take before it is stopped and reported as unavailable.
TEXT_CHECK_TIMEOUT_SECONDS = 10.0
#: The most matches read from git. Past this the search stops and the counts are lower bounds.
MAX_TEXT_MATCHES = 20_000
#: Names per git call. git grep slows down far more than linearly with the number of
#: ``-e`` patterns (measured on rtp-database: 10 names 0.05 s, 49 names over 15 s).
NAMES_PER_SEARCH = 10
#: A shorter name (``id``, ``of``) matches too much text to be evidence.
MIN_TEXT_NAME_LENGTH = 3

#: The most groups a ``group_by`` reply returns.
MAX_GROUPS = 20
GROUP_BY_VALUES = ("name", "file", "reason")

_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Lock files, minified bundles and source maps repeat names without being a use.
_EXCLUDED_PATHSPECS = (
    ":(exclude)*.lock",
    ":(exclude)*package-lock.json",
    ":(exclude)*.min.js",
    ":(exclude)*.min.css",
    ":(exclude)*.map",
)
_GIT_ENV_OVERRIDES = {"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}


def search_name(row: dict[str, Any]) -> Optional[str]:
    """The word to search for a row: the last dotted part of its name, or ``None``.

    ``None`` when that part is not a plain identifier or is shorter than
    :data:`MIN_TEXT_NAME_LENGTH`.
    """
    name = str(row.get("name") or "").rsplit(".", 1)[-1]
    if len(name) < MIN_TEXT_NAME_LENGTH or not _NAME_RE.match(name):
        return None
    return name


def _git_grep_argv(names: list[str], ignore_case: bool) -> list[str]:
    """The ``git grep`` argument list: literal, whole word, tracked text files only."""
    argv = [
        "git", "-c", "core.fsmonitor=false", "--no-pager", "grep",
        "--no-color", "-I", "-n", "-z", "-o", "-w", "-F",
    ]
    if ignore_case:
        argv.append("-i")
    for name in names:
        argv.extend(("-e", name))
    argv.extend(("--", ".", *_EXCLUDED_PATHSPECS))
    return argv


def _run_git_grep(
    root: Path, names: list[str], ignore_case: bool, timeout: float, limit: int,
) -> tuple[str, list[tuple[str, int, str]]]:
    """Run one search. Returns ``(state, matches)``; a match is ``(path, line, text)``.

    *state* is ``ok``, ``capped`` (stopped after *limit* matches), ``timeout`` or
    ``git_failed``.
    """
    env = {**os.environ, **_GIT_ENV_OVERRIDES}
    try:
        proc = subprocess.Popen(  # noqa: S603 - argument list, no shell
            _git_grep_argv(names, ignore_case),
            cwd=str(root), env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        logger.warning("dead_code text check: git could not be started: %s", exc)
        return "git_failed", []

    timed_out = threading.Event()

    def stop() -> None:
        timed_out.set()
        proc.kill()

    timer = threading.Timer(timeout, stop)
    timer.daemon = True
    timer.start()
    matches: list[tuple[str, int, str]] = []
    capped = False
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            parts = raw.rstrip(b"\n").split(b"\0", 2)
            if len(parts) != 3 or not parts[1].isdigit():
                continue
            matches.append((
                parts[0].decode("utf-8", "replace"),
                int(parts[1]),
                parts[2].decode("utf-8", "replace"),
            ))
            if len(matches) >= limit:
                capped = True
                proc.kill()
                break
    finally:
        timer.cancel()
        if proc.stdout is not None:
            proc.stdout.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover - kill was already sent
            proc.kill()
    if timed_out.is_set():
        return "timeout", []
    if capped:
        return "capped", matches
    # git grep exits 0 with matches and 1 with none; anything else is a failure.
    if proc.returncode not in (0, 1):
        logger.warning("dead_code text check: git grep exited %s", proc.returncode)
        return "git_failed", []
    return "ok", matches


def check_text(
    root: Union[str, Path],
    rows: list[dict[str, Any]],
    spans: Optional[list[Optional[tuple[int, int]]]] = None,
    include_tests: bool = False,
    timeout: Optional[float] = None,
) -> dict[str, Any]:
    """Search the tracked files of *root* for the names of *rows*.

    *rows* are dead-code rows (``name``, ``relative_path``, ``line``, ``language``); only
    the first :data:`MAX_TEXT_CHECK_ROWS` are checked. *spans*, parallel to *rows*, gives
    each symbol's ``(first line, last line)``; lines of the row's own file inside it are
    not counted (without a span, only the definition line is left out). SQL names are
    matched without regard to case, as SQL reads them.

    Returns ``{"status": "ok" | "partial" | "unavailable", "reason"?: str, "checked": int,
    "skipped": int, "results": {row index: {"text_mentions": int, "text_samples": [...]}}}``.
    ``partial`` means the search stopped at the output cap, so counts are lower bounds.
    ``unavailable`` carries no results. *rows* is never changed.
    """
    if timeout is None:
        timeout = TEXT_CHECK_TIMEOUT_SECONDS
    root_path = Path(root)
    result: dict[str, Any] = {"status": "ok", "checked": 0, "skipped": 0, "results": {}}
    if not (root_path / ".git").exists():
        return {**result, "status": "unavailable", "reason": "no_git_directory"}

    wanted: dict[bool, dict[str, list[int]]] = {False: {}, True: {}}
    for index, row in enumerate(rows[:MAX_TEXT_CHECK_ROWS]):
        name = search_name(row)
        if name is None:
            result["skipped"] += 1
            continue
        fold = str(row.get("language") or "").lower() == "sql"
        wanted[fold].setdefault(name.lower() if fold else name, []).append(index)
        result["checked"] += 1
    if not result["checked"]:
        return result

    # Per row: mentions in other files, then mentions elsewhere in its own file.
    hits: dict[int, tuple[list[tuple[str, int]], list[tuple[str, int]]]] = {}
    test_cache: dict[str, bool] = {}
    deadline = time.monotonic() + timeout
    budget = MAX_TEXT_MATCHES
    searches = [
        (fold, names[start:start + NAMES_PER_SEARCH])
        for fold, by_name in wanted.items()
        for names in (sorted(by_name),)
        for start in range(0, len(names), NAMES_PER_SEARCH)
    ]
    for fold, names in searches:
        by_name = wanted[fold]
        remaining = deadline - time.monotonic()
        if budget <= 0:
            break
        state, matches = (
            _run_git_grep(root_path, names, fold, remaining, budget)
            if remaining > 0 else ("timeout", [])
        )
        if state in ("timeout", "git_failed"):
            return {
                "status": "unavailable", "reason": state,
                "checked": 0, "skipped": 0, "results": {},
            }
        budget -= len(matches)
        if state == "capped":
            result["status"] = "partial"
            result["reason"] = "output_capped"
        seen: set[tuple[str, int, str]] = set()
        for path, line, text in matches:
            key = text.lower() if fold else text
            if key not in by_name or (path, line, key) in seen:
                continue
            seen.add((path, line, key))
            if not include_tests:
                if path not in test_cache:
                    test_cache[path] = bool(is_test_file(str(root_path / path), str(root_path)))
                if test_cache[path]:
                    continue
            for index in by_name[key]:
                row = rows[index]
                own_file = path == str(row.get("relative_path") or "").replace("\\", "/")
                if own_file:
                    first = int(row.get("line") or 0)
                    span = spans[index] if spans and index < len(spans) else None
                    start, end = span if span else (first, first)
                    if start <= line <= max(end, start):
                        continue
                hits.setdefault(index, ([], []))[1 if own_file else 0].append((path, line))

    for by_name in wanted.values():
        for indexes in by_name.values():
            for index in indexes:
                elsewhere, own = hits.get(index, ([], []))
                result["results"][index] = {
                    "text_mentions": len(elsewhere) + len(own),
                    "text_samples": [
                        _sanitize_name(f"{path}:{line}")
                        for path, line in (elsewhere + own)[:MAX_TEXT_SAMPLES]
                    ],
                }
    return result


def group_rows(rows: list[dict[str, Any]], group_by: str) -> dict[str, Any]:
    """Top :data:`MAX_GROUPS` counts of *rows* by ``name``, ``file`` or ``reason``.

    Returns ``{"group_by", "groups": [{"key", "count"}], "groups_total", "groups_shown"}``.
    Groups are ordered by count, largest first, then by key. ``file`` groups by the
    repo-relative path.
    """
    if group_by not in GROUP_BY_VALUES:
        raise ValueError(
            f"Invalid group_by '{_sanitize_name(str(group_by))}'. "
            f"Must be one of: {', '.join(GROUP_BY_VALUES)}"
        )
    field = "relative_path" if group_by == "file" else group_by
    counts: Counter[str] = Counter()
    for row in rows:
        value = row.get(field)
        if group_by == "file" and not value:
            value = row.get("file_path")
        counts[str(value) if value not in (None, "") else "unknown"] += 1
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    groups = [
        {"key": _sanitize_name(key), "count": count} for key, count in ordered[:MAX_GROUPS]
    ]
    return {
        "group_by": group_by,
        "groups": groups,
        "groups_total": len(ordered),
        "groups_shown": len(groups),
    }
