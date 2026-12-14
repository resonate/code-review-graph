"""The ``search`` warm-up entry primes the registry-wide ``cross_repo_search_tool``.

The first search after a start reads each graph's stamp and, for a name the full-text index
misses, scans the whole ``nodes`` table of every repo. ``warm_search`` runs the real per-repo
search for a query that matches nothing, so those reads are done before a client asks, and it
changes no answer.
"""

from __future__ import annotations

import logging

import code_review_graph.repo_cache as rc
from code_review_graph import cross_repo_warmup as cw
from code_review_graph import search as search_mod
from code_review_graph.tools import registry_tools as rt

from .test_cross_repo_cold_path import _clear
from .test_external_and_consumers import world as world  # noqa: F401
from .test_service_aliases_infra_join import registry as registry  # noqa: F401


def _reset():
    _clear()
    rc.SEARCH_RESULTS.clear()
    rc._STAMP_MEMO.clear()
    # Cursor state is module-level; an earlier test in the same process can leave an entry.
    rt._UNSEARCHED.clear()


class TestWarmSearch:
    def test_every_repo_is_warmed_and_no_answer_changes(self, world):  # noqa: F811
        for query in ("web-app", "crgnosuchnamefoo", "get"):
            _reset()
            cold = rt.cross_repo_search_func(query=query)
            _reset()
            assert rt.warm_search() == 6
            assert rt.cross_repo_search_func(query=query) == cold

    def test_it_leaves_the_result_cache_and_cursor_state_alone(self, world):  # noqa: F811
        _reset()
        rt.warm_search()
        assert len(rc.SEARCH_RESULTS._data) == 0
        assert rt._UNSEARCHED == {}

    def test_the_stamps_the_real_call_reads_are_already_cached(
        self, world, monkeypatch,  # noqa: F811
    ):
        """Cache key: ``_search_results_key`` stamps through ``graph_stamp``'s memo."""
        _reset()
        rt.warm_search()
        reads = []
        real = rc._graph_marker
        monkeypatch.setattr(rc, "_graph_marker", lambda p: reads.append(p) or real(p))
        rt.cross_repo_search_func(query="web-app")
        assert reads == []

    def test_it_runs_the_scan_the_real_search_ends_in_on_each_repo(
        self, world, monkeypatch,  # noqa: F811
    ):
        """The pages a real search of a name the index misses reads are the ones warmed."""
        seen = []
        real = search_mod._keyword_search

        def spy(conn, query, limit=50, kind=None):
            seen.append(query)
            return real(conn, query, limit, kind)

        monkeypatch.setattr(search_mod, "_keyword_search", spy)
        _reset()
        rt.warm_search()
        assert seen == [rt._WARMUP_QUERY] * 6
        seen.clear()
        rt.cross_repo_search_func(query="crgnosuchnamefoo")
        assert seen == ["crgnosuchnamefoo"] * 6

    def test_no_repos_means_nothing_to_warm(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CRG_HOME", str(tmp_path / "home"))
        assert rt.warm_search() == 0

    def test_a_spent_budget_starts_no_more_repos(self, world, monkeypatch):  # noqa: F811
        monkeypatch.setenv("CRG_CROSS_REPO_WORKERS", "1")
        monkeypatch.setattr(rt, "_now", lambda: 1e12)
        monkeypatch.setenv("CRG_CROSS_REPO_BUDGET_SECONDS", "1")
        # The clock never moves back, so the deadline is spent before the second repo.
        ticks = iter(range(0, 10**6, 10))
        monkeypatch.setattr(rt, "_now", lambda: float(next(ticks)))
        _reset()
        assert rt.warm_search() < 6


class TestWarmUpEntry:
    def test_search_is_a_known_opt_in_origin(self, monkeypatch):
        assert "search" in cw.KNOWN_ORIGINS and "search" not in cw.DEFAULT_ORIGINS
        monkeypatch.setenv(cw.ORIGINS_ENV, "awssdk,search")
        assert cw.warmup_origins() == ["awssdk", "search"]

    def test_the_default_call_for_search_warms_search_only(self, monkeypatch):
        calls = []
        monkeypatch.setattr(rt, "warm_search", lambda: calls.append("s") or 3)
        monkeypatch.setattr(
            rt, "cross_repo_requests_func", lambda **kw: calls.append("requests"),
        )
        assert cw._default_call("search") == {"status": "ok", "repos_warmed": 3}
        assert calls == ["s"]

    def test_a_pass_logs_the_search_entry(self, caplog):
        warmer = cw.Warmer(origins=["search"], call=lambda o: {"status": "ok"}, pause=0)
        with caplog.at_level(logging.INFO, logger=cw.logger.name):
            assert [r[0] for r in warmer.run_pass()] == ["search"]


class TestTruncationNote:
    def test_a_cut_page_is_not_called_uncached(self):
        assert "rows cached" in cw._truncation_note({"truncated": True})
        assert cw._truncation_note({"truncated": False}) == ""

    def test_skipped_repos_are_called_uncached(self):
        note = cw._truncation_note({"truncated": True, "skipped_repos": ["a", "b"]})
        assert "budget skipped 2" in note and "not fully cached" in note
