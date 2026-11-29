"""What a Java lambda parameter's type can be read from, and what it binds.

Round 17 (package R3). ``pets.forEach(pet -> pet.feed())`` calls ``Pet.feed``
when ``pets`` is declared ``List<Pet>``: the collection's element is what the
lambda receives. Only the calls whose functional interface takes the element
itself count (``forEach``/``removeIf`` on a collection; ``map``, ``filter``,
``anyMatch`` and ``forEach`` after ``stream()``; ``map``, ``ifPresent`` and
``filter`` on an ``Optional``). Anything else leaves the parameter as it was.
"""

from __future__ import annotations

import json
from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.tools.build import build_or_update_graph

PET = """\
package p;

public class Pet {
    public String name() { return ""; }
    public boolean hungry() { return true; }
    public void feed() { }
    public Owner owner() { return null; }
}
"""

OWNER = """\
package p;

public class Owner {
    public String name() { return ""; }
    public void feed() { }
}
"""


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
        found[(row["line"], name)] = {
            "short": target.rsplit("/", 1)[-1],
            "bound": store._conn.execute(
                "SELECT 1 FROM nodes WHERE qualified_name = ?", (target,),
            ).fetchone() is not None,
            "extra": json.loads(row["extra"] or "{}"),
        }
    return found


def _shop(body: str, fields: str = "") -> str:
    lines = [
        "package p;",
        "",
        "import java.util.List;",
        "import java.util.Map;",
        "import java.util.Optional;",
        "import java.util.Set;",
        "",
        "public class Shop {",
        f"    {fields}",
        "    void run(List<Pet> pets, Set<Owner> owners, Optional<Pet> best,",
        "             Map<String, Pet> byName, List<? extends Pet> some) {",
    ]
    lines += [f"        {line}" for line in body.strip().splitlines()]
    lines += ["    }", "}", ""]
    return "\n".join(lines)


FIRST = 12  # line of the first body statement in ``_shop``


def _shop_calls(tmp_path, body: str, fields: str = "") -> dict[tuple[int, str], dict]:
    store = _build(tmp_path, {
        "src/p/Pet.java": PET,
        "src/p/Owner.java": OWNER,
        "src/p/Shop.java": _shop(body, fields),
    })
    try:
        return _calls(store, "Shop.java")
    finally:
        store.close()


def test_a_collection_hands_its_element_to_for_each_and_remove_if(tmp_path):
    calls = _shop_calls(tmp_path, """
pets.forEach(pet -> pet.feed());
pets.removeIf(pet -> pet.hungry());
owners.forEach((owner) -> owner.feed());
""")
    assert calls[(FIRST, "feed")]["short"] == "Pet.java::Pet.feed"
    assert calls[(FIRST, "feed")]["extra"]["receiver_type"] == "Pet"
    assert calls[(FIRST + 1, "hungry")]["short"] == "Pet.java::Pet.hungry"
    assert calls[(FIRST + 2, "feed")]["short"] == "Owner.java::Owner.feed"


def test_a_stream_keeps_the_element_through_filter_until_map(tmp_path):
    calls = _shop_calls(tmp_path, """
pets.stream().map(pet -> pet.name());
pets.stream().filter(pet -> pet.hungry()).forEach(pet -> pet.feed());
boolean any = pets.stream().anyMatch(pet -> pet.hungry());
pets.stream().map(pet -> pet.owner()).forEach(o -> o.feed());
pets.stream().sorted().forEach(pet -> pet.feed());
""")
    assert calls[(FIRST, "name")]["short"] == "Pet.java::Pet.name"
    assert calls[(FIRST + 1, "hungry")]["short"] == "Pet.java::Pet.hungry"
    assert calls[(FIRST + 1, "feed")]["short"] == "Pet.java::Pet.feed"
    assert calls[(FIRST + 2, "hungry")]["short"] == "Pet.java::Pet.hungry"
    # After ``map`` the stream holds something else: ``o`` is not a ``Pet``.
    assert calls[(FIRST + 3, "owner")]["short"] == "Pet.java::Pet.owner"
    assert "receiver_type" not in calls[(FIRST + 3, "feed")]["extra"]
    # ``sorted`` is not one of the steps read: nothing is claimed after it.
    assert "receiver_type" not in calls[(FIRST + 4, "feed")]["extra"]


def test_an_optional_hands_its_value_to_map_if_present_and_filter(tmp_path):
    calls = _shop_calls(tmp_path, """
best.ifPresent(pet -> pet.feed());
best.map(pet -> pet.name());
best.filter(pet -> pet.hungry()).ifPresent(pet -> pet.feed());
best.orElseGet(() -> null);
""")
    assert calls[(FIRST, "feed")]["short"] == "Pet.java::Pet.feed"
    assert calls[(FIRST + 1, "name")]["short"] == "Pet.java::Pet.name"
    assert calls[(FIRST + 2, "hungry")]["short"] == "Pet.java::Pet.hungry"
    assert calls[(FIRST + 2, "feed")]["short"] == "Pet.java::Pet.feed"


def test_other_operations_and_containers_type_nothing(tmp_path):
    calls = _shop_calls(tmp_path, """
byName.forEach((name, pet) -> pet.feed());
pets.sort((a, b) -> a.name().compareTo(b.name()));
some.forEach(pet -> pet.feed());
pets.stream().reduce((a, b) -> a).ifPresent(pet -> pet.feed());
byName.values().forEach(pet -> pet.feed());
pets.forEach(this::log, pet -> pet.feed());
""")
    for line, name in (
        (FIRST, "feed"), (FIRST + 1, "name"), (FIRST + 2, "feed"), (FIRST + 3, "feed"),
        (FIRST + 4, "feed"), (FIRST + 5, "feed"),
    ):
        assert "receiver_type" not in calls[(line, name)]["extra"], (line, name)
        assert not calls[(line, name)]["bound"], (line, name)


def test_a_proven_element_type_outranks_a_field_of_the_same_name(tmp_path):
    calls = _shop_calls(tmp_path, """
pets.forEach(owner -> owner.feed());
owner.feed();
""", fields="private Owner owner;")
    # ``owner`` in the lambda is a ``Pet``, whatever the field is.
    assert calls[(FIRST, "feed")]["short"] == "Pet.java::Pet.feed"
    assert calls[(FIRST + 1, "feed")]["short"] == "Owner.java::Owner.feed"


def test_a_redeclared_name_forgets_the_outer_collection(tmp_path):
    calls = _shop_calls(tmp_path, """
{
    var pets2 = owners;
    Object owners2 = pets;
}
for (List<Owner> pets3 : List.of(List.of(new Owner()))) {
    pets3.forEach(owner -> owner.feed());
}
for (Object pets : owners) {
    pets.forEach(pet -> pet.feed());
}
""")
    assert calls[(FIRST + 5, "feed")]["extra"].get("receiver_type") is None
    # The loop variable ``pets`` is an ``Object`` here, not the parameter.
    assert "receiver_type" not in calls[(FIRST + 8, "feed")]["extra"]
    assert not calls[(FIRST + 8, "feed")]["bound"]


def test_a_repository_class_named_like_a_collection_types_nothing(tmp_path):
    store = _build(tmp_path, {
        "src/p/Pet.java": PET,
        "src/p/List.java": (
            "package p;\n\n"
            "public class List<T> {\n"
            "    public void forEach(java.util.function.Consumer<String> each) { }\n"
            "}\n"
        ),
        "src/p/Shop.java": (
            "package p;\n\n"
            "public class Shop {\n"
            "    void run(List<Pet> pets) {\n"
            "        pets.forEach(pet -> pet.feed());\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        calls = _calls(store, "Shop.java")
    finally:
        store.close()
    assert "receiver_type" not in calls[(5, "feed")]["extra"]
    assert not calls[(5, "feed")]["bound"]
