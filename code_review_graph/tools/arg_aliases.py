"""Argument unification for the MCP tool front ends (query side only).

Every tool in ``main.py`` names one idea one way: ``max_results``, ``max_files``,
``max_depth``, ``file_pattern``, ``max_results_per_repo``. The older names
(``limit``, ``top_n``, ``files_limit``, ``depth``, ``file_path_pattern``) keep working
with the meaning they always had. This module folds an alias into its canonical
name before an implementation function is called, and records which aliases a call
used so the reply can say so (``deprecated_params_used``).

Nothing here is imported by an index build; ``main.py`` imports it when a tool runs.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any

DEPRECATED_KEY = "deprecated_params_used"


def pick(
    canonical: Any,
    alias: Any,
    *,
    alias_name: str,
    used: list[str],
    alias_default: Any = None,
    alias_wins: bool = False,
) -> Any:
    """The value a call means when it may spell one parameter two ways.

    The canonical value wins when it is given (not ``None``). *alias_wins* keeps a
    legacy precedence (``query_graph_tool``: ``limit`` beats ``max_results``).

    An alias counts as used when it is set and differs from *alias_default*, the
    default its signature declares: a caller that passes exactly the default cannot
    be told from one that passed nothing, and the answer is the same either way.
    A used alias is appended to *used*.
    """
    alias_given = alias is not None and alias != alias_default
    if alias_given:
        used.append(alias_name)
    if alias_wins and alias_given:
        return alias
    if canonical is not None:
        return canonical
    return alias


def only_if_set(func: Callable[..., Any], **candidates: Any) -> dict[str, Any]:
    """The candidate keyword arguments that were set, for a function that may not take them yet.

    A parameter left at ``None`` is never forwarded, so a call that does not use it
    reaches *func* exactly as it did before the parameter existed. A parameter that
    was set but that *func* does not accept raises ``ValueError`` naming it, instead of
    a ``TypeError`` from deep inside the call.
    """
    given = {name: value for name, value in candidates.items() if value is not None}
    if not given:
        return {}
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return given
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return given
    missing = sorted(name for name in given if name not in params)
    if missing:
        raise ValueError(f"this server build does not accept {', '.join(missing)} here yet")
    return given


def stamp(
    result: Any,
    used: list[str] | None = None,
    cost: dict[str, Any] | None = None,
) -> Any:
    """A copy of *result* with ``deprecated_params_used`` and ``_cost`` added when there are any.

    A reply that is not a dict is returned as it is. The copy is shallow: a cached reply
    shared between calls is never mutated.
    """
    if not isinstance(result, dict) or not (used or cost):
        return result
    stamped = dict(result)
    if used:
        stamped[DEPRECATED_KEY] = sorted(set(used))
    if cost:
        stamped["_cost"] = cost
    return stamped


def cost_of(
    work_seconds: float, caches: dict[str, tuple[int, int, int]],
    ledger: dict[str, tuple[int, int, int]] | None = None,
) -> dict[str, Any]:
    """``{"work_ms": int, "cache": "warm" | "cold" | "none"}``: how long the body ran and
    whether it was answered from a registered cache.

    Each value in *caches* is ``(hits, misses, size)`` as the registered caches were asked
    during the call. The caches that hold a finished answer (``query_cache.register(...,
    result=True)``) decide: ``cold`` when one of them missed (the answer was worked out),
    ``warm`` when they were asked and all hit. The small helper caches (route
    normalisation, path splitting) are read only when no result cache was asked, because a
    repeat served from a stored answer still misses them for a name it has not met.
    ``none`` when no cache was asked. *ledger*, when given, is the outcomes this call alone
    recorded (``query_cache.ledger_use``), which the process-wide *caches* cannot separate
    from a call that overlaps in time; it replaces *caches* for the result caches.
    """
    from ..query_cache import is_result_cache

    cost: dict[str, Any] = {"work_ms": max(0, int(work_seconds * 1000))}
    results = {n: v for n, v in (ledger or {}).items() if is_result_cache(n)}
    if not results:
        results = {n: v for n, v in caches.items() if is_result_cache(n)}
    chosen = results or caches
    hits = sum(h for h, _m, _s in chosen.values())
    misses = sum(m for _h, m, _s in chosen.values())
    if misses:
        cost["cache"] = "cold"
    elif hits:
        cost["cache"] = "warm"
    else:
        cost["cache"] = "none"
    return cost
