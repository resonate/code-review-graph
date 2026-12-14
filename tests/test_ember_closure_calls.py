"""``this.onSave()`` in a component: the closure a template passed (round 19).

A classic component often calls what it was given instead of sending it:
``this.onSave()`` / ``this.onSave?.()`` with ``onSave=(action "save")`` in the
invoking template. With no member ``onSave`` on the class chain the call is
bound to the one handler the templates pass, and only when what they pass can
be called: a closure action, a route action, or a property passed on that
leads to one of those or to a method. A quoted name and a class default name
are strings (``sendAction`` sends them; a call cannot run them) and bind
nothing.
"""

import json
import sqlite3
import textwrap
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, get_db_path, incremental_update

FILES = {
    "app/router.js": """
        import EmberRouter from '@ember/routing/router';
        const Router = EmberRouter.extend({});
        Router.map(function () {
          this.route('orders');
          this.route('reports');
        });
        export default Router;
    """,
    "app/routes/orders.js": """
        import Route from '@ember/routing/route';
        export default Route.extend({
          actions: {
            saveOrder: function () {},
            openDialog: function () {},
          },
        });
    """,
    "app/controllers/orders.js": """
        import Controller from '@ember/controller';
        export default Controller.extend({
          actions: {
            pick: function () {},
            other: function () {},
            openDialog: function () {},
          },
        });
    """,
    "app/controllers/reports.js": """
        import Controller from '@ember/controller';
        export default Controller.extend({
          actions: {
            choose: function () {},
          },
        });
    """,
    "app/mixins/loads-data.js": """
        import Mixin from '@ember/object/mixin';
        export default Mixin.create({
          actions: {
            finished: function () {
              this.finished?.();
            },
          },
        });
    """,
    "app/components/report-chart.js": """
        import Component from '@ember/component';
        import LoadsData from 'desk/mixins/loads-data';
        export default Component.extend(LoadsData, {});
    """,
    "app/components/base-row.js": """
        import Component from '@ember/component';
        export default Component.extend({
          inherited() {},
        });
    """,
    "app/components/order-row.js": """
        import BaseRow from 'desk/components/base-row';
        export default BaseRow.extend({
          save: 'saveOrder',
          own() {},
          click() {
            this.onPick(1);
            this.onDone?.();
            this.close();
            this.save();
            this.neverPassed();
            this.own();
            this.inherited();
            this.sendAction('onPick');
          },
        });
    """,
    "app/components/pick-button.js": """
        import Component from '@ember/component';
        export default Component.extend({
          click() {
            this.onPick();
            this.press();
            this.onTap?.();
          },
        });
    """,
    "app/components/shared-button.js": """
        import Component from '@ember/component';
        export default Component.extend({
          click() {
            this.go();
          },
        });
    """,
    "app/components/angle-button.js": """
        import Component from '@ember/component';
        export default Component.extend({
          click() {
            this.onChoose();
          },
        });
    """,
    "app/components/abstract-panel.js": """
        import Component from '@ember/component';
        export default Component.extend({
          click() {
            this.render2();
          },
        });
    """,
    "app/components/plain-panel.js": """
        import AbstractPanel from 'desk/components/abstract-panel';
        export default AbstractPanel.extend({});
    """,
    "app/components/custom-panel.js": """
        import AbstractPanel from 'desk/components/abstract-panel';
        export default AbstractPanel.extend({
          render2() {},
        });
    """,
    "app/components/order-list.js": """
        import Component from '@ember/component';
        export default Component.extend({
          handleTap() {},
          actions: {
            keep: function () {},
          },
        });
    """,
    "app/templates/components/order-list.hbs": """
        <ul>
          {{pick-button onPick=onPick press=press onTap=this.handleTap}}
        </ul>
    """,
    "app/templates/orders.hbs": """
        {{order-row
          onPick=(action "pick")
          close="openDialog"
          onDone=(route-action "saveOrder")}}
        {{shared-button go=(action "pick")}}
        {{shared-button go=(action "other")}}
        {{plain-panel render2=(action "pick")}}
        {{custom-panel}}
        {{report-chart finished=(route-action "saveOrder")}}
    """,
    "app/templates/reports.hbs": """
        {{order-list onPick=(action "choose") press="choose"}}
        <AngleButton @onChoose={{action "choose"}} />
    """,
}


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body).lstrip("\n"), encoding="utf-8")


def _open(root: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(get_db_path(root))
    conn.row_factory = sqlite3.Row
    return conn


def _build(root: Path) -> None:
    _write(root, FILES)
    store = GraphStore(get_db_path(root))
    try:
        full_build(root, store)
    finally:
        store.close()


@pytest.fixture(scope="module")
def desk(tmp_path_factory):
    root = tmp_path_factory.mktemp("desk") / "desk"
    _build(root)
    return root.resolve(), _open(root)


def _line(rel: str, needle: str) -> int:
    lines = textwrap.dedent(FILES[rel]).lstrip("\n").split("\n")
    return next(i + 1 for i, text in enumerate(lines) if needle in text)


def _call(desk, rel: str, needle: str) -> tuple[str, dict]:
    """(target, extra) of the one ``this.x()`` call on the line holding *needle*."""
    root, conn = desk
    rows = conn.execute(
        "SELECT target_qualified, extra FROM edges WHERE kind = 'CALLS' AND file_path = ? "
        "AND line = ?", (f"{root}/{rel}", _line(rel, needle))).fetchall()
    found = []
    for row in rows:
        extra = json.loads(row["extra"] or "{}")
        if str(extra.get("member_call", "")).startswith("this."):
            found.append((row["target_qualified"].replace(f"{root}/", ""), extra))
    assert len(found) == 1, (rel, needle, [tuple(r) for r in rows])
    return found[0]


ROW = "app/components/order-row.js"
PICK = "app/components/pick-button.js"


# -- accepted forms ---------------------------------------------------------
def test_call_of_a_closure_action_binds_to_the_controller_action(desk) -> None:
    target, extra = _call(desk, ROW, "this.onPick(1)")
    assert target == "app/controllers/orders.js::pick"
    assert extra["ember_bubbled"] == "closure_call"
    assert extra["ember_via"].endswith("app/templates/orders.hbs:1")
    assert extra["ember_raw"] == "onPick" and extra["ember_resolved"] is True


def test_closure_call_edge_is_inferred(desk) -> None:
    root, conn = desk
    row = conn.execute(
        "SELECT confidence_tier FROM edges WHERE kind = 'CALLS' AND file_path = ? AND line = ?",
        (f"{root}/{ROW}", _line(ROW, "this.onPick(1)"))).fetchone()
    assert row["confidence_tier"] == "INFERRED"


def test_optional_call_of_a_route_action_binds_to_the_route(desk) -> None:
    target, extra = _call(desk, ROW, "this.onDone?.()")
    assert target == "app/routes/orders.js::saveOrder"
    assert extra["ember_bubbled"] == "closure_call"


def test_call_in_an_action_of_a_mixin_follows_the_component_that_uses_it(desk) -> None:
    # ``actions: { finished() { this.finished?.(); } }``: the action is no
    # method, so ``this.finished`` is what the template passed.
    target, extra = _call(desk, "app/mixins/loads-data.js", "this.finished?.()")
    assert target == "app/routes/orders.js::saveOrder"
    assert extra["ember_bubbled"] == "closure_call"
    assert extra["ember_via"].endswith("app/templates/orders.hbs:9")


def test_argument_passed_on_is_followed_to_the_outer_closure(desk) -> None:
    target, extra = _call(desk, PICK, "this.onPick()")
    assert target == "app/controllers/reports.js::choose"
    assert extra["ember_bubbled"] == "closure_call"


def test_property_passed_on_that_is_a_method_binds_to_the_method(desk) -> None:
    target, extra = _call(desk, PICK, "this.onTap?.()")
    assert target == "app/components/order-list.js::handleTap"
    assert extra["ember_bubbled"] == "closure_call"


def test_angle_bracket_argument_binds(desk) -> None:
    target, extra = _call(desk, "app/components/angle-button.js", "this.onChoose()")
    assert target == "app/controllers/reports.js::choose"
    assert extra["ember_bubbled"] == "closure_call"


# -- forms that must stay unbound -------------------------------------------
def _unbound(desk, rel: str, needle: str, raw: str) -> None:
    target, extra = _call(desk, rel, needle)
    assert target == raw, (target, extra)
    assert "ember_bubbled" not in extra and "ember_via" not in extra


def test_quoted_name_is_a_string_and_is_not_called(desk) -> None:
    # ``close="openDialog"``: sendAction would send it; a call cannot run it,
    # though both the controller and the route have an ``openDialog``.
    _unbound(desk, ROW, "this.close()", "close")


def test_class_default_name_is_not_called(desk) -> None:
    # ``save: 'saveOrder'`` with nothing passed.
    _unbound(desk, ROW, "this.save()", "save")


def test_argument_nobody_passes_stays_unbound(desk) -> None:
    _unbound(desk, ROW, "this.neverPassed()", "neverPassed")


def test_name_reached_through_a_passed_on_argument_stays_unbound(desk) -> None:
    # order-list passes ``press`` on; reports.hbs gave it the NAME "choose".
    _unbound(desk, PICK, "this.press()", "press")


def test_two_handlers_bind_nothing(desk) -> None:
    _unbound(desk, "app/components/shared-button.js", "this.go()", "go")


def test_subclass_with_its_own_method_keeps_the_call_unbound(desk) -> None:
    # plain-panel is given a closure, custom-panel has a method ``render2``:
    # two things the one call site runs.
    _unbound(desk, "app/components/abstract-panel.js", "this.render2()", "render2")


def test_own_and_inherited_methods_still_win(desk) -> None:
    own, own_extra = _call(desk, ROW, "this.own()")
    assert own == "app/components/order-row.js::own" and "ember_bubbled" not in own_extra
    inherited, extra = _call(desk, ROW, "this.inherited()")
    assert inherited == "app/components/base-row.js::inherited"
    assert "ember_bubbled" not in extra


def test_send_action_keeps_its_own_label(desk) -> None:
    target, extra = _call(desk, ROW, "this.sendAction('onPick')")
    assert target == "app/controllers/orders.js::pick"
    assert extra["ember_bubbled"] == "send_action"


# -- lifecycle --------------------------------------------------------------
def test_removed_argument_unbinds_and_a_rerun_changes_nothing(tmp_path: Path) -> None:
    root = tmp_path / "desk"
    _build(root)

    def bubbled() -> dict[tuple[str, int], str]:
        conn = _open(root)
        try:
            return {
                (r["file_path"].replace(f"{root.resolve()}/", ""), r["line"]):
                    r["target_qualified"].replace(f"{root.resolve()}/", "")
                for r in conn.execute(
                    "SELECT file_path, line, target_qualified FROM edges WHERE kind = 'CALLS' "
                    "AND extra LIKE '%\"ember_bubbled\": \"closure_call\"%'")
            }
        finally:
            conn.close()

    before = bubbled()
    key = (ROW, _line(ROW, "this.onPick(1)"))
    assert before[key] == "app/controllers/orders.js::pick"
    assert len(before) == 6

    from code_review_graph.ember_resolver import resolve_ember
    store = GraphStore(get_db_path(root))
    try:
        resolve_ember(store)
    finally:
        store.close()
    assert bubbled() == before

    template = root / "app/templates/orders.hbs"
    template.write_text(
        template.read_text(encoding="utf-8").replace('onPick=(action "pick")', ""),
        encoding="utf-8")
    store = GraphStore(get_db_path(root))
    try:
        incremental_update(root, store, changed_files=["app/templates/orders.hbs"])
    finally:
        store.close()
    after = bubbled()
    assert key not in after
    assert {k: v for k, v in before.items() if k != key} == after
    conn = _open(root)
    try:
        row = conn.execute(
            "SELECT target_qualified, extra FROM edges WHERE kind = 'CALLS' AND file_path = ? "
            "AND line = ? AND extra LIKE '%this.onPick%'",
            (f"{root.resolve()}/{ROW}", key[1])).fetchone()
    finally:
        conn.close()
    assert row["target_qualified"] == "onPick"
    assert "ember_bubbled" not in row["extra"] and "ember_via" not in row["extra"]
