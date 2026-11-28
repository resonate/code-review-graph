"""Fast changed-file path resolution for ``get_impact_radius``.

``_common._resolve_graph_file_paths_with_unmatched`` asks the store for an
exact node lookup and two ``LIKE '%suffix'`` scans of the whole nodes table for
every changed file, so its cost grows with files times nodes. This module reads
the distinct file paths of the graph once per call and matches every changed
path in Python with the same rules, the same return shape and the same order.
It only reads the graph, so it cannot change what a build writes.
"""

from __future__ import annotations

from pathlib import Path

from ..graph import GraphStore, _sanitize_name
from ..parser import normalize_file_path

# ``LIKE`` folds ASCII letters only; ``str.lower`` would also fold non-ASCII.
_ASCII_LOWER = {i: i + 32 for i in range(65, 91)}


def resolve_graph_file_paths_with_unmatched(
    store: GraphStore, root: Path, file_paths: list[str],
) -> tuple[list[str], list[str]]:
    """Return ``(matched graph paths, unmatched requested paths)``.

    Same contract as ``_common._resolve_graph_file_paths_with_unmatched``:
    exact matches of each candidate come first, then every stored path that
    ends with a candidate (ASCII case-insensitive, in the store's DISTINCT
    order), de-duplicated across the whole call.
    """
    if not file_paths:
        return [], []
    paths = [
        r[0] for r in store._conn.execute("SELECT DISTINCT file_path FROM nodes")
        if r[0] is not None
    ]
    exact = set(paths)
    lowered = [p.translate(_ASCII_LOWER) for p in paths]

    resolved: list[str] = []
    unmatched: list[str] = []
    seen: set[str] = set()
    unmatched_seen: set[str] = set()

    def add(path: str) -> None:
        if path not in seen:
            resolved.append(path)
            seen.add(path)

    for file_path in file_paths:
        matched = False
        raw = file_path.replace("\\", "/")
        candidates = [raw]
        path = Path(file_path)
        if path.is_absolute():
            try:
                candidates.append(str(path.resolve().relative_to(root)).replace("\\", "/"))
            except ValueError:
                pass
        else:
            candidates.append(normalize_file_path(root / path))

        for candidate in candidates:
            if normalize_file_path(candidate) in exact:
                matched = True
                add(candidate)

        suffixes: list[str] = []
        for candidate in candidates:
            normalized = candidate.replace("\\", "/")
            if normalized not in suffixes:
                suffixes.append(normalized)

        for suffix in suffixes:
            tail = normalize_file_path(suffix).translate(_ASCII_LOWER)
            for i, low in enumerate(lowered):
                if low.endswith(tail):
                    matched = True
                    add(paths[i])
        if not matched and file_path not in unmatched_seen:
            unmatched_seen.add(file_path)
            unmatched.append(_sanitize_name(file_path).replace("\n", " "))

    return resolved, unmatched
