"""Java members the compiler writes, which no source line declares.

Three kinds, read from one class declaration's parse tree:

* Lombok ``@Data`` / ``@Getter`` / ``@Setter`` / ``@Value`` accessors of the fields the
  class itself declares, and ``@Builder``: the static ``builder()``, the builder class, one
  builder method per field and ``build()``.
* A record's component accessors.
* An enum's ``values()`` and ``valueOf(String)``.

The parser stores each as a ``Function`` node (the builder class as a ``Class`` node) marked
``extra.synthesized`` (``lombok``, ``record`` or ``enum``), on the line of the field or
annotation that causes it. A call ``account.getName()`` then has a node to bind to, through
the same receiver-type rules as a written method, and a subclass finds an inherited accessor
through the usual ancestor walk.

Nothing is guessed:

* an annotation counts as Lombok only when the file imports it from ``lombok`` (Spring has
  its own ``@Value``),
* a member the class already declares by that name is left alone, as Lombok does,
* a class with ``@Accessors`` (fluent or prefixed names) gets no accessors,
* a ``@Builder`` on a method, and the parent half of a ``@SuperBuilder``, are not modelled.

``chain_extra`` and ``resolve_builder_chains`` bind the calls of a builder chain
(``Account.builder().name("a").build()``): the parser records the chain's root type and the
methods called before each call, and the post-build pass walks it through the synthesized
nodes, whose result types are known exactly. A chain that leaves them is left as it was.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from .graph import GraphStore

logger = logging.getLogger(__name__)

#: ``extra`` key that marks a node no source line declares; the value says why.
SYNTHESIZED_KEY = "synthesized"
#: ``extra`` key of a synthesized method: the class scope (``Outer.Inner``) of the same file
#: that a call to it returns.
RETURNS_KEY = "java_returns"
#: ``extra`` key of a call edge: the root type of a call chain, then the methods called
#: before this call (``["Account", "builder", "name"]``).
CHAIN_KEY = "java_chain"

#: ``extra`` key of a call edge made on an expression (``a.b().c()``, ``"x".length()``):
#: the caller's own class does not answer it with a synthesized member.
EXPRESSION_RECEIVER_KEY = "java_expression_receiver"

_MAX_CHAIN = 40
_BATCH = 450

_ACCESSOR_ANNOTATIONS = frozenset({"Data", "Getter", "Setter", "Value"})
_BUILDER_ANNOTATIONS = frozenset({"Builder", "SuperBuilder"})
_LOMBOK_NAMES = _ACCESSOR_ANNOTATIONS | _BUILDER_ANNOTATIONS | {"Accessors", "Singular"}
_TYPE_DECLARATIONS = frozenset({
    "class_declaration", "interface_declaration", "enum_declaration",
    "record_declaration", "annotation_type_declaration",
})
_STRING_ARGUMENT = re.compile(r'(\w+)\s*=\s*"([^"]*)"')


@dataclass
class Member:
    """One synthesized method."""

    name: str
    params: str
    return_type: str
    line: int
    origin: str
    #: Scope of the declaring class below the annotated one (``""`` or the builder class).
    owner: str = ""
    static: bool = False
    #: Class scope below the annotated class's parent that a call returns (see RETURNS_KEY).
    returns: Optional[str] = None


@dataclass
class Synthesized:
    """What one class declaration adds to the graph."""

    members: list[Member] = field(default_factory=list)
    #: Name and line of a builder class that no source declares.
    builder_class: Optional[tuple[str, int]] = None


def _text(node: Any) -> str:
    return node.text.decode("utf-8", errors="replace")


def _annotations(node: Any) -> dict[str, tuple[str, bool, int]]:
    """``{simple name: (argument text, written as lombok.X, line)}`` of a declaration."""
    found: dict[str, tuple[str, bool, int]] = {}
    for child in node.children:
        if child.type != "modifiers":
            continue
        for mod in child.children:
            if mod.type not in ("marker_annotation", "annotation"):
                continue
            name_node = mod.child_by_field_name("name")
            if name_node is None:
                continue
            written = _text(name_node)
            arguments = mod.child_by_field_name("arguments")
            found[written.rsplit(".", 1)[-1]] = (
                _text(arguments) if arguments is not None else "",
                written.startswith("lombok."),
                mod.start_point[0] + 1,
            )
    return found


def _modifier_words(node: Any) -> set[str]:
    return {
        _text(mod)
        for child in node.children if child.type == "modifiers"
        for mod in child.children
        if mod.type not in ("marker_annotation", "annotation")
    }


def _capitalize(name: str) -> str:
    return name[:1].upper() + name[1:]


def _getter_name(field_name: str, type_text: str) -> str:
    if type_text == "boolean":
        if re.match(r"is[A-Z]", field_name):
            return field_name
        return f"is{_capitalize(field_name)}"
    return f"get{_capitalize(field_name)}"


def _setter_name(field_name: str, type_text: str) -> str:
    if type_text == "boolean" and re.match(r"is[A-Z]", field_name):
        field_name = field_name[2:]
    return f"set{_capitalize(field_name)}"


class _Lombok:
    """Says which annotation names of one file are Lombok's."""

    def __init__(self, import_map: Optional[dict[str, str]], wildcard_key: str) -> None:
        self._imports = import_map or {}
        packages = self._imports.get(wildcard_key) or ""
        self._wildcard = "lombok" in {p.strip() for p in packages.split(",")}

    def keep(self, annotations: dict[str, tuple[str, bool, int]]) -> dict[str, tuple[str, int]]:
        kept: dict[str, tuple[str, int]] = {}
        for name, (arguments, qualified, line) in annotations.items():
            if name not in _LOMBOK_NAMES:
                continue
            imported = self._imports.get(name)
            if qualified or (imported is not None and imported.startswith("lombok.")) or (
                imported is None and self._wildcard
            ):
                kept[name] = (arguments, line)
        return kept


def _body_members(class_node: Any) -> list[Any]:
    """The member declarations of a class, enum or record body."""
    body = class_node.child_by_field_name("body")
    if body is None:
        return []
    members: list[Any] = []
    for child in body.named_children:
        if child.type == "enum_body_declarations":
            members.extend(child.named_children)
        else:
            members.append(child)
    return members


def _declared_names(members: list[Any]) -> set[str]:
    """Lower-cased names of the methods a body declares (Lombok compares that way)."""
    names: set[str] = set()
    for member in members:
        if member.type == "method_declaration":
            name = member.child_by_field_name("name")
            if name is not None:
                names.add(_text(name).lower())
    return names


def _fields(members: list[Any]) -> list[tuple[str, str, Any, bool]]:
    """``(name, type text, declaration node, has initializer)`` of each declared field."""
    fields: list[tuple[str, str, Any, bool]] = []
    for member in members:
        if member.type != "field_declaration":
            continue
        type_node = member.child_by_field_name("type")
        if type_node is None:
            continue
        for declarator in member.named_children:
            if declarator.type != "variable_declarator":
                continue
            name = declarator.child_by_field_name("name")
            if name is None:
                continue
            type_text = _text(type_node)
            dimensions = declarator.child_by_field_name("dimensions")
            if dimensions is not None:
                type_text += _text(dimensions)
            fields.append((
                _text(name), type_text, member,
                declarator.child_by_field_name("value") is not None,
            ))
    return fields


def _add(found: Synthesized, taken: set[str], member: Member) -> None:
    key = f"{member.owner}.{member.name}".lower()
    if key not in taken:
        taken.add(key)
        found.members.append(member)


def _accessors(
    class_node: Any, class_marks: dict[str, tuple[str, int]], lombok: _Lombok,
    members: list[Any], declared: set[str], found: Synthesized, taken: set[str],
) -> None:
    value_class = "Value" in class_marks
    data_class = "Data" in class_marks
    class_get = data_class or value_class or (
        "Getter" in class_marks and "AccessLevel.NONE" not in class_marks["Getter"][0]
    )
    class_set = data_class or (
        "Setter" in class_marks and "AccessLevel.NONE" not in class_marks["Setter"][0]
    )
    for name, type_text, declaration, _ in _fields(members):
        if name.startswith("$"):
            continue
        marks = lombok.keep(_annotations(declaration))
        if "Accessors" in marks:
            continue
        words = _modifier_words(declaration)
        static = "static" in words
        line = declaration.start_point[0] + 1
        getter = class_get and not static
        setter = class_set and not static and "final" not in words and not value_class
        if "Getter" in marks:
            getter = "AccessLevel.NONE" not in marks["Getter"][0]
        if "Setter" in marks:
            setter = "AccessLevel.NONE" not in marks["Setter"][0] and "final" not in words
        if getter:
            method = _getter_name(name, type_text)
            if method.lower() not in declared:
                _add(found, taken, Member(
                    method, "()", type_text, line, "lombok", static=static,
                ))
        if setter:
            method = _setter_name(name, type_text)
            if method.lower() not in declared:
                _add(found, taken, Member(
                    method, f"({type_text} {name})", "void", line, "lombok", static=static,
                ))


def _constructor_parameters(constructor: Any) -> list[tuple[str, str, bool]]:
    parameters = constructor.child_by_field_name("parameters")
    found: list[tuple[str, str, bool]] = []
    for parameter in (parameters.named_children if parameters is not None else ()):
        if parameter.type != "formal_parameter":
            continue
        name = parameter.child_by_field_name("name")
        type_node = parameter.child_by_field_name("type")
        if name is not None and type_node is not None:
            found.append((_text(name), _text(type_node), False))
    return found


def _builder(
    class_node: Any, class_name: str, class_marks: dict[str, tuple[str, int]],
    lombok: _Lombok, members: list[Any], declared: set[str],
    found: Synthesized, taken: set[str],
) -> None:
    mark: Optional[tuple[str, int]] = None
    parts: list[tuple[str, str, bool]] = []
    for name in ("Builder", "SuperBuilder"):
        if name in class_marks:
            mark = class_marks[name]
            for field_name, type_text, declaration, initialized in _fields(members):
                words = _modifier_words(declaration)
                if "static" in words or ("final" in words and initialized):
                    continue
                singular = "Singular" in lombok.keep(_annotations(declaration))
                parts.append((field_name, type_text, singular))
            break
    if mark is None:
        for member in members:
            if member.type != "constructor_declaration":
                continue
            marks = lombok.keep(_annotations(member))
            if "Builder" in marks:
                mark = marks["Builder"]
                parts = _constructor_parameters(member)
                break
    if mark is None:
        return
    arguments, line = mark
    options = dict(_STRING_ARGUMENT.findall(arguments))
    builder_name = options.get("builderClassName") or f"{class_name}Builder"
    builder_method = options.get("builderMethodName", "builder")
    build_method = options.get("buildMethodName", "build")
    prefix = options.get("setterPrefix", "")
    if not builder_name.isidentifier():
        return

    existing: Optional[Any] = None
    for member in members:
        if member.type == "class_declaration":
            name_node = member.child_by_field_name("name")
            if name_node is not None and _text(name_node) == builder_name:
                existing = member
    builder_declared = _declared_names(_body_members(existing)) if existing is not None else set()
    if existing is None:
        found.builder_class = (builder_name, line)

    builder_type = f"{class_name}.{builder_name}"
    if builder_method and builder_method.lower() not in declared:
        _add(found, taken, Member(
            builder_method, "()", builder_type, line, "lombok", static=True,
            returns=builder_name,
        ))
    if re.search(r"toBuilder\s*=\s*true", arguments) and "tobuilder" not in declared:
        _add(found, taken, Member(
            "toBuilder", "()", builder_type, line, "lombok", returns=builder_name,
        ))
    for field_name, type_text, singular in parts:
        method = f"{prefix}{_capitalize(field_name)}" if prefix else field_name
        names = [(method, f"({type_text} {field_name})")]
        if singular:
            names.append((f"clear{_capitalize(field_name)}", "()"))
        for name, params in names:
            if name.lower() in builder_declared:
                continue
            _add(found, taken, Member(
                name, params, builder_type, line, "lombok", owner=builder_name,
                returns=builder_name,
            ))
    if build_method.lower() not in builder_declared:
        _add(found, taken, Member(
            build_method, "()", class_name, line, "lombok", owner=builder_name, returns="",
        ))


def synthesized_members(
    class_node: Any,
    class_name: str,
    import_map: Optional[dict[str, str]],
    wildcard_key: str,
) -> Synthesized:
    """The members the compiler adds to one Java class, enum or record declaration."""
    found = Synthesized()
    taken: set[str] = set()
    members = _body_members(class_node)
    declared = _declared_names(members)
    line = class_node.start_point[0] + 1

    if class_node.type == "record_declaration":
        header = class_node.child_by_field_name("parameters")
        for parameter in (header.named_children if header is not None else ()):
            if parameter.type != "formal_parameter":
                continue
            name = parameter.child_by_field_name("name")
            type_node = parameter.child_by_field_name("type")
            if name is None or type_node is None or _text(name).lower() in declared:
                continue
            _add(found, taken, Member(
                _text(name), "()", _text(type_node), parameter.start_point[0] + 1, "record",
            ))
    if class_node.type == "enum_declaration":
        if "values" not in declared:
            _add(found, taken, Member(
                "values", "()", f"{class_name}[]", line, "enum", static=True,
            ))
        if "valueof" not in declared:
            _add(found, taken, Member(
                "valueOf", "(String name)", class_name, line, "enum", static=True,
            ))
    if class_node.type not in ("class_declaration", "enum_declaration", "record_declaration"):
        return found

    lombok = _Lombok(import_map, wildcard_key)
    class_marks = lombok.keep(_annotations(class_node))
    if "Accessors" not in class_marks:
        _accessors(class_node, class_marks, lombok, members, declared, found, taken)
    if class_node.type == "class_declaration":
        _builder(class_node, class_name, class_marks, lombok, members, declared, found, taken)
    return found


# -- Builder chains -----------------------------------------------------------------------


def chain_extra(call_node: Any) -> dict:
    """``{java_chain: [root type, method, ...]}`` for a call made on a call chain.

    Only a chain that starts at a static call on a type written by name
    (``Account.builder()...``, ``Outer.Inner.builder()...``): each step is a
    method call, and the first is made on capitalised names alone.
    """
    methods: list[str] = []
    node = call_node.child_by_field_name("object")
    while node is not None and node.type == "method_invocation" and len(methods) < _MAX_CHAIN:
        name = node.child_by_field_name("name")
        if name is None:
            return {}
        methods.append(_text(name))
        node = node.child_by_field_name("object")
    if not methods or node is None or node.type not in ("identifier", "field_access"):
        return {}
    root = _text(node)
    if not all(part[:1].isupper() and part.isidentifier() for part in root.split(".")):
        return {}
    return {CHAIN_KEY: [root, *reversed(methods)]}


def _loads(raw: object) -> dict:
    try:
        value = json.loads(raw) if isinstance(raw, str) and raw else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def resolve_builder_chains(store: GraphStore) -> dict[str, int]:
    """Bind the calls of a chain that runs through synthesized builder methods.

    ``Account.builder().name("a").build()``: ``name`` is a method of
    ``Account.AccountBuilder`` because ``Account.builder`` is a synthesized node
    that returns it, and ``build`` likewise. Every step before the call must be
    a synthesized method whose result class is known; otherwise the edge is
    left exactly as it is.
    """
    from .inheritance import InheritanceIndex

    conn = store._conn
    returns: dict[str, str] = {}
    for row in conn.execute(
        "SELECT qualified_name, file_path, parent_name, extra FROM nodes "
        "WHERE language = 'java' AND kind = 'Function' AND extra LIKE ?",
        (f'%"{RETURNS_KEY}"%',),
    ):
        scope = _loads(row["extra"]).get(RETURNS_KEY)
        if isinstance(scope, str) and row["parent_name"]:
            returns[row["qualified_name"]] = f"{row['file_path']}::{scope}"
    if not returns:
        return {"chains_seen": 0, "calls_bound": 0}

    import_targets, _, raw_imports = store._import_evidence()
    inheritance = InheritanceIndex(conn, import_targets, raw_imports)
    rows = conn.execute(
        "SELECT id, target_qualified, file_path, extra FROM edges "
        "WHERE kind = 'CALLS' AND extra LIKE ?",
        (f'%"{CHAIN_KEY}"%',),
    ).fetchall()
    bound = 0
    for row in rows:
        extra = _loads(row["extra"])
        chain = extra.get(CHAIN_KEY)
        if not isinstance(chain, list) or len(chain) < 2:
            continue
        if not all(isinstance(part, str) for part in chain):
            continue
        owner = inheritance.resolve_type(chain[0], row["file_path"], "java")
        if owner is not None and "." in chain[0]:
            # ``Outer.Inner``: the class found by its last name must sit in that chain.
            if not owner.rpartition("::")[2].endswith(chain[0]):
                owner = None
        for method in chain[1:]:
            if owner is None:
                break
            step = inheritance.method_of(owner, method)
            owner = returns.get(step) if step is not None else None
        if owner is None:
            continue
        name = row["target_qualified"].rsplit("::", 1)[-1].rsplit(".", 1)[-1]
        target = inheritance.method_of(owner, name) or inheritance.inherited_method(owner, name)
        if target is None or target == row["target_qualified"]:
            continue
        if len(inheritance.overloads_of(target.rpartition(".")[0], name)) > 1:
            continue
        extra["receiver_type"] = owner.rpartition("::")[2]
        extra["receiver_resolution"] = "builder_chain"
        conn.execute(
            "UPDATE edges SET target_qualified = ?, extra = ? WHERE id = ?",
            (target, json.dumps(extra), row["id"]),
        )
        bound += 1
    if bound:
        store.commit()
    logger.info("Java builder chains: %d call(s) bound of %d chained", bound, len(rows))
    return {"chains_seen": len(rows), "calls_bound": bound}
