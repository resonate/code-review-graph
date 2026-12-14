"""Java ``super.m()``, overloads chosen by argument count, and Spring-injected inherited calls.

Round 12 (task 8: resolve more CALLS edges). Three things the graph used to get
wrong or leave open, each pinned from both sides: what binds, and every shape
that must stay unbound because the evidence does not name one declaration.

* ``super.run()`` was read as a plain ``run()``, which binds to the calling
  method itself (a false self-call that hides the parent's real callers). It now
  goes to the nearest ancestor that declares ``run``, or stays unresolved when
  the parent is outside the graph or the call sits in an anonymous class.
* A call to a method that its class overloads is bound when exactly one
  declaration takes as many parameters as the call passes arguments.
* A call through a Spring-injected field whose declared class inherits the method
  now reaches the ancestor, as a plain typed receiver already does.
"""

from __future__ import annotations

import json
from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.java_calls import parameter_count, select_overload
from code_review_graph.parser import CodeParser
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.tools.build import build_or_update_graph


def _write(root: Path, files: dict[str, str]) -> None:
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _build(root: Path, files: dict[str, str]) -> GraphStore:
    root = root.resolve()
    (root / ".code-review-graph").mkdir(parents=True, exist_ok=True)
    _write(root, files)
    result = build_or_update_graph(full_rebuild=True, repo_root=str(root))
    assert result["status"] == "ok", result
    return GraphStore(get_db_path(root))


def _calls(store: GraphStore) -> list[dict]:
    rows = store._conn.execute(
        "SELECT source_qualified, target_qualified, line, extra, target_resolution, "
        "confidence_tier FROM edges WHERE kind = 'CALLS' ORDER BY file_path, line, id"
    ).fetchall()
    return [
        {
            "source": row["source_qualified"],
            "target": row["target_qualified"],
            "line": row["line"],
            "extra": json.loads(row["extra"] or "{}"),
            "resolution": row["target_resolution"],
            "tier": row["confidence_tier"],
        }
        for row in rows
    ]


def _call_at(store: GraphStore, caller_suffix: str, line: int) -> dict:
    rows = [
        row for row in _calls(store)
        if row["source"].endswith(caller_suffix) and row["line"] == line
    ]
    assert len(rows) == 1, rows
    return rows[0]


def _short(root: Path, qualified: str) -> str:
    return qualified.replace(f"{root.resolve()}/", "")


# -- Argument and parameter counting ------------------------------------------


def test_parameter_count_reads_generics_annotations_and_varargs() -> None:
    assert parameter_count("()") == 0
    assert parameter_count("(\n   )") == 0
    assert parameter_count("(String a)") == 1
    assert parameter_count("(Map<String, List<Long>> a, int b)") == 2
    assert parameter_count('(@Qualifier("a,b") Client c, final Long id)') == 2
    assert parameter_count("(Function<A, B>[] fs, C c, D d)") == 3
    assert parameter_count("(String... rest)") is None
    assert parameter_count("(int a, /* x, y */ int b)") is None
    assert parameter_count("(int a") is None
    assert parameter_count(None) is None


def test_select_overload_wants_exactly_one_fixed_arity_match() -> None:
    two = {"m": "(int a)", "m:S1": "(int a, int b)"}
    assert select_overload(1, two) == "m"
    assert select_overload(2, two) == "m:S1"
    assert select_overload(3, two) is None
    same_arity = {"m": "(int a)", "m:S1": "(String a)"}
    assert select_overload(1, same_arity) is None
    variable = {"m": "(int a)", "m:S1": "(int a, String... rest)"}
    assert select_overload(1, variable) is None
    assert select_overload(1, {"m": "(int a)"}) is None
    assert select_overload(True, two) is None
    assert select_overload(None, two) is None


# -- super.m() -----------------------------------------------------------------


PARENT = (
    "package p;\n\n"
    "public class Parent {\n"
    "    public int size() { return 1; }\n"
    "}\n"
)


def test_super_call_binds_to_the_parent_not_to_the_caller(tmp_path):
    store = _build(tmp_path, {
        "src/p/Parent.java": PARENT,
        "src/p/Child.java": (
            "package p;\n\n"
            "public class Child extends Parent {\n"
            "    @Override\n"
            "    public int size() {\n"
            "        return super.size() + 1;\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        row = _call_at(store, "Child.size", 6)
    finally:
        store.close()

    assert _short(tmp_path, row["target"]) == "src/p/Parent.java::Parent.size"
    assert row["source"] != row["target"]
    assert row["resolution"] == "direct"
    assert row["extra"]["super_scope"] == "named"


def test_super_call_two_levels_up_binds_to_the_nearest_declaration(tmp_path):
    store = _build(tmp_path, {
        "src/p/Parent.java": PARENT,
        "src/p/Mid.java": (
            "package p;\n\n"
            "public class Mid extends Parent {\n"
            "    @Override\n"
            "    public int size() { return 2; }\n"
            "}\n"
        ),
        "src/p/Leaf.java": (
            "package p;\n\n"
            "public class Leaf extends Mid {\n"
            "    @Override\n"
            "    public int size() {\n"
            "        return super.size();\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        row = _call_at(store, "Leaf.size", 6)
    finally:
        store.close()

    assert _short(tmp_path, row["target"]) == "src/p/Mid.java::Mid.size"


def test_super_call_to_a_library_parent_stays_unresolved_and_is_not_a_self_call(tmp_path):
    store = _build(tmp_path, {
        "src/p/Failure.java": (
            "package p;\n\n"
            "public class Failure extends RuntimeException {\n"
            "    @Override\n"
            "    public String getMessage() {\n"
            "        return \"failed: \" + super.getMessage();\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        row = _call_at(store, "Failure.getMessage", 6)
        callers = store._conn.execute(
            "SELECT COUNT(*) FROM edges WHERE kind = 'CALLS' AND source_qualified = "
            "target_qualified"
        ).fetchone()[0]
    finally:
        store.close()

    assert row["target"] == "getMessage"
    assert row["resolution"] == "unresolved"
    assert callers == 0


def test_super_call_in_an_anonymous_class_does_not_use_the_enclosing_parent(tmp_path):
    store = _build(tmp_path, {
        "src/p/Parent.java": PARENT,
        "src/p/Child.java": (
            "package p;\n\n"
            "public class Child extends Parent {\n"
            "    public Parent view() {\n"
            "        return new Parent() {\n"
            "            @Override\n"
            "            public int size() {\n"
            "                return super.size() * 2;\n"
            "            }\n"
            "        };\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        rows = [row for row in _calls(store) if row["line"] == 8]
    finally:
        store.close()

    assert len(rows) == 1
    assert rows[0]["extra"]["super_scope"] == "anonymous"
    assert rows[0]["target"] == "size"
    assert rows[0]["resolution"] == "unresolved"


def test_an_unresolved_super_call_is_not_credited_to_every_method_of_that_name(tmp_path):
    """The by-name fallback must not hand ``super.close()`` to an unrelated ``close``."""
    store = _build(tmp_path, {
        "src/p/Other.java": "package p;\n\npublic class Other {\n    public void close() {}\n}\n",
        "src/p/Res.java": (
            "package p;\n\n"
            "public class Res extends ext.Library {\n"
            "    @Override\n"
            "    public void close() {\n"
            "        super.close();\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        other = f"{tmp_path.resolve()}/src/p/Other.java::Other.close"
        node = store.get_node(other)
        callers = [e for e in store.get_edges_by_target(other) if e.kind == "CALLS"]
        admitted = [
            edge for edge in store.search_edges_by_target_name("close", kind="CALLS")
            if GraphStore.receiver_evidence_admits(edge.extra, node)
        ]
    finally:
        store.close()

    assert callers == []
    assert admitted == []


# -- Overloads chosen by argument count ----------------------------------------


OVERLOADED = (
    "package p;\n\n"
    "public class Sender {\n"
    "    public void send(String a) {}\n"
    "    public void send(String a, int b) {}\n"
    "    public void send(String a, int b, long c) {}\n"
    "}\n"
)


def _targets(store: GraphStore, caller_suffix: str, lines: list[int]) -> list[str]:
    return [_call_at(store, caller_suffix, line)["target"] for line in lines]


def test_a_typed_receiver_picks_the_overload_with_that_many_parameters(tmp_path):
    store = _build(tmp_path, {
        "src/p/Sender.java": OVERLOADED,
        "src/p/User.java": (
            "package p;\n\n"
            "public class User {\n"
            "    private Sender sender;\n\n"
            "    void run() {\n"
            "        sender.send(\"a\");\n"
            "        sender.send(\"a\", 1);\n"
            "        sender.send(\"a\", 1, 2L);\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        rows = [_call_at(store, "User.run", line) for line in (7, 8, 9)]
        names = {
            row["qualified_name"]: row["params"]
            for row in store._conn.execute(
                "SELECT qualified_name, params FROM nodes WHERE name = 'send'"
            )
        }
    finally:
        store.close()

    chosen = [names[row["target"]] for row in rows]
    assert [parameter_count(params) for params in chosen] == [1, 2, 3]
    assert all(row["resolution"] == "direct" for row in rows)
    assert all(row["tier"] == "INFERRED" for row in rows)
    assert all(row["extra"]["overload_by_arity"] is True for row in rows)


def test_this_and_plain_calls_pick_the_overload_by_arity(tmp_path):
    store = _build(tmp_path, {
        "src/p/Sender.java": (
            OVERLOADED.rstrip().removesuffix("}")
            + "    void again() {\n"
            "        send(\"a\");\n"
            "        this.send(\"a\", 1);\n"
            "        send(\"a\", 1, 2L);\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        rows = [_call_at(store, "Sender.again", line) for line in (8, 9, 10)]
        params = {
            row["qualified_name"]: parameter_count(row["params"])
            for row in store._conn.execute(
                "SELECT qualified_name, params FROM nodes WHERE name = 'send'"
            )
        }
    finally:
        store.close()

    assert [params[row["target"]] for row in rows] == [1, 2, 3]


def test_an_inherited_overload_is_picked_through_the_nearest_class(tmp_path):
    store = _build(tmp_path, {
        "src/p/Sender.java": OVERLOADED,
        "src/p/Leaf.java": (
            "package p;\n\n"
            "public class Leaf extends Sender {\n"
            "    void run() {\n"
            "        send(\"a\", 1);\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        row = _call_at(store, "Leaf.run", 5)
        count = parameter_count(store._conn.execute(
            "SELECT params FROM nodes WHERE qualified_name = ?", (row["target"],),
        ).fetchone()[0])
    finally:
        store.close()

    assert count == 2
    assert "Sender.java::Sender.send" in row["target"]


def test_no_overload_with_that_many_parameters_leaves_the_call_ambiguous(tmp_path):
    store = _build(tmp_path, {
        "src/p/Sender.java": OVERLOADED,
        "src/p/User.java": (
            "package p;\n\n"
            "public class User {\n"
            "    private Sender sender;\n\n"
            "    void run() {\n"
            "        sender.send();\n"
            "        sender.send(\"a\", 1, 2L, 3);\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        rows = [_call_at(store, "User.run", line) for line in (7, 8)]
    finally:
        store.close()

    for row in rows:
        assert row["resolution"] == "unresolved"
        assert row["tier"] == "AMBIGUOUS"
        assert "overload_by_arity" not in row["extra"]


def test_two_overloads_of_one_arity_stay_ambiguous(tmp_path):
    store = _build(tmp_path, {
        "src/p/Sender.java": (
            "package p;\n\n"
            "public class Sender {\n"
            "    public void send(String a) {}\n"
            # Round 14: ``send(int)`` would now be ruled out by the String argument,
            # so the second overload takes a supertype that fits it too.
            "    public void send(Object a) {}\n"
            "}\n"
        ),
        "src/p/User.java": (
            "package p;\n\n"
            "public class User {\n"
            "    private Sender sender;\n\n"
            "    void run() {\n"
            "        sender.send(\"a\");\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        row = _call_at(store, "User.run", 7)
    finally:
        store.close()

    assert row["resolution"] == "unresolved"
    assert row["tier"] == "AMBIGUOUS"
    assert row["extra"]["ambiguous_target_count"] == 2


def test_a_variable_arity_overload_leaves_the_call_ambiguous(tmp_path):
    store = _build(tmp_path, {
        "src/p/Sender.java": (
            "package p;\n\n"
            "public class Sender {\n"
            "    public void send(String a) {}\n"
            "    public void send(String a, Object... rest) {}\n"
            "}\n"
        ),
        "src/p/User.java": (
            "package p;\n\n"
            "public class User {\n"
            "    private Sender sender;\n\n"
            "    void run() {\n"
            "        sender.send(\"a\");\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        row = _call_at(store, "User.run", 7)
    finally:
        store.close()

    assert row["resolution"] == "unresolved"
    assert row["tier"] == "AMBIGUOUS"


def test_an_ancestor_that_declares_the_name_too_leaves_the_call_ambiguous(tmp_path):
    """``Sub.send(String)`` is an overload of what ``Base`` declares; the call may be either."""
    store = _build(tmp_path, {
        "src/p/Base.java": (
            "package p;\n\n"
            "public class Base {\n"
            "    public void send(Long a) {}\n"
            "}\n"
        ),
        "src/p/Sub.java": (
            "package p;\n\n"
            "public class Sub extends Base {\n"
            "    public void send(String a) {}\n"
            "    public void send(String a, int b) {}\n"
            "}\n"
        ),
        "src/p/User.java": (
            "package p;\n\n"
            "public class User {\n"
            "    private Sub sub;\n\n"
            "    void run() {\n"
            "        sub.send(1L);\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        row = _call_at(store, "User.run", 7)
    finally:
        store.close()

    assert row["resolution"] == "unresolved"
    assert "overload_by_arity" not in row["extra"]


def test_a_same_named_method_of_an_anonymous_class_is_no_overload(tmp_path):
    """Methods of an anonymous class share the enclosing class's identity; they are not members."""
    store = _build(tmp_path, {
        "src/p/Task.java": (
            "package p;\n\n"
            "public class Task {\n"
            "    public void run(int a) {}\n"
            "    public Runnable wrap() {\n"
            "        return new Runnable() {\n"
            "            public void run() {}\n"
            "            public void run(int a, int b) {}\n"
            "        };\n"
            "    }\n"
            "}\n"
        ),
        "src/p/User.java": (
            "package p;\n\n"
            "public class User {\n"
            "    private Task task;\n\n"
            "    void go() {\n"
            "        task.run(1, 2);\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        row = _call_at(store, "User.go", 7)
    finally:
        store.close()

    assert row["resolution"] == "unresolved"
    assert "overload_by_arity" not in row["extra"]


def test_a_call_with_an_expression_receiver_is_not_bound_by_arity(tmp_path):
    store = _build(tmp_path, {
        "src/p/Sender.java": OVERLOADED,
        "src/p/User.java": (
            "package p;\n\n"
            "public class User {\n"
            "    Object make() { return null; }\n\n"
            "    void run() {\n"
            "        make().send(\"a\");\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        rows = [r for r in _calls(store) if r["line"] == 7 and r["target"] == "send"]
    finally:
        store.close()

    assert len(rows) == 1
    assert "overload_by_arity" not in rows[0]["extra"]


# -- Rebuild and update agree --------------------------------------------------


def _parse_into(store: GraphStore, root: Path, relative: str) -> None:
    """What an update does for one file: drop its rows, store a fresh parse."""
    path = root / relative
    store.remove_file_data(str(path))
    nodes, edges = CodeParser(repo_root=root).parse_file(path)
    for node in nodes:
        store.upsert_node(node)
    for edge in edges:
        store.upsert_edge(edge)
    store.commit()


USER_FILE = (
    "package p;\n\n"
    "public class User {\n"
    "    private Sender sender;\n\n"
    "    void run() {\n"
    "        sender.send(\"a\", 1);\n"
    "    }\n"
    "}\n"
)


def test_adding_a_same_arity_overload_unbinds_the_call_as_a_rebuild_would(tmp_path):
    root = (tmp_path / "repo").resolve()
    store = _build(root, {"src/p/Sender.java": OVERLOADED, "src/p/User.java": USER_FILE})
    try:
        assert _call_at(store, "User.run", 7)["extra"]["overload_by_arity"] is True

        widened = OVERLOADED.replace(
            "    public void send(String a, int b, long c) {}\n",
            "    public void send(String a, int b, long c) {}\n"
            # Round 14: ``Long`` would be ruled out by a ``String`` argument.
            "    public void send(Object a, int b) {}\n",
        )
        _write(root, {"src/p/Sender.java": widened})
        _parse_into(store, root, "src/p/Sender.java")
        run_post_processing(store)
        row = _call_at(store, "User.run", 7)
    finally:
        store.close()

    assert row["resolution"] == "unresolved"
    assert row["tier"] == "AMBIGUOUS"
    assert "overload_by_arity" not in row["extra"]


def test_a_second_settle_pass_changes_nothing(tmp_path):
    root = (tmp_path / "repo").resolve()
    store = _build(root, {
        "src/p/Sender.java": OVERLOADED,
        "src/p/User.java": USER_FILE,
        "src/p/Parent.java": PARENT,
        "src/p/Child.java": (
            "package p;\n\n"
            "public class Child extends Parent {\n"
            "    public int size() {\n"
            "        return super.size();\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        before = [(row["target"], json.dumps(row["extra"], sort_keys=True), row["tier"])
                  for row in _calls(store)]
        store.refresh_target_resolution()
        run_post_processing(store)
        after = [(row["target"], json.dumps(row["extra"], sort_keys=True), row["tier"])
                 for row in _calls(store)]
    finally:
        store.close()

    assert before == after


# -- Spring-injected field whose class inherits the method ----------------------


def test_a_call_through_an_injected_field_reaches_the_ancestors_method(tmp_path):
    store = _build(tmp_path, {
        "src/p/BaseRepository.java": (
            "package p;\n\n"
            "public class BaseRepository {\n"
            "    public void delete(Long id) {}\n"
            "}\n"
        ),
        "src/p/UserRepository.java": (
            "package p;\n\n"
            "import org.springframework.stereotype.Repository;\n\n"
            "@Repository\n"
            "public class UserRepository extends BaseRepository {\n"
            "}\n"
        ),
        "src/p/UserService.java": (
            "package p;\n\n"
            "import org.springframework.beans.factory.annotation.Autowired;\n"
            "import org.springframework.stereotype.Service;\n\n"
            "@Service\n"
            "public class UserService {\n"
            "    @Autowired\n"
            "    private UserRepository repository;\n\n"
            "    public void remove(Long id) {\n"
            "        repository.delete(id);\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        row = _call_at(store, "UserService.remove", 12)
    finally:
        store.close()

    assert _short(tmp_path, row["target"]) == "src/p/BaseRepository.java::BaseRepository.delete"
    assert row["resolution"] == "direct"
    assert row["extra"]["spring_resolved"] is True
    assert _short(tmp_path, row["extra"]["inherited_endpoint"]) == (
        "src/p/UserRepository.java::UserRepository.delete"
    )


def test_an_injected_field_whose_class_and_ancestors_lack_the_method_stays_unresolved(tmp_path):
    store = _build(tmp_path, {
        "src/p/UserRepository.java": (
            "package p;\n\n"
            "import org.springframework.stereotype.Repository;\n\n"
            "@Repository\n"
            "public class UserRepository extends ext.Library {\n"
            "}\n"
        ),
        "src/p/UserService.java": (
            "package p;\n\n"
            "import org.springframework.beans.factory.annotation.Autowired;\n"
            "import org.springframework.stereotype.Service;\n\n"
            "@Service\n"
            "public class UserService {\n"
            "    @Autowired\n"
            "    private UserRepository repository;\n\n"
            "    public void remove(Long id) {\n"
            "        repository.delete(id);\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        row = _call_at(store, "UserService.remove", 12)
    finally:
        store.close()

    assert row["resolution"] == "unresolved"
    assert row["target"] == "delete"
