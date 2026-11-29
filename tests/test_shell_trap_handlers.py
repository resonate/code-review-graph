"""A shell ``trap`` handler is a use of the function it names (round 12, task 9).

``trap cleanup EXIT`` runs ``cleanup`` when the script exits, so the function is
not dead. Only a function the script defines is linked; ``rm -f "$tmp"`` and the
listing and reset forms of ``trap`` name nothing.
"""

from __future__ import annotations

from pathlib import Path

from code_review_graph.parser import CodeParser
from code_review_graph.shell_trap import handler_names, trap_action_and_signals


def _trap_edges(tmp_path: Path, script: str):
    path = tmp_path / "run.sh"
    path.write_text(script, encoding="utf-8")
    _, edges = CodeParser(tmp_path).parse_file(path)
    return [e for e in edges if e.kind == "CALLS" and "bash_trap" in e.extra]


def test_bare_handler_is_called_from_the_file(tmp_path: Path) -> None:
    edges = _trap_edges(tmp_path, "#!/bin/bash\ncleanup() { rm -rf /tmp/x; }\ntrap cleanup EXIT\n")
    assert [(e.source, e.target.rsplit("::", 1)[-1], e.extra["bash_trap"]) for e in edges] == [
        (str(tmp_path / "run.sh"), "cleanup", "EXIT")
    ]
    assert edges[0].target == f"{tmp_path / 'run.sh'}::cleanup"


def test_quoted_sequence_links_each_defined_function(tmp_path: Path) -> None:
    edges = _trap_edges(
        tmp_path,
        "on_err() { :; }\nreport() { :; }\n"
        "trap 'on_err; report \"$?\" && exit 1' ERR INT\n",
    )
    assert sorted(e.target.rsplit("::", 1)[-1] for e in edges) == ["on_err", "report"]
    assert {e.extra["bash_trap"] for e in edges} == {"ERR,INT"}


def test_trap_inside_a_function_is_called_from_that_function(tmp_path: Path) -> None:
    edges = _trap_edges(
        tmp_path, "cleanup() { :; }\nmain() {\n  trap cleanup RETURN\n}\nmain\n"
    )
    assert [e.source.rsplit("::", 1)[-1] for e in edges] == ["main"]


def test_commands_and_undefined_names_name_nothing(tmp_path: Path) -> None:
    script = (
        "cleanup() { :; }\n"
        "trap 'rm -f \"$TMP\"' EXIT\n"          # an external command
        "trap 'other_cleanup' EXIT\n"           # not defined here
        "trap 'FOO=1 cleanup' EXIT\n"           # an assignment prefix, not a word we read
        "trap - EXIT\n"                         # reset
        "trap -p\n"                             # listing
        "trap cleanup\n"                        # no signal
        "trap '' INT\n"                         # ignore the signal
    )
    assert _trap_edges(tmp_path, script) == []


def test_function_named_like_a_builtin_is_still_a_command_word() -> None:
    assert handler_names("echo hi; cleanup", ["cleanup"]) == ["cleanup"]
    assert handler_names("echo cleanup", ["cleanup"]) == []


def test_action_reader_ignores_other_commands(tmp_path: Path) -> None:
    path = tmp_path / "x.sh"
    path.write_text("echo trap cleanup EXIT\n", encoding="utf-8")
    parser = CodeParser(tmp_path)
    tree = parser._get_parser("bash").parse(path.read_bytes())
    command = tree.root_node.children[0]
    assert trap_action_and_signals(command) is None
