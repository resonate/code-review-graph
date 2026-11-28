"""``_get_store`` skips the all-File-rows root check when one File node sits under the root.

``assert_graph_serves_root`` reads every File row to find a path under the root: a scattered read
of the node table on a network disk, paid by every tool call. One range read on the ``file_path``
index finds the same path. A hit is exactly the case the check accepts; anything else runs the
check, so a foreign graph is still refused.
"""

from __future__ import annotations

import pytest

from code_review_graph import incremental
from code_review_graph.errors import GraphRootMismatchError
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.tools import _common as common

from .test_failure_reporting import _graph_of


@pytest.fixture
def counting(monkeypatch):
    calls = []
    real = incremental.assert_graph_serves_root

    def spy(root, store):
        calls.append(root)
        return real(root, store)

    monkeypatch.setattr(incremental, "assert_graph_serves_root", spy)
    return calls


def _repo(tmp_path, name="repo"):
    repo = tmp_path / name
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / "app.py").write_text("def handle():\n    return 1\n", "utf-8")
    return repo


def test_a_graph_of_this_root_is_served_without_the_full_check(tmp_path, counting):
    repo = _repo(tmp_path)
    _graph_of(repo).close()
    store, root = common._get_store(str(repo))
    try:
        assert common._graph_has_file_under_root(store, repo)
        assert counting == []
        assert root == repo.resolve()
    finally:
        store.close()


def test_a_sibling_directory_with_the_same_prefix_is_not_under_the_root(tmp_path):
    """``/a/repo2`` must not count as under ``/a/repo``: the prefix ends in a slash."""
    other = _repo(tmp_path, "repo2")
    _graph_of(other).close()
    store = GraphStore(str(get_db_path(other)))
    try:
        assert not common._graph_has_file_under_root(store, tmp_path / "repo")
        assert common._graph_has_file_under_root(store, other)
    finally:
        store.close()


def test_a_foreign_graph_still_runs_the_full_check_and_is_refused(tmp_path, counting):
    donor = _repo(tmp_path, "donor")
    host = _repo(tmp_path, "host")
    _graph_of(donor).close()
    # The graph of the donor dropped into the host (a copied file, a restored CI cache).
    host_db = get_db_path(host)
    host_db.parent.mkdir(parents=True, exist_ok=True)
    host_db.write_bytes(get_db_path(donor).read_bytes())
    with pytest.raises(GraphRootMismatchError):
        common._get_store(str(host))
    assert counting == [host.resolve()]


def test_the_probe_and_the_check_agree_on_the_graphs_the_check_serves(tmp_path):
    """Whenever the probe says yes, the full check passes (it is the check's first exit)."""
    repo = _repo(tmp_path)
    store = _graph_of(repo)
    try:
        assert common._graph_has_file_under_root(store, repo)
        assert incremental.assert_graph_serves_root(repo, store) is None
    finally:
        store.close()
