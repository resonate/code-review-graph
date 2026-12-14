"""Follow shell variable assignments inside one script, when every path assigns a literal.

``BUCKET="acme-audience-delivery${DASHENV}"`` after ``if [[ "${ENV}" == "dev" ]]; then
DASHENV="-dev"; elif ...; fi`` names a bucket per branch. :class:`ShellVars` reads a script
once and answers "what can this word expand to at this line", as a list of alternatives, or
``None`` when it cannot say. Nothing is run and nothing outside the file is read.

What is followed: assignments of literal text (single quoted, double quoted or bare) and of
``$VAR`` / ``${VAR}`` of variables that are themselves known at that point; straight-line
code; ``if`` / ``elif`` / ``else`` chains, whose branches give one alternative each. A branch
that ends in ``exit`` or ``return`` gives none. A branch that does not assign gives the empty
string when the variable was not assigned before (``unset``), and the result says so
(``maybe_unset``), because the caller's environment could have supplied a value.

What is never followed, and leaves the variable unknown: a command substitution, a positional
parameter or argument (``$1``, ``$@``), a default expansion (``${X:-y}``), ``read``,
``getopts``, ``printf -v``, ``eval``, ``unset``, a ``for`` loop variable, an assignment inside a
loop, a ``case`` or a function body, a subshell, and any value with more than
:data:`MAX_ALTERNATIVES` alternatives. A variable that is not assigned in the file at all is
unknown too: its value comes from outside.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

__all__ = ["ShellVars", "Expansion", "MAX_ALTERNATIVES"]

MAX_ALTERNATIVES = 8
_MAX_LINES = 20_000
_MAX_DEPTH = 24
_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_ASSIGN = re.compile(
    rf"^(?:(?:export|readonly|declare|typeset|local)(?:\s+-\w+)*\s+)*({_NAME})=(.*)$", re.S,
)
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_FUNC_DEF = re.compile(rf"^(?:function\s+{_NAME}|{_NAME}\s*\(\s*\))\s*\{{?\s*$")
_READS = re.compile(r"^(?:read|getopts|mapfile|readarray|unset)\b(.*)$")
_PRINTF_V = re.compile(rf"^printf\s+-v\s+({_NAME})")
_FOR = re.compile(rf"^(?:for|select)\s+\(?\(?\s*({_NAME})")
_CASE_ASSIGN = re.compile(rf"(?:^|\)\s*)(?:export\s+)?({_NAME})=")
_TERMINATORS = ("exit", "return", "continue", "break")
_UNKNOWN = None


@dataclass
class Expansion:
    """The alternatives a word expands to and whether one comes from an unset variable."""

    values: list[str]
    maybe_unset: bool = False
    #: Variables the word used, in order of first use.
    variables: list[str] = field(default_factory=list)
    #: Whether the word was one literal plus variables that each held exactly one value.
    exact: bool = False


@dataclass
class _Node:
    kind: str  # simple, if, opaque
    line: int = 0
    text: str = ""
    #: ``if``: list of branches (each a list of nodes); ``opaque``: one list (the body).
    branches: list[list["_Node"]] = field(default_factory=list)
    has_else: bool = False
    conditional: bool = False


class _State:
    """Variable -> alternatives (``None`` unknown); ``unset`` lists the ones with an empty one."""

    def __init__(self) -> None:
        self.values: dict[str, Optional[frozenset[str]]] = {}
        self.unset: set[str] = set()
        self.dead = False

    def copy(self) -> "_State":
        other = _State()
        other.values = dict(self.values)
        other.unset = set(self.unset)
        other.dead = self.dead
        return other


def _split_statements(text: str) -> list[tuple[int, str, bool]]:
    """``(line, statement, conditional)``: continuations joined, comments and heredocs out.

    *conditional* is true for a statement that follows ``&&``, ``||`` or ``|``: it may not run,
    or runs in a subshell, so it never decides what a variable holds.
    """
    out: list[tuple[int, str, bool]] = []
    lines = text.splitlines()[:_MAX_LINES]
    i = 0
    while i < len(lines):
        start = i + 1
        raw = lines[i]
        i += 1
        while raw.rstrip().endswith("\\") and i < len(lines):
            raw = raw.rstrip()[:-1] + " " + lines[i]
            i += 1
        tag = _HEREDOC.search(raw)
        pieces = _split_line(raw[: tag.start()] if tag else raw)
        out.extend((start, p, c) for p, c in pieces)
        if tag:
            end = tag.group(2)
            while i < len(lines) and lines[i].strip() != end:
                i += 1
            i += 1
    return out


def _split_line(line: str) -> list[tuple[str, bool]]:
    """Split on ``;``, ``&&``, ``||``, ``|`` and ``&`` outside quotes and ``$( )``/backticks."""
    parts: list[tuple[str, bool]] = []
    buf: list[str] = []
    quote = ""
    depth = 0
    conditional = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                buf.append(line[i + 1])
                i += 1
            elif ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
            buf.append(ch)
        elif ch == "\\" and i + 1 < n:
            buf.append(ch + line[i + 1])
            i += 1
        elif ch == "#" and (not buf or buf[-1] in " \t"):
            break
        elif ch == "$" and line[i + 1 : i + 2] == "(":
            depth += 1
            buf.append("$(")
            i += 1
        elif ch == "(" and depth:
            depth += 1
            buf.append(ch)
        elif ch == ")" and depth:
            depth -= 1
            buf.append(ch)
        elif ch == "`":
            buf.append(ch)
            j = line.find("`", i + 1)
            if j < 0:
                break
            buf.append(line[i + 1 : j + 1])
            i = j
        elif not depth and ch in ";|&":
            parts.append(("".join(buf).strip(), conditional))
            buf = []
            op = ch
            while i + 1 < n and line[i + 1] in ";|&":
                i += 1
                op += line[i]
            conditional = op in ("&&", "||", "|")
        else:
            buf.append(ch)
        i += 1
    parts.append(("".join(buf).strip(), conditional))
    return [(p, c) for p, c in parts if p]


def _first_word(text: str) -> str:
    m = re.match(r"[A-Za-z_\[{}()!]+", text)
    return m.group(0) if m else ""


def _parse(statements: list[tuple[int, str, bool]]) -> list[_Node]:
    root: list[_Node] = []
    # stack entries: (node, current body list)
    stack: list[tuple[_Node, list[_Node]]] = []
    body = root

    def push(node: _Node, first_body: list[_Node]) -> None:
        nonlocal body
        body.append(node)
        stack.append((node, body))
        body = first_body

    def pop() -> None:
        nonlocal body
        if stack:
            _node, parent = stack.pop()
            body = parent

    pending = list(statements)
    k = 0
    while k < len(pending):
        line, text, cond = pending[k]
        k += 1
        word = _first_word(text)
        rest = text[len(word):].strip() if word else text
        if len(stack) > _MAX_DEPTH:
            break
        if word == "if":
            node = _Node("if", line)
            branch: list[_Node] = []
            node.branches.append(branch)
            push(node, branch)
        elif word == "elif" and stack and stack[-1][0].kind == "if":
            node = stack[-1][0]
            branch = []
            node.branches.append(branch)
            body = branch
        elif word == "else" and stack and stack[-1][0].kind == "if":
            node = stack[-1][0]
            node.has_else = True
            branch = []
            node.branches.append(branch)
            body = branch
            if rest:
                pending.insert(k, (line, rest, False))
        elif word == "then":
            if rest:
                pending.insert(k, (line, rest, False))
        elif word == "fi":
            if stack and stack[-1][0].kind == "if":
                pop()
        elif word in ("while", "until", "for", "select", "case") or _FUNC_DEF.match(text) \
                or word in ("{", "("):
            node = _Node("opaque", line, text, conditional=cond)
            push(node, node.branches.append([]) or node.branches[0])
            if word == "{" and rest:
                pending.insert(k, (line, rest, False))
        elif word == "do":
            if rest:
                pending.insert(k, (line, rest, False))
        elif word in ("done", "esac", "}", ")"):
            if stack and stack[-1][0].kind == "opaque":
                pop()
        elif word == "in":
            continue
        else:
            body.append(_Node("simple", line, text, conditional=cond))
    return root


def _assigned_inside(nodes: list[_Node]) -> set[str]:
    """Every variable an opaque body may assign or read into."""
    found: set[str] = set()
    for node in nodes:
        if node.kind == "simple":
            found |= _mutated(node.text)
        elif node.kind == "opaque":
            found |= _mutated(node.text)
            for sub in node.branches:
                found |= _assigned_inside(sub)
        else:
            for sub in node.branches:
                found |= _assigned_inside(sub)
    return found


def _mutated(text: str) -> set[str]:
    out: set[str] = set()
    m = _ASSIGN.match(text)
    if m:
        out.add(m.group(1))
    for rx in (_FOR, _PRINTF_V):
        m = rx.match(text)
        if m:
            out.add(m.group(1))
    m = _READS.match(text)
    if m:
        out |= set(re.findall(_NAME, m.group(1)))
    for found in re.finditer(r"\bread\b((?:\s+-\S+(?:\s+\d+)?)*)((?:\s+" + _NAME + r")*)", text):
        out |= set(found.group(2).split())
    out |= set(_CASE_ASSIGN.findall(text)) if ")" in text and "=" in text else set()
    return out


class ShellVars:
    """What the variables of one script hold at each line."""

    def __init__(self, text: str) -> None:
        self._at: dict[int, _State] = {}
        self._assigned: set[str] = set()
        self._tainted_all = False
        statements = _split_statements(text)
        tree = _parse(statements)
        self._tainted_all = any(_first_word(t) == "eval" for _l, t, _c in statements)
        self._assigned = {n for _l, t, _c in statements for n in _mutated(t)}
        state = _State()
        self._run(tree, state, set(), 0)

    # -- simulation ---------------------------------------------------------------------

    def _run(
        self, nodes: list[_Node], state: _State, unknown: set[str], depth: int,
    ) -> None:
        for node in nodes:
            if state.dead or depth > _MAX_DEPTH:
                return
            if node.kind == "simple":
                self._at[node.line] = state.copy()
                self._simple(node, state, unknown)
            elif node.kind == "if":
                self._at[node.line] = state.copy()
                self._if(node, state, unknown, depth)
            else:
                self._at[node.line] = state.copy()
                inside = set(unknown)
                for body in node.branches:
                    inside |= _assigned_inside(body)
                inside |= _mutated(node.text)
                for name in inside:
                    state.values[name] = _UNKNOWN
                    state.unset.discard(name)
                inner = state.copy()
                for body in node.branches:
                    self._run(body, inner, inside, depth + 1)

    def _simple(self, node: _Node, state: _State, unknown: set[str]) -> None:
        text = node.text
        if node.conditional:
            for name in _mutated(text):
                state.values[name] = _UNKNOWN
                state.unset.discard(name)
            return
        if _first_word(text) in _TERMINATORS:
            state.dead = True
            return
        m = _ASSIGN.match(text)
        if m:
            name, rhs = m.group(1), m.group(2)
            if name in unknown:
                return
            got = self._expand(rhs, state, node.line)
            state.values[name] = frozenset(got.values) if got is not None else _UNKNOWN
            state.unset.discard(name)
            if got is not None and got.maybe_unset:
                state.unset.add(name)
            return
        for name in _mutated(text):
            state.values[name] = _UNKNOWN
            state.unset.discard(name)

    def _if(self, node: _Node, state: _State, unknown: set[str], depth: int) -> None:
        outcomes: list[_State] = []
        for body in node.branches:
            branch = state.copy()
            self._run(body, branch, unknown, depth + 1)
            if not branch.dead:
                outcomes.append(branch)
        if not node.has_else:
            outcomes.append(state.copy())
        if not outcomes:
            state.dead = True
            return
        names: set[str] = set()
        for branch in outcomes:
            names |= set(branch.values)
        for name in names:
            merged: set[str] = set()
            known = True
            unset = False
            for branch in outcomes:
                if name not in branch.values:
                    merged.add("")
                    unset = True
                    continue
                value = branch.values[name]
                if value is _UNKNOWN:
                    known = False
                    break
                merged |= value
                unset = unset or name in branch.unset
            if known and len(merged) <= MAX_ALTERNATIVES:
                state.values[name] = frozenset(merged)
                (state.unset.add if unset else state.unset.discard)(name)
            else:
                state.values[name] = _UNKNOWN
                state.unset.discard(name)

    # -- expansion ----------------------------------------------------------------------

    def _expand(self, raw: str, state: _State, line: int) -> Optional[Expansion]:
        words = _words(raw)
        if words is None:
            return None
        alternatives: list[str] = [""]
        unset = False
        used: list[str] = []
        exact = True
        for kind, value in words:
            if kind == "lit":
                alternatives = [a + value for a in alternatives]
                continue
            held = state.values.get(value) if value in state.values else _UNKNOWN
            if held is _UNKNOWN or self._tainted_all:
                return None
            used.append(value)
            if len(held) != 1:
                exact = False
            if value in state.unset:
                unset = True
            alternatives = [a + h for a in alternatives for h in sorted(held)]
            if len(alternatives) > MAX_ALTERNATIVES:
                return None
        return Expansion(sorted(set(alternatives)), unset, used, exact)

    def expand(self, raw: str, line: int) -> Optional[Expansion]:
        """The alternatives of *raw* (a word as written) at *line*, or ``None``."""
        state = self._at.get(line)
        if state is None or state.dead:
            return None
        got = self._expand(raw, state, line)
        if got is None or not got.variables:
            return None
        return got

    def assigned(self, name: str) -> bool:
        """Whether the script assigns *name* anywhere."""
        return name in self._assigned


_VAR = re.compile(rf"\$(?:\{{({_NAME})\}}|({_NAME}))")


def _words(raw: str) -> Optional[list[tuple[str, str]]]:
    """``[("lit", text) | ("var", name)]`` for a word, or ``None`` when it is not simple."""
    raw = raw.strip()
    out: list[tuple[str, str]] = []
    i = 0
    n = len(raw)
    quote = ""
    while i < n:
        ch = raw[i]
        if ch == "\\" and quote != "'" and i + 1 < n:
            nxt = raw[i + 1]
            if quote == '"' and nxt not in '"\\$`':
                out.append(("lit", ch))
                i += 1
                continue
            out.append(("lit", nxt))
            i += 2
            continue
        if quote == "'":
            if ch == "'":
                quote = ""
            else:
                out.append(("lit", ch))
            i += 1
            continue
        if ch == "'" and not quote:
            quote = "'"
            i += 1
            continue
        if ch == '"':
            quote = "" if quote == '"' else '"'
            i += 1
            continue
        if ch == "`":
            return None
        if ch == "$":
            m = _VAR.match(raw, i)
            if m is None:
                return None
            out.append(("var", m.group(1) or m.group(2)))
            i = m.end()
            continue
        if not quote and ch in " \t*?[({<>":
            return None
        out.append(("lit", ch))
        i += 1
    if quote:
        return None
    merged: list[tuple[str, str]] = []
    for kind, value in out:
        if merged and kind == "lit" and merged[-1][0] == "lit":
            merged[-1] = ("lit", merged[-1][1] + value)
        else:
            merged.append((kind, value))
    return merged
