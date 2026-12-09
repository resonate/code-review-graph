"""A Java class is walked once for its constants and its variable types, not once per method.

``emit_messaging_edges`` ran for every method and walked the whole enclosing class twice (the
string constants and the declared types), so a class of n methods cost n whole-class walks. On
a 15-file pull request that was 4.5 s of a 6.3 s parse on a laptop and 35 s on the Fargate task.
"""

from __future__ import annotations

from code_review_graph import messaging_edges as me
from code_review_graph.parser import CodeParser

METHODS = 40

SOURCE = (
    "package acme;\n"
    "class Sender {\n"
    '    static final String QUEUE = "orders-q";\n'
    "    private final SqsClient sqs;\n"
    + "".join(
        f"    void send{i}(String body) {{\n"
        f"        sqs.sendMessage(SendMessageRequest.builder().queueUrl(QUEUE).build());\n"
        f"    }}\n"
        for i in range(METHODS)
    )
    + "}\n"
)


def _produced(result) -> set[str]:
    return {
        e.target for e in result[1]
        if e.kind == "PRODUCES" and e.target.startswith("external:")
    }


def _parse(tmp_path, source: str = SOURCE):
    path = tmp_path / "Sender.java"
    path.write_text(source)
    return CodeParser(tmp_path).parse_bytes(path, path.read_bytes())


def test_each_class_level_walk_runs_once_per_file(tmp_path, monkeypatch):
    seen = {"consts": 0, "types": 0}
    real_consts, real_types = me._java_collect_consts, me._java_var_types_in

    def consts(scope, view=None):
        seen["consts"] += 1
        return real_consts(scope, view)

    def types(scope):
        seen["types"] += 1
        return real_types(scope)

    monkeypatch.setattr(me, "_java_collect_consts", consts)
    monkeypatch.setattr(me, "_java_var_types_in", types)
    _parse(tmp_path)
    assert seen["consts"] <= 2  # not one per method
    # one class-level walk plus one small walk per method
    assert seen["types"] == 1 + METHODS


def test_the_edges_are_those_of_a_walk_per_method(tmp_path, monkeypatch):
    memoised = _parse(tmp_path)
    monkeypatch.setattr(me, "_file_memo", lambda root, const_index: {"consts": {}, "types": {}})
    fresh = _parse(tmp_path)

    def shape(result):
        nodes, edges = result
        return (
            sorted((n.kind, n.name, n.line_start) for n in nodes),
            sorted((e.kind, e.source, e.target, e.line, repr(sorted(e.extra.items())))
                   for e in edges),
        )

    assert shape(memoised) == shape(fresh)
    assert _produced(memoised) == {"external:aws-sqs:orders-q"}


def test_a_second_file_does_not_read_the_first_files_memo(tmp_path):
    first = _parse(tmp_path)
    other = SOURCE.replace('"orders-q"', '"invoices-q"').replace("Sender", "Biller")
    path = tmp_path / "Biller.java"
    path.write_text(other)
    second = CodeParser(tmp_path).parse_bytes(path, path.read_bytes())
    assert _produced(first) == {"external:aws-sqs:orders-q"}
    assert _produced(second) == {"external:aws-sqs:invoices-q"}
