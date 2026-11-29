"""Java overloads of the same arity are told apart by provable argument types.

Round 14 (task B, defect 2). ``refresh(accountIds)`` on a class that declares
``refresh(long)`` and ``refresh(List<String>)`` stayed ambiguous because both take
one parameter. The parser now records ``arg_types`` (one entry per argument: a
declared simple type name, or None) from literals, ``new T(...)``, simple casts
and identifiers bound to a typed parameter or local of the enclosing method. The
overload chooser drops a candidate only when an argument provably cannot be
passed for its parameter, and binds only when exactly one candidate is left.
"""

from __future__ import annotations

import json
from pathlib import Path

import tree_sitter_language_pack as language_pack

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.java_calls import (
    argument_types,
    parameter_type,
    provably_inapplicable,
    split_parameters,
)
from code_review_graph.tools.build import build_or_update_graph


def _build(root: Path, files: dict[str, str]) -> GraphStore:
    root = root.resolve()
    (root / ".code-review-graph").mkdir(parents=True, exist_ok=True)
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    result = build_or_update_graph(full_rebuild=True, repo_root=str(root))
    assert result["status"] == "ok", result
    return GraphStore(get_db_path(root))


def _call_to(store: GraphStore, caller_suffix: str, name: str) -> dict:
    rows = [
        row for row in store._conn.execute(
            "SELECT source_qualified, target_qualified, extra, confidence_tier "
            "FROM edges WHERE kind = 'CALLS'"
        )
        if row["source_qualified"].endswith(caller_suffix)
        and (row["target_qualified"] == name or row["target_qualified"].endswith(f".{name}")
             or f".{name}:S" in row["target_qualified"])
    ]
    assert len(rows) == 1, [dict(r) for r in rows]
    row = rows[0]
    return {
        "target": row["target_qualified"],
        "extra": json.loads(row["extra"] or "{}"),
        "tier": row["confidence_tier"],
    }


def _params(store: GraphStore, qualified: str) -> str:
    return store._conn.execute(
        "SELECT params FROM nodes WHERE qualified_name = ?", (qualified,),
    ).fetchone()["params"]


def _types(source: str, call_name: str = "f") -> list[list]:
    """``argument_types`` of every call to *call_name* in *source*."""
    tree = language_pack.get_parser("java").parse(source.encode())
    found: list[list] = []

    def walk(node) -> None:
        if node.type == "method_invocation":
            name = node.child_by_field_name("name")
            if name is not None and name.text.decode() == call_name:
                found.append(argument_types(node))
        for child in node.children:
            walk(child)

    walk(tree.root_node)
    return found


MGR = """\
package p;

import java.util.List;

public class RefreshMgr {
    public void refresh(long accountId) {
    }

    public void refresh(List<String> accountIdStrings) {
    }
}
"""


def _caller(body: str) -> str:
    return (
        "package p;\n\n"
        "import java.util.List;\n\n"
        "public class Controller {\n"
        "    private RefreshMgr mgr;\n\n"
        "    public void run(List<String> accountIds, long id, Object any) {\n"
        f"{body}"
        "    }\n"
        "}\n"
    )


# -- Parsing the argument types ------------------------------------------------


def test_arg_types_read_literals_parameters_locals_and_new() -> None:
    source = (
        "class A { void m(List<String> xs, int n, final Long big) {\n"
        "  String s = null; long l = 1; Foo foo = make();\n"
        "  f(1, 2L, 1.5, 1.5f, 'c', \"x\", true, null, -3);\n"
        "  f(xs, n, big, s, l, foo);\n"
        "  f(new ArrayList<String>(), new Foo(), (Bar) foo, (a));\n"
        "} }"
    )
    first, second, third = _types(source)
    assert first == ["int", "long", "double", "float", "char", "String", "boolean",
                     "null", "int"]
    assert second == ["List", "int", "Long", "String", "long", "Foo"]
    assert third == ["ArrayList", "Foo", "Bar", None]


def test_arg_types_are_none_for_var_fields_calls_and_other_expressions() -> None:
    source = (
        "class A { int field; void m(int n) {\n"
        "  var v = 1; int[] arr = null; int x[] = null;\n"
        "  f(v, field, this.field, make(), n > 1 ? n : 2, n + 1, arr, x, (Runnable) null,\n"
        "    () -> 1, a.b, ctx.build());\n"
        "} }"
    )
    (types,) = _types(source)
    # Round 16: a field of the enclosing class states its type like a local does.
    assert types[:4] == [None, "int", "int", None]
    assert types[4:8] == [None, None, None, None]
    assert types[9:] == [None, None, None]


def test_arg_types_see_loop_catch_resource_and_lambda_scopes() -> None:
    source = (
        "class A { void m(List<String> xs) {\n"
        "  for (int i = 0; i < 3; i++) { f(i); }\n"
        "  for (String q : xs) { f(q); }\n"
        "  try (Res r = new Res()) { f(r); } catch (IOException e) { f(e); }\n"
        "  Runnable run = () -> f(xs);\n"
        "  java.util.function.Consumer<String> c = z -> f(z);\n"
        "} }"
    )
    assert _types(source) == [["int"], ["String"], ["Res"], [None], ["List"], [None]]


def test_arg_types_ignore_a_local_declared_after_the_call_or_in_another_block() -> None:
    source = (
        "class A { int name; void m() {\n"
        "  { String name = \"a\"; }\n"
        "  f(name);\n"
        "  String later = \"b\";\n"
        "  f(later);\n"
        "  f(later);\n"
        "} }"
    )
    # Round 16: the block's local is out of scope, so ``name`` is the field.
    assert _types(source) == [["int"], ["String"], ["String"]]


def test_arg_types_stop_at_an_anonymous_class_body() -> None:
    source = (
        "class A { void m(String s) {\n"
        "  new Runnable() { public void run() { f(s); } };\n"
        "} }"
    )
    assert _types(source) == [[None]]


def test_the_edge_keeps_arg_types_only_when_one_is_known() -> None:
    from code_review_graph.parser import CodeParser

    parser = CodeParser()
    source = (
        b"package p;\nclass A {\n void m(int n) {\n  known(1);\n  unknown(make());\n }\n}\n"
    )
    _, edges = parser.parse_bytes(Path("src/p/A.java"), source)
    extras = {e.target: e.extra for e in edges if e.kind == "CALLS"}
    assert extras["known"]["arg_types"] == ["int"]
    assert "arg_types" not in extras["unknown"]


# -- The chooser's rules -------------------------------------------------------


def _declared(*names: str):
    return lambda name: name in names


def test_split_parameters_and_parameter_type() -> None:
    parts = split_parameters("(@RequestParam(\"a,b\") final List<Map<A, B>> xs, long id)")
    assert parts is not None and len(parts) == 2
    assert [parameter_type(part) for part in parts] == ["List", "long"]
    assert split_parameters("(String... rest)") is None
    assert parameter_type("String[] rest") is None
    assert parameter_type("Map.Entry<A, B> e") is None
    assert split_parameters("()") == []


def test_widening_and_boxing_keep_the_candidate() -> None:
    declared = _declared()
    for argument, parameter in (
        ("int", "long"), ("int", "double"), ("char", "int"), ("byte", "int"),
        ("int", "Integer"), ("long", "Long"), ("Integer", "int"), ("Integer", "long"),
        ("Integer", "Integer"), ("int", "Object"), ("int", "Number"), ("int", "T"),
        ("String", "Object"), ("String", "CharSequence"), ("List", "Collection"),
        ("List", "Object"), ("ArrayList", "List"), ("null", "String"), ("null", "Foo"),
        ("Foo", "Object"), ("Foo", "Bar"), ("Foo", "Collection"), ("Object", "long"),
    ):
        assert not provably_inapplicable(argument, parameter, declared), (argument, parameter)


def test_provably_unrelated_types_drop_the_candidate() -> None:
    declared = _declared("Account")
    for argument, parameter in (
        ("int", "boolean"), ("long", "int"), ("double", "int"), ("int", "Long"),
        ("int", "String"), ("int", "List"), ("int", "Account"), ("Integer", "Long"),
        ("Integer", "String"), ("String", "long"), ("String", "Integer"),
        ("String", "List"), ("String", "Account"), ("List", "long"), ("List", "Integer"),
        ("List", "String"), ("Set", "int"), ("Account", "long"), ("Account", "String"),
        ("null", "int"),
        # Round 16: a class that is no box is never a primitive, a box or a String.
        ("Mystery", "long"), ("Properties", "String"), ("LocalDate", "Integer"),
    ):
        assert provably_inapplicable(argument, parameter, declared), (argument, parameter)


def test_a_repository_class_named_like_a_jdk_type_is_not_the_jdk_type() -> None:
    declared = _declared("List", "String")
    assert not provably_inapplicable("List", "Collection", declared)
    assert not provably_inapplicable("String", "Object", declared)
    # ``List`` is then a class of the repository: it is no ``long`` either, but a
    # ``List`` parameter is no JDK collection, so a ``String`` argument no longer
    # proves anything about the rules above that name it.
    assert provably_inapplicable("List", "long", declared)


# -- Binding in a built graph --------------------------------------------------


def test_a_collection_argument_binds_the_collection_overload(tmp_path):
    store = _build(tmp_path, {
        "src/p/RefreshMgr.java": MGR,
        "src/p/Controller.java": _caller("        mgr.refresh(accountIds);\n"),
    })
    try:
        row = _call_to(store, "Controller.run", "refresh")
        params = _params(store, row["target"])
    finally:
        store.close()

    assert params == "(List<String> accountIdStrings)"
    assert row["extra"]["overload_by_arity"] is True
    assert row["tier"] != "AMBIGUOUS"
    assert row["extra"]["arg_types"] == ["List"]


def test_a_numeric_argument_binds_the_numeric_overload(tmp_path):
    for body in ("        mgr.refresh(id);\n", "        mgr.refresh(42);\n",
                 "        mgr.refresh(7L);\n"):
        store = _build(tmp_path / str(abs(hash(body))), {
            "src/p/RefreshMgr.java": MGR,
            "src/p/Controller.java": _caller(body),
        })
        try:
            row = _call_to(store, "Controller.run", "refresh")
            params = _params(store, row["target"])
        finally:
            store.close()
        assert params == "(long accountId)", body


def test_new_collection_and_null_arguments(tmp_path):
    store = _build(tmp_path, {
        "src/p/RefreshMgr.java": MGR,
        "src/p/Controller.java": _caller(
            "        mgr.refresh(new java.util.ArrayList<String>());\n"
            "        mgr.refresh(null);\n"
        ).replace("new java.util.ArrayList<String>()", "new ArrayList<String>()"),
    })
    try:
        rows = store._conn.execute(
            "SELECT line, target_qualified, extra, confidence_tier FROM edges "
            "WHERE kind = 'CALLS' AND (target_qualified LIKE '%refresh%' "
            "OR extra LIKE '%\"refresh\"%') ORDER BY line"
        ).fetchall()
        by_line = {row["line"]: row for row in rows}
        new_target = by_line[9]["target_qualified"]
        new_params = _params(store, new_target)
        null_tier = by_line[10]["confidence_tier"]
    finally:
        store.close()

    assert new_params == "(List<String> accountIdStrings)"
    # ``null`` fits ``List`` and not ``long``, so it binds the collection too.
    assert null_tier != "AMBIGUOUS"


def test_a_var_local_stays_ambiguous(tmp_path):
    store = _build(tmp_path, {
        "src/p/RefreshMgr.java": MGR,
        "src/p/Controller.java": _caller(
            "        var local = accountIds;\n"
            "        mgr.refresh(local);\n"
        ),
    })
    try:
        row = _call_to(store, "Controller.run", "refresh")
    finally:
        store.close()

    assert row["tier"] == "AMBIGUOUS"
    assert len(row["extra"]["ambiguous_targets"]) == 2


def test_a_method_result_a_field_and_an_unknown_type_stay_ambiguous(tmp_path):
    store = _build(tmp_path, {
        "src/p/RefreshMgr.java": MGR,
        "src/p/Controller.java": (
            "package p;\n\n"
            "import java.util.List;\n\n"
            "public class Controller {\n"
            "    private RefreshMgr mgr;\n"
            "    private List<String> stored;\n\n"
            "    public void run(Object any) {\n"
            "        mgr.refresh(compute());\n"
            "        mgr.refresh(stored);\n"
            "        mgr.refresh(any);\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        rows = store._conn.execute(
            "SELECT line, confidence_tier FROM edges WHERE kind = 'CALLS' "
            "AND extra LIKE '%ambiguous_targets%' ORDER BY line"
        ).fetchall()
    finally:
        store.close()

    # Round 16: line 11 passes a field declared ``List<String>``, which now binds.
    assert [row["line"] for row in rows] == [10, 12]


def test_a_supertype_parameter_keeps_both_candidates(tmp_path):
    store = _build(tmp_path, {
        "src/p/Mgr.java": (
            "package p;\n\n"
            "import java.util.Collection;\n\n"
            "public class Mgr {\n"
            "    public void take(Object value) {\n"
            "    }\n\n"
            "    public void take(Collection<String> values) {\n"
            "    }\n"
            "}\n"
        ),
        "src/p/Caller.java": (
            "package p;\n\n"
            "import java.util.List;\n\n"
            "public class Caller {\n"
            "    private Mgr mgr;\n\n"
            "    public void run(List<String> names) {\n"
            "        mgr.take(names);\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        row = _call_to(store, "Caller.run", "take")
    finally:
        store.close()

    assert row["tier"] == "AMBIGUOUS"


def test_boxing_and_widening_keep_both_candidates(tmp_path):
    store = _build(tmp_path, {
        "src/p/Mgr.java": (
            "package p;\n\n"
            "public class Mgr {\n"
            "    public void put(long value) {\n"
            "    }\n\n"
            "    public void put(Object value) {\n"
            "    }\n"
            "}\n"
        ),
        "src/p/Caller.java": (
            "package p;\n\n"
            "public class Caller {\n"
            "    private Mgr mgr;\n\n"
            "    public void run(int count) {\n"
            "        mgr.put(count);\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        row = _call_to(store, "Caller.run", "put")
    finally:
        store.close()

    assert row["tier"] == "AMBIGUOUS"


def test_a_subclass_argument_for_a_class_parameter_stays_ambiguous(tmp_path):
    store = _build(tmp_path, {
        "src/p/Base.java": "package p;\n\npublic class Base {\n}\n",
        "src/p/Child.java": "package p;\n\npublic class Child extends Base {\n}\n",
        "src/p/Other.java": "package p;\n\npublic class Other {\n}\n",
        "src/p/Mgr.java": (
            "package p;\n\n"
            "public class Mgr {\n"
            "    public void handle(Base base) {\n"
            "    }\n\n"
            "    public void handle(Other other) {\n"
            "    }\n"
            "}\n"
        ),
        "src/p/Caller.java": (
            "package p;\n\n"
            "public class Caller {\n"
            "    private Mgr mgr;\n\n"
            "    public void run(Child child) {\n"
            "        mgr.handle(child);\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        row = _call_to(store, "Caller.run", "handle")
    finally:
        store.close()

    # A class of the repository against two other classes of the repository is
    # not decided from names alone (``Child`` is a ``Base``): left ambiguous.
    assert row["tier"] == "AMBIGUOUS"


def test_a_repository_class_argument_drops_a_string_overload(tmp_path):
    store = _build(tmp_path, {
        "src/p/Account.java": "package p;\n\npublic class Account {\n}\n",
        "src/p/Mgr.java": (
            "package p;\n\n"
            "public class Mgr {\n"
            "    public void open(String name) {\n"
            "    }\n\n"
            "    public void open(Account account) {\n"
            "    }\n"
            "}\n"
        ),
        "src/p/Caller.java": (
            "package p;\n\n"
            "public class Caller {\n"
            "    private Mgr mgr;\n\n"
            "    public void run(Account account, String name) {\n"
            "        mgr.open(account);\n"
            "        mgr.open(name);\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        rows = store._conn.execute(
            "SELECT line, target_qualified FROM edges WHERE kind = 'CALLS' "
            "AND line IN (7, 8) AND source_qualified LIKE '%Caller.run' "
            "AND target_qualified LIKE '%open%' ORDER BY line"
        ).fetchall()
        params = {row["line"]: _params(store, row["target_qualified"]) for row in rows}
    finally:
        store.close()

    assert params == {7: "(Account account)", 8: "(String name)"}


def test_an_unreadable_overload_parameter_list_keeps_the_call_ambiguous(tmp_path):
    store = _build(tmp_path, {
        "src/p/Mgr.java": (
            "package p;\n\n"
            "import java.util.List;\n\n"
            "public class Mgr {\n"
            "    public void send(long id) {\n"
            "    }\n\n"
            "    public void send(List<String> ids, String... extra) {\n"
            "    }\n\n"
            "    public void send(List<String> ids) {\n"
            "    }\n"
            "}\n"
        ),
        "src/p/Caller.java": (
            "package p;\n\n"
            "import java.util.List;\n\n"
            "public class Caller {\n"
            "    private Mgr mgr;\n\n"
            "    public void run(List<String> ids) {\n"
            "        mgr.send(ids);\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        row = _call_to(store, "Caller.run", "send")
    finally:
        store.close()

    assert row["tier"] == "AMBIGUOUS"


# -- Round 16: more places an argument states its type ---------------------------


def test_arg_types_read_fields_factories_and_string_expressions() -> None:
    source = (
        "class A { List<String> stored; long[] raw; void m(long id, Object o) {\n"
        "  f(stored, this.stored, raw, List.of(\"a\"), Arrays.asList(1), String.valueOf(id),\n"
        "    o.toString(), \"n=\" + id, id + 1, Set.of(), Long.parseLong(\"1\"), other.stored);\n"
        "} }"
    )
    (types,) = _types(source)
    assert types == [
        "List", "List", None, "List", "List", "String", "String", "String", None, "Set",
        "long", None,
    ]


def test_a_local_or_field_named_like_a_factory_class_voids_the_factory() -> None:
    source = (
        "class A { Helper Arrays; void m(Helper List) {\n"
        "  f(List.of(1), Arrays.asList(2));\n"
        "} }"
    )
    assert _types(source) == [[None, None]]


def test_a_field_is_read_from_the_nearest_class_body_only() -> None:
    source = (
        "class A { String name; void m() {\n"
        "  new Object() { void g() { f(name); } };\n"
        "  String name = null;\n"
        "} class B { void h() { f(name); } } }"
    )
    assert _types(source) == [[None], [None]]


def test_a_factory_result_binds_the_collection_overload(tmp_path):
    store = _build(tmp_path, {
        "src/p/RefreshMgr.java": MGR,
        "src/p/Controller.java": _caller(
            "        mgr.refresh(List.of(String.valueOf(id)));\n"
        ),
    })
    try:
        row = _call_to(store, "Controller.run", "refresh")
        params = _params(store, row["target"])
    finally:
        store.close()

    assert params == "(List<String> accountIdStrings)"
    assert row["extra"]["arg_types"] == ["List"]


def test_jdk_collection_families_are_told_apart() -> None:
    declared = _declared()
    for argument, parameter in (
        ("Map", "List"), ("List", "Map"), ("HashMap", "Collection"), ("List", "Set"),
        ("Collection", "List"), ("Set", "ArrayList"), ("ArrayList", "LinkedList"),
    ):
        assert provably_inapplicable(argument, parameter, declared), (argument, parameter)
    for argument, parameter in (
        ("ArrayList", "Collection"), ("TreeMap", "Map"), ("LinkedHashSet", "Set"),
        ("List", "List"), ("LinkedList", "Queue"), ("Set", "Iterable"),
    ):
        assert not provably_inapplicable(argument, parameter, declared), (argument, parameter)


def test_one_known_argument_is_enough_to_rule_an_overload_out(tmp_path):
    store = _build(tmp_path, {
        "src/p/Mgr.java": (
            "package p;\n\n"
            "import java.util.List;\n"
            "import java.util.Map;\n\n"
            "public class Mgr {\n"
            "    public void load(Map<String, String> byName, long account) {\n"
            "    }\n\n"
            "    public void load(List<String> names, long account) {\n"
            "    }\n"
            "}\n"
        ),
        "src/p/Controller.java": (
            "package p;\n\n"
            "import java.util.Map;\n\n"
            "public class Controller {\n"
            "    private Mgr mgr;\n\n"
            "    public void run(Map<String, String> byName) {\n"
            "        mgr.load(byName, current());\n"
            "        mgr.load(lookup(), current());\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        rows = {
            row["line"]: row for row in store._conn.execute(
                "SELECT e.line, n.params FROM edges e LEFT JOIN nodes n "
                "ON n.qualified_name = e.target_qualified WHERE e.kind = 'CALLS' "
                "AND e.file_path LIKE '%Controller.java' AND (e.target_qualified LIKE '%load%')"
            )
        }
    finally:
        store.close()

    # ``current()`` is of unknown type; the ``Map`` argument alone decides.
    assert rows[9]["params"] == "(Map<String, String> byName, long account)"
    # With no argument type known, nothing is ruled out.
    assert rows[10]["params"] is None


def test_a_repository_class_under_a_jdk_name_proves_nothing_about_that_name() -> None:
    # The repository has its own ``Collection``: a parameter of that name may be
    # either, so a ``List`` argument is not ruled out for it.
    declared = _declared("Collection")
    assert not provably_inapplicable("List", "Collection", declared)
    assert not provably_inapplicable("Collection", "List", declared)
    assert provably_inapplicable("Collection", "long", declared)


def test_a_nested_class_named_like_a_jdk_type_leaves_the_jdk_type_alone(tmp_path):
    store = _build(tmp_path, {
        "src/q/Dto.java": (
            "package q;\n\npublic class Dto {\n    public static class List {\n    }\n}\n"
        ),
        "src/p/RefreshMgr.java": MGR,
        "src/p/Controller.java": _caller("        mgr.refresh(accountIds);\n"),
    })
    try:
        row = _call_to(store, "Controller.run", "refresh")
        params = _params(store, row["target"])
    finally:
        store.close()

    assert params == "(List<String> accountIdStrings)"
