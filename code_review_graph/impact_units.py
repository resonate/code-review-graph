"""Dependents of a changed file that the edge traversal cannot reach on its own.

Read-only and computed at query time; nothing here is stored in a graph.

* A Terraform module is a folder of ``.tf`` files, but a Terragrunt unit or a ``module``
  block is linked to one file of it (the main file). A change to another file of the folder
  (``variables.tf``) then has no importer. :func:`extend_with_module_units` treats the
  folder's ``.tf`` files as one unit: it adds what depends on the files the module is linked
  through.
* A reusable GitHub Actions workflow or an action is named by a ``uses:`` string that is
  stored as ``external:github-actions:<owner>/<repo>/<path>``, never as an edge to the file.
  :func:`workflow_users_in_graph` joins those strings of the same repo back to the changed
  file, and :func:`workflow_users_in_registry` counts the users in the other registered
  repos (what ``cross_repo_requests_tool origin="workflow"`` lists).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from .constants import IMPACT_DEFAULT_EDGE_WEIGHT, IMPACT_EDGE_WEIGHTS
from .graph import GraphNode, GraphStore
from .infra_references import EXTERNAL_GITHUB_ACTIONS_PREFIX

logger = logging.getLogger(__name__)

_TF_SUFFIXES = (".tf", ".tf.json")
#: The edges that link a module's user to one file of the module.
_MODULE_LINK_KIND = "IMPORTS_FROM"
#: Result key the module-unit notes travel under (the result is cached as one value).
MODULE_UNITS_KEY = "terraform_module_units"
#: Result key naming the nodes that were reached through a module unit.
MODULE_UNIT_NODES_KEY = "terraform_module_unit_nodes"
#: Result key of the in-repo ``uses`` references that name a changed workflow or action.
WORKFLOW_USERS_KEY = "workflow_users_in_repo"
#: Owners whose actions are never this repo's, whatever the repo is called.
_THIRD_PARTY_OWNERS = frozenset({
    "actions", "aws-actions", "docker", "hashicorp", "github", "azure",
    "google-github-actions", "sonarsource", "peter-evans", "softprops",
})
#: How long the count of users in other repos may take before it stops and says so.
WORKFLOW_USERS_BUDGET_SECONDS = 3.0
_ACTION_FILES = ("action.yml", "action.yaml")
_MAX_REPOS_LISTED = 10


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _is_tf(path: str) -> bool:
    return path.endswith(_TF_SUFFIXES)


def _folder(path: str) -> str:
    return path.replace("\\", "/").rpartition("/")[0]


# --- Terraform module folders -----------------------------------------------------------


def module_link_files(store: GraphStore, changed_files: list[str]) -> dict[str, list[str]]:
    """Per module folder of a changed ``.tf`` file: the sibling files the module is used through.

    A sibling counts when it is a ``.tf`` file directly in the same folder, is not itself
    changed, and a file outside the folder imports it. Folders with no such file are left out.
    """
    changed = set(changed_files)
    folders = sorted({_folder(f) for f in changed_files if _is_tf(f) and _folder(f)})
    found: dict[str, list[str]] = {}
    for folder in folders:
        rows = store._conn.execute(
            "SELECT file_path FROM nodes WHERE kind = 'File' AND file_path LIKE ? ESCAPE '\\'",
            (_like_escape(folder) + "/%",),
        ).fetchall()
        siblings = sorted(
            path for (path,) in rows
            if _is_tf(path) and _folder(path) == folder and path not in changed
        )
        linked: list[str] = []
        for sibling in siblings:
            sources = store._conn.execute(
                "SELECT DISTINCT file_path FROM edges WHERE kind = ? AND target_qualified = ?",
                (_MODULE_LINK_KIND, sibling),
            ).fetchall()
            if any(source and _folder(source) != folder for (source,) in sources):
                linked.append(sibling)
        if linked:
            found[folder] = linked
    return found


def extend_with_module_units(
    store: GraphStore,
    result: dict[str, Any],
    changed_files: list[str],
    max_depth: int,
    max_nodes: int,
    resolution: str,
) -> dict[str, Any]:
    """*result* plus what depends on the module folders of the changed ``.tf`` files.

    Returns *result* itself when no changed file is a ``.tf`` file of a module that is used
    through another of its files. Otherwise a new dict: the nodes outside the folder that
    the linking files reach (same depth, budget and resolution) are added, ranked with the
    rest, and ``terraform_module_units`` says which folder and file brought how many.
    """
    try:
        links = module_link_files(store, changed_files)
    except sqlite3.Error:
        logger.debug("Could not read Terraform module folders", exc_info=True)
        return result
    if not links:
        return result

    known = {n.qualified_name for n in result["changed_nodes"]}
    known |= {n.qualified_name for n in result["impacted_nodes"]}
    nodes: list[GraphNode] = list(result["impacted_nodes"])
    scores: dict[str, float] = dict(result.get("impact_scores", {}))
    edges = list(result["edges"])
    edge_ids = {e.id for e in edges}
    added_names: set[str] = set()
    notes: list[dict[str, Any]] = []
    truncated = bool(result["truncated"])
    for folder, linked in links.items():
        through = store.get_impact_radius(
            linked, max_depth=max_depth, max_nodes=max_nodes, resolution=resolution,
        )
        fresh = [
            n for n in through["impacted_nodes"]
            if n.qualified_name not in known and _folder(n.file_path) != folder
        ]
        truncated = truncated or bool(through["truncated"])
        fresh_names = {n.qualified_name for n in fresh}
        for node in fresh:
            scores[node.qualified_name] = through.get("impact_scores", {}).get(
                node.qualified_name, 0.0,
            )
        for edge in through["edges"]:
            if edge.source_qualified in fresh_names and edge.id not in edge_ids:
                edges.append(edge)
                edge_ids.add(edge.id)
        nodes.extend(fresh)
        known |= fresh_names
        added_names |= fresh_names
        notes.append({
            "module": folder,
            "linked_through": linked,
            "dependents_added": len(fresh),
            "files_added": len({n.file_path for n in fresh}),
        })
    if not added_names:
        return result

    nodes.sort(key=lambda n: (-scores.get(n.qualified_name, 0.0), n.qualified_name))
    total = result["total_impacted"] + len(added_names)
    if len(nodes) > max_nodes:
        nodes = nodes[:max_nodes]
        truncated = True
    kept = {n.qualified_name for n in nodes}
    return {
        **result,
        "impacted_nodes": nodes,
        "impacted_files": list({n.file_path for n in nodes}),
        "edges": edges,
        "truncated": truncated,
        "total_impacted": total,
        "impact_scores": {qn: score for qn, score in scores.items() if qn in kept},
        MODULE_UNITS_KEY: notes,
        MODULE_UNIT_NODES_KEY: added_names & kept,
    }


def module_unit_sentence(notes: list[dict[str, Any]]) -> str:
    """One summary line for the nodes a module folder brought in."""
    added = sum(n["dependents_added"] for n in notes)
    return (
        f"  - {added} of the impacted nodes depend on the Terraform module folder of a "
        "changed file through another file of that folder (terraform_module_units)"
    )


# --- GitHub Actions workflows and actions -----------------------------------------------


def uses_path_of(relative: str) -> Optional[str]:
    """The ``uses:`` path that names the repo-relative file *relative*, or ``None``.

    A reusable workflow is named by its own path; an action by the folder of its
    ``action.yml`` (the empty path for an action at the repo root).
    """
    path = PurePosixPath(relative.replace("\\", "/"))
    if path.suffix not in (".yml", ".yaml"):
        return None
    parts = path.parts
    if len(parts) == 3 and parts[0] == ".github" and parts[1] == "workflows":
        return path.as_posix()
    if path.name in _ACTION_FILES:
        return "" if len(parts) == 1 else path.parent.as_posix()
    return None


def _uses_rows(store: GraphStore, uses_path: str) -> list[tuple[str, int, str]]:
    """``(file, line, owner_repo)`` of every ``uses`` edge whose path is exactly *uses_path*."""
    if uses_path:
        pattern = _like_escape(EXTERNAL_GITHUB_ACTIONS_PREFIX) + "%/" + _like_escape(uses_path)
    else:
        pattern = _like_escape(EXTERNAL_GITHUB_ACTIONS_PREFIX) + "%"
    rows = store._conn.execute(
        "SELECT source_qualified, file_path, line, extra FROM edges "
        "WHERE kind = 'IMPORTS_FROM' AND target_qualified LIKE ? ESCAPE '\\'",
        (pattern,),
    ).fetchall()
    out: list[tuple[str, int, str]] = []
    for source, file_path, line, extra in rows:
        try:
            info = json.loads(extra or "{}")
        except ValueError:
            continue
        owner_repo = info.get("owner_repo")
        if (
            info.get("kind") in ("action", "reusable_workflow") and owner_repo
            and (info.get("path") or "") == uses_path
        ):
            out.append((file_path or source, int(line or 0), str(owner_repo)))
    return out


def workflow_users_in_graph(
    store: GraphStore, repo_names: set[str], uses_path: str, changed_file: str,
) -> list[tuple[str, int]]:
    """``(file, line)`` of the ``uses`` references in this graph that name *changed_file*.

    A reference counts when its repo part is one of *repo_names* (compared without case) and
    its path is exactly *uses_path*. The changed file itself is never its own user.
    """
    wanted = {name.lower() for name in repo_names if name}
    users = {
        (file_path, line)
        for file_path, line, owner_repo in _uses_rows(store, uses_path)
        if owner_repo.rsplit("/", 1)[-1].lower() in wanted
        and owner_repo.split("/", 1)[0].lower() not in _THIRD_PARTY_OWNERS
        and file_path != changed_file
    }
    return sorted(users)


def extend_with_workflow_users(
    store: GraphStore,
    result: dict[str, Any],
    targets: dict[str, str],
    repo_names: set[str],
    max_nodes: int,
) -> dict[str, Any]:
    """*result* plus the files of this repo whose ``uses:`` names a changed workflow or action.

    *targets* maps a changed file (as stored in the graph) to its ``uses`` path. Returns
    *result* itself when no file of the graph uses one. The user files are added as impacted
    ``File`` nodes with the score of an import hop, and ``workflow_users_in_repo`` lists
    each reference (``file``, ``line``, ``uses`` for the changed file it names).
    """
    references: list[dict[str, Any]] = []
    try:
        for changed_file, uses_path in sorted(targets.items()):
            for file_path, line in workflow_users_in_graph(
                store, repo_names, uses_path, changed_file,
            ):
                references.append({"file": file_path, "line": line, "uses": changed_file})
    except sqlite3.Error:
        logger.debug("Could not read workflow references", exc_info=True)
        return result
    if not references:
        return result

    known = {n.qualified_name for n in result["changed_nodes"]}
    known |= {n.qualified_name for n in result["impacted_nodes"]}
    changed_paths = {n.file_path for n in result["changed_nodes"]}
    nodes: list[GraphNode] = list(result["impacted_nodes"])
    scores: dict[str, float] = dict(result.get("impact_scores", {}))
    weight = IMPACT_EDGE_WEIGHTS.get("IMPORTS_FROM", IMPACT_DEFAULT_EDGE_WEIGHT)
    added = 0
    for file_path in sorted({ref["file"] for ref in references}):
        if file_path in known or file_path in changed_paths:
            continue
        node = store.get_node(file_path)
        if node is None or node.kind != "File":
            continue
        nodes.append(node)
        known.add(file_path)
        scores[file_path] = round(float(weight), 4)
        added += 1
    out = {**result, WORKFLOW_USERS_KEY: references}
    if not added:
        return out
    nodes.sort(key=lambda n: (-scores.get(n.qualified_name, 0.0), n.qualified_name))
    truncated = bool(result["truncated"])
    if len(nodes) > max_nodes:
        nodes = nodes[:max_nodes]
        truncated = True
    kept = {n.qualified_name for n in nodes}
    out.update({
        "impacted_nodes": nodes,
        "impacted_files": list({n.file_path for n in nodes}),
        "truncated": truncated,
        "total_impacted": result["total_impacted"] + added,
        "impact_scores": {qn: score for qn, score in scores.items() if qn in kept},
    })
    return out


def workflow_users_in_registry(
    root: Path, uses_paths: list[str], budget: float = WORKFLOW_USERS_BUDGET_SECONDS,
) -> Optional[dict[str, Any]]:
    """Users of *uses_paths* of the repo at *root* in the other registered repos.

    ``None`` when the repo is not registered, so nothing can be said. Otherwise ``total``
    references in ``repo_count`` repos, the busiest repos, ``repos_searched``,
    ``repos_unreadable`` and ``complete`` (``False`` when the time budget ran out, in which
    case ``total`` is a lower bound). Uses the references the cross-repo workflow join
    keeps per graph file, and its rule for which registered repo a reference names.
    """
    from .constants import cross_repo_workers
    from .registry import Registry
    from .repo_aliases import RepoNameResolver
    from .tools import registry_tools as rt
    from .workflow_links import read_uses_edges

    try:
        all_repos = Registry().list_repos()
    except (OSError, ValueError):
        return None
    resolved_root = root.resolve()
    own = [
        i for i, entry in enumerate(all_repos)
        if Path(str(entry.get("path", ""))).resolve() == resolved_root
    ]
    if len(own) != 1:
        return None
    resolver = RepoNameResolver(all_repos)
    wanted = set(uses_paths)
    started = time.monotonic()

    def out_of_budget() -> bool:
        return bool(budget) and time.monotonic() - started > budget

    def edges_of(entry: dict[str, Any]) -> Optional[list[dict[str, Any]]]:
        found: Optional[list[dict[str, Any]]] = rt.MEMO.get(
            "workflow-edges", entry,
            lambda: rt._read_graph("workflow", entry, read_uses_edges, "references"),
            cacheable=lambda value: value is not None,
        )
        return found

    others = [entry for index, entry in enumerate(all_repos) if index != own[0]]
    per_repo: dict[str, int] = {}
    names_own: dict[str, bool] = {}
    searched = unreadable = 0
    complete = True
    for entry, edges in zip(
        others, rt.parallel_map_budget(edges_of, others, cross_repo_workers(), out_of_budget),
    ):
        if edges is rt.SKIPPED:
            complete = False
            continue
        if edges is None:
            unreadable += 1
            continue
        searched += 1
        count = 0
        for edge in edges:
            if edge["path"] not in wanted:
                continue
            name = edge["owner_repo"].rsplit("/", 1)[-1]
            if name not in names_own:
                names_own[name] = resolver.lookup(name) == own
            if names_own[name]:
                count += 1
        if count:
            label = rt._repo_label(entry)
            per_repo[label] = per_repo.get(label, 0) + count
    ranked = sorted(per_repo.items(), key=lambda item: (-item[1], item[0]))
    return {
        "total": sum(per_repo.values()),
        "repo_count": len(per_repo),
        "repos": [{"repo": repo, "references": n} for repo, n in ranked[:_MAX_REPOS_LISTED]],
        "repos_omitted": max(0, len(ranked) - _MAX_REPOS_LISTED),
        "repos_searched": searched,
        "repos_unreadable": unreadable,
        "complete": complete,
        "target_repo": rt._repo_label(all_repos[own[0]]),
    }
