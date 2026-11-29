"""A default import called under its own local name, outside Ember (round 17).

``import total from './format-total'; total()`` binds to whatever function
``format-total`` exports by default, and an anonymous ``export default function
() {}`` has a node named after its file for such a call to reach.
"""

import json
import sqlite3
import textwrap
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, get_db_path, incremental_update
from code_review_graph.js_default_imports import resolve_js_default_imports

FILES = {
    "lib/format-total.js": """
        function formatMoney(value) { return value; }
        export default formatMoney;
    """,
    "lib/escape-html.js": """
        import tidy from './tidy';
        export default function (text) { return tidy(text); }
    """,
    "lib/tidy.ts": """
        export default function tidyText(text: string): string { return text; }
    """,
    "lib/widgets/index.js": """
        export default (name) => { return name; };
    """,
    "lib/named.js": """
        export function real() { return 1; }
        export default function mainThing() { return 2; }
    """,
    "lib/klass.js": """
        export default class Shape { area() { return 1; } }
    """,
    "lib/same.js": """
        export default function same() { return 3; }
    """,
    "src/app.js": """
        import formatTotal from '../lib/format-total';
        import escapeHtml from '../lib/escape-html';
        import makeWidget from '../lib/widgets';
        import other, { real as aliased } from '../lib/named';
        import Thing from '../lib/klass';
        import same from '../lib/same';

        export function run() {
          formatTotal(1);
          escapeHtml('a');
          makeWidget('w');
          other();
          aliased();
          Thing();
          same();
        }
    """,
    "src/shadow.js": """
        import formatTotal from '../lib/format-total';

        export function withParam(formatTotal) { return formatTotal(2); }
        export function withLocal() {
          const helper = 1;
          return helper;
        }
    """,
    "src/app.test.js": """
        import formatTotal from '../lib/format-total';

        test('formats', () => {
          formatTotal(3);
        });
    """,
}


def _write(root: Path) -> None:
    for rel, body in FILES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body).lstrip("\n"), encoding="utf-8")


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    root = tmp_path_factory.mktemp("jsdefault") / "proj"
    _write(root)
    store = GraphStore(get_db_path(root))
    try:
        full_build(root, store)
    finally:
        store.close()
    conn = sqlite3.connect(get_db_path(root))
    conn.row_factory = sqlite3.Row
    return root.resolve(), conn


def _line(rel: str, needle: str) -> int:
    lines = textwrap.dedent(FILES[rel]).lstrip("\n").split("\n")
    return next(i + 1 for i, text in enumerate(lines) if needle in text)


def _call(repo, rel: str, needle: str) -> sqlite3.Row:
    root, conn = repo
    rows = conn.execute(
        "SELECT source_qualified, target_qualified, extra, confidence_tier FROM edges "
        "WHERE kind = 'CALLS' AND file_path = ? AND line = ?",
        (f"{root}/{rel}", _line(rel, needle))).fetchall()
    assert len(rows) == 1, [tuple(r) for r in rows]
    return rows[0]


def _target(repo, rel: str, needle: str) -> str:
    root, _conn = repo
    return _call(repo, rel, needle)["target_qualified"].replace(f"{root}/", "")


def _is_node(repo, target: str) -> bool:
    root, conn = repo
    return conn.execute(
        "SELECT 1 FROM nodes WHERE qualified_name = ?", (f"{root}/{target}",)
    ).fetchone() is not None


def test_default_import_binds_to_the_default_export_whatever_the_local_name(repo) -> None:
    assert _target(repo, "src/app.js", "formatTotal(1)") == "lib/format-total.js::formatMoney"
    assert _target(repo, "src/app.js", "other()") == "lib/named.js::mainThing"
    row = _call(repo, "src/app.js", "formatTotal(1)")
    assert row["confidence_tier"] == "INFERRED"
    assert json.loads(row["extra"])["js_default_raw"].endswith("lib/format-total.js::formatTotal")


def test_typescript_default_export_binds_from_javascript(repo) -> None:
    assert _target(repo, "lib/escape-html.js", "tidy(text)") == "lib/tidy.ts::tidyText"


def test_anonymous_default_export_has_a_node_named_after_its_file(repo) -> None:
    root, conn = repo
    rows = {
        r["qualified_name"].replace(f"{root}/", ""): r for r in conn.execute(
            "SELECT qualified_name, name, line_start, extra FROM nodes WHERE kind = 'Function'")
    }
    node = rows["lib/escape-html.js::escape-html"]
    assert node["line_start"] == 2
    assert json.loads(node["extra"])["js_anonymous_default"] is True
    # ``index.js`` takes the name of its directory.
    assert "lib/widgets/index.js::widgets" in rows
    assert _target(repo, "src/app.js", "escapeHtml('a')") == "lib/escape-html.js::escape-html"
    assert _target(repo, "src/app.js", "makeWidget('w')") == "lib/widgets/index.js::widgets"


def test_a_call_inside_the_anonymous_function_has_it_as_its_caller(repo) -> None:
    root, _conn = repo
    row = _call(repo, "lib/escape-html.js", "tidy(text)")
    assert row["source_qualified"].replace(f"{root}/", "") == "lib/escape-html.js::escape-html"


def test_named_import_class_default_and_same_name_are_left_as_the_parser_wrote_them(repo) -> None:
    assert _target(repo, "src/app.js", "aliased()") != "lib/named.js::mainThing"
    # A class is not called: the default export of ``klass`` is no function.
    assert not _is_node(repo, _target(repo, "src/app.js", "Thing()"))
    row = _call(repo, "src/app.js", "same()")
    assert row["target_qualified"].endswith("lib/same.js::same")
    assert "js_default_raw" not in json.loads(row["extra"] or "{}")


def test_a_parameter_of_the_same_name_shadows_the_import(repo) -> None:
    target = _target(repo, "src/shadow.js", "return formatTotal(2)")
    assert target != "lib/format-total.js::formatMoney"
    assert "js_default_import" not in json.loads(
        _call(repo, "src/shadow.js", "return formatTotal(2)")["extra"] or "{}")


def test_tested_by_follows_the_bound_call(repo) -> None:
    root, conn = repo
    sources = {
        r[0].replace(f"{root}/", "") for r in conn.execute(
            "SELECT source_qualified FROM edges WHERE kind = 'TESTED_BY' AND file_path = ?",
            (f"{root}/src/app.test.js",))
    }
    assert "lib/format-total.js::formatMoney" in sources


def test_rerun_changes_nothing_and_a_renamed_default_export_moves_the_call(
    tmp_path: Path,
) -> None:
    root = tmp_path / "proj"
    _write(root)
    store = GraphStore(get_db_path(root))
    query = "SELECT kind, source_qualified, target_qualified, extra FROM edges ORDER BY id"
    where = ("SELECT target_qualified, extra FROM edges WHERE kind = 'CALLS' "
             "AND file_path LIKE '%src/app.js' AND line = ?")
    line = _line("src/app.js", "formatTotal(1)")
    try:
        full_build(root, store)
        before = [tuple(r) for r in store._conn.execute(query)]
        resolve_js_default_imports(store)
        store.refresh_target_resolution()
        assert before == [tuple(r) for r in store._conn.execute(query)]

        lib = root / "lib" / "format-total.js"
        lib.write_text(lib.read_text().replace("formatMoney", "formatCash"))
        incremental_update(root, store, changed_files=["lib/format-total.js"])
        moved = store._conn.execute(where, (line,)).fetchone()
        assert moved["target_qualified"].endswith("lib/format-total.js::formatCash")

        lib.write_text("export const rate = 2;\n")
        incremental_update(root, store, changed_files=["lib/format-total.js"])
        gone = store._conn.execute(where, (line,)).fetchone()
    finally:
        store.close()
    extra = json.loads(gone["extra"])
    assert "js_default_raw" not in extra and "js_default_resolved" not in extra
    assert not gone["target_qualified"].endswith("::formatCash")
    assert extra.get("claimed_endpoint", gone["target_qualified"]).endswith(
        "lib/format-total.js::formatTotal")
