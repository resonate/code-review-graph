"""Scala type uses, chained constructors, named member imports and overloads (round 16).

* A bare type name the file does not declare (``new Foo``, ``x: Foo``,
  ``Foo.member``) binds to the one type the scope rules give; a class and its
  companion object are one answer.
* ``{ (x, c) => c.a = x; c }`` no longer records the lambda parameter as a
  method value.
* ``val w = new W(..).a().b()`` types ``w`` from the return type each chained
  method states.
* ``import Obj.{member}`` binds a bare call even when the enclosing class has
  a parent outside the repository.
* A bare call to an overloaded ``def`` of the enclosing object binds to the
  overload that takes that many arguments.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update

MAIN = "src/main/scala/com/acme/"


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / MAIN / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _build(tmp_path: Path, files: dict[str, str]) -> GraphStore:
    (tmp_path / ".git").mkdir(exist_ok=True)
    _write(tmp_path, files)
    store = GraphStore(tmp_path / ".code-review-graph" / "graph.db")
    full_build(tmp_path, store)
    return store


def _short(value: str) -> str:
    return value.rsplit("/", 1)[-1]


def _type_uses(store: GraphStore, file: str) -> dict[str, str]:
    """name -> short target of every ``use_form`` reference written from *file*."""
    out: dict[str, str] = {}
    for row in store._conn.execute(
        "SELECT target_qualified, extra FROM edges WHERE kind = 'REFERENCES' "
        "AND extra LIKE '%use_form%' AND file_path LIKE ?",
        (f"%/{file}",),
    ):
        extra = json.loads(row["extra"])
        name = extra.get("scala_name") or row["target_qualified"].rsplit("::", 1)[-1]
        out[name] = _short(row["target_qualified"])
    return out


def _call(store: GraphStore, file: str, line: int, name: str) -> tuple[str, dict]:
    rows = [
        r for r in store._conn.execute(
            "SELECT target_qualified, extra FROM edges WHERE kind = 'CALLS' AND line = ? "
            "AND file_path LIKE ?",
            (line, f"%/{file}"),
        )
        if json.loads(r["extra"]).get("scala_name") == name
    ]
    assert len(rows) == 1, (file, line, name, [r["target_qualified"] for r in rows])
    return _short(rows[0]["target_qualified"]), json.loads(rows[0]["extra"])


def _snapshot(store: GraphStore) -> str:
    conn = store._conn
    edges = sorted(
        (
            r["kind"], r["source_qualified"], r["target_qualified"], r["file_path"],
            r["line"], json.dumps(json.loads(r["extra"]), sort_keys=True),
        )
        for r in conn.execute("SELECT * FROM edges")
    )
    return json.dumps(edges)


# ---------------------------------------------------------------------------
# Type uses
# ---------------------------------------------------------------------------

_TYPES = {
    "model/Widget.scala": "package com.acme.model\nclass Widget(val n: Int)\n",
    "model/Gadget.scala": (
        "package com.acme.model\n"
        "case class Gadget(n: Int)\n"
        "object Gadget {\n  val Default = 1\n}\n"
    ),
    "model/Tools.scala": "package com.acme.model\nobject Tools {\n  val size = 3\n}\n",
    "other/Path.scala": "package com.acme.other\nclass Path(val p: String)\n",
    "other/Twice.scala": "package com.acme.other\nclass Twice\n",
    "third/Twice.scala": "package com.acme.other\nclass Twice\n",
}


def test_type_use_binds_same_package_and_imported_types(tmp_path: Path) -> None:
    store = _build(tmp_path, {
        **_TYPES,
        "model/User.scala": (
            "package com.acme.model\n"
            "class User {\n"
            "  def make(): Widget = new Widget(1)\n"
            "  def size: Int = Tools.size\n"
            "}\n"
        ),
        "app/Job.scala": (
            "package com.acme.app\n"
            "import com.acme.model.Widget\n"
            "import com.acme.model.{Gadget => G}\n"
            "class Job {\n"
            "  def run(w: Widget, g: G): Int = w.n\n"
            "}\n"
        ),
    })
    try:
        assert _type_uses(store, "User.scala") == {
            "Widget": "Widget.scala::Widget", "Tools": "Tools.scala::Tools",
        }
        uses = _type_uses(store, "Job.scala")
        assert uses["Widget"] == "Widget.scala::Widget"
        row = store._conn.execute(
            "SELECT extra FROM edges WHERE kind = 'REFERENCES' AND file_path LIKE '%User.scala' "
            "AND target_qualified LIKE '%::Widget'",
        ).fetchone()
        extra = json.loads(row["extra"])
        assert extra["scala_resolved"] == "type_use"
        assert extra["scala_name"] == "Widget"
        assert extra["use_form"] == "type"
    finally:
        store.close()


def test_companion_pair_is_one_answer_class_for_types_object_for_members(
    tmp_path: Path,
) -> None:
    store = _build(tmp_path, {
        **_TYPES,
        "model/A.scala": (
            "package com.acme.model\nclass A {\n  def f(g: Gadget): Int = g.n\n}\n"
        ),
        "model/B.scala": (
            "package com.acme.model\nclass B {\n  def f: Int = Gadget.Default\n}\n"
        ),
    })
    try:
        kinds = {
            r["qualified_name"]: json.loads(r["extra"])["scala_kind"]
            for r in store._conn.execute(
                "SELECT qualified_name, extra FROM nodes WHERE name = 'Gadget'",
            )
        }
        by_kind = {kind: _short(qn) for qn, kind in kinds.items()}
        assert _type_uses(store, "A.scala")["Gadget"] == by_kind["case_class"]
        assert _type_uses(store, "B.scala")["Gadget"] == by_kind["object"]
    finally:
        store.close()


def test_type_use_stays_bare_when_the_name_is_not_provably_the_repository_type(
    tmp_path: Path,
) -> None:
    store = _build(tmp_path, {
        **_TYPES,
        # An explicit import of a library type of the same name.
        "app/External.scala": (
            "package com.acme.other\n"
            "import org.apache.hadoop.fs.Path\n"
            "class External {\n  def f(p: Path): Path = new Path(p, \"x\")\n}\n"
        ),
        # A type parameter and a capitalised value of the same name.
        "app/Generic.scala": (
            "package com.acme.model\n"
            "class Generic[Widget] {\n"
            "  val Tools = 3\n"
            "  def f(w: Widget): Widget = w\n"
            "  def g: String = Tools.toString\n"
            "}\n"
        ),
        # No import and another package: nothing brings the name in.
        "app/Far.scala": (
            "package com.acme.app\nclass Far {\n  def f(w: Widget): Int = 1\n}\n"
        ),
        # Two declarations of the same full name.
        "app/Dup.scala": (
            "package com.acme.other\nclass Dup {\n  def f(t: Twice): Int = 1\n}\n"
        ),
    })
    try:
        assert _type_uses(store, "External.scala")["Path"] == "Path"
        generic = _type_uses(store, "Generic.scala")
        assert generic["Widget"] == "Widget"
        assert generic["Tools"] == "Tools"
        assert _type_uses(store, "Far.scala")["Widget"] == "Widget"
        assert _type_uses(store, "Dup.scala")["Twice"] == "Twice"
    finally:
        store.close()


def test_type_use_update_equals_a_fresh_build_when_the_type_goes_and_returns(
    tmp_path: Path,
) -> None:
    files = {
        **_TYPES,
        "model/User.scala": (
            "package com.acme.model\nclass User {\n  def make(): Widget = new Widget(1)\n}\n"
        ),
    }
    store = _build(tmp_path, files)
    try:
        bound = _snapshot(store)
        widget = tmp_path / MAIN / "model/Widget.scala"
        text = widget.read_text(encoding="utf-8")
        widget.unlink()
        incremental_update(tmp_path, store, changed_files=[f"{MAIN}model/Widget.scala"])
        assert _type_uses(store, "User.scala") == {"Widget": "Widget"}
        row = store._conn.execute(
            "SELECT extra FROM edges WHERE kind = 'REFERENCES' AND file_path LIKE '%User.scala'",
        ).fetchone()
        assert json.loads(row["extra"]) == {"use_form": "type"}
        widget.write_text(text, encoding="utf-8")
        incremental_update(tmp_path, store, changed_files=[f"{MAIN}model/Widget.scala"])
        assert _snapshot(store) == bound
    finally:
        store.close()
    shutil.rmtree(tmp_path / ".code-review-graph")
    fresh = GraphStore(tmp_path / ".code-review-graph" / "graph.db")
    try:
        full_build(tmp_path, fresh)
        assert _snapshot(fresh) == bound
    finally:
        fresh.close()


# ---------------------------------------------------------------------------
# Lambda parameters after ``;``
# ---------------------------------------------------------------------------


def test_lambda_parameter_after_semicolon_is_not_a_method_value(tmp_path: Path) -> None:
    store = _build(tmp_path, {
        "Conf.scala": (
            "package com.acme\n"
            "class Conf {\n"
            "  var path: String = _\n"
            "  def c(): Int = 1\n"
            "  def last(): Int = 2\n"
            "  def decode(p: Parser): Unit = {\n"
            "    p.opt(\"a\").action { (x, c) => c.path = x; c }\n"
            "    p.each { last }\n"
            "  }\n"
            "}\n"
        ),
    })
    try:
        refs = {
            (json.loads(r["extra"])["scala_name"], _short(r["target_qualified"]))
            for r in store._conn.execute(
                "SELECT target_qualified, extra FROM edges WHERE kind = 'REFERENCES' "
                "AND extra LIKE '%scala_value_reference%'",
            )
        }
        assert refs == {("last", "Conf.scala::Conf.last")}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Chained constructors
# ---------------------------------------------------------------------------

_WRAPPER = (
    "package com.acme\n"
    "class Session {\n  def sql(q: String): Int = 1\n}\n"
    "class Wrapper(name: String) {\n"
    "  def defaults() = {\n    setup()\n    this\n  }\n"
    "  def tuned(): this.type = { setup(); this }\n"
    "  def session(): Session = new Session\n"
    "  def opaque() = make()\n"
    "  def setup(): Unit = ()\n"
    "  def make(): Wrapper = this\n"
    "  def go(): Int = 1\n"
    "}\n"
)


def test_value_built_by_a_chain_takes_the_type_the_methods_return(tmp_path: Path) -> None:
    store = _build(tmp_path, {
        "Wrapper.scala": _WRAPPER,
        "Job.scala": (
            "package com.acme\n"
            "object Job {\n"
            "  def main(): Unit = {\n"
            "    val w = new Wrapper(\"a\").defaults().tuned()\n"
            "    w.go()\n"
            "    val s = new Wrapper(\"b\").defaults().session()\n"
            "    s.sql(\"q\")\n"
            "    new Wrapper(\"c\").defaults().tuned().go()\n"
            "  }\n"
            "}\n"
        ),
    })
    try:
        target, extra = _call(store, "Job.scala", 5, "go")
        assert target == "Wrapper.scala::Wrapper.go"
        assert extra["scala_resolved"] == "typed_receiver"
        assert extra["scala_receiver_chain"] == ["defaults", "tuned"]
        assert _call(store, "Job.scala", 7, "sql")[0] == "Wrapper.scala::Session.sql"
        assert _call(store, "Job.scala", 8, "go")[0] == "Wrapper.scala::Wrapper.go"
        assert _call(store, "Job.scala", 8, "tuned")[0] == "Wrapper.scala::Wrapper.tuned"
    finally:
        store.close()


def test_chain_through_a_method_with_no_stated_return_type_binds_nothing(
    tmp_path: Path,
) -> None:
    store = _build(tmp_path, {
        "Wrapper.scala": _WRAPPER,
        "Job.scala": (
            "package com.acme\n"
            "object Job {\n"
            "  def main(): Unit = {\n"
            "    val w = new Wrapper(\"a\").opaque()\n"
            "    w.go()\n"
            "    val x = new Wrapper(\"a\").missing()\n"
            "    x.go()\n"
            "  }\n"
            "}\n"
        ),
    })
    try:
        assert _call(store, "Job.scala", 5, "go")[0] == "go"
        assert _call(store, "Job.scala", 7, "go")[0] == "go"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Named member imports
# ---------------------------------------------------------------------------


def test_named_member_import_binds_under_an_outside_parent(tmp_path: Path) -> None:
    store = _build(tmp_path, {
        "Writer.scala": (
            "package com.acme\n"
            "object Writer {\n"
            "  def write(a: Int, b: Int): Int = a\n"
            "  def other(a: Int): Int = a\n"
            "}\n"
        ),
        "WriterTest.scala": (
            "package com.acme.t\n"
            "import com.acme.Writer.{write}\n"
            "import com.acme.Writer._\n"
            "class WriterTest extends AnyFunSuite {\n"
            "  def run(): Unit = {\n"
            "    write(1, 2)\n"
            "    other(1)\n"
            "  }\n"
            "}\n"
        ),
    })
    try:
        target, extra = _call(store, "WriterTest.scala", 6, "write")
        assert target == "Writer.scala::Writer.write"
        assert extra["scala_resolved"] == "imported_member"
        assert extra["scala_outside_parent"] is True
        # A wildcard does not name the member: the outside parent may declare it.
        assert _call(store, "WriterTest.scala", 7, "other")[0] == "other"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Overloads of the enclosing object
# ---------------------------------------------------------------------------


def test_bare_call_to_an_overloaded_member_binds_by_argument_count(tmp_path: Path) -> None:
    store = _build(tmp_path, {
        "Ops.scala": (
            "package com.acme\n"
            "object Ops {\n"
            "  def merge(a: Long, b: Long)(x: Int, y: Int): Int = x\n"
            "  def merge(ids: Array[Int])(x: Int, y: Int): Int = y\n"
            "  def same(a: Int): Int = a\n"
            "  def same(a: String): Int = 1\n"
            "  def run(): Int = {\n"
            "    merge(1L, 2L)(3, 4)\n"
            "    merge(Array(1))(3, 4)\n"
            "    same(1)\n"
            "  }\n"
            "  def local(): Int = {\n"
            "    def merge(a: Int, b: Int): Int = a\n"
            "    merge(1, 2)\n"
            "  }\n"
            "  def anon(): AnyRef = new Runnable {\n"
            "    def merge(a: Int, b: Int): Int = a\n"
            "    def run(): Unit = merge(1, 2)\n"
            "  }\n"
            "}\n"
        ),
    })
    try:
        lines = {
            r["line_start"]: _short(r["qualified_name"])
            for r in store._conn.execute(
                "SELECT qualified_name, line_start FROM nodes WHERE name = 'merge'",
            )
        }
        target, extra = _call(store, "Ops.scala", 8, "merge")
        assert target == lines[3]
        assert extra["scala_resolved"] == "enclosing_member"
        assert _call(store, "Ops.scala", 9, "merge")[0] == lines[4]
        # Two overloads take one argument: nothing chooses.
        assert "::" not in _call(store, "Ops.scala", 10, "same")[0]
        # A local def and an anonymous class's member hide the object's.
        for line in (14, 18):
            target, extra = _call(store, "Ops.scala", line, "merge")
            assert target not in (lines[3], lines[4])
            assert extra.get("scala_resolved") is None
    finally:
        store.close()


def test_overload_that_delegates_to_another_is_not_a_recursive_call(tmp_path: Path) -> None:
    store = _build(tmp_path, {
        "Loader.scala": (
            "package com.acme\n"
            "object Loader {\n"
            "  def load(): Int =\n"
            "    load(\"default\")\n"
            "  def load(path: String): Int = path.length\n"
            "  def again(n: Int): Int = if (n > 0) again(n - 1) else 0\n"
            "}\n"
        ),
    })
    try:
        lines = {
            r["line_start"]: _short(r["qualified_name"])
            for r in store._conn.execute(
                "SELECT qualified_name, line_start FROM nodes WHERE name = 'load'",
            )
        }
        target, extra = _call(store, "Loader.scala", 4, "load")
        assert target == lines[5]
        assert extra["scala_resolved"] == "enclosing_member"
        # A real recursive call keeps the parser's binding.
        target, extra = _call(store, "Loader.scala", 6, "again")
        assert target == "Loader.scala::Loader.again"
        assert "scala_resolved" not in extra
    finally:
        store.close()
