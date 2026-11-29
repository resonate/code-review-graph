"""Scala methods passed as values count as uses (round 12, task 9).

``xs.map(Helpers.f)``, ``xs.foreach(handle _)``, ``List(a, b).map(f)`` and a method
named in a tuple argument use the method although nothing calls it. The parser
records a ``REFERENCES`` edge per operand and ``scala_resolver`` binds it only
when one declaration answers; a name a scope binds, or two declarations, stay out.
"""

from __future__ import annotations

from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build

MAIN = "src/main/scala/com/acme/"


def _build(tmp_path: Path, files: dict[str, str]) -> GraphStore:
    (tmp_path / ".git").mkdir()
    for name, text in files.items():
        path = tmp_path / MAIN / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    store = GraphStore(tmp_path / ".code-review-graph" / "graph.db")
    full_build(tmp_path, store)
    return store


def _refs(store: GraphStore) -> dict[tuple[str, str], str]:
    """(source member, name) -> short target for every value reference."""
    out = {}
    for r in store._conn.execute(
        "SELECT source_qualified, target_qualified, extra FROM edges WHERE kind = 'REFERENCES' "
        "AND extra LIKE '%scala_value_reference%'",
    ):
        import json
        name = json.loads(r["extra"])["scala_name"]
        out[(r["source_qualified"].rsplit("::", 1)[-1], name)] = (
            r["target_qualified"].rsplit("::", 1)[-1]
        )
    return out


def test_object_member_and_postfix_and_bare_values_resolve(tmp_path: Path) -> None:
    store = _build(tmp_path, {
        "Helpers.scala": (
            "package com.acme\nobject Helpers {\n  def f(x: Int): Int = x\n"
            "  def handle(x: Int): Unit = ()\n}\n"
        ),
        "Job.scala": (
            "package com.acme\nclass Job {\n"
            "  def run(xs: List[Int]): Unit = {\n"
            "    xs.map(Helpers.f)\n"
            "    xs.foreach(Helpers.handle _)\n"
            "    xs.map(twice)\n"
            "  }\n"
            "  def twice(x: Int): Int = x * 2\n}\n"
        ),
    })
    refs = _refs(store)
    assert refs[("Job.run", "f")] == "Helpers.f"
    assert refs[("Job.run", "handle")] == "Helpers.handle"
    assert refs[("Job.run", "twice")] == "Job.twice"


def test_tuple_argument_members_resolve(tmp_path: Path) -> None:
    store = _build(tmp_path, {
        "Rates.scala": (
            "package com.acme\nobject Rates {\n  def rate: Int = 1\n"
            "  def all = Seq((\"a\", rate))\n}\n"
        ),
    })
    assert _refs(store)[("Rates.all", "rate")] == "Rates.rate"


def test_locally_bound_name_makes_no_edge(tmp_path: Path) -> None:
    store = _build(tmp_path, {
        "Job.scala": (
            "package com.acme\nobject Job {\n  def f(x: Int): Int = x\n"
            "  def run(xs: List[Int], f: Int => Int): Unit = xs.map(f)\n"
            "  def local(xs: List[Int]): Unit = { val f = (i: Int) => i; xs.map(f) }\n}\n"
        ),
    })
    assert _refs(store) == {}


def test_ambiguous_name_stays_unresolved(tmp_path: Path) -> None:
    store = _build(tmp_path, {
        "A.scala": "package com.acme\nobject A { def go(x: Int): Int = x }\n",
        "B.scala": "package com.acme\nobject B { def go(x: Int): Int = x }\n",
        "Job.scala": (
            "package com.acme\nimport com.acme.A._\nimport com.acme.B._\n"
            "object Job { def run(xs: List[Int]): Unit = xs.map(go) }\n"
        ),
    })
    target = _refs(store)[("Job.run", "go")]
    assert target == "go"  # still the bare name: two imports declare it


def test_value_reference_keeps_method_out_of_dead_code(tmp_path: Path) -> None:
    from code_review_graph.refactor import find_dead_code

    store = _build(tmp_path, {
        "Helpers.scala": (
            "package com.acme\nobject Helpers {\n  def f(x: Int): Int = x\n"
            "  def unused(x: Int): Int = x\n}\n"
        ),
        "Job.scala": (
            "package com.acme\nobject Job { def run(xs: List[Int]) = xs.map(Helpers.f) }\n"
        ),
    })
    dead = {r["name"] for r in find_dead_code(store)}
    assert "f" not in dead
    assert "unused" in dead


def test_same_name_edges_from_the_file_are_kept(tmp_path: Path) -> None:
    """The name-based file-level edge to an abstract member stays beside the new one."""
    store = _build(tmp_path, {
        "Join.scala": (
            "package com.acme\ntrait Strategy { def col: String }\n"
            "object Named extends Strategy {\n  override def col: String = \"a\"\n"
            "  def run(xs: List[String]) = xs.map(col)\n}\n"
        ),
    })
    from code_review_graph.refactor import find_dead_code

    assert "Strategy.col" not in {
        r["qualified_name"].rsplit("::", 1)[-1] for r in find_dead_code(store)
    }
