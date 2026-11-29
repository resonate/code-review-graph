"""INHERITS edges: Java interface supertypes, and targets that name a class node.

``interface A extends B, C`` wrote no INHERITS edge, so a call on an ``A``
receiver never reached a method ``B`` declares. Every Java and Scala INHERITS
target was also the bare name from the source, so ``inheritors_of`` on the
class node, impact analysis and the dead-code reason for interface methods
found no subtype.

Each test here also pins a way a binder can invent a target: a JDK type with an
owned namesake, two owned namesakes, a Scala companion object, and an update
that changes the answer.
"""

from __future__ import annotations

import json
from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.inherits_binder import SPELLED_KEY, bind_inherits_targets
from code_review_graph.java_interface_resolver import resolve_java_interface_calls
from code_review_graph.refactor import dead_code_reasons
from code_review_graph.tools import query_graph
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


def _inherits(store: GraphStore) -> dict[tuple[str, str], dict]:
    """(child symbol, target with the root cut off) -> extra."""
    rows = store._conn.execute(
        "SELECT source_qualified, target_qualified, extra FROM edges "
        "WHERE kind = 'INHERITS' ORDER BY id",
    ).fetchall()
    return {
        (row[0].rsplit("::", 1)[-1], row[1].rsplit("/", 1)[-1]): json.loads(row[2] or "{}")
        for row in rows
    }


def _call_targets(store: GraphStore, caller: str) -> dict[str, dict]:
    rows = store._conn.execute(
        "SELECT target_qualified, extra FROM edges WHERE kind = 'CALLS' "
        "AND source_qualified LIKE ? ORDER BY id", (f"%::{caller}",),
    ).fetchall()
    return {row[0].rsplit("::", 1)[-1]: json.loads(row[1] or "{}") for row in rows}


# -- Java: ``interface A extends B, C`` ------------------------------------

JAVA_INTERFACES = {
    "src/api/Readable.java": (
        "package api;\n\n"
        "public interface Readable {\n"
        "    String read();\n"
        "}\n"
    ),
    "src/api/Closable.java": (
        "package api;\n\n"
        "public interface Closable {\n"
        "    void shut();\n"
        "}\n"
    ),
    "src/api/Channel.java": (
        "package api;\n\n"
        "public interface Channel<T> extends Readable, Closable {\n"
        "    void open();\n"
        "}\n"
    ),
    "src/app/Pump.java": (
        "package app;\n\n"
        "import api.Channel;\n\n"
        "public class Pump {\n"
        "    public String drain(Channel<String> channel) {\n"
        "        channel.open();\n"
        "        return channel.read();\n"
        "    }\n"
        "}\n"
    ),
}


def test_java_interface_extends_emits_one_edge_per_supertype(tmp_path):
    store = _build(tmp_path, JAVA_INTERFACES)
    try:
        edges = _inherits(store)
    finally:
        store.close()
    assert set(edges) == {
        ("Channel", "Readable.java::Readable"),
        ("Channel", "Closable.java::Closable"),
    }


def test_call_on_a_subinterface_reaches_the_method_its_parent_declares(tmp_path):
    store = _build(tmp_path, JAVA_INTERFACES)
    try:
        targets = _call_targets(store, "Pump.drain")
    finally:
        store.close()
    assert "Channel.open" in targets
    assert "Readable.read" in targets, targets


def test_two_parent_interfaces_declaring_the_method_do_not_bind(tmp_path):
    files = dict(JAVA_INTERFACES)
    files["src/api/Closable.java"] = (
        "package api;\n\n"
        "public interface Closable {\n"
        "    void shut();\n"
        "    String read();\n"
        "}\n"
    )
    store = _build(tmp_path, files)
    try:
        targets = _call_targets(store, "Pump.drain")
    finally:
        store.close()
    assert "Readable.read" not in targets and "Closable.read" not in targets, targets


SINK = {
    "src/shop/Sink.java": (
        "package shop;\n\n"
        "public interface Sink {\n"
        "    void emit(String event);\n"
        "}\n"
    ),
    "src/shop/FileSink.java": (
        "package shop;\n\n"
        "public class FileSink implements Sink {\n"
        "    public void emit(String event) {}\n"
        "}\n"
    ),
    "src/shop/Checkout.java": (
        "package shop;\n\n"
        "public class Checkout {\n"
        "    private final Sink sink;\n"
        "    public Checkout(Sink sink) { this.sink = sink; }\n"
        "    public void done() { sink.emit(\"done\"); }\n"
        "}\n"
    ),
}
BUFFERED = (
    "package shop;\n\n"
    "public interface BufferedSink extends Sink {\n"
    "    void flush();\n"
    "}\n"
)


def test_a_subinterface_without_implementors_is_not_a_second_implementation(tmp_path):
    store = _build(tmp_path, {**SINK, "src/shop/BufferedSink.java": BUFFERED})
    try:
        targets = _call_targets(store, "Checkout.done")
    finally:
        store.close()
    assert targets["FileSink.emit"]["via"] == "interface"


def test_an_implementor_of_a_subinterface_is_a_second_implementation(tmp_path):
    store = _build(tmp_path, {
        **SINK,
        "src/shop/BufferedSink.java": BUFFERED,
        "src/shop/MemorySink.java": (
            "package shop;\n\n"
            "public class MemorySink implements BufferedSink {\n"
            "    public void emit(String event) {}\n"
            "    public void flush() {}\n"
            "}\n"
        ),
    })
    try:
        resolve_java_interface_calls(store)
        targets = _call_targets(store, "Checkout.done")
    finally:
        store.close()
    assert "Sink.emit" in targets
    assert "FileSink.emit" not in targets and "MemorySink.emit" not in targets, targets


def test_spring_injection_still_finds_the_one_bean_beside_a_subinterface(tmp_path):
    store = _build(tmp_path, {
        "src/main/java/app/Publisher.java": (
            "package app;\n"
            "import lombok.RequiredArgsConstructor;\n"
            "@RequiredArgsConstructor\n"
            "public class Publisher {\n"
            "    private final Sink sink;\n"
            "    public void publish(String event) { sink.emit(event); }\n"
            "}\n"
        ),
        "src/main/java/app/Sink.java": (
            "package app;\n"
            "public interface Sink { void emit(String event); }\n"
        ),
        "src/main/java/app/BufferedSink.java": (
            "package app;\n"
            "public interface BufferedSink extends Sink { void flush(); }\n"
        ),
        "src/main/java/app/RecordingSink.java": (
            "package app;\n"
            "public class RecordingSink implements Sink {\n"
            "    public void emit(String event) { }\n"
            "}\n"
        ),
    })
    try:
        targets = _call_targets(store, "Publisher.publish")
    finally:
        store.close()
    assert "RecordingSink.emit" in targets, targets


# -- Java: targets name the class node --------------------------------------

JAVA_TYPES = {
    "src/model/Base.java": (
        "package model;\n\n"
        "public class Base {\n"
        "    public String id() { return \"\"; }\n"
        "}\n"
    ),
    "src/model/Marker.java": (
        "package model;\n\n"
        "public interface Marker {\n"
        "    void mark();\n"
        "}\n"
    ),
    "src/app/Leaf.java": (
        "package app;\n\n"
        "import model.Base;\n"
        "import model.Marker;\n\n"
        "public class Leaf extends Base implements Marker, java.io.Closeable, Runnable {\n"
        "    public void mark() {}\n"
        "    public void run() {}\n"
        "    public void close() {}\n"
        "}\n"
    ),
    "src/app/Twig.java": (
        "package app;\n\n"
        "public class Twig extends Leaf {\n"
        "}\n"
    ),
}


def test_java_targets_bind_through_an_import_and_the_same_package(tmp_path):
    store = _build(tmp_path, JAVA_TYPES)
    try:
        edges = _inherits(store)
    finally:
        store.close()
    assert edges[("Leaf", "Base.java::Base")][SPELLED_KEY] == "Base"
    assert edges[("Leaf", "Base.java::Base")]["java_type"] == "model.Base"
    assert edges[("Leaf", "Marker.java::Marker")][SPELLED_KEY] == "Marker"
    assert edges[("Twig", "Leaf.java::Leaf")][SPELLED_KEY] == "Leaf"
    # A JDK type stays the name the source wrote.
    assert SPELLED_KEY not in edges[("Leaf", "Runnable")]


def test_a_jdk_type_with_an_owned_namesake_stays_bare(tmp_path):
    store = _build(tmp_path, {
        "src/util/Serializable.java": (
            "package util;\n\n"
            "public interface Serializable {\n"
            "    byte[] bytes();\n"
            "}\n"
        ),
        "src/app/Event.java": (
            "package app;\n\n"
            "import java.io.Serializable;\n\n"
            "public class Event implements Serializable {\n"
            "}\n"
        ),
        "src/app/Order.java": (
            "package app;\n\n"
            "public class Order implements Comparable<Order> {\n"
            "    public int compareTo(Order other) { return 0; }\n"
            "}\n"
        ),
    })
    try:
        edges = _inherits(store)
    finally:
        store.close()
    assert set(edges) == {("Event", "Serializable"), ("Order", "Comparable<Order>")}
    assert all(SPELLED_KEY not in extra for extra in edges.values())


def test_two_owned_namesakes_bind_only_where_the_file_says_which(tmp_path):
    store = _build(tmp_path, {
        "src/one/Handler.java": "package one;\n\npublic class Handler {}\n",
        "src/two/Handler.java": "package two;\n\npublic class Handler {}\n",
        "src/app/Named.java": (
            "package app;\n\n"
            "import two.Handler;\n\n"
            "public class Named extends Handler {}\n"
        ),
        "src/app/Starred.java": (
            "package app;\n\n"
            "import one.*;\n"
            "import two.*;\n\n"
            "public class Starred extends Handler {}\n"
        ),
    })
    root = tmp_path.resolve()
    try:
        rows = {
            row[0].rsplit("::", 1)[-1]: row[1] for row in store._conn.execute(
                "SELECT source_qualified, target_qualified FROM edges WHERE kind = 'INHERITS'",
            )
        }
    finally:
        store.close()
    assert rows["Named"] == f"{root}/src/two/Handler.java::Handler"
    assert rows["Starred"] == "Handler"


def test_inheritors_of_and_the_interface_method_reason_see_the_bound_edge(tmp_path):
    store = _build(tmp_path, JAVA_TYPES)
    root = tmp_path.resolve()
    marker = f"{root}/src/model/Marker.java::Marker"
    try:
        reasons = dead_code_reasons(store, [{
            "qualified_name": f"{marker}.mark", "kind": "Function", "name": "mark",
            "file_path": f"{root}/src/model/Marker.java",
        }])
    finally:
        store.close()
    assert reasons == ["interface_method_declaration_check_implementation"]

    result = query_graph(pattern="inheritors_of", target=marker, repo_root=str(root))
    names = [row["name"] for row in result["results"]]
    assert names == ["Leaf"], result
    assert "inferred_by" not in result["results"][0]


def test_binding_again_changes_nothing_and_follows_the_graph(tmp_path):
    store = _build(tmp_path, JAVA_TYPES)
    root = tmp_path.resolve()
    try:
        before = _inherits(store)
        assert bind_inherits_targets(store)["changed"] == 0
        assert _inherits(store) == before

        # The parent goes away: the edge names it as the source wrote it again.
        store.remove_file_data(f"{root}/src/model/Base.java")
        store.commit()
        assert bind_inherits_targets(store)["changed"] == 1
        edges = _inherits(store)
        assert SPELLED_KEY not in edges[("Leaf", "Base")]
        assert edges[("Leaf", "Base")]["java_type"] == "model.Base"
    finally:
        store.close()


def test_an_update_binds_as_a_full_build_does(tmp_path):
    store = _build(tmp_path, JAVA_TYPES)
    store.close()
    root = tmp_path.resolve()
    leaf = root / "src/app/Leaf.java"
    leaf.write_text(
        leaf.read_text(encoding="utf-8").replace(
            "public void mark() {}", "public void mark() { run(); }",
        ),
        encoding="utf-8",
    )
    result = build_or_update_graph(
        full_rebuild=False, repo_root=str(root), base="HEAD",
    )
    assert result["status"] == "ok", result
    store = GraphStore(get_db_path(root))
    try:
        updated = _inherits(store)
    finally:
        store.close()
    result = build_or_update_graph(full_rebuild=True, repo_root=str(root))
    assert result["status"] == "ok", result
    store = GraphStore(get_db_path(root))
    try:
        rebuilt = _inherits(store)
    finally:
        store.close()
    assert updated == rebuilt
    assert ("Leaf", "Base.java::Base") in updated


# -- Scala -------------------------------------------------------------------

SCALA_TYPES = {
    "src/main/scala/pipe/Stage.scala": (
        "package pipe\n\n"
        "trait Stage {\n"
        "  def run(): Unit\n"
        "}\n\n"
        "object Stage {\n"
        "  def empty: Int = 0\n"
        "}\n"
    ),
    "src/main/scala/pipe/Load.scala": (
        "package pipe\n\n"
        "class Load extends Stage with Serializable {\n"
        "  def run(): Unit = ()\n"
        "}\n"
    ),
    "src/main/scala/jobs/Export.scala": (
        "package jobs\n\n"
        "import pipe.Stage\n\n"
        "class Export extends Stage {\n"
        "  def run(): Unit = ()\n"
        "}\n"
    ),
    "src/main/scala/other/Orphan.scala": (
        "package other\n\n"
        "class Orphan extends Stage {\n"
        "  def run(): Unit = ()\n"
        "}\n"
    ),
}


def test_scala_targets_bind_by_package_and_import_never_by_name_alone(tmp_path):
    store = _build(tmp_path, SCALA_TYPES)
    root = tmp_path.resolve()
    trait = f"{root}/src/main/scala/pipe/Stage.scala::Stage"
    try:
        rows = {
            (row[0].rsplit("::", 1)[-1], row[1]) for row in store._conn.execute(
                "SELECT source_qualified, target_qualified FROM edges WHERE kind = 'INHERITS'",
            )
        }
        kinds = {
            row[0]: json.loads(row[1] or "{}").get("scala_kind")
            for row in store._conn.execute(
                "SELECT qualified_name, extra FROM nodes WHERE kind = 'Class' AND name = 'Stage'",
            )
        }
    finally:
        store.close()
    assert kinds[trait] == "trait"
    assert ("Load", trait) in rows
    assert ("Export", trait) in rows
    assert ("Load", "Serializable") in rows
    # Another package and no import: nothing says this is ``pipe.Stage``.
    assert ("Orphan", "Stage") in rows


def test_java_member_class_parent_of_the_same_file_binds(tmp_path):
    store = _build(tmp_path, {
        "src/expr/Compiled.java": (
            "package expr;\n\n"
            "public class Compiled {\n"
            "    private abstract static class Node {\n"
            "        int weight() { return 1; }\n"
            "    }\n"
            "    private static final class AndNode extends Node implements Runnable {\n"
            "        public void run() {}\n"
            "        int total() { return this.weight(); }\n"
            "    }\n"
            "}\n"
        ),
        # A top-level namesake in another package is not the parent.
        "src/other/Node.java": "package other;\n\npublic class Node {}\n",
    })
    try:
        edges = _inherits(store)
        targets = _call_targets(store, "Compiled.AndNode.total")
    finally:
        store.close()
    assert edges[("Compiled.AndNode", "Compiled.java::Compiled.Node")][SPELLED_KEY] == "Node"
    assert SPELLED_KEY not in edges[("Compiled.AndNode", "Runnable")]
    assert "Compiled.Node.weight" in targets, targets


def test_java_generic_supertype_is_found_through_its_import(tmp_path):
    store = _build(tmp_path, {
        "src/model/Entity.java": (
            "package model;\n\n"
            "public abstract class Entity<K> {\n"
            "    public K getId() { return null; }\n"
            "}\n"
        ),
        "src/shop/Order.java": (
            "package shop;\n\n"
            "import model.Entity;\n\n"
            "public class Order extends Entity<Long> {\n"
            "}\n"
        ),
        "src/shop/Till.java": (
            "package shop;\n\n"
            "public class Till {\n"
            "    public Long ring(Order order) { return order.getId(); }\n"
            "}\n"
        ),
    })
    try:
        edges = _inherits(store)
        targets = _call_targets(store, "Till.ring")
    finally:
        store.close()
    extra = edges[("Order", "Entity.java::Entity")]
    assert extra["java_type"] == "model.Entity"
    assert extra[SPELLED_KEY] == "Entity<Long>"
    assert "Entity.getId" in targets, targets
