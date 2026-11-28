"""Name the AWS resources a Python Lambda reads from an environment variable, per environment.

``aws_sdk_calls`` writes an edge to ``external:aws-<service>:?`` when the resource name is
``os.environ["X"]``, a constant or a local that is assigned once from it, or the same with a
default (``os.environ.get("X", "d")``). The edge says which variable (``env_key``) and, when the
default can be a resource name, ``env_default``. This build-time pass (run after every build or
update, over the finished graph, after ``aws_config_names``) answers what the variable holds:

* The Terragrunt unit that deploys the file. A Lambda unit records ``terragrunt_inputs`` on its
  file node: ``source_dir`` (the directory ``git_repo_sub_dir`` evaluates to) and ``env`` (the
  entries of ``env_variables.Variables`` that reduce to a plain resource name, see
  ``infra_references.reduce_env_literal``). Every unit whose ``source_dir`` is the file's
  directory or an ancestor of it (the longest one) is a candidate; its directory name is the
  profile (``nonprod``, ``prod``, ``dev``). Each profile that sets the variable to a literal
  gets that name in ``extra.resolved_names``, so a nonprod and a prod value that differ are both
  reported and none is picked: ``aws_sdk_links`` joins each one by exact equality
  (``names``, ``matched_profiles``).
* The default, only when no unit sets the variable: a unit that defines its environment without
  the variable, or no unit at all, leaves the code's default as the value that is most likely
  used. It is lower confidence and says so (``target_source: env_default``,
  ``override_possible: true``).

Nothing is guessed. A value only known at run time stays unresolved: a unit that sets the
variable to anything but a plain name gives ``unresolved_reason: env_not_literal``; a unit whose
environment does not hold the variable, with no default in the code, gives
``env_unset_in_unit``; a file that no unit deploys, with no default, keeps the reason it had.
A value built from an interpolation (``"x-${local.environment}"``) is reported with
``env_forms: {profile: "template"}`` and lower confidence than a literal.

The pass is idempotent: the fields it owns (``resolved_names`` written here, ``target_source``,
``env_forms``, ``env_units``, ``override_possible``, ``confidence`` and the two reasons) are
recomputed on every run and removed when the units no longer give them. ``resolved_names`` of
any other origin (Spring configuration, see ``aws_config_names``) is left alone.
"""

from __future__ import annotations

import json
import logging
import posixpath
import sqlite3
from typing import Any, Optional

from .aws_config_names import _looks_like_token
from .aws_sdk_calls import _NAME_RE, Val, resolve_name

logger = logging.getLogger(__name__)

__all__ = ["resolve_env_names", "SOURCE_UNIT", "SOURCE_DEFAULT", "REASON_NOT_LITERAL",
           "REASON_UNSET"]

#: ``target_source`` of a row named from a Terragrunt unit's environment.
SOURCE_UNIT = "terragrunt_env"
#: ``target_source`` of a row named from the default in ``os.environ.get("X", "default")``.
SOURCE_DEFAULT = "env_default"
#: A unit sets the variable to something that is not a plain resource name.
REASON_NOT_LITERAL = "env_not_literal"
#: The units that deploy the file do not set the variable and the code has no default.
REASON_UNSET = "env_unset_in_unit"

_MAX_PROFILES = 12
_UNIT_CONFIDENCE = 0.6
_TEMPLATE_CONFIDENCE = 0.5
_DEFAULT_CONFIDENCE = 0.4
#: Fields written here (and nowhere else) that a recompute removes first.
_OWNED = ("target_source", "env_forms", "env_units", "override_possible", "bound_via")
_OWNED_SOURCES = (SOURCE_UNIT, SOURCE_DEFAULT)
_OWNED_REASONS = (REASON_NOT_LITERAL, REASON_UNSET)

_CANDIDATES = (
    "SELECT id, file_path, extra FROM edges WHERE kind = 'REFERENCES' AND json_valid(extra) "
    "AND json_extract(extra, '$.resolution') = 'aws_sdk' "
    "AND json_extract(extra, '$.env_key') IS NOT NULL"
)
_UNITS = (
    "SELECT file_path, extra FROM nodes WHERE kind = 'File' AND language = 'hcl' "
    "AND json_valid(extra) AND json_extract(extra, '$.terragrunt_inputs.source_dir') IS NOT NULL "
    "AND json_extract(extra, '$.terragrunt_inputs.handler') IS NOT NULL ORDER BY file_path"
)


class _Unit:
    """One deployable Lambda unit of the graph: where it is, what directory it deploys."""

    def __init__(self, path: str, info: dict[str, Any]) -> None:
        self.path = path
        self.profile = posixpath.basename(posixpath.dirname(path)) or "unit"
        self.source_dir = str(info["source_dir"]).rstrip("/")
        env = info.get("env")
        self.env: Optional[dict[str, Any]] = env if isinstance(env, dict) else None
        self.skipped = bool(info.get("skip"))

    def value(self, key: str) -> tuple[str, Optional[str]]:
        """``(state, value)``: ``literal``, ``template``, ``other``, ``unset`` or ``unknown``."""
        if self.env is None:
            return "unknown", None
        literal, derived = self.env.get("literal"), self.env.get("derived")
        if isinstance(literal, dict) and isinstance(literal.get(key), str):
            return "literal", literal[key]
        if isinstance(derived, dict) and isinstance(derived.get(key), str):
            return "template", derived[key]
        other = self.env.get("other")
        if isinstance(other, list) and key in other:
            return "other", None
        return "unset", None


def _units(conn: sqlite3.Connection) -> list[_Unit]:
    out: list[_Unit] = []
    for path, raw in conn.execute(_UNITS).fetchall():
        try:
            info = json.loads(raw).get("terragrunt_inputs")
        except (TypeError, ValueError):
            continue
        source_dir = info.get("source_dir") if isinstance(info, dict) else None
        if isinstance(info, dict) and isinstance(source_dir, str) and source_dir:
            unit = _Unit(path, info)
            if not unit.skipped:
                out.append(unit)
    return out


def _deploying(units: list[_Unit], file_path: str) -> list[_Unit]:
    """The units of the longest ``source_dir`` that is the directory of *file_path* or above."""
    here = posixpath.dirname(file_path)
    best = -1
    chosen: list[_Unit] = []
    for unit in units:
        if here == unit.source_dir or here.startswith(unit.source_dir + "/"):
            if len(unit.source_dir) > best:
                best, chosen = len(unit.source_dir), [unit]
            elif len(unit.source_dir) == best:
                chosen.append(unit)
    return chosen


def _name(kind: str, value: str) -> Optional[str]:
    if kind not in _NAME_RE:
        return None
    name, _placeholder = resolve_name(kind, Val(value))
    return name if name and not _looks_like_token(name) else None


def _plan(
    info: dict[str, Any], kind: str, units: list[_Unit],
) -> tuple[dict[str, str], dict[str, str], dict[str, str], Optional[str]]:
    """``(names, forms, unit paths, reason)`` per profile for one edge."""
    key = str(info["env_key"])
    default = info.get("env_default") if isinstance(info.get("env_default"), str) else None
    names: dict[str, str] = {}
    forms: dict[str, str] = {}
    paths: dict[str, str] = {}
    by_profile: dict[str, set[Optional[tuple[str, str]]]] = {}
    states: set[str] = set()
    for unit in units:
        state, value = unit.value(key)
        states.add(state)
        found: Optional[tuple[str, str]] = None
        if state in ("literal", "template") and value is not None:
            name = _name(kind, value)
            found = (name, state) if name else None
        elif state == "unset" and default is not None:
            name = _name(kind, default)
            found = (name, "default") if name else None
        by_profile.setdefault(unit.profile, set()).add(found)
        paths.setdefault(unit.profile, unit.path)
    for profile in sorted(by_profile):
        options = by_profile[profile]
        if len(options) == 1 and None not in options and len(names) < _MAX_PROFILES:
            name, form = next(iter(options))  # type: ignore[misc]
            names[profile], forms[profile] = name, form
    paths = {p: v for p, v in paths.items() if p in names}
    reason: Optional[str] = None
    if not names:
        if "other" in states or "template" in states or "literal" in states:
            reason = REASON_NOT_LITERAL
        elif "unset" in states:
            reason = REASON_UNSET
    return names, forms, paths, reason


def resolve_env_names(conn: sqlite3.Connection, commit: bool = True) -> dict[str, int]:
    """Record ``resolved_names`` on the unresolved edges whose name is an environment variable.

    Returns ``{"candidates", "from_units", "from_defaults", "reasons"}``.
    """
    rows = conn.execute(_CANDIDATES).fetchall()
    if not rows:
        return {"candidates": 0, "from_units": 0, "from_defaults": 0, "reasons": 0}
    units = _units(conn)
    from_units = from_defaults = reasons = 0
    updates: list[tuple[str, int]] = []
    for edge_id, file_path, raw in rows:
        try:
            info = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(info, dict) or not info.get("env_key"):
            continue
        before = json.dumps(info, sort_keys=True)
        _reset(info)
        kind = info.get("target_kind")
        if (
            info.get("unresolved") and isinstance(kind, str) and not info.get("resolved_names")
        ):
            deploying = _deploying(units, file_path)
            names, forms, paths, reason = _plan(info, kind, deploying)
            if not names and not deploying and isinstance(info.get("env_default"), str):
                name = _name(kind, str(info["env_default"]))
                if name:
                    names, forms = {"default": name}, {"default": "default"}
            if names:
                _apply(info, names, forms, paths)
                if "unit" in forms.values() or any(f != "default" for f in forms.values()):
                    from_units += 1
                else:
                    from_defaults += 1
            elif reason:
                info["unresolved_reason"] = reason
                reasons += 1
        after = json.dumps(info, sort_keys=True)
        if after != before:
            updates.append((json.dumps(info, separators=(",", ":")), edge_id))
    if updates:
        conn.executemany("UPDATE edges SET extra = ? WHERE id = ?", updates)
        if commit:
            conn.commit()
    return {
        "candidates": len(rows), "from_units": from_units, "from_defaults": from_defaults,
        "reasons": reasons,
    }


def _reset(info: dict[str, Any]) -> None:
    """Remove what an earlier run wrote, so the edge is as the build left it."""
    if info.get("target_source") in _OWNED_SOURCES:
        for field in _OWNED:
            info.pop(field, None)
        info.pop("resolved_names", None)
        info.update(confidence=0.6, confidence_tier="INFERRED")
    if info.get("unresolved_reason") in _OWNED_REASONS:
        info.pop("unresolved_reason", None)


def _apply(
    info: dict[str, Any], names: dict[str, str], forms: dict[str, str], paths: dict[str, str],
) -> None:
    default_only = set(forms.values()) == {"default"}
    info["resolved_names"] = names
    info["target_source"] = SOURCE_DEFAULT if default_only else SOURCE_UNIT
    info["env_forms"] = forms
    if paths:
        info["env_units"] = paths
    if any(f == "default" for f in forms.values()):
        info["override_possible"] = True
    confidence = (
        _DEFAULT_CONFIDENCE if "default" in forms.values()
        else _TEMPLATE_CONFIDENCE if "template" in forms.values() else _UNIT_CONFIDENCE
    )
    info.update(confidence=confidence, confidence_tier="INFERRED")
