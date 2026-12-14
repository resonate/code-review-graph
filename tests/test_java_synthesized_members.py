"""Members the Java compiler writes are nodes, and calls to them bind.

Round 16 (package J1). Lombok accessors and builders, record component accessors and an
enum's ``values()`` / ``valueOf()`` have no source line of their own, so a call to one had
no node to bind to. Each is now a ``Function`` node marked ``extra.synthesized``; the tests
pin which members exist, which do not, and that only the right calls reach them.
"""

from __future__ import annotations

import json
from pathlib import Path

from code_review_graph.analysis import _class_members, data_type_label, find_knowledge_gaps
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.refactor import find_dead_code
from code_review_graph.tools.build import build_or_update_graph

SRC = "src/main/java/shop/"

ACCOUNT = """\
package shop;

import lombok.Builder;
import lombok.Data;

@Data
@Builder(toBuilder = true)
public class Account {
    private String name;
    private boolean active;
    private boolean isOpen;
    private final int size = 3;
    private static int count;

    public String getName() {
        return name;
    }
}
"""

POINT = """\
package shop;

public record Point(int x, int y) {
    public int y() {
        return y;
    }
}
"""

COLOR = """\
package shop;

import lombok.Getter;

@Getter
public enum Color {
    RED("r");

    private final String code;

    Color(String code) {
        this.code = code;
    }
}
"""

# Spring's ``@Value`` is not Lombok's: no accessor.
SETTINGS = """\
package shop;

import org.springframework.beans.factory.annotation.Value;

@Value
public class Settings {
    private String key;
}
"""

FLUENT = """\
package shop;

import lombok.Data;
import lombok.experimental.Accessors;

@Data
@Accessors(fluent = true)
public class Fluent {
    private String key;
}
"""

PARTIAL = """\
package shop;

import lombok.AccessLevel;
import lombok.Getter;
import lombok.Setter;
import lombok.Value;

@Value
public class Partial {
    String shown;
    @Getter(AccessLevel.NONE) String hidden;
    @Setter @lombok.experimental.NonFinal String loose;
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


def _synthesized(store: GraphStore) -> dict[str, dict]:
    """``Class.member`` -> row, for every synthesized node."""
    rows = store._conn.execute(
        "SELECT kind, qualified_name, params, return_type, line_start, extra FROM nodes "
        "WHERE extra LIKE '%\"synthesized\"%'"
    ).fetchall()
    return {
        row["qualified_name"].split("::")[-1]: {
            "kind": row["kind"], "params": row["params"], "returns": row["return_type"],
            "line": row["line_start"], "extra": json.loads(row["extra"]),
        }
        for row in rows
    }


def _calls(store: GraphStore, source: str) -> dict[tuple[int, str], str]:
    """``(line, called name)`` -> target (``Class.member`` when bound, the bare name if not)."""
    rows = store._conn.execute(
        "SELECT target_qualified, line FROM edges WHERE kind = 'CALLS' "
        "AND source_qualified LIKE ?",
        (f"%::{source}",),
    ).fetchall()
    found: dict[tuple[int, str], str] = {}
    for row in rows:
        target = row["target_qualified"].split("::")[-1]
        found[(row["line"], target.rsplit(".", 1)[-1])] = target
    return found


def test_lombok_accessors_follow_the_fields_the_class_declares(tmp_path):
    store = _build(tmp_path, {SRC + "Account.java": ACCOUNT})
    try:
        found = _synthesized(store)
    finally:
        store.close()

    accessors = {name for name in found if name.count(".") == 1}
    assert accessors == {
        "Account.setName", "Account.isActive", "Account.setActive",
        "Account.isOpen", "Account.setOpen", "Account.getSize",
        "Account.builder", "Account.toBuilder", "Account.AccountBuilder",
    }
    # ``getName`` is written in the source: no second node. A final field has no setter and
    # a static field has neither.
    assert found["Account.setName"]["params"] == "(String name)"
    assert found["Account.getSize"]["returns"] == "int"
    assert found["Account.setName"]["extra"]["synthesized"] == "lombok"
    assert found["Account.setName"]["line"] == 9


def test_lombok_builder_has_one_method_per_field_and_build(tmp_path):
    store = _build(tmp_path, {SRC + "Account.java": ACCOUNT})
    try:
        found = _synthesized(store)
    finally:
        store.close()

    assert found["Account.AccountBuilder"]["kind"] == "Class"
    builder = {name for name in found if name.startswith("Account.AccountBuilder.")}
    # ``size`` is final and initialised, ``count`` is static: neither is a builder method.
    assert builder == {
        "Account.AccountBuilder.name", "Account.AccountBuilder.active",
        "Account.AccountBuilder.isOpen", "Account.AccountBuilder.build",
    }
    assert found["Account.builder"]["extra"]["java_returns"] == "Account.AccountBuilder"
    assert found["Account.AccountBuilder.build"]["extra"]["java_returns"] == "Account"


def test_builder_options_rename_the_members(tmp_path):
    source = ACCOUNT.replace(
        "@Builder(toBuilder = true)",
        '@Builder(builderClassName = "Maker", builderMethodName = "make", '
        'buildMethodName = "done", setterPrefix = "with")',
    )
    store = _build(tmp_path, {SRC + "Account.java": source})
    try:
        found = _synthesized(store)
    finally:
        store.close()

    assert "Account.make" in found and "Account.builder" not in found
    assert "Account.toBuilder" not in found
    assert {name for name in found if name.startswith("Account.Maker.")} == {
        "Account.Maker.withName", "Account.Maker.withActive",
        "Account.Maker.withIsOpen", "Account.Maker.done",
    }


def test_a_written_builder_class_keeps_its_own_methods(tmp_path):
    source = ACCOUNT.replace(
        "    public String getName() {",
        "    public static class AccountBuilder {\n"
        "        public AccountBuilder name(String name) { return this; }\n"
        "    }\n\n"
        "    public String getName() {",
    )
    store = _build(tmp_path, {SRC + "Account.java": source})
    try:
        found = _synthesized(store)
        classes = store._conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE kind = 'Class' AND name = 'AccountBuilder'"
        ).fetchone()[0]
    finally:
        store.close()

    assert classes == 1 and "Account.AccountBuilder" not in found
    assert "Account.AccountBuilder.name" not in found
    assert "Account.AccountBuilder.active" in found


def test_a_constructor_builder_takes_the_constructor_parameters(tmp_path):
    source = """\
package shop;

import lombok.Builder;

public class Parcel {
    private String id;
    private int weight;
    private String note;

    @Builder
    public Parcel(String id, int weight) {
        this.id = id;
        this.weight = weight;
    }
}
"""
    store = _build(tmp_path, {SRC + "Parcel.java": source})
    try:
        found = _synthesized(store)
    finally:
        store.close()

    assert {name for name in found if name.startswith("Parcel.ParcelBuilder.")} == {
        "Parcel.ParcelBuilder.id", "Parcel.ParcelBuilder.weight", "Parcel.ParcelBuilder.build",
    }


def test_record_components_and_enum_statics(tmp_path):
    store = _build(tmp_path, {SRC + "Point.java": POINT, SRC + "Color.java": COLOR})
    try:
        found = _synthesized(store)
    finally:
        store.close()

    # ``y()`` is written in the record, so only ``x()`` is synthesized.
    assert found["Point.x"]["extra"]["synthesized"] == "record"
    assert "Point.y" not in found
    assert found["Color.values"]["extra"] == {"synthesized": "enum", "java_static": True}
    assert found["Color.valueOf"]["params"] == "(String name)"
    assert found["Color.getCode"]["extra"]["synthesized"] == "lombok"


def test_annotations_that_are_not_lomboks_or_rename_accessors_add_nothing(tmp_path):
    store = _build(tmp_path, {
        SRC + "Settings.java": SETTINGS, SRC + "Fluent.java": FLUENT,
        SRC + "Partial.java": PARTIAL,
    })
    try:
        found = _synthesized(store)
    finally:
        store.close()

    assert not [name for name in found if name.startswith(("Settings.", "Fluent."))]
    # ``@Value`` gives getters only; ``AccessLevel.NONE`` removes one; a field ``@Setter``
    # adds one.
    assert set(found) == {
        "Partial.getShown", "Partial.getLoose", "Partial.setLoose",
    }


USE = """\
package shop;

import java.util.List;
import java.util.Map;

public class Use {
    String run(Account account, Point point, Map.Entry<String, String> entry, Settings s) {
        account.setName("x");
        account.isActive();
        point.x();
        Color.valueOf("RED");
        entry.getKey();
        s.getKey();
        Account built = Account.builder().name("n").active(true).build();
        Account.AccountBuilder maker = Account.builder();
        maker.name("z");
        Other.builder().name("n").build();
        return built.getName();
    }
}
"""

# ``Entry`` is an owned class with a Lombok ``getKey``: ``Map.Entry`` is not it.
ENTRY = """\
package shop;

import lombok.Data;

@Data
public class Entry {
    private String key;
}
"""

# A hand-written builder: its chain is not a Lombok chain.
OTHER = """\
package shop;

public class Other {
    public static Maker builder() {
        return new Maker();
    }

    public static class Maker {
        public Maker name(String name) {
            return this;
        }

        public Other build() {
            return new Other();
        }
    }
}
"""


def test_calls_bind_to_synthesized_members_through_the_receiver_type(tmp_path):
    store = _build(tmp_path, {
        SRC + "Account.java": ACCOUNT, SRC + "Point.java": POINT, SRC + "Color.java": COLOR,
        SRC + "Settings.java": SETTINGS, SRC + "Entry.java": ENTRY, SRC + "Other.java": OTHER,
        SRC + "Use.java": USE,
    })
    try:
        calls = _calls(store, "Use.run")
        chain = store._conn.execute(
            "SELECT extra FROM edges WHERE kind = 'CALLS' AND target_qualified LIKE ?",
            ("%::Account.AccountBuilder.active",),
        ).fetchone()
    finally:
        store.close()

    assert calls[(8, "setName")] == "Account.setName"
    assert calls[(9, "isActive")] == "Account.isActive"
    assert calls[(10, "x")] == "Point.x"
    assert calls[(11, "valueOf")] == "Color.valueOf"
    # ``Map.Entry`` is not the owned ``Entry``, and ``Settings`` has no accessor.
    assert calls[(12, "getKey")] == "getKey"
    assert calls[(13, "getKey")] == "getKey"
    # The builder chain: each step is a method of the builder class.
    assert calls[(14, "builder")] == "Account.builder"
    assert calls[(14, "name")] == "Account.AccountBuilder.name"
    assert calls[(14, "active")] == "Account.AccountBuilder.active"
    assert calls[(14, "build")] == "Account.AccountBuilder.build"
    assert calls[(16, "name")] == "Account.AccountBuilder.name"
    assert calls[(18, "getName")] == "Account.getName"
    extra = json.loads(chain["extra"])
    assert extra["java_chain"] == ["Account", "builder", "name"]
    assert extra["receiver_resolution"] == "builder_chain"
    # A chain through a written builder is not walked by this pass.
    assert calls[(17, "name")] != "Account.AccountBuilder.name"
    assert calls[(17, "build")] != "Account.AccountBuilder.build"


def test_a_subclass_reaches_an_inherited_accessor(tmp_path):
    base = """\
package shop;

import lombok.Getter;

@Getter
public class Base {
    private long id;
}
"""
    child = "package shop;\n\npublic class Child extends Base {\n}\n"
    use = """\
package shop;

public class Reader {
    long read(Child child) {
        return child.getId();
    }
}
"""
    store = _build(tmp_path, {
        SRC + "Base.java": base, SRC + "Child.java": child, SRC + "Reader.java": use,
    })
    try:
        calls = _calls(store, "Reader.read")
    finally:
        store.close()

    assert calls[(5, "getId")] == "Base.getId"


def test_synthesized_members_are_not_dead_code(tmp_path):
    store = _build(tmp_path, {
        SRC + "Account.java": ACCOUNT, SRC + "Point.java": POINT, SRC + "Color.java": COLOR,
    })
    try:
        dead = {row["qualified_name"] for row in find_dead_code(store, root=tmp_path.resolve())}
        marked = {
            row["qualified_name"] for row in store._conn.execute(
                "SELECT qualified_name FROM nodes WHERE extra LIKE '%\"synthesized\"%'"
            )
        }
    finally:
        store.close()

    assert marked and not (dead & marked)


def test_a_bare_name_never_reaches_a_synthesized_member(tmp_path):
    """``Long.valueOf`` is not an enum's ``valueOf``; ``e.getMessage()`` is not a DTO's."""
    reply = """\
package shop;

import lombok.Data;

@Data
public class Reply {
    private String message;
}
"""
    use = """\
package shop;

import java.util.Map;

public class Loose {
    long run(String text, Map<String, Reply> found, Reply reply) {
        try {
            found.values();
            return Long.valueOf(text);
        } catch (RuntimeException e) {
            reply.setMessage(e.getMessage());
            return 0;
        }
    }
}
"""
    store = _build(tmp_path, {
        SRC + "Reply.java": reply, SRC + "Color.java": COLOR, SRC + "Loose.java": use,
    })
    try:
        calls = _calls(store, "Loose.run")
        getter = store.get_node(
            next(
                row[0] for row in store._conn.execute(
                    "SELECT qualified_name FROM nodes WHERE name = 'getMessage'"
                )
            )
        )
        loose = [
            edge for edge in store.iter_edges_by_target_name("getMessage", language="java")
            if store.receiver_evidence_admits(edge.extra, getter)
        ]
    finally:
        store.close()

    assert calls[(8, "values")] == "values"
    assert calls[(9, "valueOf")] == "valueOf"
    assert calls[(11, "getMessage")] == "getMessage"
    assert calls[(11, "setMessage")] == "Reply.setMessage"
    # The read path's bare-name fallback does not hand the guess back either.
    assert loose == []


def test_a_nested_class_does_not_capture_its_bare_name_outside_its_file(tmp_path):
    """``Row rows`` under ``import vendor.grid.*`` is not the nested ``Page.Row``."""
    page = """\
package shop;

import lombok.Data;

public class Page {
    @Data
    public static class Row {
        private int total;
    }
}
"""
    use = """\
package shop;

import vendor.grid.*;

public class Counter {
    int run(Row rows, Page.Row page) {
        rows.getTotal();
        return page.getTotal();
    }
}
"""
    store = _build(tmp_path, {SRC + "Page.java": page, SRC + "Counter.java": use})
    try:
        calls = store._conn.execute(
            "SELECT line, target_qualified FROM edges WHERE kind = 'CALLS' "
            "AND source_qualified LIKE '%::Counter.run' ORDER BY line"
        ).fetchall()
    finally:
        store.close()

    targets = {row["line"]: row["target_qualified"].split("::")[-1] for row in calls}
    assert targets == {7: "getTotal", 8: "Page.Row.getTotal"}


def test_a_call_on_another_object_is_not_the_callers_own_synthesized_member(tmp_path):
    """Inside a class, only a plain ``name()`` is its own accessor."""
    source = """\
package shop;

import java.util.List;

public record Label(String name, List<Object> parts) {
    String own() {
        return name();
    }

    String other() {
        return parts.get(0).toString().name();
    }

    enum Shade {
        DARK;

        static int count() {
            return values().length;
        }
    }
}
"""
    store = _build(tmp_path, {SRC + "Label.java": source})
    try:
        own = _calls(store, "Label.own")
        other = _calls(store, "Label.other")
        count = _calls(store, "Label.Shade.count")
    finally:
        store.close()

    assert own[(7, "name")] == "Label.name"
    assert other[(11, "name")] == "name"
    assert count[(18, "values")] == "Label.Shade.values"


def test_a_receiver_named_like_the_method_is_still_a_receiver(tmp_path):
    """``prompt.prompt()`` in ``Result`` calls ``Prompt.prompt``, not ``Result.prompt``."""
    source = """\
package shop;

public class Eval {
    record Prompt(String prompt, String ticket) {}

    record Result(String prompt, String error) {
        static Result failed(Prompt prompt, String error) {
            return new Result(prompt.prompt(), error);
        }
    }
}
"""
    store = _build(tmp_path, {SRC + "Eval.java": source})
    try:
        calls = _calls(store, "Eval.Result.failed")
    finally:
        store.close()

    assert calls[(8, "prompt")] == "Eval.Prompt.prompt"


def test_a_subclass_names_an_inherited_member_type_by_its_bare_name(tmp_path):
    mail = """\
package shop.mail;

public class Mail {
    public static class Builder {
        public Builder withBody(String body) {
            return this;
        }
    }
}
"""
    use = """\
package shop;

import shop.mail.Mail;

public class Sender {
    static class Alert extends Mail {
        static Builder fill(Builder builder) {
            builder.withBody("x");
            return builder;
        }
    }
}
"""
    store = _build(tmp_path, {
        "src/main/java/shop/mail/Mail.java": mail, SRC + "Sender.java": use,
    })
    try:
        calls = _calls(store, "Sender.Alert.fill")
    finally:
        store.close()

    assert calls[(8, "withBody")] == "Mail.Builder.withBody"


def test_synthesized_members_do_not_change_what_the_analysis_tools_report(tmp_path):
    """A data carrier stays one, and its unwritten members are never knowledge gaps."""
    pair = "package shop;\n\npublic record Pair(int left, int right) {}\n"
    store = _build(tmp_path, {SRC + "Account.java": ACCOUNT, SRC + "Pair.java": pair})
    try:
        nodes = store.get_all_nodes(exclude_files=True)
        methods, bases = _class_members(nodes, store.get_all_edges())
        labels = {
            node.name: data_type_label(
                node, methods.get((node.file_path, node.qualified_name.split("::")[-1])),
                bases.get(node.qualified_name),
            )
            for node in nodes if node.kind == "Class"
        }
        gaps = find_knowledge_gaps(store)
        marked = {node.qualified_name for node in nodes if node.extra.get("synthesized")}
    finally:
        store.close()

    assert labels["Account"] == "lombok_data"
    assert labels["Pair"] == "record"
    reported = {
        row["qualified_name"]
        for key in ("isolated_nodes", "untested_hotspots") for row in gaps[key]
    }
    assert marked and not (reported & marked)
