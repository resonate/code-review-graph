"""A cache of the pull-request load (Git fetch, diff and in-memory parse), keyed by commits.

``get_impact_radius_tool`` with ``pr=`` spent about 7 s in its ``scope`` stage on every call,
a repeat included (round 14, live: 7.9 s cold, 7.3 s on repeat: fetch 1.2 to 1.3 s, parse 4.8
to 5.2 s for up to 50 added files). Only the traversal that followed was cached. This module
stores what :func:`code_review_graph.tools.pr_tools.load_pull_request` returns, so a repeat
skips the fetch, the diff and the parse.

How a repeat finds its entry without fetching: ``git ls-remote origin refs/pull/<n>/head``
reads the pull request's head SHA (0.4 to 0.6 s against a 1.2 to 1.3 s fetch). The key is
``("pr_scope", repo, pr, head, base, mode, graph file state, checkout HEAD)``: a new head
SHA (a push), a new base SHA, an edit to the graph or a new checkout commit all miss. The
base is the local ``origin/<default>`` rev-parse for the default base, ``ls-remote`` of the
branch for a named one, or the SHA itself when a full SHA was given.

On a miss the entry is filed under the head and base SHAs the real fetch returned, never the
earlier ``ls-remote`` values, so a force-push between the two calls cannot put a new head's
files under the old head's key. ``ls-remote`` is read-only, uses the same origin-URL checks
as the fetch (no option-like URL, no ``::`` helper), runs without a shell, and any failure
falls through to the path that fetches.

Residual risk, accepted: the parser reads the *checkout's* filesystem for some Java
same-package lookups (``parser.py``, ``_java_same_package_file``), so a dirty working-tree
file can change what an added file resolves to without moving any key above. The checkout's
HEAD is in the key; uncommitted edits are not.

Query side only: nothing here is imported by a graph build.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import pr_blast_radius as pbr
from .analysis_snapshot import ResultCache
from .constants import env_int
from .repo_cache import graph_stamp_for_db

logger = logging.getLogger(__name__)

__all__ = ["SCOPE_RESULTS", "cached_pull_request", "clear_scope_cache"]

#: The scope cache's own result cache. It used to share the 64-entry ``RESULTS`` with about ten
#: other tools, and on the dev task it sat at that cap on every call, so a scope could be pushed
#: out by unrelated calls. An entry is the files and symbols of one pull request (0.01 to 3.7 MB).
SCOPE_RESULTS = ResultCache(
    max_entries=env_int("CRG_PR_SCOPE_CACHE_ENTRIES", 32),
    max_bytes=env_int("CRG_PR_SCOPE_CACHE_MAX_MB", 128) * 1048576,
)

#: The key parts of the last lookup per ``(repo, pr, head, base, mode)``, so a miss can say which
#: part moved. Names, in the order they are compared.
_PARTS = ("head", "base", "graph_state", "checkout")
_LAST_MAX = 256
_last_lock = threading.Lock()
_last_parts: dict[tuple[Any, ...], tuple[Any, ...]] = {}


def clear_scope_cache() -> None:
    """Forget every cached scope and every remembered key (tests)."""
    SCOPE_RESULTS.clear()
    with _last_lock:
        _last_parts.clear()


def _miss_reason(ident: tuple[Any, ...], parts: tuple[Any, ...]) -> str:
    """``first`` for a pull request not seen before, else the first key part that moved, else
    ``evicted`` (the key is unchanged, so the entry was pushed out or never kept)."""
    with _last_lock:
        previous = _last_parts.get(ident)
        if len(_last_parts) >= _LAST_MAX:
            _last_parts.clear()
        _last_parts[ident] = parts
    if previous is None:
        return "first"
    for name, before, now in zip(_PARTS, previous, parts):
        if before != now:
            return name
    return "evicted"

_FULL_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _checkout_head(repo: str) -> str | None:
    try:
        return pbr._git(repo, "rev-parse", "HEAD", limit=256, real=True).strip() or None
    except pbr.PullRequestError:
        return None


#: How long a pull request's head SHA read from ``origin`` is reused (seconds). The probe
#: is one ``git ls-remote`` (1.0 to 1.6 s live on a warm call): a burst of calls about one
#: pull request pays it once. A push inside the window is seen at most this much later.
REMOTE_SHA_TTL = 20.0
_REMOTE_SHA_MAX = 256
_remote_sha_lock = threading.Lock()
_remote_sha_memo: dict[tuple[str, str], tuple[float, str]] = {}


def _remote_ref_sha(repo: str, ref: str) -> str | None:
    """:func:`pbr.remote_ref_sha`, remembered per origin URL and ref for a short time.

    Only an answer is kept: a failure (``None``) is asked again on the next call. The key
    is the origin URL, not the checkout path, so two checkouts of one repository share it
    and a changed remote never reads another's answer.
    """
    try:
        origin = pbr._validated_origin_url(repo, "ref")
    except pbr.PullRequestError:
        return pbr.remote_ref_sha(repo, ref)
    key = (origin, ref)
    now = time.monotonic()
    with _remote_sha_lock:
        known = _remote_sha_memo.get(key)
        if known is not None and now - known[0] < REMOTE_SHA_TTL:
            return known[1]
    sha = pbr.remote_ref_sha(repo, ref)
    with _remote_sha_lock:
        if sha is None:
            _remote_sha_memo.pop(key, None)
        else:
            if len(_remote_sha_memo) >= _REMOTE_SHA_MAX:
                _remote_sha_memo.clear()
            _remote_sha_memo[key] = (time.monotonic(), sha)
    return sha


def clear_remote_sha_memo() -> None:
    """Forget every remembered remote SHA (tests)."""
    with _remote_sha_lock:
        _remote_sha_memo.clear()


def _probe(
    repo: str, pr: int | None, head: str | None, base: str | None,
) -> tuple[str, str] | None:
    """``(head_sha, base_sha)`` as far as Git can say without a fetch, or None to fetch.

    A head the checkout names by branch (not a pull request, not a full SHA) is not probed:
    a local ref can move without a trace in any key.
    """
    if pr is not None:
        if not isinstance(pr, int) or pr <= 0:
            return None
        head_sha = _remote_ref_sha(repo, f"refs/pull/{pr}/head")
    elif head and _FULL_SHA.fullmatch(head):
        head_sha = head
    else:
        return None
    if head_sha is None:
        return None
    base_sha: str | None
    if base is None:
        try:
            base_sha = pbr.resolve_commit(repo, pbr.default_branch(repo), "base")
        except pbr.PullRequestError:
            return None
    elif _FULL_SHA.fullmatch(base):
        base_sha = base
    elif pbr._SAFE_GIT_REF.fullmatch(base) and not base.startswith("-") and not re.fullmatch(
        r"[0-9a-fA-F]{7,39}", base,
    ):
        base_sha = pbr.remote_ref_sha(repo, f"refs/heads/{base}")
    else:
        return None
    if base_sha is None:
        return None
    return head_sha, base_sha


def cached_pull_request(
    store: Any, repo: str, pr: int | None, head: str | None, base: str | None, depth: int,
    added_only: bool, added_limit: int | None, load: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """The result of *load* (the uncached pull-request load), from the cache when it can be.

    A hit returns a copy with ``timings`` of ``fetch`` 0, ``diff`` 0 and ``parse`` 0 plus
    ``ls_remote`` (what finding the head SHA cost) and ``cached`` 1; a miss returns *load*'s
    own result and stores it (``ls_remote`` is reported on a miss too). The key holds the graph's
    content stamp (:func:`repo_cache.graph_stamp_for_db`), not the file's modification time, so a
    reader opening the database or a checkpoint with no change to the graph still hits. The result
    carries ``scope_cache``: ``hit``, ``miss:<first|head|base|graph_state|checkout|evicted>``,
    ``probe_failed`` or ``unkeyable``. The ``analysis_results`` cache counters see a hit or a
    miss, so ``_cost.cache`` reads ``warm`` or ``cold``; a call that could not be keyed reports
    whatever else it asked.
    """
    state = graph_stamp_for_db(Path(store.db_path))
    checkout = _checkout_head(repo)
    if state is None or checkout is None:
        loaded = load()
        loaded["scope_cache"] = "unkeyable"
        return loaded
    mode = ("added_only" if added_only else "full", added_limit, depth)
    ident = (repo, pr or 0, head or "", base or "", mode)

    def key_for(head_sha: str, base_sha: str) -> tuple[Any, ...]:
        # ``None`` anywhere in a key means "do not cache", so spell the absent ones.
        return (
            "pr_scope", repo, pr or 0, head or "", base or "", head_sha, base_sha,
            ("mode", *(m if m is not None else -1 for m in mode)), state, checkout,
        )

    started = time.perf_counter()
    probed = _probe(repo, pr, head, base)
    probe_ms = int((time.perf_counter() - started) * 1000)
    if probed is None:
        loaded = load()
        SCOPE_RESULTS.put(key_for(loaded["head_sha"], loaded["base_ref"]), loaded)
        loaded["scope_cache"] = "probe_failed"
        loaded.setdefault("timings", {})["ls_remote"] = probe_ms
        return loaded

    def same_as_probe(value: dict[str, Any]) -> bool:
        return (value["head_sha"], value["base_ref"]) == probed

    parts = (probed[0], probed[1], state, checkout)
    loaded, was_cached = SCOPE_RESULTS.get_or_compute(
        key_for(*probed), load, store_if=same_as_probe,
    )
    # Remember this lookup's key parts for the next one; on a hit the answer is not needed.
    reason = _miss_reason(ident, parts)
    if was_cached:
        loaded["timings"] = {
            "fetch": 0, "diff": 0, "parse": 0, "parse_cpu": 0, "ls_remote": probe_ms, "cached": 1,
        }
        loaded["scope_cache"] = "hit"
        return loaded
    loaded["scope_cache"] = f"miss:{reason}"
    loaded.setdefault("timings", {})["ls_remote"] = probe_ms
    if not same_as_probe(loaded):
        # The pull request or the base moved between the probe and the fetch.
        logger.info("pull request moved during the load; cached under the fetched commits")
        SCOPE_RESULTS.put(key_for(loaded["head_sha"], loaded["base_ref"]), loaded)
    logger.info(
        "pr scope cache %s repo=%s pr=%s head=%s base=%s probe_ms=%d",
        loaded["scope_cache"], Path(repo).name, pr, probed[0][:12], probed[1][:12], probe_ms,
    )
    return loaded
