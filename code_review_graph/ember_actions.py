"""Where an Ember action goes when the class that sends it does not handle it.

:mod:`code_review_graph.ember_resolver` binds ``this.send('x')`` to the action
``x`` of the sender's own class, its mixins or its parent. This module answers
the cases that leave the class (round 17):

* ``this.sendAction('onSave')`` in a component runs what the template that
  invokes the component passed as ``onSave``:

  - ``onSave="save"`` sends ``save`` to the template's owner: the component
    whose template it is, or the controller of a route template and then the
    routes;
  - ``onSave=(action "save")`` / ``@onSave={{action "save"}}`` is the action
    ``save`` of the owner itself (a component, or a route template's
    controller; never a route);
  - ``onSave=(route-action "save")`` is the action ``save`` of a route;
  - ``onSave=onSave`` / ``(action onSave)`` in a component template passes on
    what that component was given (followed a few levels), or is a method of
    that component;
  - an invocation that does not pass ``onSave`` uses the component's own
    default (``onSave: 'save'`` in the class), sent to the template's owner.

* ``this.onSave()`` / ``this.onSave?.()`` in a classic component with no member
  ``onSave`` on its chain calls what the template passed (round 19). Only a
  value that can be called is followed: ``(action "save")``,
  ``(route-action "save")`` or a property passed on that leads to one of those
  or to a method; never a quoted name or a class default name.

* ``this.send('x')`` in a controller or a route with no action ``x`` goes to
  the router, which asks the active routes, deepest first.

What makes a target provable:

* A template's owner is found by name only: ``templates/components/x.hbs`` (or
  a co-located ``components/x.hbs``) belongs to component ``x``, and
  ``templates/a/b.hbs`` to the route ``a.b`` of ``router.js``. A partial, a
  ``layoutName`` template and a template no route is named after have no known
  owner and bind nothing.
* "This class has no such action" is only said of a module whose ``extend``
  chain was read whole: a literal, default imports from the repository (each
  followed) and imports from packages. A native class, a parent built in the
  same file, a named import of a repository module or two actions under one
  name make the answer unknown, and unknown binds nothing.
* The router asks the deepest active route first, so a route below the sender
  that also defines the action makes the target depend on the URL: no bind.
  Otherwise the nearest of the route and its parents (``route_parent`` from
  ``router.js``, so ``resetNamespace`` routes keep their parent) wins.
* A component template is also rendered for the component's subclasses, whose
  own action of that name would run instead; they are all asked.
* The call site binds only when every invocation that can be followed agrees
  on ONE handler. Several handlers (a button used by ten screens) stay
  unresolved rather than picking one.

The names the router itself sends (``willTransition``, ``error``, ...) are
never bound. Like the rest of the resolver this reads the graph only.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Optional

from .ember_extract import dasherize
from .ember_template import ARGS_TRUNCATED

if TYPE_CHECKING:
    from .ember_resolver import _ModuleIndex, _Resolver

#: ``_action`` answers: a node, or one of these.
ABSENT, UNKNOWN = "absent", "unknown"
#: How many templates an argument may be passed on through.
MAX_PASS_DEPTH = 4
#: Events the router sends by these names; a ``send`` of one is not followed.
ROUTER_EVENTS = frozenset({
    "willTransition", "didTransition", "loading", "error", "queryParamsDidChange",
    "finalizeQueryParamChange", "refresh", "invalidateSession", "sessionInvalidated",
    "sessionAuthenticated", "authorizationFailed", "sessionRequiresAuthentication",
    "willChangeContext", "collectTitleTokens",
})
_IMPLICIT_ROUTES = ("index", "loading", "error")
_APPLICATION = "application"
_WINDOWS_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")


class ActionBubbling:
    """Answers ``send_target`` and ``send_action_target`` for one resolver pass."""

    def __init__(self, resolver: "_Resolver", index: "_ModuleIndex",
                 reexports: dict[str, list[str]]) -> None:
        self.r = resolver
        self.index = index
        self.reexports = reexports
        self._closed: dict[str, bool] = {}
        self._action_cache: dict[tuple[str, str], str] = {}
        self._roles: Optional[dict[str, tuple[str, str, str]]] = None
        self._children: Optional[dict[str, list[str]]] = None
        self._routes: Optional[dict[str, dict[str, str]]] = None
        self._route_files: dict[tuple[str, str], Optional[str]] = {}
        self._invocations: Optional[dict[str, list[tuple[str, int, dict]]]] = None
        self._owners: dict[str, Optional[tuple]] = {}
        self._handler_cache: dict[tuple[str, str, str], object] = {}

    # -- what a module is ------------------------------------------------
    def _role(self, path: str) -> Optional[tuple[str, str, str]]:
        """(app root, kind, name) of a module file, by the naming convention."""
        if self._roles is None:
            self._roles = {}
            for root in self.index.roots:
                for (kind, name), paths in self.index.by_root[root].items():
                    for item in paths:
                        self._roles.setdefault(item, (root, kind, name))
        return self._roles.get(path)

    def _descendants(self, path: str) -> list[str]:
        """*path* and every module whose ``extend`` chain reaches it."""
        if self._children is None:
            self._children = {}
            self.r._file_extra(path)
            for child in sorted(self.r._file_extras or ()):
                for parent in self.r._parents(child, self.index, self.reexports):
                    self._children.setdefault(parent, []).append(child)
        out, stack = [path], [path]
        while stack:
            for child in self._children.get(stack.pop(), ()):
                if child not in out:
                    out.append(child)
                    stack.append(child)
        return out

    def _import_kind(self, path: str, line: object) -> str:
        """``repo`` (one module of the repository), ``external`` or ``unknown``."""
        targets = self.r._import_targets(path, line)
        inside = [t for t in targets if t in self.index.files]
        if len(inside) == 1:
            return "repo"
        if inside or not targets:
            return "unknown"
        for target in targets:
            head = "/".join(target.split("/")[:2 if target.startswith("@") else 1])
            if (target.startswith((".", "/")) or _WINDOWS_ABS_RE.match(target)
                    or head in self.r.app_prefixes):
                return "unknown"
        return "external"

    def _is_closed(self, path: str) -> bool:
        """Was every place this module's own members can come from read?"""
        if path not in self._closed:
            extra = self.r._file_extra(path)
            closed = extra.get("ember_shape") in ("extend", "class")
            if closed:
                named = extra.get("ember_extends_named")
                lines = extra.get("ember_extends")
                closed = all(
                    self._import_kind(path, line) == "external"
                    for line in (named if isinstance(named, list) else ())
                ) and all(
                    self._import_kind(path, line) != "unknown"
                    for line in (lines if isinstance(lines, list) else ())
                )
            self._closed[path] = closed
        return self._closed[path]

    def _action(self, path: str, name: str) -> str:
        """The action *name* an instance of the module at *path* runs.

        A node's qualified name, :data:`ABSENT` when the whole chain was read
        and has none, :data:`UNKNOWN` otherwise. Same order as Ember: the
        module's own literal, its mixins (last applied first), its parent.
        """
        key = (path, name)
        if key not in self._action_cache:
            self._action_cache[key] = self._walk(path, name, set(), 0)
        return self._action_cache[key]

    def _walk(self, path: str, name: str, seen: set[str], depth: int) -> str:
        if path in seen:
            return ABSENT
        if depth > 8:
            return UNKNOWN
        seen.add(path)
        members = self.r._members(path)
        hit = members["action"].get(name)
        if hit is not None:
            return hit
        if name in members["action_twins"] or not self._is_closed(path):
            return UNKNOWN
        extra = self.r._file_extra(path)
        declared = extra.get("ember_class_actions")
        if isinstance(declared, list) and name in declared:
            # A native class: its ``@action`` methods are its actions.
            nodes = [f[1] for f in self.r._functions(path)
                     if f[0] == name and f[2] == extra.get("ember_class")]
            return nodes[0] if len(nodes) == 1 else UNKNOWN
        for parent in self.r._parents(path, self.index, self.reexports):
            found = self._walk(parent, name, seen, depth + 1)
            if found != ABSENT:
                return found
        return ABSENT

    def _prop(self, path: str, name: str) -> tuple[str, Optional[str]]:
        """A component's own default for argument *name*.

        ``("value", text)`` for ``name: 'text'``, ``("method", node)`` for a
        method, ``("absent", None)`` when the read chain never sets it, else
        ``("unknown", None)``.
        """
        seen: set[str] = set()

        def walk(current: str, depth: int) -> tuple[str, Optional[str]]:
            if current in seen:
                return "absent", None
            if depth > 8:
                return "unknown", None
            seen.add(current)
            members = self.r._members(current)
            if name in members["method"]:
                return "method", members["method"][name]
            if name in members["method_twins"]:
                return "unknown", None
            props = self.r._file_extra(current).get("ember_props")
            if isinstance(props, dict) and name in props:
                value = props[name]
                return ("value", value) if isinstance(value, str) else ("unknown", None)
            if not self._is_closed(current):
                return "unknown", None
            for parent in self.r._parents(current, self.index, self.reexports):
                found = walk(parent, depth + 1)
                if found[0] != "absent":
                    return found
            return "absent", None

        return walk(path, 0)

    # -- routes ----------------------------------------------------------
    def _route_table(self, root: str) -> dict[str, str]:
        """Route name -> parent route name (``""`` under the application route)."""
        if self._routes is None:
            self._routes = {}
            for row in self.r.conn.execute(
                    "SELECT file_path, extra FROM nodes WHERE kind = 'Endpoint' "
                    "AND extra LIKE '%\"framework\": \"ember\"%' "
                    "ORDER BY file_path, line_start, qualified_name"):
                extra = self.r.loads(row["extra"])
                if extra.get("ember_kind") != "route" or not extra.get("route_name"):
                    continue
                router_root = row["file_path"].rsplit("/", 1)[0]
                parent = extra.get("route_parent")
                self._routes.setdefault(router_root, {}).setdefault(
                    str(extra["route_name"]), parent if isinstance(parent, str) else "")
        return self._routes.get(root, {})

    def _route_parent(self, root: str, name: str) -> Optional[str]:
        """Parent of route *name*, ``""`` for a top-level one, None when not a route."""
        table = self._route_table(root)
        if not table:
            return None
        if name in table:
            return table[name]
        head, _, leaf = name.rpartition(".")
        if leaf in _IMPLICIT_ROUTES and (not head or head in table):
            return head
        return None

    def _route_file(self, root: str, name: str) -> Optional[str]:
        """The route module of *name*; ``""`` when the answer is not one file."""
        key = (root, name)
        if key not in self._route_files:
            path, reason = self.index.lookup("route", name.replace(".", "/"), root + "/router.js")
            if path is not None:
                path = self.r._follow_reexport(path, self.reexports)
            self._route_files[key] = "" if (path is None and reason == "ambiguous") else path
        return self._route_files[key]

    def _routes_below(self, root: str, name: str) -> list[str]:
        """Route modules that can be active below route *name*."""
        table = self._route_table(root)
        below: set[str] = set()
        for route in table:
            current, hops = route, 0
            while current and hops < 20:
                current, hops = table.get(current, ""), hops + 1
                if current == name:
                    below.add(route)
                    break
        if name == _APPLICATION:
            below.update(table)
        files: list[str] = []
        prefix = name.replace(".", "/") + "/"
        for (kind, module), paths in self.index.by_root.get(root, {}).items():
            if kind != "route":
                continue
            dotted = module.replace("/", ".")
            if dotted == name:
                continue
            # A module the router does not list by name (``a/index``, ``a/loading``)
            # still belongs under ``a``.
            if name == _APPLICATION or dotted in below or module.startswith(prefix) or any(
                    module.startswith(b.replace(".", "/") + "/") for b in below):
                files.extend(paths)
        return sorted(set(files))

    def _route_handler(self, root: str, name: str, action: str) -> str:
        """The route action a ``send`` reaching the router from route *name* runs."""
        key = (root, name, action)
        if key in self._handler_cache:
            return self._handler_cache[key]  # type: ignore[return-value]
        result = self._route_handler_uncached(root, name, action)
        self._handler_cache[key] = result
        return result

    def _route_handler_uncached(self, root: str, name: str, action: str) -> str:
        if action in ROUTER_EVENTS:
            return UNKNOWN
        if name != _APPLICATION and self._route_parent(root, name) is None:
            return UNKNOWN
        for path in self._routes_below(root, name):
            if self._action(self.r._follow_reexport(path, self.reexports), action) != ABSENT:
                # A deeper route may answer first: which one depends on the URL.
                return UNKNOWN
        current: Optional[str] = name
        for _ in range(20):
            path = self._route_file(root, current)
            if path == "":
                return UNKNOWN
            if path is not None:
                found = self._action(path, action)
                if found != ABSENT:
                    return found
            if current == _APPLICATION:
                return ABSENT
            parent = self._route_parent(root, current)
            if parent is None:
                return UNKNOWN
            current = parent or _APPLICATION
        return UNKNOWN

    def _controller_handler(self, root: str, name: str, action: str, bubbles: bool) -> str:
        """The action the controller of route *name* runs, then (a name sent) the routes."""
        if name != _APPLICATION and self._route_parent(root, name) is None:
            return UNKNOWN
        route = self._route_file(root, name)
        if route == "":
            return UNKNOWN
        if route is not None and any(
                self._prop(route, key)[0] != "absent"
                for key in ("controllerName", "templateName", "renderTemplate")):
            # The route may render this template for another controller.
            return UNKNOWN
        path, reason = self.index.lookup(
            "controller", name.replace(".", "/"), root + "/router.js")
        if path is None and reason == "ambiguous":
            return UNKNOWN
        if path is not None:
            found = self._action(self.r._follow_reexport(path, self.reexports), action)
            if found != ABSENT:
                return found
        return self._route_handler(root, name, action) if bubbles else ABSENT

    # -- this.send('x') --------------------------------------------------
    def send_target(self, path: str, action: str) -> Optional[str]:
        """Handler of ``this.send(action)`` written in *path* when its own chain has none."""
        if action in ROUTER_EVENTS:
            return None
        targets: set[str] = set()
        users = self._descendants(path)
        for user in users:
            role = self._role(user)
            found = self._action(user, action)
            if found == UNKNOWN:
                return None
            if found != ABSENT:
                targets.add(found)
                continue
            if role is None:
                return None
            root, kind, name = role
            if kind == "mixin":
                # Never an instance itself: the classes that mix it in are asked.
                continue
            if kind == "component":
                # A component's ``send`` goes no further than its own actions.
                continue
            if kind not in ("route", "controller"):
                return None
            dotted = name.replace("/", ".")
            if dotted != _APPLICATION and self._route_parent(root, dotted) is None:
                # Not a route of the router: a base class when others extend it.
                if len(self._descendants(user)) > 1:
                    continue
                return None
            found = self._route_handler(root, dotted, action)
            if found == UNKNOWN:
                return None
            if found != ABSENT:
                targets.add(found)
        return next(iter(targets)) if len(targets) == 1 else None

    # -- this.sendAction('attr') -----------------------------------------
    def _component_file(self, ref: str, name: str, consumer: str) -> Optional[str]:
        name = "/".join(dasherize(part) for part in name.split("/"))
        path, _reason = self.index.lookup("component", name, consumer)
        if path is None:
            return None
        if ref == "invocable" and self.index.lookup("helper", name, consumer)[0]:
            return None
        return self.r._follow_reexport(path, self.reexports)

    def _load_invocations(self) -> dict[str, list[tuple[str, int, dict]]]:
        """Component module -> the (template, line, arguments) that invoke it."""
        if self._invocations is None:
            self._invocations = {}
            for row in self.r.conn.execute(
                    "SELECT qualified_name, extra FROM nodes WHERE kind = 'File' "
                    "AND language = 'handlebars' AND extra LIKE '%\"ember_calls\"%' "
                    "ORDER BY qualified_name"):
                calls = self.r.loads(row["extra"]).get("ember_calls")
                for call in calls if isinstance(calls, list) else ():
                    if not (isinstance(call, list) and len(call) == 4
                            and isinstance(call[1], str) and isinstance(call[3], dict)):
                        continue
                    target = self._component_file(str(call[0]), call[1], row["qualified_name"])
                    if target is not None:
                        self._invocations.setdefault(target, []).append(
                            (row["qualified_name"], int(call[2] or 0), call[3]))
        return self._invocations

    def _owner(self, template: str) -> Optional[tuple]:
        """Whose template *template* is: ``("component", file)`` or ``("route", root, name)``."""
        if template not in self._owners:
            owner: Optional[tuple] = None
            root = self.index.root_of(template)
            if root is not None:
                rel = template[len(root) + 1:]
                for kind, name in self.index._keys(rel):
                    if kind == "component_template":
                        templates = self.index.by_root[root].get((kind, name), [])
                        classes = self.index.by_root[root].get(("component", name), [])
                        if len(templates) == 1 and len(classes) == 1:
                            owner = ("component",
                                     self.r._follow_reexport(classes[0], self.reexports))
                    elif kind == "template":
                        dotted = name.replace("/", ".")
                        templates = self.index.by_root[root].get((kind, name), [])
                        if len(templates) == 1 and (
                                dotted == _APPLICATION
                                or self._route_parent(root, dotted) is not None):
                            owner = ("route", root, dotted)
            self._owners[template] = owner
        return self._owners[template]

    def _owner_action(self, owner: tuple, action: str, bubbles: bool) -> Optional[set[str]]:
        """Handlers of *action* sent to (or closed over) a template's owner; None = unknown."""
        if owner[0] == "route":
            found = self._controller_handler(owner[1], owner[2], action, bubbles)
            if found == UNKNOWN:
                return None
            return set() if found == ABSENT else {found}
        out: set[str] = set()
        for user in self._descendants(owner[1]):
            if bubbles and self.r._file_extra(user).get("ember_shape") != "extend":
                # A name is delivered with ``send``, which only a classic
                # (``extend``) class is known to have.
                return None
            # The template is rendered for a subclass too, whose action wins.
            found = self._action(user, action)
            if found == UNKNOWN:
                return None
            if found != ABSENT:
                out.add(found)
        return out

    def _any_route_action(self, root: Optional[str], action: str) -> Optional[set[str]]:
        """``(route-action "x")`` in a component: the one route that defines ``x``."""
        if root is None or action in ROUTER_EVENTS:
            return None
        out: set[str] = set()
        for path in self._routes_below(root, _APPLICATION) + [
                p for p in [self._route_file(root, _APPLICATION)] if p]:
            found = self._action(self.r._follow_reexport(path, self.reexports), action)
            if found == UNKNOWN:
                return None
            if found != ABSENT:
                out.add(found)
        return out if len(out) == 1 else None

    def _value_handlers(self, template: str, code: str, depth: int,
                        sent_to: Optional[tuple],
                        closures_only: bool = False) -> Optional[set[str]]:
        """Handlers an argument value written in *template* stands for; None = unknown.

        *sent_to* is the owner of the template that invokes the component calling
        ``sendAction``: a NAME, wherever it was first written, is sent there.
        None when that component was given another ``target``.

        *closures_only*: the value is CALLED (``this.onSave()``), so a name is
        not followed at any level: a string cannot be called.
        """
        owner = self._owner(template)
        kind, _, name = code.partition(":")
        if owner is None or not name:
            return None
        if kind == "s":
            if closures_only:
                return None
            return self._owner_action(sent_to, name, True) if sent_to else None
        if kind == "a":
            return self._owner_action(owner, name, False)
        if kind == "r":
            if owner[0] == "route":
                found = self._route_handler(owner[1], owner[2], name)
                return None if found == UNKNOWN else (set() if found == ABSENT else {found})
            return self._any_route_action(self.index.root_of(template), name)
        if kind not in ("p", "g") or owner[0] != "component" or depth >= MAX_PASS_DEPTH:
            return None
        # ``onSave=onSave``: what each class this template renders for was given.
        out: set[str] = set()
        for user in self._descendants(owner[1]):
            out |= self._argument_handlers(
                user, name, depth + 1, sent_to, kind == "p", closures_only)
        return out

    def _argument_handlers(self, component: str, attr: str, depth: int,
                           sent_to: Optional[tuple], own_members: bool,
                           closures_only: bool = False) -> set[str]:
        """Handlers the property *attr* of *component* stands for when its template
        passes it on to a child: over the invocations of *component*.

        An invocation that cannot be followed is left out: it can add a handler,
        never take one away.
        """
        state, value = self._prop(component, attr)
        out: set[str] = set()
        if state == "method" and value is not None and own_members:
            out.add(value)
        for template, _line, args in self._load_invocations().get(component, ()):
            code = args.get(attr)
            if code is None:
                if (closures_only or state != "value" or value is None
                        or ARGS_TRUNCATED in args):
                    continue
                # The class default, a name.
                code = "s:" + value
            found = self._value_handlers(template, str(code), depth, sent_to, closures_only)
            if found:
                out |= found
        return out

    def _names_go_to_owner(self, component: str, args: dict) -> bool:
        """Does a name this component sends go to the owner of the invoking template?

        Not when the invocation or the class sets ``target`` to something else.
        """
        for key in ("target", "targetObject"):
            if args.get(key, "this") != "this" or self._prop(component, key)[0] != "absent":
                return False
        return True

    def closure_call_target(self, path: str, attr: str) -> Optional[tuple[str, str]]:
        """(handler, first template) of ``this.attr()`` written in *path*, when
        ``attr`` is no member of the class and a template passes it in.

        Only a value that can be called counts: ``(action "x")``,
        ``(route-action "x")``, or a property or an argument passed on
        (``onSave=onSave``, ``(action onSave)``, ``@onSave``) that leads to one
        of those or to a method. A quoted name (``onSave="save"``) and the
        class's own default name are strings, which ``sendAction`` sends and a
        call cannot run: they are never followed here.
        """
        return self.send_action_target(path, attr, closures_only=True)

    def send_action_target(self, path: str, attr: str,
                           closures_only: bool = False) -> Optional[tuple[str, str]]:
        """(handler, first template) of ``this.sendAction(attr)`` written in *path*."""
        targets: set[str] = set()
        via: list[str] = []
        for user in self._descendants(path):
            role = self._role(user)
            if role is None or role[1] != "component":
                continue
            state, value = self._prop(user, attr)
            if closures_only and state == "method" and value is not None:
                # A subclass has its own method of that name, which the call
                # runs there: one more handler, so the call site stays unbound
                # unless every other one agrees.
                targets.add(value)
            for template, line, args in self._load_invocations().get(user, ()):
                code = args.get(attr)
                if code is None:
                    # Not passed: the class's own default, when it is a name.
                    if (closures_only or state != "value" or value is None
                            or ARGS_TRUNCATED in args):
                        continue
                    code = "s:" + value
                sent_to = None if closures_only else (
                    self._owner(template) if self._names_go_to_owner(user, args) else None)
                found = self._value_handlers(template, str(code), 0, sent_to, closures_only)
                if found:
                    targets |= found
                    via.append(f"{template}:{line}")
        if len(targets) != 1 or not via:
            # No template passed it (a subclass method alone is not a closure).
            return None
        return next(iter(targets)), sorted(via)[0]
