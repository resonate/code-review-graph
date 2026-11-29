# ruff: noqa: F811
"""Round 11: the ``added_files`` list is bounded by detail level, and the scope reads less.

A 196-file pull request used to return 50 rows with every callee (about 60 KB) under
``detail_level=minimal``. The rows are now capped per level, a file with nothing to say is
only counted, and the scope parses added files only (no modified file), at most
``MAX_ADDED_FILES_RESOLVED`` of them.
"""

from __future__ import annotations

import json

from code_review_graph.parser import CodeParser
from code_review_graph.tools import query

from .test_impact_radius_pr_added_files import _base_repo, _finish, impact
from .test_pr_blast_radius import registry, write  # noqa: F401


def _big_pr(tmp_path, added=60, config=3):
    api = _base_repo(tmp_path)
    for i in range(added):
        write(api, f"mod{i}.py", f"def fn{i}_x():\n    compute_total([{i}])\n")
    # One file that calls many distinct existing functions.
    write(api, "wide.py", "def wide():\n" + "".join(
        f"    compute_total([{i}])\n" for i in range(1)) + "    shared_name()\n")
    for i in range(config):
        write(api, f"conf{i}.yml", f"key{i}: value\n")
    write(api, "lib.py", "def compute_total(items):\n    return sum(items) + 2\n"
          "\n\ndef shared_name():\n    return 1\n")
    return _finish(api)


def test_minimal_returns_counts_and_a_handful_of_rows(tmp_path, registry):
    reply = impact(_big_pr(tmp_path), detail_level="minimal")
    assert len(reply["added_files"]) <= 5
    assert all(len(r["callees"]) <= 3 for r in reply["added_files"])
    assert reply["added_files_total"] == 64
    # Counted among the 50 files resolved (47 with callees, the 3 config files without).
    assert reply["added_files_with_callees"] == 47
    assert reply["added_files_without_symbols"] == 3
    assert reply["added_files_skipped"] == 14
    assert len(json.dumps(reply["added_files"])) < 6_000


def test_compact_is_capped_at_ten_rows_and_three_callees(tmp_path, registry):
    reply = impact(_big_pr(tmp_path), detail_level="compact")
    assert len(reply["added_files"]) == 10
    assert all(len(r["callees"]) <= 3 for r in reply["added_files"])
    assert reply["added_files_total"] == 64


def test_standard_keeps_fifty_rows_and_ten_callees(tmp_path, registry):
    reply = impact(_big_pr(tmp_path), detail_level="standard")
    # 50 files are resolved; the three config files are not rows.
    assert len(reply["added_files"]) + reply["added_files_without_symbols"] == 50
    assert all(len(r["callees"]) <= 10 for r in reply["added_files"])
    assert reply["added_files_total"] == 64


def test_callees_total_still_gives_the_full_count(tmp_path, registry):
    api = _base_repo(tmp_path)
    # Rebuild the base with 12 helpers, then add one file that calls all of them.
    from code_review_graph.graph import GraphStore
    from code_review_graph.incremental import full_build, get_db_path

    from .test_pr_blast_radius import git

    git(api, "checkout", "-q", "main")
    helpers = "".join(f"def helper_fn_{i}():\n    return {i}\n\n\n" for i in range(12))
    write(api, "helpers.py", helpers)
    git(api, "add", "-A")
    git(api, "commit", "-q", "-m", "base2")
    with GraphStore(get_db_path(api)) as store:
        full_build(api, store)
    git(api, "checkout", "-q", "-b", "pr3")
    write(api, "caller.py", "def go_now():\n" + "".join(
        f"    helper_fn_{i}()\n" for i in range(12)))
    _finish(api)
    standard = impact(api, head="pr3")["added_files"][0]
    assert standard["callees_total"] == 12 and len(standard["callees"]) == 10
    minimal = impact(api, head="pr3", detail_level="minimal")["added_files"][0]
    assert minimal["callees_total"] == 12 and len(minimal["callees"]) == 3


def test_a_row_with_nothing_to_report_is_counted_not_listed(tmp_path, registry):
    reply = impact(_big_pr(tmp_path, added=2, config=3), detail_level="standard")
    paths = {r["path"] for r in reply["added_files"]}
    assert not any(p.endswith(".yml") for p in paths)
    assert reply["added_files_without_symbols"] == 3
    # They were read, so they are not reported as unindexed either.
    assert "files_not_indexed" not in reply


def test_the_scope_parses_only_added_files_up_to_the_limit(tmp_path, registry, monkeypatch):
    api = _big_pr(tmp_path, added=8, config=0)
    monkeypatch.setattr(query, "MAX_ADDED_FILES_RESOLVED", 3)
    parsed: list[str] = []
    real = CodeParser.parse_bytes

    def spy(self, path, data):
        parsed.append(path.name)
        return real(self, path, data)

    monkeypatch.setattr(CodeParser, "parse_bytes", spy)
    reply = impact(api)
    assert "lib.py" not in parsed  # the modified file is not parsed
    assert len(parsed) == 3
    assert reply["added_files_total"] == 9
    assert reply["added_files_skipped"] == 6
    # The changed (modified) file still seeds the radius.
    assert any(n["name"] == "compute_total" for n in reply["changed_nodes"])


def test_stage_ms_names_the_scope_parts(tmp_path, registry):
    reply = impact(_big_pr(tmp_path, added=2, config=0))
    assert {"scope_fetch", "scope_diff", "scope_parse"} <= set(reply["stage_ms"])
