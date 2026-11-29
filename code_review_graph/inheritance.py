"""Which class a name means, and which ancestor declares an inherited method.

``this.handle()`` in ``Leaf`` runs ``Alpha.handle`` when ``Leaf extends Alpha``
and only ``Alpha`` declares ``handle``. The parser reads one file, so it writes
``<leaf file>::Leaf.handle``, which names no node, and ``callers_of`` on
``Alpha.handle`` finds nothing. The same goes for ``pet.getName()`` when
``getName`` is declared on ``Pet``'s base class. See: #984

This index answers both questions from the stored graph:

* A class is known by its qualified name, never by its short name alone. Two
  files may each declare a ``Widget``.
* A name in an ``extends`` clause, or a declared receiver type, means a class
  only when the file says which one: the same file, a file it imports, a Java
  ``java_type`` or same-package class, or a PHP class in the same namespace.
* An inherited method is the nearest one up the superclass chain. Where a class
  has more than one parent that could hold code (Python), it must be the only
  declaration among all ancestors, so no lookup order can pick another. A
  parent the graph cannot name stops the walk, because it may declare the
  method itself.

Contributed in idea by #1036 (Anthony Ala).
"""

from __future__ import annotations

import json
import sqlite3
from typing import Optional

#: Languages where a class has one superclass and its other parents are
#: interfaces. A parent the graph cannot name is then taken to be an interface
#: when another parent is a known class.
_SINGLE_SUPERCLASS = frozenset({
    "java", "csharp", "typescript", "tsx", "javascript", "php",
})

#: How far up a chain to walk before giving up.
_MAX_DEPTH = 32


def _load_extra(raw: Optional[str]) -> dict:
    try:
        payload = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _is_interface(language: str, extra: dict) -> bool:
    """Does this Class node hold no code a subclass inherits through extends?"""
    if language == "java":
        return extra.get("java_kind") == "interface"
    if language in ("typescript", "tsx"):
        return extra.get("typescript_kind") in (
            "interface_declaration", "type_alias_declaration",
        )
    if language == "php":
        return extra.get("php_kind") in ("interface", "trait")
    return False


def _strip_type(raw: str) -> str:
    """``Base<T>`` -> ``Base``; ``Foo[]`` -> ``Foo``; whitespace trimmed."""
    text = raw.strip()
    for stop in ("<", "(", "["):
        text = text.split(stop, 1)[0]
    return text.strip()


class InheritanceIndex:
    """Class identities, their parents and their methods, read once from a graph.

    ``import_targets`` maps each file to the files it imports, as
    ``GraphStore._import_evidence`` builds it. ``raw_imports`` maps a file to
    the imports that name no file, short name to full name: a Java test under
    ``src/test`` imports ``org.acme.owner.Owner`` that way. The full name finds
    the class, or shows it comes from outside the graph, so a same-package class
    with that short name is not mistaken for it.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        import_targets: dict[str, set[str]],
        raw_imports: dict[str, dict[str, str]],
    ) -> None:
        self._imports = import_targets
        self._raw_imports = raw_imports
        # qualified name -> (short name, file, language, is_interface)
        self._classes: dict[str, tuple[str, str, str, bool]] = {}
        self._by_name: dict[str, list[str]] = {}
        self._java_fqcn: dict[str, Optional[str]] = {}
        self._java_package: dict[str, str] = {}
        # Java class -> {field name: declared type} of its non-private fields.
        self._fields: dict[str, dict] = {}
        for row in conn.execute(
            "SELECT qualified_name, name, file_path, parent_name, language, extra "
            "FROM nodes WHERE kind = 'Class'"
        ):
            qualified = row["qualified_name"]
            language = row["language"] or ""
            extra = _load_extra(row["extra"])
            self._classes[qualified] = (
                row["name"], row["file_path"], language,
                _is_interface(language, extra),
            )
            self._by_name.setdefault(row["name"], []).append(qualified)
            fields = extra.get("java_fields")
            if language == "java" and isinstance(fields, dict) and fields:
                self._fields[qualified] = fields
            package = extra.get("java_package")
            if language == "java" and isinstance(package, str) and package:
                self._java_package.setdefault(row["file_path"], package)
                outer = f"{row['parent_name']}." if row["parent_name"] else ""
                fqcn = f"{package}.{outer}{row['name']}"
                # Two nodes for one name is no evidence for either.
                self._java_fqcn[fqcn] = (
                    qualified if fqcn not in self._java_fqcn else None
                )

        self._php_namespaces: dict[str, set[str]] = {}
        for row in conn.execute(
            "SELECT file_path, extra FROM nodes "
            "WHERE kind = 'File' AND extra LIKE '%\"php_namespaces\"%'"
        ):
            declared = _load_extra(row["extra"]).get("php_namespaces")
            if isinstance(declared, list):
                self._php_namespaces[row["file_path"]] = {
                    ns for ns in declared if isinstance(ns, str) and ns
                }
        # ``App\Mail\Mailer`` -> its class node, like ``_java_fqcn``.
        self._php_fqn: dict[str, Optional[str]] = {}
        for qualified, (name, file_path, language, _) in self._classes.items():
            if language != "php":
                continue
            for namespace in self._php_namespaces.get(file_path, ()):
                fqn = f"{namespace}\\{name}"
                self._php_fqn[fqn] = qualified if fqn not in self._php_fqn else None

        # (class, method name) -> the method node. A method's qualified name is
        # ``<file>::<parent_name>.<name>``, so its class is everything before
        # the last dot.
        self._methods: dict[tuple[str, str], str] = {}
        # Every declaration of a name in one class: an overloaded method has
        # one node per signature, and a call may mean any of them.
        self._overloads: dict[tuple[str, str], list[str]] = {}
        for row in conn.execute(
            "SELECT qualified_name, name FROM nodes "
            "WHERE kind IN ('Function', 'Test') AND parent_name IS NOT NULL "
            "ORDER BY qualified_name"
        ):
            owner = row["qualified_name"].rpartition(".")[0]
            if owner in self._classes:
                self._methods.setdefault((owner, row["name"]), row["qualified_name"])
                self._overloads.setdefault((owner, row["name"]), []).append(
                    row["qualified_name"],
                )

        self._raw_parents: dict[str, list[tuple[str, dict]]] = {}
        for row in conn.execute(
            "SELECT source_qualified, target_qualified, extra FROM edges "
            "WHERE kind = 'INHERITS'"
        ):
            if row["source_qualified"] in self._classes:
                self._raw_parents.setdefault(row["source_qualified"], []).append(
                    (row["target_qualified"], _load_extra(row["extra"])),
                )

        self._parents: dict[str, tuple[list[str], bool]] = {}
        self._inherited: dict[tuple[str, str], Optional[str]] = {}

    # -- Lookups ------------------------------------------------------------

    def is_class(self, qualified_name: str) -> bool:
        return qualified_name in self._classes

    def has_parents(self, qualified_name: str) -> bool:
        return qualified_name in self._raw_parents

    def java_package(self, file_path: str) -> Optional[str]:
        """The package a Java file declares, as the parser recorded it."""
        return self._java_package.get(file_path)

    def method_of(self, class_name: str, method: str) -> Optional[str]:
        """The method *class_name* declares itself, if any."""
        return self._methods.get((class_name, method))

    def overloads_of(self, class_name: str, method: str) -> list[str]:
        """Every method named *method* that *class_name* declares itself."""
        return list(self._overloads.get((class_name, method), ()))

    def scope_methods(self, class_name: str, method: str) -> list[str]:
        """The methods a bare ``method()`` call inside *class_name* can mean.

        Java looks a plain call up in the class that makes it and then in what
        that class inherits. The nearest class holding the name answers, with
        every overload it declares. Empty when no class the graph holds the name
        in a chain it fully knows: the call may then be a static import, an
        enclosing class's method, or inherited from outside the graph.
        """
        own = self.overloads_of(class_name, method)
        if own:
            return own
        inherited = self.inherited_method(class_name, method)
        if inherited is None:
            return []
        return self.overloads_of(inherited.rpartition(".")[0], method) or [inherited]

    def resolve_type(
        self, raw: str, context_file: str, language: str,
    ) -> Optional[str]:
        """The one class *raw* can mean when written in *context_file*.

        None when the file gives no evidence, when two classes fit, or when the
        name comes from outside the graph.
        """
        text = _strip_type(raw)
        if language == "php":
            absolute = text.startswith("\\")
            namespace, _, name = text.strip("\\").rpartition("\\")
        else:
            absolute = False
            namespace, name = "", text.rpartition(".")[2]
        candidates = self._by_name.get(name, [])
        nested_only: list[str] = []
        if language == "java" and candidates:
            # ``Map.Entry`` is the ``Entry`` inside ``Map``, never a top-level
            # ``Entry``; a package prefix (lower case) says nothing here.
            chain = ".".join(part for part in text.split(".") if part[:1].isupper())
            if "." in chain:
                candidates = [
                    c for c in candidates
                    if f".{c.rpartition('::')[2]}".endswith(f".{chain}")
                ]
            else:
                # A nested class is known by its bare name inside its own file
                # or through an import that spells it; elsewhere ``List`` is
                # not ``Outer.List``.
                nested_only = [c for c in candidates if "." in c.rpartition("::")[2]]
        if not candidates:
            return None
        if namespace:
            # ``\App\Base`` or ``Sub\Base``: the namespace says which. A
            # relative one sits under the file's namespace, or under the
            # namespace a ``use`` gave its first part.
            wanted = {namespace}
            if not absolute:
                head, _, rest = namespace.partition("\\")
                wanted = {
                    f"{ns}\\{namespace}"
                    for ns in self._php_namespaces.get(context_file, ())
                }
                for target in self._imports.get(context_file, ()):
                    if target.rpartition("\\")[2] == head and "\\" in target:
                        wanted.add(f"{target}\\{rest}" if rest else target)
            return self._only([
                c for c in candidates
                if self._php_namespaces.get(self._classes[c][1], set()) & wanted
            ])
        same_file = [c for c in candidates if self._classes[c][1] == context_file]
        if same_file:
            return self._only(same_file)
        full_name = self._raw_imports.get(context_file, {}).get(name)
        if full_name is not None and language == "java":
            # None when the class is outside the graph (``java.util.Date``).
            return self._java_fqcn.get(full_name)
        if full_name is not None and language == "php":
            return self._php_fqn.get(full_name.strip("\\"))
        if nested_only:
            # A member type is inherited: ``Builder`` inside a subclass of
            # ``Mail`` is ``Mail.Builder``.
            # A bound INHERITS target is ``file::Outer`` (inherits_binder), a
            # bare one is the name as written: both give the class name here.
            inherited_outers = {
                _strip_type(raw).rpartition("::")[2].rpartition(".")[2]
                for qualified, entry in self._classes.items()
                if entry[1] == context_file
                for raw, _ in self._raw_parents.get(qualified, ())
            }
            dropped = {
                c for c in nested_only
                if c.rpartition("::")[2].rsplit(".", 2)[-2] not in inherited_outers
            }
            candidates = [c for c in candidates if c not in dropped]
        imported_files = self._imports.get(context_file, set())
        imported = [c for c in candidates if self._classes[c][1] in imported_files]
        if imported:
            return self._only(imported)
        if language == "java":
            package = self._java_package.get(context_file)
            if package:
                return self._only([
                    c for c in candidates
                    if self._java_package.get(self._classes[c][1]) == package
                ])
        if language == "php":
            namespaces = self._php_namespaces.get(context_file, set())
            if namespaces:
                return self._only([
                    c for c in candidates
                    if self._php_namespaces.get(self._classes[c][1], set())
                    & namespaces
                ])
        return None

    def parent_class(self, child: str, raw: str, extra: dict) -> Optional[str]:
        """The class a supertype written *raw* on *child* means, if the file says.

        *extra* is the INHERITS edge's own (a Java edge carries ``java_type``).
        None for a child the graph does not hold as a class.
        """
        if child not in self._classes:
            return None
        return self._resolve_parent(child, raw, extra)

    def inherited_method(self, class_name: str, method: str) -> Optional[str]:
        """The ancestor method a call to *method* on *class_name* runs, if sure.

        The class itself is not consulted: callers check ``method_of`` first.
        """
        key = (class_name, method)
        if key not in self._inherited:
            self._inherited[key] = self._walk(class_name, method)
        return self._inherited[key]

    def class_file(self, qualified_name: str) -> str:
        """The file that declares a class the index holds."""
        return self._classes[qualified_name][1]

    def inherited_field(self, class_name: str, field: str) -> Optional[tuple[str, str]]:
        """(declaring ancestor, declared type) of a field a Java class inherits.

        The nearest superclass declaring a non-private field of the name, when
        every superclass up to it is a class the graph holds. The class itself
        is not consulted. None when no known ancestor has it;
        ``field_lookup_unsure`` then says whether an unknown one might.
        """
        return self._field_walk(class_name, field)[0]

    def field_lookup_unsure(self, class_name: str, field: str) -> bool:
        """Did the walk for *field* stop at a superclass the graph cannot name?"""
        return self._field_walk(class_name, field)[1]

    def _field_walk(
        self, class_name: str, field: str,
    ) -> tuple[Optional[tuple[str, str]], bool]:
        current = class_name
        seen = {current}
        for _ in range(_MAX_DEPTH):
            if self._classes[current][2] != "java":
                return None, True
            parents, unknown = self._parents_of(current)
            if not parents:
                # No class parent the graph knows: an unresolved supertype may
                # be the superclass, and it may declare the field.
                return None, unknown
            if len(parents) > 1 or parents[0] in seen:
                return None, True
            current = parents[0]
            seen.add(current)
            declared = self._fields.get(current, {}).get(field)
            if isinstance(declared, str) and declared:
                return (current, declared), False
        return None, True

    def ancestor_declares(self, class_name: str, method: str) -> bool:
        """Does any ancestor the graph can name declare *method* itself?

        For deciding whether a call on *class_name* may mean an inherited
        overload instead of one the class declares. Parents the graph cannot
        name are not followed, so this is a floor, not proof of absence.
        """
        seen = {class_name}
        frontier = [class_name]
        for _ in range(_MAX_DEPTH):
            if not frontier:
                return False
            next_frontier: list[str] = []
            for current in frontier:
                for parent in self._parents_of(current)[0]:
                    if parent in seen:
                        continue
                    seen.add(parent)
                    if (parent, method) in self._methods:
                        return True
                    next_frontier.append(parent)
            frontier = next_frontier
        return True

    def may_inherit(self, class_name: str, method: str) -> bool:
        """Could *class_name* inherit a method named *method* from anywhere?

        True when an ancestor declares it, interfaces included (a default
        method is inherited too), and when any ancestor is one the graph cannot
        name, since that one may declare it. False only when every ancestor is
        known and none has the name.
        """
        seen = {class_name}
        frontier = [class_name]
        for _ in range(_MAX_DEPTH):
            if not frontier:
                return False
            next_frontier: list[str] = []
            for current in frontier:
                for raw, extra in self._raw_parents.get(current, ()):
                    parent = self._resolve_parent(current, raw, extra)
                    if parent is None:
                        return True
                    if parent in seen:
                        continue
                    seen.add(parent)
                    if (parent, method) in self._methods:
                        return True
                    next_frontier.append(parent)
            frontier = next_frontier
        return True

    # -- Internals ------------------------------------------------------------

    @staticmethod
    def _only(candidates: list[str]) -> Optional[str]:
        unique = set(candidates)
        return next(iter(unique)) if len(unique) == 1 else None

    def _resolve_parent(self, child: str, raw: str, extra: dict) -> Optional[str]:
        if raw in self._classes:
            return raw
        _, child_file, language, _ = self._classes[child]
        if language == "java":
            java_type = extra.get("java_type")
            if isinstance(java_type, str) and "." in _strip_type(java_type):
                # The parser read the imports and the package for us.
                full_name = _strip_type(java_type)
                found = self._java_fqcn.get(full_name)
                if found is not None or full_name in self._java_fqcn:
                    return found
                # No import: the parser put the name in the file's own package.
                # A member class of the same file is written the same way and
                # comes first in Java's scoping (``Outer.Node`` beside
                # ``class Leaf extends Node``).
                package, _, name = full_name.rpartition(".")
                if package == self._java_package.get(child_file):
                    return self._only([
                        c for c in self._by_name.get(name, ())
                        if self._classes[c][1] == child_file
                    ])
                return None
        return self.resolve_type(raw, child_file, language)

    def _parents_of(self, class_name: str) -> tuple[list[str], bool]:
        """(parents that can hold inherited code, whether any parent is unknown)."""
        if class_name not in self._parents:
            child_is_interface = self._classes[class_name][3]
            known: list[str] = []
            unknown = False
            for raw, extra in self._raw_parents.get(class_name, ()):
                parent = self._resolve_parent(class_name, raw, extra)
                if parent is None:
                    unknown = True
                elif parent == class_name:
                    continue
                elif self._classes[parent][3] and not child_is_interface:
                    # An implemented interface hands down no method body.
                    continue
                elif parent not in known:
                    known.append(parent)
            self._parents[class_name] = (known, unknown)
        return self._parents[class_name]

    def _walk(self, class_name: str, method: str) -> Optional[str]:
        current = class_name
        seen = {current}
        for _ in range(_MAX_DEPTH):
            parents, unknown = self._parents_of(current)
            if len(parents) > 1:
                return self._only_declaration(current, method)
            if not parents:
                return None
            if unknown and self._classes[current][2] not in _SINGLE_SUPERCLASS:
                return None
            parent = parents[0]
            if parent in seen:
                return None
            seen.add(parent)
            found = self._methods.get((parent, method))
            if found:
                return found
            current = parent
        return None

    def _only_declaration(self, class_name: str, method: str) -> Optional[str]:
        """The one ancestor declaring *method*, when every ancestor is known."""
        found: set[str] = set()
        seen = {class_name}
        frontier = [class_name]
        for _ in range(_MAX_DEPTH):
            if not frontier:
                break
            next_frontier: list[str] = []
            for current in frontier:
                parents, unknown = self._parents_of(current)
                if unknown:
                    return None
                for parent in parents:
                    if parent in seen:
                        continue
                    seen.add(parent)
                    declared = self._methods.get((parent, method))
                    if declared:
                        found.add(declared)
                    next_frontier.append(parent)
            frontier = next_frontier
        else:
            return None
        return next(iter(found)) if len(found) == 1 else None
