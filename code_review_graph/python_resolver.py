"""Post-build resolution for repository-local Python imports."""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .graph import GraphStore

logger = logging.getLogger(__name__)


def _shadows_stdlib_from_a_package(
    module: str, candidate: str, python_files: set[str],
) -> bool:
    """Whether *candidate* only looks like the standard library's *module*.

    ``src/flask/typing.py`` ends in ``typing``, but to be what ``import typing``
    loads, ``src/flask`` would have to be on ``sys.path``, and a package's own
    folder is not.
    """
    if module.split(".", 1)[0] not in sys.stdlib_module_names:
        return False
    parts = candidate.replace("\\", "/").split("/")
    if parts[-1] == "__init__.py":
        parts.pop()
    folder = "/".join(parts[: -(module.count(".") + 1)])
    return f"{folder}/__init__.py" in python_files


def resolve_python_imports(store: GraphStore) -> dict[str, int]:
    """Resolve raw Python modules by unique repository-wide path suffix."""
    conn = store._conn  # intentional: bounded post-build maintenance pass
    python_files = [
        row["file_path"]
        for row in conn.execute(
            "SELECT file_path FROM nodes "
            "WHERE kind = 'File' AND language = 'python'"
        ).fetchall()
    ]
    if not python_files:
        return {
            "files_indexed": 0,
            "imports_updated": 0,
            "imports_resolved": 0,
            "imports_ambiguous": 0,
        }

    modules: dict[str, set[str]] = {}
    for file_path in python_files:
        parts = [
            part for part in file_path.replace("\\", "/").split("/") if part
        ]
        if not parts:
            continue
        filename = parts[-1]
        if filename == "__init__.py":
            components = parts[:-1]
        elif filename.endswith(".py"):
            components = [*parts[:-1], filename[:-3]]
        else:
            continue
        for start in range(len(components)):
            modules.setdefault(".".join(components[start:]), set()).add(file_path)

    updates: list[tuple[str, str, int]] = []
    resolved = 0
    ambiguous = 0
    python_file_set = set(python_files)
    for edge in conn.execute(
        "SELECT DISTINCT e.id, e.target_qualified, e.extra "
        "FROM edges e JOIN nodes f "
        "ON f.kind = 'File' AND f.file_path = e.file_path "
        "WHERE e.kind = 'IMPORTS_FROM' AND f.language = 'python'"
    ).fetchall():
        raw_extra = edge["extra"]
        if not raw_extra or raw_extra == "{}":
            raw_module = edge["target_qualified"]
            if (
                raw_module in python_file_set
                or raw_module.startswith(".")
                or "/" in raw_module
                or "\\" in raw_module
            ):
                continue
            extra = {}
        else:
            try:
                extra = json.loads(raw_extra)
            except (TypeError, json.JSONDecodeError):
                extra = {}
            if not isinstance(extra, dict):
                extra = {}
            raw_module = extra.get("python_module")
            if not isinstance(raw_module, str):
                raw_module = edge["target_qualified"]
                if (
                    raw_module in python_file_set
                    or raw_module.startswith(".")
                    or "/" in raw_module
                    or "\\" in raw_module
                ):
                    continue

        candidates = [
            candidate
            for candidate in sorted(modules.get(raw_module, ()))
            if not _shadows_stdlib_from_a_package(raw_module, candidate, python_file_set)
        ]
        desired_extra = dict(extra)
        desired_extra["python_module"] = raw_module
        if len(candidates) == 1:
            desired_target = candidates[0]
            desired_extra["import_resolution"] = "repository_suffix"
            desired_extra.pop("import_candidates", None)
            desired_extra.pop("import_candidate_count", None)
            desired_extra.pop("import_candidates_truncated", None)
        else:
            desired_target = raw_module
            desired_extra["import_resolution"] = (
                "ambiguous" if candidates else "unresolved"
            )
            desired_extra["import_candidates"] = candidates[:20]
            desired_extra["import_candidate_count"] = len(candidates)
            desired_extra["import_candidates_truncated"] = len(candidates) > 20

        if edge["target_qualified"] == desired_target and extra == desired_extra:
            continue
        updates.append((
            desired_target,
            json.dumps(desired_extra, sort_keys=True),
            edge["id"],
        ))
        if len(candidates) == 1:
            resolved += 1
        elif candidates:
            ambiguous += 1

    if updates:
        store._begin_immediate()
        conn.executemany(
            "UPDATE edges SET target_qualified = ?, extra = ? WHERE id = ?",
            updates,
        )
        store.commit()
        store._invalidate_cache()

    result = {
        "files_indexed": len(python_files),
        "imports_updated": len(updates),
        "imports_resolved": resolved,
        "imports_ambiguous": ambiguous,
    }
    # Every build runs this; a line of zeros on each one is noise.
    logger.log(
        logging.INFO if updates else logging.DEBUG, "Python import resolution: %s", result,
    )
    return result


#: Edge ``extra`` key naming the rule that bound a Python member call whose
#: receiver the file itself does not type: ``module_attribute`` or
#: ``related_directory``.
PYTHON_SCOPED_BINDING_KEY = "python_scoped_binding"

# A method of a builtin container, string, number or file is called on values
# of every origin, so its name says nothing about an owned definition.
_BUILTIN_MEMBER_NAMES = frozenset(
    name
    for builtin_type in (dict, list, str, set, frozenset, bytes, tuple, int, float)
    for name in dir(builtin_type)
)
# Names that standard-library and client-library objects answer to (files,
# sockets, database cursors, HTTP responses, loggers, datetimes, futures, AWS
# clients). An owned definition of the same name is usually a wrapper around
# the library call, and the call being read is the library call itself.
_LIBRARY_MEMBER_NAMES = frozenset({
    "acquire", "apply", "call", "cancel", "close", "commit", "connect",
    "cursor", "debug", "delete", "done", "dump", "dumps", "error", "exception",
    "execute", "executemany", "exists", "fetchall", "fetchmany", "fetchone",
    "filter", "flush", "get_object", "get_paginator", "get_parameter",
    "head_object", "info", "invoke", "isoformat", "json", "load", "loads",
    "log", "map", "match", "next", "now", "open", "paginate", "post", "publish",
    "put", "put_metric_data", "put_object", "raise_for_status", "read",
    "readline", "readlines", "recv", "release", "result", "rollback", "run",
    "save", "search", "seek", "send", "set", "start", "stop", "strftime",
    "submit", "today", "total_seconds", "utcnow", "wait", "warning", "write",
    "writelines",
})
# A receiver named like an AWS or database client: ``ec2_client.create_snapshot``
# is the library call, whatever the repository's own ``create_snapshot`` is.
_CLIENT_RECEIVER_RE = re.compile(
    r"(?:^|_)(?:"
    r"client|clients|resource|session|boto|boto3|paginator|waiter|cursor|conn|"
    r"connection|response|resp|s3|ec2|rds|ses|sns|sqs|ssm|iam|sts|kms|ecs|ecr|"
    r"emr|ddb|dynamo|dynamodb|cloudwatch|cw|logs|glue|athena|sfn|lambda|"
    r"secretsmanager|autoscaling|elb|elbv2|route53|cloudformation|cfn"
    r")(?:_|$)",
    re.IGNORECASE,
)
# Names a test gives the module it loaded by hand (``importlib``, a fixture).
_MODULE_RECEIVER_NAMES = frozenset({"mod", "module"})
# A shared directory this shallow is the repository, not a component of it.
_MIN_RELATED_DEPTH = 2


def _posix_dir(path: str) -> str:
    return path.replace("\\", "/").rpartition("/")[0]


def _related_directory_depth(
    caller_dir: str, candidate_dir: str, repo_root: str,
) -> int:
    """Depth below the root of the directory two related files share, or 0.

    Related means one file's directory is the other's, or contains it. Two
    sibling directories are not related: each Lambda in a monorepo keeps its
    own ``handler``.
    """
    if candidate_dir == caller_dir or caller_dir.startswith(candidate_dir + "/"):
        shared = candidate_dir
    elif candidate_dir.startswith(caller_dir + "/"):
        shared = caller_dir
    else:
        return 0
    root = repo_root.replace("\\", "/").rstrip("/")
    if shared == root or not shared.startswith(root + "/"):
        return 0
    return shared[len(root) + 1:].count("/") + 1


def python_module_attribute_target(
    bare_name: str,
    edge_extra: dict,
    context_file: str,
    candidates: list[tuple[str, str]],
    parent_lookup: dict[str, str | None],
    python_functions: dict[str, str],
    imported_files: set[str],
    raw_imports: dict[str, str],
) -> str | None:
    """The top-level function ``mod.f()`` calls when ``mod`` is a submodule.

    ``from pkg import mod`` reads as a symbol import whenever the parser cannot
    place ``pkg`` from the importing file (a Lambda layer, a ``sys.path`` entry,
    an alias installed by ``conftest.py``), so ``mod.f()`` is stamped as a call
    on a class named ``mod``. No class answers it. A module does when the file
    imports the package the module sits in: by file, once the repository-suffix
    resolver has placed the import, or by a dotted name ending in the package's
    directory name. Exactly one module must fit.
    """
    receiver = edge_extra.get("receiver")
    if (
        edge_extra.get("receiver_binding") != "class"
        or not isinstance(receiver, str)
        or not receiver
        or edge_extra.get("receiver_class") != receiver
        or edge_extra.get("receiver_class_file")
    ):
        return None
    matched: list[str] = []
    for qualified, candidate_file in candidates:
        if (
            python_functions.get(qualified) != "python"
            or parent_lookup.get(qualified)
            or candidate_file == context_file
        ):
            continue
        normalized = candidate_file.replace("\\", "/")
        if normalized.endswith(f"/{receiver}.py"):
            package_dir = _posix_dir(normalized)
        elif normalized.endswith(f"/{receiver}/__init__.py"):
            package_dir = _posix_dir(_posix_dir(normalized))
        else:
            continue
        package_name = package_dir.rpartition("/")[2]
        raw_module = raw_imports.get(package_name)
        if f"{package_dir}/__init__.py" in imported_files or (
            isinstance(raw_module, str)
            and raw_module.split(".", 1)[0] not in sys.stdlib_module_names
        ):
            matched.append(qualified)
    return matched[0] if len(matched) == 1 else None


def python_related_directory_target(
    bare_name: str,
    edge_extra: dict,
    context_file: str,
    caller: str,
    candidates: list[tuple[str, str]],
    parent_lookup: dict[str, str | None],
    python_functions: dict[str, str],
    imported_files: set[str],
    repo_root: str | None,
    is_test: Callable[[str], bool],
) -> str | None:
    """The one owned definition near the call that an untyped receiver can mean.

    ``store.persist()`` on a parameter nobody annotated has no receiver
    evidence. It is still bound when exactly one Python definition of the name
    lives in a directory related to the caller's (the same one, an ancestor or
    a descendant, at least two levels below the root) and the call site backs
    that definition up:

    * a method, when the caller's file defines or imports its class's file and
      the caller is not a method of that class (``client.create_snapshot()``
      inside a wrapper's own ``create_snapshot`` is the library call);
    * a top-level function of another file, when the receiver is named after
      that file's module, or is a test's ``mod`` / ``module``.

    Never bound: names builtin and library objects answer to, receivers named
    like an AWS or database client, ``self`` / ``cls``, expression receivers,
    and a production caller reaching a definition in a test file.
    """
    receiver = edge_extra.get("receiver")
    if (
        edge_extra.get("receiver_binding") != "unknown"
        or not isinstance(receiver, str)
        or not receiver
        or receiver in ("self", "cls", "super")
        or edge_extra.get("receiver_form")
        or not repo_root
        or bare_name in _BUILTIN_MEMBER_NAMES
        or bare_name in _LIBRARY_MEMBER_NAMES
        or (bare_name.startswith("__") and bare_name.endswith("__"))
        or _CLIENT_RECEIVER_RE.search(receiver)
    ):
        return None
    caller_dir = _posix_dir(context_file)
    related = [
        (qualified, candidate_file)
        for qualified, candidate_file in candidates
        if python_functions.get(qualified) == "python"
        and _related_directory_depth(
            caller_dir, _posix_dir(candidate_file), repo_root,
        ) >= _MIN_RELATED_DEPTH
    ]
    if len(related) != 1:
        return None
    target, target_file = related[0]
    if target == caller:
        return None
    caller_is_test = is_test(context_file)
    if not caller_is_test and is_test(target_file):
        return None
    if parent_lookup.get(target):
        if target_file != context_file and target_file not in imported_files:
            return None
        if caller.startswith(target.rpartition(".")[0] + "."):
            # A method calling the same name on another object.
            return None
        return target
    if target_file == context_file:
        # A module is never the receiver of a call inside itself.
        return None
    normalized = target_file.replace("\\", "/")
    stem = normalized.rpartition("/")[2].removesuffix(".py")
    if stem == "__init__":
        stem = _posix_dir(normalized).rpartition("/")[2]
    if receiver == stem or (caller_is_test and receiver in _MODULE_RECEIVER_NAMES):
        return target
    return None
