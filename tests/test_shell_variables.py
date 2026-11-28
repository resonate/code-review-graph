"""Shell variables that every path assigns a literal are followed inside one script.

``BUCKET="acme-audience-delivery${DASHENV}"`` after an ``if``/``elif`` chain of literal
``DASHENV`` assignments names one bucket per branch (``target_source: shell_variable``). A value
from an argument, a command, a ``case``, a loop or the environment stays unresolved.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from code_review_graph.parser import CodeParser
from code_review_graph.shell_variables import ShellVars

ARCHIVE = '''#!/bin/bash
set -e
ENV=$1
if [[ "${ENV}" == "dev" ]]; then
  DASHENV="-dev"
elif [[ "${ENV}" == "qa" ]]; then
  DASHENV="-qa"
elif [[ "${ENV}" == "prod" ]]; then
  echo ""
else
  echo "Error: Invalid argument."
  exit 1
fi

BUCKET="acme-audience-delivery${DASHENV}"
aws s3api list-objects-v2 --bucket "$BUCKET" --prefix "p/" \\
| jq -r '.Contents[].Key' \\
| while read -r key; do
    aws s3api delete-object --bucket "$BUCKET" --key "$key"
done
'''


def test_if_elif_branches_give_one_alternative_each_and_an_unset_branch_the_empty_one() -> None:
    lines = ARCHIVE.splitlines()
    use = next(n for n, t in enumerate(lines, 1) if "list-objects-v2" in t)
    got = ShellVars(ARCHIVE).expand('"$BUCKET"', use)
    assert got is not None
    assert got.values == [
        "acme-audience-delivery", "acme-audience-delivery-dev",
        "acme-audience-delivery-qa",
    ]
    assert got.maybe_unset is True  # the prod branch assigns nothing: the caller's env may


def test_a_use_inside_a_loop_body_sees_the_state_before_the_loop() -> None:
    use = next(n for n, t in enumerate(ARCHIVE.splitlines(), 1) if "delete-object" in t)
    got = ShellVars(ARCHIVE).expand("$BUCKET", use)
    assert got is not None and len(got.values) == 3


def test_a_value_from_an_argument_a_command_a_loop_or_a_case_is_unknown() -> None:
    script = '''B1=$1
B2="$(cat /etc/name)"
B3="${X:-fallback}"
for B4 in a b; do :; done
case "$1" in
  a) B5="x" ;;
esac
B6="lit"
B6="other-$1"
aws s3 ls s3://$B1
aws s3 ls s3://$B2
aws s3 ls s3://$B3
aws s3 ls s3://$B4
aws s3 ls s3://$B5
aws s3 ls s3://$B6
aws s3 ls s3://$NEVER_ASSIGNED
'''
    variables = ShellVars(script)
    for n in range(10, 17):
        assert variables.expand(script.splitlines()[n - 1].split("s3://")[1], n) is None


def test_a_conditional_assignment_never_decides_a_value() -> None:
    script = 'B="a"\ntest -f x && B="b"\naws s3 ls s3://$B\n'
    assert ShellVars(script).expand("$B", 3) is None


def test_exit_after_or_does_not_end_the_script() -> None:
    script = 'cd /tmp || exit 1\nB="a"\naws s3 ls s3://$B\n'
    got = ShellVars(script).expand("$B", 3)
    assert got is not None and got.values == ["a"] and got.exact


def test_variables_chain_and_the_alternatives_are_capped() -> None:
    script = 'A="x"\nB="${A}-y"\naws s3 ls s3://$B\n'
    got = ShellVars(script).expand("$B", 3)
    assert got is not None and got.values == ["x-y"]
    many = "if c; then " + "; ".join(
        f'V="v{i}"; elif c; then ' for i in range(10)
    ) + 'V="last"; fi\naws s3 ls s3://$V\n'
    assert ShellVars(many).expand("$V", 2) is None


def _rows(tmp_path: Path, name: str, text: str) -> list[dict[str, Any]]:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    _nodes, edges = CodeParser(tmp_path).parse_file(path)
    return [e.extra for e in edges if (e.extra or {}).get("resolution") == "aws_sdk"]


def test_the_script_rows_name_each_alternative_at_lower_confidence(tmp_path: Path) -> None:
    rows = [
        r for r in _rows(tmp_path, "archive.sh", ARCHIVE) if r["operation"] == "list_objects_v2"
    ]
    assert sorted(r["resource"] for r in rows) == [
        "acme-audience-delivery", "acme-audience-delivery-dev",
        "acme-audience-delivery-qa",
    ]
    for row in rows:
        assert row["target_source"] == "shell_variable" and row["variable"] == "BUCKET"
        assert row["target_alternatives"] == 3 and row["override_possible"] is True
        assert row["confidence"] == 0.3 and "unresolved" not in row


def test_a_single_literal_variable_is_one_row(tmp_path: Path) -> None:
    rows = _rows(tmp_path, "one.sh", 'B="my-data"\naws s3 cp f s3://${B}/k\n')
    assert [(r["resource"], r["confidence"]) for r in rows] == [("my-data", 0.4)]
    assert "target_alternatives" not in rows[0] and "override_possible" not in rows[0]


def test_an_unresolvable_variable_keeps_the_old_row(tmp_path: Path) -> None:
    rows = _rows(tmp_path, "arg.sh", 'B=$1\naws s3 cp f s3://${B}/k\n')
    assert len(rows) == 1 and rows[0]["resource"] == "?" and rows[0]["placeholder"] == "B"
    assert "target_source" not in rows[0]


def test_a_literal_bucket_and_a_workflow_file_are_unchanged(tmp_path: Path) -> None:
    rows = _rows(tmp_path, "lit.sh", "aws s3 cp f s3://literal-bucket/k\n")
    assert rows[0]["resource"] == "literal-bucket" and rows[0]["confidence"] == 1.0
    flow = tmp_path / ".github" / "workflows"
    flow.mkdir(parents=True)
    rows = _rows(flow, "w.yml", "run: |\n  B=\"abc\"\n  aws s3 cp f s3://$B/k\n")
    assert rows and rows[0]["resource"] == "?"
