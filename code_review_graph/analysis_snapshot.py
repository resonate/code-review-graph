"""Whole-graph analyses on an in-memory copy of the graph, and a cache of their results.

``get_knowledge_gaps_tool`` reads every edge, every node and, for each hotspot candidate, a
test lookup. Run against the graph file on the ECS task that is hundreds of thousands of
random page reads, measured at 0.7 to 1 ms each (a 254 MB graph: 4.4 s to count its edges
from the file, 3 ms from memory, 2.3 s to copy into memory). The CPU and the file's
sequential throughput are not the limit, so the cheapest fix that cannot change an answer is
to read the file once, in order, into an in-memory SQLite database and run the same analysis
on that.

Two parts, both query side only (nothing here is imported by a graph build, so the index
fingerprint does not move):

* :func:`in_memory_snapshot` swaps the store's connection for a memory copy for the length of
  a ``with`` block. It skips graphs over ``CRG_SNAPSHOT_MAX_MB`` (default 1024), and holds at
  most ``CRG_SNAPSHOT_SLOTS`` copies at once (default 2) so concurrent calls cannot add up to
  more memory than the task has; a call that cannot get a slot runs on the file as before.
* :class:`ResultCache` keeps the finished, untruncated result of an analysis per graph state,
  so each cursor page of the same query reads it instead of computing it again.
"""

from __future__ import annotations

import copy
import logging
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NamedTuple

from .constants import env_int
from .query_cache import note as note_cache
from .query_cache import register as register_cache

logger = logging.getLogger(__name__)

__all__ = ["RESULTS", "ResultCache", "cached_on_snapshot", "file_state", "in_memory_snapshot"]

_MAX_MB = env_int("CRG_SNAPSHOT_MAX_MB", 1024)
_SLOTS = max(1, env_int("CRG_SNAPSHOT_SLOTS", 2))
_SLOT_WAIT_SECONDS = 0.0
_slots = threading.BoundedSemaphore(_SLOTS)


#: A WAL file is a 32-byte header followed by frames; no more than that means no committed write.
_WAL_HEADER_BYTES = 32


def file_state(db_path: Path) -> tuple[int, int, int, int] | None:
    """Cheap fingerprint of a graph file: size and mtime of the database and its WAL.

    A write to a WAL-mode database lands in the ``-wal`` file first, so the main file's
    mtime alone can stay put after an edit. A WAL with no frames says nothing about the
    data, and SQLite deletes and recreates it as connections close and open, so its mtime
    changes on every call: it counts only once it holds frames, or the key would never match
    twice. ``None`` when the file cannot be read, which a caller treats as "do not cache".
    """
    try:
        main = os.stat(db_path)
    except OSError:
        return None
    wal_state = (0, 0)
    try:
        wal = os.stat(db_path.with_name(db_path.name + "-wal"))
        if wal.st_size > _WAL_HEADER_BYTES:
            wal_state = (wal.st_mtime_ns, wal.st_size)
    except OSError:
        pass
    return (main.st_mtime_ns, main.st_size, *wal_state)


@contextmanager
def in_memory_snapshot(store: Any) -> Iterator[bool]:
    """Point *store* at an in-memory copy of its graph inside the block; yield whether it did.

    The store keeps its own connection to the file and gets it back on exit, so closing the
    store afterwards behaves as always. Anything that goes wrong while copying is logged and
    leaves the store on the file.
    """
    db_path = Path(store.db_path)
    try:
        size_mb = db_path.stat().st_size / 1048576
    except OSError:
        yield False
        return
    if _MAX_MB <= 0 or size_mb > _MAX_MB:
        yield False
        return
    if not _slots.acquire(timeout=_SLOT_WAIT_SECONDS):
        yield False
        return
    file_conn = store._conn
    mem: sqlite3.Connection | None = None
    swapped = False
    try:
        started = time.monotonic()
        try:
            mem = sqlite3.connect(
                ":memory:", check_same_thread=False, isolation_level=None,
            )
            file_conn.backup(mem)
            mem.row_factory = sqlite3.Row
            # A store registers this SQL function on its own connection (the impact traversal
            # joins on it); a copy made by ``backup`` does not carry it.
            from .graph import _parent_dir

            mem.create_function("crg_parent_dir", 1, _parent_dir, deterministic=True)
            store._conn = mem
            swapped = True
            logger.info(
                "analysis snapshot: copied %.0f MB in %.2f s", size_mb,
                time.monotonic() - started,
            )
        except sqlite3.Error as exc:
            logger.warning("analysis snapshot failed, using the file: %s", exc)
        yield swapped
    finally:
        if swapped:
            store._conn = file_conn
        if mem is not None:
            try:
                mem.close()
            except sqlite3.Error:  # pragma: no cover - dead handle
                logger.debug("Could not close the snapshot connection")
        _slots.release()


class CacheInfo(NamedTuple):
    hits: int
    misses: int
    currsize: int


class ResultCache:
    """A small LRU of finished results, keyed by what was asked and the graph file's state.

    ``get_or_compute`` runs *compute* once per key. Two callers asking for the same key at
    the same time share one computation: the second waits and reads the first's result. A
    result is deep-copied on the way in and out, so a caller that edits what it got cannot
    change what the next caller reads.
    """

    def __init__(self, max_entries: int = 8) -> None:
        self._max = max(1, max_entries)
        self._lock = threading.Lock()
        self._data: OrderedDict[Any, Any] = OrderedDict()
        self._building: dict[Any, threading.Event] = {}
        self._hits = 0
        self._misses = 0

    def cache_info(self) -> CacheInfo:
        """Hits, misses and size, in the shape the tool timing log reads (``_cost.cache``).

        A key that is never cached (it holds ``None``) was not asked of the cache, so it counts
        as neither.
        """
        with self._lock:
            return CacheInfo(self._hits, self._misses, len(self._data))

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def get_or_compute(self, key: Any, compute: Callable[[], Any]) -> tuple[Any, bool]:
        """``(result, was_cached)``. A key containing ``None`` is never cached."""
        if key is None or (isinstance(key, tuple) and None in key):
            return compute(), False
        while True:
            with self._lock:
                if key in self._data:
                    self._data.move_to_end(key)
                    self._hits += 1
                    note_cache("analysis_results", True)
                    return copy.deepcopy(self._data[key]), True
                waiting = self._building.get(key)
                if waiting is None:
                    self._building[key] = threading.Event()
                    self._misses += 1
                    note_cache("analysis_results", False)
                    break
            waiting.wait()
        try:
            value = compute()
            with self._lock:
                self._data[key] = copy.deepcopy(value)
                self._data.move_to_end(key)
                while len(self._data) > self._max:
                    self._data.popitem(last=False)
            return value, False
        finally:
            with self._lock:
                self._building.pop(key).set()


RESULTS = ResultCache(max_entries=env_int("CRG_ANALYSIS_CACHE_ENTRIES", 8))

# ``_cost.cache`` reads the registered caches; without this the analysis results (dead code,
# suggested questions, impact radius, graph stats) answered from here reported "none".
register_cache("analysis_results", RESULTS, result=True)


def cached_on_snapshot(
    store: Any, name: str, args: tuple[Any, ...], compute: Callable[[], Any],
) -> Any:
    """Run *compute* on an in-memory copy of the graph, once per graph state and *args*.

    *args* must hold every argument that changes what *compute* returns. The key also holds
    the graph path and the file state, so an edit to the graph misses. Use it only for a
    read-only *compute*: a write into the copy is lost, and *compute* must not read anything
    outside the graph file (source files, the VCS) unless *args* covers it.
    """
    state = file_state(Path(store.db_path))
    # ``ResultCache`` never stores a key that contains ``None``, and an argument left at its
    # default is often ``None``: spell it so the key can match. Every argument is tagged so a
    # caller's own string can never equal the stand-in for ``None``.
    spelled = tuple(("none",) if a is None else ("value", a) for a in args)
    key = None if state is None else (name, str(store.db_path), state, *spelled)

    def run() -> Any:
        with in_memory_snapshot(store):
            return compute()

    value, _ = RESULTS.get_or_compute(key, run)
    return value
