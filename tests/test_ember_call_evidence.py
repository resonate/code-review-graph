"""Ember calls bound from what the calling file itself says (round 16).

``this.send('x')``, ``this._super()``, ``this.x()`` through the ``extend`` chain,
calls on a looked-up module in tests, a local alias of an injected service, a
default import called under another name, and the calls that must stay unbound.
"""

import json
import sqlite3
import textwrap
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, get_db_path, incremental_update

FILES = {
    "app/services/cart.js": """
        import Service from '@ember/service';
        export default Service.extend({
          total() { return 1; },
          add(item) { return this.total(); },
        });
    """,
    "app/mixins/paged.js": """
        import Mixin from '@ember/object/mixin';
        export default Mixin.create({
          resetPagination: function () {},
          fetchList: function () { return []; },
          actions: {
            nextPage: function () { this.resetPagination(); },
            leave: function () {},
          },
        });
    """,
    "app/components/base-panel.js": """
        import Component from '@ember/component';
        export default Component.extend({
          sendAction: function (name) {},
          refresh() {},
          fetchList: function () { return [1]; },
          actions: {
            closeDialog: function () {},
            leave() {},
          },
        });
    """,
    "app/components/child-row.js": """
        import Component from '@ember/component';
        export default Component.extend({
          actions: { pickRow: function () {} },
        });
    """,
    "app/utils/format-total.js": """
        function formatMoney(value) { return value; }
        export default formatMoney;
    """,
    "app/components/cart-panel.js": """
        import { inject as service } from '@ember/service';
        import { computed } from '@ember/object';
        import BasePanel from 'shop/components/base-panel';
        import Paged from 'shop/mixins/paged';
        import ChildRow from 'shop/components/child-row';
        import formatTotal from 'shop/utils/format-total';

        export default BasePanel.extend(Paged, {
          cart: service(),
          rows: computed(function () { return [ChildRow]; }),
          fetchList: function () {
            let promise = this._super(...arguments);
            this.resetPagination();
            this.refresh();
            this.sendAction('done');
            return promise;
          },
          load: function () {
            const cart = this.get('cart');
            cart.add(1);
            const model = this.get('model');
            model.save();
            this.get('model').save();
            this.get('items').sort();
            return formatTotal(this.fetchList());
          },
          actions: {
            save: function () {
              this.send('nextPage');
              this.send('closeDialog');
              this.send('sort');
              this.send('pickRow');
              this.pickRow();
              this.fetchList();
            },
            sort() {},
            leave() { this._super(...arguments); },
          },
        });
    """,
    "app/components/toggle-box.js": """
        import Component from '@ember/component';
        export default Component.extend({
          toggle: function () {},
          actions: {
            toggle: function (value) { this.toggle(); },
            flip: function () { this.send('toggle'); },
          },
        });
    """,
    "app/components/glimmer-card.js": """
        import Component from '@glimmer/component';
        export default class GlimmerCard extends Component {
          onSave() { this.args.onSave(); }
        }
    """,
    "mirage/scenarios/default-tags.js": """
        export default function defaultTagFixtures(server) { return server; }
    """,
    "mirage/scenarios/users.js": """
        export default function createUsers(server) { return server; }
    """,
    "tests/unit/components/cart-panel-test.js": """
        import { describe, it, beforeEach } from 'mocha';
        import { setupTest } from 'ember-mocha';
        import createDefaultTags from 'shop/mirage/scenarios/default-tags';
        import createUsers from 'shop/mirage/scenarios/users';

        describe('cart-panel', function () {
          setupTest();
          let service;
          beforeEach(function () {
            service = this.owner.lookup('service:cart');
            createDefaultTags(this.server);
            createUsers(this.server);
          });
          it('loads', function () {
            let component = this.owner.factoryFor('component:cart-panel').create({});
            component.load();
            component.send('save');
            component.resetPagination();
            service.add(2);
          });
          it('shadows', function () {
            let service = { add() {} };
            service.add(3);
            let other = this.owner.lookup('service:cart');
            other = makeFake();
            other.add(4);
          });
        });
    """,
}


def _write(root: Path) -> None:
    for rel, body in FILES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body).lstrip("\n"), encoding="utf-8")


@pytest.fixture(scope="module")
def shop(tmp_path_factory):
    root = tmp_path_factory.mktemp("shop") / "shop"
    _write(root)
    store = GraphStore(get_db_path(root))
    try:
        full_build(root, store)
    finally:
        store.close()
    conn = sqlite3.connect(get_db_path(root))
    conn.row_factory = sqlite3.Row
    return root.resolve(), conn


def _line(rel: str, needle: str, nth: int = 1) -> int:
    lines = textwrap.dedent(FILES[rel]).lstrip("\n").split("\n")
    hits = [i + 1 for i, text in enumerate(lines) if needle in text]
    return hits[nth - 1]


def _target(shop, rel: str, needle: str, name: str, nth: int = 1) -> str:
    """Target of the call to *name* on the line of *rel* that holds *needle*."""
    root, conn = shop
    rows = conn.execute(
        "SELECT target_qualified, extra FROM edges WHERE kind = 'CALLS' AND file_path = ? "
        "AND line = ?", (f"{root}/{rel}", _line(rel, needle, nth))).fetchall()
    found = []
    for row in rows:
        extra = json.loads(row["extra"] or "{}")
        raw = extra.get("ember_raw") or extra.get("bare_call_target") or row["target_qualified"]
        raw = raw.rsplit("::", 1)[-1]
        if raw == name or row["target_qualified"].rsplit("::", 1)[-1] == name:
            found.append(row["target_qualified"].replace(f"{root}/", ""))
    assert len(found) == 1, (rel, needle, name, [tuple(r) for r in rows])
    return found[0]


def _is_node(shop, target: str) -> bool:
    root, conn = shop
    row = conn.execute(
        "SELECT 1 FROM nodes WHERE qualified_name = ?", (f"{root}/{target}",)).fetchone()
    return row is not None


PANEL = "app/components/cart-panel.js"
TEST = "tests/unit/components/cart-panel-test.js"


def test_actions_written_as_key_function_are_nodes_marked_as_actions(shop) -> None:
    root, conn = shop
    rows = {
        r["qualified_name"].replace(f"{root}/", ""): json.loads(r["extra"] or "{}")
        for r in conn.execute("SELECT qualified_name, extra FROM nodes WHERE kind = 'Function'")
    }
    assert rows[f"{PANEL}::save"]["ember_member"] == "action"
    assert rows[f"{PANEL}::sort"]["ember_member"] == "action"
    assert rows[f"{PANEL}::load"]["ember_member"] == "method"
    assert rows["app/mixins/paged.js::nextPage"]["ember_member"] == "action"


def test_send_binds_to_the_own_parent_and_mixin_action(shop) -> None:
    assert _target(shop, PANEL, "this.send('sort')", "send") == f"{PANEL}::sort"
    assert _target(shop, PANEL, "this.send('nextPage')", "send") == "app/mixins/paged.js::nextPage"
    assert _target(shop, PANEL, "this.send('closeDialog')", "send") == (
        "app/components/base-panel.js::closeDialog")


def test_send_never_reaches_an_imported_child_components_action(shop) -> None:
    # ``child-row`` is imported, not extended: its ``pickRow`` action is not ours.
    assert _target(shop, PANEL, "this.send('pickRow')", "send") == "send"
    assert _target(shop, PANEL, "this.pickRow()", "pickRow") == "pickRow"


def test_super_reaches_the_nearest_member_of_the_extend_chain(shop) -> None:
    # The mixin is applied after the parent, so its member is the nearest one.
    assert _target(shop, PANEL, "let promise = this._super", "_super") == (
        "app/mixins/paged.js::fetchList")
    assert _target(shop, PANEL, "leave() { this._super", "_super") == "app/mixins/paged.js::leave"


def test_this_call_prefers_the_same_file_member_then_the_chain(shop) -> None:
    # ``fetchList`` is also in the mixin and the parent: the file's own one wins.
    assert _target(shop, PANEL, "this.fetchList();", "fetchList") == f"{PANEL}::fetchList"
    assert _target(shop, PANEL, "this.resetPagination();", "resetPagination") == (
        "app/mixins/paged.js::resetPagination")
    assert _target(shop, PANEL, "this.refresh();", "refresh") == (
        "app/components/base-panel.js::refresh")
    assert _target(shop, PANEL, "this.sendAction('done')", "sendAction") == (
        "app/components/base-panel.js::sendAction")
    assert _target(shop, "app/mixins/paged.js", "nextPage: function", "resetPagination") == (
        "app/mixins/paged.js::resetPagination")


def test_alias_of_an_injected_service_reaches_the_service_method(shop) -> None:
    assert _target(shop, PANEL, "cart.add(1)", "add") == "app/services/cart.js::add"


def test_calls_on_other_objects_are_not_bound_to_actions_of_the_same_name(shop) -> None:
    for needle, name in (
        ("model.save();", "save"),
        ("this.get('model').save()", "save"),
        ("this.get('items').sort()", "sort"),
    ):
        assert not _is_node(shop, _target(shop, PANEL, needle, name)), needle


def test_this_args_call_is_not_a_self_call(shop) -> None:
    target = _target(shop, "app/components/glimmer-card.js", "this.args.onSave()", "onSave")
    assert target == "onSave"


def _member_kind(shop, target: str) -> str:
    root, conn = shop
    row = conn.execute(
        "SELECT extra FROM nodes WHERE qualified_name = ?", (f"{root}/{target}",)).fetchone()
    assert row is not None, target
    return json.loads(row["extra"] or "{}").get("ember_member")


def test_method_and_action_sharing_a_name_bind_by_how_they_are_called(shop) -> None:
    # Round 17: ``this.toggle()`` is a method call and runs the method;
    # ``this.send('toggle')`` runs the action. Two nodes share the name.
    box = "app/components/toggle-box.js"
    called = _target(shop, box, "this.toggle();", "toggle")
    sent = _target(shop, box, "this.send('toggle')", "send")
    assert _member_kind(shop, called) == "method"
    assert _member_kind(shop, sent) == "action"
    assert called != sent
    root, conn = shop
    line = _line(box, "this.toggle();")
    source = conn.execute(
        "SELECT source_qualified FROM edges WHERE kind = 'CALLS' AND file_path = ? AND line = ? "
        "AND target_qualified = ?", (f"{root}/{box}", line, f"{root}/{called}")).fetchone()[0]
    # The caller is the action, the callee the method: not a self-call.
    assert source.replace(f"{root}/", "") == sent


def test_default_import_binds_under_another_local_name(shop) -> None:
    assert _target(shop, PANEL, "formatTotal(", "formatTotal") == (
        "app/utils/format-total.js::formatMoney")
    assert _target(shop, TEST, "createDefaultTags(this.server)", "createDefaultTags") == (
        "mirage/scenarios/default-tags.js::defaultTagFixtures")


def test_prefix_import_reaches_a_module_beside_app(shop) -> None:
    root, conn = shop
    targets = {
        r[0].replace(f"{root}/", "") for r in conn.execute(
            "SELECT target_qualified FROM edges WHERE kind = 'IMPORTS_FROM' AND file_path = ?",
            (f"{root}/{TEST}",))
    }
    assert "mirage/scenarios/default-tags.js" in targets
    assert "mirage/scenarios/users.js" in targets


def test_looked_up_module_in_a_test_binds_methods_and_actions(shop) -> None:
    assert _target(shop, TEST, "component.load()", "load") == f"{PANEL}::load"
    assert _target(shop, TEST, "component.send('save')", "send") == f"{PANEL}::save"
    assert _target(shop, TEST, "component.resetPagination()", "resetPagination") == (
        "app/mixins/paged.js::resetPagination")
    assert _target(shop, TEST, "service.add(2)", "add") == "app/services/cart.js::add"


def test_shadowed_or_reassigned_variable_is_not_a_lookup(shop) -> None:
    assert _target(shop, TEST, "service.add(3)", "add") != "app/services/cart.js::add"
    assert _target(shop, TEST, "other.add(4)", "add") != "app/services/cart.js::add"


def test_tested_by_follows_the_bound_call(shop) -> None:
    root, conn = shop
    sources = {
        r[0].replace(f"{root}/", "") for r in conn.execute(
            "SELECT source_qualified FROM edges WHERE kind = 'TESTED_BY' AND file_path = ?",
            (f"{root}/{TEST}",))
    }
    assert f"{PANEL}::load" in sources
    assert f"{PANEL}::save" in sources
    assert "app/services/cart.js::add" in sources


def test_resolver_rerun_changes_nothing_and_a_removed_action_unbinds(tmp_path: Path) -> None:
    from code_review_graph.ember_resolver import resolve_ember

    root = tmp_path / "shop"
    _write(root)
    store = GraphStore(get_db_path(root))
    query = "SELECT kind, source_qualified, target_qualified, extra FROM edges ORDER BY id"
    try:
        full_build(root, store)
        before = [tuple(r) for r in store._conn.execute(query)]
        resolve_ember(store)
        assert sorted(before) == sorted(tuple(r) for r in store._conn.execute(query))

        base = root / "app" / "components" / "base-panel.js"
        base.write_text(base.read_text().replace("closeDialog: function () {},", ""))
        incremental_update(root, store, changed_files=["app/components/base-panel.js"])
        row = store._conn.execute(
            "SELECT target_qualified, extra FROM edges WHERE kind = 'CALLS' "
            "AND file_path LIKE '%cart-panel.js' AND extra LIKE '%\"ember_send\": \"closeDialog\"%'"
        ).fetchone()
    finally:
        store.close()
    assert row["target_qualified"] == "send"
    assert "ember_raw" not in json.loads(row["extra"])
