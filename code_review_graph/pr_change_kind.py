"""Size signal and breaking-versus-additive reading of a pull request.

Pure functions over what ``pr_blast_radius_tool`` has already worked out (per-file reports,
route rows, schema rows, config rows). Nothing here reads Git or the graph, so every rule can
be tested on plain values. Both results describe this pull request alone: neither is relative
to the repository's earlier pull requests, and neither uses runtime data.

**Change kind.** ``breaking`` when a change can break a known consumer: a route removed, a
symbol removed that other production code still calls or references, a changed symbol whose
parameters or return type differ and that production code reaches, a config key removed, a
migration that drops something. ``additive`` when the pull request only adds (a route, a
symbol, a config key, a table or index, rows inserted by a migration). ``internal`` when it
only changes bodies, tests or files with no symbols. A symbol added in a test file is test code
and does not make a pull request additive. A reason is listed for every rule that fired, so
the reading can be checked. Limits that matter: parameters and return types are compared as
the parser read them (a type that is spelled differently reads as changed); a migration
statement other than the ones the migration reader knows (``ALTER TABLE ... ALTER COLUMN``,
renames) is not read, and an ``UPDATE``, ``DELETE`` or ``TRUNCATE`` is listed but not judged
breaking or additive.

**Size.** The band is the largest of five dimensions (lines changed, files changed, symbols
reached, endpoints affected, external callers), each cut at fixed thresholds. The raw numbers
are returned beside it, with lines as a share of the changed files and of the repository's
code. The thresholds are starting values, not calibrated against this organisation's pull
requests: read the numbers, not only the band.
"""

from __future__ import annotations

import math
from typing import Any, Iterable

__all__ = ["BANDS", "classify_change", "file_kind", "size_percentiles", "size_signal"]

#: Size bands, smallest first.
BANDS = ("small", "medium", "large", "very_large")

#: Upper bound (exclusive) of ``small``, ``medium`` and ``large`` for each dimension. A value
#: at or past the last bound is ``very_large``.
SIZE_THRESHOLDS: dict[str, tuple[int, int, int]] = {
    "lines_changed": (100, 500, 2000),
    "files_changed": (6, 21, 61),
    "symbols_reached": (25, 150, 600),
    "endpoints_affected": (3, 11, 31),
    "external_callers": (3, 11, 41),
}

#: Rows listed per kind are capped only as a safety bound; the ``*_total`` and
#: ``*_by_rule`` values are always exact.
MAX_REASONS = 500

#: Migration statements that remove something another service may still read.
_DESTRUCTIVE_SQL = ("drop table", "drop column", "drop view", "drop index", "drop constraint",
                    "drop sequence")
_ADDITIVE_SQL = ("create table", "create unique index", "create index", "create view",
                 "create sequence")
#: A data statement that adds rows other code may read (a vendor, a type, a flag). ``update``,
#: ``delete`` and ``truncate`` are listed by the migration reader but do not set the kind: what
#: they change, and who reads it, cannot be told from the statement.
_ADDITIVE_DATA_SQL = ("insert into",)

BASIS_KIND = (
    "Rules, in order: breaking = a route removed, a symbol removed that production code still "
    "uses, a changed symbol with different parameters or return type that production code "
    "reaches, a config key removed, a migration that drops something; additive = a route, "
    "symbol (not in a test file), config key, table, index or inserted migration rows added; "
    "internal = anything else. Parameters and return types are compared as parsed."
)
BASIS_SIZE = (
    "Band = the largest of lines changed, files changed, symbols reached, endpoints affected "
    "and external callers, each at fixed thresholds. It describes this pull request alone, "
    "not the repository's history, and the thresholds are not calibrated."
)


def _band(value: int, bounds: tuple[int, int, int]) -> int:
    for index, bound in enumerate(bounds):
        if value < bound:
            return index
    return len(bounds)


def _pct(part: int, whole: int) -> float | None:
    return round(100.0 * part / whole, 2) if whole > 0 else None


def size_signal(
    *, totals: dict[str, Any], churn: dict[str, tuple[int, int]] | None,
    changed_file_lines: int, repo_lines: int, reached_files: int, lower_bound: bool,
) -> dict[str, Any]:
    """The size of a pull request: raw fan-out and churn numbers, and a band.

    *churn* maps a path to ``(added, deleted)`` lines for the parsed (code or config) files;
    ``None`` when Git gave no line counts. *changed_file_lines* is the head length of those
    files and *repo_lines* the base graph's code lines, both for the percentages.
    """
    added = sum(a for a, _d in (churn or {}).values())
    deleted = sum(d for _a, d in (churn or {}).values())
    changed = added + deleted
    dims: dict[str, int] = {
        "files_changed": int(totals.get("files", 0)),
        "symbols_reached": int(totals.get("reached", 0)),
        "endpoints_affected": int(totals.get("endpoints", 0)),
        "external_callers": int(totals.get("external_callers", 0)),
    }
    if churn is not None:
        dims["lines_changed"] = changed
    levels = {name: _band(value, SIZE_THRESHOLDS[name]) for name, value in dims.items()}
    top = max(levels.values(), default=0)
    drivers = sorted(name for name, level in levels.items() if level == top and top > 0)
    result: dict[str, Any] = {
        "band": BANDS[top],
        "drivers": drivers,
        "fan_out": {
            "files": dims["files_changed"], "symbols_reached": dims["symbols_reached"],
            "files_reached": reached_files, "endpoints": dims["endpoints_affected"],
            "external_callers": dims["external_callers"],
        },
        "lines": None if churn is None else {
            "added": added, "deleted": deleted, "changed": changed,
            "pct_of_changed_files": _pct(changed, changed_file_lines + deleted),
            "pct_of_repo_code": _pct(changed, repo_lines),
        },
        "thresholds": {name: list(bounds) for name, bounds in SIZE_THRESHOLDS.items()},
        "basis": BASIS_SIZE,
    }
    if lower_bound:
        result["lower_bound"] = True
    return result


#: Dependency manifests and lock files: a change to one is a change to what is installed, not to
#: the code.
_DEPENDENCY_FILES = frozenset({
    "package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "npm-shrinkwrap.json",
    "pipfile", "pipfile.lock", "poetry.lock", "uv.lock", "pyproject.toml", "setup.cfg", "setup.py",
    "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "gradle.properties",
    "go.mod", "go.sum", "cargo.toml", "cargo.lock", "gemfile", "gemfile.lock", "composer.json",
    "composer.lock", "build.sbt", "dependencies.tf",
})
_DOC_SUFFIXES = (".md", ".mdx", ".rst", ".adoc", ".txt")
_DOC_NAMES = frozenset({"license", "licence", "notice", "authors", "changelog", "codeowners"})


def file_kind(path: str, is_test: bool = False) -> str:
    """``test``, ``doc``, ``dependency`` or ``code``: what a changed file is, from its path.
    A ``requirements*.txt`` file is a dependency file, not a document."""
    name = path.rsplit("/", 1)[-1].lower()
    if is_test:
        return "test"
    if name in _DEPENDENCY_FILES or (name.startswith("requirements") and name.endswith(".txt")):
        return "dependency"
    parts = path.lower().split("/")
    if name.endswith(_DOC_SUFFIXES) or name in _DOC_NAMES or "docs" in parts[:-1]:
        return "doc"
    return "code"


#: Fewest earlier pull requests a repository needs before its percentiles are reported.
MIN_HISTORY = 20


def size_percentiles(history: list[tuple[int, int]]) -> dict[str, int]:
    """The repository's 90th percentile (nearest rank) of lines changed and files changed over
    its last merged pull requests, from ``(lines, files)`` pairs; ``{}`` under MIN_HISTORY.
    Only lines and files can be read from Git history alone; the other dimensions are not
    reported."""
    if len(history) < MIN_HISTORY:
        return {}

    def p90(values: list[int]) -> int:
        ordered = sorted(values)
        return ordered[max(0, math.ceil(0.9 * len(ordered)) - 1)]

    return {
        "n": len(history),
        "lines": p90([lines for lines, _files in history]),
        "files": p90([files for _lines, files in history]),
    }


def _cap(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    return rows[:MAX_REASONS], len(rows)


def _by_rule(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Exact row counts per rule, however many rows the reply lists."""
    counts: dict[str, int] = {}
    for row in rows:
        rule = str(row.get("rule") or "")
        counts[rule] = counts.get(rule, 0) + 1
    return counts


def _statement(row: dict[str, Any]) -> str:
    return str(row.get("change", "")).lower()


def classify_change(
    *, reports: Iterable[Any], route_rows: list[dict[str, Any]],
    schema_rows: list[dict[str, Any]], config_rows: list[dict[str, Any]],
    callers_by_route: dict[str, int],
    handler_callers: dict[tuple[str, str], int] | None = None,
) -> dict[str, Any]:
    """Read the pull request as breaking, additive or internal, with a reason per rule.

    Each ``signature changed`` and ``symbol added`` row says whether the language marks the
    symbol ``private``. A ``route removed`` row and a ``signature changed`` row say
    ``outside_consumers``: the callers in other repositories of the endpoint the symbol is the
    handler of (``handler_callers`` maps ``(file, symbol)`` to that count; 0 for a symbol that
    handles no endpoint). Only calls through an endpoint are seen, so a library function another
    repository imports reads as 0. Other rules (config key removed, symbol removed, migration
    drops) carry no ``outside_consumers``: who uses them is not known."""
    breaking: list[dict[str, Any]] = []
    additive: list[dict[str, Any]] = []
    internal_signature: list[dict[str, Any]] = []

    for row in route_rows:
        what = f"{row.get('http_method')} {row.get('route')}"
        if row.get("change") == "route removed":
            callers = callers_by_route.get(str(row.get("route") or ""), 0)
            breaking.append({
                "rule": "route removed", "what": what, "file": row.get("file"),
                "external_callers": callers, "outside_consumers": callers,
            })
        elif row.get("change") == "route added":
            additive.append({"rule": "route added", "what": what, "file": row.get("file")})

    for report in reports:
        path = report.path
        for name, callers in sorted((getattr(report, "removed_callers", None) or {}).items()):
            breaking.append({
                "rule": "symbol removed, still used", "what": name, "file": path,
                "used_by": callers,
            })
        for name in getattr(report, "signature_changed", None) or []:
            row = {"rule": "signature changed", "what": name, "file": path,
                   "private": name in (getattr(report, "private_names", None) or ())}
            if handler_callers is not None:
                row["outside_consumers"] = handler_callers.get((path, name), 0)
            if report.reached > 0:
                row["reached_symbols"] = report.reached
                breaking.append(row)
            else:
                internal_signature.append(row)
        if getattr(report, "is_test_file", False):
            continue  # a test added is not something other code can depend on
        for name in report.added:
            additive.append({"rule": "symbol added", "what": name, "file": path,
                             "private": name in (getattr(report, "private_names", None) or ())})

    for row in config_rows:
        what = str(row.get("path") or "")
        if row.get("change") == "removed":
            breaking.append({"rule": "config key removed", "what": what, "file": row.get("file")})
        elif row.get("change") == "added":
            additive.append({"rule": "config key added", "what": what, "file": row.get("file")})

    for row in schema_rows:
        statement = _statement(row)
        what = f"{statement} {row.get('target', '')}".strip()
        if statement.startswith(_DESTRUCTIVE_SQL):
            breaking.append({"rule": "migration drops", "what": what, "file": row.get("file")})
        elif statement.startswith(_ADDITIVE_SQL):
            additive.append({"rule": "migration adds", "what": what, "file": row.get("file")})
        elif statement.startswith(_ADDITIVE_DATA_SQL):
            additive.append({"rule": "migration adds data", "what": what,
                             "file": row.get("file")})

    kind = "breaking" if breaking else "additive" if additive else "internal"
    breaking_rows, breaking_total = _cap(breaking)
    additive_rows, additive_total = _cap(additive)
    result: dict[str, Any] = {
        "kind": kind,
        "breaking": breaking_rows, "breaking_total": breaking_total,
        "breaking_by_rule": _by_rule(breaking),
        "additive": additive_rows, "additive_total": additive_total,
        "additive_by_rule": _by_rule(additive),
        "basis": BASIS_KIND,
    }
    if internal_signature:
        rows, total = _cap(internal_signature)
        result["signature_changed_unreached"] = rows
        result["signature_changed_unreached_total"] = total
    return result
