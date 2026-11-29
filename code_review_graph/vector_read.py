"""Read stored vectors for a search without opening the graph file for writing.

``search._embedding_search`` skips the vector side for a read-only ``GraphStore`` because
``EmbeddingStore`` opens a writable connection that creates and migrates its table. On a
graph that already holds vectors in the current table shape there is nothing to create,
yet the writable open still costs: the last writable connection to close checkpoints any
frames a reader left in the ``-wal``, which moves the modification time of the graph file
and so drops every cache keyed on the file state.

This module gives the search a vector side that only reads:

* :func:`vectors_readable_as_stored` says whether the table exists, holds a row and has
  the ``provider`` column (so no migration is pending);
* :class:`ReadOnlyEmbeddingStore` is an ``EmbeddingStore`` on a ``mode=ro`` connection
  that runs no schema statement. The provider still embeds the query, in memory;
* :func:`reading_vectors_only` turns it on for the calls made inside the ``with`` block,
  for read-only stores only. Every other caller of ``hybrid_search`` is unchanged.

``search.py`` and ``embeddings.py`` are part of the index fingerprint, so the switch is
installed here, around ``search._embedding_search``, instead of being written there.
"""

from __future__ import annotations

import contextvars
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import embeddings as _embeddings
from . import search as _search
from .embeddings import EmbeddingStore

logger = logging.getLogger(__name__)

_READING_ONLY: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "crg_reading_vectors_only", default=False,
)


def read_only_uri(db_path: Path) -> str:
    """The URI ``GraphStore`` uses for a read-only open: no sidecar is created or updated."""
    sidecar = any(
        db_path.with_name(db_path.name + suffix).exists() for suffix in ("-wal", "-shm")
    )
    return f"{db_path.resolve().as_uri()}?mode=ro" + ("" if sidecar else "&immutable=1")


def _table_state(db_path: Path) -> tuple[bool, bool]:
    """``(ready, has_row)``: the table exists in the current shape, and it holds a vector.

    Not ready when there is no table, no ``provider`` column (an earlier release's table,
    which the writable open migrates) or the file cannot be read.
    """
    try:
        if not db_path.is_file():
            return False, False
        conn = sqlite3.connect(read_only_uri(db_path), uri=True, timeout=5)
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(embeddings)")}
            if not {"qualified_name", "vector", "provider"} <= columns:
                return False, False
            return True, conn.execute("SELECT 1 FROM embeddings LIMIT 1").fetchone() is not None
        finally:
            conn.close()
    except (OSError, ValueError, sqlite3.Error):
        return False, False


def vector_table_ready(db_path: Path) -> bool:
    """Whether the vector table exists and needs no migration, so it can be read as it is."""
    return _table_state(db_path)[0]


def vectors_readable_as_stored(db_path: Path) -> bool:
    """Whether the graph holds vectors a read-only connection can serve as they are."""
    return all(_table_state(db_path))


class ReadOnlyEmbeddingStore(EmbeddingStore):
    """An ``EmbeddingStore`` that reads the stored vectors and can write nothing."""

    def __init__(
        self,
        db_path: str | Path,
        provider: str | None = None,
        model: str | None = None,
    ) -> None:
        # Not super().__init__(): that one opens for writing and runs the schema script.
        # Looked up on the module, like the parent does, so one patch point covers both.
        self.provider = _embeddings.get_provider(provider, model=model)
        self.available = self.provider is not None
        self.db_path = Path(db_path)
        self._conn = sqlite3.connect(
            read_only_uri(self.db_path), uri=True, timeout=30, check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA cache_size=-2000")
        self._conn_file_id = self._file_identity(self.db_path)


def _read_only_embedding_search(
    store: Any,
    query: str,
    limit: int = 50,
    model: str | None = None,
    provider: str | None = None,
    kind: str | None = None,
) -> list[tuple[int, float]]:
    """``search._embedding_search`` over a read-only connection: same ranking, no write."""
    try:
        emb_store = ReadOnlyEmbeddingStore(store.db_path, provider=provider, model=model)
        try:
            if not emb_store.available or not vector_table_ready(emb_store.db_path):
                return []
            count = emb_store.count()
            if count == 0:
                return []
            if kind:
                of_kind = {
                    row[0]
                    for row in store._conn.execute(
                        "SELECT qualified_name FROM nodes WHERE kind = ?", (kind,),
                    )
                }
                results = [
                    hit for hit in emb_store.search(query, limit=count) if hit[0] in of_kind
                ][:limit]
            else:
                results = emb_store.search(query, limit=limit)
            id_scores: list[tuple[int, float]] = []
            for qualified_name, score in results:
                node = store.get_node(qualified_name)
                if node:
                    id_scores.append((node.id, score))
            return id_scores
        finally:
            emb_store.close()
    except Exception as exc:  # the vector side is optional: the keyword side still answers
        logger.warning("Read-only embedding search failed: %s", exc)
        return []


_writable_embedding_search = _search._embedding_search


def _embedding_search(store: Any, query: str, *args: Any, **kwargs: Any) -> list[tuple[int, float]]:
    """Read-only vector search when asked for on a read-only store, else the original."""
    if _READING_ONLY.get() and getattr(store, "read_only", False):
        return _read_only_embedding_search(store, query, *args, **kwargs)
    return _writable_embedding_search(store, query, *args, **kwargs)


_search._embedding_search = _embedding_search


@contextmanager
def reading_vectors_only() -> Iterator[None]:
    """Inside the block, a search on a read-only store reads the stored vectors."""
    token = _READING_ONLY.set(True)
    try:
        yield
    finally:
        _READING_ONLY.reset(token)
