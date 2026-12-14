# ruff: noqa: F811
"""Round 11: get_impact_radius pr=/head= accounts for the files a pull request adds.

A file the pull request adds is not in the base graph, so before this round it was only
reported as ``files_not_indexed``. Its new code has no callers in the base graph; what the
radius can honestly say is which existing functions that code calls. Rows from added files
carry ``source: "added_file"``.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from code_review_graph import pr_blast_radius as pbr
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, get_db_path
from code_review_graph.parser import CodeParser
from code_review_graph.tools import query
from code_review_graph.tools.query import get_impact_radius

from .test_pr_blast_radius import git, registry, write  # noqa: F401

LIB = """def compute_total(items):
    return sum(items)


def shared_name():
    return 1
"""
OTHER = """def shared_name():
    return 2
"""
LIB_PR = LIB.replace("return sum(items)", "return sum(items) + 1")
ADDED = """from lib import compute_total


def new_feature(values):
    compute_total(values)
    compute_total([1])
    shared_name()
    unknown_helper_xyz()
    local_only()


def local_only():
    return 0
"""


def _base_repo(tmp_path: Path) -> Path:
    api = (tmp_path / "api").resolve()
    api.mkdir()
    git(api, "init", "-q", "-b", "main")
    write(api, "lib.py", LIB)
    write(api, "other.py", OTHER)
    git(api, "add", "-A")
    git(api, "commit", "-q", "-m", "base")
    with GraphStore(get_db_path(api)) as store:
        full_build(api, store)
    git(api, "checkout", "-q", "-b", "pr")
    return api


def _finish(api: Path) -> Path:
    git(api, "add", "-A")
    git(api, "commit", "-q", "-m", "pr")
    git(api, "checkout", "-q", "main")
    return api


def _fail_parsing(monkeypatch, name: str) -> None:
    """The in-memory parse of the file called *name* raises (tree-sitter alone recovers)."""
    real = CodeParser.parse_bytes

    def parse(self, path, data):
        if path.name == name:
            raise RuntimeError("boom")
        return real(self, path, data)

    monkeypatch.setattr(CodeParser, "parse_bytes", parse)


def _row(reply: dict, path: str) -> dict:
    return next(r for r in reply["added_files"] if r["path"] == path)


@pytest.fixture
def added_pr(tmp_path, registry, monkeypatch):
    _fail_parsing(monkeypatch, "broken.py")
    api = _base_repo(tmp_path)
    write(api, "lib.py", LIB_PR)
    write(api, "feature.py", ADDED)
    write(api, "broken.py", "def broken(:\n")
    return _finish(api)


@pytest.fixture
def modified_only_pr(tmp_path, registry):
    api = _base_repo(tmp_path)
    write(api, "lib.py", LIB_PR)
    return _finish(api)


def impact(api, **args):
    args.setdefault("head", "pr")
    args.setdefault("base", "main")
    return get_impact_radius(repo_root=str(api), **args)


def stable(reply: dict) -> str:
    reply = {k: v for k, v in reply.items() if k != "stage_ms"}
    return hashlib.sha256(json.dumps(reply, sort_keys=True, default=str).encode()).hexdigest()


def test_an_added_file_reports_the_existing_functions_it_calls(added_pr):
    reply = impact(added_pr, detail_level="standard")
    row = _row(reply, "feature.py")
    assert row["source"] == "added_file"
    callees = {c["name"]: c for c in row["callees"]}
    assert set(callees) == {"compute_total"}
    callee = callees["compute_total"]
    assert callee["source"] == "added_file"
    # The parser bound the import to lib.py, so the target arrives qualified.
    assert callee["match"] == "qualified_name"
    assert callee["file_path"].endswith("lib.py")
    assert callee["call_count"] == 2
    assert [site["line"] for site in callee["called_from"]] == [5, 6]
    assert {site["caller"] for site in callee["called_from"]} == {"new_feature"}
    assert reply["added_files_total"] == 1


def test_ambiguous_and_unknown_calls_are_counted_not_guessed(added_pr):
    row = _row(impact(added_pr), "feature.py")
    # shared_name exists twice in the base graph; unknown_helper_xyz nowhere; local_only is
    # bound inside the added file itself and so is not a call into the base graph.
    assert row["ambiguous_calls"] == 1
    assert row["unresolved_calls"] == 1
    assert row["callees_total"] == 1


def test_no_callers_are_invented_for_the_added_symbols(added_pr):
    reply = impact(added_pr)
    names = {n["name"] for n in reply["impacted_nodes"]}
    assert "new_feature" not in names
    assert all(n["name"] != "new_feature" for n in reply["changed_nodes"])


def test_the_modified_file_is_still_a_changed_file(added_pr):
    reply = impact(added_pr)
    assert any(n["name"] == "compute_total" for n in reply["changed_nodes"])
    assert all(n.get("source") != "added_file" for n in reply["changed_nodes"])


def test_files_not_indexed_keeps_only_files_neither_indexed_nor_read(added_pr):
    reply = impact(added_pr)
    # feature.py is read; broken.py is not parseable. Only the latter stays flagged.
    assert reply["files_not_indexed"] == 1
    assert "broken.py" in reply["warnings"][0]
    assert "feature.py" not in reply["warnings"][0]
    assert [r["path"] for r in reply["added_files"]] == ["feature.py"]


def test_added_files_are_reported_in_every_detail_level(added_pr):
    for level in ("minimal", "compact"):
        reply = impact(added_pr, detail_level=level)
        assert [r["path"] for r in reply["added_files"]] == ["feature.py"], level
        assert reply["files_not_indexed"] == 1, level


def test_a_parse_failure_is_not_resolved(added_pr, monkeypatch):
    _fail_parsing(monkeypatch, "feature.py")
    reply = impact(added_pr)
    assert "added_files" not in reply
    assert reply["files_not_indexed"] == 2


def test_a_unique_bare_name_is_matched_by_name(tmp_path, registry):
    api = _base_repo(tmp_path)
    write(api, "bare.py", "def uses_bare():\n    compute_total([1])\n")
    _finish(api)
    callee = _row(impact(api), "bare.py")["callees"][0]
    assert callee["name"] == "compute_total"
    # Round 11: a bare call is matched because the callee sits beside the added file (same
    # directory), no longer because its name happens to be unique in the whole graph.
    assert callee["match"] == "same_package"
    assert callee["source"] == "added_file"


def test_a_pull_request_without_added_files_is_unchanged(modified_only_pr):
    reply = impact(modified_only_pr)
    for key in ("added_files", "added_files_total", "added_files_skipped", "files_not_indexed"):
        assert key not in reply
    # The same reply a second time, and the same keys as an explicit changed_files call
    # (reply-hash proof against the previous head is in the round report).
    assert stable(reply) == stable(impact(modified_only_pr))
    explicit = get_impact_radius(repo_root=str(modified_only_pr), changed_files=["lib.py"])
    assert set(explicit) <= set(reply) | {"changed_files"}


def test_the_number_of_added_files_resolved_is_capped(tmp_path, registry, monkeypatch):
    api = _base_repo(tmp_path)
    for i in range(4):
        write(api, f"extra{i}.py", f"def extra{i}_fn():\n    compute_total([{i}])\n")
    _finish(api)
    monkeypatch.setattr(query, "MAX_ADDED_FILES_RESOLVED", 3)
    reply = impact(api)
    assert len(reply["added_files"]) == 3
    assert reply["added_files_total"] == 4
    assert reply["added_files_skipped"] == 1
    # The one left out is still flagged, so the cap never hides a file.
    assert reply["files_not_indexed"] == 1


def test_the_cap_on_calls_kept_per_added_file(tmp_path, registry, monkeypatch):
    api = _base_repo(tmp_path)
    write(api, "many.py", "def many():\n" + "    compute_total([1])\n" * 6)
    _finish(api)
    monkeypatch.setattr(pbr, "MAX_ADDED_CALLS_PER_FILE", 4)
    row = _row(impact(api), "many.py")
    assert row["callees"][0]["call_count"] == 4


def test_the_default_caps_are_stated():
    assert query.MAX_ADDED_FILES_RESOLVED == 50
    assert query.MAX_ADDED_CALLEES_SHOWN == 25
    assert pbr.MAX_ADDED_CALLS_PER_FILE == 500
