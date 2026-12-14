"""A Lambda reads a resource name from an environment variable: the deploying unit names it.

``os.environ["X"]`` (directly, through a constant or through a local assigned once) leaves an
``external:aws-<service>:?`` edge with ``env_key``. ``aws_env_names`` reads the Terragrunt units
that deploy the file (``terragrunt_inputs.source_dir`` and ``env``) and records
``resolved_names`` per environment, or the default of ``os.environ.get("X", "default")`` at
lower confidence, and leaves the rest unresolved with a reason.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from code_review_graph import aws_env_names
from code_review_graph.graph import GraphStore
from code_review_graph.infra_references import reduce_env_literal
from code_review_graph.parser import CodeParser

LAMBDA_HCL = '''locals {
  paths    = split("/", path_relative_to_include())
  src_path = join("/", slice(local.paths, 0, length(local.paths) - 1))
}

inputs = {
  git_repo_sub_dir = "${get_repo_root()}/${local.src_path}"
  function_name    = split("/", local.src_path)[length(split("/", local.src_path)) - 1]
}
'''

CODE = '''import os

import boto3

ssm = boto3.client("ssm")
secrets = boto3.client("secretsmanager")
dynamodb = boto3.resource("dynamodb")

USER_PARAMETER = os.environ["USER_PARAMETER"]
TABLE_NAME = os.environ["TABLE_NAME"]
RUNTIME_PARAMETER = os.environ["RUNTIME_PARAMETER"]
UNSET_PARAMETER = os.environ["UNSET_PARAMETER"]
DERIVED_PARAMETER = os.environ["DERIVED_PARAMETER"]
BUCKET = os.environ["BUCKET_FROM_ANYWHERE"]


def handler(event, context):
    ssm.get_parameter(Name=USER_PARAMETER)
    dynamodb.Table(TABLE_NAME).get_item(Key={"id": "1"})
    ssm.get_parameter(Name=RUNTIME_PARAMETER)
    ssm.get_parameter(Name=UNSET_PARAMETER)
    ssm.get_parameter(Name=DERIVED_PARAMETER)
    secret_id = os.environ.get("SECRET_ID", "bots/default-secret")
    secrets.get_secret_value(SecretId=secret_id)
    ssm.get_parameter(Name="/literal/stays")
    boto3.client("s3").get_object(Bucket=BUCKET, Key="k")
'''


def unit(variables: str) -> str:
    return f'''include {{
  path = find_in_parent_folders("lambda.hcl")
}}

locals {{
  environment = "prod"
}}

inputs = {{
  handler = "reader.handler"
  env_variables = {{
    Variables = {{
{variables}
    }}
  }}
}}
'''


NONPROD = unit('''      USER_PARAMETER    = "/app/nonprod/user"
      TABLE_NAME        = "orders-dev"
      RUNTIME_PARAMETER = "${var.from_the_stack}"
      DERIVED_PARAMETER = "/app/${local.environment}/derived"
      LOG_LEVEL         = "DEBUG"
      DB_PASSWORD       = "hunter2"''')
PROD = unit('''      USER_PARAMETER    = "/app/prod/user"
      TABLE_NAME        = "orders"
      RUNTIME_PARAMETER = "/app/prod/runtime"
      DERIVED_PARAMETER = "/app/prod/derived"''')

FILES = {
    "terraform/lambda.hcl": LAMBDA_HCL,
    "lambdas/reader/reader.py": CODE,
    "terraform/lambdas/reader/nonprod/terragrunt.hcl": NONPROD,
    "terraform/lambdas/reader/prod/terragrunt.hcl": PROD,
}


def _store(tmp_path: Path, files: dict[str, str] | None = None) -> GraphStore:
    root = tmp_path.resolve()
    (root / ".git").mkdir(parents=True, exist_ok=True)
    chosen = files or FILES
    for rel, text in chosen.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    parser = CodeParser(root)
    store = GraphStore(root / "graph.db")
    for rel in chosen:
        nodes, edges = parser.parse_file(root / rel)
        store.store_file_nodes_edges(str(root / rel), nodes, edges)
    return store


def _extras(store: GraphStore) -> dict[int, dict[str, Any]]:
    rows = store._conn.execute(
        "SELECT line, extra FROM edges WHERE kind = 'REFERENCES' AND json_valid(extra) "
        "AND json_extract(extra, '$.resolution') = 'aws_sdk'"
    ).fetchall()
    return {line: json.loads(raw) for line, raw in rows}


def _by_line(tmp_path: Path, files: dict[str, str] | None = None) -> dict[int, dict[str, Any]]:
    store = _store(tmp_path, files)
    try:
        aws_env_names.resolve_env_names(store._conn)
        return _extras(store)
    finally:
        store.close()


def _line_of(text: str) -> int:
    return next(n for n, t in enumerate(CODE.splitlines(), 1) if text in t)


def test_a_literal_is_bound_per_environment_and_both_values_are_kept(tmp_path: Path) -> None:
    extra = _by_line(tmp_path)[_line_of("ssm.get_parameter(Name=USER_PARAMETER)")]
    assert extra["resolved_names"] == {"nonprod": "/app/nonprod/user", "prod": "/app/prod/user"}
    assert extra["target_source"] == "terragrunt_env"
    assert extra["env_key"] == "USER_PARAMETER"
    assert extra["env_forms"] == {"nonprod": "literal", "prod": "literal"}
    assert extra["confidence"] == 0.6 and extra["unresolved"] is True
    assert set(extra["env_units"]) == {"nonprod", "prod"}
    assert "override_possible" not in extra


def test_a_table_name_through_a_resource_object_is_bound(tmp_path: Path) -> None:
    extra = _by_line(tmp_path)[_line_of("dynamodb.Table(TABLE_NAME)")]
    assert extra["resolved_names"] == {"nonprod": "orders-dev", "prod": "orders"}


def test_a_value_known_only_at_run_time_stays_unresolved_with_a_reason(tmp_path: Path) -> None:
    got = _by_line(tmp_path)
    extra = got[_line_of("ssm.get_parameter(Name=RUNTIME_PARAMETER)")]
    # nonprod is a variable of the stack: only prod is named, nothing is guessed for nonprod
    assert extra["resolved_names"] == {"prod": "/app/prod/runtime"}


def test_a_variable_no_unit_sets_and_no_default_stays_unresolved(tmp_path: Path) -> None:
    extra = _by_line(tmp_path)[_line_of("ssm.get_parameter(Name=UNSET_PARAMETER)")]
    assert "resolved_names" not in extra
    assert extra["unresolved_reason"] == "env_unset_in_unit"


def test_a_value_built_from_a_local_is_a_template_at_lower_confidence(tmp_path: Path) -> None:
    extra = _by_line(tmp_path)[_line_of("ssm.get_parameter(Name=DERIVED_PARAMETER)")]
    assert extra["resolved_names"] == {"nonprod": "/app/prod/derived", "prod": "/app/prod/derived"}
    assert extra["env_forms"] == {"nonprod": "template", "prod": "literal"}
    assert extra["confidence"] == 0.5


def test_a_default_is_used_when_no_unit_sets_the_variable_and_says_so(tmp_path: Path) -> None:
    extra = _by_line(tmp_path)[_line_of("secrets.get_secret_value")]
    assert extra["resolved_names"] == {"nonprod": "bots/default-secret",
                                       "prod": "bots/default-secret"}
    assert extra["target_source"] == "env_default"
    assert extra["override_possible"] is True
    assert extra["confidence"] == 0.4
    assert extra["env_forms"] == {"nonprod": "default", "prod": "default"}


def test_a_default_without_any_deploying_unit_is_the_default_profile(tmp_path: Path) -> None:
    files = {"lambdas/reader/reader.py": CODE}
    extra = _by_line(tmp_path, files)[_line_of("secrets.get_secret_value")]
    assert extra["resolved_names"] == {"default": "bots/default-secret"}
    assert extra["target_source"] == "env_default"
    other = _by_line(tmp_path / "again", files)[_line_of("ssm.get_parameter(Name=USER")]
    assert "resolved_names" not in other  # no unit and no default: nothing to say


def test_a_literal_in_code_is_untouched(tmp_path: Path) -> None:
    extra = _by_line(tmp_path)[_line_of('"/literal/stays"')]
    assert extra["resource"] == "/literal/stays"
    assert extra["confidence"] == 1.0
    assert "env_key" not in extra and "resolved_names" not in extra


def test_a_unit_that_deploys_another_directory_does_not_bind(tmp_path: Path) -> None:
    files = dict(FILES)
    files["lambdas/other/other.py"] = files.pop("lambdas/reader/reader.py")
    extra = _by_line(tmp_path, files)[_line_of("ssm.get_parameter(Name=USER_PARAMETER)")]
    assert "resolved_names" not in extra


def test_the_pass_is_idempotent_and_clears_what_the_units_no_longer_give(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    try:
        first = aws_env_names.resolve_env_names(store._conn)
        before = _extras(store)
        second = aws_env_names.resolve_env_names(store._conn)
        assert first == second and before == _extras(store)
        store._conn.execute(
            "UPDATE nodes SET extra = json_remove(extra, '$.terragrunt_inputs.env') "
            "WHERE kind = 'File' AND language = 'hcl'"
        )
        aws_env_names.resolve_env_names(store._conn)
        extra = _extras(store)[_line_of("ssm.get_parameter(Name=USER_PARAMETER)")]
        assert "resolved_names" not in extra and "target_source" not in extra
        assert extra["confidence"] == 0.6
    finally:
        store.close()


def test_env_values_are_kept_only_when_they_are_plain_resource_names() -> None:
    assert reduce_env_literal("USER_PARAMETER", "/app/user") == "/app/user"
    assert reduce_env_literal("GITHUB_TOKEN_PARAMETER", "GITHUB_TOKEN") == "GITHUB_TOKEN"
    assert reduce_env_literal("API_TOKEN", "abc") is None
    assert reduce_env_literal("DB_PASSWORD", "hunter2") is None
    assert reduce_env_literal("HOST", "https://x.example/") is None
    assert reduce_env_literal("ARN", "arn:aws:s3:::b") is None
    assert reduce_env_literal("ACCOUNT", "123456789012") is None
    assert reduce_env_literal("NAME", "with space") is None
    assert reduce_env_literal("NAME", None) is None


def test_the_unit_stores_names_only_never_a_secret_value(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        blob = " ".join(
            r[0] for r in store._conn.execute("SELECT extra FROM nodes WHERE kind = 'File'")
        )
        assert "hunter2" not in blob
        env = json.loads(store._conn.execute(
            "SELECT extra FROM nodes WHERE kind = 'File' AND file_path LIKE '%nonprod%'"
        ).fetchone()[0])["terragrunt_inputs"]["env"]
        assert "DB_PASSWORD" in env["other"] and "DB_PASSWORD" not in env.get("literal", {})
    finally:
        store.close()


def test_a_function_with_thousands_of_calls_is_read_once(tmp_path: Path) -> None:
    import time

    calls = "\n".join(f"    ssm.get_parameter(Name=PARAM_{i % 7})" for i in range(3000))
    consts = "\n".join(f'PARAM_{i} = os.environ["PARAM_{i}"]' for i in range(7))
    code = f"import os\nimport boto3\nssm = boto3.client('ssm')\n{consts}\n\n" \
           f"def handler(event, context):\n    local = os.environ['LOCAL_ONE']\n{calls}\n"
    root = tmp_path.resolve()
    (root / ".git").mkdir(parents=True, exist_ok=True)
    (root / "big.py").write_text(code, encoding="utf-8")
    started = time.perf_counter()
    _nodes, edges = CodeParser(root).parse_file(root / "big.py")
    assert time.perf_counter() - started < 1.0
    assert sum(1 for e in edges if (e.extra or {}).get("env_key")) >= 7


def _built_extras(root: Path, **kwargs: Any) -> dict[int, dict[str, Any]]:
    import sqlite3

    from code_review_graph.tools.build import build_or_update_graph

    result = build_or_update_graph(repo_root=str(root), **kwargs)
    assert result["status"] in ("ok", "success"), result
    conn = sqlite3.connect(root / ".code-review-graph" / "graph.db")
    try:
        rows = conn.execute(
            "SELECT line, extra FROM edges WHERE kind = 'REFERENCES' AND json_valid(extra) "
            "AND json_extract(extra, '$.resolution') = 'aws_sdk'"
        ).fetchall()
    finally:
        conn.close()
    return {line: json.loads(raw) for line, raw in rows}


def test_build_entry_binds_env_names_from_units(tmp_path: Path) -> None:
    """The server's indexer builds through ``build_or_update_graph``, not ``run_post_processing``.

    The binding must happen on that path (every postprocess level), or a built graph keeps
    ``env_key`` rows with no ``resolved_names``.
    """
    for level in ("full", "minimal", "none"):
        root = tmp_path / level
        (root / ".git").mkdir(parents=True)
        for rel, text in FILES.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        extras = _built_extras(root.resolve(), full_rebuild=True, postprocess=level)
        bound = [e for e in extras.values() if e.get("env_key") == "USER_PARAMETER"]
        assert bound, level
        assert bound[0]["resolved_names"] == {
            "nonprod": "/app/nonprod/user", "prod": "/app/prod/user",
        }, level
        assert bound[0]["target_source"] == aws_env_names.SOURCE_UNIT, level
