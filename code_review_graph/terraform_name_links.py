"""Join the Terraform units that name the same resource, at query time.

A resource is declared in one unit and looked up, attached or referenced by name or ARN in
others, in the same repository or another one. Nothing imports or calls anything, so the graph
has no edge between them: each file only holds an edge to ``external:aws-<service>:<name>``
(``declare`` and the trigger wiring from ``aws_terraform_wiring``, ``lookup`` / ``attach`` /
``reference`` / ``arn_reference`` from ``terraform_refs``).

This module reads those edges from every registered repo (read-only) and groups them by
service, kind and name, by exact equality, the way ``infra_join`` relates declared resources to the
names code uses. Nothing is guessed and nothing is stored:

* :func:`changed_file_links` is the block ``pr_blast_radius_tool`` adds for the ``.tf`` files a
  pull request changes: per name they touch, the other units that declare or reference it.
* :func:`registry_links` is the block ``cross_repo_requests_tool`` (``origin="terraform"``)
  adds: per name a selected repo touches, every unit that names it, when there are several.

Each row says where the reference is (``repo``, ``file``, ``line``, ``unit``: the file's
directory), what it is (``reference``: ``declare``, ``data_lookup``, the attribute that names
it such as ``policy_arn`` or ``managed_policy_arns``, ``arn_string`` ..., with the
``consumer_type`` that holds the attribute), how its name was read (``matched_via``:
``literal``, ``resolved_name`` for a name the Terraform evaluator reduced,
``terraform_reference`` for ``aws_iam_policy.<label>.arn`` named from the same directory) and
whether it is ``exclusive``. An exclusive attachment (``aws_iam_policy_attachment``,
``managed_policy_arns``, the ``*_policy_attachments_exclusive`` resources) detaches what it
does not list, so it can undo an attachment made in another unit.

Strings that come from a repository go through ``_sanitize_name``; every list is capped and
keeps its real count.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Optional

from . import service_aliases as sa
from .aws_sdk_calls import RESOLUTION, UNRESOLVED_NAME
from .errors import GraphStoreError
from .graph import GraphStore, _sanitize_name
from .repo_cache import MEMO
from .terraform_links import open_store
from .terraform_refs import KAFKA_PREFIX, KAFKA_RESOLUTION

logger = logging.getLogger(__name__)

__all__ = [
    "changed_file_links", "read_rows", "registry_links", "rows_from_edges", "summary_line",
]

#: Most names listed in one block, rows per name and changed-file places per name.
MAX_NAMES = 20
MAX_ROWS = 10
MAX_TOUCHED = 5
EXCLUSIVE_NOTE = (
    "An exclusive attachment (aws_iam_policy_attachment, managed_policy_arns, "
    "*_policy_attachments_exclusive, aws_iam_group_membership) removes what it does not list, "
    "so it can undo an attachment or a membership another unit makes."
)

_PREFIX = "external:aws-"
#: A range on the indexed ``target_qualified`` (``.`` follows ``-``), as ``aws_sdk_links`` reads.
_SQL = (
    "SELECT file_path, line, target_qualified, extra FROM edges "
    "WHERE +kind = 'REFERENCES' AND target_qualified >= 'external:aws-' "
    "AND target_qualified < 'external:aws.' AND json_valid(extra) "
    "AND json_extract(extra, '$.resolution') = ? "
    "AND json_extract(extra, '$.sdk') = 'terraform' ORDER BY file_path, line, id"
)

#: Kafka topics: the ``kafka_topic`` a Terraform file declares and the listeners and producers
#: of application code, which share the ``kafka:<topic>`` target.
_KAFKA_SQL = (
    "SELECT file_path, line, target_qualified, extra, kind FROM edges "
    "WHERE target_qualified >= 'kafka:' AND target_qualified < 'kafka;' "
    "AND +kind IN ('REFERENCES', 'CONSUMES', 'PRODUCES') AND json_valid(extra) "
    "ORDER BY file_path, line, id"
)
_KAFKA_SIDES = {"CONSUMES": "consumes", "PRODUCES": "produces"}

Row = dict[str, Any]
Key = tuple[str, str]


def _clean(value: Any) -> str:
    return " ".join(_sanitize_name(str(value)).split())


def _relative(file_path: str, repo_path: Path) -> str:
    for base in (repo_path, repo_path.resolve()):
        try:
            return Path(file_path).relative_to(base).as_posix()
        except ValueError:
            continue
    return file_path


def _row(file: str, line: Any, target: str, info: Any) -> Optional[Row]:
    """One Terraform edge as a row, or ``None`` when the edge is not one."""
    if (
        not isinstance(info, dict) or not target.startswith(_PREFIX)
        or info.get("sdk") != "terraform" or not isinstance(info.get("service"), str)
    ):
        return None
    name = target[len(_PREFIX):].partition(":")[2]
    unnamed = bool(info.get("unresolved")) or name == UNRESOLVED_NAME or not name
    operation = str(info.get("operation") or "")
    ref = info.get("source_ref")
    if unnamed and not isinstance(ref, str):
        return None
    label, rtype = info.get("terraform_label"), info.get("terraform_type")
    service, kind = info["service"], str(info.get("target_kind") or "")
    return {
        "file": file, "line": line, "name": None if unnamed else name,
        "service": service, "kind": kind,
        # Several kinds share a service (a load balancer and a target group, an IAM policy
        # and an IAM group), so the kind is part of the key.
        "_key": f"{service}:{kind}",
        "reference": "declare" if operation == "declare"
        else str(info.get("reference") or operation),
        "consumer_type": str(info.get("consumer_type") or ""),
        "exclusive": info.get("exclusive") is True,
        "matched_via": "resolved_name" if info.get("name_evaluated") else "literal",
        "_ref": ref if unnamed else None,
        "_block": (
            (rtype, label) if isinstance(label, str) and isinstance(rtype, str)
            and operation in ("declare", "lookup") else None
        ),
    }


def _kafka_row(file: str, line: Any, target: str, info: Any, kind: str) -> Optional[Row]:
    """A Kafka topic edge as a row: a Terraform declaration, or code that uses the topic."""
    if not isinstance(info, dict) or not target.startswith(KAFKA_PREFIX):
        return None
    topic = info.get("topic")
    if not isinstance(topic, str) or target != KAFKA_PREFIX + topic:
        return None
    declared = kind == "REFERENCES" and info.get("resolution") == KAFKA_RESOLUTION
    if not declared and kind not in _KAFKA_SIDES:
        return None
    return {
        "file": file, "line": line, "name": topic, "service": "kafka", "kind": "topic",
        "_key": "kafka:topic", "reference": "declare" if declared else _KAFKA_SIDES[kind],
        "consumer_type": "", "exclusive": False, "matched_via": "literal", "_ref": None,
        "_block": None, "_code": not declared,
    }


def rows_from_edges(edges: Iterable[Any], file: str) -> list[Row]:
    """The rows of one file's parsed *edges* (``EdgeInfo``), as *file*."""
    rows = []
    for edge in edges:
        if getattr(edge, "kind", "") != "REFERENCES":
            continue
        row = (
            _row(file, edge.line, str(edge.target), edge.extra)
            or _kafka_row(file, edge.line, str(edge.target), edge.extra, "REFERENCES")
        )
        if row is not None:
            rows.append(row)
    return rows


def read_rows(store: GraphStore, repo_path: Path) -> list[Row]:
    """The Terraform name rows of one graph, with same-directory references named."""
    rows = []
    for file_path, line, target, raw in store._conn.execute(_SQL, (RESOLUTION,)).fetchall():
        try:
            info = json.loads(raw)
        except ValueError:
            continue
        row = _row(_relative(file_path, repo_path), line, target, info)
        if row is not None:
            rows.append(row)
    for file_path, line, target, raw, kind in store._conn.execute(_KAFKA_SQL).fetchall():
        try:
            info = json.loads(raw)
        except ValueError:
            continue
        row = _kafka_row(_relative(file_path, repo_path), line, target, info, kind)
        if row is not None:
            rows.append(row)
    return resolve_refs(rows)


def _unit(file: str) -> str:
    return file.rsplit("/", 1)[0] if "/" in file else "."


def resolve_refs(rows: list[Row], context: Sequence[Row] = ()) -> list[Row]:
    """Name ``<type>.<label>`` references from the blocks of the same directory.

    A module is a directory, so the block may sit in another of its files (*context* adds rows
    that are not part of the answer). A reference with no such block is dropped, never guessed.
    """
    blocks: dict[tuple[str, str, str], str] = {}
    for row in (*rows, *context):
        if row["name"] and row["_block"]:
            blocks.setdefault((_unit(row["file"]), *row["_block"]), row["name"])
    named = []
    for row in rows:
        if row["name"] is None:
            rtype, _, label = str(row["_ref"]).rpartition(".")
            name = blocks.get((_unit(row["file"]), rtype, label))
            if not name:
                continue
            row = {**row, "name": name, "matched_via": "terraform_reference"}
        named.append(row)
    return named


def _rows_of(entry: Mapping[str, Any]) -> Optional[list[Row]]:
    """:func:`read_rows` of a registered repo, kept while its graph file is the same."""

    def compute() -> Optional[list[Row]]:
        store = open_store(dict(entry))
        if store is None:
            return None
        try:
            return read_rows(store, Path(entry["path"]))
        except (sqlite3.Error, GraphStoreError, OSError) as exc:
            logger.warning("Cannot read Terraform names of %s: %s", entry["path"], exc)
            return None
        finally:
            store.close()

    return MEMO.get("terraform-name-rows", dict(entry), compute, cacheable=lambda v: v is not None)


def _shown(row: Row, repo: str) -> dict[str, Any]:
    shown = {
        "repo": _clean(repo), "file": _clean(row["file"]), "line": row["line"],
        "unit": _clean(_unit(row["file"])), "reference": _clean(row["reference"]),
        "matched_via": row["matched_via"], "exclusive": bool(row["exclusive"]),
    }
    if row["consumer_type"]:
        shown["consumer_type"] = _clean(row["consumer_type"])
    return shown


def _order(item: tuple[str, Row]) -> tuple[Any, ...]:
    repo, row = item
    return (not row["exclusive"], repo, row["file"], row["line"] or 0, row["reference"])


def _block(names: list[dict[str, Any]], **fields: Any) -> dict[str, Any]:
    names.sort(key=lambda p: (not p["exclusive"], -p["other_units"], p["service"], p["name"]))
    block: dict[str, Any] = {
        "names": names[:MAX_NAMES], "total": len(names),
        "truncated": len(names) > MAX_NAMES, **fields,
    }
    if any(p["exclusive"] for p in names):
        block["note"] = EXCLUSIVE_NOTE
    return block


def _entry(
    others: list[tuple[str, Row]], own_units: set[tuple[str, str]],
) -> Optional[dict[str, Any]]:
    """The reply entry of the name *others* share, or ``None`` when no other unit names it."""
    units = {(repo, _unit(row["file"])) for repo, row in others} - own_units
    if not units:
        return None
    others = sorted(others, key=_order)
    first = next((row for _repo, row in others if row["reference"] == "declare"), others[0][1])
    return {
        "name": _clean(first["name"]), "service": _clean(first["service"]),
        "kind": _clean(first["kind"]),
        "other_units": len(units),
        "other_repos": sorted({_clean(repo) for repo, _unit_dir in units})[:MAX_ROWS],
        "exclusive": any(row["exclusive"] for _repo, row in others),
        "references": [_shown(row, repo) for repo, row in others[:MAX_ROWS]],
        "references_total": len(others),
    }


def _own_index(all_repos: Sequence[Mapping[str, Any]], root: Path) -> Optional[int]:
    for index, entry in enumerate(all_repos):
        try:
            if Path(entry["path"]).resolve() == root.resolve():
                return index
        except OSError:
            continue
    return None


def changed_file_links(
    store: GraphStore,
    root: Path,
    changed: Sequence[str],
    head_rows: Sequence[Row],
    all_repos: Sequence[Mapping[str, Any]],
    other_repos: bool = True,
) -> Optional[dict[str, Any]]:
    """The ``terraform_name_links`` block for the *changed* files (repo-relative) of *root*.

    *head_rows* are the rows of the changed files as the pull request has them
    (:func:`rows_from_edges`); the rows the base graph *store* holds for the same files count
    too, so a removed attachment is still a name the change touches. Every other row of the
    repo and, with *other_repos*, of the other registered repos is what they are joined to.
    ``None`` when no changed file names a resource.
    """
    changed_set = {str(path) for path in changed}
    if not any(path.endswith(".tf") for path in changed_set):
        return None
    own = _own_index(all_repos, root)
    label = sa.repo_names(all_repos[own])[0] if own is not None else root.name
    stored = read_rows(store, root)
    base_rows = [row for row in stored if row["file"] in changed_set]
    rest = [row for row in stored if row["file"] not in changed_set]
    seen: set[tuple[Any, ...]] = set()
    touched: list[Row] = []
    for row in (*resolve_refs(list(head_rows), stored), *base_rows):
        key = (row["file"], row["line"], row["_key"], row["name"], row["reference"])
        if key not in seen:
            seen.add(key)
            touched.append(row)
    if not touched:
        return None
    everything: list[tuple[str, Row]] = [(label, row) for row in rest]
    read, unreadable = 1, 0
    if other_repos:
        for index, entry in enumerate(all_repos):
            if index == own:
                continue
            found = _rows_of(entry)
            if found is None:
                unreadable += 1
                continue
            read += 1
            other_label = sa.repo_names(entry)[0]
            everything.extend((other_label, row) for row in found)
    by_name: dict[Key, list[tuple[str, Row]]] = {}
    for repo, row in everything:
        by_name.setdefault((row["_key"], row["name"]), []).append((repo, row))
    touched_by_name: dict[Key, list[Row]] = {}
    for row in touched:
        touched_by_name.setdefault((row["_key"], row["name"]), []).append(row)
    names = []
    for name_key, places in touched_by_name.items():
        entry_ = _entry(
            by_name.get(name_key, []), {(label, _unit(row["file"])) for row in places},
        )
        if entry_ is None:
            continue
        places.sort(key=lambda r: (not r["exclusive"], r["file"], r["line"] or 0))
        entry_["touched_in"] = [
            {k: v for k, v in _shown(row, label).items() if k != "repo"}
            for row in places[:MAX_TOUCHED]
        ]
        entry_["exclusive_in_change"] = any(row["exclusive"] for row in places)
        entry_["exclusive"] = entry_["exclusive"] or entry_["exclusive_in_change"]
        names.append(entry_)
    return _block(
        names, names_touched=len(touched_by_name), repos_read=read, unreadable=unreadable,
    )


def registry_links(
    all_repos: Sequence[Mapping[str, Any]], selected: Sequence[int],
) -> Optional[dict[str, Any]]:
    """The ``terraform_name_links`` block for the *selected* repos (indexes into *all_repos*).

    Per name a selected repo declares or references: every unit of every registered repo that
    names it, when more than one unit does. ``None`` when the selected repos name nothing.
    """
    rows_by_repo: dict[int, list[Row]] = {}
    unreadable = 0
    wanted: set[Key] = set()
    for index in selected:
        found = _rows_of(all_repos[index])
        if found is None:
            unreadable += 1
            continue
        rows_by_repo[index] = found
        # A name counts when Terraform names it; code that uses a topic is only its other side.
        wanted.update((row["_key"], row["name"]) for row in found if not row.get("_code"))
    if not wanted:
        return None
    for index, entry in enumerate(all_repos):
        if index in rows_by_repo or index in selected:
            continue
        found = _rows_of(entry)
        if found is None:
            unreadable += 1
        else:
            rows_by_repo[index] = found
    by_name: dict[Key, list[tuple[str, Row]]] = {}
    for index, rows in rows_by_repo.items():
        label = sa.repo_names(all_repos[index])[0]
        for row in rows:
            key = (row["_key"], row["name"])
            if key in wanted:
                by_name.setdefault(key, []).append((label, row))
    names = []
    for places in by_name.values():
        entry_ = _entry(places, set())
        if entry_ is not None and entry_["other_units"] >= 2:
            names.append(entry_)
    block = _block(
        names, names_seen=len(wanted), repos_read=len(rows_by_repo), unreadable=unreadable,
    )
    for entry_ in block["names"]:
        entry_["units"] = entry_.pop("other_units")
        entry_["repos"] = entry_.pop("other_repos")
    return block


def summary_line(block: Mapping[str, Any]) -> str:
    """One sentence for a reply's ``summary``, or ``""`` when the block lists no name."""
    names = block.get("names") or []
    if not names:
        return ""
    first = names[0]
    count = first.get("other_units", first.get("units", 0))
    text = (
        f"Terraform name links: {block['total']} name(s) shared with other Terraform units "
        f"(e.g. {first['service']} {first['kind']} {first['name']}: {count} unit(s))"
    )
    exclusive = sum(1 for p in names if p["exclusive"])
    if exclusive:
        text += f"; {exclusive} with an exclusive attachment"
    return text + " (see terraform_name_links)"
