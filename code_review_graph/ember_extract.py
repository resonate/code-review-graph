"""Parse-time Ember.js evidence for JavaScript and TypeScript modules.

Ember wires an application by naming convention, not by imports: ``@service
store`` finds ``app/services/store.js`` and ``this.store.findRecord('post')``
finds ``app/models/post.js``. This module reads that wiring out of one parsed
file and records it as edges with *placeholder* targets of the form
``ember:<kind>:<name>``. :mod:`code_review_graph.ember_resolver` binds the
placeholders to files after the whole build, because only then are all the
modules known.

Everything here is value-free: only identifiers (property names, service and
model names, route names) are read. String literals in the source are never
stored, except the literal that *is* a name (``service('retry')``,
``this.route('posts', { path: '/p' })``).

A file takes part only when it shows Ember evidence: it imports from
``@ember/*``, ``ember``, ``ember-data``, ``@ember-data/*`` or
``@glimmer/component``. A Redux ``store.query('x')`` in a file with none of
those is left alone.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Iterator, Optional

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .parser import EdgeInfo, NodeInfo

#: Marker key stored in the parser's ``import_map`` while a file is parsed, so
#: the generic call extraction knows the file shows Ember evidence.
EMBER_EVIDENCE_KEY = "__crg_ember__"

PLACEHOLDER_PREFIX = "ember:"

#: Most nodes one file may contribute to a single Ember walk. A generated
#: bundle that is far bigger than any hand-written module is not walked.
MAX_WALK_NODES = 400_000
#: Most routes read from one router file, and the deepest nesting followed.
MAX_ROUTES = 2_000
MAX_ROUTE_DEPTH = 24

_EMBER_MODULES = re.compile(
    r"^(?:@ember/|@ember-data/|@glimmer/component$|ember$|ember-data(?:/|$)|ember-modifier$"
    r"|ember-qunit$|ember-mocha$)"
)

#: Ember module -> role of the class that module's default export names.
_BASE_BY_MODULE = {
    "@ember/service": "service",
    "@ember/component": "component",
    "@glimmer/component": "component",
    "@ember/component/helper": "helper",
    "@ember/routing/route": "route",
    "@ember/controller": "controller",
    "@ember/object/mixin": "mixin",
    "ember-modifier": "modifier",
    "@ember/modifier": "modifier",
    "@ember-data/model": "model",
    "ember-data/model": "model",
    "@ember-data/adapter": "adapter",
    "ember-data/adapter": "adapter",
    "@ember-data/adapter/rest": "adapter",
    "ember-data/adapters/rest": "adapter",
    "@ember-data/adapter/json-api": "adapter",
    "ember-data/adapters/json-api": "adapter",
    "@ember-data/serializer": "serializer",
    "ember-data/serializer": "serializer",
    "@ember-data/serializer/rest": "serializer",
    "ember-data/serializers/rest": "serializer",
    "@ember-data/serializer/json": "serializer",
    "ember-data/serializers/json": "serializer",
    "@ember-data/serializer/json-api": "serializer",
    "ember-data/serializers/json-api": "serializer",
    "@ember-data/serializer/transform": "transform",
    "ember-data/transform": "transform",
}

#: ``Ember.<Member>`` / ``DS.<Member>`` -> role.
_BASE_BY_MEMBER = {
    "Service": "service",
    "Component": "component",
    "Helper": "helper",
    "Route": "route",
    "Controller": "controller",
    "Mixin": "mixin",
    "Model": "model",
    "Adapter": "adapter",
    "RESTAdapter": "adapter",
    "JSONAPIAdapter": "adapter",
    "Serializer": "serializer",
    "RESTSerializer": "serializer",
    "JSONSerializer": "serializer",
    "JSONAPISerializer": "serializer",
    "Transform": "transform",
}

#: Directory under ``app/`` or ``addon/`` -> role.
_ROLE_BY_DIR = {
    "routes": "route",
    "controllers": "controller",
    "components": "component",
    "services": "service",
    "models": "model",
    "adapters": "adapter",
    "serializers": "serializer",
    "helpers": "helper",
    "modifiers": "modifier",
    "mixins": "mixin",
    "transforms": "transform",
    "templates": "template",
}

#: File stem of a pods module -> role (``app/posts/route.js``).
_ROLE_BY_POD_STEM = {
    "route": "route",
    "controller": "controller",
    "component": "component",
    "service": "service",
    "model": "model",
    "adapter": "adapter",
    "serializer": "serializer",
    "helper": "helper",
    "modifier": "modifier",
    "template": "template",
}

_STORE_METHODS = frozenset({
    "findRecord", "findAll", "query", "queryRecord", "peekAll", "peekRecord",
    "createRecord", "unloadAll", "unloadRecord", "push", "pushPayload",
})
#: ``push`` and ``unloadRecord`` take a record or a payload, not a model name.
_STORE_NAMED_METHODS = _STORE_METHODS - {"push", "unloadRecord"}

_RELATIONSHIPS = frozenset({"belongsTo", "hasMany"})

def dasherize(name: str) -> str:
    """Ember's module spelling of a name: ``retryService`` is ``retry-service``."""
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", name)
    text = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1-\2", text)
    return text.replace("_", "-").replace(" ", "-").lower()


def role_from_path(file_path: str) -> Optional[str]:
    """Role a module path implies under the Ember layout, or None.

    Test directories are never roles: ``tests/unit/services/x-test.js`` tests a
    service, it is not one.
    """
    parts = file_path.replace("\\", "/").split("/")
    if "tests" in parts[:-1] and "dummy" not in parts:
        return None
    if "node_modules" in parts or "bower_components" in parts:
        return None
    # An ``app`` or ``addon`` directory may itself sit under another one
    # (``addon/app/services/x.js``), so try each until one gives a role.
    for index, part in enumerate(parts[:-1]):
        if part not in ("app", "addon"):
            continue
        rest = parts[index + 1:]
        if rest[0] in _ROLE_BY_DIR:
            return _ROLE_BY_DIR[rest[0]]
        stem = rest[-1].rsplit(".", 1)[0]
        if len(rest) >= 2 and stem in _ROLE_BY_POD_STEM:
            return _ROLE_BY_POD_STEM[stem]
    return None


def _text(node) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


def string_value(node) -> Optional[str]:
    """The text of a plain string literal node, else None (templates, calls)."""
    if node is None or node.type != "string":
        return None
    for child in node.children:
        if child.type == "string_fragment":
            return _text(child)
    inner = _text(node)
    return inner[1:-1] if len(inner) >= 2 and inner[0] in "'\"" else None


@dataclass
class EmberImports:
    """What one module imports from Ember, by local name."""

    #: local name -> role, for ``import Service from '@ember/service'``.
    base_locals: dict[str, str] = field(default_factory=dict)
    #: local names that inject a service: ``service`` or ``inject as service``.
    service_injectors: set[str] = field(default_factory=set)
    #: local names that inject a controller.
    controller_injectors: set[str] = field(default_factory=set)
    #: local names bound to the ``ember`` or ``ember-data`` default export.
    namespaces: set[str] = field(default_factory=set)
    #: local names of ``belongsTo`` / ``hasMany`` (value: the relationship kind).
    relationships: dict[str, str] = field(default_factory=dict)
    evidence: bool = False


def collect_imports(root, source: bytes) -> EmberImports:
    """Read the top-level imports of a module for Ember bindings."""
    imports = EmberImports()
    for node in root.children:
        if node.type != "import_statement":
            continue
        module = string_value(node.child_by_field_name("source"))
        if module is None:
            for child in node.children:
                module = string_value(child) or module
        if module is None or not _EMBER_MODULES.match(module):
            continue
        imports.evidence = True
        clause = next((c for c in node.children if c.type == "import_clause"), None)
        if clause is None:
            continue
        for part in clause.children:
            if part.type == "identifier":
                local = _text(part)
                if module in ("ember", "ember-data"):
                    imports.namespaces.add(local)
                elif module in _BASE_BY_MODULE:
                    imports.base_locals[local] = _BASE_BY_MODULE[module]
                if module == "@ember/service":
                    imports.base_locals[local] = "service"
            elif part.type == "named_imports":
                for spec in part.children:
                    if spec.type != "import_specifier":
                        continue
                    names = [c for c in spec.children if c.type == "identifier"]
                    if not names:
                        continue
                    imported = _text(names[0])
                    local = _text(names[-1])
                    if module == "@ember/service" and imported in ("service", "inject"):
                        imports.service_injectors.add(local)
                    elif module == "@ember/controller" and imported in ("inject", "controller"):
                        imports.controller_injectors.add(local)
                    elif imported in _RELATIONSHIPS and "data" in module:
                        imports.relationships[local] = imported
                    elif module in _BASE_BY_MODULE and imported == "default":
                        imports.base_locals[local] = _BASE_BY_MODULE[module]
            elif part.type == "namespace_import":
                ident = next((c for c in part.children if c.type == "identifier"), None)
                if ident is not None and module in ("ember", "ember-data"):
                    imports.namespaces.add(_text(ident))
    return imports


def has_evidence(root, source: bytes) -> bool:
    """Does the module import anything from Ember?"""
    return collect_imports(root, source).evidence


def _walk(root) -> Iterator:
    """Pre-order walk, bounded by :data:`MAX_WALK_NODES`."""
    stack = [root]
    seen = 0
    while stack:
        node = stack.pop()
        seen += 1
        if seen > MAX_WALK_NODES:
            return
        yield node
        stack.extend(reversed(node.children))


def _callee_chain(node) -> list[str]:
    """``a.b.c`` -> ``["a", "b", "c"]``; anything else -> ``[]``."""
    parts: list[str] = []
    current = node
    while current is not None and current.type == "member_expression":
        prop = current.child_by_field_name("property")
        if prop is None:
            return []
        parts.append(_text(prop))
        current = current.child_by_field_name("object")
    if current is None or current.type not in ("identifier", "this"):
        return []
    parts.append(_text(current))
    parts.reverse()
    return parts


def _first_string_arg(call) -> tuple[Optional[str], bool]:
    """(literal first argument or None, whether there was a first argument)."""
    args = call.child_by_field_name("arguments")
    if args is None:
        return None, False
    named = [c for c in args.children if c.is_named]
    if not named:
        return None, False
    return string_value(named[0]), True


def _injection_kind(callee, imports: EmberImports) -> Optional[str]:
    """``service`` / ``controller`` when *callee* is an Ember injection helper."""
    if callee.type == "identifier":
        name = _text(callee)
        if name in imports.service_injectors:
            return "service"
        if name in imports.controller_injectors:
            return "controller"
        return None
    chain = _callee_chain(callee)
    # ``Ember.inject.service(...)`` and ``inject.service(...)``
    if len(chain) >= 2 and chain[-2] == "inject" and chain[-1] in ("service", "controller"):
        if len(chain) == 3 and chain[0] not in imports.namespaces:
            return None
        if len(chain) == 2 and not imports.evidence:
            return None
        return chain[-1]
    return None


def _decorator_call(decorator):
    """(callee node, call node or None) for ``@name`` / ``@name(...)``."""
    for child in decorator.children:
        if child.type == "call_expression":
            return child.child_by_field_name("function"), child
        if child.type in ("identifier", "member_expression"):
            return child, None
    return None, None


def _field_name(node) -> Optional[str]:
    name = node.child_by_field_name("name") or node.child_by_field_name("property")
    if name is None:
        name = next(
            (c for c in node.children
             if c.type in ("property_identifier", "private_property_identifier")),
            None,
        )
    return _text(name) if name is not None else None


@dataclass
class ModuleFacts:
    """What one module declares, handed back to the parser."""

    base_role: Optional[str] = None
    class_roles: dict[str, str] = field(default_factory=dict)


def _base_role(expr, imports: EmberImports) -> Optional[str]:
    """Role of an ``extends`` / ``.extend`` base expression."""
    if expr is None:
        return None
    if expr.type == "identifier":
        return imports.base_locals.get(_text(expr))
    chain = _callee_chain(expr)
    if len(chain) == 2 and chain[0] in imports.namespaces:
        return _BASE_BY_MEMBER.get(chain[1])
    return None


def _class_name(node) -> Optional[str]:
    name = node.child_by_field_name("name")
    return _text(name) if name is not None else None


def extract(
    root,
    source: bytes,
    file_path: str,
    nodes: list["NodeInfo"],
    edges: list["EdgeInfo"],
    node_info_cls,
    edge_info_cls,
    language: str,
) -> ModuleFacts:
    """Add Ember injections, relationships and routes of one module.

    Also stamps ``extra["ember_kind"]`` on the module's File node and on its
    classes, from the module path first and the base class second.
    """
    facts = ModuleFacts()
    imports = collect_imports(root, source)
    path_role = role_from_path(file_path)
    is_router = bool(re.search(r"(?:^|/)router\.(?:js|ts)$", file_path))
    if not imports.evidence and not (path_role and is_router):
        return facts

    # (class name or None for file level) pushed while descending.
    class_stack: list[Optional[str]] = []
    class_ends: list[int] = []
    router_done = False

    def owner_qualified() -> str:
        names = [n for n in class_stack if n]
        if not class_stack or not names or class_stack[-1] is None:
            return file_path
        return f"{file_path}::{'.'.join(names)}"

    def add_edge(kind: str, target: str, node, extra: dict) -> None:
        edges.append(edge_info_cls(
            kind=kind,
            source=owner_qualified(),
            target=target,
            file_path=file_path,
            line=node.start_point[0] + 1,
            extra=extra,
        ))

    def inject_edge(kind: str, prop: str, explicit: Optional[str],
                    node, spelling: str) -> None:
        raw = explicit if explicit else prop
        add_edge("INJECTS", f"{PLACEHOLDER_PREFIX}{kind}:{raw}", node, {
            "framework": "ember",
            "ember_inject": kind,
            "ember_name": raw,
            "ember_explicit": bool(explicit),
            "field_name": prop,
            "ember_spelling": spelling,
        })

    def relationship_edge(kind: str, prop: str, target: Optional[str], node) -> None:
        if not target:
            return
        add_edge("REFERENCES", f"{PLACEHOLDER_PREFIX}model:{target}", node, {
            "framework": "ember",
            "ember_ref": "model",
            "ember_name": target,
            "ember_relationship": kind,
            "field_name": prop,
        })

    def handle_value_call(prop: str, call, node, spelling: str) -> None:
        callee = call.child_by_field_name("function")
        if callee is None:
            return
        kind = _injection_kind(callee, imports)
        explicit, _ = _first_string_arg(call)
        if kind:
            inject_edge(kind, prop, explicit, node, spelling)
            return
        rel = None
        if callee.type == "identifier":
            rel = imports.relationships.get(_text(callee))
        else:
            chain = _callee_chain(callee)
            if len(chain) == 2 and chain[0] in imports.namespaces and chain[1] in _RELATIONSHIPS:
                rel = chain[1]
        if rel:
            relationship_edge(rel, prop, explicit, node)

    for node in _walk(root):
        # Leave class scopes whose text range has ended.
        while class_ends and node.start_byte >= class_ends[-1]:
            class_ends.pop()
            class_stack.pop()
        ntype = node.type
        if ntype in ("class_declaration", "class", "abstract_class_declaration"):
            class_stack.append(_class_name(node))
            class_ends.append(node.end_byte)
            name = _class_name(node)
            heritage = next((c for c in node.children if c.type == "class_heritage"), None)
            base_expr = None
            if heritage is not None:
                base_expr = next((c for c in heritage.children if c.is_named), None)
                if base_expr is not None and base_expr.type == "extends_clause":
                    base_expr = next((c for c in base_expr.children if c.is_named), None)
            role = _base_role(base_expr, imports)
            if role and name:
                facts.class_roles[name] = role
            if role and facts.base_role is None:
                facts.base_role = role
        elif ntype in ("field_definition", "public_field_definition"):
            prop = _field_name(node)
            if not prop:
                continue
            for dec in (c for c in node.children if c.type == "decorator"):
                callee, call = _decorator_call(dec)
                if callee is None:
                    continue
                kind = _injection_kind(callee, imports)
                explicit = _first_string_arg(call)[0] if call is not None else None
                if kind:
                    inject_edge(kind, prop, explicit, node, "decorator")
                    continue
                name = _text(callee) if callee.type == "identifier" else ""
                rel = imports.relationships.get(name)
                if rel is None:
                    chain = _callee_chain(callee)
                    if len(chain) == 2 and chain[0] in imports.namespaces \
                            and chain[1] in _RELATIONSHIPS:
                        rel = chain[1]
                if rel and call is not None:
                    relationship_edge(rel, prop, explicit, node)
        elif ntype == "pair":
            key = node.child_by_field_name("key")
            value = node.child_by_field_name("value")
            if key is None or value is None or value.type != "call_expression":
                continue
            prop = string_value(key) if key.type == "string" else _text(key)
            if prop and key.type in ("property_identifier", "identifier", "string"):
                handle_value_call(prop, value, node, "property")
        elif ntype == "call_expression":
            callee = node.child_by_field_name("function")
            if callee is None:
                continue
            chain = _callee_chain(callee)
            # ``.extend(Base, ...)``: a classic module's base class.
            is_extend = len(chain) >= 2 and chain[-1] in ("extend", "reopenClass")
            if is_extend and facts.base_role is None:
                head = callee.child_by_field_name("object")
                role = _base_role(head, imports)
                if role:
                    facts.base_role = role
            elif len(chain) == 2 and chain[1] == "create" and chain[0] in imports.base_locals \
                    and imports.base_locals[chain[0]] == "mixin" and facts.base_role is None:
                facts.base_role = "mixin"
            method_node = (
                callee.child_by_field_name("property")
                if callee.type == "member_expression" else None
            )
            method = _text(method_node) if method_node is not None else ""
            if method in _STORE_NAMED_METHODS and _is_store_receiver(callee):
                name, _had_arg = _first_string_arg(node)
                if name:
                    add_edge("REFERENCES", f"{PLACEHOLDER_PREFIX}model:{name}", node, {
                        "framework": "ember",
                        "ember_ref": "model",
                        "ember_name": name,
                        "ember_store_method": method,
                    })
            if is_router and not router_done and chain and chain[-1] == "map":
                router_done = True
                _extract_routes(node, file_path, nodes, node_info_cls, language)

    stamp_call_evidence(root, file_path, nodes, edges)
    return facts


def _is_store_receiver(callee) -> bool:
    """``this.store.m`` / ``store.m`` / ``this.get('store').m``."""
    obj = callee.child_by_field_name("object") if callee.type == "member_expression" else None
    if obj is None:
        return False
    if obj.type == "identifier":
        return _text(obj) == "store"
    if obj.type == "member_expression":
        chain = _callee_chain(obj)
        return chain == ["this", "store"]
    if obj.type == "call_expression":
        fn = obj.child_by_field_name("function")
        chain = _callee_chain(fn) if fn is not None else []
        if chain == ["this", "get"]:
            return _first_string_arg(obj)[0] == "store"
    return False


def chained_receiver(call_node) -> Optional[tuple[str, str]]:
    """``(property, method)`` for ``this.get('prop').method(...)``, else None.

    The generic parser keeps no receiver for this shape, and it is the main
    way classic Ember code reaches an injected service.
    """
    callee = call_node.child_by_field_name("function")
    if callee is None or callee.type != "member_expression":
        return None
    method = callee.child_by_field_name("property")
    obj = callee.child_by_field_name("object")
    if method is None or obj is None or obj.type != "call_expression":
        return None
    fn = obj.child_by_field_name("function")
    if fn is None:
        return None
    chain = _callee_chain(fn)
    prop = None
    if chain == ["this", "get"]:
        prop = _first_string_arg(obj)[0]
    elif fn.type == "identifier" and _text(fn) == "get":
        args = obj.child_by_field_name("arguments")
        named = [c for c in args.children if c.is_named] if args is not None else []
        if len(named) >= 2 and named[0].type == "this":
            prop = string_value(named[1])
    if not prop or not re.fullmatch(r"[A-Za-z_$][\w$]*", prop):
        return None
    return prop, _text(method)


def _object_pair_value(obj, name: str):
    for child in obj.children:
        if child.type != "pair":
            continue
        key = child.child_by_field_name("key")
        if key is None:
            continue
        label = string_value(key) if key.type == "string" else _text(key)
        if label == name:
            return child.child_by_field_name("value")
    return None


def _extract_routes(map_call, file_path: str, nodes: list["NodeInfo"],
                    node_info_cls, language: str) -> None:
    """Turn ``Router.map(function () { this.route(...) })`` into route nodes."""
    args = map_call.child_by_field_name("arguments")
    callback = next((c for c in args.children if c.is_named), None) if args else None
    if callback is None:
        return
    emitted: dict[str, int] = {}
    count = 0

    def body_of(fn):
        return fn.child_by_field_name("body") if fn is not None else None

    def visit_body(body, parent_name: str, parent_url: str, depth: int) -> None:
        nonlocal count
        if body is None or depth > MAX_ROUTE_DEPTH:
            return
        statements = [body] if body.type != "statement_block" else list(body.children)
        for stmt in statements:
            call = stmt
            if stmt.type == "expression_statement":
                call = next((c for c in stmt.children if c.is_named), None)
            if call is None or call.type != "call_expression":
                continue
            callee = call.child_by_field_name("function")
            chain = _callee_chain(callee) if callee is not None else []
            if len(chain) != 2 or chain[0] != "this" or chain[1] not in (
                "route", "resource", "mount",
            ):
                continue
            if count >= MAX_ROUTES:
                return
            call_args = call.child_by_field_name("arguments")
            named = [c for c in call_args.children if c.is_named] if call_args else []
            if not named:
                continue
            name = string_value(named[0])
            if not name:
                continue
            options = next((c for c in named[1:] if c.type == "object"), None)
            nested = next(
                (c for c in named[1:]
                 if c.type in ("function_expression", "function", "arrow_function")),
                None,
            )
            path_override: Optional[str] = None
            path_dynamic = False
            reset = chain[1] == "resource"
            if options is not None:
                path_node = _object_pair_value(options, "path")
                if path_node is not None:
                    path_override = string_value(path_node)
                    path_dynamic = path_override is None
                reset_node = _object_pair_value(options, "resetNamespace")
                if reset_node is not None and _text(reset_node) == "true":
                    reset = True
            segment = path_override if path_override is not None else f"/{name}"
            if segment and not segment.startswith("/"):
                segment = "/" + segment
            url = (parent_url.rstrip("/") + segment) or "/"
            full = name if (reset or not parent_name) else f"{parent_name}.{name}"
            count += 1
            key = f"route:{full}"
            seen = emitted.get(key, 0)
            emitted[key] = seen + 1
            node_name = key if seen == 0 else f"{key}@L{call.start_point[0] + 1}"
            extra: dict = {
                "framework": "ember",
                "ember_kind": "mount" if chain[1] == "mount" else "route",
                "route_name": full,
                "route": url,
            }
            if path_override is not None:
                extra["path_override"] = True
            if path_dynamic:
                extra["path_dynamic"] = True
            if reset and parent_name:
                extra["reset_namespace"] = True
            if parent_name:
                # The route this one is nested in: ``resetNamespace`` drops it
                # from the name, and an action still bubbles to it.
                extra["route_parent"] = parent_name
            nodes.append(node_info_cls(
                kind="Endpoint",
                name=node_name,
                file_path=file_path,
                line_start=call.start_point[0] + 1,
                line_end=call.end_point[0] + 1,
                language=language,
                extra=extra,
            ))
            if nested is not None and chain[1] != "mount":
                visit_body(body_of(nested), full, url, depth + 1)

    visit_body(body_of(callback), "", "", 0)


# ---------------------------------------------------------------------------
# Call evidence (round 16): what a call's receiver is, read from the same file.
#
# The generic parser keeps the method name of ``x.m()`` and the spelling of the
# receiver. In Ember code the file often says exactly what the receiver is:
#
# * ``this.send('save')`` inside a member of an ``extend`` literal runs the
#   action ``save`` of the class, its parent or a mixin (``ember_send``);
# * ``this._super()`` inside member ``m`` runs the parent's ``m`` (``ember_super``);
# * ``this.m()`` inside such a member runs member ``m`` of the same literal
#   (``ember_this: "own"``) or one inherited through the ``extend`` chain
#   (``ember_this: "chain"``);
# * ``x = this.owner.lookup('service:n')`` (or ``factoryFor('component:n').create()``)
#   and then ``x.m()`` calls ``m`` of that module (``ember_lookup``);
# * ``const s = this.get('svc'); s.m()`` goes through the injected property
#   ``svc`` (``ember_receiver``, the key the resolver already binds);
# * ``this.sendAction('onSave')`` runs what the invoking template passed as
#   ``onSave`` (``ember_send_action``, round 17; ``ember_actions`` follows it).
#
# Nothing is bound by a bare method name: each stamp names the member, the
# module or the injected property, and ``ember_resolver`` binds it only when
# that is found. ``this`` is read only where it is the instance (same rule as
# :mod:`object_literal_members`).
# ---------------------------------------------------------------------------

_LITERAL_CALLEES = frozenset({"extend", "create", "reopen"})
_PLAIN_FUNCTIONS = frozenset({"function_expression", "function", "generator_function"})
_SCOPE_TYPES = _PLAIN_FUNCTIONS | {
    "function_declaration", "generator_function_declaration", "method_definition",
    "arrow_function",
}
#: Climbing from a call, the first of these decides what ``this`` is.
_THIS_BOUNDARIES = (_SCOPE_TYPES - {"arrow_function"}) | {
    "class", "class_declaration", "abstract_class_declaration", "program",
}
_THIS_WRAPPERS = frozenset({"computed", "observer", "on", "property", "observes", "task"})
_IDENT_RE = re.compile(r"^[A-Za-z_$][\w$]*$")
_LOOKUP_RE = re.compile(
    r"^(service|component|controller|route|adapter|serializer):[A-Za-z0-9_$@][\w$@/.-]*$"
)
_OWNER_NAMES = frozenset({
    "owner", "container", "appInstance", "applicationInstance", "instance",
})


def _member_key(key) -> Optional[str]:
    if key is None:
        return None
    if key.type in ("property_identifier", "identifier"):
        return _text(key)
    if key.type == "string":
        value = string_value(key)
        return value if value and _IDENT_RE.match(value) else None
    return None


def _at_module_level(node) -> bool:
    current = node.parent
    while current is not None:
        if current.type in _SCOPE_TYPES or current.type in (
            "class", "class_declaration", "abstract_class_declaration",
        ):
            return False
        current = current.parent
    return True


def _literal_call(obj):
    """The ``X.extend(..., {…})`` call a module-level object literal is an argument of."""
    args = obj.parent
    if args is None or args.type != "arguments":
        return None
    call = args.parent
    if call is None or call.type != "call_expression":
        return None
    fn = call.child_by_field_name("function")
    if fn is None or fn.type != "member_expression":
        return None
    prop = fn.child_by_field_name("property")
    if prop is None or _text(prop) not in _LITERAL_CALLEES:
        return None
    return call if _at_module_level(call) else None


@dataclass
class _Literal:
    """Members of one module-level ``extend`` / ``create`` / ``reopen`` literal."""

    #: callable member name -> line (a function, arrow or shorthand method).
    methods: dict[str, int] = field(default_factory=dict)
    #: action name -> line (members of the literal's ``actions`` object).
    actions: dict[str, int] = field(default_factory=dict)
    #: id of a function node whose ``this`` is the instance -> (member, in actions).
    this_roots: dict[int, tuple[str, bool]] = field(default_factory=dict)
    #: members whose value is another name (``load,`` / ``load: fetchAll``): callable,
    #: but defined wherever that name is.
    aliases: set[str] = field(default_factory=set)
    #: every other member -> its value when that is an identifier-shaped string
    #: (``save: 'saveModel'``, the default of an action argument), else None.
    props: dict[str, Optional[str]] = field(default_factory=dict)


def _scan_literal(obj, literal: _Literal, in_actions: bool) -> None:
    for member in obj.children:
        if member.type == "shorthand_property_identifier":
            literal.aliases.add(_text(member))
            if not in_actions:
                literal.props[_text(member)] = None
        elif member.type == "method_definition":
            name = _member_key(member.child_by_field_name("name"))
            if name is None or any(c.type in ("get", "set") for c in member.children):
                continue
            (literal.actions if in_actions else literal.methods).setdefault(
                name, member.start_point[0] + 1)
            literal.this_roots[member.id] = (name, in_actions)
        elif member.type == "pair":
            name = _member_key(member.child_by_field_name("key"))
            value = member.child_by_field_name("value")
            if name is None or value is None:
                continue
            if not in_actions and name == "actions" and value.type == "object":
                _scan_literal(value, literal, True)
                continue
            if value.type == "identifier":
                literal.aliases.add(name)
            elif value.type in _PLAIN_FUNCTIONS or value.type == "arrow_function":
                (literal.actions if in_actions else literal.methods).setdefault(
                    name, member.start_point[0] + 1)
                if value.type != "arrow_function":
                    literal.this_roots[value.id] = (name, in_actions)
                continue
            elif value.type == "call_expression":
                for callback in _instance_callbacks(value):
                    literal.this_roots[callback.id] = (name, in_actions)
            if not in_actions:
                text = string_value(value) if value.type == "string" else None
                literal.props[name] = text if text and _IDENT_RE.match(text) else None


def _instance_callbacks(value, depth: int = 0) -> list:
    """Functions Ember runs with ``this`` set to the instance, in a member's value.

    ``computed('a', function () {})``, ``on('init', function () {})``,
    ``function () {}.property('a')`` and ``task(function* () {}).drop()``.
    """
    out: list = []
    if value is None or value.type != "call_expression" or depth > 4:
        return out
    fn = value.child_by_field_name("function")
    args = value.child_by_field_name("arguments")
    wrapper = None
    if fn is not None and fn.type == "identifier":
        wrapper = _text(fn)
    elif fn is not None and fn.type == "member_expression":
        prop = fn.child_by_field_name("property")
        wrapper = _text(prop) if prop is not None else None
        inner = fn.child_by_field_name("object")
        if inner is not None and inner.type in _PLAIN_FUNCTIONS and wrapper in _THIS_WRAPPERS:
            out.append(inner)
        elif inner is not None and inner.type == "call_expression":
            out.extend(_instance_callbacks(inner, depth + 1))
    if wrapper in _THIS_WRAPPERS:
        out.extend(a for a in (args.children if args is not None else [])
                   if a.type in _PLAIN_FUNCTIONS)
    return out


def _this_member(call, roots: dict[int, tuple[_Literal, str, bool]]):
    """(literal, member name, in actions) when ``this`` at *call* is a literal's instance."""
    current = call.parent
    while current is not None:
        if current.type in _THIS_BOUNDARIES:
            return roots.get(current.id)
        current = current.parent
    return None


def _static_path(callee) -> Optional[str]:
    """Same spelling as the parser's ``member_call``: ``a.b.c`` or None."""
    text = _text(callee)
    if not text or "[" in text or "\n" in text:
        return None
    chain = _callee_chain(callee)
    return ".".join(chain) if chain else None


def _unwrap(node):
    while node is not None and node.type in ("parenthesized_expression", "await_expression"):
        node = next((c for c in node.children if c.is_named), None)
    return node


def _lookup_name(call) -> Optional[str]:
    """``kind:name`` for ``<owner>.lookup('kind:name')`` / ``.factoryFor(...)`` , else None."""
    fn = call.child_by_field_name("function")
    if fn is None or fn.type != "member_expression":
        return None
    receiver = fn.child_by_field_name("object")
    if receiver is None:
        return None
    if receiver.type == "call_expression":
        inner = receiver.child_by_field_name("function")
        if inner is None or inner.type != "identifier" or _text(inner) != "getOwner":
            return None
    else:
        chain = _callee_chain(receiver) if receiver.type == "member_expression" else (
            [_text(receiver)] if receiver.type == "identifier" else [])
        if not chain or chain[-1] not in _OWNER_NAMES:
            return None
    name = _first_string_arg(call)[0]
    return name if name and _LOOKUP_RE.match(name) else None


def _receiver_value(node) -> Optional[tuple[str, str]]:
    """What an expression evaluates to, when the file says: a looked-up module
    (``("lookup", "service:n")``) or a property of the instance (``("inject", "prop")``)."""
    node = _unwrap(node)
    if node is None:
        return None
    if node.type == "member_expression":
        chain = _callee_chain(node)
        if len(chain) == 2 and chain[0] == "this" and _IDENT_RE.match(chain[1]):
            return ("inject", chain[1])
        return None
    if node.type != "call_expression":
        return None
    fn = node.child_by_field_name("function")
    if fn is None:
        return None
    if fn.type == "member_expression":
        method = fn.child_by_field_name("property")
        method_name = _text(method) if method is not None else ""
        if method_name == "lookup":
            name = _lookup_name(node)
            return ("lookup", name) if name else None
        if method_name == "create":
            factory = _unwrap(fn.child_by_field_name("object"))
            if factory is not None and factory.type == "call_expression":
                inner = factory.child_by_field_name("function")
                prop = inner.child_by_field_name("property") if (
                    inner is not None and inner.type == "member_expression") else None
                if prop is not None and _text(prop) == "factoryFor":
                    name = _lookup_name(factory)
                    return ("lookup", name) if name else None
            return None
        if _callee_chain(fn) == ["this", "get"]:
            prop_name = _first_string_arg(node)[0]
            if prop_name and _IDENT_RE.match(prop_name):
                return ("inject", prop_name)
        return None
    if fn.type == "identifier" and _text(fn) == "get":
        args = node.child_by_field_name("arguments")
        named = [c for c in args.children if c.is_named] if args is not None else []
        if len(named) == 2 and named[0].type == "this":
            prop_name = string_value(named[1])
            if prop_name and _IDENT_RE.match(prop_name):
                return ("inject", prop_name)
    return None


class _Scope:
    """One function (or the module): the names it declares and what it assigns."""

    __slots__ = ("parent", "declared", "assigned", "children")

    def __init__(self, parent: Optional["_Scope"]) -> None:
        self.parent = parent
        self.declared: set[str] = set()
        self.assigned: dict[str, list[Optional[tuple[str, str]]]] = {}
        self.children: list[_Scope] = []
        if parent is not None:
            parent.children.append(self)

    def declare_unknown(self, name: str) -> None:
        self.declared.add(name)
        self.assigned.setdefault(name, []).append(None)

    def _values(self, name: str, out: list) -> None:
        out.extend(self.assigned.get(name, ()))
        for child in self.children:
            if name not in child.declared:
                child._values(name, out)

    def resolve(self, name: str) -> Optional[tuple[str, str]]:
        """The one value every assignment gives *name* in its declaring scope."""
        scope: Optional[_Scope] = self
        while scope is not None and name not in scope.declared:
            scope = scope.parent
        if scope is None:
            return None
        values: list = []
        scope._values(name, values)
        if not values or values[0] is None or any(v != values[0] for v in values):
            return None
        return values[0]


def _pattern_names(node) -> list[str]:
    out: list[str] = []
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type in ("identifier", "shorthand_property_identifier_pattern"):
            out.append(_text(current))
        elif current.type == "pair_pattern":
            value = current.child_by_field_name("value")
            if value is not None:
                stack.append(value)
        elif current.type == "assignment_pattern":
            left = current.child_by_field_name("left")
            if left is not None:
                stack.append(left)
        elif current.type not in ("property_identifier", "string", "number"):
            stack.extend(c for c in current.children if c.is_named)
    return out


def _default_imports(root) -> dict[str, int]:
    """Local name of each default import -> line of its ``import`` statement."""
    out: dict[str, int] = {}
    for node in root.children:
        if node.type != "import_statement":
            continue
        clause = next((c for c in node.children if c.type == "import_clause"), None)
        if clause is None:
            continue
        for part in clause.children:
            if part.type == "identifier":
                out[_text(part)] = node.start_point[0] + 1
    return out


def _named_imports(root) -> dict[str, int]:
    """Local name of each named or namespace import -> line of its statement."""
    out: dict[str, int] = {}
    for node in root.children:
        if node.type != "import_statement":
            continue
        clause = next((c for c in node.children if c.type == "import_clause"), None)
        if clause is None:
            continue
        line = node.start_point[0] + 1
        for part in clause.children:
            if part.type == "namespace_import":
                out.update((_text(c), line) for c in part.children if c.type == "identifier")
            elif part.type == "named_imports":
                for spec in part.children:
                    if spec.type != "import_specifier":
                        continue
                    local = spec.child_by_field_name("alias") or spec.child_by_field_name("name")
                    if local is not None:
                        out[_text(local)] = line
    return out


def _bare_extend_call(root):
    """The ``X.extend(…)`` a module exports by default when it passes no literal.

    ``export default Base.extend();`` and ``export default Base.extend(Mixin);``
    add no member, but the module still has the parent's and the mixins'.
    """
    for child in root.children:
        if child.type != "export_statement" or not any(
                c.type == "default" for c in child.children):
            continue
        value = child.child_by_field_name("value")
        if value is None or value.type != "call_expression":
            return None
        fn = value.child_by_field_name("function")
        prop = fn.child_by_field_name("property") if (
            fn is not None and fn.type == "member_expression") else None
        if prop is None or _text(prop) != "extend":
            return None
        return value
    return None


def extends_default_import(root) -> bool:
    """Is the module's default export ``X.extend(…)`` with ``X`` a default import?"""
    for child in root.children:
        if child.type != "export_statement" or not any(
                c.type == "default" for c in child.children):
            continue
        value = child.child_by_field_name("value")
        if value is None or value.type != "call_expression":
            return False
        fn = value.child_by_field_name("function")
        if fn is None or fn.type != "member_expression":
            return False
        prop = fn.child_by_field_name("property")
        base = fn.child_by_field_name("object")
        return (prop is not None and _text(prop) == "extend" and base is not None
                and base.type == "identifier" and _text(base) in _default_imports(root))
    return False


#: Most members of a literal whose values are recorded (``ember_props``).
MAX_LITERAL_PROPS = 120


def _primary_literal(root, literals: list):
    """The literal that is the module's class: the only one, or the default export."""
    if len(literals) <= 1:
        return literals[0] if literals else None
    default_name = None
    for child in root.children:
        if child.type == "export_statement" and any(c.type == "default" for c in child.children):
            value = child.child_by_field_name("value")
            if value is not None and value.type == "identifier":
                default_name = _text(value)
    found = []
    for obj, literal in literals:
        holder = _literal_call(obj).parent
        if holder is None:
            continue
        if holder.type == "export_statement" and any(
                c.type == "default" for c in holder.children):
            found.append((obj, literal))
        elif holder.type == "variable_declarator" and default_name is not None:
            name = holder.child_by_field_name("name")
            if name is not None and _text(name) == default_name:
                found.append((obj, literal))
    return found[0] if len(found) == 1 else None


def stamp_call_evidence(root, file_path: str, nodes: list, edges: list) -> None:
    """Stamp the file's own evidence about call receivers on its CALLS edges.

    Also marks the members of the module's ``extend`` literal on their nodes
    (``extra["ember_member"]``: ``method`` or ``action``) and records,
    on the File node, the import lines of that literal's parent and mixins
    (``extra["ember_extends"]``, nearest first), which is the only chain the
    resolver follows.
    """
    literals: list[tuple[object, _Literal]] = []
    roots: dict[int, tuple[_Literal, str, bool]] = {}
    module = _Scope(None)
    #: (line, member path, method) -> evidence; None once two calls disagree.
    evidence: dict[tuple[int, Optional[str], str], Optional[dict]] = {}
    pending: list[tuple[object, _Scope, object, str]] = []
    declared_anywhere: set[str] = set()

    def record(call, path: Optional[str], method: str, extra: dict) -> None:
        key = (call.start_point[0] + 1, path, method)
        if key in evidence and evidence[key] != extra:
            evidence[key] = None
        else:
            evidence[key] = extra

    stack: list[tuple[object, _Scope]] = [(root, module)]
    seen = 0
    while stack:
        node, scope = stack.pop()
        seen += 1
        if seen > MAX_WALK_NODES:
            return
        ntype = node.type
        if ntype in _SCOPE_TYPES:
            if ntype in ("function_declaration", "generator_function_declaration"):
                name_node = node.child_by_field_name("name")
                if name_node is not None:
                    scope.declare_unknown(_text(name_node))
            scope = _Scope(scope)
            params = node.child_by_field_name("parameters") or node.child_by_field_name(
                "parameter")
            if params is not None:
                for name in _pattern_names(params):
                    scope.declare_unknown(name)
        elif ntype == "variable_declarator":
            target = node.child_by_field_name("name")
            value = node.child_by_field_name("value")
            if target is not None and target.type == "identifier":
                scope.declared.add(_text(target))
                if value is not None:
                    scope.assigned.setdefault(_text(target), []).append(_receiver_value(value))
            elif target is not None:
                for name in _pattern_names(target):
                    scope.declare_unknown(name)
        elif ntype == "assignment_expression":
            left = node.child_by_field_name("left")
            if left is not None and left.type == "identifier":
                scope.assigned.setdefault(_text(left), []).append(
                    _receiver_value(node.child_by_field_name("right")))
            elif left is not None and left.type in ("object_pattern", "array_pattern"):
                for name in _pattern_names(left):
                    scope.assigned.setdefault(name, []).append(None)
        elif ntype == "augmented_assignment_expression":
            left = node.child_by_field_name("left")
            if left is not None and left.type == "identifier":
                scope.assigned.setdefault(_text(left), []).append(None)
        elif ntype == "update_expression":
            arg = node.child_by_field_name("argument")
            if arg is not None and arg.type == "identifier":
                scope.assigned.setdefault(_text(arg), []).append(None)
        elif ntype in ("for_in_statement", "catch_clause"):
            left = node.child_by_field_name("left") or node.child_by_field_name("parameter")
            if left is not None:
                for name in _pattern_names(left):
                    scope.declare_unknown(name)
        elif ntype == "object":
            if _literal_call(node) is not None:
                literal = _Literal()
                _scan_literal(node, literal, False)
                literals.append((node, literal))
        elif ntype == "call_expression":
            callee = node.child_by_field_name("function")
            if callee is not None and callee.type == "member_expression":
                prop = callee.child_by_field_name("property")
                obj = callee.child_by_field_name("object")
                if prop is not None and obj is not None:
                    pending.append((node, scope, obj, _text(prop)))
        # Nothing this walk reads is an anonymous token (punctuation, keywords),
        # so only the named children are visited: about half the nodes.
        if node.named_child_count:
            stack.extend([(child, scope) for child in reversed(node.named_children)])

    primary = _primary_literal(root, literals)
    if primary is not None:
        for node_id, (name, in_actions) in primary[1].this_roots.items():
            roots[node_id] = (primary[1], name, in_actions)
    scopes = [module]
    while scopes:
        current_scope = scopes.pop()
        declared_anywhere |= current_scope.declared
        scopes.extend(current_scope.children)
    action_only = set(primary[1].actions) - set(primary[1].methods) if primary else set()
    #: (line, method) of ``<expression>.m()`` calls where ``m`` is only an action here.
    foreign_action_calls: set[tuple[int, str]] = set()
    for call, scope, obj, method in pending:
        callee = call.child_by_field_name("function")
        path = _static_path(callee)
        if method in action_only and obj.type != "this":
            foreign_action_calls.add((call.start_point[0] + 1, method))
        if obj.type == "this":
            found = _this_member(call, roots)
            if found is None:
                continue
            literal, member, in_actions = found
            if method == "send":
                action = _first_string_arg(call)[0]
                if action and _IDENT_RE.match(action):
                    record(call, path, method, {"ember_send": action})
            elif (method == "sendAction" and method not in literal.methods
                    and method not in literal.aliases):
                # ``sendAction('onSave')`` runs what the invoking template passed
                # as ``onSave``; with no argument, what it passed as ``action``.
                args = call.child_by_field_name("arguments")
                first = next((c for c in args.children if c.is_named), None) if args else None
                action = "action" if first is None else string_value(first)
                extra = {"ember_this": "chain"}
                if action and _IDENT_RE.match(action):
                    extra["ember_send_action"] = action
                record(call, path, method, extra)
            elif method == "_super":
                record(call, path, method, {
                    "ember_super": member,
                    "ember_super_kind": "action" if in_actions else "method",
                })
            elif method in literal.aliases:
                # ``load,`` in the literal: the member is the imported or local
                # ``load``, which the import-backed name resolution finds.
                continue
            elif method in literal.methods and method not in literal.actions:
                record(call, path, method, {"ember_this": "own"})
            elif method in literal.methods:
                # A method and an action share the name, so two nodes do.
                # ``this.x()`` is a method call: it runs the method, never the
                # action (``this.send('x')`` runs that). The resolver picks the
                # node by its ``ember_member`` kind (round 17).
                record(call, path, method, {"ember_this": "method"})
            else:
                record(call, path, method, {"ember_this": "chain"})
            continue
        value = scope.resolve(_text(obj)) if obj.type == "identifier" else (
            _receiver_value(obj) if obj.type == "call_expression" else None)
        if value is None:
            continue
        kind, name = value
        if kind == "lookup":
            extra = {"ember_lookup": name, "ember_method": method}
            if method == "send":
                action = _first_string_arg(call)[0]
                if action and _IDENT_RE.match(action):
                    extra["ember_send"] = action
            record(call, path, method, extra)
        elif obj.type == "identifier":
            # ``this.get('svc').m()`` and ``this.svc.m()`` are already read by the parser.
            record(call, path, method, {"ember_receiver": name, "ember_method": method})

    defined = {n.name for n in nodes if n.kind in ("Function", "Test", "Class")}
    # A default import called under its local name; not when the file declares
    # that name anywhere (a parameter or a local shadows the import).
    default_imports = {
        name: line for name, line in _default_imports(root).items()
        if name not in defined and name not in declared_anywhere
    }
    for edge in edges:
        if edge.kind != "CALLS":
            continue
        member_call = edge.extra.get("member_call")
        if isinstance(member_call, str) and member_call.startswith("this.args."):
            # ``this.args.onSave()`` runs what the parent passed in, never a
            # member of this class that happens to share the name.
            edge.extra["receiver_binding"] = "unknown"
            continue
        if member_call is None and edge.target in default_imports:
            edge.extra["ember_default_import"] = default_imports[edge.target]
            continue
        if (edge.line, edge.target) in foreign_action_calls and not edge.extra.get("receiver"):
            # ``this.get('model').save()`` beside an action ``save``: another
            # object's method, never the action of this file.
            edge.extra.setdefault("receiver_form", "expression")
        found_extra = evidence.get((edge.line, member_call, edge.target))
        if found_extra:
            for key, value in found_extra.items():
                edge.extra.setdefault(key, value)
            if found_extra.get("ember_this") in ("chain", "method"):
                # Not a member of this literal (or one of two that share the
                # name): a same-named function of this file, or of a file it
                # imports, is not what ``this.x()`` runs. Only the resolver
                # (``ember_resolver``: the extend chain, or the member kind) can answer.
                edge.extra.setdefault("receiver_binding", "unknown")

    # Members and the extend chain, for the resolver.
    member_kinds: dict[tuple[str, int], str] = {}
    if primary is not None:
        for name, line in primary[1].methods.items():
            member_kinds[(name, line)] = "method"
        for name, line in primary[1].actions.items():
            member_kinds[(name, line)] = "action"
    for item in nodes:
        if item.kind in ("Function", "Test") and not item.parent_name:
            kind = member_kinds.get((item.name, item.line_start))
            if kind:
                item.extra["ember_member"] = kind
    call = _literal_call(primary[0]) if primary is not None else (
        _bare_extend_call(root) if not literals else None)
    file_node = next((n for n in nodes if n.kind == "File"), None)
    if file_node is None:
        return
    if call is not None:
        parents = _Parents(root)
        args = call.child_by_field_name("arguments")
        for arg in reversed(args.children if args is not None else []):
            if arg.is_named and arg.type not in ("object", "comment"):
                parents.add(arg)
        base = call.child_by_field_name("function").child_by_field_name("object")
        if base is not None:
            parents.add(base)
        parents.stamp(file_node, "extend")
        if primary is not None:
            props = primary[1].props
            if len(props) > MAX_LITERAL_PROPS:
                file_node.extra["ember_shape"] = "open"
            elif props:
                file_node.extra["ember_props"] = props
    elif not literals:
        _stamp_class_shape(root, file_node)


class _Parents:
    """Where the members of a module's class can come from besides its own body.

    A parent or mixin that is a default import is followed by the resolver
    (``ember_extends``, nearest first: a named import says nothing about which
    class of that module it is). ``ember_shape`` says the module was read
    (``extend`` or ``class``), or ``open`` when a parent is neither a literal
    nor an import: a class or a mixin the file builds itself, whose members are
    not recorded. Only a module that is not ``open`` can be said to have NO
    action of some name (``ember_actions``).
    """

    def __init__(self, root) -> None:
        self.default_lines = _default_imports(root)
        self.named_lines = _named_imports(root)
        self.chain: list[int] = []
        self.named: list[int] = []
        self.is_open = False

    def add(self, node) -> None:
        if node.type == "member_expression":
            # ``Ember.Route.extend``: what the root name is decides.
            while node is not None and node.type == "member_expression":
                node = node.child_by_field_name("object")
            name = _text(node) if node is not None and node.type == "identifier" else None
            line = self.default_lines.get(name) or self.named_lines.get(name) if name else None
            if line is None:
                self.is_open = True
            elif line not in self.named:
                self.named.append(line)
        elif node.type != "identifier":
            self.is_open = True
        elif _text(node) in self.default_lines:
            self.chain.append(self.default_lines[_text(node)])
        elif _text(node) in self.named_lines:
            if self.named_lines[_text(node)] not in self.named:
                self.named.append(self.named_lines[_text(node)])
        else:
            self.is_open = True

    def stamp(self, file_node, shape: str) -> None:
        if self.chain:
            file_node.extra["ember_extends"] = self.chain
        file_node.extra["ember_shape"] = "open" if self.is_open else shape
        if self.named:
            file_node.extra["ember_extends_named"] = self.named


_CLASS_TYPES = ("class_declaration", "class", "abstract_class_declaration")


def _default_class(root):
    """The class declaration a module exports by default, or None."""
    name = None
    for child in root.children:
        if child.type != "export_statement" or not any(
                c.type == "default" for c in child.children):
            continue
        for part in child.children:
            if part.type in _CLASS_TYPES:
                return part
            if part.type == "identifier":
                name = _text(part)
    if name is None:
        return None
    for child in root.children:
        if child.type in _CLASS_TYPES:
            ident = child.child_by_field_name("name")
            if ident is not None and _text(ident) == name:
                return child
    return None


def _decorator_names(member) -> set[str]:
    out: set[str] = set()
    for child in member.children:
        if child.type != "decorator":
            continue
        inner = next((c for c in child.children if c.is_named), None)
        if inner is not None and inner.type == "call_expression":
            inner = inner.child_by_field_name("function")
        if inner is not None:
            out.add(_text(inner))
    return out


def _stamp_class_shape(root, file_node) -> None:
    """Record a native class's parent and its ``@action`` members on the File node.

    ``class X extends Route { @action save() {} }``: ``save`` is an action of
    the class (``ember_class_actions``) and stays an ordinary method node.
    """
    cls = _default_class(root)
    if cls is None:
        return
    name_node = cls.child_by_field_name("name")
    body = cls.child_by_field_name("body")
    if name_node is None or body is None:
        return
    parents = _Parents(root)
    heritage = next((c for c in cls.children if c.type == "class_heritage"), None)
    if heritage is not None:
        value = next((c for c in heritage.children if c.is_named), None)
        if value is not None and value.type == "extends_clause":
            value = value.child_by_field_name("value") or next(
                (c for c in value.children if c.is_named), None)
        if value is None:
            parents.is_open = True
        else:
            parents.add(value)
    actions: list[str] = []
    props: dict[str, Optional[str]] = {}
    pending: set[str] = set()
    for member in body.children:
        if member.type == "decorator":
            # Some grammars keep a member's decorators as its preceding siblings.
            inner = next((c for c in member.children if c.is_named), None)
            if inner is not None and inner.type == "call_expression":
                inner = inner.child_by_field_name("function")
            if inner is not None:
                pending.add(_text(inner))
            continue
        if not member.is_named or member.type == "comment":
            continue
        decorators = _decorator_names(member) | pending
        pending = set()
        key = member.child_by_field_name("name") or member.child_by_field_name("property")
        name = _member_key(key) if key is not None else None
        if name is None:
            if member.type not in ("class_static_block",):
                parents.is_open = True
            continue
        if "action" in decorators:
            actions.append(name)
        elif member.type != "method_definition":
            if name == "actions":
                parents.is_open = True
            value = member.child_by_field_name("value")
            text = string_value(value) if value is not None and value.type == "string" else None
            props[name] = text if text and _IDENT_RE.match(text) else None
    parents.stamp(file_node, "class")
    file_node.extra["ember_class"] = _text(name_node)
    if actions:
        file_node.extra["ember_class_actions"] = sorted(set(actions))
    if len(props) > MAX_LITERAL_PROPS:
        file_node.extra["ember_shape"] = "open"
    elif props:
        file_node.extra["ember_props"] = props
