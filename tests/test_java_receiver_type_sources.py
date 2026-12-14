"""Where a Java call's receiver type can be read from, and what it binds.

Round 16 (package J2). A call binds to a method only when the source states
the receiver's class:

* a repository class named like a Python container (``Tuple``, ``Union``);
* ``new X().m()`` and ``((X) y).m()``;
* the variable of ``for (T x : xs)``, in the loop body only;
* the declared return type of the call it is made on (``a.b().c()``);
* a superclass written with type arguments (``extends Base<Long>``);
* ``import static pkg.Cls.*`` for a bare call nothing nearer can answer.
"""

from __future__ import annotations

import json
from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.java_calls import CHAIN_BOUND_KEY, STATIC_SCOPE_KEY, _returned_class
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


def _calls(store: GraphStore, file_suffix: str) -> dict[tuple[int, str], dict]:
    """(line, method name) -> the call edge written in *file_suffix*."""
    found: dict[tuple[int, str], dict] = {}
    for row in store._conn.execute(
        "SELECT line, target_qualified, extra FROM edges WHERE kind = 'CALLS' "
        "AND file_path LIKE ?", (f"%{file_suffix}",),
    ):
        target = row["target_qualified"]
        name = target.rsplit("::", 1)[-1].rsplit(".", 1)[-1].split(":S")[0]
        key = (row["line"], name)
        assert key not in found, key
        found[key] = {
            "target": target,
            "short": target.rsplit("/", 1)[-1],
            "bound": store._conn.execute(
                "SELECT 1 FROM nodes WHERE qualified_name = ?", (target,),
            ).fetchone() is not None,
            "extra": json.loads(row["extra"] or "{}"),
        }
    return found


# -- Container-like class names -------------------------------------------------

TUPLE = """\
package p;

public class Tuple {
    public int size() { return 0; }
}
"""


def test_a_repository_class_named_like_a_container_types_its_receiver(tmp_path):
    store = _build(tmp_path, {
        "src/p/Tuple.java": TUPLE,
        "src/p/Reader.java": (
            "package p;\n\n"
            "import java.util.List;\n\n"
            "public class Reader {\n"
            "    int size() { return 1; }\n"
            "    int read(Tuple tuple, List<String> names) {\n"
            "        int a = tuple.size();\n"
            "        return a +\n"
            "            names.size();\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        calls = _calls(store, "Reader.java")
    finally:
        store.close()

    assert calls[(8, "size")]["short"] == "Tuple.java::Tuple.size"
    assert calls[(8, "size")]["extra"]["receiver_type"] == "Tuple"
    # ``java.util.List`` is no class of the repository: no type, no binding.
    assert not calls[(10, "size")]["bound"]
    assert "receiver_type" not in calls[(10, "size")]["extra"]


def test_an_imported_jdk_container_does_not_bind_to_a_same_named_repository_class(tmp_path):
    store = _build(tmp_path, {
        "src/q/List.java": (
            "package q;\n\npublic class List {\n    public int size() { return 0; }\n}\n"
        ),
        "src/p/Reader.java": (
            "package p;\n\n"
            "import java.util.List;\n\n"
            "public class Reader {\n"
            "    int read(List<String> names) {\n"
            "        return names.size();\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        calls = _calls(store, "Reader.java")
    finally:
        store.close()

    assert not calls[(7, "size")]["bound"]


# -- ``new X().m()`` and casts ----------------------------------------------------

CART = """\
package p;

public class Cart {
    public int total() { return 0; }
    public Cart add(int n) { return this; }
}
"""


def test_a_creation_or_cast_receiver_states_its_type(tmp_path):
    store = _build(tmp_path, {
        "src/p/Cart.java": CART,
        "src/p/Shop.java": (
            "package p;\n\n"
            "public class Shop {\n"
            "    int total() { return -1; }\n"
            "    int run(Object any) {\n"
            "        int a = new Cart().total();\n"
            "        int b = ((Cart) any).total();\n"
            "        int c = (new Cart()).total();\n"
            "        return a + b + c;\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        calls = _calls(store, "Shop.java")
    finally:
        store.close()

    for line in (6, 7, 8):
        call = calls[(line, "total")]
        # Not ``Shop.total``, which shares the file and the name.
        assert call["short"] == "Cart.java::Cart.total", line
        assert call["extra"]["receiver_type"] == "Cart"
        assert "receiver" not in call["extra"]


def test_two_unnamed_calls_of_one_name_on_a_line_take_no_stated_type(tmp_path):
    store = _build(tmp_path, {
        "src/p/Cart.java": CART,
        "src/q/Other.java": (
            "package q;\n\npublic class Other {\n"
            "    public static Other make() { return new Other(); }\n"
            "    public int total() { return 0; }\n}\n"
        ),
        "src/p/Shop.java": (
            "package p;\n\n"
            "import q.Other;\n\n"
            "public class Shop {\n"
            "    int run() {\n"
            "        return new Cart().total() + Other.make().total();\n"
            "    }\n"
            "    int anonymous() {\n"
            "        return new Cart() { public int total() { return 2; } }.total();\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        rows = store._conn.execute(
            "SELECT line, target_qualified, extra FROM edges WHERE kind = 'CALLS' "
            "AND file_path LIKE '%Shop.java' AND line IN (7, 10)"
        ).fetchall()
    finally:
        store.close()

    totals = [
        row for row in rows
        if row["target_qualified"].rsplit(".", 1)[-1] == "total"
        and row["line"] == 7
    ]
    assert totals
    for row in totals:
        # Which of the two calls an edge stands for is not known, so neither
        # may take the type ``new Cart()`` states.
        assert json.loads(row["extra"]).get("receiver_type") != "Cart"
    anonymous = [
        row for row in rows
        if row["line"] == 10 and row["target_qualified"].endswith("total")
        and "argc" in row["extra"]
    ]
    assert all("receiver_type" not in json.loads(r["extra"]) for r in anonymous)


# -- Enhanced for -----------------------------------------------------------------

PETS = {
    "src/p/Pet.java": (
        "package p;\n\npublic class Pet {\n    public String name() { return \"\"; }\n}\n"
    ),
    "src/p/Owner.java": (
        "package p;\n\npublic class Owner {\n    public String name() { return \"\"; }\n}\n"
    ),
}


def test_an_enhanced_for_variable_is_typed_in_the_loop_body(tmp_path):
    store = _build(tmp_path, {
        **PETS,
        "src/p/Kennel.java": (
            "package p;\n\n"
            "import java.util.List;\n\n"
            "public class Kennel {\n"
            "    private Owner pet;\n"
            "    void run(List<Pet> pets, String[] words) {\n"
            "        for (Pet pet : pets) {\n"
            "            pet.name();\n"
            "        }\n"
            "        pet.name();\n"
            "        for (String pet : words) {\n"
            "            pet.name();\n"
            "        }\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        calls = _calls(store, "Kennel.java")
    finally:
        store.close()

    assert calls[(9, "name")]["short"] == "Pet.java::Pet.name"
    # After the loop the name is the field again.
    assert calls[(11, "name")]["short"] == "Owner.java::Owner.name"
    # A loop variable of a type the graph does not hold still hides the field.
    assert not calls[(13, "name")]["bound"]
    assert calls[(13, "name")]["extra"].get("receiver_type") != "Owner"


# -- Return types and call chains -------------------------------------------------

FEED = """\
package p;

import java.util.List;
import java.util.Optional;

public class Feed {
    public String title() { return ""; }
    public Feed self() { return this; }
    public Optional<Feed> maybe() { return Optional.empty(); }
    public List<Feed> all() { return List.of(); }
    public <T> T any() { return null; }
    public Feed[] many() { return null; }
    public static Builder builder() { return new Builder(); }

    public static class Builder {
        public Builder title(String title) { return this; }
        public Builder title(int number) { return this; }
        public Feed build() { return new Feed(); }
    }
}
"""

FEEDS = """\
package p;

public class Feeds {
    public Feed latest() { return new Feed(); }
    public void none() { }
}
"""


def test_java_methods_store_their_declared_return_type(tmp_path):
    store = _build(tmp_path, {"src/p/Feed.java": FEED, "src/p/Feeds.java": FEEDS})
    try:
        returns = {
            (row["parent_name"], row["name"], row["params"]): row["return_type"]
            for row in store._conn.execute(
                "SELECT name, parent_name, params, return_type FROM nodes "
                "WHERE kind = 'Function' AND language = 'java'"
            )
        }
    finally:
        store.close()

    assert returns[("Feed", "title", "()")] == "String"
    assert returns[("Feed", "maybe", "()")] == "Optional<Feed>"
    assert returns[("Feed", "many", "()")] == "Feed[]"
    assert returns[("Feed", "builder", "()")] == "Builder"
    assert returns[("Feed.Builder", "build", "()")] == "Feed"
    assert returns[("Feeds", "none", "()")] is None


def test_returned_class_reads_only_a_class_name() -> None:
    assert _returned_class("Feed") == "Feed"
    assert _returned_class("Page<Feed>") == "Page"
    assert _returned_class("Feed.Builder") == "Feed.Builder"
    assert _returned_class("@Nullable Feed") == "Feed"
    for not_followed in (
        None, "", "void", "int", "String", "Object", "Long", "T", "PK", "Feed[]",
        "com.acme.Feed", "var",
    ):
        assert _returned_class(not_followed) is None, not_followed


def test_a_call_on_a_call_result_binds_through_the_return_type(tmp_path):
    store = _build(tmp_path, {
        "src/p/Feed.java": FEED,
        "src/p/Feeds.java": FEEDS,
        "src/p/Reader.java": (
            "package p;\n\n"
            "public class Reader {\n"
            "    private Feeds feeds;\n"
            "    String title() { return \"mine\"; }\n"
            "    void run() {\n"
            "        feeds.latest().title();\n"
            "        feeds.latest().self().self()\n"
            "            .title();\n"
            "        feeds.latest().maybe().get();\n"
            "        feeds.latest().all().size();\n"
            "        feeds.latest().any().toString();\n"
            "        feeds.latest().many().clone();\n"
            "        feeds.latest().missing();\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        calls = _calls(store, "Reader.java")
        again = store.resolve_bare_call_targets()
    finally:
        store.close()

    first = calls[(7, "title")]
    # Not ``Reader.title``, which shares the file and the name.
    assert first["short"] == "Feed.java::Feed.title"
    assert first["extra"][CHAIN_BOUND_KEY] == "title"
    assert calls[(8, "self")]["short"] == "Feed.java::Feed.self"
    # ``Optional<Feed>``, ``List<Feed>``, a type variable and an array say
    # nothing about a class of the repository, and ``missing`` is not declared.
    for key in ((10, "get"), (11, "size"), (12, "toString"), (13, "clone"), (14, "missing")):
        assert not calls[key]["bound"], key
        assert CHAIN_BOUND_KEY not in calls[key]["extra"], key
    # A second pass over a settled graph changes nothing.
    assert again == 0


def test_a_hand_written_builder_chain_binds_each_link(tmp_path):
    store = _build(tmp_path, {
        "src/p/Feed.java": FEED,
        "src/p/Maker.java": (
            "package p;\n\n"
            "public class Maker {\n"
            "    Feed one() {\n"
            "        return Feed.builder().title(\"a\").build();\n"
            "    }\n"
            "    Feed two(Object unknown) {\n"
            "        return new Feed.Builder().title(7)\n"
            "            .build();\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        rows = store._conn.execute(
            "SELECT e.line, e.target_qualified, n.params FROM edges e "
            "JOIN nodes n ON n.qualified_name = e.target_qualified "
            "WHERE e.kind = 'CALLS' AND e.file_path LIKE '%Maker.java' "
            "ORDER BY e.line, e.id"
        ).fetchall()
    finally:
        store.close()

    bound = {
        (row["line"], row["target_qualified"].rsplit("::", 1)[-1].split(":S")[0], row["params"])
        for row in rows
    }
    assert (5, "Feed.builder", "()") in bound
    assert (5, "Feed.Builder.title", "(String title)") in bound
    assert (5, "Feed.Builder.build", "()") in bound
    assert (8, "Feed.Builder.title", "(int number)") in bound
    assert (8, "Feed.Builder.build", "()") in bound


def test_a_chain_binding_is_taken_back_when_the_return_type_goes(tmp_path):
    files = {
        "src/p/Feed.java": FEED,
        "src/p/Feeds.java": FEEDS,
        "src/p/Reader.java": (
            "package p;\n\n"
            "public class Reader {\n"
            "    void run(Feeds feeds) {\n"
            "        feeds.latest().title();\n"
            "    }\n"
            "}\n"
        ),
    }
    store = _build(tmp_path, files)
    try:
        assert _calls(store, "Reader.java")[(5, "title")]["bound"]
        store._conn.execute(
            "UPDATE nodes SET return_type = 'Object' WHERE name = 'latest'"
        )
        store._conn.commit()
        assert store.resolve_bare_call_targets() >= 1
        call = _calls(store, "Reader.java")[(5, "title")]
    finally:
        store.close()

    assert call["target"] == "title"
    assert CHAIN_BOUND_KEY not in call["extra"]


# -- A superclass written with type arguments -------------------------------------


def test_a_method_inherited_from_a_generic_superclass_binds(tmp_path):
    store = _build(tmp_path, {
        "src/base/AbstractEntity.java": (
            "package base;\n\n"
            "public abstract class AbstractEntity<PK> {\n"
            "    public PK getId() { return null; }\n"
            "}\n"
        ),
        "src/p/Permission.java": (
            "package p;\n\n"
            "import base.AbstractEntity;\n\n"
            "public class Permission extends AbstractEntity<Long> {\n"
            "}\n"
        ),
        "src/p/Admin.java": (
            "package p;\n\n"
            "public class Admin {\n"
            "    Object run(Permission permission) {\n"
            "        return permission.getId();\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        calls = _calls(store, "Admin.java")
        java_type = json.loads(store._conn.execute(
            "SELECT extra FROM edges WHERE kind = 'INHERITS'"
        ).fetchone()["extra"])["java_type"]
    finally:
        store.close()

    assert java_type == "base.AbstractEntity"
    assert calls[(5, "getId")]["short"] == "AbstractEntity.java::AbstractEntity.getId"


# -- ``import static pkg.Cls.*`` ---------------------------------------------------

HELPER = """\
package util;

public class Helper {
    public static int twice(int n) { return n * 2; }
    public static int shared() { return 0; }
}
"""


def test_a_wildcard_static_import_answers_a_bare_call_nothing_nearer_can(tmp_path):
    store = _build(tmp_path, {
        "src/util/Helper.java": HELPER,
        "src/p/Base.java": (
            "package p;\n\npublic class Base {\n    protected int shared() { return 1; }\n}\n"
        ),
        "src/p/Plain.java": (
            "package p;\n\n"
            "import static util.Helper.*;\n\n"
            "public class Plain {\n"
            "    int own() { return 3; }\n"
            "    int run() {\n"
            "        int a = twice(2);\n"
            "        int b = own();\n"
            "        int c = absent(1);\n"
            "        Runnable r = new Runnable() {\n"
            "            public void run() { shared(); }\n"
            "        };\n"
            "        return a + b + c + hashCode();\n"
            "    }\n"
            "}\n"
        ),
        "src/p/Heir.java": (
            "package p;\n\n"
            "import static util.Helper.*;\n\n"
            "public class Heir extends Base {\n"
            "    int run() {\n"
            "        return shared();\n"
            "    }\n"
            "    int more() {\n"
            "        return twice(4);\n"
            "    }\n"
            "}\n"
        ),
        "src/p/Stranger.java": (
            "package p;\n\n"
            "import static util.Helper.*;\n"
            "import org.library.Unknown;\n\n"
            "public class Stranger extends Unknown {\n"
            "    int run() {\n"
            "        return twice(4);\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        plain = _calls(store, "Plain.java")
        heir = _calls(store, "Heir.java")
        stranger = _calls(store, "Stranger.java")
    finally:
        store.close()

    assert plain[(8, "twice")]["short"] == "Helper.java::Helper.twice"
    (scope,) = plain[(8, "twice")]["extra"][STATIC_SCOPE_KEY]
    assert scope.endswith("Helper.java::Helper")
    assert plain[(9, "own")]["short"] == "Plain.java::Plain.own"
    # ``Helper`` declares no ``absent``: nothing binds.
    assert not plain[(10, "absent")]["bound"]
    # An anonymous class body may inherit the name; ``hashCode`` every class has.
    assert plain[(12, "shared")]["short"] != "Helper.java::Helper.shared"
    assert plain[(14, "hashCode")]["short"] != "Helper.java::Helper.hashCode"
    # ``Heir`` inherits ``shared`` from ``Base``, which hides the static import.
    assert heir[(7, "shared")]["short"] == "Base.java::Base.shared"
    # ``Base`` is known all the way up and has no ``twice``.
    assert heir[(10, "twice")]["short"] == "Helper.java::Helper.twice"
    # A parent outside the graph may declare ``twice`` itself.
    assert not stranger[(8, "twice")]["bound"]


def test_two_wildcard_static_imports_bind_only_a_name_one_of_them_has(tmp_path):
    store = _build(tmp_path, {
        "src/util/Helper.java": HELPER,
        "src/util/Other.java": (
            "package util;\n\npublic class Other {\n"
            "    public static int twice(int n) { return n; }\n"
            "    public static int thrice(int n) { return n; }\n}\n"
        ),
        "src/p/Plain.java": (
            "package p;\n\n"
            "import static util.Helper.*;\n"
            "import static util.Other.*;\n\n"
            "public class Plain {\n"
            "    int run() {\n"
            "        return twice(2)\n"
            "            + thrice(3);\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        calls = _calls(store, "Plain.java")
    finally:
        store.close()

    assert not calls[(8, "twice")]["bound"]
    assert calls[(9, "thrice")]["short"] == "Other.java::Other.thrice"
