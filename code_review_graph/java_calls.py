"""Java call facts the cross-file resolvers need and one file cannot settle.

Small pieces, kept out of ``parser.py`` and ``graph.py``:

* ``argument_count`` reads how many arguments a call passes, so an overloaded
  method can be told apart by arity once the graph holds every declaration.
* ``parameter_count`` reads how many parameters a stored declaration takes.
* ``select_overload`` picks the one declaration that arity names, and nothing
  when the choice is not certain.
* ``super_call_scope`` says whether a ``super.m()`` call sits in an anonymous
  class body, where ``super`` is not the enclosing named class's parent.
* ``call_extra`` is what the parser stores on a call edge from those facts.

Round 12 (task 8).
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Optional

#: Tree-sitter node types that are comments, never arguments.
_COMMENT_TYPES = frozenset({"line_comment", "block_comment"})

#: Opening and closing brackets that nest inside a parameter list.
_OPEN = {"<": ">", "(": ")", "[": "]", "{": "}"}
_CLOSE = frozenset(_OPEN.values())


def argument_count(call_node) -> Optional[int]:
    """Number of arguments a Java ``method_invocation`` passes, if readable."""
    arguments = call_node.child_by_field_name("arguments")
    if arguments is None:
        return None
    return sum(1 for child in arguments.named_children if child.type not in _COMMENT_TYPES)


def super_call_scope(call_node) -> Optional[str]:
    """``"anonymous"`` when the call sits in an anonymous class or enum body.

    There ``super`` means the anonymous class's parent, which the graph holds
    no node for, so the call must not be read as the enclosing class's
    ``super``. None when the nearest class body is a named declaration.
    """
    node = call_node.parent
    while node is not None:
        if node.type in ("class_declaration", "interface_declaration",
                         "enum_declaration", "record_declaration"):
            return None
        if node.type == "class_body" and node.parent is not None and node.parent.type in (
            "object_creation_expression", "enum_constant",
        ):
            return "anonymous"
        node = node.parent
    return None


def foreign_receiver_same_name(call_node, enclosing_name: Optional[str]) -> bool:
    """Whether a call is made on some other object and shares the caller's name.

    ``this.getId().equals(x)`` inside ``equals`` or ``new Gson().fromJson(s)``
    inside ``fromJson`` call a method of another object. Bound by name inside
    the file they would land on the enclosing method itself, a false recursion.
    ``this.m()`` and ``super.m()`` are not foreign and a call without a
    receiver is untouched.
    """
    if call_node.type != "method_invocation" or not enclosing_name:
        return False
    receiver = call_node.child_by_field_name("object")
    name = call_node.child_by_field_name("name")
    if receiver is None or name is None or receiver.type in ("this", "super"):
        return False
    return name.text.decode("utf-8", "replace") == enclosing_name


#: Tree-sitter nodes that end the search for a local variable: a name not found
#: before one of these is a field or comes from outside, which a field of the
#: same name may shadow.
_TYPE_BODY_NODES = frozenset({
    "class_body", "interface_body", "enum_body", "annotation_type_body",
    "class_declaration", "interface_declaration", "enum_declaration",
    "record_declaration", "program",
})
_PRIMITIVE_TYPE_NODES = frozenset({"integral_type", "floating_point_type", "boolean_type"})
_INTEGER_LITERALS = frozenset({
    "decimal_integer_literal", "hex_integer_literal", "octal_integer_literal",
    "binary_integer_literal",
})


def _text(node) -> str:
    return node.text.decode("utf-8", "replace")


def _type_name(type_node) -> Optional[str]:
    """A declared simple type name: ``int``, ``String``, ``List`` (of ``List<A>``).

    None for ``var``, arrays, qualified names and anything else not modelled.
    """
    if type_node is None:
        return None
    if type_node.type in _PRIMITIVE_TYPE_NODES:
        return _text(type_node).strip()
    if type_node.type == "type_identifier":
        name = _text(type_node)
        return None if name == "var" else name
    if type_node.type == "generic_type":
        first = type_node.children[0] if type_node.children else None
        if first is not None and first.type == "type_identifier":
            return _text(first)
    return None


def _declared_in_declaration(declaration, name: str):
    """(found, type) for *name* among a ``local_variable_declaration``'s variables."""
    for declarator in declaration.named_children:
        if declarator.type != "variable_declarator":
            continue
        ident = declarator.child_by_field_name("name")
        if ident is not None and _text(ident) == name:
            if declarator.child_by_field_name("dimensions") is not None:
                return True, None
            return True, _type_name(declaration.child_by_field_name("type"))
    return False, None


def _declared_in_parameters(parameters, name: str):
    for parameter in parameters.named_children:
        if parameter.type == "formal_parameter":
            ident = parameter.child_by_field_name("name")
            if ident is not None and _text(ident) == name:
                if parameter.child_by_field_name("dimensions") is not None:
                    return True, None
                return True, _type_name(parameter.child_by_field_name("type"))
        elif parameter.type == "spread_parameter":
            if any(_text(c) == name for c in parameter.named_children
                   if c.type == "variable_declarator"):
                return True, None
    return False, None


_SCOPE_CACHE = threading.local()


def reset_scope_cache() -> None:
    """Forget the per-block declaration tables (call once per parsed file)."""
    _SCOPE_CACHE.blocks = {}


def _block_declarations(block, kind: str) -> dict:
    """name -> (start byte, declared type) of the locals a block declares directly.

    Built once per block and file, so a method with thousands of calls does not
    rescan its statements for each of them.
    """
    blocks = getattr(_SCOPE_CACHE, "blocks", None)
    if blocks is None:
        blocks = _SCOPE_CACHE.blocks = {}
    key = (block.start_byte, block.end_byte, kind)
    table = blocks.get(key)
    if table is None:
        table = {}
        for sibling in block.named_children:
            statements = list(sibling.named_children) if kind == "switch_block" else [sibling]
            for statement in statements:
                if statement.type != (
                    "field_declaration" if kind == "class_body"
                    else "local_variable_declaration"
                ):
                    continue
                for declarator in statement.named_children:
                    if declarator.type != "variable_declarator":
                        continue
                    ident = declarator.child_by_field_name("name")
                    if ident is None or _text(ident) in table:
                        continue
                    declared = (
                        None if declarator.child_by_field_name("dimensions") is not None
                        else _type_name(statement.child_by_field_name("type"))
                    )
                    table[_text(ident)] = (declarator.start_byte, declared)
        if len(blocks) > 50000:
            blocks.clear()
        blocks[key] = table
    return table


def _local_lookup(node, name: str) -> tuple[bool, Optional[str]]:
    """(is *name* a parameter or local at *node*, its declared type if modelled).

    Walks out through the enclosing scopes. Java forbids a local of the same
    name inside another, so the first hit is the visible one.
    """
    child = node
    parent = node.parent
    while parent is not None:
        kind = parent.type
        if kind in _TYPE_BODY_NODES:
            return False, None
        found, declared = False, None
        if kind in ("method_declaration", "constructor_declaration"):
            parameters = parent.child_by_field_name("parameters")
            if parameters is not None:
                found, declared = _declared_in_parameters(parameters, name)
            return found, declared
        if kind == "lambda_expression":
            parameters = parent.child_by_field_name("parameters")
            if parameters is not None:
                if parameters.type == "identifier":
                    if _text(parameters) == name:
                        return True, None
                elif parameters.type == "inferred_parameters":
                    if any(_text(c) == name for c in parameters.named_children):
                        return True, None
                elif parameters.type == "formal_parameters":
                    found, declared = _declared_in_parameters(parameters, name)
        elif kind in ("block", "constructor_body", "switch_block"):
            hit = _block_declarations(parent, kind).get(name)
            if hit is not None and hit[0] < child.start_byte:
                found, declared = True, hit[1]
        elif kind == "for_statement":
            for init in parent.children_by_field_name("init"):
                if init.type == "local_variable_declaration":
                    found, declared = _declared_in_declaration(init, name)
        elif kind == "enhanced_for_statement":
            ident = parent.child_by_field_name("name")
            if ident is not None and _text(ident) == name:
                found, declared = True, _type_name(parent.child_by_field_name("type"))
                if parent.child_by_field_name("dimensions") is not None:
                    declared = None
        elif kind == "catch_clause":
            for catch_parameter in parent.named_children:
                if catch_parameter.type == "catch_formal_parameter":
                    ident = catch_parameter.child_by_field_name("name")
                    if ident is not None and _text(ident) == name:
                        found, declared = True, None
        elif kind == "try_with_resources_statement":
            for resources in parent.named_children:
                if resources.type != "resource_specification":
                    continue
                for resource in resources.named_children:
                    ident = resource.child_by_field_name("name")
                    if ident is not None and _text(ident) == name:
                        found, declared = True, _type_name(resource.child_by_field_name("type"))
        if found:
            return True, declared
        child = parent
        parent = parent.parent
    return False, None


def _argument_type(node) -> Optional[str]:
    """The static type of one argument, when its spelling says it outright."""
    kind = node.type
    if kind in _INTEGER_LITERALS:
        return "long" if _text(node)[-1:] in ("l", "L") else "int"
    if kind == "decimal_floating_point_literal":
        return "float" if _text(node)[-1:] in ("f", "F") else "double"
    if kind in ("true", "false"):
        return "boolean"
    if kind == "character_literal":
        return "char"
    if kind in ("string_literal", "text_block"):
        return "String"
    if kind == "null_literal":
        return "null"
    if kind == "parenthesized_expression" and len(node.named_children) == 1:
        return _argument_type(node.named_children[0])
    if kind == "unary_expression":
        operand = node.child_by_field_name("operand")
        operator = node.child_by_field_name("operator")
        if (
            operand is not None and operator is not None
            and _text(operator) in ("-", "+")
            and operand.type in _INTEGER_LITERALS | {"decimal_floating_point_literal"}
        ):
            return _argument_type(operand)
        return None
    if kind == "cast_expression":
        return _type_name(node.child_by_field_name("type"))
    if kind == "object_creation_expression":
        if node.child_by_field_name("object") is not None:
            return None
        return _type_name(node.child_by_field_name("type"))
    if kind == "identifier":
        name = _text(node)
        found, declared = _local_lookup(node, name)
        return declared if found else _field_type(node, name)
    if kind == "field_access":
        receiver = node.child_by_field_name("object")
        field = node.child_by_field_name("field")
        if receiver is not None and receiver.type == "this" and field is not None:
            return _field_type(node, _text(field))
        return None
    if kind == "binary_expression":
        operator = node.child_by_field_name("operator")
        if operator is not None and _text(operator) == "+" and any(
            side is not None and side.type in ("string_literal", "text_block")
            for side in (node.child_by_field_name("left"), node.child_by_field_name("right"))
        ):
            # String concatenation: one operand is a string literal.
            return "String"
        return None
    if kind == "method_invocation":
        return _factory_result_type(node)
    return None


#: ``Receiver.method`` -> the simple type a JDK static factory returns. Only
#: java.lang and java.util classes that need no import or that no repository
#: redefines in practice; a local variable of the receiver's name voids it.
_FACTORY_RESULTS = {
    ("List", "of"): "List", ("List", "copyOf"): "List",
    ("Set", "of"): "Set", ("Set", "copyOf"): "Set",
    ("Map", "of"): "Map", ("Map", "copyOf"): "Map", ("Map", "ofEntries"): "Map",
    ("Arrays", "asList"): "List",
    ("Collections", "emptyList"): "List", ("Collections", "singletonList"): "List",
    ("Collections", "unmodifiableList"): "List",
    ("Collections", "emptySet"): "Set", ("Collections", "singleton"): "Set",
    ("Collections", "unmodifiableSet"): "Set",
    ("Collections", "emptyMap"): "Map", ("Collections", "singletonMap"): "Map",
    ("Collections", "unmodifiableMap"): "Map",
    ("String", "valueOf"): "String", ("String", "format"): "String",
    ("String", "join"): "String",
    ("Long", "valueOf"): "Long", ("Long", "parseLong"): "long",
    ("Integer", "valueOf"): "Integer", ("Integer", "parseInt"): "int",
    ("Boolean", "valueOf"): "Boolean", ("Boolean", "parseBoolean"): "boolean",
    ("Double", "valueOf"): "Double", ("Double", "parseDouble"): "double",
}


def _factory_result_type(node) -> Optional[str]:
    """The type of ``List.of(...)``, ``String.valueOf(x)`` and the like, or None.

    Also ``x.toString()`` with no argument, which returns ``String`` on any
    receiver. Any other call result is unknown to a one-file reader.
    """
    receiver = node.child_by_field_name("object")
    name = node.child_by_field_name("name")
    if receiver is None or name is None:
        return None
    method = _text(name)
    if method == "toString" and argument_count(node) == 0:
        return "String"
    if receiver.type != "identifier":
        return None
    owner = _text(receiver)
    result = _FACTORY_RESULTS.get((owner, method))
    if result is None:
        return None
    found, _ = _local_lookup(receiver, owner)
    if found or _field_type(receiver, owner) is not None:
        return None
    return result


def _field_type(node, name: str) -> Optional[str]:
    """The declared type of the field *name* of the class body around *node*.

    Only the nearest class body is read: there a field hides every outer name.
    None when that class declares no such field (inherited, an outer class's,
    a captured local), or its type is an array or not modelled.
    """
    body = node.parent
    while body is not None and body.type not in (
        "class_body", "interface_body", "enum_body", "annotation_type_body",
    ):
        body = body.parent
    if body is None:
        return None
    hit = _block_declarations(body, "class_body").get(name)
    return hit[1] if hit is not None else None


def argument_types(call_node) -> list[Optional[str]]:
    """One entry per argument: its declared simple type name, or None.

    Filled only from literals, ``new T(...)``, simple casts, identifiers bound
    to a typed parameter, local variable or field of the enclosing class, a
    string concatenation, and the JDK factories of ``_FACTORY_RESULTS``
    (``List.of(...)``). Any other method-call result, an inherited field,
    ``var``, a ternary, a lambda or anything else is None: the overload chooser
    must not guess from it.
    """
    arguments = call_node.child_by_field_name("arguments")
    if arguments is None:
        return []
    return [
        _argument_type(child) for child in arguments.named_children
        if child.type not in _COMMENT_TYPES
    ]


def call_extra(call_node, receiver: Optional[str]) -> dict:
    """The edge ``extra`` entries a Java ``method_invocation`` adds."""
    extra: dict = {}
    argc = argument_count(call_node)
    if argc is not None:
        extra["argc"] = argc
    if receiver == "super":
        extra["super_scope"] = super_call_scope(call_node) or "named"
    types = argument_types(call_node)
    if any(item is not None for item in types):
        extra["arg_types"] = types
    extra.update(chain_extra(call_node))
    return extra


#: On a call made on another call's result (``a.b().c()`` for ``c``): where the
#: inner call's method name starts, which is what that call's edge carries
#: under ``CHAIN_LINK_KEY``.
CHAIN_RECEIVER_KEY = "java_chain_receiver"
#: On a call whose result another call is made on: where its method name starts.
CHAIN_LINK_KEY = "java_chain_link"
#: Set on a call edge ``resolve_call_chains`` bound, with the name it replaced.
CHAIN_BOUND_KEY = "java_chain_resolved"


def _unwrapped(node):
    while (
        node is not None and node.type == "parenthesized_expression"
        and len(node.named_children) == 1
    ):
        node = node.named_children[0]
    return node


def chain_extra(call_node) -> dict:
    """The links that tie ``a.b().c()``'s two call edges together.

    The declared return type of ``b`` says which class answers ``c``, but only
    the graph knows which ``b`` was called. Each edge of the pair records the
    byte the inner method name starts at, so a later pass can find one from the
    other without parsing again.
    """
    extra: dict = {}
    if call_node.type != "method_invocation":
        return extra
    receiver = _unwrapped(call_node.child_by_field_name("object"))
    if receiver is not None and receiver.type == "method_invocation":
        inner_name = receiver.child_by_field_name("name")
        if inner_name is not None:
            extra[CHAIN_RECEIVER_KEY] = inner_name.start_byte
    outer = call_node.parent
    while outer is not None and outer.type == "parenthesized_expression":
        outer = outer.parent
    if outer is not None and outer.type == "method_invocation":
        if _unwrapped(outer.child_by_field_name("object")) == call_node:
            name = call_node.child_by_field_name("name")
            if name is not None:
                extra[CHAIN_LINK_KEY] = name.start_byte
    return extra


#: The suffix that tells same-named definitions of one file apart.
_COLLISION_SUFFIX = re.compile(r":S[0-9a-f]{12}(?::\d+)?$")
#: On a Java class node: ``{field name: declared type}`` of the fields a
#: subclass can use by their bare name (every field that is not private).
FIELDS_KEY = "java_fields"
#: Evidence kind, and the edge key it becomes, of a call whose receiver is a
#: plain name that nothing in its file declares.
UNDECLARED_RECEIVER = "undeclared_receiver"
UNDECLARED_RECEIVER_KEY = "receiver_undeclared"
#: Set on a call edge ``inherited_field_call_updates`` bound, with the name it
#: replaced; ``INHERITED_FIELD_OWNER_KEY`` names the class declaring the field.
INHERITED_FIELD_BOUND_KEY = "inherited_field_resolved"
INHERITED_FIELD_OWNER_KEY = "inherited_field_owner"

#: Syntax nodes that give a name to a variable, a parameter or a constant.
NAME_DECLARING_TYPES = frozenset({
    "variable_declarator", "formal_parameter", "catch_formal_parameter", "resource",
    "enhanced_for_statement", "instanceof_expression", "enum_constant",
    "lambda_expression", "inferred_parameters", "type_pattern",
    "record_pattern_component",
})


def declared_names(node) -> list[str]:
    """The names one of ``NAME_DECLARING_TYPES`` declares."""
    if node.type == "lambda_expression":
        parameters = node.child_by_field_name("parameters")
        found = [parameters] if parameters is not None else []
    elif node.type in ("inferred_parameters", "type_pattern", "record_pattern_component"):
        found = list(node.named_children)
    else:
        name = node.child_by_field_name("name")
        found = [name] if name is not None else []
    return [
        item.text.decode("utf-8", errors="replace")
        for item in found if item.type == "identifier"
    ]


def inheritable_fields(class_node) -> dict[str, str]:
    """``{name: declared type}`` of the fields of a class that are not private."""
    body = class_node.child_by_field_name("body")
    fields: dict[str, str] = {}
    for member in body.named_children if body is not None else ():
        if member.type != "field_declaration":
            continue
        type_node = member.child_by_field_name("type")
        if type_node is None or any(
            keyword.type == "private"
            for modifiers in member.children if modifiers.type == "modifiers"
            for keyword in modifiers.children
        ):
            continue
        type_text = type_node.text.decode("utf-8", errors="replace")
        for declarator in member.named_children:
            if declarator.type != "variable_declarator":
                continue
            name = declarator.child_by_field_name("name")
            if name is None:
                continue
            dimensions = declarator.child_by_field_name("dimensions")
            fields[name.text.decode("utf-8", errors="replace")] = type_text + (
                dimensions.text.decode("utf-8", errors="replace")
                if dimensions is not None else ""
            )
    return fields


def may_use_inherited_field(call_node) -> bool:
    """Is this call written where a bare name can be an inherited field?

    Its nearest type body must be a class's own (an anonymous class has a
    supertype this file may not show, an enum or interface inherits no field
    from a class), and that class or one around it must extend something.
    """
    node = call_node.parent
    nearest = True
    while node is not None:
        if node.type in (
            "class_body", "interface_body", "enum_body", "annotation_type_body",
            "record_declaration",
        ):
            owner = node.parent if node.type != "record_declaration" else node
            if nearest and (owner is None or owner.type != "class_declaration"):
                return False
            nearest = False
            if (
                owner is not None and owner.type == "class_declaration"
                and owner.child_by_field_name("superclass") is not None
            ):
                return True
        node = node.parent
    return False


def parameter_count(params: Optional[str]) -> Optional[int]:
    """Number of parameters in a stored Java parameter list, or None if unsure.

    ``params`` is the text the parser stored, parentheses included. A variable
    arity parameter (``String...``), a comment or an unbalanced list gives
    None: arity then says nothing about which declaration a call means.
    """
    if params is None:
        return None
    text = params.strip()
    if not (text.startswith("(") and text.endswith(")")):
        return None
    body = text[1:-1]
    if "..." in body or "//" in body or "/*" in body:
        return None
    if not body.strip():
        return 0
    depth = 0
    in_string = False
    escaped = False
    count = 1
    for char in body:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in _OPEN:
            depth += 1
        elif char in _CLOSE:
            depth -= 1
            if depth < 0:
                return None
        elif char == "," and depth == 0:
            count += 1
    if depth != 0 or in_string:
        return None
    return count


def self_call_impossible(
    conn: sqlite3.Connection, caller: str, extra: Mapping[str, Any],
) -> bool:
    """Whether a call that names its own caller cannot be a recursive call.

    True for a method reference (``this::visit`` inside ``visit``) and for a
    call whose argument count differs from the caller's fixed parameter count,
    which then reaches an overload declared elsewhere (an ancestor).
    """
    if extra.get("call_syntax") == "method_reference":
        return True
    argc = extra.get("argc")
    if not isinstance(argc, int) or isinstance(argc, bool):
        return False
    row = conn.execute(
        "SELECT params FROM nodes WHERE qualified_name = ?", (caller,),
    ).fetchone()
    if row is None:
        return False
    count = parameter_count(row[0])
    return count is not None and count != argc


def _impossible_self_call(params: Optional[str], extra: Mapping[str, Any]) -> bool:
    if extra.get("call_syntax") == "method_reference":
        return True
    argc = extra.get("argc")
    if not isinstance(argc, int) or isinstance(argc, bool):
        return False
    count = parameter_count(params)
    return count is not None and count != argc


def _wrong_arity(params: Optional[str], extra: Mapping[str, Any]) -> bool:
    """Whether a call of known argument count cannot be to this fixed-arity method."""
    argc = extra.get("argc")
    if not isinstance(argc, int) or isinstance(argc, bool):
        return False
    count = parameter_count(params)
    return count is not None and count != argc


def drop_wrong_arity_candidates(
    conn: sqlite3.Connection, candidates: Sequence[str], extra: Mapping[str, Any],
) -> list[str]:
    """The candidates a Java call of known argument count can still mean.

    A method with a fixed parameter count that differs from the call's argument
    count is not applicable, so it cannot be the callee; the call reaches an
    overload the graph does not hold (an inherited or injected client's).
    Variable-arity and unreadable parameter lists, and candidates that are not
    methods, stay.
    """
    argc = extra.get("argc")
    if not isinstance(argc, int) or isinstance(argc, bool) or not candidates:
        return list(candidates)
    placeholders = ",".join("?" for _ in candidates)
    rows = conn.execute(
        "SELECT qualified_name, params, kind FROM nodes "  # nosec B608
        f"WHERE qualified_name IN ({placeholders})",
        tuple(candidates),
    ).fetchall()
    wrong = {
        row[0] for row in rows
        if row[2] in ("Function", "Test") and _wrong_arity(row[1], extra)
    }
    return [candidate for candidate in candidates if candidate not in wrong]


def unbind_impossible_self_calls(nodes: Sequence[Any], edges: list, qualify: Callable) -> list:
    """Give a Java call that cannot reach its bound method back its bare name.

    The parse-time same-file binder names the caller for ``getObject(a, b)``
    inside the one-parameter ``getObject(s)`` (the two-parameter overload is
    inherited) and for ``this::visit`` inside ``visit``. It likewise names the
    one-parameter ``getObject(s)`` for a ``getObject(a, b)`` written anywhere in
    the class: a call whose argument count differs from the only declaration's
    fixed parameter count is not a call to it (Java overload resolution needs an
    applicable method), so it reaches an inherited or injected overload. The
    graph pass then decides again with the inheritance data. A name two
    definitions share is left to the store's collision handling.
    """
    params: dict[str, Optional[str]] = {}
    names: dict[str, str] = {}
    shared: set[str] = set()
    for node in nodes:
        if node.language == "java" and node.kind in ("Function", "Test"):
            qualified = qualify(node)
            if qualified in params:
                shared.add(qualified)
            params[qualified] = node.params
            names[qualified] = node.name
    if not params:
        return edges
    out = []
    for edge in edges:
        if (
            edge.kind == "CALLS"
            and edge.target in params
            and edge.target not in shared
            and (
                _impossible_self_call(params[edge.target], edge.extra or {})
                if edge.source == edge.target
                else _wrong_arity(params[edge.target], edge.extra or {})
            )
        ):
            edge = type(edge)(
                kind=edge.kind, source=edge.source, target=names[edge.target],
                file_path=edge.file_path, line=edge.line, extra=edge.extra,
            )
        out.append(edge)
    return out


def select_overload(
    argc: object, declarations: Mapping[str, Optional[str]],
) -> Optional[str]:
    """The one declaration whose parameter count equals *argc*, else None.

    *declarations* maps each overload's qualified name to its stored parameter
    list. Every declaration must be readable and fixed-arity: a variable-arity
    candidate could answer a call of any length, and an unreadable one could
    be the match. Two declarations of the same arity stay undecided, because
    only argument types tell them apart.
    """
    if not isinstance(argc, int) or isinstance(argc, bool) or len(declarations) < 2:
        return None
    matching: list[str] = []
    for qualified, params in declarations.items():
        count = parameter_count(params)
        if count is None:
            return None
        if count == argc:
            matching.append(qualified)
    return matching[0] if len(matching) == 1 else None

_PRIMITIVES = {
    # primitive -> primitives it widens to (itself included)
    "byte": {"byte", "short", "int", "long", "float", "double"},
    "short": {"short", "int", "long", "float", "double"},
    "char": {"char", "int", "long", "float", "double"},
    "int": {"int", "long", "float", "double"},
    "long": {"long", "float", "double"},
    "float": {"float", "double"},
    "double": {"double"},
    "boolean": {"boolean"},
}
_BOXES = {
    "Byte": "byte", "Short": "short", "Character": "char", "Integer": "int",
    "Long": "long", "Float": "float", "Double": "double", "Boolean": "boolean",
}
_COLLECTIONS = frozenset({
    "List", "ArrayList", "LinkedList", "Set", "HashSet", "LinkedHashSet", "TreeSet",
    "SortedSet", "Map", "HashMap", "LinkedHashMap", "TreeMap", "SortedMap",
    "ConcurrentHashMap", "Collection", "Queue", "Deque", "ArrayDeque", "Iterable",
})


_ITERABLE = ("Collection", "Iterable")
#: JDK collection type -> the other names in ``_COLLECTIONS`` it is a subtype of.
_COLLECTION_SUPERTYPES: dict[str, tuple[str, ...]] = {
    "Iterable": (),
    "Collection": ("Iterable",),
    "List": _ITERABLE,
    "ArrayList": ("List", *_ITERABLE),
    "LinkedList": ("List", "Deque", "Queue", *_ITERABLE),
    "Set": _ITERABLE,
    "HashSet": ("Set", *_ITERABLE),
    "LinkedHashSet": ("HashSet", "Set", *_ITERABLE),
    "SortedSet": ("Set", *_ITERABLE),
    "TreeSet": ("SortedSet", "Set", *_ITERABLE),
    "Queue": _ITERABLE,
    "Deque": ("Queue", *_ITERABLE),
    "ArrayDeque": ("Deque", "Queue", *_ITERABLE),
    "Map": (),
    "HashMap": ("Map",),
    "LinkedHashMap": ("HashMap", "Map"),
    "SortedMap": ("Map",),
    "TreeMap": ("SortedMap", "Map"),
    "ConcurrentHashMap": ("Map",),
}


def split_parameters(params: Optional[str]) -> Optional[list[str]]:
    """The text of each parameter of a stored Java parameter list, or None."""
    if parameter_count(params) is None or params is None:
        return None
    body = params.strip()[1:-1]
    if not body.strip():
        return []
    parts: list[str] = []
    depth = 0
    start = 0
    for index, char in enumerate(body):
        if char in _OPEN:
            depth += 1
        elif char in _CLOSE:
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(body[start:index])
            start = index + 1
    parts.append(body[start:])
    return parts


def parameter_type(parameter: str) -> Optional[str]:
    """The simple type name of one stored parameter (``final List<A> xs`` -> ``List``).

    None for arrays, qualified names and anything else not modelled.
    """
    text = re.sub(r"@\w+(\([^)]*\))?", " ", parameter)
    text = re.sub(r"\bfinal\b", " ", text).strip()
    depth = 0
    cut = -1
    for index, char in enumerate(text):
        if char in "<([":
            depth += 1
        elif char in ">)]":
            depth -= 1
        elif char.isspace() and depth == 0:
            cut = index
    if cut < 0:
        return None
    declared = text[:cut].strip()
    declared = re.sub(r"<.*>", "", declared).strip()
    return declared if re.fullmatch(r"[A-Za-z_]\w*", declared) else None


#: What ``declared`` answers for a name only nested classes carry.
NESTED_ONLY = "nested"


def _kinds(name: str, declared: Callable[[str], object]) -> tuple[str, ...]:
    """Every kind *name* may be: ``prim:int``, ``box:int``, ``string``, ``coll``,
    ``null``, ``repo`` or ``other``.

    One kind, except for a JDK name the repository also gives a top-level class
    (its own ``Collection``): one file may mean either, so both are returned
    and a caller must hold for both. A nested class (``Dto.List``) carries its
    simple name only inside its outer class, so it leaves the JDK name alone
    (round 16).
    """
    if name == "null":
        return ("null",)
    if name in _PRIMITIVES:
        return (f"prim:{name}",)
    if name in _BOXES:
        jdk = f"box:{_BOXES[name]}"
    elif name == "String":
        jdk = "string"
    elif name in _COLLECTIONS:
        jdk = "coll"
    else:
        # The repository declares a class of this name: it is not the JDK's.
        return ("repo",) if declared(name) else ("other",)
    known = declared(name)
    if known and known != NESTED_ONLY:
        return (jdk, "repo")
    return (jdk,)


def provably_inapplicable(
    arg: str, parameter: Optional[str], declared: Callable[[str], object],
) -> bool:
    """Whether an argument of type *arg* can never be passed for *parameter*.

    Only a few certain cases: a primitive, boxed, ``String`` or ``null``
    argument against a parameter type it cannot convert to (another primitive
    it does not widen to, a different box, ``String``, a collection or a class
    the repository declares), a collection against a primitive, box or
    ``String``, and any other class against a primitive, box or ``String``.
    Widening and boxing keep the candidate. Anything else (a parameter of a
    supertype such as ``Object`` or ``Collection``, a type variable, a type the
    graph does not know) is applicable.
    """
    if parameter is None:
        return False
    return all(
        _inapplicable(a, p, arg, parameter)
        for a in _kinds(arg, declared) for p in _kinds(parameter, declared)
    )


def _inapplicable(a: str, p: str, arg: str, parameter: str) -> bool:
    """``provably_inapplicable`` for one reading of each name's kind."""
    if p == "other":
        return False
    if a == "null":
        return p.startswith("prim:")
    jdk_value = p.startswith(("prim:", "box:")) or p == "string"
    if a.startswith(("prim:", "box:")):
        source = a.split(":", 1)[1]
        if p.startswith("prim:"):
            return p.split(":", 1)[1] not in _PRIMITIVES[source]
        if p.startswith("box:"):
            return a.startswith("box:") and p != a or (
                a.startswith("prim:") and p.split(":", 1)[1] != source
            )
        return p in ("string", "coll", "repo")
    if a == "string":
        return p != "string"
    if a == "coll":
        if p == "coll":
            # Both are JDK collection types, whose hierarchy is fixed: a
            # ``Map`` is never a ``List``, nor a ``Collection`` a ``Set``.
            return parameter != arg and parameter not in _COLLECTION_SUPERTYPES.get(arg, ())
        return jdk_value or p == "repo"
    if a == "repo":
        return jdk_value
    # Any other declared class (``Properties``, ``LocalDate``): never a
    # ``String``, a primitive or a box. A name in capitals may be a type
    # variable, and ``Object`` is left unjudged as the type that says nothing.
    return jdk_value and not arg.isupper() and arg != "Object"


class OverloadChooser:
    """Picks the overload a call means from its argument count, when certain.

    ``inheritance`` builds the graph's ``InheritanceIndex`` on first need. A
    call is bound only when every one of these holds:

    * the call recorded its argument count (a Java ``method_invocation``);
    * the candidates are declarations of one name in one class, at least two of
      them, none nested in another method (a method of an anonymous or local
      class is no member of the class that holds it);
    * no known superclass declares that name, since an inherited overload of
      the same arity could be the one called;
    * exactly one candidate takes that many parameters (see
      ``select_overload``).
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        inheritance: Callable[[], Any],
    ) -> None:
        self._conn = conn
        self._inheritance = inheritance
        self._chosen: dict[tuple[object, ...], Optional[str]] = {}
        self._declared: dict[str, object] = {}

    def _is_declared(self, name: str) -> object:
        """Whether the repository declares a Java class of this simple name.

        ``NESTED_ONLY`` when every such class is nested in another.
        """
        if name not in self._declared:
            row = self._conn.execute(
                "SELECT MIN(parent_name IS NOT NULL AND parent_name != '') FROM nodes "
                "WHERE kind = 'Class' AND name = ? AND language = 'java'", (name,),
            ).fetchone()
            self._declared[name] = (
                False if row is None or row[0] is None
                else NESTED_ONLY if row[0] else True
            )
        return self._declared[name]

    def choose(self, extra: Mapping[str, Any], candidates: Sequence[str]) -> Optional[str]:
        argc = extra.get("argc")
        if not isinstance(argc, int) or isinstance(argc, bool) or len(candidates) < 2:
            return None
        arg_types = extra.get("arg_types")
        types: Optional[tuple[Optional[str], ...]] = None
        if isinstance(arg_types, list) and len(arg_types) == argc and all(
            item is None or isinstance(item, str) for item in arg_types
        ):
            types = tuple(arg_types)
        key = (argc, types, tuple(sorted(candidates)))
        if key not in self._chosen:
            self._chosen[key] = self._choose(argc, key[2], types)
        return self._chosen[key]

    def _choose(
        self, argc: int, candidates: tuple[str, ...],
        arg_types: Optional[tuple[Optional[str], ...]] = None,
    ) -> Optional[str]:
        placeholders = ",".join("?" for _ in candidates)
        rows = self._conn.execute(
            "SELECT qualified_name, name, params, parent_name, file_path, line_start, "  # nosec B608
            f"line_end, language, kind FROM nodes WHERE qualified_name IN ({placeholders})",
            candidates,
        ).fetchall()
        if len(rows) != len(candidates):
            return None
        if {(r["file_path"], r["parent_name"], r["name"], r["language"]) for r in rows} != {
            (rows[0]["file_path"], rows[0]["parent_name"], rows[0]["name"], "java"),
        }:
            return None
        if any(r["kind"] not in ("Function", "Test") or not r["parent_name"] for r in rows):
            return None
        # A declaration inside another method belongs to an anonymous or local
        # class, which the receiver's type does not name.
        for row in rows:
            nested = self._conn.execute(
                "SELECT 1 FROM nodes WHERE file_path = ? "
                "AND kind IN ('Function', 'Test') AND qualified_name != ? "
                "AND line_start <= ? AND line_end >= ? LIMIT 1",
                (row["file_path"], row["qualified_name"], row["line_start"], row["line_end"]),
            ).fetchone()
            if nested is not None:
                return None
        owner = rows[0]["qualified_name"].rpartition(".")[0]
        inheritance = self._inheritance()
        if inheritance.is_class(owner) and inheritance.ancestor_declares(
            owner, rows[0]["name"],
        ):
            return None
        declarations = {r["qualified_name"]: r["params"] for r in rows}
        chosen = select_overload(argc, declarations)
        if chosen is not None:
            return chosen
        return self._by_argument_types(argc, declarations, arg_types)

    def choose_declared(
        self, extra: Mapping[str, Any], declarations: Mapping[str, Optional[str]],
    ) -> Optional[str]:
        """The declaration of one class a call means, from argument count then types.

        For callers that already know the class (a Spring-injected receiver) and
        so have no inherited-overload question to answer.
        """
        argc = extra.get("argc")
        if not isinstance(argc, int) or isinstance(argc, bool) or len(declarations) < 2:
            return None
        chosen = select_overload(argc, declarations)
        if chosen is not None:
            return chosen
        arg_types = extra.get("arg_types")
        if isinstance(arg_types, list) and len(arg_types) == argc and all(
            item is None or isinstance(item, str) for item in arg_types
        ):
            return self._by_argument_types(argc, declarations, tuple(arg_types))
        return None

    def _by_argument_types(
        self, argc: int, declarations: Mapping[str, Optional[str]],
        arg_types: Optional[tuple[Optional[str], ...]],
    ) -> Optional[str]:
        """Among overloads of the call's arity, the one no argument rules out.

        A candidate goes only when some argument of known type provably cannot
        be passed for its parameter (see ``provably_inapplicable``); the call
        binds when one candidate is left. An argument of unknown type rules
        nothing out, and it cannot make the one candidate left inapplicable in
        code that compiles (round 16; every type had to be known before).
        """
        if arg_types is None or all(item is None for item in arg_types):
            return None
        parameters: dict[str, list[Optional[str]]] = {}
        for qualified, params in declarations.items():
            count = parameter_count(params)
            if count is None:
                return None
            if count != argc:
                continue
            parts = split_parameters(params)
            if parts is None:
                return None
            parameters[qualified] = [parameter_type(part) for part in parts]
        remaining = [
            qualified for qualified, declared_types in parameters.items()
            if not any(
                provably_inapplicable(arg, declared_type, self._is_declared)
                for arg, declared_type in zip(arg_types, declared_types)
                if arg is not None
            )
        ]
        return remaining[0] if len(remaining) == 1 else None


_NO_CHAIN_TYPES = frozenset({
    "void", "var", "Object", "String", *_PRIMITIVES, *_BOXES,
})


def _returned_class(return_type: Optional[str]) -> Optional[str]:
    """The class name a stored Java return type states, or None.

    ``Feed`` and ``Feed.Builder`` are classes. A primitive, an array, a type
    variable (``T``, ``PK``: all capitals) and a package-qualified name are not
    followed, and a generic type gives its raw class (``Page<Feed>`` is a
    ``Page``; nothing is said about what a ``List`` holds).
    """
    if not return_type:
        return None
    text = return_type.strip()
    if text.endswith("]") or "..." in text:
        return None
    text = re.sub(r"@\w+(\([^)]*\))?\s*", "", text)
    text = text.split("<", 1)[0].strip()
    if not re.fullmatch(r"[A-Z]\w*(\.[A-Z]\w*)*", text):
        return None
    last = text.rpartition(".")[2]
    if last in _NO_CHAIN_TYPES or last.isupper():
        return None
    return text


#: On a bare call in a file whose ``import static pkg.Cls.*`` of repository
#: classes may answer it: those classes' qualified names.
STATIC_SCOPE_KEY = "static_import_scope"


def static_import_candidates(
    extra: Mapping[str, Any], name: str, caller_class: str, inheritance: Any,
) -> list[str]:
    """The methods a wildcard static import gives a bare ``name()`` call.

    Java looks a bare call up in the calling class, the classes around it and
    everything they inherit before any static import. So the import answers
    only when none of those can hold the name: each must be known to the graph
    all the way up, interfaces included, and declare no such method. Then the
    one imported class that has the name answers, with its own declarations of
    it or the one it inherits. Empty when unsure, or when two imported classes
    have the name.
    """
    imported = extra.get(STATIC_SCOPE_KEY)
    if not isinstance(imported, list) or not imported:
        return []
    scope = caller_class
    while inheritance.is_class(scope):
        if inheritance.method_of(scope, name) or inheritance.may_inherit(scope, name):
            return []
        scope = scope.rpartition(".")[0]
    answers: list[list[str]] = []
    for owner in imported:
        if not isinstance(owner, str) or not inheritance.is_class(owner):
            return []
        found = inheritance.overloads_of(owner, name)
        if not found:
            inherited = inheritance.inherited_method(owner, name)
            found = [inherited] if inherited else []
        if found:
            answers.append(found)
    return answers[0] if len(answers) == 1 else []


#: An edge carrying one of these belongs to another pass, which decides it
#: again from its own facts; a chain binding there would be undone or fought.
_OTHER_OWNER_KEYS = (
    "spring_resolved", "jooq_resolved", "collision_endpoint", "claimed_endpoint",
    "inherited_endpoint", "overload_by_arity",
)
#: What an unbound edge carries about candidates it could not choose between.
_SPENT_ON_BIND_KEYS = (
    "ambiguous_targets", "ambiguous_target_count", "ambiguous_targets_truncated",
    "unresolved_targets", "unresolved_target_count", "unresolved_targets_truncated",
    "bare_call_target",
)


def chain_call_updates(
    conn: sqlite3.Connection, inheritance: Any,
) -> list[tuple[str, str, int]]:
    """Bind ``a.b().c()``'s ``c`` through the return type ``b`` declares.

    For each Java call made on another call's result: when the inner call is
    bound to a method node whose declared return type names one class of the
    repository (read where that method is declared), the outer call means that
    class's method of the name, or the one it inherits. Overloads are told
    apart by argument count, then by argument types; an unsure choice binds
    nothing. Chains settle link by link, so ``x.a().b().c()`` follows through.

    Every pass decides each chained call again from the stored facts and takes
    back a binding that no longer holds. The return type outranks a method that
    merely shares the name and the file (``feeds.latest().title()`` inside a
    class with its own ``title``), so such a binding is replaced; an edge
    another resolver owns is left alone.

    Returns ``(target, extra, edge id)`` for each edge to rewrite.
    """
    rows = conn.execute(
        "SELECT id, target_qualified, file_path, extra FROM edges "
        "WHERE kind = 'CALLS' AND (extra LIKE ? OR extra LIKE ?)",
        (f'%"{CHAIN_RECEIVER_KEY}"%', f'%"{CHAIN_LINK_KEY}"%'),
    ).fetchall()
    if not rows:
        return []
    edges: dict[int, dict] = {}
    by_link: dict[tuple[str, int], int] = {}
    outers: list[int] = []
    for row in rows:
        try:
            extra = json.loads(row["extra"] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(extra, dict):
            continue
        edges[row["id"]] = {
            "target": row["target_qualified"], "file": row["file_path"], "extra": extra,
            "changed": False,
        }
        link = extra.get(CHAIN_LINK_KEY)
        if isinstance(link, int):
            key = (row["file_path"], link)
            # Two edges for one call site would make the link say nothing.
            by_link[key] = -1 if key in by_link else row["id"]
        if isinstance(extra.get(CHAIN_RECEIVER_KEY), int):
            outers.append(row["id"])

    methods: dict[str, Optional[tuple[str, Optional[str], Optional[str]]]] = {}

    def method(qualified: str) -> Optional[tuple[str, Optional[str], Optional[str]]]:
        """(file, return type, params) of a Java method node, None otherwise."""
        if qualified not in methods:
            found = conn.execute(
                "SELECT file_path, return_type, params FROM nodes WHERE qualified_name = ? "
                "AND kind IN ('Function', 'Test') AND language = 'java'",
                (qualified,),
            ).fetchone()
            methods[qualified] = (
                (found["file_path"], found["return_type"], found["params"])
                if found is not None else None
            )
        return methods[qualified]

    def owner_class(type_name: str, context_file: str) -> Optional[str]:
        head, _, rest = type_name.partition(".")
        owner = inheritance.resolve_type(head, context_file, "java")
        if owner is None or not rest:
            return owner
        nested = f"{owner}.{rest}"
        return nested if inheritance.is_class(nested) else None

    def member(owner: str, name: str, extra: Mapping[str, Any]) -> Optional[str]:
        declared = inheritance.overloads_of(owner, name)
        if not declared:
            inherited = inheritance.inherited_method(owner, name)
            if inherited is None:
                return None
            declared = inheritance.overloads_of(inherited.rpartition(".")[0], name) or [
                inherited
            ]
        declarations = {q: (method(q) or ("", None, None))[2] for q in declared}
        if len(declarations) == 1:
            only = next(iter(declarations))
            return None if _wrong_arity(declarations[only], extra) else only
        return chooser.choose_declared(extra, declarations)

    chooser = OverloadChooser(conn, lambda: inheritance)

    def bare_name(edge: dict) -> str:
        kept = edge["extra"].get(CHAIN_BOUND_KEY)
        if isinstance(kept, str) and kept:
            return kept
        return re.split(r"::|\.", edge["target"])[-1]

    def decide(edge: dict) -> Optional[str]:
        inner_id = by_link.get((edge["file"], edge["extra"][CHAIN_RECEIVER_KEY]), -1)
        inner = edges.get(inner_id)
        if inner is None:
            return None
        called = method(inner["target"])
        if called is None:
            return None
        type_name = _returned_class(called[1])
        if type_name is None:
            return None
        owner = owner_class(type_name, called[0])
        if owner is None:
            return None
        return member(owner, bare_name(edge), edge["extra"])

    # A chain binds from its first call outwards; each round can settle one
    # more link, and a round that changes nothing ends the pass.
    for _ in range(32):
        moved = False
        for edge_id in outers:
            edge = edges[edge_id]
            mine = CHAIN_BOUND_KEY in edge["extra"]
            if not mine and any(key in edge["extra"] for key in _OTHER_OWNER_KEYS):
                continue
            name = bare_name(edge)
            target = decide(edge)
            if target is not None:
                if edge["target"] != target or not mine:
                    extra = dict(edge["extra"])
                    extra[CHAIN_BOUND_KEY] = name
                    for key in _SPENT_ON_BIND_KEYS:
                        extra.pop(key, None)
                    edge["target"], edge["extra"] = target, extra
                    edge["changed"] = moved = True
            elif mine:
                extra = dict(edge["extra"])
                del extra[CHAIN_BOUND_KEY]
                edge["target"], edge["extra"] = name, extra
                edge["changed"] = moved = True
        if not moved:
            break

    return [
        (edge["target"], json.dumps(edge["extra"]), edge_id)
        for edge_id, edge in edges.items() if edge["changed"]
    ]


def inherited_field_call_updates(
    conn: sqlite3.Connection, inheritance: Any,
) -> list[tuple[str, str, int]]:
    """Bind ``field.m()`` when ``field`` is declared by a superclass.

    The parser marks a call whose receiver is a plain name nothing in the file
    declares. Such a name is a field the calling class inherits, or one a class
    around it inherits. When every class on the way up is one the graph holds
    and one of them declares the field with a class of the repository as its
    type (read where the field is declared), the call means that class's
    method of the name, or the one it inherits. Overloads are told apart as for
    a call chain; an unsure choice binds nothing.

    Every pass decides each marked call again from the stored facts and takes
    back a binding that no longer holds. A call another resolver bound is left
    alone.

    Returns ``(target, extra, edge id)`` for each edge to rewrite.
    """
    rows = conn.execute(
        "SELECT id, source_qualified, target_qualified, extra FROM edges "
        "WHERE kind = 'CALLS' AND extra LIKE ?",
        (f'%"{UNDECLARED_RECEIVER_KEY}"%',),
    ).fetchall()
    if not rows:
        return []
    chooser = OverloadChooser(conn, lambda: inheritance)
    params: dict[str, Optional[str]] = {}

    def declared_params(qualified: str) -> Optional[str]:
        if qualified not in params:
            found = conn.execute(
                "SELECT params FROM nodes WHERE qualified_name = ? "
                "AND kind IN ('Function', 'Test') AND language = 'java'",
                (qualified,),
            ).fetchone()
            params[qualified] = found["params"] if found is not None else None
        return params[qualified]

    def member(owner: str, name: str, extra: Mapping[str, Any]) -> Optional[str]:
        declared = inheritance.overloads_of(owner, name)
        if not declared:
            inherited = inheritance.inherited_method(owner, name)
            if inherited is None:
                return None
            declared = inheritance.overloads_of(inherited.rpartition(".")[0], name) or [
                inherited
            ]
        declarations = {qualified: declared_params(qualified) for qualified in declared}
        if len(declarations) == 1:
            only = next(iter(declarations))
            return None if _wrong_arity(declarations[only], extra) else only
        return chooser.choose_declared(extra, declarations)

    def decide(source: str, name: str, extra: Mapping[str, Any]) -> Optional[tuple[str, str]]:
        receiver = extra.get("receiver")
        if not isinstance(receiver, str) or not receiver:
            return None
        scope = _COLLISION_SUFFIX.sub("", source).rpartition(".")[0]
        while inheritance.is_class(scope):
            field = inheritance.inherited_field(scope, receiver)
            if field is not None:
                declaring, type_text = field
                type_name = _returned_class(type_text)
                if type_name is None:
                    return None
                head, _, rest = type_name.partition(".")
                owner = inheritance.resolve_type(
                    head, inheritance.class_file(declaring), "java",
                )
                if owner is not None and rest:
                    owner = f"{owner}.{rest}" if inheritance.is_class(f"{owner}.{rest}") else None
                if owner is None:
                    return None
                target = member(owner, name, extra)
                return (target, declaring) if target is not None else None
            if inheritance.field_lookup_unsure(scope, receiver):
                return None
            scope = scope.rpartition(".")[0]
        return None

    updates: list[tuple[str, str, int]] = []
    for row in rows:
        try:
            extra = json.loads(row["extra"] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(extra, dict) or not extra.get(UNDECLARED_RECEIVER_KEY):
            continue
        target = row["target_qualified"]
        mine = INHERITED_FIELD_BOUND_KEY in extra
        if not mine and (
            "::" in target or any(key in extra for key in _OTHER_OWNER_KEYS)
        ):
            continue
        kept = extra.get(INHERITED_FIELD_BOUND_KEY)
        name = kept if isinstance(kept, str) and kept else re.split(r"::|\.", target)[-1]
        decided = decide(row["source_qualified"], name, extra)
        if decided is not None:
            new_target, declaring = decided
            if target == new_target and extra.get(INHERITED_FIELD_OWNER_KEY) == declaring:
                continue
            extra[INHERITED_FIELD_BOUND_KEY] = name
            extra[INHERITED_FIELD_OWNER_KEY] = declaring
            for key in _SPENT_ON_BIND_KEYS:
                extra.pop(key, None)
            updates.append((new_target, json.dumps(extra), row["id"]))
        elif mine:
            del extra[INHERITED_FIELD_BOUND_KEY]
            extra.pop(INHERITED_FIELD_OWNER_KEY, None)
            updates.append((name, json.dumps(extra), row["id"]))
    return updates
