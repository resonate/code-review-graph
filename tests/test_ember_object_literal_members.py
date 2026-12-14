# ruff: noqa: E501
"""Function members of an Ember ``extend`` / ``create`` literal (round 14).

``key: function () {}`` and ``key: () => {}`` members used to produce no Function
node, so ``this.key`` handed to ``.map`` or ``debounce`` had nothing to point at.
"""

from pathlib import Path

from code_review_graph.parser import CodeParser


def _parse(root: Path, rel: str, text: str):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return CodeParser(root).parse_file(path)


def _functions(nodes) -> set[str]:
    return {n.name for n in nodes if n.kind == "Function"}


def _value_refs(edges) -> set[tuple[str, str, int]]:
    return {
        (e.source.rsplit("/", 1)[-1], e.target.rsplit("/", 1)[-1], e.line)
        for e in edges if e.kind == "REFERENCES" and e.extra.get("method_value")
    }


_HEAD = "import Component from '@ember/component';\nimport { computed, observer } from '@ember/object';\n"


def test_key_function_arrow_and_generator_members_become_functions(tmp_path: Path) -> None:
    nodes, edges = _parse(tmp_path, "app/components/a.js", _HEAD + """
export default Component.extend({
  plain: function () { return 1; },
  fat: (x) => x,
  async later() {},
  withAsync: async function () {},
  gen: function* () {},
  'quoted': function () {},
});
""")
    assert {"plain", "fat", "later", "withAsync", "gen", "quoted"} <= _functions(nodes)
    contains = {e.target.rsplit("/", 1)[-1] for e in edges if e.kind == "CONTAINS"}
    assert "a.js::plain" in contains and "a.js::fat" in contains


def test_only_direct_literal_keys_of_an_extend_call_count(tmp_path: Path) -> None:
    nodes, _ = _parse(tmp_path, "app/components/b.js", _HEAD + """
const key = 'dyn';
export default Component.extend({
  [key]: function () {},
  'dash-key': function () {},
  computedOne: computed('x', function () { return 1; }),
  wrapped: function () {}.property('x'),
  actions: { nested: function () {} },
  ...spreadIn,
  value: 5,
});
const other = { notExtend: function () {} };
helper({ inCall: function () {} });
""")
    assert not (_functions(nodes) & {
        "dyn", "dash-key", "computedOne", "wrapped", "notExtend", "inCall",
    })
    # A member of the literal's ``actions`` object is a node since round 16.
    assert "nested" in _functions(nodes)


def test_mixin_create_and_reopen_literals_count(tmp_path: Path) -> None:
    nodes, _ = _parse(tmp_path, "app/mixins/c.js", """
import Mixin from '@ember/object/mixin';
import Base from './base';
export default Mixin.create(Base, { second: function () {} });
Base.reopen({ third: function () {} });
""")
    assert {"second", "third"} <= _functions(nodes)


def test_file_without_ember_evidence_is_left_alone(tmp_path: Path) -> None:
    nodes, _ = _parse(tmp_path, "lib/plain.js", """
const $ = require('jquery');
$.extend({}, { plugin: function () {} });
""")
    assert "plugin" not in _functions(nodes)


def test_this_member_values_bind_inside_the_literal(tmp_path: Path) -> None:
    _, edges = _parse(tmp_path, "app/components/d.js", _HEAD + """
import { debounce } from '@ember/runloop';
export default Component.extend({
  dataMapping: (iv) => iv,
  fetchListContent: function () {},
  top: function () {}.property('x'),
  onTerm: observer('term', function () {
    return debounce(this, this.fetchListContent, 200);
  }),
  run: function () {
    return [1].map(this.dataMapping).forEach(() => go(this.fetchListContent));
  },
});
""")
    refs = _value_refs(edges)
    assert ("d.js", "d.js::fetchListContent", 10) in refs     # callback of observer
    assert ("d.js::run", "d.js::dataMapping", 13) in refs
    assert ("d.js::run", "d.js::fetchListContent", 13) in refs  # arrow keeps ``this``


def test_this_is_not_read_where_it_is_rebound_or_unknown(tmp_path: Path) -> None:
    _, edges = _parse(tmp_path, "app/components/e.js", _HEAD + """
export default Component.extend({
  target: function () {},
  other: function () {},
  arrowMember: () => [1].map(this.target),
  nested: function () {
    return [1].map(function () { return this.target; }).map(this.missing);
  },
  twice: function () {},
});
Component.extend({ twice: function () {}, user: function () { return [1].map(this.twice); } });
""")
    assert _value_refs(edges) == set()


def test_a_name_declared_twice_in_the_file_does_not_bind(tmp_path: Path) -> None:
    _, edges = _parse(tmp_path, "app/components/f.js", _HEAD + """
export default Component.extend({
  dup: function () {},
  user: function () { return [1].map(this.dup); },
});
export const Other = Component.extend({ dup: function () {} });
""")
    assert _value_refs(edges) == set()


def test_getter_is_not_a_target(tmp_path: Path) -> None:
    _, edges = _parse(tmp_path, "app/components/g.js", _HEAD + """
export default Component.extend({
  get size() { return 1; },
  user: function () { return [1].map(this.size); },
});
""")
    assert _value_refs(edges) == set()
