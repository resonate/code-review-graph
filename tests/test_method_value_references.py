"""A method passed as a value is a use: ``REFERENCES`` edge, not dead code.

Round 12, loop 10, task 7. ``executor.submit(self._fetch)``, ``Thread(target=self.run)``,
``callbacks = [self.a, self.b]``, ``el.addEventListener("click", this.onClick)`` and Java
``this::process`` record no call, so ``dead_code`` listed the method. The parser now writes a
``REFERENCES`` edge to ``<file>::<Class>.<method>``, only when the same file declares that
method on that class and it is not a property or getter.
"""

from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser
from code_review_graph.refactor import find_dead_code


def _refs(tmp_path: Path, name: str, source: str) -> set[tuple[str, str]]:
    path = tmp_path / name
    path.write_text(source)
    _nodes, edges = CodeParser().parse_file(path)
    return {
        (e.source.split("::")[-1], e.target.split("::")[-1])
        for e in edges
        if e.kind == "REFERENCES"
    }


PY = '''
class Worker:
    def go(self, xs):
        pool.submit(self._fetch)
        Thread(target=self.run)
        self.predict_method = self.predict_online
        callbacks = [self.a, self.b]
        table = {"k": self.c}
        map(self.d, xs)
        self.called()
        n = self.count
        m = self.prop
        k = self.missing_attr
        j = self.helper(1)
        z = other.a

    def _fetch(self): ...
    def run(self): ...
    def predict_online(self): ...
    def a(self): ...
    def b(self): ...
    def c(self): ...
    def d(self): ...
    def called(self): ...
    def helper(self, x): ...

    @property
    def prop(self):
        return 1
'''


def test_python_method_values_are_references(tmp_path):
    refs = _refs(tmp_path, "w.py", PY)
    targets = {t for _s, t in refs}
    assert {
        "Worker._fetch", "Worker.run", "Worker.predict_online", "Worker.a", "Worker.b",
        "Worker.c", "Worker.d",
    } <= targets


def test_python_non_methods_record_nothing(tmp_path):
    refs = _refs(tmp_path, "w.py", PY)
    targets = {t for _s, t in refs}
    # a call, a property read, an undeclared attribute, a call result, another receiver
    assert "Worker.called" not in targets
    assert "Worker.prop" not in targets
    assert "Worker.missing_attr" not in targets
    assert "Worker.helper" not in targets
    assert "Worker.count" not in targets


def test_python_method_value_source_is_the_enclosing_method(tmp_path):
    refs = _refs(tmp_path, "w.py", PY)
    assert ("Worker.go", "Worker._fetch") in refs


JS = '''
class Widget {
  setup() {
    el.addEventListener("click", this.onClick);
    promise.then(this.handle);
    this.bound = this.onBound.bind(this);
    const q = this.value;
    this.list = [this.onClick, this.nothing];
    this.onCalled();
  }
  onClick() {}
  handle() {}
  onBound() {}
  onCalled() {}
  get value() { return 1; }
}
'''


def test_js_method_values_are_references(tmp_path):
    for name in ("w.js", "w.ts"):
        refs = _refs(tmp_path, name, JS)
        targets = {t for _s, t in refs}
        assert {"Widget.onClick", "Widget.handle", "Widget.onBound"} <= targets, name
        assert ("Widget.setup", "Widget.handle") in refs


def test_js_getter_call_and_undeclared_record_nothing(tmp_path):
    targets = {t for _s, t in _refs(tmp_path, "w.js", JS)}
    assert "Widget.value" not in targets
    assert "Widget.onCalled" not in targets
    assert "Widget.nothing" not in targets


JAVA = '''
class Svc {
  void go(java.util.List<String> l) {
    l.forEach(this::process);
    l.forEach(Svc::stat);
    l.forEach(Other::thing);
    l.forEach(this::absent);
  }
  void process(String s) {}
  static void stat(String s) {}
}
'''


def test_java_method_references(tmp_path):
    targets = {t for _s, t in _refs(tmp_path, "Svc.java", JAVA)}
    assert {"Svc.process", "Svc.stat"} <= targets
    assert "Svc.absent" not in targets
    assert not any(t.endswith("thing") for t in targets)


def test_method_passed_as_value_is_not_dead_code(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "w.py").write_text(
        "class Worker:\n"
        "    def go(self):\n"
        "        pool.submit(self._fetch)\n"
        "    def _fetch(self): ...\n"
        "    def _unused(self): ...\n"
    )
    store = GraphStore(str(tmp_path / "g.db"))
    try:
        full_build(tmp_path, store)
        dead = {d["name"] for d in find_dead_code(store, root=tmp_path)}
    finally:
        store.close()
    assert "_fetch" not in dead
    assert "_unused" in dead
