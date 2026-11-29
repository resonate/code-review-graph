"""Function members of an Ember ``extend`` / ``create`` / ``reopen`` object literal (round 14).

Classic Ember declares a class as an object literal::

    export default Component.extend({
      fetch() { ... },                    // shorthand method: the parser already models it
      dataMapping: (iv) => iv.name,       // ``key: function`` / arrow / generator: it did not
      onTap: function () { this.fetch(); },
    });

so ``this.dataMapping`` handed to ``.map(...)`` had no node to point at, and the
members written as ``key: function`` produced no ``Function`` node at all.

This module holds the pure, tree-sitter-free rules. The parser asks it two things:

* :func:`pair_member`: is this ``pair`` a ``key: <function>`` member of such a
  literal? The rules are narrow on purpose: the file must already show Ember
  evidence (the caller checks), the object literal is a direct argument of a
  call whose callee ends in ``.extend``, ``.create`` or ``.reopen``, the key is
  a plain identifier or a string that spells one, and the value is a function
  expression, an arrow function or a generator. A computed key, a spread, a
  ``.property(...)`` wrapper or a ``computed(...)`` value yields nothing.
* :func:`this_method_references`: a ``this.x`` passed as a value (``.map(this.x)``,
  ``debounce(this, this.x, 200)``) inside a member of such a literal, where ``x``
  is a function member of the SAME literal that is the only function of that name
  in the file. ``this`` is read only where it is the instance: the member's own
  function, an arrow function inside it, and the callback handed to
  ``computed`` / ``observer`` / ``on`` / ``.property`` / ``.observes``. A nested
  ``function`` expression or class rebinds ``this`` and is not entered.

No file other than the one parsed is read.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, Callable, Iterable, Optional

from .method_references import EXTRA_KEY, method_value_names

LITERAL_CALLEES = frozenset({"extend", "create", "reopen"})
_FUNCTION_VALUES = frozenset({"function_expression", "function", "generator_function"})
_MEMBER_VALUES = _FUNCTION_VALUES | {"arrow_function"}
#: Functions that rebind ``this`` for what is nested inside them.
_REBINDING = _FUNCTION_VALUES | {
    "function_declaration", "generator_function_declaration", "class", "class_declaration",
    "method_definition",
}
#: Wrappers whose callback Ember runs with ``this`` set to the instance.
_THIS_WRAPPERS = frozenset({"computed", "observer", "on", "property", "observes"})
_IDENT = re.compile(r"^[A-Za-z_$][\w$]*$")
#: A pre-order walk of one member body stops here.
_MAX_WALK = 20_000


def _text(node) -> str:
    return node.text.decode("utf-8", errors="replace")


def _callee_name(call) -> Optional[str]:
    fn = call.child_by_field_name("function")
    if fn is None:
        return None
    if fn.type == "member_expression":
        prop = fn.child_by_field_name("property")
        return _text(prop) if prop is not None else None
    if fn.type == "identifier":
        return _text(fn)
    return None


def literal_of(pair_or_method) -> bool:
    """Is the node a direct member of a literal given to ``.extend``, ``.create`` or ``.reopen``?"""
    obj = pair_or_method.parent
    if obj is None or obj.type != "object":
        return False
    args = obj.parent
    if args is None or args.type != "arguments":
        return False
    call = args.parent
    if call is None or call.type != "call_expression":
        return False
    fn = call.child_by_field_name("function")
    if fn is None or fn.type != "member_expression":
        return False
    prop = fn.child_by_field_name("property")
    return prop is not None and _text(prop) in LITERAL_CALLEES


def _in_actions(pair) -> bool:
    """Is the pair a member of the ``actions: {…}`` object of such a literal (round 16)?"""
    obj = pair.parent
    owner = obj.parent if obj is not None and obj.type == "object" else None
    if owner is None or owner.type != "pair" or owner.child_by_field_name("value") != obj:
        return False
    return _key_name(owner.child_by_field_name("key")) == "actions" and literal_of(owner)


def _key_name(key) -> Optional[str]:
    if key is None:
        return None
    if key.type in ("property_identifier", "identifier"):
        return _text(key)
    if key.type == "string":
        inner = _text(key)[1:-1]
        return inner if _IDENT.match(inner) else None
    return None


def pair_member(pair) -> Optional[tuple[str, Any]]:
    """``(key, function node)`` for ``key: function () {}`` in a literal, else None."""
    if pair.type != "pair" or not (literal_of(pair) or _in_actions(pair)):
        return None
    name = _key_name(pair.child_by_field_name("key"))
    value = pair.child_by_field_name("value")
    if name is None or value is None or value.type not in _MEMBER_VALUES:
        return None
    return name, value


def _is_accessor(method) -> bool:
    return any(c.type in ("get", "set") for c in method.children)


def _members(obj) -> list[tuple[str, Any, bool]]:
    """``(name, node, is_function_member)`` for each literal-keyed member of one literal.

    Every member is a place to read ``this`` from; only a function member (``key:
    function``, arrow, shorthand method that is not a getter or setter) is a target.
    """
    out: list[tuple[str, Any, bool]] = []
    for member in obj.children:
        if member.type == "pair":
            name = _key_name(member.child_by_field_name("key"))
            if name is not None:
                out.append((name, member, pair_member(member) is not None))
        elif member.type == "method_definition":
            name = _key_name(member.child_by_field_name("name"))
            if name is not None:
                out.append((name, member, not _is_accessor(member)))
    return out


def _this_scopes(member) -> list:
    """Nodes whose subtree reads ``this`` as the instance, for one literal member."""
    if member.type == "method_definition":
        body = member.child_by_field_name("body")
        return [body] if body is not None else []
    value = member.child_by_field_name("value")
    if value is None:
        return []
    if value.type in _FUNCTION_VALUES:
        return [value]
    if value.type == "arrow_function":
        return []  # its ``this`` is the module's, not the instance
    scopes: list = []
    if value.type == "call_expression":
        # ``key: computed('a', function () {})`` / ``observer(...)`` / ``on(...)``
        name = _callee_name(value)
        args = value.child_by_field_name("arguments")
        if name in _THIS_WRAPPERS and args is not None:
            scopes.extend(a for a in args.children if a.type in _FUNCTION_VALUES)
        # ``key: function () {}.property('a')`` / ``.observes('a')``
        fn = value.child_by_field_name("function")
        if (
            fn is not None and fn.type == "member_expression"
            and name in _THIS_WRAPPERS
            and fn.child_by_field_name("object") is not None
            and fn.child_by_field_name("object").type in _FUNCTION_VALUES
        ):
            scopes.append(fn.child_by_field_name("object"))
    return scopes


def _values_in(scope) -> Iterable[tuple[str, int]]:
    """``this.x`` value uses inside *scope*, not entering a function that rebinds ``this``."""
    stack = [(scope, True)]
    seen = 0
    while stack:
        node, is_root = stack.pop()
        seen += 1
        if seen > _MAX_WALK:
            return
        if not is_root and node.type in _REBINDING:
            continue
        yield from method_value_names(node, node.type, "javascript", "<literal>")
        stack.extend((c, False) for c in reversed(node.children))


def this_method_references(
    root,
    file_path: str,
    nodes: list,
    make_edge: Callable[..., object],
    qualify: Callable[[str], str],
) -> list:
    """REFERENCES edges for ``this.x`` values that name a function member of the same literal.

    *nodes* are the file's parsed nodes: ``x`` must be the only top-level ``Function``
    of that name, so ``file::x`` can only mean the member. *make_edge* builds an edge
    from ``(source, target, line)``; *qualify* maps a name to ``file::name``.
    """
    counts = Counter(
        n.name for n in nodes if n.kind == "Function" and not n.parent_name
    )
    edges: list = []
    seen: set[tuple[str, str, int]] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        stack.extend(node.children)
        if node.type != "object" or node.parent is None or node.parent.type != "arguments":
            continue
        call = node.parent.parent
        if call is None or call.type != "call_expression":
            continue
        fn = call.child_by_field_name("function")
        prop = fn.child_by_field_name("property") if fn is not None and (
            fn.type == "member_expression"
        ) else None
        if prop is None or _text(prop) not in LITERAL_CALLEES:
            continue
        members = _members(node)
        declared = Counter(name for name, _, _ in members)
        function_names = {name for name, _, is_function in members if is_function}
        targets = {
            n for n, k in declared.items()
            if k == 1 and n in function_names and counts.get(n, 0) == 1
        }
        if not targets:
            continue
        for name, member, is_function in members:
            scopes = _this_scopes(member)
            if not scopes:
                continue
            # A function member with a node of its own is the source; a callback handed
            # to ``computed`` / ``observer`` has none, so the file is.
            value = member.child_by_field_name("value")
            has_node = member.type == "method_definition" or (
                value is not None and value.type in _FUNCTION_VALUES
            )
            source = qualify(name) if is_function and has_node and name in targets else file_path
            for scope in scopes:
                for ref, line in _values_in(scope):
                    if ref not in targets:
                        continue
                    key = (source, ref, line)
                    if key in seen:
                        continue
                    seen.add(key)
                    edges.append(make_edge(source, qualify(ref), line))
    return edges


__all__ = ["EXTRA_KEY", "LITERAL_CALLEES", "pair_member", "this_method_references"]
