# ruff: noqa: F811
"""Round 14: the pull-request scope is cached by head SHA, base SHA and graph state.

``get_impact_radius_tool`` with ``pr=`` spent about 7 s in its scope stage on every call. A
repeat now reads the head SHA with ``git ls-remote`` and skips the fetch, the diff and the
parse. The origin is a local bare repository: nothing here touches the network.
"""

from __future__ import annotations

import os

import pytest

from code_review_graph import pr_blast_radius as pbr
from code_review_graph import pr_scope_cache, query_cache
from code_review_graph.analysis_snapshot import RESULTS
from code_review_graph.tools.arg_aliases import cost_of
from code_review_graph.tools.pr_tools import pr_blast_radius_func
from code_review_graph.tools.query import get_impact_radius

from .test_pr_head_fetch import Shape, git, registry, shape  # noqa: F401


@pytest.fixture(autouse=True)
def _fresh_cache():
    RESULTS.clear()
    yield
    RESULTS.clear()


@pytest.fixture(autouse=True)
def _no_head_memo(monkeypatch):
    """These tests move a ref and ask again at once: the head probe's short memo is off."""
    monkeypatch.setattr(pr_scope_cache, "REMOTE_SHA_TTL", 0.0)
    pr_scope_cache.clear_remote_sha_memo()
    yield
    pr_scope_cache.clear_remote_sha_memo()


@pytest.fixture
def fetches(monkeypatch):
    """Count the real pull-request fetches."""
    calls: list[int] = []
    real = pbr.fetch_pull_request

    def counting(repo_root, pr, base):
        calls.append(pr)
        return real(repo_root, pr, base)

    monkeypatch.setattr(pbr, "fetch_pull_request", counting)
    return calls


def impact(shape: Shape, **args):
    args.setdefault("pr", 1)
    return get_impact_radius(repo_root=str(shape.server), **args)


def cache_word(call) -> str:
    before = query_cache.snapshot()
    token = query_cache.start_ledger()
    try:
        call()
        used = query_cache.delta(before, query_cache.snapshot())
        return cost_of(0.01, used, query_cache.ledger_use())["cache"]
    finally:
        query_cache.end_ledger(token)


def test_the_same_head_hits_and_skips_the_fetch(shape, fetches):
    first = impact(shape)
    second = impact(shape)
    assert first["status"] == second["status"] == "ok"
    assert fetches == [1]
    assert second["stage_ms"]["scope_fetch"] == 0
    assert second["changed_files"] == first["changed_files"]


def test_a_hit_reports_no_parse_cpu_and_a_miss_reports_some(shape, fetches):
    """``scope_parse_cpu`` sits beside ``scope_parse``: 0 on a hit, which did no parse."""
    first = impact(shape)["stage_ms"]
    second = impact(shape)["stage_ms"]
    assert "scope_parse_cpu" in first
    assert second["scope_cached"] == 1
    assert second["scope_parse"] == 0 and second["scope_parse_cpu"] == 0


def test_a_hit_reports_warm_in_the_cost_and_a_miss_cold(shape, fetches):
    assert cache_word(lambda: impact(shape)) == "cold"
    assert cache_word(lambda: impact(shape)) == "warm"
    assert fetches == [1]


def test_a_new_head_sha_misses(shape, fetches):
    impact(shape)
    git(shape.server.parent / "origin.git", "update-ref", "refs/pull/1/head", shape.shas["c2"])
    moved = impact(shape)
    assert moved["status"] == "ok"
    assert fetches == [1, 1]


def test_a_new_base_sha_misses(shape, fetches):
    origin = shape.server.parent / "origin.git"
    first = impact(shape, base="parent")
    assert impact(shape, base="parent")["stage_ms"]["scope_fetch"] == 0
    git(origin, "update-ref", "refs/heads/parent", shape.shas["c1"])
    third = impact(shape, base="parent")
    assert first["status"] == third["status"] == "ok"
    assert fetches == [1, 1]


def test_a_changed_graph_state_misses(shape, fetches):
    from code_review_graph.incremental import get_db_path

    impact(shape)
    db = get_db_path(shape.server)
    stat = os.stat(db)
    os.utime(db, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
    impact(shape)
    assert fetches == [1, 1]


def test_a_new_checkout_commit_misses(shape, fetches):
    impact(shape)
    git(shape.server, "commit", "-q", "--allow-empty", "-m", "local")
    impact(shape)
    assert fetches == [1, 1]


def test_an_ls_remote_failure_falls_back_to_the_fetch(shape, fetches, monkeypatch):
    monkeypatch.setattr(pbr, "remote_ref_sha", lambda repo, ref: None)
    first = impact(shape)
    second = impact(shape)
    assert first["status"] == second["status"] == "ok"
    assert fetches == [1, 1]
    assert second["stage_ms"]["scope_fetch"] >= 0
    assert first["changed_files"] == second["changed_files"]


def test_a_head_that_moved_after_the_probe_is_cached_under_the_fetched_sha(
    shape, fetches, monkeypatch,
):
    real = pbr.remote_ref_sha
    stale = shape.shas["c1"]  # what the probe claims; the fetch returns c3
    monkeypatch.setattr(pbr, "remote_ref_sha", lambda repo, ref: stale)
    impact(shape)
    monkeypatch.setattr(pbr, "remote_ref_sha", real)
    impact(shape)  # the real head is c3: a hit, filed under the head the fetch returned
    assert fetches == [1]
    monkeypatch.setattr(pbr, "remote_ref_sha", lambda repo, ref: stale)
    impact(shape)  # the stale probe key was never stored, so this fetches again
    assert fetches == [1, 1]


def test_remote_ref_sha_refuses_an_unusable_origin_without_running_ls_remote(
    shape, monkeypatch,
):
    seen: list[tuple[str, ...]] = []
    real = pbr._git

    def spy(repo_root, *args, **kwargs):
        seen.append(args)
        return real(repo_root, *args, **kwargs)

    monkeypatch.setattr(pbr, "_git", spy)
    for url in ("-oProxyCommand=true", "ext::sh -c true"):
        git(shape.server, "config", "remote.origin.url", url)
        seen.clear()
        assert pbr.remote_ref_sha(str(shape.server), "refs/pull/1/head") is None
        assert not any(a and a[0] == "ls-remote" for a in seen)


def test_remote_ref_sha_reads_the_pull_request_head_and_rejects_odd_refs(shape):
    assert pbr.remote_ref_sha(str(shape.server), "refs/pull/1/head") == shape.shas["c3"]
    assert pbr.remote_ref_sha(str(shape.server), "refs/pull/99/head") is None
    assert pbr.remote_ref_sha(str(shape.server), "--upload-pack=x") is None


def test_pr_blast_radius_shares_the_load_with_its_own_mode_key(shape, fetches):
    first = pr_blast_radius_func(repo_root=str(shape.server), pr=1, include_external=False)
    again = pr_blast_radius_func(repo_root=str(shape.server), pr=1, include_external=False)
    assert first["status"] == again["status"] == "ok"
    assert fetches == [1]
    assert again["files"] == first["files"]
    # The radius read (added files only) is another mode: it does not reuse the full analysis.
    impact(shape)
    assert fetches == [1, 1]


def test_pr_blast_radius_cost_is_honest(shape, fetches):
    def call():
        return pr_blast_radius_func(repo_root=str(shape.server), pr=1, include_external=False)

    assert cache_word(call) == "cold"
    assert cache_word(call) == "warm"
