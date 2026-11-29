"""A default import called under a local name of its own (round 17).

::

    // format-total.js                  // cart.js
    function formatMoney(v) { … }       import formatTotal from './format-total';
    export default formatMoney;         formatTotal(1);

The parser sees one file: it writes the call as ``format-total.js::formatTotal``,
which names no node, because only the other file knows what its default export
is called. A default import binds to the module's default export whatever the
local name is, so the call is ``format-total.js::formatMoney``.

Two halves, both without reading any file but the one parsed:

* :func:`stamp` (parse time) marks each call of a default import's local name
  with the line of its ``import`` statement (``extra["js_default_import"]``).
* :func:`resolve_js_default_imports` (after the build) reads the file that
  import line resolved to, takes the function the parser recorded as its default
  export (``extra["js_default_export"]`` on the File node, which includes an
  anonymous ``export default function () {}`` named after its file) and moves
  the call there. ``TESTED_BY`` mirrors move with their call.

What does not bind: a named import (``import { a as b }``), a namespace import,
a module whose default export is not a function declared in that file (a class,
a call such as ``connect(...)(View)``, a re-export), a local name the calling
file declares itself (a parameter or a variable shadows the import), and an
import that names more than one file. Every pass starts from the name the
parser wrote, kept in ``extra["js_default_raw"]``, so a default export that is
renamed or removed moves the call or puts it back on the next update.

Ember modules are stamped by :mod:`code_review_graph.ember_extract` instead
(``ember_default_import``) and bound by the Ember resolver, which also follows
the ``<app>/…`` module prefix; an edge it stamped is left to it.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Optional

from .constants import CLAIMED_ENDPOINT_KEY

if TYPE_CHECKING:
    from .graph import GraphStore

logger = logging.getLogger(__name__)

#: On a CALLS / TESTED_BY edge: line of the ``import`` statement of the callee.
STAMP_KEY = "js_default_import"
#: On an edge this pass moved: the endpoint the parser wrote, to put it back.
RAW_KEY = "js_default_raw"
RESOLVED_KEY = "js_default_resolved"
#: On the node of an ``export default function () {}`` that has no name.
ANONYMOUS_DEFAULT_KEY = "js_anonymous_default"
JS_LANGUAGES = ("javascript", "typescript", "tsx")

_AMBIGUITY_KEYS = (
    "ambiguous_targets", "ambiguous_target_count", "ambiguous_targets_truncated",
    "unresolved_targets", "unresolved_target_count", "unresolved_targets_truncated",
)
_SCOPES = frozenset({
    "function_declaration", "generator_function_declaration", "function_expression",
    "function", "generator_function", "arrow_function", "method_definition",
})
_MAX_WALK = 400_000


def _text(node) -> str:
    return node.text.decode("utf-8", errors="replace")


def default_imports(root) -> dict[str, int]:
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


def _declared_names(root) -> Optional[set[str]]:
    """Every name the file binds below its imports, or None when it is too big to say.

    Deliberately wide: each identifier of a declarator's left side, of a
    parameter list, of a ``catch`` or ``for … of`` head, and each declared
    function or class name. A name found here may shadow an import.
    """
    names: set[str] = set()
    stack = [root]
    seen = 0
    while stack:
        node = stack.pop()
        seen += 1
        if seen > _MAX_WALK:
            return None
        ntype = node.type
        binder = None
        if ntype == "variable_declarator":
            binder = node.child_by_field_name("name")
        elif ntype in _SCOPES:
            binder = node.child_by_field_name("parameters") or node.child_by_field_name(
                "parameter")
            name = node.child_by_field_name("name")
            if name is not None and ntype != "method_definition":
                names.add(_text(name))
        elif ntype in ("class_declaration", "class"):
            name = node.child_by_field_name("name")
            if name is not None:
                names.add(_text(name))
        elif ntype in ("for_in_statement", "catch_clause"):
            binder = node.child_by_field_name("left") or node.child_by_field_name("parameter")
        if binder is not None:
            inner = [binder]
            while inner:
                current = inner.pop()
                if current.type in ("identifier", "shorthand_property_identifier_pattern"):
                    names.add(_text(current))
                elif current.named_child_count:
                    inner.extend(current.named_children)
        if node.named_child_count:
            stack.extend(node.named_children)
    return names


def stamp(root, file_path: str, nodes: list, edges: list) -> None:
    """Mark the calls of this file that call a default import by its local name."""
    candidates = [
        edge for edge in edges
        if edge.kind == "CALLS" and edge.extra.get("member_call") is None
        and "ember_default_import" not in edge.extra
        and not edge.extra.get("receiver")
    ]
    if not candidates:
        return
    imports = default_imports(root)
    if not imports:
        return
    defined = {n.name for n in nodes if n.kind in ("Function", "Test", "Class", "Type")}
    declared: Optional[set[str]] = None
    walked = False
    for edge in candidates:
        target = edge.target
        qualified = "::" in target
        if qualified:
            owner, _, name = target.rpartition("::")
            if owner == file_path or "." in name:
                continue
        else:
            name = target
        line = imports.get(name)
        if line is None or name in defined:
            continue
        # A parameter or a local of that name shadows the import: the call
        # then means the local, whatever file the parser wrote in front of it.
        if not walked:
            declared, walked = _declared_names(root), True
        if declared is None or name in declared:
            continue
        edge.extra[STAMP_KEY] = line


def _loads(raw: Optional[str]) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def resolve_js_default_imports(store: "GraphStore") -> dict:
    """Bind stamped calls to the default export of the imported file. Re-runnable."""
    conn = store._conn
    stats = {"default_import_calls_bound": 0, "default_import_calls_restored": 0}
    rows = conn.execute(
        "SELECT id, kind, source_qualified, target_qualified, extra, file_path FROM edges "
        "WHERE kind IN ('CALLS', 'TESTED_BY') AND extra LIKE ? "
        "ORDER BY file_path, line, id", (f'%"{STAMP_KEY}"%',)).fetchall()
    if not rows:
        return stats
    defaults: dict[str, str] = {}
    for row in conn.execute(
            "SELECT qualified_name, extra FROM nodes WHERE kind = 'File' AND extra LIKE ?",
            ('%"js_default_export"%',)):
        name = _loads(row["extra"]).get("js_default_export")
        if isinstance(name, str) and name:
            defaults[row["qualified_name"]] = name
    callers = sorted({row["file_path"] for row in rows})
    imports: dict[tuple[str, int], set[str]] = {}
    for start in range(0, len(callers), 450):
        batch = callers[start:start + 450]
        marks = ",".join("?" for _ in batch)
        for row in conn.execute(
                "SELECT source_qualified, line, target_qualified FROM edges "  # noqa: S608
                "WHERE kind = 'IMPORTS_FROM' AND source_qualified IN (" + marks + ")", batch):
            imports.setdefault(
                (row["source_qualified"], row["line"]), set()).add(row["target_qualified"])
    files = {
        row["qualified_name"] for row in conn.execute(
            "SELECT qualified_name FROM nodes WHERE kind = 'File' AND language IN (?, ?, ?)",
            JS_LANGUAGES)
    }
    exists: dict[str, bool] = {}

    def is_function(qualified: str) -> bool:
        if qualified not in exists:
            exists[qualified] = conn.execute(
                "SELECT 1 FROM nodes WHERE qualified_name = ? AND kind IN ('Function', 'Test')",
                (qualified,)).fetchone() is not None
        return exists[qualified]

    updates: dict[str, list[tuple[str, str, int]]] = {}
    for row in rows:
        column = "target_qualified" if row["kind"] == "CALLS" else "source_qualified"
        endpoint = row[column]
        extra = _loads(row["extra"])
        line = extra.get(STAMP_KEY)
        if not isinstance(line, int) or "ember_default_import" in extra:
            continue
        raw = extra.get(RAW_KEY)
        if not isinstance(raw, str):
            claimed = extra.get(CLAIMED_ENDPOINT_KEY)
            raw = claimed if isinstance(claimed, str) else endpoint
        modules = sorted(t for t in imports.get((row["file_path"], line), ()) if t in files)
        module: Optional[str] = modules[0] if len(modules) == 1 else None
        if module is None and not modules and "::" in raw:
            # No import edge names a file, but the parser did when it wrote the call.
            owner = raw.rpartition("::")[0]
            module = owner if owner in files else None
        target: Optional[str] = None
        default = defaults.get(module) if module else None
        if default and module != row["file_path"] and is_function(f"{module}::{default}"):
            target = f"{module}::{default}"
        if target is not None and target == raw:
            continue  # the local name is the exported one: the parser's edge is right
        if target is not None:
            desired = {
                key: value for key, value in extra.items()
                if key not in _AMBIGUITY_KEYS and key not in (
                    CLAIMED_ENDPOINT_KEY, "bare_call_target")
            }
            desired.update({RAW_KEY: raw, RESOLVED_KEY: True})
            if target != endpoint or desired != extra:
                updates.setdefault(column, []).append((target, json.dumps(desired), row["id"]))
            if row["kind"] == "CALLS":
                stats["default_import_calls_bound"] += 1
        elif RAW_KEY in extra:
            # The default export is gone or renamed away: back to a fresh parse.
            restored = {k: v for k, v in extra.items() if k not in (RAW_KEY, RESOLVED_KEY)}
            updates.setdefault(column, []).append((raw, json.dumps(restored), row["id"]))
            if row["kind"] == "CALLS":
                stats["default_import_calls_restored"] += 1
    for column, changes in updates.items():
        # Only a fixed column name reaches the SQL text.
        conn.executemany(
            f"UPDATE edges SET {column} = ?, extra = ? WHERE id = ?", changes)  # noqa: S608
    if updates:
        store.commit()
    logger.info("JS default imports: %s", stats)
    return stats
