"""Row totals of a graph, stored in ``metadata`` when a write pass ends.

Counting every node and edge is a full scan of the file. On a graph read over a network
disk the first call after a reindex pays for it (seconds on a large graph) in every tool
that stamps a cursor, prints ``status`` or opens ``doctor``. The indexer already holds the
numbers when a build, an update or a ``forget`` finishes, so it writes them down once,
together with a marker that says which graph state they describe. A reader trusts the stored
row only while the marker still equals the marker of the file it reads, and otherwise counts
as before: a missing, stale or unreadable row costs time and never gives a wrong number.

The marker is what ``repo_cache`` already reads cheaply: the highest ``id`` of the nodes and
of the edges (the right edge of each rowid tree), their ``AUTOINCREMENT`` counters, and the
build time. Every insert moves a counter. A deletion that inserts nothing does not, so every
store method that deletes nodes or edges drops the row in the same transaction, and a write
pass drops it before it starts and writes it when it ends.

Only unfiltered totals and plain per-kind counts are stored (the file languages are the distinct ones of the ``File`` nodes; the per-kind node counts fold
Verilog signals into ``Signal`` exactly as ``GraphStore.get_stats`` always reported them).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any

logger = logging.getLogger(__name__)

__all__ = ["KEY", "marker", "count_rows", "write", "drop", "read"]

#: ``metadata`` key of the stored row.
KEY = "graph_counts"
_VERSION = 1

_NODES_BY_KIND_SQL = (
    "SELECT CASE WHEN extra LIKE '%\"verilog_kind\"%' THEN 'Signal' "
    "ELSE kind END AS display_kind, COUNT(*) AS cnt FROM nodes "
    "GROUP BY CASE WHEN extra LIKE '%\"verilog_kind\"%' "
    "THEN 'Signal' ELSE kind END"
)


def marker(conn: sqlite3.Connection) -> list[Any] | None:
    """Which graph state the file holds, from a handful of page reads. ``None`` if unreadable."""
    try:
        meta = conn.execute(
            "SELECT value FROM metadata WHERE key = 'last_updated'"
        ).fetchone()
        counters = dict(conn.execute(
            "SELECT name, seq FROM sqlite_sequence WHERE name IN ('nodes', 'edges')"
        ).fetchall())
        highs = [
            conn.execute(f"SELECT MAX(id) FROM {table}").fetchone()[0]  # noqa: S608  # nosec B608
            for table in ("nodes", "edges")
        ]
    except sqlite3.Error:
        return None
    return [
        meta[0] if meta else None,
        highs[0], counters.get("nodes"), highs[1], counters.get("edges"),
    ]


def count_rows(conn: sqlite3.Connection) -> dict[str, Any]:
    """Count the totals the way every reader used to (full scans)."""
    return {
        "nodes": int(conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]),
        "edges": int(conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]),
        "files": int(conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE kind = 'File'"
        ).fetchone()[0]),
        "languages": [
            row[0] for row in conn.execute(
                "SELECT DISTINCT language FROM nodes WHERE kind = 'File' "
                "AND language IS NOT NULL AND language != '' ORDER BY language"
            )
        ],
        "nodes_by_kind": {
            row[0]: int(row[1]) for row in conn.execute(_NODES_BY_KIND_SQL)
        },
        "edges_by_kind": {
            row[0]: int(row[1])
            for row in conn.execute("SELECT kind, COUNT(*) FROM edges GROUP BY kind")
        },
    }


def write(conn: sqlite3.Connection, extra: dict[str, Any] | None = None) -> bool:
    """Count now and store the row with the marker of the state it counted. Commits.

    Skipped (returns ``False``) while the connection holds an open transaction, because the
    commit would then publish rows the caller has not finished with. The marker is read before
    and after counting and the row is kept only when both agree.
    """
    if conn.in_transaction:
        return False
    try:
        before = marker(conn)
        if before is None:
            return False
        row = count_rows(conn)
        if extra:
            row.update(extra)
        if marker(conn) != before:
            return False
        row.update(v=_VERSION, marker=before)
        conn.execute(
            "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
            (KEY, json.dumps(row, separators=(",", ":"), sort_keys=True)),
        )
        conn.commit()
        return True
    except sqlite3.Error as exc:
        logger.warning("Could not store the graph totals: %s", exc)
        conn.rollback()
        return False


def drop(conn: sqlite3.Connection) -> None:
    """Forget the stored row. Does not commit: it rides on the caller's transaction."""
    conn.execute("DELETE FROM metadata WHERE key = ?", (KEY,))


def read(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """The stored totals when they describe the file as it is now, else ``None``."""
    try:
        found = conn.execute("SELECT value FROM metadata WHERE key = ?", (KEY,)).fetchone()
        if found is None:
            return None
        row = json.loads(found[0])
        if not isinstance(row, dict) or row.get("v") != _VERSION:
            return None
        if row.get("marker") != marker(conn):
            return None
        for name in ("nodes", "edges", "files"):
            if not isinstance(row.get(name), int):
                return None
        if not isinstance(row.get("nodes_by_kind"), dict):
            return None
        if not isinstance(row.get("edges_by_kind"), dict):
            return None
        if not isinstance(row.get("languages"), list):
            return None
        return row
    except (sqlite3.Error, ValueError, TypeError):
        return None
