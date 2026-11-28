"""``not_found`` rows of the ``awssdk`` and ``stepfunction`` origins say why (``not_found_reason``).

``status`` and ``counts`` keep their old values; ``counts_by_reason`` and the summary add the
split, and ``status=<reason>`` selects those rows.
"""

from __future__ import annotations

import pytest

from code_review_graph.registry import Registry
from code_review_graph.tools.registry_tools import cross_repo_requests_func

from .test_asl_cross_repo_links import make_repo


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("CRG_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CRG_DATA_DIR", raising=False)
    return Registry()


def machine(*targets: tuple[str, str]) -> str:
    """A state machine whose Task states call ``(service, name)`` through literal ARNs."""
    import json

    states = {}
    for i, (service, name) in enumerate(targets):
        state: dict = {"Type": "Task"}
        if service == "lambda":
            state["Resource"] = f"arn:aws:lambda:us-east-1:111111111111:function:{name}"
        elif service == "sns":
            state["Resource"] = "arn:aws:states:::sns:publish"
            state["Parameters"] = {"TopicArn": f"arn:aws:sns:us-east-1:111111111111:{name}"}
        else:
            state["Resource"] = "arn:aws:states:::ecs:runTask.sync"
            state["Parameters"] = {
                "Cluster": f"arn:aws:ecs:us-east-1:111111111111:cluster/{name}",
                "TaskDefinition": name,
            }
        if i == len(targets) - 1:
            state["End"] = True
        else:
            state["Next"] = f"S{i + 1}"
        states[f"S{i}"] = state
    return json.dumps({"StartAt": "S0", "States": states})


def reasons(reply):
    return {r["target_name"]: r.get("not_found_reason") for r in reply["results"]}


class TestStepFunctionReasons:
    @pytest.fixture
    def world(self, tmp_path, registry):
        make_repo(tmp_path, registry, "machines", {
            "flow.asl.json": machine(
                ("sns", "pipeline-fail-qa-topic"), ("sns", "OpsTeam"),
                ("lambda", "analyticsCanary"), ("sns", "nowhere-topic"),
                ("sns", "plain-topic"),
            ),
        })
        make_repo(tmp_path, registry, "infra", {
            "sns.tf": (
                'data "aws_sns_topic" "pipeline_fail_qa_topic" {\n  name = "x"\n}\n'
                'module "opsteam" {\n  source = "./sns"\n  name = "OpsTeam"\n}\n'
                'resource "aws_sns_topic" "plain_topic" {\n  name = "p"\n}\n'
            ),
            "python-lambdas/analyticsCanary/canary.py": "def handler(e, c):\n    return 1\n",
        })

    def test_each_reason(self, world):
        reply = cross_repo_requests_func(origin="stepfunction", max_results=100)
        got = reasons(reply)
        assert got["pipeline-fail-qa-topic"] == "data_source_only"
        assert got["OpsTeam"] == "declared_via_module"
        assert got["analyticsCanary"] == "source_without_unit"
        assert got["nowhere-topic"] == "not_declared_in_registry"
        assert got["plain-topic"] is None  # matched: no reason
        assert reply["counts"] == {"not_found": 4, "matched": 1}
        assert reply["counts_by_reason"] == {
            "data_source_only": 1, "declared_via_module": 1, "source_without_unit": 1,
            "not_declared_in_registry": 1,
        }
        assert "4 not found (" in reply["summary"]
        assert all(r["status"] == "not_found" for r in reply["results"] if "not_found_reason" in r)

    def test_status_filter_accepts_a_reason(self, world):
        reply = cross_repo_requests_func(
            origin="stepfunction", status="data_source_only", max_results=100,
        )
        assert [r["target_name"] for r in reply["results"]] == ["pipeline-fail-qa-topic"]
        assert reply["counts"] == {"not_found": 4, "matched": 1}
        old = cross_repo_requests_func(origin="stepfunction", status="not_found")
        assert old["total"] == 4

    def test_environment_cluster(self, tmp_path, registry):
        make_repo(tmp_path, registry, "m", {
            "f.asl.json": machine(("ecs", "prodB")),
        })
        reply = cross_repo_requests_func(origin="stepfunction")
        (row,) = reply["results"]
        assert row["status"] == "not_found"
        assert row["not_found_reason"] == "environment_cluster"

    def test_unknown_status_message_lists_reasons(self, world):
        with pytest.raises(ValueError, match="data_source_only"):
            cross_repo_requests_func(origin="stepfunction", status="bogus")

    def test_no_not_found_rows_means_no_counts_by_reason(self, tmp_path, registry):
        make_repo(tmp_path, registry, "m", {"f.asl.json": machine(("sns", "plain-topic"))})
        make_repo(tmp_path, registry, "i", {
            "s.tf": 'resource "aws_sns_topic" "plain_topic" {\n  name = "p"\n}\n',
        })
        reply = cross_repo_requests_func(origin="stepfunction")
        assert reply["counts"] == {"matched": 1}
        assert "counts_by_reason" not in reply

    def test_hint_for_a_state_machine_name(self, world):
        reply = cross_repo_requests_func(origin="stepfunction", service="flow")
        assert reply["total"] == 0 and "origin=awssdk" in reply["hint"]
        other = cross_repo_requests_func(origin="stepfunction", service="not-a-machine")
        assert "hint" not in other


APP = """\
import boto3

ssm = boto3.client("ssm")
s3 = boto3.client("s3")
ssm.get_parameter(Name="/app/setting")
boto3.client("secretsmanager").get_secret_value(SecretId="app/secret")
s3.get_object(Bucket="mock-bucket", Key="k")
s3.get_object(Bucket="data-bucket", Key="k")
s3.get_object(Bucket="lonely-bucket", Key="k")
"""


class TestAwsSdkReasons:
    def build(self, tmp_path, registry, infra):
        make_repo(tmp_path, registry, "app", {"app.py": APP})
        if infra is not None:
            make_repo(tmp_path, registry, "infra", infra)

    def test_no_owner_lookup_and_test_double_and_plain_miss(self, tmp_path, registry):
        self.build(tmp_path, registry, None)
        reply = cross_repo_requests_func(origin="awssdk", max_results=100)
        got = reasons(reply)
        assert got["app/secret"] == "no_owner_lookup"
        assert got["/app/setting"] == "not_declared_in_registry"
        assert got["mock-bucket"] == "test_double"
        assert got["lonely-bucket"] == "not_declared_in_registry"
        assert set(reply["counts"]) == {"not_found"}
        assert sum(reply["counts_by_reason"].values()) == reply["counts"]["not_found"]

    def test_dynamic_declaration_marks_the_miss(self, tmp_path, registry):
        self.build(tmp_path, registry, {
            "b.tf": (
                'resource "aws_s3_bucket" "data" {\n  bucket = "${var.env}-data"\n}\n'
            ),
        })
        got = reasons(cross_repo_requests_func(origin="awssdk", max_results=100))
        assert got["lonely-bucket"] == "declared_name_dynamic"
        assert got["data-bucket"] == "declared_name_dynamic"
        assert got["mock-bucket"] == "test_double"
        assert got["app/secret"] == "no_owner_lookup"

    def test_wrapper_module_marks_the_miss(self, tmp_path, registry):
        self.build(tmp_path, registry, {
            "m.tf": 'module "data" {\n  source = "../modules/s3_bucket"\n  name = var.n\n}\n',
        })
        got = reasons(cross_repo_requests_func(origin="awssdk", max_results=100))
        assert got["lonely-bucket"] == "declared_name_dynamic"

    def test_literal_declaration_is_not_dynamic(self, tmp_path, registry):
        self.build(tmp_path, registry, {
            "b.tf": 'resource "aws_s3_bucket" "d" {\n  bucket = "data-bucket"\n}\n',
        })
        reply = cross_repo_requests_func(origin="awssdk", max_results=100)
        got = reasons(reply)
        assert got["data-bucket"] is None
        assert got["lonely-bucket"] == "not_declared_in_registry"

    def test_status_filter_accepts_a_reason_and_old_keys_stay(self, tmp_path, registry):
        self.build(tmp_path, registry, None)
        reply = cross_repo_requests_func(
            origin="awssdk", status="no_owner_lookup", max_results=100,
        )
        assert [r["target_name"] for r in reply["results"]] == ["app/secret"]
        assert reply["counts"]["not_found"] == 5
        old = cross_repo_requests_func(origin="awssdk", status="not_found", max_results=100)
        assert old["total"] == 5
        assert all(r["status"] == "not_found" for r in old["results"])


    def test_declared_ssm_parameter_and_role_are_matched_not_missed(self, tmp_path, registry):
        make_repo(tmp_path, registry, "app", {"app.py": (
            "import boto3\n"
            'boto3.client("ssm").get_parameter(Name="/app/setting")\n'
            'boto3.client("sts").assume_role(\n'
            '    RoleArn="arn:aws:iam::123456789012:role/CopyDevAssumeRole", RoleSessionName="s")\n'
        )})
        make_repo(tmp_path, registry, "infra", {"p.tf": (
            'resource "aws_ssm_parameter" "s" {\n  name = "/app/setting"\n}\n'
            'resource "aws_iam_role" "r" {\n  name = "CopyDevAssumeRole"\n}\n'
        )})
        reply = cross_repo_requests_func(origin="awssdk", repos=["app"], max_results=100)
        status = {r["target_name"]: r["status"] for r in reply["results"]}
        assert status["/app/setting"] == "matched"
        assert status["CopyDevAssumeRole"] == "matched"


class TestDynamicNameIsDecidedPerName:
    """``declared_name_dynamic`` needs a declaration whose literal name prefix fits the row."""

    APP = (
        "import boto3\n"
        's3 = boto3.client("s3")\n'
        's3.get_object(Bucket="acme-staging-dev", Key="k")\n'
        's3.get_object(Bucket="unrelated-bucket", Key="k")\n'
        's3.get_object(Bucket="alpha-data-bucket", Key="k")\n'
    )
    TF = (
        'resource "aws_s3_bucket" "x" {\n'
        '  bucket = "acme-staging${local.region_naming}"\n'
        "}\n"
        'resource "aws_s3_bucket" "y" {\n'
        '  bucket = var.env == "prod" ? "alpha-data" : "beta${var.env}"\n'
        "}\n"
    )

    def build(self, tmp_path, registry):
        make_repo(tmp_path, registry, "app", {"app.py": self.APP})
        make_repo(tmp_path, registry, "infra", {"b.tf": self.TF})

    def test_unrelated_name_is_not_declared_prefix_name_links(self, tmp_path, registry):
        self.build(tmp_path, registry)
        reply = cross_repo_requests_func(origin="awssdk", repos=["app"], max_results=100)
        rows = {r["target_name"]: r for r in reply["results"]}
        assert rows["unrelated-bucket"]["not_found_reason"] == "not_declared_in_registry"
        linked = rows["acme-staging-dev"]
        assert linked["status"] == "matched"
        assert linked["matched_via"] == "name_template"
        assert linked["confidence"] == "low"
        assert linked["target_repo"] == "infra"
        assert "not_found_reason" not in linked
        assert reply["counts"] == {"matched": 1, "not_found": 2}

    def test_exact_branch_does_not_extend(self, tmp_path, registry):
        self.build(tmp_path, registry)
        reply = cross_repo_requests_func(origin="awssdk", repos=["app"], max_results=100)
        row = {r["target_name"]: r for r in reply["results"]}["alpha-data-bucket"]
        assert row["not_found_reason"] == "not_declared_in_registry"

    def test_prefix_compatible_name_keeps_the_dynamic_label(self, tmp_path, registry):
        make_repo(tmp_path, registry, "app", {"app.py": (
            'import boto3\nboto3.client("s3").get_object(Bucket="beta-qa", Key="k")\n'
        )})
        make_repo(tmp_path, registry, "infra", {"b.tf": self.TF})
        (row,) = cross_repo_requests_func(origin="awssdk", repos=["app"])["results"]
        # prefix "beta" is too short to link, but it still could produce the name
        assert row["not_found_reason"] == "declared_name_dynamic"
        assert row["dynamic_declared_in"] == ["infra"]

    def test_unreadable_template_keeps_the_old_label(self, tmp_path, registry):
        make_repo(tmp_path, registry, "app", {"app.py": self.APP})
        make_repo(tmp_path, registry, "infra", {
            "b.tf": 'resource "aws_s3_bucket" "x" {\n  bucket = var.name\n}\n',
        })
        reply = cross_repo_requests_func(origin="awssdk", repos=["app"], max_results=100)
        assert {r["not_found_reason"] for r in reply["results"]} == {"declared_name_dynamic"}
        assert reply["counts_by_reason"] == {"declared_name_dynamic": 3}


class TestNameTemplateScanner:
    def test_deep_nesting_is_unreadable_not_a_crash(self):
        from code_review_graph import name_templates as nt

        expr = '"a' + '${f("' * 1500 + 'x' + '")}' * 1500 + '"'
        assert nt.templates_of(expr) is None  # no RecursionError
        assert nt.compatible("anything", nt.templates_of(expr))

    def test_templates(self):
        from code_review_graph import name_templates as nt

        assert nt.templates_of('"p-${var.e}-x"') == [("p-", False)]
        assert nt.templates_of('"p"') == [("p", True)]
        assert nt.templates_of('var.e == "prod" ? "a" : "b${x}"') == [("a", True), ("b", False)]
        assert nt.templates_of("var.name") is None

    def test_large_file_with_many_blocks_is_read_fast(self, tmp_path):
        import time

        from code_review_graph import name_templates as nt

        block = (
            'resource "aws_s3_bucket" "b%d" {\n  bucket = "pre${x}"\n'
            "  tags = {\n  a = 1\n  }\n}\n"
        )
        text = "".join(block % i for i in range(9000))
        assert len(text) < 1_048_576
        path = tmp_path / "big.tf"
        path.write_text(text)
        start = time.monotonic()
        assert nt.name_expression(str(path), "aws_s3_bucket", "b8999") == '"pre${x}"'
        assert time.monotonic() - start < 1.0


def test_template_row_text_is_clean_and_bounded(tmp_path):
    from code_review_graph import name_templates as nt
    from code_review_graph.not_found_reasons import _link_by_template

    hostile = "evil-prefix-\x1b[31m\x07" + "A" * 1500
    tf = tmp_path / "b.tf"
    tf.write_text(f'resource "aws_s3_bucket" "x" {{\n  bucket = "{hostile}${{local.n}}"\n}}\n')
    expr = nt.name_expression(str(tf), "aws_s3_bucket", "x")
    decl = {
        "repo": "infra\x1b[0m", "templates": nt.templates_of(expr), "type": "aws_s3_bucket",
        "expression": expr, "where": (str(tf), 2, tmp_path),
    }
    row = {"status": "not_found", "not_found_reason": "declared_name_dynamic"}
    _link_by_template(row, decl)
    text = str(row["declared_by"]) + str(row["name_template_prefixes"]) + row["target_repo"]
    assert "\x07" not in str(row["declared_by"]) + str(row["name_template_prefixes"])
    assert "\x1b" not in str(row["declared_by"]) + str(row["name_template_prefixes"])
    assert len(row["declared_by"]["name"]) <= 200
    assert all(len(p) <= 200 for p in row["name_template_prefixes"])
    assert len(text) < 1000
