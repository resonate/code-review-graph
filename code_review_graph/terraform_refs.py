"""Names a Terraform file uses without declaring them: lookups, attachments and ARN strings.

``aws_terraform_wiring`` records what a file *declares* (``declare`` edges). Another unit reaches
the same resource by name or ARN, never by an import or a call, so nothing in the graph joined
the two. This module writes an edge to the same ``external:aws-<service>:<name>`` target for
each place a file names such a resource (names that are written out, never a value, no
expression is run). Three tables say where to look:

* ``DATA_LOOKUPS``: a ``data`` block that looks a resource up by name or ARN (operation
  ``lookup``, ``reference`` ``data_lookup``);
* ``RULES``: an attribute of a ``resource`` block that names one, such as ``policy_arn`` of
  ``aws_iam_role_policy_attachment`` (operation ``attach``) or ``managed_policy_arns`` of
  ``aws_iam_role``. ``reference`` is the attribute, ``consumer_type`` the resource type;
* ``LOOSE_ARNS``: any other quoted ARN of the kind (operation ``arn_reference``, ``reference``
  ``arn_string``).

``exclusive`` is set for an attachment that detaches every policy it does not list:
``aws_iam_policy_attachment`` (it owns every attachment of the policy), ``managed_policy_arns``
and the ``aws_iam_*_policy_attachments_exclusive`` resources.

The account id and region of an ARN are ignored and may be interpolations; a path before an IAM
name is dropped. An AWS managed policy (account ``aws``) is not one a repository declares, so
it gets no edge. A reference to a block (``aws_iam_policy.<label>.arn``,
``data.aws_iam_policy.<label>.arn``) is named from this file when it holds the block, and
otherwise kept as ``source_ref`` for the query-time join (``terraform_name_links``, and
``aws_sdk_links`` for a resource) to name from the same directory. Any other expression is
left to ``terraform_names``, which writes an edge only when the name can be proven.
"""

from __future__ import annotations

import bisect
import functools
import re
from typing import Any, Callable, NamedTuple, Optional

from .aws_terraform_wiring import DATA_STORES, DECLARED, IDENTITY_TYPES
from .infra_references import reduce_arn

LOOKUP = "lookup"
ATTACH = "attach"
REFERENCE = "reference"
ARN_REFERENCE = "arn_reference"
#: Operations of the edges this module writes (``declare`` is ``aws_terraform_wiring``'s).
REF_OPS = frozenset({LOOKUP, ATTACH, REFERENCE, ARN_REFERENCE})

Target = tuple[str, str]
POLICY: Target = ("iam", "policy")

#: Terraform type -> ``(service, kind, name attribute)`` of every block that declares a name.
DECLARABLE: dict[str, tuple[str, str, str]] = {
    **DECLARED, **DATA_STORES, **IDENTITY_TYPES, "aws_s3_bucket": ("s3", "bucket", "bucket"),
}
#: ``data`` type -> ``(target, attributes that name it)``. ``arn`` takes an ARN, any other a name.
DATA_LOOKUPS: dict[str, tuple[Target, tuple[str, ...]]] = {
    "aws_iam_policy": (POLICY, ("name", "arn")),
}


class Rule(NamedTuple):
    """What one attribute of a resource names."""

    target: Target
    operation: str = REFERENCE
    #: A quoted string that is not an ARN is the name itself.
    plain: bool = False
    exclusive: bool = False


#: ``(resource type, attribute)`` -> rule. The type ``*`` is any ``aws_`` resource; a rule for
#: the exact type wins.
RULES: dict[tuple[str, str], Rule] = {
    ("aws_iam_role_policy_attachment", "policy_arn"): Rule(POLICY, ATTACH),
    ("aws_iam_user_policy_attachment", "policy_arn"): Rule(POLICY, ATTACH),
    ("aws_iam_group_policy_attachment", "policy_arn"): Rule(POLICY, ATTACH),
    ("aws_iam_policy_attachment", "policy_arn"): Rule(POLICY, ATTACH, exclusive=True),
    ("aws_iam_role", "managed_policy_arns"): Rule(POLICY, ATTACH, exclusive=True),
    ("aws_iam_role", "exclusive_managed_policy_arns"): Rule(POLICY, ATTACH, exclusive=True),
    ("aws_iam_role_policy_attachments_exclusive", "policy_arns"):
        Rule(POLICY, ATTACH, exclusive=True),
    ("aws_iam_user_policy_attachments_exclusive", "policy_arns"):
        Rule(POLICY, ATTACH, exclusive=True),
    ("aws_iam_group_policy_attachments_exclusive", "policy_arns"):
        Rule(POLICY, ATTACH, exclusive=True),
}
#: Target -> pattern of a quoted ARN of that kind, wherever it is written in the file.
LOOSE_ARNS: dict[Target, re.Pattern[str]] = {
    POLICY: re.compile(r'"(arn:aws[a-z\-]*:iam::[^:"\s]*:policy/[^"\s]+)"'),
}
#: A file with none of these holds nothing this module reads.
MARKERS = (
    b'"aws_iam_policy"', b"_policy_attachment", b"managed_policy_arns", b":policy/",
)
_MAX_LIST_CHARS = 8000
_MAX_ITEMS = 50

_DATA_BLOCK = re.compile(
    r'^[ \t]*data[ \t]+"([A-Za-z0-9_]+)"[ \t]+"([A-Za-z0-9_\-]+)"[ \t]*\{', re.M,
)
_STRING = r'"(?:[^"\\\n]|\\.)*"'
_REF = (
    r"(?P<data>data\.)?(?P<type>[a-z][a-z0-9_]*)\.(?P<label>[A-Za-z0-9_\-]+)"
    r"(?:\[[^\]\n]*\])?\.(?P<attr>[a-z_]+)"
)
_ITEM = re.compile(rf"(?P<string>{_STRING})|(?P<ref>{_REF})")
_REF_ONLY = re.compile(_REF)
_INTERPOLATED = re.compile(r'"\$\{[ \t]*([^"{}]+?)[ \t]*\}"')
_COMMENT = re.compile(r"[ \t]+(?:#|//).*$")
#: Attributes of a block reference that stand for the resource itself.
_SELF_ATTRS = frozenset({"arn", "id", "name"})


def rule_for(rtype: str, attr: str) -> Optional[Rule]:
    """The rule of *attr* on a resource of *rtype*, or ``None``."""
    rule = RULES.get((rtype, attr))
    if rule is None and rtype.startswith("aws_"):
        rule = RULES.get(("*", attr))
    return rule


@functools.lru_cache(maxsize=None)
def _types_of(target: Target) -> frozenset[str]:
    """The block types (``aws_x`` or ``data.aws_x``) a reference to *target* can point at."""
    found = {rtype for rtype, spec in DECLARABLE.items() if (spec[0], spec[1]) == target}
    found |= {f"data.{dtype}" for dtype, spec in DATA_LOOKUPS.items() if spec[0] == target}
    return frozenset(found)


def arn_name(target: Target, text: str) -> tuple[Optional[str], bool]:
    """``(name, settled)`` of an ARN written as *text*, read as an ARN of *target*.

    ``settled`` is false only when the part that holds the name is built from an expression,
    which ``terraform_names`` may still reduce. Otherwise this is the last word: the name, or
    ``None`` for an ARN of something else or of an AWS managed policy.
    """
    parts = text.split(":", 5)
    if len(parts) != 6 or parts[0] != "arn":
        return None, True
    if "$" in parts[5] or "%" in parts[5]:
        return None, False
    reduced = reduce_arn(text)
    if reduced is not None and (reduced[0], reduced[1]) == target:
        return reduced[2], True
    return None, True


def written_name(text: str, target: Target, plain: bool) -> tuple[Optional[str], bool]:
    """``(name, settled)`` of the inside of a quoted string that names a *target*.

    *plain* accepts a bare name. ``settled`` is as in :func:`arn_name`.
    """
    if text.startswith("arn:"):
        return arn_name(target, text)
    if "$" in text or "%" in text:
        return None, False
    return (text or None, True) if plain else (None, True)


def block_reference(text: str) -> Optional[tuple[str, str]]:
    """``(type, label)`` when *text* is only a reference to a block's ``arn``, ``id`` or ``name``.

    The type of a ``data`` block is written ``data.<type>``.
    """
    text = text.strip()
    wrapped = _INTERPOLATED.fullmatch(text)
    match = _REF_ONLY.fullmatch(wrapped.group(1) if wrapped else text)
    if not match or match.group("attr") not in _SELF_ATTRS:
        return None
    return ("data." if match.group("data") else "") + match.group("type"), match.group("label")


def _blank(match: re.Match[str]) -> str:
    return '"' + " " * (len(match.group(0)) - 2) + '"'


def _list_end(body: str, start: int) -> Optional[int]:
    """Offset of the ``]`` that closes the list opening at *start* (strings are skipped)."""
    text = re.sub(_STRING, _blank, body[start:start + _MAX_LIST_CHARS])
    depth = 0
    for index, char in enumerate(text):
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return start + index
    return None


def _value_at(body: str, start: int) -> Optional[str]:
    """The value that starts at *start*: the rest of the line, or a list up to its ``]``."""
    if body.startswith("[", start):
        end = _list_end(body, start)
        return body[start:end + 1] if end is not None else None
    stop = body.find("\n", start)
    return _COMMENT.sub("", body[start:stop if stop >= 0 else len(body)]).rstrip()


def _top_value(body: str, attr: str) -> Optional[tuple[int, str]]:
    """``(offset in body, value)`` of ``attr = value`` at the top level of a block body."""
    depth = 0
    offset = 0
    for line in body.split("\n"):
        if depth == 1:
            match = re.match(rf"[ \t]*{re.escape(attr)}[ \t]*=[ \t]*", line)
            if match:
                value = _value_at(body, offset + match.end())
                return (offset + match.end(), value) if value is not None else None
        text = _COMMENT.sub("", re.sub(_STRING, '""', line))
        depth += text.count("{") - text.count("}")
        offset += len(line) + 1
    return None


def _items(value: str) -> list[re.Match[str]]:
    """The strings and references of a list, or the one a single value is."""
    if value.startswith("["):
        return list(_ITEM.finditer(value))[:_MAX_ITEMS]
    only = _ITEM.fullmatch(value)
    return [only] if only is not None else []


@functools.lru_cache(maxsize=None)
def _attr_pattern(rtype: str) -> Optional[re.Pattern[str]]:
    """A pattern for the start of every attribute ``RULES`` reads on a resource of *rtype*."""
    names = {a for (t, a) in RULES if t == rtype or (t == "*" and rtype.startswith("aws_"))}
    if not names:
        return None
    return re.compile(
        r"^[ \t]*(" + "|".join(sorted(map(re.escape, names))) + r")[ \t]*=[ \t]*", re.M,
    )


class Scan:
    """One file's reference scan: the names it gives its blocks, and the edges written."""

    def __init__(
        self,
        text: str,
        blocks: list[tuple[int, int, str, str, str]],
        block_of: Callable[[str, int], str],
        line_of: Callable[[int], int],
        out: Any,
        val: Callable[..., Any],
        name_ok: Callable[[str, str], bool],
        max_edges: int,
    ) -> None:
        self.text = text
        self.blocks = blocks
        self.line_of = line_of
        self.out = out
        self.val = val
        self.name_ok = name_ok
        self.max_edges = max_edges
        #: ``(start, offset of the opening brace, type, label, body)`` of each ``data`` block.
        self.data_blocks = [
            (m.start(), m.end() - 1, m.group(1), m.group(2), block_of(text, m.end() - 1))
            for m in _DATA_BLOCK.finditer(text)
        ]
        #: ``(type, label)`` -> the name this file gives the block.
        self.found: dict[tuple[str, str], str] = {}
        #: Offsets of the strings an attribute rule or a lookup has read.
        self.taken: set[int] = set()
        self._starts = [b[0] for b in blocks]

    def name_blocks(self) -> None:
        """Read the written name of every declaring ``resource`` block."""
        for _start, _end, rtype, label, body in self.blocks:
            spec = DECLARABLE.get(rtype)
            span = _top_value(body, spec[2]) if spec else None
            item = _ITEM.fullmatch(span[1]) if span else None
            if spec and item is not None and item.group("string") is not None:
                name = written_name(item.group("string")[1:-1], (spec[0], spec[1]), True)[0]
                if name and self.name_ok(spec[1], name):
                    self.found[(rtype, label)] = name

    def reduce(
        self, item: re.Match[str], target: Target, plain: bool,
    ) -> Optional[tuple[Optional[str], Optional[str]]]:
        """``(name, source_ref)`` of one string or reference, or ``None`` for no edge."""
        if item.group("string") is not None:
            text = item.group("string")
            wrapped = _INTERPOLATED.fullmatch(text)
            if wrapped is None:
                name = written_name(text[1:-1], target, plain)[0]
                return (name, None) if name and self.name_ok(target[1], name) else None
            ref = block_reference(wrapped.group(1))
        else:
            ref = block_reference(item.group("ref"))
        if ref is None or ref[0] not in _types_of(target):
            return None
        name = self.found.get(ref)
        return (name, None) if name else (None, f"{ref[0]}.{ref[1]}")

    def add(
        self, target: Target, op: str, reference: str,
        named: tuple[Optional[str], Optional[str]], line: int, source: Optional[str],
        extra: Optional[dict[str, Any]] = None,
    ) -> None:
        if len(self.out.edges) >= self.max_edges:
            return
        name, ref = named
        info: dict[str, Any] = {"reference": reference, **(extra or {})}
        if ref:
            info["source_ref"] = ref
        access = {ATTACH: "attach", LOOKUP: "read"}.get(op, "reference")
        self.out.add(target[0], op, self.val(name), line, "terraform", kind=target[1],
                     access=access, source=source, extra=info)

    def owner(self, offset: int) -> Optional[str]:
        """The ``resource`` block that holds *offset*, as an edge source."""
        index = bisect.bisect_right(self._starts, offset) - 1
        if index >= 0 and offset < self.blocks[index][1]:
            return str(self.out.scopes.resource(self.blocks[index][2], self.blocks[index][3]))
        return None

    def lookups(self) -> None:
        """The ``data`` blocks of ``DATA_LOOKUPS``; a later one may refer to an earlier one."""
        edges = []
        for start, open_at, dtype, label, body in self.data_blocks:
            spec = DATA_LOOKUPS.get(dtype)
            for attr in spec[1] if spec else ():
                span = _top_value(body, attr)
                item = _ITEM.fullmatch(span[1]) if span else None
                if span is None or item is None:
                    continue
                self.taken.add(open_at + span[0] + item.start())
                named = self.reduce(item, spec[0], attr != "arn")
                if named is not None:
                    if named[0]:
                        self.found.setdefault((f"data.{dtype}", label), named[0])
                    edges.append((spec[0], named, self.line_of(start), dtype, label))
                break
        for target, named, line, dtype, label in edges:
            self.add(target, LOOKUP, "data_lookup", named, line, None,
                     {"terraform_type": f"data.{dtype}", "terraform_label": label})

    def attributes(self) -> None:
        """The attributes of ``RULES``, at any depth of a ``resource`` block."""
        for _start, end, rtype, label, body in self.blocks:
            pattern = _attr_pattern(rtype)
            if pattern is None:
                continue
            open_at = end - len(body)
            for match in pattern.finditer(body):
                rule = rule_for(rtype, match.group(1))
                value = _value_at(body, match.end())
                if rule is None or value is None:
                    continue
                for item in _items(value):
                    at = open_at + match.end() + item.start()
                    self.taken.add(at)
                    named = self.reduce(item, rule.target, rule.plain)
                    if named is None:
                        continue
                    extra: dict[str, Any] = {"consumer_type": rtype}
                    if rule.exclusive:
                        extra["exclusive"] = True
                    self.add(rule.target, rule.operation, match.group(1), named,
                             self.line_of(at), self.out.scopes.resource(rtype, label), extra)

    def loose_arns(self) -> None:
        """Every other quoted ARN of ``LOOSE_ARNS``."""
        for target, pattern in LOOSE_ARNS.items():
            for match in pattern.finditer(self.text):
                if match.start() in self.taken:
                    continue
                name = arn_name(target, match.group(1))[0]
                if name and self.name_ok(target[1], name):
                    self.taken.add(match.start())
                    self.add(target, ARN_REFERENCE, "arn_string", (name, None),
                             self.line_of(match.start()), self.owner(match.start()))


def scan_refs(
    text: str,
    blocks: list[tuple[int, int, str, str, str]],
    block_of: Callable[[str, int], str],
    line_of: Callable[[int], int],
    out: Any,
    val: Callable[..., Any],
    name_ok: Callable[[str, str], bool],
    max_edges: int,
) -> None:
    """Write the reference edges of one file's *text* to *out* (see the module doc).

    *blocks* are its ``resource`` blocks as ``(start, end, type, label, body)`` and *block_of*
    returns the braced body that opens at an offset.
    """
    scan = Scan(text, blocks, block_of, line_of, out, val, name_ok, max_edges)
    scan.name_blocks()
    scan.lookups()
    scan.attributes()
    scan.loose_arns()
