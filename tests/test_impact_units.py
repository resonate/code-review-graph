"""Dependents the edge traversal cannot reach are still in the blast radius.

A Terraform module is used through one of its files, so a change to another file of the
folder had no importer; a reusable GitHub Actions workflow is named by a ``uses:`` string
that points outside the graph, so a change to it read as "low risk, real absence".
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.impact_units import uses_path_of
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser
from code_review_graph.registry import Registry
from code_review_graph.tools.query import get_impact_radius

MAIN_TF = '''resource "aws_sqs_queue" "jobs" {
  name = var.queue_name
}
'''
VARIABLES_TF = '''variable "queue_name" {
  type = string
}
'''
OUTPUTS_TF = '''output "queue_arn" {
  value = aws_sqs_queue.jobs.arn
}
'''
UNIT_HCL = '''terraform {
  source = "${get_repo_root()}/modules//queue"
}

inputs = {
  queue_name = "jobs"
}
'''
LONELY_TF = '''variable "unused" {
  type = string
}
'''


def write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("CRG_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CRG_DATA_DIR", raising=False)
    monkeypatch.setenv("CRG_PARSE_EXECUTOR", "thread")
    return tmp_path


@pytest.fixture
def terraform_repo(isolated: Path) -> Path:
    root = (isolated / "infra").resolve()
    write(root, {
        "modules/queue/queue-main.tf": MAIN_TF,
        "modules/queue/queue-variables.tf": VARIABLES_TF,
        "modules/queue/queue-outputs.tf": OUTPUTS_TF,
        "modules/lonely/variables.tf": LONELY_TF,
        "live/dev/queue/terragrunt.hcl": UNIT_HCL,
        "live/prod/queue/terragrunt.hcl": UNIT_HCL,
    })
    (root / ".git").mkdir()
    directory = root / ".code-review-graph"
    directory.mkdir()
    with GraphStore(directory / "graph.db") as store:
        full_build(root, store)
    return root


UNITS = ["live/dev/queue/terragrunt.hcl", "live/prod/queue/terragrunt.hcl"]


def relative_files(reply: dict, root: Path) -> list[str]:
    return sorted(
        str(Path(p).relative_to(root)) if Path(p).is_absolute() else p
        for p in reply["impacted_files"]
    )


@pytest.mark.parametrize("changed", ["modules/queue/queue-variables.tf",
                                     "modules/queue/queue-outputs.tf"])
def test_module_file_change_reaches_the_units_that_use_the_module(terraform_repo, changed):
    main = get_impact_radius(
        changed_files=["modules/queue/queue-main.tf"], max_depth=1,
        repo_root=str(terraform_repo),
    )
    assert [f for f in relative_files(main, terraform_repo) if f in UNITS] == UNITS, (
        "the fixture must link the units to the module's main file"
    )
    assert "terraform_module_units" not in main

    reply = get_impact_radius(
        changed_files=[changed], max_depth=1, repo_root=str(terraform_repo),
    )
    assert [f for f in relative_files(reply, terraform_repo) if f in UNITS] == UNITS
    assert reply["terraform_module_units"] == [{
        "module": "modules/queue",
        "linked_through": ["modules/queue/queue-main.tf"],
        "dependents_added": 2,
        "files_added": 2,
    }]
    assert "terraform_module_units" in reply["summary"]
    through = [n for n in reply["impacted_nodes"] if n.get("reached_through")]
    assert sorted(Path(n["file_path"]).parent.parent.name for n in through) == ["dev", "prod"]
    assert all(n["reached_through"] == "terraform_module_folder" for n in through)
    assert reply["total_impacted"] == len(reply["impacted_nodes"])


def test_module_units_reach_compact_and_minimal_replies(terraform_repo):
    compact = get_impact_radius(
        changed_files=["modules/queue/queue-variables.tf"], max_depth=1,
        repo_root=str(terraform_repo), detail_level="compact",
    )
    assert [f for f in compact["impacted_files"] if f in UNITS] == UNITS
    assert compact["terraform_module_units"][0]["dependents_added"] == 2
    minimal = get_impact_radius(
        changed_files=["modules/queue/queue-variables.tf"], max_depth=1,
        repo_root=str(terraform_repo), detail_level="minimal",
    )
    assert minimal["terraform_module_units"][0]["files_added"] == 2
    assert minimal["impacted_file_count"] >= 2


def test_changing_the_linking_file_too_adds_nothing_twice(terraform_repo):
    reply = get_impact_radius(
        changed_files=["modules/queue/queue-main.tf", "modules/queue/queue-variables.tf"],
        max_depth=1, repo_root=str(terraform_repo),
    )
    assert "terraform_module_units" not in reply
    assert [f for f in relative_files(reply, terraform_repo) if f in UNITS] == UNITS


def test_module_nobody_uses_stays_an_empty_radius(terraform_repo):
    reply = get_impact_radius(
        changed_files=["modules/lonely/variables.tf"], max_depth=1,
        repo_root=str(terraform_repo),
    )
    assert reply["total_impacted"] == 0
    assert "terraform_module_units" not in reply
    assert "workflow_users" not in reply


# --- GitHub Actions ---------------------------------------------------------------------

TEMPLATE = (
    "name: ci\non:\n  workflow_call:\njobs:\n  j:\n    runs-on: ubuntu-latest\n"
    "    steps:\n      - run: echo hi\n"
)
ACTION = "name: setup\nruns:\n  using: composite\n  steps:\n    - run: echo hi\n      shell: bash\n"
SELF_USER = (
    "name: self\non: push\njobs:\n  build:\n"
    "    uses: acme/workflow-templates/.github/workflows/ci.yml@main\n"
)
OTHER_SELF = (
    "name: other\non: push\njobs:\n  build:\n"
    "    uses: acme/workflow-templates/.github/workflows/other.yml@main\n"
    "  third:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@v4\n"
)


def caller(jobs: int) -> str:
    text = "name: ci\non: push\njobs:\n"
    for i in range(jobs):
        text += f"  job{i}:\n    uses: acme/workflow-templates/.github/workflows/ci.yml@v{i}\n"
    text += (
        "  steps-job:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - uses: acme/workflow-templates/.github/actions/setup@v3\n"
        "      - uses: acme/elsewhere/.github/workflows/ci.yml@v1\n"
    )
    return text


def make_repo(tmp_path: Path, name: str, files: dict[str, str], registry: Registry | None) -> Path:
    root = (tmp_path / name).resolve()
    write(root, files)
    directory = root / ".code-review-graph"
    directory.mkdir(parents=True, exist_ok=True)
    parser = CodeParser(root)
    with GraphStore(directory / "graph.db") as store:
        for rel in files:
            nodes, edges = parser.parse_file(root / rel)
            store.store_file_nodes_edges(str(root / rel), nodes, edges)
    if registry is not None:
        registry.register(str(root), alias=name)
    return root


TEMPLATE_FILES = {
    ".github/workflows/ci.yml": TEMPLATE,
    ".github/workflows/other.yml": TEMPLATE,
    ".github/workflows/unused.yml": TEMPLATE,
    ".github/workflows/self.yml": SELF_USER,
    ".github/workflows/other-user.yml": OTHER_SELF,
    ".github/actions/setup/action.yml": ACTION,
}


@pytest.fixture
def workflow_repos(isolated: Path) -> Path:
    registry = Registry()
    for i in range(7):
        make_repo(isolated, f"app{i}", {".github/workflows/ci.yml": caller(3)}, registry)
    return make_repo(isolated, "workflow-templates", TEMPLATE_FILES, registry)


def test_uses_path_of_names_workflows_and_actions():
    assert uses_path_of(".github/workflows/ci.yml") == ".github/workflows/ci.yml"
    assert uses_path_of(".github/workflows/ci.yaml") == ".github/workflows/ci.yaml"
    assert uses_path_of(".github/actions/setup/action.yml") == ".github/actions/setup"
    assert uses_path_of("action.yml") == ""
    assert uses_path_of(".github/workflows/nested/ci.yml") is None
    assert uses_path_of(".github/dependabot.yml") is None
    assert uses_path_of("src/app.py") is None


@pytest.mark.parametrize("detail_level", ["standard", "compact", "minimal"])
def test_changed_reusable_workflow_counts_its_users(workflow_repos, detail_level):
    reply = get_impact_radius(
        changed_files=[".github/workflows/ci.yml"], max_depth=1,
        repo_root=str(workflow_repos), detail_level=detail_level,
    )
    users = reply["workflow_users"]
    assert users["in_this_repo"] == 1
    assert users["references"] == [{
        "file": ".github/workflows/self.yml", "line": 5, "uses": ".github/workflows/ci.yml",
    }]
    others = users["other_repos"]
    assert (others["total"], others["repo_count"], others["complete"]) == (21, 7, True)
    assert others["repos"][0] == {"repo": "app0", "references": 3}
    assert 'origin="workflow"' in users["note"] and "workflow-templates" in users["note"]
    assert "21 reference(s) in 7 other registered repo(s)" in reply["summary"]
    assert "real absence" not in reply.get("confidence", "")
    if detail_level != "compact":
        assert reply["risk"] == "high"
    if detail_level == "minimal":
        assert reply["impacted_file_count"] == 1
    else:
        assert [Path(p).name for p in reply["impacted_files"]] == ["self.yml"]


def test_changed_action_counts_the_references_to_its_folder(workflow_repos):
    reply = get_impact_radius(
        changed_files=[".github/actions/setup/action.yml"], max_depth=1,
        repo_root=str(workflow_repos),
    )
    others = reply["workflow_users"]["other_repos"]
    assert (others["total"], others["repo_count"]) == (7, 7)
    assert reply["workflow_users"]["in_this_repo"] == 0
    assert reply["risk"] == "medium"
    assert reply["confidence"].startswith("the impacted count covers this repo only")


def test_workflow_nobody_uses_keeps_its_all_clear(workflow_repos):
    reply = get_impact_radius(
        changed_files=[".github/workflows/unused.yml"], max_depth=1,
        repo_root=str(workflow_repos),
    )
    assert reply["total_impacted"] == 0
    assert reply["risk"] == "low"
    assert reply["workflow_users"]["other_repos"]["total"] == 0
    assert "note" not in reply["workflow_users"]
    assert "Workflow users" not in reply["summary"]


def test_third_party_action_is_never_an_in_repo_user(isolated):
    # ``actions/checkout`` names no file of a repo that happens to be called ``checkout``.
    root = make_repo(isolated, "checkout", {
        "action.yml": ACTION,
        ".github/workflows/ci.yml": OTHER_SELF,
    }, Registry())
    reply = get_impact_radius(changed_files=["action.yml"], max_depth=1, repo_root=str(root))
    assert reply["workflow_users"]["in_this_repo"] == 0
    assert reply["total_impacted"] == 0


def test_unregistered_repo_says_other_repos_were_not_counted(isolated):
    root = make_repo(isolated, "workflow-templates", TEMPLATE_FILES, None)
    reply = get_impact_radius(
        changed_files=[".github/workflows/unused.yml"], max_depth=1, repo_root=str(root),
    )
    assert reply["total_impacted"] == 0
    assert reply["workflow_users"]["other_repos"] is None
    assert "real absence" not in reply.get("confidence", "")
    assert "not in the multi-repo registry" in reply["confidence"]
    assert reply["risk"] == "low"


def test_non_workflow_yaml_gets_no_workflow_users(workflow_repos):
    write(workflow_repos, {"config/app.yml": "a: 1\n"})
    reply = get_impact_radius(
        changed_files=[".github/workflows/self.yml"], max_depth=1,
        repo_root=str(workflow_repos),
    )
    # A caller workflow is itself a workflow file, so it is checked and has no users.
    assert reply["workflow_users"]["other_repos"]["total"] == 0
    assert reply["workflow_users"]["in_this_repo"] == 0
