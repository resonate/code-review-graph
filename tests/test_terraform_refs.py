"""Names a Terraform file uses without declaring them, one group of resource types at a time.

Each fixture is a small file with neutral names (``example-app``, account ``111122223333``).
``refs`` gives every edge as ``(service, name, operation, reference, consumer type)``; a name
of ``?`` is a reference to a block that is not in the file, kept for the query-time join.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from code_review_graph import terraform_names
from code_review_graph.parser import CodeParser

ROOT = Path("/work/infra")


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    terraform_names.clear_cache()


def edges_of(source: str, path: Path = ROOT / "main.tf", root: Path | None = None) -> list[Any]:
    _nodes, edges = CodeParser(repo_root=root).parse_bytes(path, source.encode())
    return [
        e for e in edges
        if e.kind == "REFERENCES" and e.target.startswith(("external:aws-", "kafka:"))
        and e.extra.get("sdk") == "terraform"
    ]


def refs(edges: list[Any], *operations: str) -> set[tuple[str, str, str, str, str]]:
    return {
        (e.extra["service"], e.target.rsplit(":", 1)[-1], e.extra["operation"],
         e.extra.get("reference", ""), e.extra.get("consumer_type", ""))
        for e in edges if not operations or e.extra["operation"] in operations
    }


def one(edges: list[Any], reference: str, consumer: str = "") -> Any:
    found = [
        e for e in edges if e.extra.get("reference") == reference
        and e.extra.get("consumer_type", "") == consumer
    ]
    assert len(found) == 1, found
    return found[0]


def no_values(edges: list[Any], *values: str) -> None:
    stored = json.dumps([[e.target, e.extra] for e in edges])
    for value in values:
        assert value not in stored, value


# -- IAM roles and policy documents -----------------------------------------------------------

ROLES = '''
data "aws_iam_role" "deployer" {
  name = "example-deployer"
}
resource "aws_iam_role" "task" {
  name               = "example-task"
  assume_role_policy = data.aws_iam_policy_document.trust.json
}
resource "aws_ecs_task_definition" "app" {
  family             = "example-app"
  task_role_arn      = aws_iam_role.task.arn
  execution_role_arn = "arn:aws:iam::111122223333:role/service/example-execution"
}
resource "aws_lambda_function" "worker" {
  function_name = "example-worker"
  role          = data.aws_iam_role.deployer.arn
}
resource "aws_sfn_state_machine" "flow" {
  name     = "example-flow"
  role_arn = aws_iam_role.elsewhere.arn
}
resource "aws_cloudwatch_event_target" "nightly" {
  rule     = "example-rule"
  arn      = "arn:aws:states:us-east-1:111122223333:stateMachine:example-flow"
  role_arn = "arn:aws:iam::111122223333:role/aws-service-role/events.amazonaws.com/ExampleLinked"
}
resource "aws_iam_role_policy" "inline" {
  name = "example-inline"
  role = aws_iam_role.task.id
  policy = jsonencode({
    Statement = [{
      Action   = ["sqs:SendMessage"]
      Resource = ["arn:aws:sqs:us-east-1:111122223333:example-jobs", "arn:aws:sqs:*:*:ex-*", "*"]
    }]
  })
}
data "aws_iam_policy_document" "trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "AWS"
      identifiers = [
        "arn:aws:iam::111122223333:role/example-caller",
        "arn:aws:iam::111122223333:root",
      ]
    }
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
  statement {
    actions   = ["dynamodb:GetItem"]
    resources = [
      aws_dynamodb_table.orders.arn,
      "arn:aws:dynamodb:us-east-1:111122223333:table/example-orders/index/*",
    ]
  }
}
locals {
  loose = "arn:aws:iam::111122223333:role/example-loose"
}
'''


def test_roles_are_named_by_lookups_and_by_the_attributes_that_run_as_them() -> None:
    edges = edges_of(ROLES)
    assert refs(edges, "lookup", "reference") == {
        ("sts", "example-deployer", "lookup", "data_lookup", ""),
        ("sts", "example-task", "reference", "task_role_arn", "aws_ecs_task_definition"),
        # A path before the role name is dropped.
        ("sts", "example-execution", "reference", "execution_role_arn",
         "aws_ecs_task_definition"),
        ("sts", "example-deployer", "reference", "role", "aws_lambda_function"),
        # The role is declared in another file: a reference for the join, with no name.
        ("sts", "?", "reference", "role_arn", "aws_sfn_state_machine"),
        ("sts", "example-task", "reference", "role", "aws_iam_role_policy"),
    }
    unnamed = one(edges, "role_arn", "aws_sfn_state_machine")
    assert unnamed.extra["source_ref"] == "aws_iam_role.elsewhere"
    # A service-linked role is AWS's own: no edge, from the attribute or as a loose ARN.
    assert not any("ExampleLinked" in e.target for e in edges)
    assert one(edges, "arn_string").target == "external:aws-sts:example-loose"


def test_a_policy_document_names_its_resources_and_principals_not_wildcards() -> None:
    edges = [e for e in edges_of(ROLES) if e.extra.get("reference") == "policy_document"]
    found = {
        (e.extra["service"], e.target.rsplit(":", 1)[-1], e.extra["consumer_type"],
         e.extra.get("statement_field"))
        for e in edges
    }
    assert found == {
        ("sqs", "example-jobs", "aws_iam_role_policy", "resources"),
        ("sts", "example-caller", "data.aws_iam_policy_document", "principals"),
        ("dynamodb", "?", "data.aws_iam_policy_document", "resources"),
        ("dynamodb", "example-orders", "data.aws_iam_policy_document", "resources"),
    }
    assert all(e.extra["operation"] == "arn_reference" for e in edges)
    no_values(edges_of(ROLES), "111122223333", "amazonaws.com", "sts:AssumeRole", "ex-*", ":root")


def test_a_role_named_through_a_local_is_evaluated_and_an_unknown_one_is_not(
    tmp_path: Path,
) -> None:
    (tmp_path / ".git").mkdir()
    source = '''
locals {
  role_name = "example-${lower("TASK")}"
}
data "aws_iam_role" "task" {
  name = local.role_name
}
resource "aws_ecs_task_definition" "app" {
  family             = "example-app"
  task_role_arn      = "arn:aws:iam::${var.account_id}:role/${local.role_name}"
  execution_role_arn = var.nobody_sets_this
}
'''
    path = tmp_path / "unit" / "main.tf"
    path.parent.mkdir()
    path.write_text(source)
    edges = edges_of(source, path, tmp_path)
    assert refs(edges) == {
        ("sts", "example-task", "lookup", "data_lookup", ""),
        ("sts", "example-task", "reference", "task_role_arn", "aws_ecs_task_definition"),
    }
    assert all(e.extra["name_evaluated"] for e in edges)
