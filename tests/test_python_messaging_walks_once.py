"""A Python file is walked once for its messaging bindings, not once per function.

``emit_messaging_edges`` ran for every function and walked the whole module each time to find
the string constants, boto3 clients and queue objects bound in it, so a module of n functions
cost n whole-file walks. A 9,500-line module of 482 functions was 47 million node visits and
26 of a 32 s parse on a laptop (130 s on the Fargate task).
"""

from __future__ import annotations

from code_review_graph import messaging_edges as me
from code_review_graph.parser import CodeParser

FUNCTIONS = 40

SOURCE = (
    "import boto3\n"
    "QUEUE = 'orders-q'\n"
    "sqs = boto3.client('sqs')\n"
    + "".join(
        f"def send{i}(body):\n"
        f"    sqs.send_message(QueueUrl=QUEUE, MessageBody=body)\n"
        for i in range(FUNCTIONS)
    )
)


def _parse(tmp_path, source: str = SOURCE, name: str = "sender.py"):
    path = tmp_path / name
    path.write_text(source)
    return CodeParser(tmp_path).parse_bytes(path, path.read_bytes())


def _produced(result) -> set[str]:
    return {
        e.target for e in result[1]
        if e.kind == "PRODUCES" and e.target.startswith("external:")
    }


def test_the_module_is_walked_once_not_once_per_function(tmp_path, monkeypatch):
    modules = 0
    real = me._py_file_bindings

    def counted(scope):
        nonlocal modules
        if scope.type == "module":
            modules += 1
        return real(scope)

    monkeypatch.setattr(me, "_py_file_bindings", counted)
    _parse(tmp_path)
    assert modules == 1  # not one per function


def test_the_edges_are_those_of_a_walk_per_function(tmp_path, monkeypatch):
    memoised = _parse(tmp_path)
    monkeypatch.setattr(
        me, "_file_memo", lambda root, const_index: {"consts": {}, "types": {}, "py": {}}
    )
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


def test_a_second_file_does_not_read_the_first_files_bindings(tmp_path):
    first = _parse(tmp_path)
    other = SOURCE.replace("orders-q", "invoices-q")
    second = _parse(tmp_path, other, "biller.py")
    assert _produced(first) == {"external:aws-sqs:orders-q"}
    assert _produced(second) == {"external:aws-sqs:invoices-q"}
