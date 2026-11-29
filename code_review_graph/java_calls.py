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
                if statement.type != "local_variable_declaration":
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


def _local_type(node, name: str) -> Optional[str]:
    """The declared type of the parameter or local variable *name* at *node*.

    Walks out through the enclosing scopes. None when the name is not found
    before the method ends (a field, which a local of the same name may shadow)
    or its type is ``var``, inferred or not modelled. Java forbids a local of
    the same name inside another, so the first hit is the visible one.
    """
    child = node
    parent = node.parent
    while parent is not None:
        kind = parent.type
        if kind in _TYPE_BODY_NODES:
            return None
        found, declared = False, None
        if kind in ("method_declaration", "constructor_declaration"):
            parameters = parent.child_by_field_name("parameters")
            if parameters is not None:
                found, declared = _declared_in_parameters(parameters, name)
            return declared if found else None
        if kind == "lambda_expression":
            parameters = parent.child_by_field_name("parameters")
            if parameters is not None:
                if parameters.type == "identifier":
                    if _text(parameters) == name:
                        return None
                elif parameters.type == "inferred_parameters":
                    if any(_text(c) == name for c in parameters.named_children):
                        return None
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
            return declared
        child = parent
        parent = parent.parent
    return None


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
        return _local_type(node, _text(node))
    return None


def argument_types(call_node) -> list[Optional[str]]:
    """One entry per argument: its declared simple type name, or None.

    Filled only from literals, ``new T(...)``, simple casts and identifiers
    bound to a typed parameter or local variable of the enclosing method. A
    method-call result, a field, ``var``, a ternary, a lambda or anything else
    is None: the overload chooser must not guess from it.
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
    return extra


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


def _kind(name: str, declared: Callable[[str], bool]) -> str:
    """``prim:int``, ``box:int``, ``string``, ``coll``, ``null``, ``repo`` or ``other``."""
    if name == "null":
        return "null"
    if name in _PRIMITIVES:
        return f"prim:{name}"
    if declared(name):
        # The repository declares a class of this name: it is not the JDK's.
        return "repo"
    if name in _BOXES:
        return f"box:{_BOXES[name]}"
    if name == "String":
        return "string"
    if name in _COLLECTIONS:
        return "coll"
    return "other"


def provably_inapplicable(
    arg: str, parameter: Optional[str], declared: Callable[[str], bool],
) -> bool:
    """Whether an argument of type *arg* can never be passed for *parameter*.

    Only a few certain cases: a primitive, boxed, ``String`` or ``null``
    argument against a parameter type it cannot convert to (another primitive
    it does not widen to, a different box, ``String``, a collection or a class
    the repository declares), a collection against a primitive, box or
    ``String``, and a class of the repository against a primitive, box or
    ``String``. Widening and boxing keep the candidate. Anything else (a
    supertype such as ``Object`` or ``Collection``, a type variable, a type the
    graph does not know) is applicable.
    """
    if parameter is None:
        return False
    a = _kind(arg, declared)
    p = _kind(parameter, declared)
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
        return jdk_value or p == "repo"
    if a == "repo":
        return jdk_value
    return False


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
        self._declared: dict[str, bool] = {}

    def _is_declared(self, name: str) -> bool:
        """Whether the repository declares a Java class of this simple name."""
        if name not in self._declared:
            self._declared[name] = self._conn.execute(
                "SELECT 1 FROM nodes WHERE kind = 'Class' AND name = ? "
                "AND language = 'java' LIMIT 1", (name,),
            ).fetchone() is not None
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

        Every argument type must be known, or the call stays ambiguous. A
        candidate goes only when some argument provably cannot be passed for
        its parameter (see ``provably_inapplicable``); the call binds when one
        candidate is left.
        """
        if arg_types is None or any(item is None for item in arg_types):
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
