"""Names a Terraform file uses without declaring them: lookups, attachments and ARN strings.

``aws_terraform_wiring`` records what a file *declares* (``declare`` edges). Another unit reaches
the same resource by name or ARN, never by an import or a call, so nothing in the graph joined
the two. This module writes an edge to the same ``external:aws-<service>:<name>`` target for
each place a file names such a resource (names that are written out, never a value, no
expression is run). Three tables say where to look:

* ``DATA_LOOKUPS``: a ``data`` block that looks a resource up by name or ARN (operation
  ``lookup``, ``reference`` ``data_lookup``);
* ``RULES``: an attribute of a ``resource`` block that names one, such as ``policy_arn`` of
  ``aws_iam_role_policy_attachment`` (operation ``attach``) or ``managed_policy_arns`` of
  ``aws_iam_role``. ``reference`` is the attribute, ``consumer_type`` the resource type;
* a policy document (``data "aws_iam_policy_document"``, or the body of an IAM policy, role or
  inline policy): each ARN or block ``.arn`` its ``resources`` and ``principals`` name
  (operation ``arn_reference``, ``reference`` ``policy_document``, ``statement_field``). A
  wildcard is not a name and a service principal is not an ARN, so neither gives an edge;
* ``LOOSE_ARNS``: any other quoted ARN of the kind (operation ``arn_reference``, ``reference``
  ``arn_string``).

A load balancer listener (``aws_lb_listener``, ``aws_alb_listener``, resource or ``data``) is an
edge on its load balancer with its ``port`` (and ``protocol``): the two together identify it. A
listener rule is an edge on the target group it forwards to, with the ``host_header`` and
``path_pattern`` values as ``route_hosts`` and ``route_paths`` and, when the listener is in the
same file, its ``load_balancer`` and ``port``. A target group attachment keeps the block its
target is (``target_ref``), never an instance id or an address.

A security group is named only through a reference to its block (``aws_security_group.x.id``
or a ``data`` lookup by ``name``): an ``sg-`` id is not a name, and a lookup by tag or filter
names nothing. A security group rule keeps its ports and protocol, never an address range.

An ``aws_service_discovery_service`` is declared as ``<name>.<namespace name>`` when its
``namespace_id`` points at a namespace named in the same file.

An ``aws_cloudwatch_metric_alarm`` names what it watches through its ``dimensions`` (the
resource a dimension of a known AWS metric namespace names, ``DIMENSIONS``) and the SNS topics
of its ``alarm_actions``, ``ok_actions`` and ``insufficient_data_actions``.

A REST API (``aws_api_gateway_rest_api``) is declared by ``name``; each resource, method,
method response, integration, deployment and stage is an edge on it through ``rest_api_id``,
with the ``route_path`` built from the ``path_part`` chain written in the file, the
``http_method``, the ``status_code`` and the ``stage`` name.

A KMS key has no name, so ``aws_kms_key`` is not declared: the key is known by its alias.
``aws_kms_alias`` is declared as ``alias/<name>``, and an ``alias/<name>`` string in a
``kms_key_id`` style attribute, a ``data "aws_kms_key"`` lookup or a policy document names it.

A ``kafka_topic`` (Kafka provider) with a written ``name`` is a ``declare`` edge to
``kafka:<name>``, the node the Kafka listener and producer edges of application code point at.

``exclusive`` is set for an attachment that detaches every policy it does not list:
``aws_iam_policy_attachment`` (it owns every attachment of the policy), ``managed_policy_arns``
and the ``aws_iam_*_policy_attachments_exclusive`` resources.

The account id and region of an ARN are ignored and may be interpolations; a path before an IAM
name is dropped. An AWS managed policy (account ``aws``) is not one a repository declares, so
it gets no edge. A reference to a block (``aws_iam_policy.<label>.arn``,
``data.aws_iam_policy.<label>.arn``) is named from this file when it holds the block, and
otherwise kept as ``source_ref`` for the query-time join (``terraform_name_links``, and
``aws_sdk_links`` for a resource) to name from the same directory. Any other expression is
left to ``terraform_names``, which writes an edge only when the name can be proven.
"""

from __future__ import annotations

import bisect
import functools
import re
from typing import Any, Callable, NamedTuple, Optional

from .aws_terraform_wiring import DATA_STORES, DECLARED, IDENTITY_TYPES, NAMED_TYPES
from .infra_references import reduce_arn

LOOKUP = "lookup"
ATTACH = "attach"
REFERENCE = "reference"
ARN_REFERENCE = "arn_reference"
#: Operations of the edges this module writes (``declare`` is ``aws_terraform_wiring``'s).
REF_OPS = frozenset({LOOKUP, ATTACH, REFERENCE, ARN_REFERENCE})

Target = tuple[str, str]
POLICY: Target = ("iam", "policy")
ROLE: Target = ("sts", "role")
LOAD_BALANCER: Target = ("elasticloadbalancing", "load-balancer")
TARGET_GROUP: Target = ("elasticloadbalancing", "target-group")
SECURITY_GROUP: Target = ("ec2", "security-group")
HOSTED_ZONE: Target = ("route53", "hosted-zone")
#: A KMS key has no name of its own: it is known by its alias, written ``alias/<name>``.
KMS_ALIAS: Target = ("kms", "alias")
INSTANCE_PROFILE: Target = ("iam", "instance-profile")
IAM_GROUP: Target = ("iam", "group")
IAM_USER: Target = ("iam", "user")
REST_API: Target = ("apigateway", "api")
JOB_QUEUE: Target = ("batch", "job-queue")
COMPUTE_ENVIRONMENT: Target = ("batch", "compute-environment")
LOG_GROUP: Target = ("logs", "log-group")
SNS_TOPIC: Target = ("sns", "topic")
NAMESPACE: Target = ("servicediscovery", "namespace")
DISCOVERY_SERVICE: Target = ("servicediscovery", "discovery-service")

#: Terraform type -> ``(service, kind, name attribute)`` of every block that declares a name.
DECLARABLE: dict[str, tuple[str, str, str]] = {
    **DECLARED, **DATA_STORES, **IDENTITY_TYPES, **NAMED_TYPES,
    "aws_s3_bucket": ("s3", "bucket", "bucket"),
}
#: ``data`` type -> ``(target, attributes that name it)``. ``arn`` takes an ARN, any other a name.
DATA_LOOKUPS: dict[str, tuple[Target, tuple[str, ...]]] = {
    "aws_iam_policy": (POLICY, ("name", "arn")),
    "aws_iam_role": (ROLE, ("name",)),
    "aws_lb": (LOAD_BALANCER, ("name", "arn")),
    "aws_alb": (LOAD_BALANCER, ("name", "arn")),
    "aws_lb_target_group": (TARGET_GROUP, ("name", "arn")),
    "aws_alb_target_group": (TARGET_GROUP, ("name", "arn")),
    "aws_security_group": (SECURITY_GROUP, ("name",)),
    "aws_route53_zone": (HOSTED_ZONE, ("name",)),
    "aws_service_discovery_dns_namespace": (NAMESPACE, ("name",)),
    "aws_service_discovery_http_namespace": (NAMESPACE, ("name",)),
    "aws_cloudwatch_log_group": (LOG_GROUP, ("name",)),
    "aws_batch_job_queue": (JOB_QUEUE, ("name",)),
    "aws_batch_compute_environment": (COMPUTE_ENVIRONMENT, ("name", "compute_environment_name")),
    "aws_api_gateway_rest_api": (REST_API, ("name",)),
    "aws_iam_instance_profile": (INSTANCE_PROFILE, ("name",)),
    "aws_iam_group": (IAM_GROUP, ("group_name",)),
    "aws_iam_user": (IAM_USER, ("user_name",)),
    "aws_kms_alias": (KMS_ALIAS, ("name",)),
    "aws_kms_key": (KMS_ALIAS, ("key_id",)),
}


class Rule(NamedTuple):
    """What one attribute of a resource names."""

    target: Target
    operation: str = REFERENCE
    #: A quoted string that is not an ARN is the name itself.
    plain: bool = False
    exclusive: bool = False


#: ``(resource type, attribute)`` -> rule. The type ``*`` is any ``aws_`` resource; a rule for
#: the exact type wins.
RULES: dict[tuple[str, str], Rule] = {
    ("aws_iam_role_policy_attachment", "policy_arn"): Rule(POLICY, ATTACH),
    ("aws_iam_user_policy_attachment", "policy_arn"): Rule(POLICY, ATTACH),
    ("aws_iam_group_policy_attachment", "policy_arn"): Rule(POLICY, ATTACH),
    ("aws_iam_policy_attachment", "policy_arn"): Rule(POLICY, ATTACH, exclusive=True),
    ("aws_iam_role", "managed_policy_arns"): Rule(POLICY, ATTACH, exclusive=True),
    ("aws_iam_role", "exclusive_managed_policy_arns"): Rule(POLICY, ATTACH, exclusive=True),
    ("aws_iam_role_policy_attachments_exclusive", "policy_arns"):
        Rule(POLICY, ATTACH, exclusive=True),
    ("aws_iam_user_policy_attachments_exclusive", "policy_arns"):
        Rule(POLICY, ATTACH, exclusive=True),
    ("aws_iam_group_policy_attachments_exclusive", "policy_arns"):
        Rule(POLICY, ATTACH, exclusive=True),
    # The role a task, function, state machine, event target ... runs as.
    ("*", "task_role_arn"): Rule(ROLE),
    ("*", "execution_role_arn"): Rule(ROLE),
    ("*", "role_arn"): Rule(ROLE),
    ("*", "role"): Rule(ROLE, plain=True),
    # A listener names its load balancer; a listener, a rule, a service or a scaling group
    # names the target group it forwards to; an attachment puts a target in one.
    ("*", "load_balancer_arn"): Rule(LOAD_BALANCER),
    ("*", "target_group_arn"): Rule(TARGET_GROUP),
    ("*", "target_group_arns"): Rule(TARGET_GROUP),
    ("*", "lb_target_group_arn"): Rule(TARGET_GROUP),
    ("aws_lb_target_group_attachment", "target_group_arn"): Rule(TARGET_GROUP, ATTACH),
    ("aws_alb_target_group_attachment", "target_group_arn"): Rule(TARGET_GROUP, ATTACH),
    # Where a security group is used. Only a reference to a block is read: an ``sg-`` id is
    # not a name, and a lookup by tag or filter names nothing.
    ("*", "vpc_security_group_ids"): Rule(SECURITY_GROUP),
    ("*", "security_groups"): Rule(SECURITY_GROUP),
    ("*", "security_group_ids"): Rule(SECURITY_GROUP),
    ("*", "security_group_id"): Rule(SECURITY_GROUP),
    ("*", "referenced_security_group_id"): Rule(SECURITY_GROUP),
    ("*", "source_security_group_id"): Rule(SECURITY_GROUP),
    # The hosted zone a record (or a certificate validation, a namespace ...) is created in.
    # The ``zone_id`` of a load balancer is not a block of this kind, so it gives no edge.
    ("*", "zone_id"): Rule(HOSTED_ZONE),
    ("*", "hosted_zone_id"): Rule(HOSTED_ZONE),
    # The Cloud Map namespace a discovery service registers in.
    ("*", "namespace_id"): Rule(NAMESPACE),
    # A log group by name, and the SNS topics an alarm notifies.
    ("*", "log_group_name"): Rule(LOG_GROUP, plain=True),
    ("*", "log_group_arn"): Rule(LOG_GROUP),
    ("*", "alarm_actions"): Rule(SNS_TOPIC),
    ("*", "ok_actions"): Rule(SNS_TOPIC),
    ("*", "insufficient_data_actions"): Rule(SNS_TOPIC),
    # The compute environments a Batch job queue runs on, and what submits to a queue.
    ("aws_batch_job_queue", "compute_environments"): Rule(COMPUTE_ENVIRONMENT),
    ("aws_batch_job_queue", "compute_environment"): Rule(COMPUTE_ENVIRONMENT),
    ("*", "job_queue"): Rule(JOB_QUEUE, plain=True),
    ("*", "job_queue_arn"): Rule(JOB_QUEUE),
    # The REST API a resource, method, method response, integration, deployment or stage is
    # part of; ``block_extra`` adds the path, the verb and the stage.
    ("*", "rest_api_id"): Rule(REST_API),
    ("aws_api_gateway_base_path_mapping", "api_id"): Rule(REST_API),
    # Instance profiles, and who is in which IAM group. ``aws_iam_group_membership`` owns the
    # whole member list of its group, so it is exclusive; ``aws_iam_user_group_membership`` is not.
    ("*", "iam_instance_profile"): Rule(INSTANCE_PROFILE, plain=True),
    ("*", "iam_instance_profile_arn"): Rule(INSTANCE_PROFILE),
    ("*", "instance_profile"): Rule(INSTANCE_PROFILE, plain=True),
    ("aws_iam_user_group_membership", "user"): Rule(IAM_USER, ATTACH, plain=True),
    ("aws_iam_user_group_membership", "groups"): Rule(IAM_GROUP, ATTACH, plain=True),
    ("aws_iam_group_membership", "group"): Rule(IAM_GROUP, ATTACH, plain=True, exclusive=True),
    ("aws_iam_group_membership", "users"): Rule(IAM_USER, ATTACH, plain=True, exclusive=True),
    ("aws_iam_group_policy_attachment", "group"): Rule(IAM_GROUP, plain=True),
    ("aws_iam_group_policy", "group"): Rule(IAM_GROUP, plain=True),
    ("aws_iam_user_policy_attachment", "user"): Rule(IAM_USER, plain=True),
    ("aws_iam_user_policy", "user"): Rule(IAM_USER, plain=True),
    # The key a resource is encrypted with, when it is given by alias (or by a block that
    # is): a key id or a key ARN is not a name.
    ("*", "kms_key_id"): Rule(KMS_ALIAS, plain=True),
    ("*", "kms_master_key_id"): Rule(KMS_ALIAS, plain=True),
    ("*", "kms_key_arn"): Rule(KMS_ALIAS, plain=True),
    ("*", "kms_key"): Rule(KMS_ALIAS, plain=True),
}
#: Target -> pattern of a quoted ARN of that kind, wherever it is written in the file.
LOOSE_ARNS: dict[Target, re.Pattern[str]] = {
    POLICY: re.compile(r'"(arn:aws[a-z\-]*:iam::[^:"\s]*:policy/[^"\s]+)"'),
    ROLE: re.compile(r'"(arn:aws[a-z\-]*:iam::[^:"\s]*:role/[^"\s]+)"'),
}
#: Target -> ``(ARN service, pattern of the resource part; group 1 is the name)`` for the kinds
#: ``reduce_arn`` does not know. A path before an IAM name is dropped; a service-linked role
#: is AWS's own, not one a repository declares.
ARN_PATTERNS: dict[Target, tuple[str, re.Pattern[str]]] = {
    ROLE: ("iam", re.compile(r"^role/(?!aws-service-role/|aws-reserved/)(?:[^/]+/)*([^/]+)$")),
    LOAD_BALANCER: (
        "elasticloadbalancing",
        re.compile(r"^loadbalancer/(?:(?:app|net|gwy)/)?([^/]+)(?:/[0-9a-f]{16})?$"),
    ),
    TARGET_GROUP: ("elasticloadbalancing", re.compile(r"^targetgroup/([^/]+)/[0-9a-f]{16}$")),
    LOG_GROUP: ("logs", re.compile(r"^log-group:([^:*]+)(?::\*)?$")),
    JOB_QUEUE: ("batch", re.compile(r"^job-queue/([^/*]+)$")),
    COMPUTE_ENVIRONMENT: ("batch", re.compile(r"^compute-environment/([^/*]+)$")),
    INSTANCE_PROFILE: ("iam", re.compile(r"^instance-profile/(?:[^/*]+/)*([^/*]+)$")),
    IAM_GROUP: ("iam", re.compile(r"^group/(?:[^/*]+/)*([^/*]+)$")),
    IAM_USER: ("iam", re.compile(r"^user/(?:[^/*]+/)*([^/*]+)$")),
    KMS_ALIAS: ("kms", re.compile(r"^(alias/[A-Za-z0-9/_\-]+)$")),
}
LISTENER_TYPES = frozenset({"aws_lb_listener", "aws_alb_listener"})
LISTENER_RULE_TYPES = frozenset({"aws_lb_listener_rule", "aws_alb_listener_rule"})
SECURITY_GROUP_RULE_TYPES = frozenset({
    "aws_vpc_security_group_ingress_rule", "aws_vpc_security_group_egress_rule",
    "aws_security_group_rule",
})
TARGET_ATTACHMENT_TYPES = frozenset({
    "aws_lb_target_group_attachment", "aws_alb_target_group_attachment",
})
#: Resource types whose body holds a policy document; with ``data "aws_iam_policy_document"``
#: these are where any ARN (``resources``, ``principals``) is read as a reference.
POLICY_BLOCKS = frozenset({
    "aws_iam_policy", "aws_iam_role", "aws_iam_role_policy", "aws_iam_user_policy",
    "aws_iam_group_policy",
})
POLICY_DOCUMENT = "aws_iam_policy_document"
#: A topic of the Kafka provider. Its edge goes to ``kafka:<topic>``, the target the listener
#: and producer edges of application code use, so the declaration meets its users on one node.
#: A Cloud Map service is known as ``<service>.<namespace>``, the name clients resolve.
DISCOVERY_SERVICE_TYPE = "aws_service_discovery_service"
#: The value runs to the end of the line; trailing blanks are stripped in Python, because a
#: lazy group followed by ``[ \t]*$`` backtracks quadratically on a long run of blanks.
_NAMESPACE_ID = re.compile(r"^[ \t]*namespace_id[ \t]*=[ \t]*(?P<value>\S[^\n]*)", re.M)
ALARM_TYPE = "aws_cloudwatch_metric_alarm"
#: ``(metric namespace, dimension)`` -> the resource the dimension's value names. A dimension
#: of any other namespace, or one whose value is an id, is not read.
DIMENSIONS: dict[tuple[str, str], Target] = {
    ("AWS/SQS", "QueueName"): ("sqs", "queue"),
    ("AWS/SNS", "TopicName"): SNS_TOPIC,
    ("AWS/Lambda", "FunctionName"): ("lambda", "function"),
    ("AWS/DynamoDB", "TableName"): ("dynamodb", "table"),
    ("AWS/Events", "RuleName"): ("events", "rule"),
    ("AWS/Logs", "LogGroupName"): LOG_GROUP,
    ("AWS/RDS", "DBInstanceIdentifier"): ("rds", "db-instance"),
    ("AWS/RDS", "DBClusterIdentifier"): ("rds", "db-cluster"),
    ("AWS/ElastiCache", "CacheClusterId"): ("elasticache", "cache-cluster"),
    ("AWS/ElastiCache", "ReplicationGroupId"): ("elasticache", "replication-group"),
    ("AWS/ApplicationELB", "LoadBalancer"): LOAD_BALANCER,
    ("AWS/ApplicationELB", "TargetGroup"): TARGET_GROUP,
    ("AWS/NetworkELB", "LoadBalancer"): LOAD_BALANCER,
    ("AWS/NetworkELB", "TargetGroup"): TARGET_GROUP,
}
_DIMENSIONS = re.compile(r"\bdimensions[ \t]*=[ \t]*\{([^{}]{0,2000})\}")
#: As ``_NAMESPACE_ID``: the value runs to the end of the line and the trailing blanks and
#: comma are stripped in Python (``_dimension_value``), not matched with a lazy group.
_DIMENSION = re.compile(r"^[ \t]*\"?([A-Za-z][A-Za-z0-9]{0,63})\"?[ \t]*=[ \t]*(\S[^\n]*)", re.M)


def _dimension_value(raw: str) -> str:
    """A dimension's value without its trailing blanks and the comma after it."""
    return raw.rstrip(" \t").rstrip(",").rstrip(" \t")
_METRIC_NAMESPACE = re.compile(r"\bnamespace[ \t]*=[ \t]*\"(AWS/[A-Za-z0-9]{1,40})\"")
API_RESOURCE = "aws_api_gateway_resource"
API_STAGED = frozenset({"aws_api_gateway_stage", "aws_api_gateway_deployment"})
API_ROUTED = frozenset({
    "aws_api_gateway_method", "aws_api_gateway_method_response", "aws_api_gateway_integration",
    "aws_api_gateway_integration_response",
})
_API_PARENT = re.compile(
    r"(?:data\.)?aws_api_gateway_(?:resource\.(?P<resource>[A-Za-z0-9_\-]+)\.id"
    r"|rest_api\.[A-Za-z0-9_\-]+\.root_resource_id)"
)
_API_METHOD_REF = re.compile(r"aws_api_gateway_method\.([A-Za-z0-9_\-]+)\.http_method")
_PATH_PART = re.compile(r"[A-Za-z0-9._\-+{}]{1,128}")
_HTTP_METHOD = re.compile(r"[A-Z]{3,7}")
_STAGE_NAME = re.compile(r"[A-Za-z0-9_\-]{1,128}")
_MAX_PATH_DEPTH = 12
KAFKA_TOPIC = "kafka_topic"
KAFKA_PREFIX = "kafka:"
KAFKA_RESOLUTION = "terraform_kafka_topic"
_KAFKA_NAME = re.compile(r"[A-Za-z0-9._\-]{1,249}")
#: A file with none of these holds nothing this module reads.
MARKERS = (
    b'"aws_iam_policy"', b"_policy_attachment", b"managed_policy_arns", b":policy/",
    b"aws_iam_role", b"role_arn", b":role/", b"aws_iam_policy_document",
    b"aws_lb", b"aws_alb", b"target_group_arn", b"load_balancer_arn",
    b"security_group",
    b'"kafka_topic"',
    b"aws_route53_",
    b"aws_service_discovery_",
    b"aws_cloudwatch_log_group", b"aws_cloudwatch_metric_alarm", b"log_group_name",
    b"aws_batch_",
    b"aws_api_gateway_",
    b"aws_iam_instance_profile", b"aws_iam_group", b"aws_iam_user", b"instance_profile",
    b"aws_kms_", b"kms_key", b"alias/",
)
_MAX_LIST_CHARS = 8000
_MAX_ITEMS = 50

_DATA_BLOCK = re.compile(
    r'^[ \t]*data[ \t]+"([A-Za-z0-9_]+)"[ \t]+"([A-Za-z0-9_\-]+)"[ \t]*\{', re.M,
)
_STRING = r'"(?:[^"\\\n]|\\.)*"'
_REF = (
    r"(?P<data>data\.)?(?P<type>[a-z][a-z0-9_]*)\.(?P<label>[A-Za-z0-9_\-]+)"
    r"(?:\[[^\]\n]*\])?\.(?P<attr>[a-z_]+)"
)
_ITEM = re.compile(rf"(?P<string>{_STRING})|(?P<ref>{_REF})")
_REF_ONLY = re.compile(_REF)
_INTERPOLATED = re.compile(r'"\$\{[ \t]*([^"{}]+?)[ \t]*\}"')
#: The lookbehind makes only the start of a run of blanks a candidate, so a long run is
#: scanned once, not once per position.
_COMMENT = re.compile(r"(?<![ \t])[ \t]+(?:#|//).*$")
_STATEMENT_FIELD = re.compile(
    r"\b(not_resources|resources|identifiers|values|NotResource|Resource|NotPrincipal|Principal"
    r"|Condition)\b"
)
_ROUTE_VALUES = {
    key: re.compile(key + r"[ \t]*\{[^{}]*?values[ \t]*=[ \t]*\[([^\]]*)\]", re.S)
    for key in ("host_header", "path_pattern")
}
_ROUTE_LABEL = re.compile(r"[A-Za-z0-9*?._\-/{}:]{1,128}")
_PROTOCOL = re.compile(r"[A-Z_]{2,12}")
_ALIAS_STRING = re.compile(r"alias/[A-Za-z0-9/_\-]{1,250}")
_FIELD_NAMES = {
    "values": "condition", "Condition": "condition",
    "identifiers": "principals", "Principal": "principals", "NotPrincipal": "principals",
}
#: Attributes of a block reference that stand for the resource itself.
_SELF_ATTRS = frozenset(
    {"arn", "id", "name", "zone_id", "arn_suffix", "group_name", "user_name"}
    | {spec[2] for spec in DECLARABLE.values()}
)


def rule_for(rtype: str, attr: str) -> Optional[Rule]:
    """The rule of *attr* on a resource of *rtype*, or ``None``."""
    rule = RULES.get((rtype, attr))
    if rule is None and rtype.startswith("aws_"):
        rule = RULES.get(("*", attr))
    return rule


@functools.lru_cache(maxsize=None)
def _types_of(target: Target) -> frozenset[str]:
    """The block types (``aws_x`` or ``data.aws_x``) a reference to *target* can point at."""
    found = {rtype for rtype, spec in DECLARABLE.items() if (spec[0], spec[1]) == target}
    found |= {f"data.{dtype}" for dtype, spec in DATA_LOOKUPS.items() if spec[0] == target}
    return frozenset(found)


def arn_name(target: Target, text: str) -> tuple[Optional[str], bool]:
    """``(name, settled)`` of an ARN written as *text*, read as an ARN of *target*.

    ``settled`` is false only when the part that holds the name is built from an expression,
    which ``terraform_names`` may still reduce. Otherwise this is the last word: the name, or
    ``None`` for an ARN of something else or of an AWS managed policy.
    """
    parts = text.split(":", 5)
    if len(parts) != 6 or parts[0] != "arn":
        return None, True
    if "$" in parts[5] or "%" in parts[5]:
        return None, False
    found = any_arn(text)
    return (found[1] if found is not None and found[0] == target else None), True


def any_arn(text: str) -> Optional[tuple[Target, str]]:
    """``(target, name)`` of a written ARN of any kind this module knows, else ``None``."""
    parts = text.split(":", 5)
    if len(parts) != 6 or parts[0] != "arn" or "$" in parts[5] or "%" in parts[5]:
        return None
    reduced = reduce_arn(text)
    if reduced is not None:
        return (reduced[0], reduced[1]), reduced[2]
    for target, (service, pattern) in ARN_PATTERNS.items():
        match = pattern.match(parts[5]) if parts[2] == service else None
        if match:
            return target, match.group(1)
    return None


def written_name(text: str, target: Target, plain: bool) -> tuple[Optional[str], bool]:
    """``(name, settled)`` of the inside of a quoted string that names a *target*.

    *plain* accepts a bare name. ``settled`` is as in :func:`arn_name`.
    """
    if text.startswith("arn:"):
        return arn_name(target, text)
    if "$" in text or "%" in text:
        return None, False
    return (text or None, True) if plain else (None, True)


def block_reference(text: str) -> Optional[tuple[str, str]]:
    """``(type, label)`` when *text* is only a reference to a block's ``arn``, ``id`` or ``name``.

    The type of a ``data`` block is written ``data.<type>``.
    """
    text = text.strip()
    wrapped = _INTERPOLATED.fullmatch(text)
    match = _REF_ONLY.fullmatch(wrapped.group(1) if wrapped else text)
    if not match or match.group("attr") not in _SELF_ATTRS:
        return None
    return ("data." if match.group("data") else "") + match.group("type"), match.group("label")


def _blank(match: re.Match[str]) -> str:
    return '"' + " " * (len(match.group(0)) - 2) + '"'


def _list_end(body: str, start: int) -> Optional[int]:
    """Offset of the ``]`` that closes the list opening at *start* (strings are skipped)."""
    text = re.sub(_STRING, _blank, body[start:start + _MAX_LIST_CHARS])
    depth = 0
    for index, char in enumerate(text):
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return start + index
    return None


def _value_at(body: str, start: int) -> Optional[str]:
    """The value that starts at *start*: the rest of the line, or a list up to its ``]``."""
    if body.startswith("[", start):
        end = _list_end(body, start)
        return body[start:end + 1] if end is not None else None
    stop = body.find("\n", start)
    return _COMMENT.sub("", body[start:stop if stop >= 0 else len(body)]).rstrip()


def _top_value(body: str, attr: str) -> Optional[tuple[int, str]]:
    """``(offset in body, value)`` of ``attr = value`` at the top level of a block body."""
    depth = 0
    offset = 0
    for line in body.split("\n"):
        if depth == 1:
            match = re.match(rf"[ \t]*{re.escape(attr)}[ \t]*=[ \t]*", line)
            if match:
                value = _value_at(body, offset + match.end())
                return (offset + match.end(), value) if value is not None else None
        text = _COMMENT.sub("", re.sub(_STRING, '""', line))
        depth += text.count("{") - text.count("}")
        offset += len(line) + 1
    return None


def _items(value: str) -> list[re.Match[str]]:
    """The strings and references of a list, or the one a single value is."""
    if value.startswith("["):
        return list(_ITEM.finditer(value))[:_MAX_ITEMS]
    only = _ITEM.fullmatch(value)
    return [only] if only is not None else []


@functools.lru_cache(maxsize=None)
def _attr_pattern(rtype: str) -> Optional[re.Pattern[str]]:
    """A pattern for the start of every attribute ``RULES`` reads on a resource of *rtype*."""
    names = {a for (t, a) in RULES if t == rtype or (t == "*" and rtype.startswith("aws_"))}
    if not names:
        return None
    return re.compile(
        r"^[ \t]*(" + "|".join(sorted(map(re.escape, names))) + r")[ \t]*=[ \t]*", re.M,
    )


class Scan:
    """One file's reference scan: the names it gives its blocks, and the edges written."""

    def __init__(
        self,
        text: str,
        blocks: list[tuple[int, int, str, str, str]],
        block_of: Callable[[str, int], str],
        line_of: Callable[[int], int],
        out: Any,
        val: Callable[..., Any],
        name_ok: Callable[[str, str], bool],
        max_edges: int,
    ) -> None:
        self.text = text
        self.blocks = blocks
        self.line_of = line_of
        self.out = out
        self.val = val
        self._name_ok = name_ok
        self.max_edges = max_edges
        #: ``(start, offset of the opening brace, type, label, body)`` of each ``data`` block.
        self.data_blocks = [
            (m.start(), m.end() - 1, m.group(1), m.group(2), block_of(text, m.end() - 1))
            for m in _DATA_BLOCK.finditer(text)
        ]
        #: ``(type, label)`` -> the name this file gives the block.
        self.found: dict[tuple[str, str], str] = {}
        #: Offsets of the strings an attribute rule or a lookup has read.
        self.taken: set[int] = set()
        #: ``(type, label)`` of a listener block -> ``(load balancer name or None, port)``.
        self.listeners: dict[tuple[str, str], tuple[Optional[str], Optional[int]]] = {}
        self._nameless: Optional[set[tuple[str, str]]] = None
        self._api: Optional[tuple[dict[str, tuple[str, str]], dict[str, str]]] = None
        self._starts = [b[0] for b in blocks]

    def name_ok(self, kind: str, name: str) -> bool:
        """Whether *name* can be a name of *kind*; a kind with no rule names nothing."""
        try:
            return bool(self._name_ok(kind, name))
        except KeyError:
            return False

    def name_blocks(self) -> None:
        """Read the written name of every declaring ``resource`` block."""
        for _start, _end, rtype, label, body in self.blocks:
            spec = DECLARABLE.get(rtype)
            span = _top_value(body, spec[2]) if spec else None
            item = _ITEM.fullmatch(span[1]) if span else None
            if spec and item is not None and item.group("string") is not None:
                name = written_name(item.group("string")[1:-1], (spec[0], spec[1]), True)[0]
                if name and self.name_ok(spec[1], name):
                    self.found[(rtype, label)] = name

    def reduce(
        self, item: re.Match[str], target: Target, plain: bool,
    ) -> Optional[tuple[Optional[str], Optional[str]]]:
        """``(name, source_ref)`` of one string or reference, or ``None`` for no edge."""
        if item.group("string") is not None:
            text = item.group("string")
            wrapped = _INTERPOLATED.fullmatch(text)
            if wrapped is None:
                name = written_name(text[1:-1], target, plain)[0]
                return (name, None) if name and self.name_ok(target[1], name) else None
            ref = block_reference(wrapped.group(1))
        else:
            ref = block_reference(item.group("ref"))
        if ref is None or ref[0] not in _types_of(target):
            return None
        name = self.found.get(ref)
        if not name and ref in self.nameless():
            return None
        return (name, None) if name else (None, f"{ref[0]}.{ref[1]}")

    def nameless(self) -> set[tuple[str, str]]:
        """The ``data`` lookups of this file that go by tag or filter: they name nothing."""
        if self._nameless is None:
            self._nameless = {
                (f"data.{dtype}", label)
                for _start, _open, dtype, label, body in self.data_blocks
                if dtype in DATA_LOOKUPS
                and not any(_top_value(body, attr) for attr in DATA_LOOKUPS[dtype][1])
            }
        return self._nameless

    def add(
        self, target: Target, op: str, reference: str,
        named: tuple[Optional[str], Optional[str]], line: int, source: Optional[str],
        extra: Optional[dict[str, Any]] = None,
    ) -> None:
        if len(self.out.edges) >= self.max_edges:
            return
        name, ref = named
        info: dict[str, Any] = {"reference": reference, **(extra or {})}
        if ref:
            info["source_ref"] = ref
        access = {ATTACH: "attach", LOOKUP: "read"}.get(op, "reference")
        self.out.add(target[0], op, self.val(name), line, "terraform", kind=target[1],
                     access=access, source=source, extra=info)

    def owner(self, offset: int) -> Optional[str]:
        """The ``resource`` block that holds *offset*, as an edge source."""
        index = bisect.bisect_right(self._starts, offset) - 1
        if index >= 0 and offset < self.blocks[index][1]:
            return str(self.out.scopes.resource(self.blocks[index][2], self.blocks[index][3]))
        return None

    def lookups(self) -> None:
        """The ``data`` blocks of ``DATA_LOOKUPS``; a later one may refer to an earlier one."""
        edges = []
        for start, open_at, dtype, label, body in self.data_blocks:
            spec = DATA_LOOKUPS.get(dtype)
            for attr in spec[1] if spec else ():
                span = _top_value(body, attr)
                item = _ITEM.fullmatch(span[1]) if span else None
                if span is None or item is None:
                    continue
                self.taken.add(open_at + span[0] + item.start())
                named = self.reduce(item, spec[0], attr != "arn")
                if named is not None:
                    if named[0]:
                        self.found.setdefault((f"data.{dtype}", label), named[0])
                    edges.append((spec[0], named, self.line_of(start), dtype, label))
                break
        for target, named, line, dtype, label in edges:
            self.add(target, LOOKUP, "data_lookup", named, line, None,
                     {"terraform_type": f"data.{dtype}", "terraform_label": label})

    def number(self, body: str, attr: str, top: int = 65535) -> Optional[int]:
        """A whole number written for the top-level *attr* (quoted or not), else ``None``."""
        span = _top_value(body, attr)
        text = span[1].strip('"') if span else ""
        return int(text) if text.isdigit() and len(text) <= 5 and int(text) <= top else None

    def listener_blocks(self) -> None:
        """Note each listener's load balancer and port; a ``data`` listener is a lookup."""
        for _start, _end, rtype, label, body in self.blocks:
            if rtype in LISTENER_TYPES:
                span = _top_value(body, "load_balancer_arn")
                item = _ITEM.fullmatch(span[1]) if span else None
                named = self.reduce(item, LOAD_BALANCER, False) if item is not None else None
                self.listeners[(rtype, label)] = (
                    named[0] if named else None, self.number(body, "port"),
                )
        for start, open_at, dtype, label, body in self.data_blocks:
            if dtype not in LISTENER_TYPES:
                continue
            span = _top_value(body, "load_balancer_arn")
            item = _ITEM.fullmatch(span[1]) if span else None
            if span is None or item is None:
                continue
            self.taken.add(open_at + span[0] + item.start())
            named = self.reduce(item, LOAD_BALANCER, False)
            port = self.number(body, "port")
            self.listeners[(f"data.{dtype}", label)] = (named[0] if named else None, port)
            if named is not None:
                extra: dict[str, Any] = {"terraform_type": f"data.{dtype}"}
                if port is not None:
                    extra["port"] = port
                self.add(LOAD_BALANCER, LOOKUP, "data_lookup", named, self.line_of(start),
                         None, extra)

    def literal(self, body: str, attr: str, pattern: re.Pattern[str]) -> Optional[str]:
        """The quoted top-level *attr* of *body* when all of it matches *pattern*."""
        span = _top_value(body, attr)
        text = span[1] if span else ""
        inside = text[1:-1] if len(text) > 1 and text[0] == text[-1] == '"' else ""
        return inside if inside and pattern.fullmatch(inside) else None

    def api_tables(self) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
        """REST API ``resource label -> (path part, parent)`` and ``method label -> verb``."""
        if self._api is None:
            parts: dict[str, tuple[str, str]] = {}
            verbs: dict[str, str] = {}
            for _start, _end, rtype, label, body in self.blocks:
                if rtype == API_RESOURCE:
                    part = self.literal(body, "path_part", _PATH_PART)
                    span = _top_value(body, "parent_id")
                    parent = _API_PARENT.fullmatch(span[1].strip()) if span else None
                    if part and parent:
                        parts[label] = (part, parent.group("resource") or "")
                elif rtype == "aws_api_gateway_method":
                    verb = self.literal(body, "http_method", _HTTP_METHOD)
                    if verb:
                        verbs[label] = verb
            self._api = (parts, verbs)
        return self._api

    def api_path(self, label: str) -> Optional[str]:
        """The full path of the REST API resource *label*, when every part is written."""
        parts, _verbs = self.api_tables()
        found: list[str] = []
        while label:
            if label not in parts or len(found) >= _MAX_PATH_DEPTH:
                return None
            part, label = parts[label]
            found.append(part)
        return "/" + "/".join(reversed(found))

    def api_extra(self, rtype: str, label: str, body: str) -> dict[str, Any]:
        """The path, verb, status and stage of a REST API block."""
        extra: dict[str, Any] = {}
        if rtype == API_RESOURCE:
            path = self.api_path(label)
        else:
            span = _top_value(body, "resource_id")
            where = _API_PARENT.fullmatch(span[1].strip()) if span else None
            path = None
            if where:
                path = self.api_path(where.group("resource")) if where.group("resource") else "/"
        if path:
            extra["route_path"] = path
        if rtype in API_ROUTED:
            verb = self.literal(body, "http_method", _HTTP_METHOD)
            span = _top_value(body, "http_method")
            via = _API_METHOD_REF.fullmatch(span[1].strip()) if span and not verb else None
            verb = verb or (self.api_tables()[1].get(via.group(1)) if via else None)
            if verb:
                extra["http_method"] = verb
            status = self.number(body, "status_code", 599)
            if status is not None:
                extra["status_code"] = status
        if rtype in API_STAGED:
            stage = self.literal(body, "stage_name", _STAGE_NAME)
            if stage:
                extra["stage"] = stage
        return extra

    def block_extra(self, rtype: str, label: str, body: str) -> dict[str, Any]:
        """What a listener, a listener rule or a target attachment adds to its edges."""
        extra: dict[str, Any] = {}
        if rtype.startswith("aws_api_gateway_"):
            return self.api_extra(rtype, label, body)
        if rtype in LISTENER_TYPES:
            port = self.number(body, "port")
            if port is not None:
                extra["port"] = port
            span = _top_value(body, "protocol")
            protocol = span[1].strip('"') if span else ""
            if _PROTOCOL.fullmatch(protocol):
                extra["protocol"] = protocol
        elif rtype in LISTENER_RULE_TYPES:
            span = _top_value(body, "listener_arn")
            ref = block_reference(span[1]) if span else None
            balancer, port = self.listeners.get(ref, (None, None)) if ref else (None, None)
            if balancer:
                extra["load_balancer"] = balancer
            if port is not None:
                extra["port"] = port
            for key, pattern in _ROUTE_VALUES.items():
                labels = [
                    value for found in pattern.findall(body)
                    for value in re.findall(r'"([^"\n$]*)"', found)
                    if _ROUTE_LABEL.fullmatch(value)
                ]
                if labels:
                    extra["route_hosts" if key == "host_header" else "route_paths"] = labels[:5]
        elif rtype in SECURITY_GROUP_RULE_TYPES:
            for attr in ("from_port", "to_port"):
                port = self.number(body, attr)
                if port is not None:
                    extra[attr] = port
            span = _top_value(body, "ip_protocol") or _top_value(body, "protocol")
            protocol = span[1].strip('"') if span else ""
            if re.fullmatch(r"[a-z0-9\-]{1,10}", protocol):
                extra["ip_protocol"] = protocol
        elif rtype in TARGET_ATTACHMENT_TYPES:
            span = _top_value(body, "target_id")
            match = _REF_ONLY.fullmatch(span[1].strip()) if span else None
            if match:
                # The block the target is, never an instance id or an address.
                extra["target_ref"] = (
                    ("data." if match.group("data") else "")
                    + f"{match.group('type')}.{match.group('label')}"
                )
            port = self.number(body, "port")
            if port is not None:
                extra["port"] = port
        return extra

    def attributes(self) -> None:
        """The attributes of ``RULES``, at any depth of a ``resource`` block."""
        for _start, end, rtype, label, body in self.blocks:
            pattern = _attr_pattern(rtype)
            if pattern is None:
                continue
            open_at = end - len(body)
            block_extra = self.block_extra(rtype, label, body)
            for match in pattern.finditer(body):
                rule = rule_for(rtype, match.group(1))
                value = _value_at(body, match.end())
                if rule is None or value is None:
                    continue
                for item in _items(value):
                    at = open_at + match.end() + item.start()
                    self.taken.add(at)
                    named = self.reduce(item, rule.target, rule.plain)
                    if named is None:
                        continue
                    extra: dict[str, Any] = {"consumer_type": rtype, **block_extra}
                    if rule.exclusive:
                        extra["exclusive"] = True
                    self.add(rule.target, rule.operation, match.group(1), named,
                             self.line_of(at), self.out.scopes.resource(rtype, label), extra)

    def discovery_services(self) -> None:
        """A Cloud Map service is declared as ``<its name>.<the name of its namespace>``.

        The namespace is the block ``namespace_id`` points at, read in this file. With no such
        name there is no key to give the service, so it gets no edge of its own (its
        ``namespace_id`` reference is still written, for the join).
        """
        for start, _end, rtype, label, body in self.blocks:
            if rtype != DISCOVERY_SERVICE_TYPE:
                continue
            span = _top_value(body, "name")
            item = _ITEM.fullmatch(span[1]) if span else None
            name = item.group("string")[1:-1] if item and item.group("string") else ""
            where = _NAMESPACE_ID.search(body)
            ref = (
                _ITEM.fullmatch(_COMMENT.sub("", where.group("value")).rstrip(" \t"))
                if where else None
            )
            named = self.reduce(ref, NAMESPACE, False) if ref is not None else None
            if not name or "$" in name or named is None or not named[0]:
                continue
            full = f"{name}.{named[0]}"
            if self.name_ok(DISCOVERY_SERVICE[1], full):
                self.out.add(
                    DISCOVERY_SERVICE[0], "declare", self.val(full), self.line_of(start),
                    "terraform", kind=DISCOVERY_SERVICE[1], access="declare",
                    source=self.out.scopes.resource(rtype, label),
                    extra={"terraform_label": label, "terraform_type": rtype,
                           "namespace": named[0]},
                )

    def alarm_dimensions(self) -> None:
        """The resources a metric alarm watches, from the dimension values that name one.

        The metric namespace says what a dimension names (``DIMENSIONS``); it is the nearest
        one written before the dimensions, else the block's first.
        """
        for _start, end, rtype, label, body in self.blocks:
            if rtype != ALARM_TYPE:
                continue
            open_at = end - len(body)
            for found in _DIMENSIONS.finditer(body):
                spaces = _METRIC_NAMESPACE.findall(body[:found.start()])
                first = _METRIC_NAMESPACE.search(body)
                space = spaces[-1] if spaces else (first.group(1) if first else None)
                for entry in _DIMENSION.finditer(found.group(1)):
                    target = DIMENSIONS.get((space or "", entry.group(1)))
                    item = _ITEM.fullmatch(
                        _dimension_value(_COMMENT.sub("", entry.group(2)))
                    )
                    if target is None or item is None:
                        continue
                    at = open_at + found.start(1) + entry.start(2)
                    self.taken.add(at)
                    named = self.reduce(item, target, True)
                    if named is not None:
                        self.add(
                            target, REFERENCE, "dimensions", named, self.line_of(at),
                            self.out.scopes.resource(rtype, label),
                            {"consumer_type": rtype, "dimension": entry.group(1)},
                        )

    def kafka_topics(self) -> None:
        """A ``kafka_topic`` block with a written name declares ``kafka:<name>``."""
        for start, _end, rtype, label, body in self.blocks:
            if rtype != KAFKA_TOPIC or len(self.out.edges) >= self.max_edges:
                continue
            span = _top_value(body, "name")
            item = _ITEM.fullmatch(span[1]) if span else None
            name = item.group("string")[1:-1] if item and item.group("string") else ""
            if not _KAFKA_NAME.fullmatch(name):
                continue
            self.out.edges.append(self.out.make_edge(
                kind="REFERENCES", source=self.out.scopes.resource(rtype, label),
                target=KAFKA_PREFIX + name, file_path=self.out.scopes.file_path,
                line=self.line_of(start),
                extra={
                    "resolution": KAFKA_RESOLUTION, "service": "kafka", "operation": "declare",
                    "resource": name, "topic": name, "target_kind": "topic",
                    "access": "declare", "sdk": "terraform", "terraform_type": rtype,
                    "terraform_label": label, "confidence": 1.0, "confidence_tier": "EXTRACTED",
                },
            ))

    def policy_documents(self) -> None:
        """Every ARN and block ``.arn`` a policy document names (``resources``, ``principals``).

        A wildcard is not a name, so it gives no edge; an S3 ARN is ``aws_sdk_calls``'s.
        """
        contexts = [
            (end - len(body), body, rtype, self.out.scopes.resource(rtype, label))
            for _start, end, rtype, label, body in self.blocks if rtype in POLICY_BLOCKS
        ]
        contexts += [
            (open_at, body, f"data.{dtype}", None)
            for _start, open_at, dtype, _label, body in self.data_blocks
            if dtype == POLICY_DOCUMENT
        ]
        for open_at, body, consumer, source in contexts:
            for item in _ITEM.finditer(body):
                at = open_at + item.start()
                if at in self.taken:
                    continue
                named: Optional[tuple[Optional[str], Optional[str]]] = None
                text = item.group("string")
                wrapped = _INTERPOLATED.fullmatch(text) if text is not None else None
                if text is not None and wrapped is None:
                    found = any_arn(text[1:-1]) if text.startswith('"arn:') else None
                    if found is None and _ALIAS_STRING.fullmatch(text[1:-1]):
                        found = (KMS_ALIAS, text[1:-1])
                    if found is None or not self.name_ok(found[0][1], found[1]):
                        continue
                    target, named = found[0], (found[1], None)
                else:
                    raw = wrapped.group(1) if wrapped is not None else item.group("ref")
                    ref = block_reference(raw) if raw.endswith(".arn") else None
                    spec = DECLARABLE.get(ref[0]) if ref else None
                    if ref is None or spec is None:
                        continue
                    target = (spec[0], spec[1])
                    name = self.found.get(ref)
                    named = (name, None) if name else (None, f"{ref[0]}.{ref[1]}")
                self.taken.add(at)
                fields = _STATEMENT_FIELD.findall(body[max(0, item.start() - 2000):item.start()])
                extra: dict[str, Any] = {"consumer_type": consumer}
                if fields:
                    extra["statement_field"] = _FIELD_NAMES.get(fields[-1], "resources")
                self.add(target, ARN_REFERENCE, "policy_document", named, self.line_of(at),
                         source, extra)

    def loose_arns(self) -> None:
        """Every other quoted ARN of ``LOOSE_ARNS``."""
        for target, pattern in LOOSE_ARNS.items():
            for match in pattern.finditer(self.text):
                if match.start() in self.taken:
                    continue
                name = arn_name(target, match.group(1))[0]
                if name and self.name_ok(target[1], name):
                    self.taken.add(match.start())
                    self.add(target, ARN_REFERENCE, "arn_string", (name, None),
                             self.line_of(match.start()), self.owner(match.start()))


def scan_refs(
    text: str,
    blocks: list[tuple[int, int, str, str, str]],
    block_of: Callable[[str, int], str],
    line_of: Callable[[int], int],
    out: Any,
    val: Callable[..., Any],
    name_ok: Callable[[str, str], bool],
    max_edges: int,
) -> None:
    """Write the reference edges of one file's *text* to *out* (see the module doc).

    *blocks* are its ``resource`` blocks as ``(start, end, type, label, body)`` and *block_of*
    returns the braced body that opens at an offset.
    """
    scan = Scan(text, blocks, block_of, line_of, out, val, name_ok, max_edges)
    scan.name_blocks()
    scan.lookups()
    scan.listener_blocks()
    scan.attributes()
    scan.policy_documents()
    scan.kafka_topics()
    scan.alarm_dimensions()
    scan.discovery_services()
    scan.loose_arns()
