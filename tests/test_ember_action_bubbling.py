"""Ember actions that leave the class that sends them (round 17).

``this.sendAction('onX')`` follows what the invoking template passed (a name
sent to the template's owner, a closure action, a route action, an argument
passed on, the class default), and ``this.send('x')`` with no handler in the
class goes to the routes. Each is bound only to one provable handler.
"""

import json
import sqlite3
import textwrap
from pathlib import Path

import pytest

from code_review_graph import ember_template
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, get_db_path, incremental_update

FILES = {
    "app/router.js": """
        import EmberRouter from '@ember/routing/router';
        const Router = EmberRouter.extend({});
        Router.map(function () {
          this.route('shell', { path: '' }, function () {
            this.route('orders', { resetNamespace: true }, function () {
              this.route('edit', { path: '/:id' });
            });
            this.route('reports', { resetNamespace: true });
          });
          this.route('print', function () {
            this.route('summary');
          });
        });
        export default Router;
    """,
    "app/routes/application.js": """
        import Route from '@ember/routing/route';
        export default Route.extend({
          actions: {
            startLoading: function () {},
          },
        });
    """,
    "app/routes/shell.js": """
        import Route from '@ember/routing/route';
        export default Route.extend({
          afterModel() {
            this.send('closePanel');
          },
          actions: {
            openDialog: function () {},
            startLoading: function () {},
          },
        });
    """,
    "app/routes/orders.js": """
        import Route from '@ember/routing/route';
        export default Route.extend({
          afterModel() {
            this.send('openDialog');
            this.send('startLoading');
            this.send('nobodyHandlesThis');
          },
          actions: {
            saveOrder: function () {},
          },
        });
    """,
    "app/routes/orders/edit.js": """
        import Route from '@ember/routing/route';
        export default Route.extend({
          actions: {
            closePanel: function () {},
          },
        });
    """,
    "app/routes/print/base.js": """
        import Route from '@ember/routing/route';
        export default Route.extend({
          actions: {
            finished() {},
          },
        });
    """,
    "app/routes/print/summary.js": """
        import PrintBase from 'desk/routes/print/base';
        export default PrintBase.extend();
    """,
    "app/controllers/orders.js": """
        import Controller from '@ember/controller';
        export default Controller.extend({
          refresh() {
            this.send('saveOrder');
            this.send('willTransition');
          },
          actions: {
            pick: function () {},
          },
        });
    """,
    "app/controllers/reports.js": """
        import Controller from '@ember/controller';
        import { action } from '@ember/object';
        export default class ReportsController extends Controller {
          @action
          choose() {}

          notAnAction() {}
        }
    """,
    "app/mixins/loads-data.js": """
        import Mixin from '@ember/object/mixin';
        export default Mixin.create({
          load() {
            this.send('finished');
          },
          actions: {
            finished: function () {
              this.sendAction('finished');
            },
          },
        });
    """,
    "app/components/report-chart.js": """
        import Component from '@ember/component';
        import LoadsData from 'desk/mixins/loads-data';
        export default Component.extend(LoadsData, {
          finished: 'finished',
        });
    """,
    "app/components/order-row.js": """
        import Component from '@ember/component';
        export default Component.extend({
          save: 'saveOrder',
          click() {
            this.sendAction('onPick');
            this.sendAction('save');
            this.sendAction('close');
            this.sendAction('done');
            this.sendAction('neverPassed');
            this.sendAction(this.get('dynamicName'));
          },
        });
    """,
    "app/components/pick-button.js": """
        import Component from '@ember/component';
        export default Component.extend({
          click() {
            this.sendAction('onPick');
            this.sendAction('press');
          },
        });
    """,
    "app/components/shared-button.js": """
        import Component from '@ember/component';
        export default Component.extend({
          click() {
            this.sendAction('go');
          },
        });
    """,
    "app/components/far-button.js": """
        import Component from '@ember/component';
        export default Component.extend({
          click() {
            this.sendAction('press');
          },
        });
    """,
    "app/components/lost-button.js": """
        import Component from '@ember/component';
        export default Component.extend({
          click() {
            this.sendAction('tap');
          },
        });
    """,
    "app/components/quiet-button.js": """
        import Component from '@ember/component';
        export default Component.extend({
          click() {
            this.sendAction('tap');
          },
        });
    """,
    "app/components/order-list.js": """
        import Component from '@ember/component';
        export default Component.extend({
          actions: {
            hide: function () {},
            keep: function () {},
          },
        });
    """,
    "app/templates/components/order-list.hbs": """
        <ul>
          {{pick-button onPick=onPick press="keep"}}
          {{far-button press="keep" target=model}}
        </ul>
    """,
    "app/templates/orders.hbs": """
        {{order-row
          onPick=(action "pick")
          close="openDialog"
          done=(route-action "saveOrder")
          label="plain-secret-label"}}
        {{shared-button go=(action "pick")}}
        {{quiet-button tap=(action "saveOrder")}}
    """,
    "app/templates/reports.hbs": """
        {{order-list onPick=(action "choose")}}
        <SharedButton @go={{action "choose"}} />
    """,
    "app/templates/print/summary.hbs": """
        {{report-chart}}
    """,
    "app/templates/-toolbar.hbs": """
        {{lost-button tap="openDialog"}}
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


@pytest.fixture(scope="module")
def desk(tmp_path_factory):
    root = tmp_path_factory.mktemp("desk") / "desk"
    _write(root, FILES)
    store = GraphStore(get_db_path(root))
    try:
        full_build(root, store)
    finally:
        store.close()
    return root.resolve(), _open(root)


def _line(rel: str, needle: str) -> int:
    lines = textwrap.dedent(FILES[rel]).lstrip("\n").split("\n")
    return next(i + 1 for i, text in enumerate(lines) if needle in text)


def _call(desk, rel: str, needle: str) -> tuple[str, dict]:
    """(target, extra) of the ``send`` / ``sendAction`` call on the line holding *needle*."""
    root, conn = desk
    rows = conn.execute(
        "SELECT target_qualified, extra FROM edges WHERE kind = 'CALLS' AND file_path = ? "
        "AND line = ?", (f"{root}/{rel}", _line(rel, needle))).fetchall()
    found = []
    for row in rows:
        extra = json.loads(row["extra"] or "{}")
        if str(extra.get("member_call", "")) in ("this.send", "this.sendAction"):
            found.append((row["target_qualified"].replace(f"{root}/", ""), extra))
    assert len(found) == 1, (rel, needle, [tuple(r) for r in rows])
    return found[0]


def _is_node(desk, target: str) -> bool:
    root, conn = desk
    row = conn.execute(
        "SELECT 1 FROM nodes WHERE qualified_name = ?", (f"{root}/{target}",)).fetchone()
    return row is not None


ROW = "app/components/order-row.js"


def test_closure_action_binds_to_the_controller_of_the_route_template(desk) -> None:
    target, extra = _call(desk, ROW, "sendAction('onPick')")
    assert target == "app/controllers/orders.js::pick"
    assert extra["ember_bubbled"] == "send_action"
    assert extra["ember_via"].endswith("app/templates/orders.hbs:1")
    assert extra["ember_raw"] == "sendAction" and extra["ember_resolved"] is True


def test_bubbled_edge_is_inferred_like_other_ember_edges(desk) -> None:
    root, conn = desk
    row = conn.execute(
        "SELECT confidence_tier FROM edges WHERE kind = 'CALLS' AND file_path = ? AND line = ?",
        (f"{root}/{ROW}", _line(ROW, "sendAction('onPick')"))).fetchone()
    assert row["confidence_tier"] == "INFERRED"


def test_name_goes_to_the_controller_then_up_the_routes(desk) -> None:
    # The controller has no ``openDialog``, the ``orders`` route has none, its
    # parent in router.js (``shell``, lost from the name by resetNamespace) has.
    assert _call(desk, ROW, "sendAction('close')")[0] == "app/routes/shell.js::openDialog"


def test_class_default_name_is_sent_when_the_template_passes_nothing(desk) -> None:
    assert _call(desk, ROW, "sendAction('save')")[0] == "app/routes/orders.js::saveOrder"


def test_route_action_binds_to_the_route(desk) -> None:
    assert _call(desk, ROW, "sendAction('done')")[0] == "app/routes/orders.js::saveOrder"


def test_argument_nobody_passes_and_dynamic_name_stay_unbound(desk) -> None:
    for needle in ("sendAction('neverPassed')", "sendAction(this.get('dynamicName'))"):
        target, extra = _call(desk, ROW, needle)
        assert target == "sendAction" and "ember_bubbled" not in extra


def test_default_in_a_mixin_user_reaches_an_inherited_route_action(desk) -> None:
    # report-chart (default ``finished: 'finished'``) is invoked by the template of
    # route print.summary, whose module extends print/base without any literal.
    target, extra = _call(desk, "app/mixins/loads-data.js", "sendAction('finished')")
    assert target == "app/routes/print/base.js::finished"
    assert extra["ember_via"].endswith("app/templates/print/summary.hbs:1")
    # The component's own ``send`` still stops at the mixin's action.
    own, own_extra = _call(desk, "app/mixins/loads-data.js", "this.send('finished')")
    assert own == "app/mixins/loads-data.js::finished" and "ember_bubbled" not in own_extra


def test_argument_passed_on_is_followed_to_the_outer_template(desk) -> None:
    # order-list passes its own ``onPick`` on; reports.hbs gave it (action "choose"),
    # an ``@action`` method of a native controller class.
    target, _ = _call(desk, "app/components/pick-button.js", "sendAction('onPick')")
    assert target == "app/controllers/reports.js::ReportsController.choose"
    assert _is_node(desk, target)


def test_name_in_a_component_template_is_sent_to_that_component(desk) -> None:
    target, _ = _call(desk, "app/components/pick-button.js", "sendAction('press')")
    assert target == "app/components/order-list.js::keep"


def test_two_handlers_bind_nothing(desk) -> None:
    target, extra = _call(desk, "app/components/shared-button.js", "sendAction('go')")
    assert target == "sendAction" and "ember_bubbled" not in extra


def test_another_target_a_partial_and_a_missing_closure_bind_nothing(desk) -> None:
    for rel in ("app/components/far-button.js", "app/components/lost-button.js",
                "app/components/quiet-button.js"):
        needle = "sendAction('press')" if "far" in rel else "sendAction('tap')"
        target, extra = _call(desk, rel, needle)
        # far-button: ``target=model``. lost-button: only a partial invokes it.
        # quiet-button: (action "saveOrder") is the controller's alone, which has none.
        assert target == "sendAction" and "ember_bubbled" not in extra, rel


def test_send_in_a_route_goes_to_the_nearest_parent_route(desk) -> None:
    target, extra = _call(desk, "app/routes/orders.js", "this.send('openDialog')")
    assert target == "app/routes/shell.js::openDialog" and extra["ember_bubbled"] == "send"
    # ``shell`` is nearer than ``application``.
    assert _call(desk, "app/routes/orders.js", "this.send('startLoading')")[0] == (
        "app/routes/shell.js::startLoading")


def test_send_in_a_controller_goes_to_its_route(desk) -> None:
    target, extra = _call(desk, "app/controllers/orders.js", "this.send('saveOrder')")
    assert target == "app/routes/orders.js::saveOrder" and extra["ember_bubbled"] == "send"


def test_send_stays_unbound_when_no_single_route_answers(desk) -> None:
    # A deeper route (orders/edit) also defines closePanel: the URL decides.
    assert _call(desk, "app/routes/shell.js", "this.send('closePanel')")[0] == "send"
    assert _call(desk, "app/routes/orders.js", "this.send('nobodyHandlesThis')")[0] == "send"
    # A name the router itself sends.
    assert _call(desk, "app/controllers/orders.js", "this.send('willTransition')")[0] == "send"


def test_template_argument_values_other_than_names_are_not_stored(desk) -> None:
    root, conn = desk
    dump = json.dumps([tuple(r) for r in conn.execute("SELECT * FROM nodes").fetchall()]
                      + [tuple(r) for r in conn.execute("SELECT * FROM edges").fetchall()])
    assert "plain-secret-label" not in dump


def test_route_parent_survives_reset_namespace(desk) -> None:
    root, conn = desk
    parents = {}
    for row in conn.execute("SELECT extra FROM nodes WHERE kind = 'Endpoint'"):
        extra = json.loads(row["extra"] or "{}")
        if extra.get("ember_kind") == "route":
            parents[extra["route_name"]] = extra.get("route_parent")
    assert parents == {
        "shell": None, "orders": "shell", "orders.edit": "orders", "reports": "shell",
        "print": None, "print.summary": "print",
    }


def test_scan_calls_reads_what_each_argument_hands_over() -> None:
    text = textwrap.dedent("""
        {{foo-bar onSave=(action "save" 1) save="doSave" x=y.z title="Hello World"
          go=(route-action "leave") pass=onPass given=(action attrs.onX) mine=this.handle
          far=(action "x" target=other) n=1 flag=true target=this}}
        {{#my-block close='closeIt'}}text{{/my-block}}
        <FooBar @onSave={{action "save"}} @name="strName" @p={{this.handle}}
          @r={{route-action "go" 1}} class="x" onclick={{action "nope"}} />
        {{component "dyn-comp" done="finished"}}
        {{run-report}}
        <button {{action "click"}}>x</button>
    """)
    calls = {(c.name, c.line): c for c in ember_template.scan_calls(text)[1]}
    assert calls[("foo-bar", 2)].args == {
        "onSave": "a:save", "save": "s:doSave", "x": "", "title": "", "go": "r:leave",
        "pass": "p:onPass", "given": "g:onX", "mine": "p:handle", "far": "", "n": "",
        "flag": "", "target": "this",
    }
    assert calls[("my-block", 5)].args == {"close": "s:closeIt"}
    assert calls[("foo-bar", 6)].args == {
        "onSave": "a:save", "name": "s:strName", "p": "p:handle", "r": "r:go"}
    assert calls[("dyn-comp", 8)].args == {"done": "s:finished"}
    assert calls[("run-report", 9)].args == {}
    # ``scan`` still answers what it did.
    assert {i.name for i in ember_template.scan(text)} >= {"foo-bar", "my-block", "run-report"}


def test_scan_calls_marks_an_argument_list_it_cut_short() -> None:
    pairs = " ".join(f"a{i}=1" for i in range(ember_template.MAX_CALL_ARGS + 5))
    call = ember_template.scan_calls("{{wide-thing " + pairs + "}}")[1][0]
    assert ember_template.ARGS_TRUNCATED in call.args
    assert len(call.args) == ember_template.MAX_CALL_ARGS + 1


def test_removed_argument_unbinds_and_a_rerun_changes_nothing(tmp_path: Path) -> None:
    root = tmp_path / "desk"
    _write(root, FILES)
    store = GraphStore(get_db_path(root))
    try:
        full_build(root, store)
    finally:
        store.close()

    def bubbled() -> dict[tuple[str, int], str]:
        conn = _open(root)
        try:
            return {
                (r["file_path"].replace(f"{root.resolve()}/", ""), r["line"]):
                    r["target_qualified"].replace(f"{root.resolve()}/", "")
                for r in conn.execute(
                    "SELECT file_path, line, target_qualified FROM edges WHERE kind = 'CALLS' "
                    "AND extra LIKE '%ember_bubbled%'")
            }
        finally:
            conn.close()

    before = bubbled()
    assert before[(ROW, _line(ROW, "sendAction('onPick')"))] == "app/controllers/orders.js::pick"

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
    key = (ROW, _line(ROW, "sendAction('onPick')"))
    assert key not in after
    assert {k: v for k, v in before.items() if k != key} == after
    conn = _open(root)
    try:
        row = conn.execute(
            "SELECT target_qualified, extra FROM edges WHERE kind = 'CALLS' AND file_path = ? "
            "AND line = ?", (f"{root.resolve()}/{ROW}", key[1])).fetchone()
    finally:
        conn.close()
    assert row["target_qualified"] == "sendAction"
    assert "ember_bubbled" not in row["extra"] and "ember_via" not in row["extra"]
