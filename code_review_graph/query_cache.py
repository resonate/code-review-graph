"""Bounded caches for pure route functions used while answering a query, and their hit counts.

``feign_links.normalize_route`` and friends are called millions of times in one cross-repo join
on a few thousand distinct strings. They are pure (a string in, a string, tuple or bool out) so
their results can be shared, and the results are immutable so a caller cannot change one for the
next call.

They are wrapped here, not decorated in ``feign_links``, because that module is part of what a
graph build runs: editing it would change the index fingerprint and force a reindex for a
query-side speed-up. Query-side modules call these wrappers; the build keeps the originals.

:func:`snapshot` and :func:`delta` read ``cache_info()`` of every registered cache (these and the
``lru_cache`` helpers other modules register) so the tool timing log can say how much a call
leaned on them. The counters are process-wide: calls that overlap in time see each other's hits.
"""

from __future__ import annotations

import contextvars
import importlib
import threading
from collections.abc import Callable
from functools import lru_cache
from typing import Any, NamedTuple, Optional, TypeVar

from . import feign_links as fl

__all__ = [
    "CountedCache", "delta", "end_ledger", "format_delta", "is_result_cache", "ledger_use",
    "method_matches", "normalize_route", "note", "register", "segments", "snapshot",
    "start_ledger",
]

F = TypeVar("F", bound=Callable[..., Any])

_LOCK = threading.Lock()
_REGISTRY: dict[str, Any] = {}
#: Names of the caches that hold a finished tool answer (as opposed to the small ``lru_cache``
#: helpers that normalise a route or split a path). ``_cost.cache`` is decided by these.
_RESULT_NAMES: set[str] = set()

# ``lru_cache`` helpers that already exist elsewhere: (module, attribute). They are registered on
# the first snapshot, so importing this module does not import them.
_EXISTING = (
    ("code_review_graph.refactor", "_path_segments"),
    ("code_review_graph.amqp_join", "_words"),
)
_existing_done = False


def register(name: str, cached: Any, *, result: bool = False) -> Any:
    """Add *cached* (anything with ``cache_info()``) to the timing log under *name*.

    *result* marks a cache that holds a finished answer or a stored result (the analysis
    results, the stored betweenness scores): ``_cost.cache`` reads those, and the helper
    caches only when no result cache was asked.
    """
    with _LOCK:
        _REGISTRY[name] = cached
        if result:
            _RESULT_NAMES.add(name)
    return cached


def is_result_cache(name: str) -> bool:
    """Whether *name* was registered as a result cache."""
    with _LOCK:
        return name in _RESULT_NAMES


class CacheInfo(NamedTuple):
    hits: int
    misses: int
    currsize: int


class CountedCache:
    """Counters for a stored result that is not an ``lru_cache`` (a row in the graph's
    ``metadata`` table, say): ``hit`` when the stored value was used, ``miss`` when it was
    worked out again. Registers itself as a result cache under *name*."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._lock = threading.Lock()
        self._hits = 0
        self._misses = 0
        register(name, self, result=True)

    def hit(self) -> None:
        with self._lock:
            self._hits += 1
        note(self.name, True)

    def miss(self) -> None:
        with self._lock:
            self._misses += 1
        note(self.name, False)

    def cache_info(self) -> CacheInfo:
        with self._lock:
            return CacheInfo(self._hits, self._misses, 0)


#: Result-cache outcomes of the tool call running in this context: ``{name: [hits, misses]}``.
#: The process-wide counters are shared by calls that overlap in time; this ledger is not, so
#: one call's miss is never read as another's.
_LEDGER: contextvars.ContextVar[Optional[dict[str, list[int]]]] = contextvars.ContextVar(
    "crg_cache_ledger", default=None,
)


def start_ledger() -> contextvars.Token[Optional[dict[str, list[int]]]]:
    """Begin recording result-cache outcomes for the call running in this context."""
    return _LEDGER.set({})


def end_ledger(token: contextvars.Token[Optional[dict[str, list[int]]]]) -> None:
    _LEDGER.reset(token)


def note(name: str, hit: bool) -> None:
    """Record one result-cache ask in the running call's ledger, if there is one."""
    ledger = _LEDGER.get()
    if ledger is not None:
        ledger.setdefault(name, [0, 0])[0 if hit else 1] += 1


def ledger_use() -> dict[str, tuple[int, int, int]]:
    """The running call's ledger as ``{name: (hits, misses, 0)}`` (empty with none)."""
    ledger = _LEDGER.get()
    return {n: (h, m, 0) for n, (h, m) in (ledger or {}).items()}


def cache(name: str, maxsize: int) -> Callable[[F], F]:
    """``lru_cache(maxsize)`` that also registers the function for the timing log."""

    def wrap(fn: F) -> F:
        return register(name, lru_cache(maxsize=maxsize)(fn))  # type: ignore[no-any-return]

    return wrap


normalize_route = cache("normalize_route", 65536)(fl.normalize_route)
segments = cache("segments", 65536)(fl._segments)
method_matches = cache("method_matches", 1024)(fl._method_matches)


def _register_existing() -> None:
    global _existing_done
    if _existing_done:
        return
    _existing_done = True
    for module, attribute in _EXISTING:
        try:
            found = getattr(importlib.import_module(module), attribute)
        except (ImportError, AttributeError):
            continue
        if hasattr(found, "cache_info"):
            register(f"{module.rsplit('.', 1)[-1]}.{attribute.lstrip('_')}", found)


def snapshot() -> dict[str, tuple[int, int, int]]:
    """``{name: (hits, misses, size)}`` for every registered cache."""
    _register_existing()
    with _LOCK:
        caches = dict(_REGISTRY)
    out: dict[str, tuple[int, int, int]] = {}
    for name, found in caches.items():
        info = found.cache_info()
        out[name] = (info.hits, info.misses, info.currsize)
    return out


def delta(
    before: dict[str, tuple[int, int, int]], after: dict[str, tuple[int, int, int]],
) -> dict[str, tuple[int, int, int]]:
    """Per cache ``(hits, misses, size)``: the hits and misses between two snapshots, and the
    size at the end. A cache nobody used between them is left out."""
    out: dict[str, tuple[int, int, int]] = {}
    for name, (hits, misses, size) in after.items():
        was_hits, was_misses, _ = before.get(name, (0, 0, 0))
        used = (hits - was_hits, misses - was_misses)
        if used != (0, 0):
            out[name] = (used[0], used[1], size)
    return out


def format_delta(used: dict[str, tuple[int, int, int]]) -> str:
    """``name:hits/misses/size`` joined by commas, ``-`` when no cache was used."""
    if not used:
        return "-"
    return ",".join(f"{name}:{h}/{m}/{s}" for name, (h, m, s) in sorted(used.items()))
