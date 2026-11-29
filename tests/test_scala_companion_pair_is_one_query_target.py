"""A Scala class or trait and its companion object answer as one query target (round 16, Q3).

The index keeps ``class X`` and ``object X`` of one file as two ``Class`` nodes, the second
under a ``:S<hash>`` qualified name. A query by the bare name used to see two rival matches:
``children_of``, ``inheritors_of`` and ``tests_for`` answered ``ambiguous`` and
``references_to`` picked one node and returned nothing. The type now stands for the pair and
the object's edges and members are read with it; nothing is merged in the index.

Also here: a ``case object`` that extends a type is not reported as dead code.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, get_db_path
from code_review_graph.refactor import find_dead_code
from code_review_graph.tools import query_graph
from code_review_graph.tools.query_extras import collapse_companion_twins, companion_twins

MAIN = "src/main/scala/com/acme/"

FILES = {
    "Strategy.scala": (
        "package com.acme\n\n"
        "sealed trait Strategy { def label: String }\n\n"
        "object Strategy {\n"
        "  case object Fast extends Strategy { def label: String = \"f\" }\n"
        "  case object Slow extends Strategy { def label: String = \"s\" }\n"
        "  def default: Strategy = Fast\n"
        "}\n"
    ),
    "Voter.scala": (
        "package com.acme\n\n"
        "class Voter(val weight: Double) {\n"
        "  def vote(): Int = 1\n"
        "}\n\n"
        "object Voter {\n"
        "  def fusion(): Voter = new Voter(1.0)\n"
        "}\n"
    ),
    "Use.scala": (
        "package com.acme\n\n"
        "object Use {\n"
        "  def run(s: Strategy = Strategy.Fast): Int = {\n"
        "    val v: Voter = Voter.fusion()\n"
        "    v.vote()\n"
        "  }\n"
        "  def main(args: Array[String]): Unit = println(run())\n"
        "}\n"
    ),
    "Lone.scala": (
        "package com.acme\n\n"
        "object Lone {\n"
        "  def go(): Int = 1\n"
        "}\n\n"
        "case object Orphan\n"
    ),
}


@pytest.fixture(scope="module")
def repo(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("companions").resolve()
    (root / ".git").mkdir()
    for name, text in FILES.items():
        path = root / MAIN / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    store = GraphStore(get_db_path(root))
    try:
        full_build(root, store)
    finally:
        store.close()
    return root


def _names(result: dict) -> set[str]:
    return {row["name"] for row in result["results"]}


def test_the_index_still_holds_two_nodes(repo):
    store = GraphStore(get_db_path(repo))
    try:
        voters = store.get_nodes_by_name("Voter")
        assert len(voters) == 2
        primary = next(n for n in voters if n.extra.get("scala_kind") != "object")
        twin = next(n for n in voters if n.extra.get("scala_kind") == "object")
        assert [n.qualified_name for n in companion_twins(store, primary)] == [
            twin.qualified_name
        ]
        # The object has no twins of its own, and the pair collapses to the type.
        assert companion_twins(store, twin) == []
        assert collapse_companion_twins([twin, primary]) == [primary]
        assert collapse_companion_twins([twin]) == [twin]
    finally:
        store.close()


def test_children_of_reads_class_and_object_members(repo):
    result = query_graph("children_of", "Voter", str(repo))
    assert result["status"] == "ok"
    assert "ambiguous" not in result
    assert {"vote", "fusion"} <= _names(result)
    assert len(result["companion_objects"]) == 1
    assert result["target"].endswith("Voter.scala::Voter")


def test_inheritors_of_trait_with_companion(repo):
    result = query_graph("inheritors_of", "Strategy", str(repo))
    assert result["status"] == "ok"
    assert {"Fast", "Slow"} <= _names(result)


def test_references_to_is_not_ambiguous_and_finds_uses(repo):
    result = query_graph("references_to", "Voter", str(repo))
    assert result["status"] == "ok"
    assert "ambiguous" not in result and "alternatives" not in result
    assert result["result_count"] >= 1
    assert any(row["file_path"].endswith("Use.scala") for row in result["results"])


def test_strict_does_not_list_the_pair_as_rivals(repo):
    result = query_graph("references_to", "Voter", str(repo), strict=True)
    assert result["status"] == "ok"


def test_tests_for_and_callers_of_resolve_the_pair(repo):
    for pattern in ("tests_for", "callers_of", "callees_of"):
        result = query_graph(pattern, "Voter", str(repo))
        assert result["status"] == "ok", pattern
        assert "ambiguous" not in result, pattern


def test_minimal_reply_names_the_companion(repo):
    result = query_graph("children_of", "Voter", str(repo), detail_level="minimal")
    assert result["status"] == "ok"
    assert len(result["companion_objects"]) == 1


def test_exact_object_name_answers_for_the_object_alone(repo):
    pair = query_graph("children_of", "Voter", str(repo))
    alone = query_graph("children_of", pair["companion_objects"][0], str(repo))
    assert alone["status"] == "ok"
    assert _names(alone) == {"fusion"}
    assert "companion_objects" not in alone


def test_lone_object_is_unchanged(repo):
    result = query_graph("children_of", "Lone", str(repo))
    assert result["status"] == "ok"
    assert _names(result) == {"go"}
    assert "companion_objects" not in result


def test_case_object_extending_a_type_is_not_dead_code(repo):
    store = GraphStore(get_db_path(repo))
    try:
        dead = {row["name"] for row in find_dead_code(store, root=repo)}
    finally:
        store.close()
    # ``Slow`` is named nowhere, but it is a value of the ``Strategy`` enumeration.
    assert "Fast" not in dead and "Slow" not in dead
    # A case object with no parent type is still a candidate.
    assert "Orphan" in dead
