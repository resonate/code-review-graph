"""Shell ``trap`` handlers: which function a ``trap`` command runs.

``trap cleanup EXIT`` and ``trap 'cleanup; exit 1' ERR`` run ``cleanup`` when the
signal arrives, so the function is used even though no line calls it. The parser
reads the command's arguments here and links only a name the file itself defines
as a function; ``rm -f "$tmp"`` and other commands name nothing in the graph.
"""

from __future__ import annotations

import re
from typing import Iterable, Optional

# One command word: no ``=`` (an assignment prefix), no ``$`` or quote.
_COMMAND_WORD = re.compile(r"([A-Za-z_][A-Za-z0-9_.:-]*)(?:\s|$)")
_SEPARATORS = re.compile(r";|&&|\|\||\n")
_MAX_SEGMENTS = 16


def _unquote(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] in ("'", '"') and text[-1] == text[0]:
        return text[1:-1]
    return text


def trap_action_and_signals(node) -> Optional[tuple[str, list[str]]]:
    """The action text and signal names of a ``trap`` command node, or ``None``.

    ``None`` for any command that is not ``trap ACTION SIGNAL...``: listing
    (``trap -l``, ``trap -p``), a reset (``trap - EXIT``) or no signal.
    """
    words: list[str] = []
    seen_name = False
    for child in node.children:
        if child.type == "command_name":
            if child.text.decode("utf-8", errors="replace").strip() != "trap":
                return None
            seen_name = True
        elif seen_name and child.is_named and child.type != "comment":
            if child.type in ("variable_assignment", "file_redirect", "heredoc_redirect"):
                continue
            words.append(child.text.decode("utf-8", errors="replace"))
    # Leading options: ``--`` ends them; ``-l`` and ``-p`` only list.
    while words and words[0].startswith("-") and words[0] != "-":
        flag = words.pop(0)
        if flag == "--":
            break
        if flag in ("-l", "-p"):
            return None
    if len(words) < 2:
        return None
    action = _unquote(words[0])
    if action in ("", "-"):
        return None
    return action, [_unquote(w) for w in words[1:]]


def handler_names(action: str, defined: Iterable[str]) -> list[str]:
    """Functions in *defined* that the trap action starts a command with."""
    known = set(defined)
    found: list[str] = []
    for segment in _SEPARATORS.split(action)[:_MAX_SEGMENTS]:
        match = _COMMAND_WORD.match(segment.strip())
        if match and match.group(1) in known and match.group(1) not in found:
            found.append(match.group(1))
    return found
