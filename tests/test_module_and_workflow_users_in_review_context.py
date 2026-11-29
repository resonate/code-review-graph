# ruff: noqa: F811
"""Module-folder and workflow users reach ``get_review_context_tool`` and ``--details impact``.

Round 17 (R1b). ``get_review_context`` set its risk from the edge traversal alone, and the
``impact`` section of ``detect-changes --details`` (the GitHub Action comment) counted the
same radius, so a change to a Terraform module's variables file, or to a reusable workflow
many repos use, read as contained. Both now add the dependents
``get_impact_radius_tool`` adds, and nothing is traversed twice for other changes.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from code_review_graph.change_details import MAX_ROWS, build_change_details
from code_review_graph.changes import analyze_changes
from code_review_graph.graph import GraphStore
from code_review_graph.parser import normalize_file_path
from code_review_graph.tools import query as query_module
from code_review_graph.tools.query import get_impact_radius
from code_review_graph.tools.review import get_review_context

from .test_impact_units import isolated, terraform_repo, workflow_repos  # noqa: F401

VARIABLES = "modules/queue/queue-variables.tf"
MODULE_UNIT = [{
    "module": "modules/queue",
    "linked_through": ["modules/queue/queue-main.tf"],
    "dependents_added": 2,
    "files_added": 2,
}]
UNITS = ["live/dev/queue/terragrunt.hcl", "live/prod/queue/terragrunt.hcl"]


def _renderer():
    path = Path(__file__).resolve().parent.parent / "scripts" / "render_pr_comment.py"
    spec = importlib.util.spec_from_file_location("render_pr_comment_r1b", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _impact_section(root: Path, files: list[str], *, with_root: bool = True) -> dict:
    changed = [normalize_file_path(root / f) for f in files]
    with GraphStore(root / ".code-review-graph" / "graph.db") as store:
        report = analyze_changes(store, changed, repo_root=str(root))
        return build_change_details(
            store, report, ("impact",), changed_files=changed,
            repo_root=root if with_root else None,
        )["impact"]


def _relative(paths: list[str], root: Path) -> list[str]:
    return sorted(
        str(Path(p).relative_to(root)) if Path(p).is_absolute() else p for p in paths
    )


# ------------------------------------------------------------------ get_review_context


@pytest.mark.parametrize("detail_level", ["minimal", "standard"])
def test_review_context_adds_the_users_of_a_module_folder(terraform_repo, detail_level):
    reply = get_review_context(
        changed_files=[VARIABLES], repo_root=str(terraform_repo), detail_level=detail_level,
        include_source=False,
    )
    assert reply["status"] == "ok", reply
    assert reply["terraform_module_units"] == MODULE_UNIT
    assert "Terraform module users: 2 node(s) in 2 file(s)" in reply["summary"]
    same = get_impact_radius(changed_files=[VARIABLES], repo_root=str(terraform_repo))
    assert reply["risk"] == same["risk"]
    assert "impact_risk" not in reply, "the reply has one risk field"
    if detail_level == "minimal":
        assert reply["impacted_file_count"] == len(same["impacted_files"])
    else:
        context = reply["context"]
        assert [f for f in _relative(context["impacted_files"], terraform_repo) if f in UNITS] \
            == UNITS
        assert context["graph"]["impacted_nodes_total"] == same["total_impacted"]


def test_review_context_of_the_linking_file_is_unchanged(terraform_repo, monkeypatch):
    """Nothing to add: no field, and no second traversal."""
    calls: list[int] = []
    real = query_module.extend_with_module_units
    monkeypatch.setattr(
        query_module, "extend_with_module_units",
        lambda *a, **k: calls.append(1) or real(*a, **k),
    )
    reply = get_review_context(
        changed_files=["modules/queue/queue-main.tf"], repo_root=str(terraform_repo),
        include_source=False,
    )
    assert reply["status"] == "ok"
    assert calls == [], "the gate must stop before any extension work"
    for key in ("terraform_module_units", "workflow_users", "impact_risk"):
        assert key not in reply
    assert [
        f for f in _relative(reply["context"]["impacted_files"], terraform_repo) if f in UNITS
    ] == UNITS


@pytest.mark.parametrize("detail_level", ["minimal", "standard"])
def test_review_context_risk_counts_the_users_of_a_changed_workflow(
    workflow_repos, detail_level,
):
    reply = get_review_context(
        changed_files=[".github/workflows/ci.yml"], repo_root=str(workflow_repos),
        detail_level=detail_level, include_source=False,
    )
    assert reply["status"] == "ok", reply
    same = get_impact_radius(
        changed_files=[".github/workflows/ci.yml"], repo_root=str(workflow_repos),
    )
    assert reply["workflow_users"] == same["workflow_users"]
    assert reply["workflow_users"]["other_repos"]["total"] == 21
    # One file in this repo uses it: on the traversal alone that is "low".
    assert reply["risk"] == same["risk"] == "high"
    assert "21 reference(s) in 7 other registered repo(s)" in reply["summary"]


def test_review_context_survives_a_failing_unit_lookup(terraform_repo, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("no registry")

    monkeypatch.setattr(query_module, "extend_impact_with_units", boom)
    reply = get_review_context(
        changed_files=[VARIABLES], repo_root=str(terraform_repo), include_source=False,
    )
    assert reply["status"] == "ok"
    assert "terraform_module_units" not in reply


# ------------------------------------------------------------------ detect-changes --details


def test_the_impact_section_counts_the_users_of_a_module_folder(terraform_repo):
    before = _impact_section(terraform_repo, [VARIABLES], with_root=False)
    assert "module_units" not in before
    section = _impact_section(terraform_repo, [VARIABLES])
    assert section["module_units"] == MODULE_UNIT
    assert section["module_units_total"] == 1
    assert section["impacted_nodes"] == before["impacted_nodes"] + 2
    assert section["impacted_files"] == before["impacted_files"] + 2
    assert [
        f for f in _relative([row["file_path"] for row in section["top_files"]], terraform_repo)
        if f in UNITS
    ] == UNITS
    same = get_impact_radius(changed_files=[VARIABLES], repo_root=str(terraform_repo))
    assert section["impact_risk"] == same["risk"]
    assert "workflow_users" not in section


def test_the_impact_section_of_other_changes_has_no_new_key(terraform_repo):
    section = _impact_section(terraform_repo, ["modules/queue/queue-main.tf"])
    assert set(section) == {
        "depth", "impacted_nodes", "impacted_files", "truncated", "top_files", "callers",
    }


def test_the_impact_section_counts_the_users_of_a_changed_workflow(workflow_repos):
    section = _impact_section(workflow_repos, [".github/workflows/ci.yml"])
    users = section["workflow_users"]
    assert users["in_this_repo"] == 1
    assert users["references"] == [{
        "file": ".github/workflows/self.yml", "line": 5, "uses": ".github/workflows/ci.yml",
    }]
    assert (users["other_repo_references"], users["other_repo_count"]) == (21, 7)
    assert users["other_repos_checked"] is True and users["other_repos_complete"] is True
    assert users["repos"][0] == {"repo": "app0", "references": 3}
    assert section["impact_risk"] == "high"
    assert "module_units" not in section


def test_the_unit_rows_are_cut_to_max_rows(terraform_repo, monkeypatch):
    unit = {"module": "m", "linked_through": [f"m/f{i}.tf" for i in range(40)],
            "dependents_added": 1, "files_added": 1}
    fields = {
        "impact_risk": "high",
        "terraform_module_units": [dict(unit, module=f"m{i}") for i in range(40)],
        "workflow_users": {
            "in_this_repo": 40,
            "references": [{"file": f"w{i}.yml", "line": i, "uses": "ci.yml"} for i in range(40)],
            "other_repos": {
                "total": 400, "repo_count": 40, "complete": False,
                "repos": [{"repo": f"r{i}", "references": 10} for i in range(40)],
            },
        },
    }
    monkeypatch.setattr(
        query_module, "extend_impact_with_units", lambda store, root, files, found, *a: (
            found, fields, "",
        ),
    )
    section = _impact_section(terraform_repo, [VARIABLES])
    assert len(section["module_units"]) == MAX_ROWS and section["module_units_total"] == 40
    assert all(len(row["linked_through"]) == MAX_ROWS for row in section["module_units"])
    users = section["workflow_users"]
    assert len(users["references"]) == MAX_ROWS and users["in_this_repo"] == 40
    assert len(users["repos"]) == MAX_ROWS and users["other_repo_count"] == 40
    assert users["other_repos_complete"] is False

    lines = _renderer()._section_impact(section)
    text = "\n".join(lines)
    assert "...and 35 more module(s)" in text
    assert "at least 400 reference(s) in 40 other registered repo(s)" in text
    assert "...and 35 more reference(s)" in text and "...and 35 more repo(s)" in text
    assert len(lines) < 45, "three lists of five rows, their headings and the counts"


def test_the_renderer_shows_the_unit_rows_and_ignores_their_absence(workflow_repos):
    render = _renderer()
    plain = render._section_impact({"depth": 2, "impacted_nodes": 3, "impacted_files": 1})
    assert not any("workflow" in line or "Terraform" in line for line in plain)
    text = "\n".join(render._section_impact(
        _impact_section(workflow_repos, [".github/workflows/ci.yml"]),
    ))
    assert "1 reference(s) in this repo, 21 reference(s) in 7 other registered repo(s)" in text
    assert "Impact risk with these dependents: **high**." in text
    unregistered = dict(
        _impact_section(workflow_repos, [".github/workflows/ci.yml"]),
    )
    unregistered["workflow_users"] = dict(
        unregistered["workflow_users"], other_repos_checked=False,
    )
    assert "other repos not counted" in "\n".join(render._section_impact(unregistered))


def test_a_failing_unit_lookup_leaves_the_section_as_it_was(terraform_repo, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("no registry")

    plain = _impact_section(terraform_repo, [VARIABLES], with_root=False)
    monkeypatch.setattr(query_module, "extend_impact_with_units", boom)
    assert _impact_section(terraform_repo, [VARIABLES]) == plain
