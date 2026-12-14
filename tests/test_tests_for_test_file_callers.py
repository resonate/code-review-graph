"""``tests_for`` names a test that calls the target even when it is not a ``Test`` node.

A ScalaTest suite's body is indexed as its file, so ``callers_of`` listed the test files as
direct callers of a method while ``tests_for`` answered "0 direct, 0 inferred". A bound call
from a test file is now an ``inferred_by: test_file_caller`` row with its call site.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.tools.query import query_graph

MAPPINGS = '''package com.acme.identity

object Mappings {
  def loadFromCsv(path: String): Map[String, String] = Map(path -> path)

  def unusedInTests(path: String): String = path

  def test(name: String): String = name
}
'''
MAPPINGS_TEST = '''package com.acme.identity

import org.scalatest.funsuite.AnyFunSuite

class MappingsTest extends AnyFunSuite {
  private val mappings = Mappings.loadFromCsv("a.csv")

  test("loads twice") {
    val again = Mappings.loadFromCsv("b.csv")
    assert(again.nonEmpty)
  }
}
'''
WILDCARD_TEST = '''package com.acme.identity

import org.scalatest.funsuite.AnyFunSuite
import com.acme.identity.Mappings._

class WildcardTest extends AnyFunSuite {
  test("named like the production function") {
    assert(loadFromCsv("c.csv").nonEmpty)
    assert(Mappings.test("x") == "x")
  }
}
'''
PROD_CALLER = '''package com.acme.identity

object Loader {
  def run(): Map[String, String] = Mappings.loadFromCsv("prod.csv")
}
'''
PY_SRC = "def area(w, h):\n    return w * h\n"
PY_TEST = "from shapes import area\n\n\ndef test_area():\n    assert area(2, 3) == 6\n"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("CRG_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CRG_DATA_DIR", raising=False)
    monkeypatch.setenv("CRG_PARSE_EXECUTOR", "thread")
    root = (tmp_path / "svc").resolve()
    files = {
        "src/main/scala/com/acme/identity/Mappings.scala": MAPPINGS,
        "src/main/scala/com/acme/identity/Loader.scala": PROD_CALLER,
        "src/test/scala/com/acme/identity/MappingsTest.scala": MAPPINGS_TEST,
        "src/test/scala/com/acme/identity/WildcardTest.scala": WILDCARD_TEST,
        "shapes.py": PY_SRC,
        "tests/test_shapes.py": PY_TEST,
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (root / ".git").mkdir()
    directory = root / ".code-review-graph"
    directory.mkdir()
    with GraphStore(directory / "graph.db") as store:
        full_build(root, store)
    return root


def rows_of(repo: Path, target: str) -> dict:
    return query_graph("tests_for", target, repo_root=str(repo))


def test_test_file_callers_are_inferred_tests_with_their_call_site(repo):
    reply = rows_of(repo, "Mappings.loadFromCsv")
    assert reply["status"] == "ok"
    by_file = {Path(r["file_path"]).name: r for r in reply["results"]}
    assert "MappingsTest.scala" in by_file, reply["summary"]
    row = by_file["MappingsTest.scala"]
    assert row["inferred_by"] == "test_file_caller"
    assert row["indirect"] is False
    assert row["call_site"] == {"line": 6}
    assert row["call_site_count"] == 2
    # The production caller is a caller, not a test.
    assert "Loader.scala" not in by_file
    assert all(r["inferred_by"] == "test_file_caller" for r in reply["results"])
    assert reply["tests_direct"] == 0
    assert reply["tests_inferred"] == len(reply["results"]) >= 1
    assert "real absence" not in reply.get("confidence", "")


def test_class_target_answers_for_its_methods(repo):
    reply = rows_of(repo, "Mappings")
    files = {Path(r["file_path"]).name for r in reply["results"]}
    assert "MappingsTest.scala" in files
    assert "Loader.scala" not in files


def test_function_no_test_file_calls_stays_empty(repo):
    reply = rows_of(repo, "Mappings.unusedInTests")
    assert reply["results"] == []
    assert (reply["tests_direct"], reply["tests_inferred"]) == (0, 0)


def test_function_named_like_the_test_runner_gets_no_rows(repo):
    # ``test("...") { }`` is ScalaTest's; a wildcard import can bind it to a production
    # ``test`` (seen on a real repository), so a function of that name gets no rows from
    # this rule, even for the call that does name it.
    callers = query_graph("callers_of", "Mappings.test", repo_root=str(repo))
    assert "WildcardTest.scala" in {Path(r["file_path"]).name for r in callers["results"]}
    reply = rows_of(repo, "Mappings.test")
    assert [r for r in reply["results"] if r.get("inferred_by") == "test_file_caller"] == []


def test_a_test_node_is_listed_once_and_stays_direct(repo):
    reply = rows_of(repo, "area")
    names = [r["name"] for r in reply["results"]]
    assert names.count("test_area") == 1
    row = next(r for r in reply["results"] if r["name"] == "test_area")
    assert "inferred_by" not in row
    assert reply["tests_direct"] >= 1
    assert not any(r.get("inferred_by") == "test_file_caller" for r in reply["results"])
