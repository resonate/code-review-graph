"""get_impact_radius_tool: replies carry per-stage timings (round 10).

A live call on a pull request took about 20 s while the same traversal took well under a second
locally, and nothing in the reply said which stage held the time. The reply now carries
``stage_ms``; the answer itself must not change.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pytest

from code_review_graph.analysis_snapshot import RESULTS
from code_review_graph.graph import GraphStore
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.tools.query import get_impact_radius

ALWAYS = ("store_open", "scope", "resolve_paths", "snapshot_and_traverse", "build_reply", "total")


@pytest.fixture
def repo():
    RESULTS.clear()
    tmp = tempfile.mkdtemp()
    root = Path(tmp).resolve()
    (root / ".git").mkdir()
    (root / ".code-review-graph").mkdir()
    (root / "src").mkdir()
    store = GraphStore(str(root / ".code-review-graph" / "graph.db"))
    a = (root / "src/a.py").as_posix()
    b = (root / "src/b.py").as_posix()
    (root / "src/a.py").write_text("x = 1\n", encoding="utf-8")
    (root / "src/b.py").write_text("y = 2\n", encoding="utf-8")
    for path, names in ((a, ("fa", "fb")), (b, ("gc",))):
        for i, name in enumerate(names):
            store.upsert_node(NodeInfo(
                kind="Function", name=name, file_path=path, line_start=i * 3 + 1,
                line_end=i * 3 + 2, language="python",
            ))
    store.upsert_edge(EdgeInfo(
        kind="CALLS", source=f"{b}::gc", target=f"{a}::fa", file_path=b, line=1,
    ))
    store.commit()
    yield root
    store.close()
    RESULTS.clear()
    shutil.rmtree(tmp, ignore_errors=True)


def _call(root, **kw):
    return get_impact_radius(changed_files=["src/a.py"], repo_root=str(root), **kw)


@pytest.mark.parametrize("detail", ["minimal", "standard", "compact"])
def test_every_detail_level_reports_the_stages(repo, detail):
    stages = _call(repo, detail_level=detail)["stage_ms"]
    for name in ALWAYS:
        assert name in stages and stages[name] >= 0, name
    assert stages["total"] >= stages["snapshot_and_traverse"]


def test_the_computing_call_splits_the_traversal(repo):
    stages = _call(repo)["stage_ms"]
    assert "traverse" in stages and "unresolved_count" in stages
    assert stages["snapshot_and_traverse"] >= stages["traverse"] + stages["unresolved_count"]


def test_a_repeat_call_served_from_the_cache_has_no_traversal_stage(repo):
    _call(repo)
    assert "traverse" not in _call(repo)["stage_ms"]


def test_the_answer_is_unchanged_by_the_timings(repo):
    reply = _call(repo)
    reply.pop("stage_ms")
    RESULTS.clear()
    again = _call(repo)
    again.pop("stage_ms")
    assert reply == again
    assert reply["total_impacted"] >= 1
