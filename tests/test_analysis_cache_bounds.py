"""Round 14: the analysis result cache is bounded by entry count and by estimated size.

The shared 8-entry LRU lost an entry to 206 other calls on the live server. The default is now
64 entries and 256 MB (``CRG_ANALYSIS_CACHE_ENTRIES``, ``CRG_ANALYSIS_CACHE_MAX_MB``);
least recently used entries go first until both bounds hold.
"""

from __future__ import annotations

from code_review_graph.analysis_snapshot import RESULTS, ResultCache, deep_size


def _blob(n: int) -> list[str]:
    return ["x" * 100 + str(i) for i in range(n)]


def test_default_bounds_cover_far_more_than_eight_entries():
    assert RESULTS._max == 64
    assert RESULTS._max_bytes == 256 * 1048576


def test_entry_count_evicts_the_least_recently_used():
    cache = ResultCache(max_entries=2)
    for name in ("a", "b"):
        cache.get_or_compute((name,), lambda n=name: n)
    cache.get_or_compute(("a",), lambda: "again")  # a is now the most recent
    cache.get_or_compute(("c",), lambda: "c")  # evicts b
    assert cache.get_or_compute(("a",), lambda: "x")[1] is True
    assert cache.get_or_compute(("b",), lambda: "b2") == ("b2", False)
    assert cache.cache_info().currsize == 2


def test_size_bound_evicts_until_it_holds():
    one = deep_size(_blob(50))
    cache = ResultCache(max_entries=100, max_bytes=int(one * 2.5))
    for name in ("a", "b", "c"):
        cache.get_or_compute((name,), lambda: _blob(50))
    assert cache.cache_info().currsize == 2
    assert cache.size_bytes() <= int(one * 2.5)
    assert cache.get_or_compute(("a",), lambda: ["fresh"])[1] is False  # a was the oldest
    assert cache.get_or_compute(("c",), lambda: ["fresh"])[1] is True


def test_an_oversized_value_is_returned_but_not_stored():
    cache = ResultCache(max_entries=10, max_bytes=deep_size(_blob(5)) * 2)
    cache.get_or_compute(("small",), lambda: _blob(5))
    big, cached = cache.get_or_compute(("big",), lambda: _blob(500))
    assert cached is False and len(big) == 500
    info = cache.cache_info()
    assert info.currsize == 1  # the small entry was not pushed out by the oversized one
    assert cache.get_or_compute(("small",), lambda: [])[1] is True
    assert cache.get_or_compute(("big",), lambda: _blob(1))[1] is False


def test_counters_and_deep_copy_still_work_with_a_size_bound():
    cache = ResultCache(max_entries=4, max_bytes=10 * 1048576)
    first, was_cached = cache.get_or_compute(("k",), lambda: {"rows": [1, 2]})
    assert was_cached is False
    first["rows"].append(3)  # editing the caller's copy must not reach the cache
    second, was_cached = cache.get_or_compute(("k",), lambda: {"rows": []})
    assert was_cached is True and second == {"rows": [1, 2]}
    info = cache.cache_info()
    assert (info.hits, info.misses, info.currsize) == (1, 1, 1)
    cache.clear()
    assert cache.size_bytes() == 0 and cache.cache_info().currsize == 0


def test_deep_size_counts_nested_and_shared_objects_once():
    shared = "y" * 1000
    assert deep_size([shared, shared]) < deep_size([shared, "z" * 1000])
    assert deep_size({"a": [1, 2, {"b": shared}]}) > deep_size(shared)
