"""Names a Terraform file uses without declaring them, one group of resource types at a time.

Each fixture is a small file with neutral names (``example-app``, account ``111122223333``).
``refs`` gives every edge as ``(service, name, operation, reference, consumer type)``; a name
of ``?`` is a reference to a block that is not in the file, kept for the query-time join.
"""

from __future__ import annotations

import json
import time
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


# -- Load balancers, listeners and target groups ----------------------------------------------

BALANCERS = '''
data "aws_lb" "shared" {
  name = "example-shared-alb"
}
data "aws_lb_target_group" "blue" {
  name = "example-blue"
}
data "aws_lb" "tagged" {
  tags = { team = "example" }
}
resource "aws_lb" "own" {
  name = "example-own-alb"
}
resource "aws_lb_target_group" "app" {
  name = "example-app-tg"
  port = 8080
}
resource "aws_lb_listener" "https" {
  load_balancer_arn = data.aws_lb.shared.arn
  port              = 443
  protocol          = "HTTPS"
  certificate_arn   = "arn:aws:acm:us-east-1:111122223333:certificate/00000000-0000-0000"
  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.app.arn
  }
}
data "aws_lb_listener" "shared443" {
  load_balancer_arn = data.aws_lb.shared.arn
  port              = 443
}
resource "aws_lb_listener_rule" "api" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 10
  action {
    type             = "forward"
    target_group_arn = data.aws_lb_target_group.blue.arn
  }
  condition {
    host_header {
      values = ["api.example.com"]
    }
  }
  condition {
    path_pattern {
      values = ["/v1/*", "/health"]
    }
  }
}
resource "aws_lb_target_group_attachment" "fn" {
  target_group_arn = aws_lb_target_group.app.arn
  target_id        = aws_lambda_function.worker.arn
}
resource "aws_ecs_service" "svc" {
  name = "example-svc"
  load_balancer {
    target_group_arn = "GREEN_ARN"
    container_name   = "app"
    container_port   = 8080
  }
}
'''.replace(
    "GREEN_ARN",
    "arn:aws:elasticloadbalancing:us-east-1:111122223333"
    ":targetgroup/example-green/0123456789abcdef",
)

LB = "elasticloadbalancing"


def test_load_balancers_and_target_groups_are_looked_up_by_name_not_by_tag() -> None:
    edges = edges_of(BALANCERS)
    assert refs(edges, "lookup") == {
        (LB, "example-shared-alb", "lookup", "data_lookup", ""),
        (LB, "example-blue", "lookup", "data_lookup", ""),
    }
    kinds = {e.target.rsplit(":", 1)[-1]: e.extra["target_kind"] for e in edges}
    assert kinds["example-shared-alb"] == "load-balancer"
    assert kinds["example-blue"] == "target-group"


def test_a_listener_is_its_load_balancer_and_port_and_a_rule_keeps_its_routes() -> None:
    edges = edges_of(BALANCERS)
    listener = one(edges, "load_balancer_arn", "aws_lb_listener")
    assert listener.target == f"external:aws-{LB}:example-shared-alb"
    assert (listener.extra["port"], listener.extra["protocol"]) == (443, "HTTPS")
    looked_up = [e for e in edges if e.extra.get("terraform_type") == "data.aws_lb_listener"]
    assert [(e.target, e.extra["port"]) for e in looked_up] == [
        (f"external:aws-{LB}:example-shared-alb", 443),
    ]
    forward = one(edges, "target_group_arn", "aws_lb_listener")
    assert forward.target.endswith(":example-app-tg") and forward.extra["port"] == 443
    rule = one(edges, "target_group_arn", "aws_lb_listener_rule")
    assert rule.target.endswith(":example-blue")
    assert rule.extra["load_balancer"] == "example-shared-alb" and rule.extra["port"] == 443
    assert rule.extra["route_hosts"] == ["api.example.com"]
    assert rule.extra["route_paths"] == ["/v1/*", "/health"]


def test_a_target_group_attachment_names_the_group_and_the_block_it_targets() -> None:
    edges = edges_of(BALANCERS)
    attachment = one(edges, "target_group_arn", "aws_lb_target_group_attachment")
    assert attachment.extra["operation"] == "attach"
    assert attachment.target.endswith(":example-app-tg")
    assert attachment.extra["target_ref"] == "aws_lambda_function.worker"
    # A written target group ARN is reduced to its name; the certificate ARN is not kept.
    assert one(edges, "target_group_arn", "aws_ecs_service").target.endswith(":example-green")
    no_values(edges, "111122223333", "0123456789abcdef", "certificate/")


# -- Security groups --------------------------------------------------------------------------

SECURITY_GROUPS = '''
resource "aws_security_group" "app" {
  name   = "example-app-sg"
  vpc_id = "vpc-0123456789abcdef0"
}
data "aws_security_group" "shared" {
  name = "example-shared-sg"
}
data "aws_security_group" "by_tag" {
  tags = { Name = "example-tagged" }
}
data "aws_security_group" "by_filter" {
  filter {
    name   = "group-name"
    values = ["example-filtered"]
  }
}
resource "aws_vpc_security_group_ingress_rule" "from_shared" {
  security_group_id            = aws_security_group.app.id
  referenced_security_group_id = data.aws_security_group.shared.id
  from_port                    = 8080
  to_port                      = 8080
  ip_protocol                  = "tcp"
  cidr_ipv4                    = "10.0.0.0/16"
}
resource "aws_lambda_function" "worker" {
  function_name = "example-worker"
  vpc_config {
    subnet_ids         = ["subnet-0123456789abcdef0"]
    security_group_ids = [aws_security_group.app.id, "sg-0123456789abcdef0"]
  }
}
resource "aws_ecs_service" "svc" {
  name = "example-svc"
  network_configuration {
    security_groups = [data.aws_security_group.shared.id, data.aws_security_group.by_tag.id]
  }
}
resource "aws_db_instance" "db" {
  identifier             = "example-db"
  vpc_security_group_ids = [aws_security_group.other_file.id]
}
'''


def test_security_groups_join_by_name_through_block_references_only() -> None:
    edges = edges_of(SECURITY_GROUPS)
    assert refs(edges, "declare", "lookup", "reference") >= {
        ("ec2", "example-app-sg", "declare", "", ""),
        ("ec2", "example-shared-sg", "lookup", "data_lookup", ""),
        ("ec2", "example-app-sg", "reference", "security_group_id",
         "aws_vpc_security_group_ingress_rule"),
        ("ec2", "example-shared-sg", "reference", "referenced_security_group_id",
         "aws_vpc_security_group_ingress_rule"),
        ("ec2", "example-app-sg", "reference", "security_group_ids", "aws_lambda_function"),
        ("ec2", "example-shared-sg", "reference", "security_groups", "aws_ecs_service"),
        # Declared in another file of the unit: named by the join.
        ("ec2", "?", "reference", "vpc_security_group_ids", "aws_db_instance"),
    }
    groups = [e for e in edges if e.extra["service"] == "ec2"]
    assert len(groups) == 7
    # An sg- id, a lookup by tag and a lookup by filter name nothing.
    stored = json.dumps([[e.target, e.extra] for e in groups])
    for absent in ("sg-0123", "example-tagged", "example-filtered", "by_tag", "by_filter"):
        assert absent not in stored
    rule = one(edges, "security_group_id", "aws_vpc_security_group_ingress_rule")
    assert (rule.extra["from_port"], rule.extra["to_port"], rule.extra["ip_protocol"]) == (
        8080, 8080, "tcp",
    )
    no_values(edges, "10.0.0.0", "vpc-0123", "subnet-0123")


# -- Route 53 ---------------------------------------------------------------------------------

DNS = '''
data "aws_route53_zone" "main" {
  name         = "example.com"
  private_zone = false
}
data "aws_route53_zone" "by_id" {
  zone_id = "Z0123456789ABCDEFGHIJ"
}
resource "aws_route53_zone" "internal" {
  name = "internal.example.com"
}
resource "aws_route53_record" "api" {
  zone_id = data.aws_route53_zone.main.zone_id
  name    = "api.example.com"
  type    = "A"
  alias {
    name                   = aws_lb.own.dns_name
    zone_id                = aws_lb.own.zone_id
    evaluate_target_health = true
  }
}
resource "aws_route53_record" "db" {
  zone_id = aws_route53_zone.internal.zone_id
  name    = "db.internal.example.com"
  type    = "CNAME"
  ttl     = 300
  records = ["example-db.cluster-abc.us-east-1.rds.amazonaws.com"]
}
resource "aws_route53_record" "pinned" {
  zone_id = "Z0123456789ABCDEFGHIJ"
  name    = "${var.host}.example.com"
  type    = "A"
  records = ["10.0.0.10"]
}
'''


def test_route53_records_and_zones_join_by_their_written_names() -> None:
    edges = [e for e in edges_of(DNS) if e.extra["service"] == "route53"]
    assert refs(edges) == {
        ("route53", "internal.example.com", "declare", "", ""),
        ("route53", "api.example.com", "declare", "", ""),
        ("route53", "db.internal.example.com", "declare", "", ""),
        ("route53", "example.com", "lookup", "data_lookup", ""),
        ("route53", "example.com", "reference", "zone_id", "aws_route53_record"),
        ("route53", "internal.example.com", "reference", "zone_id", "aws_route53_record"),
    }
    kinds = {(e.target.rsplit(":", 1)[-1], e.extra["target_kind"]) for e in edges}
    assert ("api.example.com", "record") in kinds and ("example.com", "hosted-zone") in kinds
    # A zone id is not a name, a lookup by id names nothing, a computed record name is not
    # guessed, and what a record points at is never kept.
    no_values(edges_of(DNS), "Z0123456789", "var.host", "rds.amazonaws.com", "10.0.0.10")


# -- Service discovery ------------------------------------------------------------------------

DISCOVERY = '''
data "aws_service_discovery_dns_namespace" "internal" {
  name = "example.internal"
  type = "DNS_PRIVATE"
}
resource "aws_service_discovery_private_dns_namespace" "own" {
  name = "own.internal"
  vpc  = "vpc-0123456789abcdef0"
}
resource "aws_service_discovery_service" "orders" {
  name = "orders"
  dns_config {
    namespace_id = data.aws_service_discovery_dns_namespace.internal.id
    dns_records {
      ttl  = 10
      type = "A"
    }
  }
}
resource "aws_service_discovery_service" "billing" {
  name         = "billing"
  namespace_id = aws_service_discovery_private_dns_namespace.own.id
}
resource "aws_service_discovery_service" "elsewhere" {
  name         = "elsewhere"
  namespace_id = aws_service_discovery_private_dns_namespace.other_file.id
}
resource "aws_service_discovery_service" "pinned" {
  name         = "pinned"
  namespace_id = "ns-0123456789abcdef"
}
'''


def test_a_discovery_service_is_keyed_by_its_name_and_its_namespace() -> None:
    edges = [e for e in edges_of(DISCOVERY) if e.extra["service"] == "servicediscovery"]
    consumer = "aws_service_discovery_service"
    assert refs(edges) == {
        ("servicediscovery", "own.internal", "declare", "", ""),
        ("servicediscovery", "example.internal", "lookup", "data_lookup", ""),
        ("servicediscovery", "example.internal", "reference", "namespace_id", consumer),
        ("servicediscovery", "own.internal", "reference", "namespace_id", consumer),
        ("servicediscovery", "?", "reference", "namespace_id", consumer),
        ("servicediscovery", "orders.example.internal", "declare", "", ""),
        ("servicediscovery", "billing.own.internal", "declare", "", ""),
    }
    orders = next(e for e in edges if e.target.endswith(":orders.example.internal"))
    assert orders.extra["target_kind"] == "discovery-service"
    assert orders.extra["namespace"] == "example.internal"
    # A service whose namespace is not named in the file has no key, so no edge of its own.
    no_values(edges, "elsewhere", "pinned", "ns-0123", "vpc-0123")


# -- Log groups and alarms --------------------------------------------------------------------

MONITORING = '''
resource "aws_cloudwatch_log_group" "app" {
  name              = "/example/app"
  retention_in_days = 30
}
data "aws_cloudwatch_log_group" "shared" {
  name = "/example/shared"
}
resource "aws_cloudwatch_log_subscription_filter" "ship" {
  name            = "example-ship"
  log_group_name  = aws_cloudwatch_log_group.app.name
  filter_pattern  = ""
  destination_arn = "arn:aws:lambda:us-east-1:111122223333:function:example-shipper"
}
resource "aws_cloudwatch_metric_alarm" "backlog" {
  alarm_name          = "example-backlog"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  comparison_operator = "GreaterThanThreshold"
  threshold           = 100
  dimensions = {
    QueueName = "example-jobs"
  }
  alarm_actions = ["arn:aws:sns:us-east-1:111122223333:example-alerts", aws_sns_topic.pager.arn]
  ok_actions    = [aws_sns_topic.elsewhere.arn]
}
resource "aws_sns_topic" "pager" {
  name = "example-pager"
}
resource "aws_cloudwatch_metric_alarm" "errors" {
  alarm_name = "example-errors"
  namespace  = "AWS/Lambda"
  dimensions = {
    FunctionName = aws_lambda_function.worker.function_name
    Resource     = "example-worker:live"
  }
  alarm_actions = ["arn:aws:automate:us-east-1:ec2:stop"]
}
resource "aws_cloudwatch_metric_alarm" "custom" {
  alarm_name = "example-custom"
  namespace  = "Example/App"
  dimensions = {
    QueueName = "example-not-a-queue"
  }
}
'''


def test_log_groups_join_by_name() -> None:
    edges = [e for e in edges_of(MONITORING) if e.extra["service"] == "logs"]
    assert refs(edges) == {
        ("logs", "/example/app", "declare", "", ""),
        ("logs", "/example/shared", "lookup", "data_lookup", ""),
        ("logs", "/example/app", "reference", "log_group_name",
         "aws_cloudwatch_log_subscription_filter"),
    }


def test_an_alarm_names_what_its_dimensions_watch_and_the_topics_it_notifies() -> None:
    edges = edges_of(MONITORING)
    alarm = "aws_cloudwatch_metric_alarm"
    assert refs(edges, "declare") >= {
        ("cloudwatch", "example-backlog", "declare", "", ""),
        ("cloudwatch", "example-errors", "declare", "", ""),
    }
    assert {r for r in refs(edges, "reference") if r[4] == alarm} == {
        ("sqs", "example-jobs", "reference", "dimensions", alarm),
        ("lambda", "?", "reference", "dimensions", alarm),
        ("sns", "example-alerts", "reference", "alarm_actions", alarm),
        ("sns", "example-pager", "reference", "alarm_actions", alarm),
        ("sns", "?", "reference", "ok_actions", alarm),
    }
    watched = [e for e in edges if e.extra.get("reference") == "dimensions"]
    assert {e.extra["dimension"] for e in watched} == {"QueueName", "FunctionName"}
    # A dimension of a namespace that is not AWS's, an alias qualifier and an action that is
    # not a topic name nothing.
    no_values(edges, "example-not-a-queue", "example-worker:live", "automate", "111122223333")


# -- Batch ------------------------------------------------------------------------------------

BATCH = '''
resource "aws_batch_compute_environment" "spot" {
  name = "example-spot"
  type = "MANAGED"
}
data "aws_batch_compute_environment" "shared" {
  name = "example-shared-ce"
}
data "aws_batch_job_queue" "shared" {
  name = "example-shared-queue"
}
resource "aws_batch_job_queue" "jobs" {
  name     = "example-jobs"
  state    = "ENABLED"
  priority = 1
  compute_environment_order {
    order               = 1
    compute_environment = aws_batch_compute_environment.spot.arn
  }
  compute_environment_order {
    order               = 2
    compute_environment = data.aws_batch_compute_environment.shared.arn
  }
}
resource "aws_batch_job_queue" "legacy" {
  name                 = "example-legacy"
  compute_environments = ["arn:aws:batch:us-east-1:111122223333:compute-environment/example-od"]
}
resource "aws_cloudwatch_event_target" "nightly" {
  rule     = "example-nightly"
  arn      = data.aws_batch_job_queue.shared.arn
  role_arn = "arn:aws:iam::111122223333:role/example-events"
  batch_target {
    job_definition = "example-job"
    job_name       = "example-nightly"
  }
}
data "aws_iam_policy_document" "submit" {
  statement {
    actions   = ["batch:SubmitJob"]
    resources = ["arn:aws:batch:us-east-1:111122223333:job-queue/example-jobs"]
  }
}
'''


def test_batch_job_queues_and_compute_environments_join_by_name() -> None:
    edges = [e for e in edges_of(BATCH) if e.extra["service"] == "batch"]
    queue = "aws_batch_job_queue"
    assert refs(edges) == {
        ("batch", "example-spot", "declare", "", ""),
        ("batch", "example-jobs", "declare", "", ""),
        ("batch", "example-legacy", "declare", "", ""),
        ("batch", "example-shared-ce", "lookup", "data_lookup", ""),
        ("batch", "example-shared-queue", "lookup", "data_lookup", ""),
        ("batch", "example-spot", "reference", "compute_environment", queue),
        ("batch", "example-shared-ce", "reference", "compute_environment", queue),
        ("batch", "example-od", "reference", "compute_environments", queue),
        ("batch", "example-jobs", "arn_reference", "policy_document",
         "data.aws_iam_policy_document"),
    }
    kinds = {e.target.rsplit(":", 1)[-1]: e.extra["target_kind"] for e in edges}
    assert kinds["example-spot"] == "compute-environment" and kinds["example-jobs"] == "job-queue"


# -- API Gateway REST APIs --------------------------------------------------------------------

REST_API = '''
resource "aws_api_gateway_rest_api" "public" {
  name = "example-public-api"
}
resource "aws_api_gateway_resource" "orders" {
  rest_api_id = aws_api_gateway_rest_api.public.id
  parent_id   = aws_api_gateway_rest_api.public.root_resource_id
  path_part   = "orders"
}
resource "aws_api_gateway_resource" "order" {
  rest_api_id = aws_api_gateway_rest_api.public.id
  parent_id   = aws_api_gateway_resource.orders.id
  path_part   = "{id}"
}
resource "aws_api_gateway_method" "get_order" {
  rest_api_id   = aws_api_gateway_rest_api.public.id
  resource_id   = aws_api_gateway_resource.order.id
  http_method   = "GET"
  authorization = "NONE"
}
resource "aws_api_gateway_method_response" "ok" {
  rest_api_id = aws_api_gateway_rest_api.public.id
  resource_id = aws_api_gateway_resource.order.id
  http_method = aws_api_gateway_method.get_order.http_method
  status_code = "200"
}
resource "aws_api_gateway_integration" "get_order" {
  rest_api_id             = aws_api_gateway_rest_api.public.id
  resource_id             = aws_api_gateway_resource.order.id
  http_method             = aws_api_gateway_method.get_order.http_method
  integration_http_method = "POST"
  type                    = "AWS_PROXY"
  uri                     = aws_lambda_function.orders.invoke_arn
}
resource "aws_lambda_function" "orders" {
  function_name = "example-orders"
}
resource "aws_api_gateway_deployment" "current" {
  rest_api_id = aws_api_gateway_rest_api.public.id
}
resource "aws_api_gateway_stage" "live" {
  rest_api_id   = aws_api_gateway_rest_api.public.id
  deployment_id = aws_api_gateway_deployment.current.id
  stage_name    = "live"
}
data "aws_api_gateway_rest_api" "partner" {
  name = "example-partner-api"
}
resource "aws_api_gateway_resource" "hook" {
  rest_api_id = data.aws_api_gateway_rest_api.partner.id
  parent_id   = data.aws_api_gateway_rest_api.partner.root_resource_id
  path_part   = "hook"
}
resource "aws_api_gateway_stage" "pinned" {
  rest_api_id   = "abcdef1234"
  deployment_id = "dep123"
  stage_name    = "pinned"
}
'''


def test_rest_api_parts_are_edges_on_the_api_with_their_path_verb_and_stage() -> None:
    edges = [e for e in edges_of(REST_API) if e.extra["service"] == "apigateway"]
    assert refs(edges, "declare", "lookup") == {
        ("apigateway", "example-public-api", "declare", "", ""),
        ("apigateway", "example-partner-api", "lookup", "data_lookup", ""),
    }
    parts = {
        (e.extra["consumer_type"].replace("aws_api_gateway_", ""), e.target.rsplit(":", 1)[-1],
         e.extra.get("route_path"), e.extra.get("http_method"), e.extra.get("status_code"),
         e.extra.get("stage"))
        for e in edges if e.extra["operation"] == "reference"
    }
    public, partner = "example-public-api", "example-partner-api"
    assert parts == {
        ("resource", public, "/orders", None, None, None),
        ("resource", public, "/orders/{id}", None, None, None),
        ("method", public, "/orders/{id}", "GET", None, None),
        ("method_response", public, "/orders/{id}", "GET", 200, None),
        ("integration", public, "/orders/{id}", "GET", None, None),
        ("deployment", public, None, None, None, None),
        ("stage", public, None, None, None, "live"),
        ("resource", partner, "/hook", None, None, None),
    }
    # An API given by id is not named, so its stage has no edge.
    no_values(edges, "abcdef1234", "pinned", "dep123")


# -- IAM instance profiles, groups and users --------------------------------------------------

IDENTITIES = '''
resource "aws_iam_instance_profile" "app" {
  name = "example-app-profile"
  role = aws_iam_role.app.name
}
resource "aws_iam_role" "app" {
  name = "example-app-role"
}
data "aws_iam_instance_profile" "shared" {
  name = "example-shared-profile"
}
resource "aws_instance" "box" {
  ami                  = "ami-0123456789abcdef0"
  iam_instance_profile = aws_iam_instance_profile.app.name
}
resource "aws_launch_template" "fleet" {
  name = "example-fleet"
  iam_instance_profile {
    arn = data.aws_iam_instance_profile.shared.arn
  }
}
resource "aws_iam_group" "devs" {
  name = "example-developers"
}
data "aws_iam_group" "admins" {
  group_name = "example-admins"
}
resource "aws_iam_user" "ci" {
  name = "example-ci"
}
resource "aws_iam_user_group_membership" "ci" {
  user   = aws_iam_user.ci.name
  groups = [aws_iam_group.devs.name, "example-readers"]
}
resource "aws_iam_group_membership" "all_devs" {
  name  = "example-all-devs"
  group = aws_iam_group.devs.name
  users = ["example-alice", aws_iam_user.ci.name]
}
resource "aws_iam_group_policy_attachment" "devs" {
  group      = data.aws_iam_group.admins.group_name
  policy_arn = "arn:aws:iam::111122223333:policy/ExampleReadOnlyPolicy"
}
data "aws_iam_policy_document" "trust" {
  statement {
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::111122223333:user/example-ci"]
    }
  }
}
'''


def test_instance_profiles_groups_and_users_join_by_name() -> None:
    kinds = ("instance-profile", "group", "user")
    edges = [e for e in edges_of(IDENTITIES) if e.extra["target_kind"] in kinds]
    assert all(e.extra["service"] == "iam" for e in edges)
    found = {
        (e.extra["target_kind"], e.target.rsplit(":", 1)[-1], e.extra["operation"],
         e.extra.get("reference", ""), e.extra.get("consumer_type", ""),
         e.extra.get("exclusive", False))
        for e in edges
    }
    assert found == {
        ("instance-profile", "example-app-profile", "declare", "", "", False),
        ("group", "example-developers", "declare", "", "", False),
        ("user", "example-ci", "declare", "", "", False),
        ("instance-profile", "example-shared-profile", "lookup", "data_lookup", "", False),
        ("group", "example-admins", "lookup", "data_lookup", "", False),
        ("instance-profile", "example-app-profile", "reference", "iam_instance_profile",
         "aws_instance", False),
        ("user", "example-ci", "attach", "user", "aws_iam_user_group_membership", False),
        ("group", "example-developers", "attach", "groups", "aws_iam_user_group_membership",
         False),
        ("group", "example-readers", "attach", "groups", "aws_iam_user_group_membership", False),
        # A group membership owns the whole member list of its group.
        ("group", "example-developers", "attach", "group", "aws_iam_group_membership", True),
        ("user", "example-alice", "attach", "users", "aws_iam_group_membership", True),
        ("user", "example-ci", "attach", "users", "aws_iam_group_membership", True),
        ("group", "example-admins", "reference", "group", "aws_iam_group_policy_attachment",
         False),
        ("user", "example-ci", "arn_reference", "policy_document",
         "data.aws_iam_policy_document", False),
    }


# -- KMS --------------------------------------------------------------------------------------

KEYS = '''
resource "aws_kms_key" "data" {
  description = "example data key"
}
resource "aws_kms_alias" "data" {
  name          = "alias/example-data"
  target_key_id = aws_kms_key.data.key_id
}
data "aws_kms_alias" "shared" {
  name = "alias/example-shared"
}
data "aws_kms_key" "by_alias" {
  key_id = "alias/example-logs"
}
data "aws_kms_key" "by_id" {
  key_id = "1234abcd-12ab-34cd-56ef-1234567890ab"
}
resource "aws_sqs_queue" "jobs" {
  name              = "example-jobs"
  kms_master_key_id = "alias/example-data"
}
resource "aws_cloudwatch_log_group" "app" {
  name       = "/example/app"
  kms_key_id = data.aws_kms_key.by_alias.arn
}
resource "aws_sns_topic" "alerts" {
  name              = "example-alerts"
  kms_master_key_id = data.aws_kms_alias.shared.name
}
resource "aws_ebs_volume" "disk" {
  availability_zone = "us-east-1a"
  kms_key_id        = aws_kms_key.data.arn
}
resource "aws_dynamodb_table" "orders" {
  name = "example-orders"
  server_side_encryption {
    enabled     = true
    kms_key_arn = "arn:aws:kms:us-east-1:111122223333:key/1234abcd-12ab-34cd-56ef-1234567890ab"
  }
}
data "aws_iam_policy_document" "use_key" {
  statement {
    actions   = ["kms:Decrypt"]
    resources = ["arn:aws:kms:us-east-1:111122223333:alias/example-data", "*"]
    condition {
      test     = "StringEquals"
      variable = "kms:RequestAlias"
      values   = ["alias/example-shared"]
    }
  }
}
'''


def test_a_kms_key_is_known_by_its_alias_and_never_by_its_id() -> None:
    edges = [e for e in edges_of(KEYS) if e.extra["service"] == "kms"]
    document = "data.aws_iam_policy_document"
    assert refs(edges) == {
        ("kms", "alias/example-data", "declare", "", ""),
        ("kms", "alias/example-shared", "lookup", "data_lookup", ""),
        ("kms", "alias/example-logs", "lookup", "data_lookup", ""),
        ("kms", "alias/example-data", "reference", "kms_master_key_id", "aws_sqs_queue"),
        ("kms", "alias/example-logs", "reference", "kms_key_id", "aws_cloudwatch_log_group"),
        ("kms", "alias/example-shared", "reference", "kms_master_key_id", "aws_sns_topic"),
        ("kms", "alias/example-data", "arn_reference", "policy_document", document),
        ("kms", "alias/example-shared", "arn_reference", "policy_document", document),
    }
    fields = {
        e.target.rsplit(":", 1)[-1]: e.extra["statement_field"]
        for e in edges if e.extra.get("reference") == "policy_document"
    }
    assert fields == {"alias/example-data": "resources", "alias/example-shared": "condition"}
    # aws_kms_key has no name: it is not declared, and a key id or key ARN names nothing.
    assert all(e.extra["target_kind"] == "alias" for e in edges)
    no_values(edges_of(KEYS), "1234abcd", "111122223333", "example data key")


# -- Types declared by name only --------------------------------------------------------------

NAMED_ONLY = '''
resource "aws_wafv2_web_acl" "edge" {
  name  = "example-edge-acl"
  scope = "REGIONAL"
}
resource "aws_wafv2_ip_set" "office" {
  name               = "example-office"
  scope              = "REGIONAL"
  ip_address_version = "IPV4"
  addresses          = ["192.0.2.0/24"]
}
resource "aws_athena_workgroup" "reports" {
  name = "example-reports"
}
resource "aws_emr_security_configuration" "tls" {
  name          = "example-tls"
  configuration = "{}"
}
resource "aws_acm_certificate" "site" {
  domain_name       = "www.example.com"
  validation_method = "DNS"
}
resource "aws_vpc_endpoint" "s3" {
  vpc_id       = "vpc-0123456789abcdef0"
  service_name = "com.amazonaws.us-east-1.s3"
}
resource "aws_wafv2_web_acl" "computed" {
  name  = "${var.prefix}-acl"
  scope = "REGIONAL"
}
'''


def test_types_with_a_name_are_declared_and_types_without_one_are_skipped() -> None:
    edges = edges_of(NAMED_ONLY)
    found = {
        (e.extra["service"], e.extra["target_kind"], e.target.rsplit(":", 1)[-1],
         e.extra["operation"])
        for e in edges
    }
    assert found == {
        ("wafv2", "web-acl", "example-edge-acl", "declare"),
        ("wafv2", "ip-set", "example-office", "declare"),
        ("athena", "workgroup", "example-reports", "declare"),
        ("emr", "security-configuration", "example-tls", "declare"),
    }
    # A certificate and a VPC endpoint have no name of their own; an address is never kept.
    no_values(edges, "www.example.com", "com.amazonaws", "192.0.2.0", "var.prefix")


def test_a_name_built_from_a_local_is_evaluated_for_the_new_types(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    source = '''
locals {
  stem = "example-${lower("APP")}"
}
resource "aws_security_group" "app" {
  name = "${local.stem}-sg"
}
resource "aws_cloudwatch_log_group" "app" {
  name = "/example/${local.stem}"
}
resource "aws_wafv2_web_acl" "nobody" {
  name  = var.nobody_sets_this
  scope = "REGIONAL"
}
'''
    path = tmp_path / "unit" / "main.tf"
    path.parent.mkdir()
    path.write_text(source)
    edges = edges_of(source, path, tmp_path)
    assert refs(edges) == {
        ("ec2", "example-app-sg", "declare", "", ""),
        ("logs", "/example/example-app", "declare", "", ""),
    }
    assert all(e.extra["name_evaluated"] for e in edges)


# -- Long lines -------------------------------------------------------------------------------


def test_a_long_run_of_blanks_in_a_value_does_not_stall_the_parse() -> None:
    """A value line padded with thousands of blanks is read in linear time.

    The line readers once used a lazy group followed by blank-matching groups, which
    backtracked cubically on such a line: a 2,000-blank dimension took about nine seconds, and
    this whole file, with its thirty-thousand-blank attribute lines, took about ten.
    """
    pad = " " * 900  # two padded lines still fit the 2,000-character dimensions body
    source = (
        'resource "aws_cloudwatch_metric_alarm" "padded" {\n'
        '  alarm_name = "example-padded"\n'
        '  namespace  = "AWS/SQS"\n'
        "  dimensions = {\n"
        f'    QueueName = "example-jobs"{pad},\n'
        f"    FunctionName = broken{pad}value\n"
        "  }\n"
        "}\n"
        'resource "aws_service_discovery_service" "padded" {\n'
        '  name = "orders"\n'
        f'  namespace_id = aws_service_discovery_private_dns_namespace.own.id{" " * 30000}x\n'
        "}\n"
        'resource "aws_service_discovery_service" "commented" {\n'
        '  name = "billing"\n'
        f'  namespace_id = "ns-0123456789abcdef"{" " * 30000}# a comment\n'
        "}\n"
    )
    started = time.perf_counter()
    edges = edges_of(source)
    assert time.perf_counter() - started < 5.0
    # The well-formed padded dimension still names its queue.
    alarm = "aws_cloudwatch_metric_alarm"
    assert ("sqs", "example-jobs", "reference", "dimensions", alarm) in refs(edges)
