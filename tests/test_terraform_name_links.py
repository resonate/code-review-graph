"""Terraform units that name the same IAM policy are joined by that name, across repos.

A policy is declared in one unit and looked up or attached by name or ARN in others. Nothing
calls anything, so before this the unit that attaches a policy never showed up as a user of the
unit that declares it. The fixtures use neutral names: ``ExampleReadOnlyPolicy``,
``example-app``, account ``111122223333``.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from code_review_graph import terraform_name_links as tnl
from code_review_graph import terraform_names
from code_review_graph.aws_sdk_links import read_edges
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.infra_references import reduce_arn
from code_review_graph.parser import CodeParser
from code_review_graph.registry import Registry
from code_review_graph.tools.pr_tools import pr_blast_radius_func
from code_review_graph.tools.registry_tools import cross_repo_requests_func

ROOT = Path("/work/infra")

FORMS = '''
resource "aws_iam_policy" "read" {
  name   = "ExampleReadOnlyPolicy"
  policy = jsonencode({ Statement = [{ Sid = "ExampleSecretToken", Action = "s3:Get*" }] })
}
data "aws_iam_policy" "shared" {
  name = "ExampleSharedPolicy"
}
data "aws_iam_policy" "by_arn" {
  arn = "arn:aws:iam::111122223333:policy/team/ExampleArnPolicy"
}
resource "aws_iam_role_policy_attachment" "role" {
  role       = "example-app"
  policy_arn = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:policy/ExampleRolePolicy"
}
resource "aws_iam_user_policy_attachment" "user" {
  user       = "example-user"
  policy_arn = data.aws_iam_policy.shared.arn
}
resource "aws_iam_group_policy_attachment" "group" {
  group      = "example-group"
  policy_arn = aws_iam_policy.elsewhere.arn
}
resource "aws_iam_policy_attachment" "all" {
  name       = "example-attachment"
  roles      = ["example-app"]
  policy_arn = aws_iam_policy.read.arn
}
resource "aws_iam_role" "app" {
  name = "example-app"
  managed_policy_arns = [
    aws_iam_policy.read[0].arn,
    "arn:aws:iam::aws:policy/ReadOnlyAccess",
    "arn:aws:iam::111122223333:policy/ExampleManagedPolicy",
  ]
}
resource "aws_iam_role_policy_attachments_exclusive" "only" {
  role_name   = "example-app"
  policy_arns = ["arn:aws:iam::111122223333:policy/ExampleOnlyPolicy"]
}
locals {
  loose    = "arn:aws:iam::111122223333:policy/ExampleLoosePolicy"
  aws_own  = "arn:aws:iam::aws:policy/AdministratorAccess"
  dynamic  = "arn:aws:iam::111122223333:policy/${var.nobody_sets_this}"
  role_arn = "arn:aws:iam::111122223333:role/example-app"
}
'''  # noqa: E501


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    terraform_names.clear_cache()


def policy_edges(path: Path, source: str, root: Path | None = None) -> list[Any]:
    _nodes, edges = CodeParser(repo_root=root).parse_bytes(path, source.encode())
    return [
        e for e in edges if e.kind == "REFERENCES"
        and e.target.startswith("external:aws-iam:") and e.extra["target_kind"] == "policy"
    ]


def facts(edges: list[Any]) -> set[tuple[str, str, str, bool]]:
    return {
        (e.target.rsplit(":", 1)[-1], e.extra["operation"],
         e.extra.get("consumer_type") or e.extra.get("reference", ""),
         e.extra.get("exclusive", False))
        for e in edges
    }


def test_the_arn_table_reduces_a_policy_arn_to_its_name() -> None:
    assert reduce_arn("arn:aws:iam::111122223333:policy/ExampleReadOnlyPolicy") == (
        "iam", "policy", "ExampleReadOnlyPolicy",
    )
    # The account id is ignored and a path before the name is dropped.
    assert reduce_arn("arn:aws:iam::${var.account}:policy/team/app/ExamplePolicy") == (
        "iam", "policy", "ExamplePolicy",
    )
    # An AWS managed policy is not one a repository declares; a role is not a policy.
    assert reduce_arn("arn:aws:iam::aws:policy/ReadOnlyAccess") is None
    assert reduce_arn("arn:aws:iam::111122223333:role/example-app") is None
    assert reduce_arn("arn:aws:iam::111122223333:policy/bad name") is None


def test_every_declare_and_consumer_form_gives_its_edge() -> None:
    edges = policy_edges(ROOT / "main.tf", FORMS)
    assert facts(edges) == {
        ("ExampleReadOnlyPolicy", "declare", "", False),
        ("ExampleSharedPolicy", "lookup", "data_lookup", False),
        ("ExampleArnPolicy", "lookup", "data_lookup", False),
        ("ExampleRolePolicy", "attach", "aws_iam_role_policy_attachment", False),
        # ``data.aws_iam_policy.shared.arn`` is named from the block in this file.
        ("ExampleSharedPolicy", "attach", "aws_iam_user_policy_attachment", False),
        # The block is not in this file: kept as a reference for the join, with no name.
        ("?", "attach", "aws_iam_group_policy_attachment", False),
        ("ExampleReadOnlyPolicy", "attach", "aws_iam_policy_attachment", True),
        ("ExampleReadOnlyPolicy", "attach", "aws_iam_role", True),
        ("ExampleManagedPolicy", "attach", "aws_iam_role", True),
        ("ExampleOnlyPolicy", "attach", "aws_iam_role_policy_attachments_exclusive", True),
        ("ExampleLoosePolicy", "arn_reference", "arn_string", False),
    }
    by_form = {e.extra.get("consumer_type"): e for e in edges}
    unnamed = by_form["aws_iam_group_policy_attachment"]
    assert unnamed.extra["unresolved"] is True
    assert unnamed.extra["source_ref"] == "aws_iam_policy.elsewhere"
    declared = next(e for e in edges if e.extra["operation"] == "declare")
    assert declared.extra["target_kind"] == "policy" and declared.extra["service"] == "iam"
    assert declared.extra["terraform_type"] == "aws_iam_policy"
    everything = by_form["aws_iam_policy_attachment"]
    assert everything.source.endswith("::resource.aws_iam_policy_attachment.all")
    assert everything.extra["reference"] == "policy_arn" and everything.extra["exclusive"] is True
    assert by_form["aws_iam_role"].extra["reference"] == "managed_policy_arns"


def test_only_names_are_stored_never_a_policy_document_or_an_account() -> None:
    stored = json.dumps([[e.target, e.extra] for e in policy_edges(ROOT / "main.tf", FORMS)])
    for value in ("ExampleSecretToken", "s3:Get", "111122223333", "account_id", "arn:aws"):
        assert value not in stored
    # A name that is not a policy name is not written at all.
    odd = 'data "aws_iam_policy" "p" {\n  name = "not a name"\n}\n'
    assert policy_edges(ROOT / "x.tf", odd) == []


def test_a_file_that_names_no_policy_gives_no_policy_edge() -> None:
    source = (
        'resource "aws_iam_role" "app" {\n  name = "example-app"\n}\n'
        'data "aws_iam_policy_document" "doc" {\n  statement {\n    actions = ["s3:Get*"]\n  }\n}\n'
    )
    assert policy_edges(ROOT / "main.tf", source) == []


def write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


EVALUATED = '''
variable "environment" {
  default = "dev"
}
locals {
  policy_name = "Example-${var.environment}-ReadOnly"
}
resource "aws_iam_policy" "read" {
  name = local.policy_name
}
data "aws_iam_policy" "shared" {
  name = "Example-${var.environment}-Shared"
}
resource "aws_iam_role_policy_attachment" "role" {
  role       = "example-app"
  policy_arn = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:policy/${local.policy_name}"
}
resource "aws_iam_policy_attachment" "unknown" {
  name       = "example-attachment"
  policy_arn = "arn:aws:iam::111122223333:policy/${var.nobody_sets_this}"
}
resource "aws_iam_role" "app" {
  name = "example-app"
  managed_policy_arns = [
    "arn:aws:iam::111122223333:policy/team/${local.policy_name}",
    var.nobody_sets_this,
  ]
}
module "wrapped" {
  source     = "../attach"
  policy_arn = "arn:aws:iam::111122223333:policy/Example-${var.environment}-Wrapped"
}
'''  # noqa: E501

WRAPPER = '''
variable "policy_arn" {}
resource "aws_iam_policy_attachment" "this" {
  name       = "example-attachment"
  policy_arn = var.policy_arn
}
'''


def test_names_built_from_locals_defaults_and_module_arguments(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    write(tmp_path, {"modules/iam/main.tf": EVALUATED, "modules/attach/main.tf": WRAPPER})
    path = tmp_path / "modules/iam/main.tf"
    edges = policy_edges(path, EVALUATED, tmp_path)
    assert facts(edges) == {
        ("Example-dev-ReadOnly", "declare", "", False),
        ("Example-dev-Shared", "lookup", "data_lookup", False),
        # Only the name has to be known: the account id stays an unknown data source.
        ("Example-dev-ReadOnly", "attach", "aws_iam_role_policy_attachment", False),
        ("Example-dev-ReadOnly", "attach", "aws_iam_role", True),
        # The wrapper module's exclusive attachment, named by the argument passed here.
        ("Example-dev-Wrapped", "attach", "aws_iam_policy_attachment", True),
    }
    assert all(e.extra.get("name_evaluated") for e in edges)
    wrapped = next(e for e in edges if e.target.endswith("Wrapped"))
    assert wrapped.extra["terraform_module"] == "wrapped"


def test_a_name_that_cannot_be_evaluated_gives_no_edge_and_no_guess(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    source = '''
data "aws_iam_policy" "p" {
  name = var.nobody_sets_this
}
resource "aws_iam_role_policy_attachment" "a" {
  role       = "example-app"
  policy_arn = "arn:aws:iam::111122223333:policy/${data.external.lookup.result.name}"
}
resource "aws_iam_policy_attachment" "b" {
  name       = "example-attachment"
  policy_arn = var.enabled ? var.one : var.two
}
resource "aws_iam_role" "app" {
  name                = "example-app"
  managed_policy_arns = concat(var.extra, [module.other.policy_arn])
}
'''
    write(tmp_path, {"unit/main.tf": source})
    assert policy_edges(tmp_path / "unit/main.tf", source, tmp_path) == []
    # The wrapper alone, with nothing passing its variable, names nothing either.
    write(tmp_path, {"attach/main.tf": WRAPPER})
    assert policy_edges(tmp_path / "attach/main.tf", WRAPPER, tmp_path) == []


# -- The join ---------------------------------------------------------------------------------

DECLARING = {
    "modules/policies/main.tf": (
        'resource "aws_iam_policy" "read" {\n  name = "ExampleReadOnlyPolicy"\n}\n'
        'resource "aws_iam_policy" "lonely" {\n  name = "ExampleLonelyPolicy"\n}\n'
    ),
    # The same directory attaches by reference: the name comes from the block next door.
    "modules/policies/attach.tf": (
        'resource "aws_iam_role_policy_attachment" "own" {\n  role = "example-owner"\n'
        "  policy_arn = aws_iam_policy.read.arn\n}\n"
    ),
    "modules/reader/main.tf": (
        'data "aws_iam_policy" "read" {\n  name = "ExampleReadOnlyPolicy"\n}\n'
        'resource "aws_iam_role_policy_attachment" "reader" {\n  role = "example-reader"\n'
        "  policy_arn = data.aws_iam_policy.read.arn\n}\n"
    ),
}
ATTACHING = {
    "stacks/app/iam.tf": (
        'resource "aws_iam_policy_attachment" "everything" {\n  name = "example-attachment"\n'
        '  roles = ["example-app"]\n'
        '  policy_arn = "arn:aws:iam::111122223333:policy/ExampleReadOnlyPolicy"\n}\n'
    ),
    "stacks/other/main.tf": 'resource "aws_sqs_queue" "jobs" {\n  name = "example-jobs"\n}\n',
}


def make_repo(tmp_path: Path, name: str, files: dict[str, str]) -> Path:
    root = (tmp_path / name).resolve()
    write(root, files)
    directory = root / ".code-review-graph"
    directory.mkdir(parents=True, exist_ok=True)
    parser = CodeParser(root)
    with GraphStore(directory / "graph.db") as store:
        for rel in files:
            nodes, edges = parser.parse_file(root / rel)
            store.store_file_nodes_edges(str(root / rel), nodes, edges)
    Registry().register(str(root), alias=name)
    return root


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CRG_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CRG_DATA_DIR", raising=False)
    monkeypatch.setenv("CRG_PARSE_EXECUTOR", "thread")
    make_repo(tmp_path, "example-policies", DECLARING)
    make_repo(tmp_path, "example-app", ATTACHING)
    return tmp_path


def test_stored_rows_name_a_reference_from_the_block_next_door(world: Path) -> None:
    root = world / "example-policies"
    with GraphStore(root / ".code-review-graph" / "graph.db") as store:
        rows = [r for r in tnl.read_rows(store, root) if r["kind"] == "policy"]
        awssdk = [e for e in read_edges(store) if e["service"] == "iam"]
    found = {(r["file"], r["name"], r["reference"], r["matched_via"]) for r in rows}
    assert found == {
        ("modules/policies/main.tf", "ExampleReadOnlyPolicy", "declare", "literal"),
        ("modules/policies/main.tf", "ExampleLonelyPolicy", "declare", "literal"),
        ("modules/policies/attach.tf", "ExampleReadOnlyPolicy", "policy_arn",
         "terraform_reference"),
        ("modules/reader/main.tf", "ExampleReadOnlyPolicy", "data_lookup", "literal"),
        ("modules/reader/main.tf", "ExampleReadOnlyPolicy", "policy_arn", "literal"),
    }
    # The ``awssdk`` rows resolve the same cross-file reference, as they do for a queue.
    attach = next(e for e in awssdk if e["file_path"].endswith("attach.tf"))
    assert attach["name"] == "ExampleReadOnlyPolicy" and not attach["unresolved"]


def test_cross_repo_requests_terraform_lists_every_unit_of_a_shared_policy(world: Path) -> None:
    reply = cross_repo_requests_func(origin="terraform", repos=["example-policies"])
    assert reply["status"] == "ok"
    block = reply["terraform_name_links"]
    # The policy only one unit names is not a link.
    assert [(p["service"], p["kind"], p["name"]) for p in block["names"]] == [
        ("iam", "policy", "ExampleReadOnlyPolicy"),
    ]
    assert block["names_seen"] >= 2 and block["repos_read"] == 2
    policy = block["names"][0]
    assert policy["units"] == 3 and policy["repos"] == ["example-app", "example-policies"]
    assert policy["exclusive"] is True and "removes what it does not list" in block["note"]
    first = policy["references"][0]
    assert first == {
        "repo": "example-app", "file": "stacks/app/iam.tf", "line": 4, "unit": "stacks/app",
        "reference": "policy_arn", "matched_via": "literal", "exclusive": True,
        "consumer_type": "aws_iam_policy_attachment",
    }
    assert policy["references_total"] == 5
    assert "Terraform name links: 1 name(s)" in reply["summary"]
    # Asked from the other side, the declaring repo's units are what it is joined to.
    other = cross_repo_requests_func(origin="terraform", repos=["example-app"])
    assert other["terraform_name_links"]["names"][0]["units"] == 3
    # A repo that shares no name with another unit gets no block.
    lonely = 'resource "aws_sqs_queue" "q" {\n  name = "example-lonely-queue"\n}\n'
    make_repo(world, "example-queues", {"main.tf": lonely})
    assert "terraform_name_links" not in cross_repo_requests_func(
        origin="terraform", repos=["example-queues"],
    )


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=root, capture_output=True, text=True, check=True,
    )


@pytest.fixture
def pull_request(world: Path) -> Path:
    """A repo whose pull request adds a lookup of a policy two other places already name."""
    root = (world / "example-live").resolve()
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    write(root, {
        "units/base/main.tf": (
            'resource "aws_iam_role" "base" {\n  name = "example-base"\n'
            '  managed_policy_arns = [\n'
            '    "arn:aws:iam::111122223333:policy/ExampleReadOnlyPolicy",\n  ]\n}\n'
        ),
        "units/service/main.tf": 'resource "aws_iam_role" "svc" {\n  name = "example-service"\n}\n',
        ".gitignore": ".code-review-graph/\n",
    })
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    (root / ".code-review-graph").mkdir()
    with GraphStore(root / ".code-review-graph" / "graph.db") as store:
        full_build(root, store)
    Registry().register(str(root), alias="example-live")
    _git(root, "checkout", "-q", "-b", "pr")
    write(root, {
        "units/service/main.tf": (
            'resource "aws_iam_role" "svc" {\n  name = "example-service"\n}\n'
            'data "aws_iam_policy" "read" {\n  name = "ExampleReadOnlyPolicy"\n}\n'
            'resource "aws_iam_role_policy_attachment" "svc" {\n  role = aws_iam_role.svc.name\n'
            "  policy_arn = data.aws_iam_policy.read.arn\n}\n"
        ),
    })
    _git(root, "commit", "-q", "-am", "pr")
    _git(root, "checkout", "-q", "main")
    return root


def test_pr_blast_radius_lists_the_other_units_of_a_policy_the_change_names(
    pull_request: Path,
) -> None:
    reply = pr_blast_radius_func(head="pr", base="main", repo_root=str(pull_request))
    assert reply["status"] == "ok", reply
    block = reply["terraform_name_links"]
    assert block["total"] == 1 and block["repos_read"] == 3
    policy = block["names"][0]
    assert (policy["service"], policy["kind"]) == ("iam", "policy")
    assert policy["name"] == "ExampleReadOnlyPolicy"
    # The base graph does not hold the new lookup: it is read from the pull request's file.
    assert {(t["file"], t["reference"]) for t in policy["touched_in"]} == {
        ("units/service/main.tf", "data_lookup"),
        ("units/service/main.tf", "policy_arn"),
    }
    assert policy["exclusive_in_change"] is False and policy["exclusive"] is True
    where = {
        (r["repo"], r["unit"], r.get("consumer_type") or r["reference"], r["exclusive"])
        for r in policy["references"]
    }
    assert where == {
        # The same repo, another unit: an exclusive list on a role.
        ("example-live", "units/base", "aws_iam_role", True),
        # Other registered repos: the declaration, and the units that attach it.
        ("example-policies", "modules/policies", "declare", False),
        ("example-policies", "modules/policies", "aws_iam_role_policy_attachment", False),
        ("example-policies", "modules/reader", "data_lookup", False),
        ("example-policies", "modules/reader", "aws_iam_role_policy_attachment", False),
        ("example-app", "stacks/app", "aws_iam_policy_attachment", True),
    }
    assert policy["other_units"] == 4
    assert policy["other_repos"] == ["example-app", "example-live", "example-policies"]
    assert policy["references"][0]["exclusive"] is True, "exclusive references come first"
    assert "Terraform name links: 1 name(s)" in reply["summary"]
    assert "exclusive attachment" in reply["summary"]

    alone = pr_blast_radius_func(
        head="pr", base="main", repo_root=str(pull_request), include_external=False,
    )
    own = alone["terraform_name_links"]["names"][0]
    assert own["other_units"] == 1 and own["other_repos"] == ["example-live"]


def test_a_change_that_names_no_shared_policy_adds_no_block(world: Path) -> None:
    root = (world / "example-solo").resolve()
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    write(root, {"main.tf": 'resource "aws_sqs_queue" "q" {\n  name = "example-q"\n}\n',
                 ".gitignore": ".code-review-graph/\n"})
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    (root / ".code-review-graph").mkdir()
    with GraphStore(root / ".code-review-graph" / "graph.db") as store:
        full_build(root, store)
    _git(root, "checkout", "-q", "-b", "pr")
    write(root, {"main.tf": 'resource "aws_sqs_queue" "q" {\n  name = "example-queue"\n}\n'})
    _git(root, "commit", "-q", "-am", "pr")
    _git(root, "checkout", "-q", "main")
    reply = pr_blast_radius_func(head="pr", base="main", repo_root=str(root))
    assert reply["status"] == "ok" and "terraform_name_links" not in reply


# -- Other kinds of name ----------------------------------------------------------------------

LISTENER = '''
package com.example;

import org.springframework.kafka.annotation.KafkaListener;

public class OrderListener {
    @KafkaListener(topics = "example.orders")
    public void onOrder(String body) {
    }
}
'''


def test_a_kafka_topic_meets_the_code_that_listens_to_it(world: Path) -> None:
    topics = (
        'resource "kafka_topic" "orders" {\n  name               = "example.orders"\n'
        "  replication_factor = 3\n  partitions         = 6\n}\n"
        'resource "kafka_topic" "unused" {\n  name = "example.unused"\n}\n'
        'resource "kafka_topic" "computed" {\n  name = "${var.prefix}.orders"\n}\n'
    )
    make_repo(world, "example-topics", {"kafka/topics.tf": topics})
    make_repo(world, "example-orders", {"src/main/java/com/example/OrderListener.java": LISTENER})
    block = cross_repo_requests_func(
        origin="terraform", repos=["example-topics"],
    )["terraform_name_links"]
    topic = next(p for p in block["names"] if p["service"] == "kafka")
    assert (topic["kind"], topic["name"], topic["repos"]) == (
        "topic", "example.orders", ["example-orders", "example-topics"],
    )
    assert {(r["repo"], r["reference"]) for r in topic["references"]} == {
        ("example-topics", "declare"), ("example-orders", "consumes"),
    }
    # A topic nobody else names, and one whose name is not written, are not links.
    assert [p["name"] for p in block["names"] if p["service"] == "kafka"] == ["example.orders"]
    # Code alone does not make a Terraform name: the listener's repo has nothing to report.
    assert "terraform_name_links" not in cross_repo_requests_func(
        origin="terraform", repos=["example-orders"],
    )
