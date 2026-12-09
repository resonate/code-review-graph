# ruff: noqa: F811
"""``pr_blast_radius_tool`` reports CPU time beside wall time, and the reply's sub-stages.

On a Fargate task whose data sits on a network file system a stage's wall time says nothing
about why it was slow. ``*_cpu`` is the calling thread's CPU time for the same stage, so wall
minus CPU is time spent waiting; ``build_*`` split the reply build, and ``external_info`` says
how many client calls the cross-repo join looked at and how many repos it read from disk.
"""

from __future__ import annotations

from .test_pr_blast_radius import pull_request, registry  # noqa: F401
from .test_pr_blast_radius import run as run_pr

CPU_PAIRS = {
    "store_open": "store_open_cpu",
    "scope": "scope_cpu",
    "scope_parse": "scope_parse_cpu",
    "build_reply": "build_reply_cpu",
}


def test_every_cpu_time_is_present_and_not_above_its_wall_time(pull_request):
    stages = run_pr(pull_request)["stage_ms"]
    for wall, cpu in CPU_PAIRS.items():
        assert wall in stages and cpu in stages, (wall, cpu)
        assert isinstance(stages[cpu], int) and stages[cpu] >= 0
        # Whole milliseconds are truncated separately, so allow one for rounding.
        assert stages[cpu] <= stages[wall] + 1, (cpu, stages)


def test_the_reply_build_is_split_into_its_parts(pull_request):
    stages = run_pr(pull_request)["stage_ms"]
    parts = ("build_history", "build_not_indexed", "build_units")
    assert set(parts) <= stages.keys()
    assert all(isinstance(stages[part], int) and stages[part] >= 0 for part in parts)
    # The parts run inside the reply build, so together they cannot exceed it (1 ms slack each).
    assert sum(stages[part] for part in parts) <= stages["build_reply"] + len(parts)


def test_the_cross_repo_join_reports_what_it_scanned_and_reread(pull_request):
    reply = run_pr(pull_request)
    info = reply["external_info"]
    assert {"repos_read", "unreadable"} <= info.keys()
    assert reply["totals"]["endpoints"] >= 1  # the join only runs for an affected endpoint
    assert isinstance(info["calls_scanned"], int) and info["calls_scanned"] >= 0
    assert isinstance(info["repos_reread"], int) and info["repos_reread"] >= 0
    assert "build_external" in reply["stage_ms"] and "build_external_cpu" in reply["stage_ms"]


def test_existing_stage_keys_are_unchanged(pull_request):
    stages = run_pr(pull_request)["stage_ms"]
    assert {"store_open", "scope", "scope_fetch", "scope_diff", "scope_parse",
            "build_reply", "total"} <= stages.keys()
