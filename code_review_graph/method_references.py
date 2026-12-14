"""Methods passed as values: ``self.run`` / ``this.onClick`` / ``this::process``.

A method that is handed to something else instead of being called is still used:
``executor.submit(self._fetch)``, ``Thread(target=self.run)``, ``callbacks =
[self.a, self.b]``, ``el.addEventListener("click", this.onClick)``,
``list.forEach(this::process)``. The call extractor sees no call there, so the
method looked unused and ``dead_code`` listed it. (Round 12, loop 10, task 7.)

The parser records the use as a ``REFERENCES`` edge (the kind it already writes for a
bare function name in a value position) from the enclosing function to
``<file>::<Class>.<method>``. Two rules keep it exact:

* The receiver must be ``self`` / ``cls`` (Python), ``this`` (JavaScript, TypeScript) or
  ``this`` / the enclosing class's own name (Java), and the expression must be the bare
  reference, not a call (``self.run()`` is already a call) and not a deeper chain
  (``self.a.b``).
* The edge is kept only when the same file declares that method on that class, and the
  method is not a property or getter (reading a property is not passing a function). A
  name the class does not declare (a data attribute such as ``self.callback``) records
  nothing.

This module has no tree-sitter dependency: it reads node types and text only.
"""

from __future__ import annotations

from typing import Iterable, Optional

#: Receivers that mean "the enclosing instance or class", by language.
_PY_RECEIVERS = frozenset({b"self", b"cls"})
_JS_LANGUAGES = frozenset({"javascript", "typescript", "tsx"})

#: Decorators / modifiers that make ``obj.name`` a property read rather than a function.
_PROPERTY_DECORATORS = frozenset({
    "property", "cached_property", "setter", "getter", "deleter",
})

EXTRA_KEY = "method_value"


def _text(node) -> str:
    return node.text.decode("utf-8", errors="replace")


def _py_member(node) -> Optional[str]:
    """``self.x`` / ``cls.x`` -> ``x``; anything else -> None."""
    if node is None or node.type != "attribute":
        return None
    obj = node.child_by_field_name("object")
    attr = node.child_by_field_name("attribute")
    if obj is None or attr is None or obj.type != "identifier":
        return None
    if obj.text not in _PY_RECEIVERS or attr.type != "identifier":
        return None
    return _text(attr)


def _js_member(node) -> Optional[str]:
    """``this.x`` -> ``x`` (not ``this.#x``, not ``this[x]``, not ``this.a.b``)."""
    if node is None or node.type != "member_expression":
        return None
    obj = node.child_by_field_name("object")
    prop = node.child_by_field_name("property")
    if obj is None or prop is None or obj.type != "this":
        return None
    if prop.type != "property_identifier":
        return None
    return _text(prop)


def _java_method_reference(node, enclosing_class: Optional[str]) -> Optional[str]:
    """``this::x`` and ``EnclosingClass::x`` -> ``x``."""
    named = [c for c in node.children if c.is_named]
    if len(named) != 2:
        return None
    owner, name = named
    if name.type != "identifier":
        return None
    if owner.type == "this":
        return _text(name)
    if owner.type == "identifier" and enclosing_class and _text(owner) == enclosing_class:
        return _text(name)
    return None


def _py_values(child, node_type: str) -> list:
    """Nodes sitting in a value position of a Python construct."""
    if node_type == "argument_list":
        out = []
        for ch in child.children:
            if ch.type == "keyword_argument":
                ch = ch.child_by_field_name("value")
            out.append(ch)
        return out
    if node_type == "assignment":
        return [child.child_by_field_name("right")]
    if node_type == "pair":
        return [child.child_by_field_name("value")]
    if node_type in ("list", "tuple", "set"):
        return list(child.children)
    return []


def _js_values(child, node_type: str) -> list:
    if node_type == "arguments":
        return list(child.children)
    if node_type in ("assignment_expression", "augmented_assignment_expression"):
        return [child.child_by_field_name("right")]
    if node_type == "pair":
        return [child.child_by_field_name("value")]
    if node_type == "array":
        return list(child.children)
    if node_type == "variable_declarator":
        return [child.child_by_field_name("value")]
    if node_type == "call_expression":
        # ``this.x.bind(this)``
        fn = child.child_by_field_name("function")
        if fn is not None and fn.type == "member_expression":
            prop = fn.child_by_field_name("property")
            if prop is not None and prop.text == b"bind":
                return [fn.child_by_field_name("object")]
    return []


def method_value_names(
    child, node_type: str, language: str, enclosing_class: Optional[str],
) -> list[tuple[str, int]]:
    """Method names (and 1-based lines) passed as values by *child*, if any."""
    if not enclosing_class:
        return []
    found: list[tuple[str, int]] = []
    if language == "python":
        for value in _py_values(child, node_type):
            name = _py_member(value)
            if name:
                found.append((name, value.start_point[0] + 1))
    elif language in _JS_LANGUAGES:
        for value in _js_values(child, node_type):
            name = _js_member(value)
            if name:
                found.append((name, value.start_point[0] + 1))
    elif language == "java" and node_type == "method_reference":
        name = _java_method_reference(child, enclosing_class)
        if name:
            found.append((name, child.start_point[0] + 1))
    return found


def _is_property(node) -> bool:
    extra = node.extra or {}
    for deco in extra.get("decorators") or ():
        if str(deco).rsplit(".", 1)[-1].lstrip("@").split("(")[0] in _PROPERTY_DECORATORS:
            return True
    modifiers = {m.strip() for m in (node.modifiers or "").split(",")}
    return bool(modifiers & {"get", "set"})


def js_accessor_names(root) -> set[str]:
    """Names declared with ``get`` / ``set`` anywhere in a JavaScript or TypeScript tree.

    The node does not record the keyword, so the tree is asked. Matching by name alone
    over the whole file only ever drops an edge, never invents one.
    """
    names: set[str] = set()
    stack = [root]
    while stack:
        cur = stack.pop()
        stack.extend(cur.children)
        if cur.type not in ("method_definition", "method_signature", "abstract_method_signature"):
            continue
        if not any(c.type in ("get", "set") for c in cur.children):
            continue
        name = cur.child_by_field_name("name")
        if name is not None:
            names.add(_text(name))
    return names


def keep_declared_method_refs(
    nodes: Iterable, edges: list, qualify, root=None, language: str = "",
) -> list:
    """Drop ``method_value`` edges whose target is not a declared, non-property method.

    *qualify* maps a NodeInfo to its qualified name (the parser's ``_node_qualified``).
    *root* is the parse tree root, read only to find JavaScript or TypeScript accessors.
    Other edges pass through unchanged and in order.
    """
    if not any(e.extra.get(EXTRA_KEY) for e in edges):
        return edges
    accessors = (
        js_accessor_names(root) if root is not None and language in _JS_LANGUAGES else set()
    )
    methods: dict[str, bool] = {}
    for node in nodes:
        if node.kind != "Function" or not node.parent_name:
            continue
        qn = qualify(node)
        methods[qn] = methods.get(qn, False) or _is_property(node)
    kept = []
    seen: set[tuple[str, str, int]] = set()
    for edge in edges:
        if edge.extra.get(EXTRA_KEY):
            if edge.target not in methods or methods[edge.target]:
                continue
            if edge.target.rsplit(".", 1)[-1] in accessors:
                continue
            key = (edge.source, edge.target, edge.line)
            if key in seen:
                continue
            seen.add(key)
        kept.append(edge)
    return kept
