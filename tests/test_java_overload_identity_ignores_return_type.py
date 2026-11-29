"""An overloaded Java method's ``:S`` identity does not depend on its return type.

Round 17 (package R3). Round 16 began storing ``nodes.return_type`` for Java
methods, which fed the identity hash and so renamed every overloaded Java
method that returns a value (232 of 547 in one repository). Java overloads
never differ by return type alone, so the type is left out of the hash: the
identity is what it was before the type was stored, and the type is still
stored for the call-chain resolver.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.parser import NodeInfo
from code_review_graph.tools.build import build_or_update_graph

SHOP = """\
package p;

public class Shop {
    public Cart open(int id) { return null; }
    public Cart open(String name) { return null; }
    public void close(int id) { }
    public void close(String name) { }
    int total() { return open(1).total(); }
}
"""

CART = """\
package p;

public class Cart {
    public int total() { return 0; }
}
"""


def _build(root: Path, files: dict[str, str]) -> GraphStore:
    root = root.resolve()
    (root / ".code-review-graph").mkdir(parents=True, exist_ok=True)
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    result = build_or_update_graph(full_rebuild=True, repo_root=str(root))
    assert result["status"] == "ok", result
    return GraphStore(get_db_path(root))


def _hash_without_return_type(row) -> str:
    payload = json.dumps(
        (
            row["kind"], row["name"], row["parent_name"], row["language"], row["params"],
            None, row["modifiers"], bool(row["is_test"]),
        ),
        separators=(",", ":"), ensure_ascii=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def test_the_identity_of_a_java_overload_leaves_the_return_type_out(tmp_path):
    store = _build(tmp_path, {"src/p/Shop.java": SHOP, "src/p/Cart.java": CART})
    try:
        rows = store._conn.execute(
            "SELECT qualified_name, kind, name, parent_name, language, params, "
            "return_type, modifiers, is_test FROM nodes "
            "WHERE name IN ('open', 'close') ORDER BY line_start",
        ).fetchall()
        bound = store._conn.execute(
            "SELECT COUNT(*) FROM edges e JOIN nodes n ON n.qualified_name = "
            "e.target_qualified WHERE e.kind = 'CALLS' AND n.name = 'total' "
            "AND n.parent_name = 'Cart'",
        ).fetchone()[0]
    finally:
        store.close()

    assert [row["return_type"] for row in rows] == ["Cart", "Cart", None, None]
    suffixed = [row for row in rows if re.search(r":S[0-9a-f]{12}$", row["qualified_name"])]
    assert {row["name"] for row in suffixed} == {"open", "close"}
    for row in suffixed:
        assert row["qualified_name"].endswith(f":S{_hash_without_return_type(row)}")
    # The stored type still carries a call chain to the returned class.
    assert bound == 1


def test_other_languages_keep_the_return_type_in_the_identity():
    def node(language: str) -> NodeInfo:
        return NodeInfo(
            kind="Function", name="open", file_path="/r/a", line_start=1, line_end=2,
            language=language, parent_name="Shop", params="(int id)", return_type="Cart",
        )

    def without(language: str) -> NodeInfo:
        plain = node(language)
        plain.return_type = None
        return plain

    assert GraphStore._semantic_disambiguator(node("java")) == (
        GraphStore._semantic_disambiguator(without("java"))
    )
    assert GraphStore._semantic_disambiguator(node("kotlin")) != (
        GraphStore._semantic_disambiguator(without("kotlin"))
    )
