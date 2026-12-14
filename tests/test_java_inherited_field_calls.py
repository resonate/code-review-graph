"""A Java call on a field the calling class inherits binds through the field's type.

Round 17 (package R3). ``service.run()`` in a class that declares no
``service`` means the field a superclass declares, which another file holds.
The parser marks the receiver as declared nowhere in its file; after the build
the field is looked up on the way up the superclasses, each of which the graph
must hold, and its declared type answers the call.
"""

from __future__ import annotations

import json
from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.java_calls import (
    FIELDS_KEY,
    INHERITED_FIELD_BOUND_KEY,
    INHERITED_FIELD_OWNER_KEY,
    UNDECLARED_RECEIVER_KEY,
)
from code_review_graph.tools.build import build_or_update_graph

SERVICE = """\
package p;

public class Service {
    public int run() { return 0; }
    public int run(int times) { return times; }
    public Report report() { return null; }
}
"""

REPORT = """\
package p;

public class Report {
    public int size() { return 0; }
}
"""

OTHER = """\
package p;

public class Other {
    public int run() { return 1; }
    public int size() { return 1; }
}
"""

BASE = """\
package p;

public abstract class Base extends Root {
    protected Service service;
    Other other;
    private Other hidden;
    protected String label;
    protected java.util.List<Service> many;
}
"""

ROOT = """\
package p;

public class Root {
    protected Report report;
    protected Other service;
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
    found: dict[tuple[int, str], dict] = {}
    for row in store._conn.execute(
        "SELECT line, target_qualified, extra FROM edges WHERE kind = 'CALLS' "
        "AND file_path LIKE ?", (f"%{file_suffix}",),
    ):
        target = row["target_qualified"]
        name = target.rsplit("::", 1)[-1].rsplit(".", 1)[-1].split(":S")[0]
        found[(row["line"], name)] = {
            "target": target,
            "short": target.rsplit("/", 1)[-1],
            "bound": store._conn.execute(
                "SELECT 1 FROM nodes WHERE qualified_name = ?", (target,),
            ).fetchone() is not None,
            "extra": json.loads(row["extra"] or "{}"),
        }
    return found


COMMON = {
    "src/p/Service.java": SERVICE,
    "src/p/Report.java": REPORT,
    "src/p/Other.java": OTHER,
    "src/p/Base.java": BASE,
    "src/p/Root.java": ROOT,
}


def _child(body: str, header: str = "public class Child extends Base") -> str:
    lines = ["package p;", "", f"{header} {{", "    int go(int n) {"]
    lines += [f"        {line}" for line in body.strip().splitlines()]
    lines += ["        return 0;", "    }", "}", ""]
    return "\n".join(lines)


FIRST = 5  # line of the first body statement in ``_child``


def test_a_class_stores_the_fields_a_subclass_can_name(tmp_path):
    store = _build(tmp_path, COMMON)
    try:
        row = store._conn.execute(
            "SELECT extra FROM nodes WHERE kind = 'Class' AND name = 'Base'",
        ).fetchone()
    finally:
        store.close()
    assert json.loads(row["extra"])[FIELDS_KEY] == {
        "service": "Service", "other": "Other", "label": "String",
        "many": "java.util.List<Service>",
    }


def test_a_call_on_an_inherited_field_binds_through_the_declared_type(tmp_path):
    store = _build(tmp_path, {**COMMON, "src/p/Child.java": _child("""
service.run();
service.run(n);
other.size();
report.size();
this.service.run();
service.report().size();
""")})
    try:
        calls = _calls(store, "Child.java")
        tiers = dict(store._conn.execute(
            "SELECT line, confidence_tier FROM edges WHERE kind = 'CALLS' "
            "AND file_path LIKE '%Child.java'",
        ).fetchall())
    finally:
        store.close()
    first = calls[(FIRST, "run")]
    # The nearest declaration wins: ``Base.service`` hides ``Root.service``.
    assert first["short"].startswith("Service.java::Service.run")
    assert first["extra"][INHERITED_FIELD_BOUND_KEY] == "run"
    assert first["extra"][INHERITED_FIELD_OWNER_KEY].endswith("Base.java::Base")
    assert "receiver_type" not in first["extra"]
    assert tiers[FIRST] == "INFERRED"
    second = calls[(FIRST + 1, "run")]
    assert second["short"].startswith("Service.java::Service.run")
    assert second["target"] != first["target"]  # the one-argument overload
    assert calls[(FIRST + 2, "size")]["short"] == "Other.java::Other.size"
    # Two classes up.
    assert calls[(FIRST + 3, "size")]["short"] == "Report.java::Report.size"
    assert calls[(FIRST + 3, "size")]["extra"][INHERITED_FIELD_OWNER_KEY].endswith("::Root")
    assert calls[(FIRST + 4, "run")]["short"].startswith("Service.java::Service.run")
    # A chain continues on the bound call's return type.
    assert calls[(FIRST + 5, "report")]["short"] == "Service.java::Service.report"
    assert calls[(FIRST + 5, "size")]["short"] == "Report.java::Report.size"


def test_a_name_the_file_declares_is_not_an_inherited_field(tmp_path):
    store = _build(tmp_path, {**COMMON, "src/p/Child.java": _child("""
var service = new Object();
service.run();
java.util.List.of(1).forEach(other -> other.size());
hidden.size();
label.size();
many.size();
missing.size();
""")})
    try:
        calls = _calls(store, "Child.java")
    finally:
        store.close()
    for line, name in ((FIRST + 1, "run"), (FIRST + 2, "size")):
        assert UNDECLARED_RECEIVER_KEY not in calls[(line, name)]["extra"], line
        assert INHERITED_FIELD_BOUND_KEY not in calls[(line, name)]["extra"], line
    # A private field is not inherited; a String or a List is no repository
    # class; ``missing`` is declared nowhere.
    for line in (FIRST + 3, FIRST + 4, FIRST + 5, FIRST + 6):
        assert calls[(line, "size")]["extra"].get(UNDECLARED_RECEIVER_KEY) is True, line
        assert INHERITED_FIELD_BOUND_KEY not in calls[(line, "size")]["extra"], line
        assert not calls[(line, "size")]["bound"], line


def test_an_unknown_superclass_on_the_way_up_binds_nothing(tmp_path):
    files = dict(COMMON)
    files["src/p/Base.java"] = (
        "package p;\n\nimport org.lib.External;\n\n"
        "public abstract class Base extends External {\n}\n"
    )
    files["src/p/Child.java"] = _child("service.run();\nreport.size();")
    store = _build(tmp_path, files)
    try:
        calls = _calls(store, "Child.java")
    finally:
        store.close()
    # ``External`` may declare ``service``; ``Root`` is not an ancestor here.
    assert not calls[(FIRST, "run")]["bound"]
    assert not calls[(FIRST + 1, "size")]["bound"]


def test_an_anonymous_class_or_a_class_without_superclass_is_not_marked(tmp_path):
    store = _build(tmp_path, {
        **COMMON,
        "src/p/Child.java": _child("""
Runnable r = new Runnable() {
    public void run() { service.run(); }
};
"""),
        "src/p/Loner.java": (
            "package p;\n\npublic class Loner {\n"
            "    int go() { return service.run(); }\n}\n"
        ),
    })
    try:
        child = _calls(store, "Child.java")
        loner = _calls(store, "Loner.java")
    finally:
        store.close()
    assert UNDECLARED_RECEIVER_KEY not in child[(FIRST + 1, "run")]["extra"]
    assert UNDECLARED_RECEIVER_KEY not in loner[(4, "run")]["extra"]


def test_a_member_class_uses_the_field_its_outer_class_inherits(tmp_path):
    store = _build(tmp_path, {**COMMON, "src/p/Child.java": (
        "package p;\n\n"
        "public class Child extends Base {\n"
        "    class Inner {\n"
        "        int go() { return service.run(); }\n"
        "    }\n"
        "    class Deep extends Other {\n"
        "        int go() { return report.size(); }\n"
        "    }\n"
        "}\n"
    )})
    try:
        calls = _calls(store, "Child.java")
    finally:
        store.close()
    assert calls[(5, "run")]["short"].startswith("Service.java::Service.run")
    # ``Other`` is fully known and has no ``report``: the outer class answers.
    assert calls[(8, "size")]["short"] == "Report.java::Report.size"


def test_a_binding_is_taken_back_when_the_field_goes(tmp_path):
    store = _build(tmp_path, {**COMMON, "src/p/Child.java": _child("other.size();")})
    try:
        assert _calls(store, "Child.java")[(FIRST, "size")]["bound"]
        base = tmp_path.resolve() / "src/p/Base.java"
        base.write_text(BASE.replace("    Other other;\n", ""), encoding="utf-8")
    finally:
        store.close()
    result = build_or_update_graph(full_rebuild=True, repo_root=str(tmp_path.resolve()))
    assert result["status"] == "ok", result
    store = GraphStore(get_db_path(tmp_path.resolve()))
    try:
        call = _calls(store, "Child.java")[(FIRST, "size")]
    finally:
        store.close()
    assert not call["bound"]
    assert INHERITED_FIELD_BOUND_KEY not in call["extra"]
