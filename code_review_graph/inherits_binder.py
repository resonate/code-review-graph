"""Bind the supertype an ``INHERITS`` edge names to the class node it means.

The parser reads one file, so ``class Leaf extends Base`` is written as an
edge to the bare name ``Base``. ``inheritors_of``, impact analysis and the
dead-code reasons follow edges by qualified name and so found no subtype of
``<file>::Base``. This pass rewrites the target to that node when the file
says which class is meant:

* Java: the package-qualified ``java_type`` the parser recorded, or a class of
  the same file, an imported file or the same package (``InheritanceIndex``).
* Scala: an enclosing type's member, the same file, an import, or the package
  (the Scala resolver's own name lookup). A companion ``object`` is never a
  supertype.

A name that fits no class, or more than one, stays bare: it comes from outside
the graph (``Serializable``) or nothing says which one is meant. A short name
alone is never evidence.

The spelling is kept in ``extra.inherits_name`` so that readers keyed by the
written name still find it, and so that the pass can decide every edge again
on each run: an update gives the same targets as a full build, and a class that
was removed or gained a namesake unbinds its edges.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Callable, Optional

from .inheritance import InheritanceIndex

if TYPE_CHECKING:
    from .graph import GraphStore

logger = logging.getLogger(__name__)

#: ``extra`` key holding the supertype as the source spelled it.
SPELLED_KEY = "inherits_name"

_Resolver = Callable[[str, str, dict], Optional[str]]


def spelled_name(target: str, extra: object) -> str:
    """The supertype of an INHERITS edge as written in the source."""
    spelled = extra.get(SPELLED_KEY) if isinstance(extra, dict) else None
    return spelled if isinstance(spelled, str) and spelled else target


def _load(raw: object) -> dict:
    try:
        value = json.loads(raw) if isinstance(raw, str) and raw else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _java_resolver(store: GraphStore) -> _Resolver:
    import_targets, _, raw_imports = store._import_evidence()
    index = InheritanceIndex(store._conn, import_targets, raw_imports)
    return index.parent_class


def _scala_resolver(store: GraphStore) -> _Resolver:
    from .scala_resolver import _MAX_CHAIN_DEPTH, _Context, _Index

    files = {
        row[0] for row in store._conn.execute(
            "SELECT file_path FROM nodes WHERE kind = 'File' AND language = 'scala'",
        )
    }
    index = _Index(store, files)

    def resolve(child: str, raw: str, extra: dict) -> Optional[str]:
        node = index.types.get(child)
        if node is None or "." in raw:
            return None
        chain = []
        current = node.owner
        for _ in range(_MAX_CHAIN_DEPTH):
            if current is None or current not in index.types:
                break
            chain.append(index.types[current])
            current = index.types[current].owner
        status, hits = index.lookup(raw, _Context(node.file, chain, node.scopes))
        kinds = [hit for hit in hits if not hit.is_object and hit.qn != node.qn]
        return kinds[0].qn if status == "found" and len(kinds) == 1 else None

    return resolve


_RESOLVERS: dict[str, Callable[["GraphStore"], _Resolver]] = {
    "java": _java_resolver,
    "scala": _scala_resolver,
}


def bind_inherits_targets(store: GraphStore) -> dict[str, int]:
    """Point Java and Scala INHERITS edges at the class node they name.

    Every edge is decided again from its spelling, so the result does not
    depend on what an earlier run wrote. Safe to run repeatedly.
    """
    conn = store._conn
    rows = conn.execute(
        "SELECT e.id, e.source_qualified, e.target_qualified, e.extra, n.language "
        "FROM edges e JOIN nodes n ON n.qualified_name = e.source_qualified "
        "WHERE e.kind = 'INHERITS' AND n.kind = 'Class' "
        "AND n.language IN ('java', 'scala') ORDER BY e.id"
    ).fetchall()
    stats = {"edges": len(rows), "bound": 0, "changed": 0}
    if not rows:
        return stats

    resolvers: dict[str, _Resolver] = {}
    updates: list[tuple[str, str, int]] = []
    for edge_id, source, target, raw_extra, language in rows:
        extra = _load(raw_extra)
        if SPELLED_KEY not in extra and "::" in target:
            # Qualified by another writer: not this pass's edge.
            continue
        spelled = spelled_name(target, extra)
        if language not in resolvers:
            resolvers[language] = _RESOLVERS[language](store)
        found = resolvers[language](source, spelled, extra)
        if found == source:
            found = None
        new_extra = {key: value for key, value in extra.items() if key != SPELLED_KEY}
        if found is not None:
            new_extra[SPELLED_KEY] = spelled
            stats["bound"] += 1
        new_target = found or spelled
        if new_target != target or new_extra != extra:
            updates.append((new_target, json.dumps(new_extra), edge_id))

    if updates:
        conn.executemany(
            "UPDATE edges SET target_qualified = ?, extra = ? WHERE id = ?", updates,
        )
        store.commit()
    stats["changed"] = len(updates)
    logger.log(
        logging.INFO if updates else logging.DEBUG,
        "Inheritance binder: %d of %d Java/Scala INHERITS edges name a class node "
        "(%d rewritten)", stats["bound"], stats["edges"], stats["changed"],
    )
    return stats
