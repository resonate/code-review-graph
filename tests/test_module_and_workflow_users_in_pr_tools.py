# ruff: noqa: F811
"""Module-folder and workflow users reach ``pr_blast_radius_tool`` and ``detect_changes_tool``.

Round 17 (R1). ``get_impact_radius_tool`` adds the users of a Terraform module folder that
is linked through another of its files, and counts the ``uses:`` references to a changed
GitHub Actions workflow. The two tools that report a change without that traversal said
nothing of either, so a pull request changing a module's variables file read as reaching
nothing.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.tools.pr_tools import pr_blast_radius_func
from code_review_graph.tools.query import get_impact_radius
from code_review_graph.tools.review import detect_changes_func

from .test_impact_units import (  # noqa: F401
    MAIN_TF,
    OUTPUTS_TF,
    UNIT_HCL,
    VARIABLES_TF,
    isolated,
    workflow_repos,
)
from .test_impact_units import write as write_files


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=root, capture_output=True, text=True, check=True,
    )


@pytest.fixture()
def terraform_pull_request(isolated: Path) -> Path:  # noqa: F811
    """A module used by two units; the pull request changes only its variables file."""
    root = (isolated / "infra").resolve()
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    write_files(root, {
        "modules/queue/queue-main.tf": MAIN_TF,
        "modules/queue/queue-variables.tf": VARIABLES_TF,
        "modules/queue/queue-outputs.tf": OUTPUTS_TF,
        "live/dev/queue/terragrunt.hcl": UNIT_HCL,
        "live/prod/queue/terragrunt.hcl": UNIT_HCL,
        ".gitignore": ".code-review-graph/\n",
    })
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    (root / ".code-review-graph").mkdir()
    with GraphStore(root / ".code-review-graph" / "graph.db") as store:
        full_build(root, store)
    _git(root, "checkout", "-q", "-b", "pr")
    write_files(root, {
        "modules/queue/queue-variables.tf":
            VARIABLES_TF + 'variable "retention" {\n  type = number\n}\n',
    })
    _git(root, "commit", "-q", "-am", "pr")
    _git(root, "checkout", "-q", "main")
    return root


MODULE_UNIT = [{
    "module": "modules/queue",
    "linked_through": ["modules/queue/queue-main.tf"],
    "dependents_added": 2,
    "files_added": 2,
}]


def test_pr_blast_radius_reports_the_users_of_a_module_folder(terraform_pull_request):
    reply = pr_blast_radius_func(
        head="pr", base="main", repo_root=str(terraform_pull_request),
    )
    assert reply["status"] == "ok"
    assert reply["totals"]["reached"] == 0, "the symbol walk alone reaches no unit"
    assert reply["terraform_module_units"] == MODULE_UNIT
    assert "Terraform module users: 2 node(s) in 2 file(s)" in reply["summary"]
    same = get_impact_radius(
        changed_files=["modules/queue/queue-variables.tf"],
        repo_root=str(terraform_pull_request),
    )
    assert reply["impact_risk"] == same["risk"]
    assert reply["terraform_module_units"] == same["terraform_module_units"]


def test_detect_changes_reports_the_users_of_a_module_folder(terraform_pull_request):
    for args in (
        {"changed_files": ["modules/queue/queue-variables.tf"]},
        {"head": "pr", "base": "main"},
    ):
        for detail_level in ("standard", "minimal"):
            reply = detect_changes_func(
                repo_root=str(terraform_pull_request), detail_level=detail_level, **args,
            )
            assert reply["status"] == "ok", reply
            assert reply["terraform_module_units"] == MODULE_UNIT
            assert reply["impact_risk"] == "low"
            assert "terraform_module_units" in reply["summary"]
            assert isinstance(reply["risk_score"], float), "the symbol score keeps its meaning"


def test_changing_the_linking_file_adds_no_unit_fields(terraform_pull_request):
    reply = detect_changes_func(
        changed_files=["modules/queue/queue-main.tf", "live/dev/queue/terragrunt.hcl"],
        repo_root=str(terraform_pull_request),
    )
    assert reply["status"] == "ok"
    for key in ("terraform_module_units", "workflow_users", "impact_risk"):
        assert key not in reply


def test_detect_changes_counts_the_users_of_a_changed_workflow(workflow_repos):  # noqa: F811
    same = get_impact_radius(
        changed_files=[".github/workflows/ci.yml"], max_depth=2, repo_root=str(workflow_repos),
    )
    for detail_level in ("standard", "minimal"):
        reply = detect_changes_func(
            changed_files=[".github/workflows/ci.yml"], repo_root=str(workflow_repos),
            detail_level=detail_level,
        )
        assert reply["status"] == "ok", reply
        users = reply["workflow_users"]
        assert users == same["workflow_users"]
        assert (users["other_repos"]["total"], users["other_repos"]["repo_count"]) == (21, 7)
        assert reply["impact_risk"] == same["risk"] == "high"
        assert "21 reference(s) in 7 other registered repo(s)" in reply["summary"]


def test_pr_blast_radius_counts_the_users_of_a_changed_workflow(workflow_repos):  # noqa: F811
    root = workflow_repos
    _git(root, "init", "-q", "-b", "main")
    (root / ".gitignore").write_text(".code-review-graph/\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    _git(root, "checkout", "-q", "-b", "pr")
    path = root / ".github" / "workflows" / "ci.yml"
    path.write_text(path.read_text(encoding="utf-8") + "      - run: echo more\n", "utf-8")
    _git(root, "commit", "-q", "-am", "pr")
    _git(root, "checkout", "-q", "main")
    reply = pr_blast_radius_func(head="pr", base="main", repo_root=str(root))
    assert reply["status"] == "ok", reply
    users = reply["workflow_users"]
    assert users["in_this_repo"] == 1
    assert users["references"] == [{
        "file": ".github/workflows/self.yml", "line": 5, "uses": ".github/workflows/ci.yml",
    }]
    assert users["other_repos"]["total"] == 21
    assert reply["impact_risk"] == "high"
    assert "Workflow users: 21 reference(s)" in reply["summary"]
    assert "terraform_module_units" not in reply


def test_the_compact_impact_risk_counts_the_workflow_users_too(workflow_repos):  # noqa: F811
    risks = {
        detail_level: get_impact_radius(
            changed_files=[".github/workflows/ci.yml"], max_depth=1,
            repo_root=str(workflow_repos), detail_level=detail_level,
        )["risk"]
        for detail_level in ("standard", "compact", "minimal")
    }
    assert risks == {"standard": "high", "compact": "high", "minimal": "high"}
