"""Fast changed-file path resolution for ``get_impact_radius``.

``_common._resolve_graph_file_paths_with_unmatched`` asks the store for an
exact node lookup and two ``LIKE '%suffix'`` scans of the whole nodes table for
every changed file, so its cost grows with files times nodes. This module reads
the distinct file paths of the graph once per call and matches every changed
path in Python with the same rules, the same return shape and the same order.
It only reads the graph, so it cannot change what a build writes.
"""

from __future__ import annotations

import threading
from pathlib import Path

from ..graph import GraphStore, _sanitize_name
from ..parser import normalize_file_path
from ..repo_cache import graph_stamp_for_db

# ``LIKE`` folds ASCII letters only; ``str.lower`` would also fold non-ASCII.
_ASCII_LOWER = {i: i + 32 for i in range(65, 91)}


_PATHS_LOCK = threading.Lock()
#: ``db path -> (graph stamp, paths, exact, lowered)``: the distinct file paths of a graph as of
#: the state it was in. Reading them touches the whole ``nodes`` index, which on a network disk
#: was 1.5 s of a warm call; the graph's content stamp says when they are still right.
_PATHS_MEMO: dict[str, tuple[object, list[str], set[str], list[str]]] = {}
_PATHS_MEMO_MAX = 64


def clear_graph_paths_memo() -> None:
    with _PATHS_LOCK:
        _PATHS_MEMO.clear()


def _graph_paths(store: GraphStore) -> tuple[list[str], set[str], list[str]]:
    """``(paths, exact, lowered)`` of the graph, from the memo while its state is unchanged."""
    db_path = getattr(store, "db_path", None)
    stamp = graph_stamp_for_db(Path(db_path)) if db_path else None
    key = str(db_path)
    if stamp is not None:
        with _PATHS_LOCK:
            known = _PATHS_MEMO.get(key)
        if known is not None and known[0] == stamp:
            return known[1], known[2], known[3]
    paths = [
        r[0] for r in store._conn.execute("SELECT DISTINCT file_path FROM nodes")
        if r[0] is not None
    ]
    exact = set(paths)
    lowered = [p.translate(_ASCII_LOWER) for p in paths]
    if stamp is not None:
        with _PATHS_LOCK:
            if len(_PATHS_MEMO) >= _PATHS_MEMO_MAX:
                _PATHS_MEMO.clear()
            _PATHS_MEMO[key] = (stamp, paths, exact, lowered)
    return paths, exact, lowered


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
    paths, exact, lowered = _graph_paths(store)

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
