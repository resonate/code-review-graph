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
  caller row that names the parameter statically; a call that passes a variable, an argument
  that is missing, or a caller in a file that is not read as AWS code leaves a call edge without
  such a row;
* no caller row of that function is unresolved (``argument_not_static``);
* at most :data:`MAX_SITES` distinct names.

``target_source: parameter_callers`` and ``call_sites`` say how the name was found, and the
confidence is that of the weakest caller row. The pass is idempotent.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any

logger = logging.getLogger(__name__)

__all__ = ["resolve_param_names", "SOURCE", "MAX_SITES"]

SOURCE = "parameter_callers"
MAX_SITES = 12
_OWNED = ("target_source", "call_sites", "bound_via")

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


def resolve_param_names(conn: sqlite3.Connection, commit: bool = True) -> dict[str, int]:
    """Record ``resolved_names`` on parameter sinks whose callers all pass static values."""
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
            plan = _plan(conn, info, file_path, bound)
            if plan is not None:
                names, call_sites, confidence, via = plan
                info.update(
                    resolved_names=names, target_source=SOURCE, call_sites=call_sites,
                    bound_via=via, confidence=confidence, confidence_tier="INFERRED",
                )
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
    bound: dict[str, list[dict[str, Any]]],
) -> tuple[dict[str, str], int, float, str] | None:
    function = str(info["parameter_function"])
    parameter = str(info.get("parameter", ""))
    rows = [
        r for r in bound.get(f"{function}({parameter})", [])
        if file_path.endswith("/" + r["via"].split("::", 1)[0])
    ]
    if not rows:
        return None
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
    for source, call_file, line in sorted(set(calls)):
        site = by_site.get((call_file, line))
        if not site:
            return None
        caller = source.split("::", 1)[-1].rsplit(".", 1)[-1]
        for index, r in enumerate(site):
            key = f"{caller}:{line}" + (f"#{index + 1}" if index else "")
            if r["info"].get("resolved_names") or r["info"].get("unresolved"):
                return None
            names[key] = r["target"].split(":", 2)[-1]
            confidence = min(confidence, float(r["info"].get("confidence", 0.4)))
    if not names or len({*names.values()}) > MAX_SITES or len(names) > MAX_SITES:
        return None
    via = rows[0]["via"]
    return names, len(set(calls)), confidence, via
