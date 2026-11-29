"""``_cost.cache`` reports the analysis-result cache (round 11).

``cost_of`` reads the registered caches. The cache behind ``cached_on_snapshot`` (dead code,
suggested questions, impact radius, graph stats) was not registered, so a call answered from it
reported ``cache: "none"`` and its speed had to be read from ``work_ms``.
"""

from __future__ import annotations

from code_review_graph import query_cache
from code_review_graph.analysis_snapshot import RESULTS, ResultCache
from code_review_graph.tools.arg_aliases import cost_of


def _asked(before):
    return query_cache.delta(before, query_cache.snapshot())


def test_the_analysis_cache_is_registered():
    assert "analysis_results" in query_cache.snapshot()


def test_a_miss_then_a_hit_are_counted_and_reported():
    RESULTS.clear()
    key = ("cost-test", "db", ("state",), ("value", 1))
    before = query_cache.snapshot()
    RESULTS.get_or_compute(key, lambda: {"x": 1})
    assert _asked(before)["analysis_results"][:2] == (0, 1)
    assert cost_of(0.01, _asked(before))["cache"] == "cold"

    before = query_cache.snapshot()
    value, cached = RESULTS.get_or_compute(key, lambda: {"x": 2})
    assert cached and value == {"x": 1}
    assert _asked(before)["analysis_results"][:2] == (1, 0)
    assert cost_of(0.01, _asked(before))["cache"] == "warm"
    RESULTS.clear()


def test_an_uncacheable_key_counts_as_neither():
    cache = ResultCache(max_entries=2)
    cache.get_or_compute(None, lambda: 1)
    cache.get_or_compute(("a", None), lambda: 2)
    info = cache.cache_info()
    assert (info.hits, info.misses, info.currsize) == (0, 0, 0)


def test_a_waiter_that_reads_the_first_result_counts_as_a_hit():
    cache = ResultCache(max_entries=2)
    cache.get_or_compute(("k",), lambda: 1)
    cache.get_or_compute(("k",), lambda: 2)
    info = cache.cache_info()
    assert (info.hits, info.misses, info.currsize) == (1, 1, 1)
