"""Name the resource of a call whose argument is a parameter, from every caller of its function.

``def get_xeloss_results(bucket): cli.list_objects_v2(Bucket=bucket)`` names no bucket: the
callers do. ``aws_cross_file`` writes a row at each caller that passes a static value
(``target_source: parameter``, ``bound_via: <file>::<function>(<parameter>)``; a caller that
passes the parameter on from its own parameter is followed one more hop, ``hops: 2``). This
build-time pass (after every build or update, over the finished graph) gives the call itself the
names its callers pass, in ``extra.resolved_names`` with one entry per call site
(``<caller>:<line>``), so ``aws_sdk_links`` joins each one by exact equality (``names``,
``matched_profiles``).

All of these must hold, otherwise the row stays ``name_is_parameter``:

* the call is in a function the graph knows, and the graph has at least one call edge to it;
* every call edge to the function (any file of the repo the graph reads) is at the line of a
  caller row that names the parameter statically; a call that passes a variable or an argument
  that is missing leaves a call edge without such a row;
* a call edge from ANOTHER file that has no caller row (the build reads a file for AWS calls
  only when it names the SDK, so a plain caller module is not read) is read here, late, with
  the build's own caller rules (``aws_cross_file.XFile.bind_at``): the call is found at its
  line in that file inside the repo root, and the argument must reduce to a static name. A
  call that splats its arguments, leaves the parameter out, passes a non-static value, is in
  a test file, or sits in the function's own file stays a gap and the row unresolved. At most
  :data:`MAX_LATE_SITES` such calls per function and :data:`MAX_LATE_FILES` files per run, each
  read once, one hop only (a caller that passes its own parameter on is not followed here), so
  a call cycle across files ends at the first non-static argument;
* no caller row of that function is unresolved (``argument_not_static``);
* at most :data:`MAX_SITES` distinct names.

``target_source: parameter_callers`` and ``call_sites`` say how the name was found,
``cross_file_sites`` how many of those calls were read late from another file, and the
confidence is that of the weakest caller row. The pass is idempotent.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

__all__ = ["resolve_param_names", "SOURCE", "MAX_SITES", "MAX_LATE_SITES", "MAX_LATE_FILES"]

SOURCE = "parameter_callers"
MAX_SITES = 12
MAX_LATE_SITES = 12
MAX_LATE_FILES = 400
_MAX_FILE = 1_000_000
_OWNED = ("target_source", "call_sites", "bound_via", "cross_file_sites")

_CANDIDATES = (
    "SELECT id, file_path, extra FROM edges WHERE kind = 'REFERENCES' AND json_valid(extra) "
    "AND json_extract(extra, '$.resolution') = 'aws_sdk' "
    "AND json_extract(extra, '$.parameter_function') IS NOT NULL"
)
_BOUND = (
    "SELECT id, source_qualified, file_path, line, target_qualified, extra FROM edges "
    "WHERE kind = 'REFERENCES' AND json_valid(extra) "
    "AND json_extract(extra, '$.resolution') = 'aws_sdk' "
    "AND json_extract(extra, '$.target_source') = 'parameter' "
    "AND json_extract(extra, '$.bound_via') IS NOT NULL"
)


def _load(raw: str) -> dict[str, Any] | None:
    try:
        info = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return info if isinstance(info, dict) else None


class _Late:
    """Reads caller files the build did not read, once each, inside the repo root."""

    def __init__(self, repo_root: str | None) -> None:
        self.root: Path | None = None
        if repo_root:
            try:
                self.root = Path(repo_root).resolve()
            except OSError:
                self.root = None
        self.shared: dict[Any, Any] = {}
        self.files: dict[str, tuple[Any, Any] | None] = {}
        self._parser: Any = None

    def _get_parser(self, language: str) -> Any:
        if language != "python":
            return None
        if self._parser is None:
            from .parser import _load_tree_sitter_parser

            self._parser = _load_tree_sitter_parser("python") or False
        return self._parser or None

    def _open(self, file_path: str) -> tuple[Any, Any] | None:
        if file_path in self.files:
            return self.files[file_path]
        self.files[file_path] = None
        if self.root is None or len(self.files) > MAX_LATE_FILES:
            return None
        parser = self._get_parser("python")
        try:
            path = Path(file_path).resolve()
            path.relative_to(self.root)
            if parser is None or path.suffix != ".py" or path.stat().st_size > _MAX_FILE:
                return None
            data = path.read_bytes()
        except (OSError, ValueError):
            return None
        from types import SimpleNamespace

        from .aws_cross_file import XFile
        from .aws_sdk_calls import _Out, _Python, _Scopes

        root = parser.parse(data).root_node
        out = _Out(_Scopes([], [], str(path)), lambda **kw: SimpleNamespace(**kw))
        py = _Python(data, root, out)
        py.xfile = XFile(path, self.root, self._get_parser, data, root, self.shared)
        py.collect_bindings()
        self.files[file_path] = (py.xfile, py)
        return self.files[file_path]

    def bind(
        self, call_file: str, line: int, sink_file: str, function: str, sink: dict[str, Any],
    ) -> list[tuple[str, dict[str, Any]]] | None:
        opened = self._open(call_file)
        if opened is None:
            return None
        xfile, py = opened
        try:
            return xfile.bind_at(py, line, Path(sink_file), function, sink)  # type: ignore[no-any-return]
        except (RecursionError, ValueError, KeyError, TypeError, AttributeError) as e:
            logger.debug("late caller bind failed in %s:%s: %s", call_file, line, e)
            return None


def resolve_param_names(
    conn: sqlite3.Connection, commit: bool = True, repo_root: str | None = None,
) -> dict[str, int]:
    """Record ``resolved_names`` on parameter sinks whose callers all pass static values."""
    late = _Late(repo_root)
    sinks = conn.execute(_CANDIDATES).fetchall()
    if not sinks:
        return {"candidates": 0, "resolved": 0}
    #: ``(function, parameter) -> rows`` of the caller rows, by the part after ``::``.
    bound: dict[str, list[dict[str, Any]]] = {}
    for _id, source, file_path, line, target, raw in (tuple(r) for r in conn.execute(_BOUND)):
        info = _load(raw)
        if info is None:
            continue
        via = str(info.get("bound_via"))
        bound.setdefault(via.split("::", 1)[-1], []).append({
            "via": via, "source": source, "file": file_path, "line": line, "target": target,
            "info": info,
        })
    resolved = 0
    updates: list[tuple[str, int]] = []
    for edge_id, file_path, raw in sinks:
        info = _load(raw)
        if info is None:
            continue
        before = json.dumps(info, sort_keys=True)
        _reset(info)
        if info.get("unresolved") and info.get("unresolved_reason") == "name_is_parameter":
            plan = _plan(conn, info, file_path, bound, late)
            if plan is not None:
                names, call_sites, confidence, via, cross = plan
                info.update(
                    resolved_names=names, target_source=SOURCE, call_sites=call_sites,
                    bound_via=via, confidence=confidence, confidence_tier="INFERRED",
                )
                if cross:
                    info["cross_file_sites"] = cross
                resolved += 1
        after = json.dumps(info, sort_keys=True)
        if after != before:
            updates.append((json.dumps(info, separators=(",", ":")), edge_id))
    if updates:
        conn.executemany("UPDATE edges SET extra = ? WHERE id = ?", updates)
        if commit:
            conn.commit()
    return {"candidates": len(sinks), "resolved": resolved}


def _reset(info: dict[str, Any]) -> None:
    if info.get("target_source") == SOURCE:
        for field in _OWNED:
            info.pop(field, None)
        info.pop("resolved_names", None)
        info.update(confidence=0.6, confidence_tier="INFERRED")


def _plan(
    conn: sqlite3.Connection, info: dict[str, Any], file_path: str,
    bound: dict[str, list[dict[str, Any]]], late: _Late,
) -> tuple[dict[str, str], int, float, str, int] | None:
    function = str(info["parameter_function"])
    parameter = str(info.get("parameter", ""))
    rows = [
        r for r in bound.get(f"{function}({parameter})", [])
        if file_path.endswith("/" + r["via"].split("::", 1)[0])
    ]
    qualified = f"{file_path}::{function}"
    if conn.execute(
        "SELECT COUNT(*) FROM nodes WHERE file_path = ? AND name = ? AND kind = 'Function'",
        (file_path, function),
    ).fetchone()[0] != 1:
        return None
    calls = [
        (r[0], r[1], r[2]) for r in conn.execute(
            "SELECT source_qualified, file_path, line FROM edges WHERE kind = 'CALLS' "
            "AND target_qualified = ?", (qualified,),
        ).fetchall()
    ]
    if not calls:
        return None
    if any(r["info"].get("unresolved_reason") for r in rows):
        return None
    by_site: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for r in rows:
        by_site.setdefault((r["file"], r["line"]), []).append(r)
    names: dict[str, str] = {}
    confidence = 1.0
    via = rows[0]["via"] if rows else ""
    cross = 0

    def add(source: str, call_file: str, line: int, index: int, target: str, conf: float) -> None:
        nonlocal confidence
        caller = source.split("::", 1)[-1].rsplit(".", 1)[-1]
        key = f"{caller}:{line}" + (f"#{index + 1}" if index else "")
        if call_file != file_path:
            key = f"{_module(call_file, late)}.{key}"
        value = target.split(":", 2)[-1]
        names[key] = value
        confidence = min(confidence, conf)

    for source, call_file, line in sorted(set(calls)):
        site = by_site.get((call_file, line))
        if site:
            for index, r in enumerate(site):
                if r["info"].get("resolved_names") or r["info"].get("unresolved"):
                    return None
                add(source, call_file, line, index, r["target"],
                    float(r["info"].get("confidence", 0.4)))
            continue
        # A call the build wrote no row for: only another, non-test file can be read late.
        if call_file == file_path or _is_test(call_file, late) or cross >= MAX_LATE_SITES:
            return None
        got = late.bind(call_file, line, file_path, function, info)
        if not got:
            return None
        for index, (target, extra) in enumerate(got):
            if extra.get("unresolved") or extra.get("unresolved_reason") or not extra.get(
                "bound_via"
            ) or extra.get("target_source") != "parameter" or "resolved_names" in extra:
                return None
            if not via:
                via = str(extra["bound_via"])
            add(source, call_file, line, index, target, float(extra.get("confidence", 0.4)))
        cross += 1
    if not names or len({*names.values()}) > MAX_SITES or len(names) > MAX_SITES:
        return None
    return names, len(set(calls)), confidence, via, cross


def _module(path: str, late: _Late) -> str:
    """The caller file as a repo-relative dotted module, so two files named alike stay apart."""
    try:
        rel = Path(path).resolve().relative_to(late.root) if late.root else Path(path)
    except (OSError, ValueError):
        rel = Path(path)
    return ".".join(rel.with_suffix("").parts[-4:])


def _is_test(path: str, late: _Late) -> bool:
    from .parser import is_test_file

    root = str(late.root) if late.root is not None else None
    return bool(is_test_file(path, root))
