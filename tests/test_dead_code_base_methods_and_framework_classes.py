"""dead_code: base methods kept alive by an override, and Java framework classes (round 16, Q3).

* A method declared on a base class or interface is not dead when an inheritor's override
  has callers. ``INHERITS`` targets are usually bare names, so a bare name is followed only
  when exactly one type carries it.
* Three reasons relabel (never hide) a Java class a framework finds by name: a
  ``META-INF/services`` provider, an ``@Entity`` and a Spring Data ``XImpl``.
"""

from __future__ import annotations

from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.refactor import (
    DEAD_CODE_REASONS,
    annotate_dead_code,
    find_dead_code,
    source_signature,
)

NEW_REASONS = {
    "service_loader_provider_check_meta_inf",
    "jpa_entity_check_query_strings",
    "spring_data_impl_check_repository_interface",
}
PKG = "com.acme.data"


def _java(root: Path, name: str, package: str = PKG) -> str:
    return str(root / "src" / "main" / "java" / package.replace(".", "/") / f"{name}.java")


def _cls(store, path, name, kind="concrete", package=PKG, decorators=None, parent=None,
         language="java"):
    extra = {"java_package": package, "java_kind": kind} if language == "java" else {}
    if decorators:
        extra["decorators"] = decorators
    store.upsert_node(NodeInfo(
        kind="Class", name=name, file_path=path, line_start=1, line_end=40,
        language=language, parent_name=parent, extra=extra))
    return f"{path}::{name}"


def _method(store, path, owner, name, line=5, end=20, language="java"):
    store.upsert_node(NodeInfo(
        kind="Function", name=name, file_path=path, line_start=line, line_end=end,
        language=language, parent_name=owner, params="(String a, String b)"))
    return f"{path}::{owner}.{name}"


def _call(store, source, target, path, line=9):
    store.upsert_edge(EdgeInfo(kind="CALLS", source=source, target=target,
                               file_path=path, line=line))


def _inherits(store, source, target, path):
    store.upsert_edge(EdgeInfo(kind="INHERITS", source=source, target=target,
                               file_path=path, line=1))


def _dead(store, root):
    rows = annotate_dead_code(store, find_dead_code(store, root=root))
    return {r["qualified_name"].rsplit("::", 1)[-1]: r for r in rows}


def _store(tmp_path: Path) -> tuple[GraphStore, Path]:
    root = tmp_path.resolve()
    return GraphStore(str(root / "g.db")), root


def _caller(store, root) -> tuple[str, str]:
    path = _java(root, "Runner")
    _cls(store, path, "Runner")
    store.upsert_node(NodeInfo(
        kind="Function", name="main", file_path=path, line_start=2, line_end=30,
        language="java", parent_name="Runner", params="(String[] args)"))
    return f"{path}::Runner.main", path


def test_base_method_is_kept_when_an_override_has_callers(tmp_path):
    store, root = _store(tmp_path)
    try:
        caller, caller_path = _caller(store, root)
        base, impl = _java(root, "Mgr"), _java(root, "MgrImpl")
        _cls(store, base, "Mgr", kind="interface")
        _cls(store, impl, "MgrImpl")
        _inherits(store, f"{impl}::MgrImpl", "Mgr", impl)
        _method(store, base, "Mgr", "load")
        _method(store, base, "Mgr", "unused")
        _call(store, caller, _method(store, impl, "MgrImpl", "load"), caller_path)
        _method(store, impl, "MgrImpl", "unused")
        store.commit()
        dead = _dead(store, root)
    finally:
        store.close()
    assert "Mgr.load" not in dead
    # No override of ``unused`` is called: the declaration stays in the list.
    assert "Mgr.unused" in dead


def test_override_two_levels_down_keeps_the_base_method(tmp_path):
    store, root = _store(tmp_path)
    try:
        caller, caller_path = _caller(store, root)
        top, mid, leaf = _java(root, "Format"), _java(root, "AbstractFormat"), _java(root, "Csv")
        _cls(store, top, "Format", kind="interface")
        _cls(store, mid, "AbstractFormat", kind="abstract")
        _cls(store, leaf, "Csv")
        _inherits(store, f"{mid}::AbstractFormat", "Format", mid)
        _inherits(store, f"{leaf}::Csv", "AbstractFormat<String>", leaf)
        _method(store, top, "Format", "marshal")
        _call(store, caller, _method(store, leaf, "Csv", "marshal"), caller_path)
        store.commit()
        dead = _dead(store, root)
    finally:
        store.close()
    assert "Format.marshal" not in dead


def test_bare_base_name_shared_by_two_types_is_not_followed(tmp_path):
    store, root = _store(tmp_path)
    try:
        caller, caller_path = _caller(store, root)
        one, two = _java(root, "Base", "com.acme.one"), _java(root, "Base", "com.acme.two")
        sub = _java(root, "Sub", "com.acme.one")
        _cls(store, one, "Base", package="com.acme.one")
        _cls(store, two, "Base", package="com.acme.two")
        _cls(store, sub, "Sub", package="com.acme.one")
        _inherits(store, f"{sub}::Sub", "Base", sub)
        _method(store, one, "Base", "work")
        _method(store, two, "Base", "work")
        _call(store, caller, _method(store, sub, "Sub", "work"), caller_path)
        store.commit()
        names = [r["file_path"] for r in find_dead_code(store, root=root) if r["name"] == "work"]
    finally:
        store.close()
    # Which ``Base`` ``Sub`` extends is not provable from a bare name: both stay listed.
    assert sorted(names) == sorted([one, two])


def test_qualified_inherits_target_picks_the_right_same_named_base(tmp_path):
    store, root = _store(tmp_path)
    try:
        caller, caller_path = _caller(store, root)
        one, two = _java(root, "Base", "com.acme.one"), _java(root, "Base", "com.acme.two")
        sub = _java(root, "Sub", "com.acme.one")
        _cls(store, one, "Base", package="com.acme.one")
        _cls(store, two, "Base", package="com.acme.two")
        _cls(store, sub, "Sub", package="com.acme.one")
        _inherits(store, f"{sub}::Sub", f"{one}::Base", sub)
        _method(store, one, "Base", "work")
        _method(store, two, "Base", "work")
        _call(store, caller, _method(store, sub, "Sub", "work"), caller_path)
        store.commit()
        files = [r["file_path"] for r in find_dead_code(store, root=root) if r["name"] == "work"]
    finally:
        store.close()
    assert files == [two]


def test_new_class_reasons_are_in_the_closed_set():
    assert NEW_REASONS <= set(DEAD_CODE_REASONS)
    assert DEAD_CODE_REASONS[0] == "no_callers"


def _framework_repo(tmp_path: Path) -> tuple[GraphStore, Path]:
    store, root = _store(tmp_path)
    for name in ("Integrator", "Nested", "Plain", "Customer", "UserDao", "UserDaoImpl",
                 "LoneImpl", "Other", "OtherImpl"):
        path = Path(_java(root, name))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"package {PKG};\n", encoding="utf-8")
    _cls(store, _java(root, "Integrator"), "Integrator")
    _cls(store, _java(root, "Nested"), "Inner", parent="Nested")
    _cls(store, _java(root, "Plain"), "Plain")
    _cls(store, _java(root, "Customer"), "Customer", decorators=["Entity", "Table"])
    _cls(store, _java(root, "UserDao"), "UserDao", kind="interface")
    _cls(store, _java(root, "UserDaoImpl"), "UserDaoImpl")
    # ``LoneImpl`` has no interface ``Lone``; ``Other`` is a class, not an interface.
    _cls(store, _java(root, "LoneImpl"), "LoneImpl")
    _cls(store, _java(root, "Other"), "Other")
    _cls(store, _java(root, "OtherImpl"), "OtherImpl")
    store.commit()
    return store, root


def _register(root: Path, text: str) -> Path:
    services = root / "src" / "main" / "resources" / "META-INF" / "services"
    services.mkdir(parents=True, exist_ok=True)
    registry = services / "org.example.spi.Integrator"
    registry.write_text(text, encoding="utf-8")
    return registry


def test_framework_classes_are_relabelled_not_hidden(tmp_path):
    store, root = _framework_repo(tmp_path)
    _register(root, f"# providers\n{PKG}.Integrator  # the one\n{PKG}.Nested$Inner\n")
    try:
        dead = _dead(store, root)
    finally:
        store.close()
    assert dead["Integrator"]["reason"] == "service_loader_provider_check_meta_inf"
    assert dead["Integrator"]["service_provider_file"] == (
        "src/main/resources/META-INF/services/org.example.spi.Integrator"
    )
    assert dead["Nested.Inner"]["reason"] == "service_loader_provider_check_meta_inf"
    assert dead["Customer"]["reason"] == "jpa_entity_check_query_strings"
    assert dead["UserDaoImpl"]["reason"] == "spring_data_impl_check_repository_interface"
    for name in ("Plain", "LoneImpl", "OtherImpl", "Other"):
        assert dead[name]["reason"] == "no_callers", name
        assert "service_provider_file" not in dead[name]
    assert {r["reason"] for r in dead.values()} <= set(DEAD_CODE_REASONS)


def test_without_a_services_file_the_class_stays_no_callers(tmp_path):
    store, root = _framework_repo(tmp_path)
    try:
        dead = _dead(store, root)
    finally:
        store.close()
    assert dead["Integrator"]["reason"] == "no_callers"


def test_services_file_is_part_of_the_source_signature(tmp_path):
    """Registering a provider later must change what the snapshot cache compares."""
    store, root = _framework_repo(tmp_path)
    try:
        reads: set[str] = set()
        find_dead_code(store, root=root, source_reads=reads)
        before = source_signature(reads)
        registry = _register(root, f"{PKG}.Integrator\n")
        assert source_signature(reads) != before
        reads_after: set[str] = set()
        find_dead_code(store, root=root, source_reads=reads_after)
        assert str(registry) in reads_after
    finally:
        store.close()
