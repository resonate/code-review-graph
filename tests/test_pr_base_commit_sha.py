"""``pr_blast_radius_tool`` accepts a commit id as ``base`` next to a pull request.

The base used to be fetched as ``refs/heads/<base>`` whatever it was, so a SHA failed with
``couldn't find remote ref refs/heads/<sha>``. A full SHA is now fetched by value; an
abbreviated one cannot be, and the error says to pass a branch.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from code_review_graph import pr_blast_radius as pbr


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd, capture_output=True, text=True, check=True,
    ).stdout.strip()


def commit(root: Path, name: str) -> str:
    (root / name).write_text(name, encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", name)
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def world(tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    git(tmp_path, "init", "-q", "-b", "main", str(work))
    git(work, "remote", "add", "origin", str(origin))
    commit(work, "c1")
    git(work, "push", "-q", "origin", "main")
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", str(origin), str(checkout))
    base = commit(work, "c2")
    git(work, "push", "-q", "origin", "main")
    git(work, "checkout", "-q", "-b", "other", "main~1")
    side = commit(work, "side")
    git(work, "push", "-q", "origin", "other")
    git(work, "checkout", "-q", "-b", "pr", "main")
    head = commit(work, "c3")
    git(work, "push", "-q", "origin", "pr:refs/pull/1/head")
    return {"checkout": str(checkout), "base": base, "side": side, "head": head}


def fetch(world, base):
    with pbr.scratch_session(world["checkout"]):
        return pbr.fetch_pull_request(world["checkout"], 1, base)


def test_a_branch_base_still_works(world):
    assert fetch(world, "main") == (world["base"], world["head"])


def test_a_full_sha_base_is_fetched_by_value(world):
    # ``side`` is on another branch: neither the checkout nor the pull head has it.
    assert fetch(world, world["side"]) == (world["side"], world["head"])


def test_a_full_sha_in_the_pull_requests_history_works(world):
    assert fetch(world, world["base"]) == (world["base"], world["head"])


def test_an_abbreviated_sha_error_says_to_pass_a_branch(world):
    with pytest.raises(pbr.PullRequestError) as raised:
        fetch(world, world["side"][:12])
    assert "branch name" in str(raised.value)
    assert "abbreviated" in str(raised.value)


def test_an_unknown_branch_error_says_to_pass_a_branch(world):
    with pytest.raises(pbr.PullRequestError, match="branch name"):
        fetch(world, "no-such-branch")
