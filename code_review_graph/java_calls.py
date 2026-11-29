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

import sqlite3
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


def call_extra(call_node, receiver: Optional[str]) -> dict:
    """The edge ``extra`` entries a Java ``method_invocation`` adds."""
    extra: dict = {}
    argc = argument_count(call_node)
    if argc is not None:
        extra["argc"] = argc
    if receiver == "super":
        extra["super_scope"] = super_call_scope(call_node) or "named"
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
        self._chosen: dict[tuple[object, tuple[str, ...]], Optional[str]] = {}

    def choose(self, extra: Mapping[str, Any], candidates: Sequence[str]) -> Optional[str]:
        argc = extra.get("argc")
        if not isinstance(argc, int) or isinstance(argc, bool) or len(candidates) < 2:
            return None
        key = (argc, tuple(sorted(candidates)))
        if key not in self._chosen:
            self._chosen[key] = self._choose(argc, key[1])
        return self._chosen[key]

    def _choose(self, argc: int, candidates: tuple[str, ...]) -> Optional[str]:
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
        return select_overload(argc, {r["qualified_name"]: r["params"] for r in rows})
