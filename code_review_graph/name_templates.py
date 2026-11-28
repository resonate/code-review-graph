"""Literal prefix of a Terraform resource name written as a template, read at query time.

``aws_sdk_calls`` and ``terraform_names`` keep a ``declare`` edge only for a name that reduces to
a string, so ``bucket = "acme-staging${local.region_naming}"`` leaves no name in a graph. The
query-side ``not_found_reasons`` and the ``awssdk`` join need to know which names such a
declaration *could* produce. This module reads the name attribute of one labelled resource block
from the file (no graph change, no evaluation) and reduces it to ``(literal prefix, exact)``:

* ``"abc${x}"`` is ``("abc", False)``: any name that starts with ``abc``;
* ``"abc"`` is ``("abc", True)``: only ``abc``;
* ``cond ? "a${x}" : "b"`` gives one template per branch;
* anything else (a variable, ``format(...)``, ``lower(...)``) is unreadable: ``None``.

A caller must treat ``None`` as "could be any name". Nothing here runs Terraform.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional

from .terraform_names import NAMEABLE

#: ``(prefix, exact)``: the name starts with *prefix*; with *exact* it is *prefix* alone.
Template = tuple[str, bool]

_MAX_BYTES = 1_048_576
_BLOCK = re.compile(r'^[ \t]*resource[ \t]+"([A-Za-z0-9_]+)"[ \t]+"([^"]+)"[ \t]*\{', re.M)
_ATTR = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")

# path -> (mtime_ns, size, {(type, label): expression text or None})
_FILES: dict[str, tuple[int, int, dict[tuple[str, str], Optional[str]]]] = {}


def _scan_string(text: str, start: int) -> Optional[tuple[int, str, bool]]:
    """Read the quoted string at *start* (a ``"``): ``(end index, literal prefix, plain)``."""
    i, prefix, plain, depth = start + 1, [], True, 0
    seen_dynamic = False
    while i < len(text):
        ch = text[i]
        if depth == 0:
            if ch == "\\" and i + 1 < len(text):
                if not seen_dynamic:
                    prefix.append(text[i:i + 2])
                i += 2
                continue
            if ch == '"':
                return i + 1, "".join(prefix), plain
            if ch in "$%" and text[i + 1:i + 2] == "{":
                seen_dynamic, plain, depth, i = True, False, 1, i + 2
                continue
            if not seen_dynamic:
                prefix.append(ch)
        else:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            elif ch == '"':
                inner = _scan_string(text, i)
                if inner is None:
                    return None
                i = inner[0]
                continue
        i += 1
    return None


def _split_ternary(text: str) -> Optional[tuple[str, str]]:
    """The two branches of a top-level ``cond ? a : b``, else ``None``."""
    i, depth, question = 0, 0, -1
    while i < len(text):
        ch = text[i]
        if ch == '"':
            scanned = _scan_string(text, i)
            if scanned is None:
                return None
            i = scanned[0]
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif depth == 0 and ch == "?" and question < 0:
            question = i
        elif depth == 0 and ch == ":" and question >= 0:
            return text[question + 1:i].strip(), text[i + 1:].strip()
        i += 1
    return None


def _one(text: str) -> Optional[Template]:
    text = text.strip()
    if not text.startswith('"'):
        return None
    scanned = _scan_string(text, 0)
    if scanned is None or text[scanned[0]:].strip():
        return None
    return scanned[1], scanned[2]


def templates_of(expression: Optional[str]) -> Optional[list[Template]]:
    """The name templates an expression can produce, or ``None`` when it cannot be read."""
    if not expression:
        return None
    single = _one(expression)
    if single is not None:
        return [single]
    branches = _split_ternary(expression)
    if branches is None:
        return None
    found = [_one(branch) for branch in branches]
    if any(t is None for t in found):
        return None
    return [t for t in found if t is not None]


def compatible(name: str, templates: Optional[list[Template]]) -> bool:
    """Whether a declaration with these templates could produce *name* (``None``: unknown, yes)."""
    if templates is None:
        return True
    return any(
        name == prefix if exact else name.startswith(prefix) for prefix, exact in templates
    )


def _read_file(path: str) -> dict[tuple[str, str], Optional[str]]:
    try:
        stat = os.stat(path)
        if stat.st_size > _MAX_BYTES:
            return {}
        cached = _FILES.get(path)
        if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
            return cached[2]
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    found: dict[tuple[str, str], Optional[str]] = {}
    for match in _BLOCK.finditer(text):
        rtype, label = match.group(1), match.group(2)
        nameable = NAMEABLE.get(rtype)
        if nameable is None:
            continue
        depth, value = 1, None
        for line in text[match.end():].splitlines():
            attr = _ATTR.match(line) if depth == 1 else None
            if attr and attr.group(1) == nameable[2]:
                value = attr.group(2)
                break
            opened = line.count("{") - line.count("}")
            depth += opened
            if depth <= 0:
                break
        found[(rtype, label)] = value
    if len(_FILES) > 2048:
        _FILES.clear()
    _FILES[path] = (stat.st_mtime_ns, stat.st_size, found)
    return found


def name_expression(path: str, rtype: str, label: str) -> Optional[str]:
    """The text of the name attribute of ``resource "<rtype>" "<label>"`` in *path*, if found."""
    return _read_file(path).get((rtype, label))
