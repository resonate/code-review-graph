"""A StartExecution whose ARN is a module constant, a default function or ``x or default()``.

``run_etl.py`` and ``validate_customer_file.py`` in project-acme call
``_sfn.get_client().start_execution(stateMachineArn=state_machine_arn)`` where
``state_machine_arn = input.state_machine_arn or _env.default_etl_state_machine_arn()`` is a
local variable, not a parameter. The row is bound the way the callers of ``submit`` are: the ARN
is reduced to the machine name (a development and a production ARN give one name), the
confidence is below a literal's, and ``target_source`` / ``arg_form`` / ``bound_via`` say how.
Anything that cannot be reduced stays unresolved. Fixture: ``tests/sfn_fixture.py``.
"""

from __future__ import annotations

from pathlib import Path

from .sfn_fixture import DEV, FILES, PKG, aws_rows, write_repo

ETL = "arn:aws:states:us-east-1:222222222222:stateMachine:acme-etl-2"


def _start(tmp_path: Path, body: str, extra_env: str = "") -> list[dict]:
    files = {
        **FILES,
        f"{PKG}/_env.py": FILES[f"{PKG}/_env.py"] + extra_env,
        f"{PKG}/direct.py": "from . import _env, _sfn\n\n\n" + body,
    }
    rows = aws_rows(write_repo(tmp_path, files), f"{PKG}/direct.py")
    return [r for r in rows if r["operation"] == "start_execution"]


def test_a_local_variable_of_x_or_default_function_binds(tmp_path: Path) -> None:
    rows = _start(tmp_path, (
        "def go(input):\n"
        "    arn = input.state_machine_arn or _env.default_next_best_customer_state_machine_arn()\n"
        "    return _sfn.get_client().start_execution(stateMachineArn=arn, name='x')\n"
    ))
    assert len(rows) == 1
    row = rows[0]
    # development and production constants of one machine collapse to one name
    assert row["target"] == "external:aws-states:acme-next-best-customer"
    assert row["target_source"] == "local_variable"
    assert row["variable"] == "arn" and row["bound_via"] == "go.arn"
    assert row["arg_form"] == "or" and row["override_possible"] is True
    assert row["default_from"] == f"{PKG}/_env.py::default_next_best_customer_state_machine_arn"
    assert row["confidence"] < 0.5 and row["confidence_tier"] == "INFERRED"
    assert not row.get("unresolved")
    assert row["client_inferred"] == "factory"


def test_a_parenthesised_assignment_binds_too(tmp_path: Path) -> None:
    rows = _start(tmp_path, (
        "def go(input):\n    arn = (\n"
        "        input.arn\n        or _env.default_next_best_customer_state_machine_arn()\n    )\n"
        "    return _sfn.get_client().start_execution(stateMachineArn=arn)\n"
    ))
    assert [r["target"] for r in rows] == ["external:aws-states:acme-next-best-customer"]


def test_a_default_function_alone_binds(tmp_path: Path) -> None:
    rows = _start(tmp_path, (
        "def go():\n"
        "    return _sfn.get_client().start_execution(\n"
        "        stateMachineArn=_env.default_next_best_customer_state_machine_arn())\n"
    ))
    row = rows[0]
    assert row["target"] == "external:aws-states:acme-next-best-customer"
    assert row["target_source"] == "expression" and row["arg_form"] == "default_function"
    assert "override_possible" not in row and row["confidence"] <= 0.3


def test_a_module_constant_through_a_local_variable_binds(tmp_path: Path) -> None:
    rows = _start(tmp_path, (
        "def go():\n    arn = _env._PROD_ETL_STATE_MACHINE_ARN\n"
        "    return _sfn.get_client().start_execution(stateMachineArn=arn)\n"
    ))
    row = rows[0]
    assert row["target"] == "external:aws-states:acme-etl-2"
    assert row["arg_form"] == "constant" and "override_possible" not in row
    assert row["confidence"] == 0.4 < 1.0


def test_dev_and_prod_branches_of_a_default_collapse(tmp_path: Path) -> None:
    rows = _start(tmp_path, (
        "def go():\n    arn = _env.default_next_best_customer_state_machine_arn()\n"
        "    return _sfn.get_client().start_execution(stateMachineArn=arn)\n"
    ))
    assert len(rows) == 1 and "target_alternatives" not in rows[0]
    assert DEV.rsplit(":", 1)[1] == rows[0]["resource"]


def test_a_default_whose_branches_differ_gives_a_row_per_machine(tmp_path: Path) -> None:
    rows = _start(tmp_path, (
        "def go():\n    arn = _env.default_split_arn()\n"
        "    return _sfn.get_client().start_execution(stateMachineArn=arn)\n"
    ))
    assert sorted(r["resource"] for r in rows) == ["acme-etl-2", "acme-next-best-customer"]
    assert all(r["target_alternatives"] == 2 for r in rows)


def test_a_non_reducible_expression_stays_unresolved(tmp_path: Path) -> None:
    for body in (
        "def go(input):\n    arn = input.arn\n"
        "    return _sfn.get_client().start_execution(stateMachineArn=arn)\n",
        "def go(input):\n    arn = f'arn:aws:states:::stateMachine:{input.name}'\n"
        "    return _sfn.get_client().start_execution(stateMachineArn=arn)\n",
        "def go():\n    arn = _env.default_dynamic_arn()\n"
        "    return _sfn.get_client().start_execution(stateMachineArn=arn)\n",
    ):
        rows = _start(tmp_path / str(abs(hash(body))), body)
        assert len(rows) == 1
        assert rows[0]["unresolved"] and rows[0]["resource"] == "?"
        assert "target_source" not in rows[0]


def test_a_variable_assigned_twice_or_rebound_is_not_followed(tmp_path: Path) -> None:
    for i, body in enumerate((
        "def go(flag):\n    arn = _env.default_next_best_customer_state_machine_arn()\n"
        "    if flag:\n        arn = _env.default_split_arn()\n"
        "    return _sfn.get_client().start_execution(stateMachineArn=arn)\n",
        "def go():\n    arn = _env.default_next_best_customer_state_machine_arn()\n"
        "    arn += 'x'\n"
        "    return _sfn.get_client().start_execution(stateMachineArn=arn)\n",
        "def go(items):\n    arn = _env.default_next_best_customer_state_machine_arn()\n"
        "    for arn in items:\n        pass\n"
        "    return _sfn.get_client().start_execution(stateMachineArn=arn)\n",
    )):
        rows = _start(tmp_path / f"r{i}", body)
        assert len(rows) == 1 and rows[0]["unresolved"], body
