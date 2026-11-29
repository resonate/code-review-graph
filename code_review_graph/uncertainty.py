"""Honest uncertainty markers for graph results (#314, #819, #850, #851, #984).

A bare ``result_count: 0`` is ambiguous. It can mean "the code really has no
such relationship", or it can mean "this graph cannot see that relationship":
the target was never indexed, the graph is behind the working tree, or the
target's language has a known static-analysis blind spot. Reading agents take
the first meaning, and then either draw a wrong conclusion or abandon the
graph and grep the whole repository.

One short sentence on the empty case is therefore a *token saving*, not a
cost: it replaces a multi-thousand-token fallback search with roughly thirty
tokens of honesty. To keep that trade favourable the marker is hard-capped at
``MAX_CONFIDENCE_CHARS`` and is attached only when a result list is empty, or
when call-site rows in it are name matches rather than confirmed links, so a
response whose results are all certain stays byte-identical to before.

The language table below is data, not scattered conditionals. Every entry
describes a gap that is real in this codebase *today*; capabilities that have
since been implemented (Go struct/interface embedding, Kotlin imports,
dotted-stem JS/TS import resolution, Python keyword-argument callbacks) are
deliberately absent.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .amqp_join import EXCHANGE_PREFIX, has_amqp_edges
from .constants import GIT_TIMEOUT
from .graph import _sanitize_name
from .incremental import _load_ignore_patterns, _should_ignore
from .parser import normalize_file_path

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .graph import GraphStore

logger = logging.getLogger(__name__)

# Hard token budget. Compact context is the whole point of this project, so
# an advisory sentence that grows past this is a regression, not a feature.
MAX_CONFIDENCE_CHARS = 140

# Synthetic pattern names for the entry points that take no ``pattern``
# argument, so one table can serve every caller.
IMPACT_PATTERN = "impact_radius"

_UPDATE_HINT = "run `code-review-graph update`"

_WHITESPACE = re.compile(r"\s+")


# ---------------------------------------------------------------------------
# Known static-analysis gaps, as data
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LanguageGap:
    """One verified blind spot in the parser, scoped to the queries it affects.

    ``patterns`` is what keeps the note honest: a container-resolution caveat
    belongs on ``callers_of`` and ``tests_for``, and never on ``file_summary``,
    whose empty result has nothing to do with call resolution.
    """

    languages: frozenset[str]
    patterns: frozenset[str]
    note: str


_JS_FAMILY = frozenset({"javascript", "typescript", "tsx"})

# Patterns answered from CALLS edges, where an unresolved dynamic call site
# can hide a real answer. ``references_to`` is deliberately excluded: it reads
# REFERENCES edges, which is exactly where an unresolved handoff does land.
_CALL_PATTERNS = frozenset({
    "callers_of", "callees_of", "tests_for", "advises", "advised_by", IMPACT_PATTERN,
})
# Patterns answered from IMPORTS_FROM edges.
_IMPORT_PATTERNS = frozenset({"imports_of", "importers_of", IMPACT_PATTERN})

# Order matters: the first entry matching (language, pattern) is emitted.
LANGUAGE_GAPS: tuple[LanguageGap, ...] = (
    LanguageGap(
        languages=frozenset({"php"}),
        patterns=_IMPORT_PATTERNS,
        note=(
            "php dynamic include/require paths are not evaluated, so "
            "importers can be missing here (#819)"
        ),
    ),
    LanguageGap(
        languages=frozenset({"php"}),
        patterns=_CALL_PATTERNS,
        note=(
            "php container-resolved and constructor-injected calls are not "
            "statically traced, so callers can be missing (#850, #851)"
        ),
    ),
    LanguageGap(
        languages=_JS_FAMILY,
        patterns=frozenset({"handlers_of", "endpoints_for"}),
        note=(
            "js/ts route registration is not indexed and endpoint edges are "
            "spring-only, so handlers can be missing"
        ),
    ),
    LanguageGap(
        languages=_JS_FAMILY,
        patterns=_IMPORT_PATTERNS,
        note=(
            "npm-aliased imports resolve only to one local package whose "
            "version fits the alias, so importers can be missing here (#343)"
        ),
    ),
    LanguageGap(
        languages=_JS_FAMILY,
        patterns=_CALL_PATTERNS,
        note=(
            "js/ts callbacks land on REFERENCES not CALLS, and obj[name]() "
            "is unresolved, so callers can be missing"
        ),
    ),
    # gap_note() returns only the first match per (language, patterns) (see
    # its docstring), so a second java/_CALL_PATTERNS entry would never be
    # reached. The AOP gap narrowed by #592 (within/args/target/this,
    # cross-aspect refs, compound booleans) and the separate reflective-
    # invocation gap are folded into one note for that reason.
    LanguageGap(
        languages=frozenset({"java"}),
        patterns=_CALL_PATTERNS,
        note=(
            "java aop pointcuts (within/args/target/this, cross-aspect "
            "refs, compound booleans) and reflective calls are not "
            "resolved (#592)"
        ),
    ),
    LanguageGap(
        languages=frozenset({"java"}),
        patterns=frozenset({"publishers_of", "listeners_of"}),
        note=(
            "java spring events: publishEvent(new X()) and @EventListener/"
            "@TransactionalEventListener are indexed; ApplicationListener is not"
        ),
    ),
    LanguageGap(
        languages=frozenset({"go"}),
        patterns=frozenset({"inheritors_of"}),
        note=(
            "go interface satisfaction is structural, never declared, so "
            "implementers can be missing from inheritors_of"
        ),
    ),
    LanguageGap(
        languages=frozenset({"csharp"}),
        patterns=_CALL_PATTERNS,
        note=(
            "c# di-container registrations are not statically traced, so "
            "interface-typed callers can be missing here"
        ),
    ),
    LanguageGap(
        languages=frozenset({"python"}),
        patterns=_CALL_PATTERNS,
        note=(
            "python getattr dispatch and decorator-based registration are "
            "not statically traced, so callers can be missing here"
        ),
    ),
)


def gap_note(language: str | None, pattern: str) -> str | None:
    """Return the first verified gap note for *language* under *pattern*."""
    if not language:
        return None
    normalized = language.strip().lower()
    for gap in LANGUAGE_GAPS:
        if normalized in gap.languages and pattern in gap.patterns:
            return gap.note
    return None


# ---------------------------------------------------------------------------
# Budgeting and sanitisation
# ---------------------------------------------------------------------------


def _clip(text: str, limit: int) -> str:
    """Truncate *text* to *limit* characters, marking the cut."""
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)] + "~"


def _clean(text: str) -> str:
    """Make attacker-controlled source text safe to embed in one line.

    ``_sanitize_name`` is the project's established defence: it strips ASCII
    control characters and caps length. It deliberately keeps tabs and
    newlines, which would let a crafted node name break this single-line
    advisory into fake extra lines, so they are collapsed here as well.
    """
    cleaned = _sanitize_name(text, max_len=MAX_CONFIDENCE_CHARS)
    return _WHITESPACE.sub(" ", cleaned).strip()


def _fragment(text: str, limit: int) -> str:
    """Sanitized text, guaranteed to fit *limit* characters."""
    return _clip(_clean(text), max(1, limit))


def _bounded(note: str) -> str:
    """Final gate: nothing leaves this module over the budget."""
    return _fragment(note, MAX_CONFIDENCE_CHARS)


def _interpolated(prefix: str, value: str, suffix: str) -> str:
    """Build ``prefix + value + suffix`` without letting *value* blow the cap."""
    budget = MAX_CONFIDENCE_CHARS - len(prefix) - len(suffix)
    return f"{prefix}{_fragment(value, budget)}{suffix}"


def _target_fragment(target: str, limit: int) -> str:
    """Fit a query target into *limit*, keeping the half that identifies it.

    Qualified names are ``path::symbol``, so a left-anchored truncation throws
    away the symbol and keeps a directory prefix, the least useful half. Drop
    to the bare symbol before resorting to clipping. The split runs on the raw
    target because sanitising first can cut the ``::`` off a very long path.
    """
    cleaned = _clean(target)
    if len(cleaned) <= limit:
        return cleaned
    if "::" in target:
        symbol = _clean(target.rsplit("::", 1)[-1])
        if 0 < len(symbol) <= limit:
            return symbol
    return _clip(cleaned, max(1, limit))


def _interpolated_target(prefix: str, target: str, suffix: str) -> str:
    """``_interpolated`` for query targets, which are qualified names."""
    budget = MAX_CONFIDENCE_CHARS - len(prefix) - len(suffix)
    return f"{prefix}{_target_fragment(target, budget)}{suffix}"


# ---------------------------------------------------------------------------
# Individual markers
# ---------------------------------------------------------------------------


def not_indexed_note(target: str) -> str:
    """Say that the graph never saw *target*, so the zero proves nothing."""
    return _interpolated_target(
        "target not indexed: no node matching '",
        target,
        "', so this 0 is not evidence that none exist",
    )


def unresolved_stale_note(target: str) -> str:
    """Say the target is missing from a graph that predates HEAD.

    A stale graph explains the miss and has a remedy, so it outranks the
    flat "not indexed" wording, which reads like a permanent limitation.
    """
    return _interpolated_target(
        "graph is stale: no node matching '",
        target,
        "'; the graph predates HEAD, so run `code-review-graph update` first",
    )


def _confirmed_note(target: str, current: bool) -> str:
    """Say the zero is a real absence, so the agent can stop searching.

    The strong wording is only used when currency was actually checked. When
    it could not be (no VCS, no build metadata), the weaker sentence still
    saves the fallback search without claiming something unverified.
    """
    if current:
        return _interpolated_target(
            "'", target,
            "' is indexed and the graph is current, so this 0 is a real absence",
        )
    return _interpolated_target(
        "'", target,
        "' is indexed and no such edge is recorded; graph currency unverified",
    )


_HTTP_HANDLER_RE = re.compile(
    r"(?:^|_)(?:endpoint|handler|view|route|callback)(?:$|_)|"
    r"^(?:get|post|put|patch|delete)_\w+$|^(?:do|handle|serve)_\w+$",
)


def _served_routes(store: Any, node: Any) -> str:
    """``GET /a, POST /b`` for the endpoints a function has a HANDLES edge to."""
    try:
        seen: list[str] = []
        for edge in store.get_edges_by_source(node.qualified_name):
            if edge.kind != "HANDLES":
                continue
            extra = edge.extra or {}
            label = f"{extra.get('http_method', '')} {extra.get('route', '')}".strip()
            if label and label not in seen:
                seen.append(label)
        return ", ".join(seen[:5])
    except Exception:
        return ""


def _route_note(pattern: str, target: str, node: Any, store: Any = None) -> str | None:
    """Reword a zero for a route query whose target may be a route the graph missed.

    ``handlers_of`` takes an *endpoint* and ``endpoints_for`` a *handler*. A zero
    for a decorated function, or one named like an HTTP handler, is not proof
    that it serves no route: the route may be registered where the parser does
    not look (a router object it could not tell from another object, a
    registration built at run time, a framework it does not read).
    """
    if pattern not in ("handlers_of", "endpoints_for"):
        return None
    kind = getattr(node, "kind", "")
    if kind == "Endpoint":
        return None
    extra = getattr(node, "extra", None) or {}
    decorated = bool(extra.get("decorators"))
    name = str(getattr(node, "name", "") or "")
    if not (decorated or _HTTP_HANDLER_RE.search(name)):
        return None
    if pattern == "handlers_of":
        served = _served_routes(store, node)
        if served:
            return _interpolated_target(
                "'", target,
                "' is a handler, not an endpoint: handlers_of takes an endpoint. "
                f"It serves {served}; use endpoints_for to list them",
            )
        return _interpolated_target(
            "'", target,
            "' is a function, not an endpoint, so no HANDLES edge points at it: "
            "handlers_of takes an endpoint (use endpoints_for to list the routes "
            "this function serves); this 0 does not mean it serves none",
        )
    return _interpolated_target(
        "route may not be statically visible: no HANDLES edge leaves '", target,
        "' (checked FastAPI/Flask route decorators, add_api_route and add_url_rule); "
        "not proof it serves none",
    )


# ---------------------------------------------------------------------------
# Zeros that are about what a pattern reads, not about the code
# ---------------------------------------------------------------------------

# The in-edge kind each "who uses X" pattern reads, and the pattern that reads a kind.
# ``inheritors_of`` is not a reader here: "no subclasses" is a fact about a called
# function whatever calls it, so its zero keeps the confirmed wording.
_PATTERN_IN_KINDS: dict[str, frozenset[str]] = {
    "callers_of": frozenset({"CALLS"}),
    "references_to": frozenset({"REFERENCES"}),
    "importers_of": frozenset({"IMPORTS_FROM"}),
}
_KIND_PATTERN = {
    "CALLS": "callers_of",
    "REFERENCES": "references_to",
    "IMPORTS_FROM": "importers_of",
    "INHERITS": "inheritors_of",
    "IMPLEMENTS": "inheritors_of",
}
# Patterns whose zero for an SQL node says nothing: no edge of theirs ends at SQL.
_SQL_UNLINKED_PATTERNS = frozenset({
    "callers_of", "references_to", "importers_of", "inheritors_of", "tests_for", "callees_of",
})
_LINK_KINDS = ("CALLS", "REFERENCES", "IMPORTS_FROM", "INHERITS", "IMPLEMENTS", "TESTED_BY")
_WORKFLOW_DIR = re.compile(r"(?:^|/)\.github/workflows/[^/]+\.ya?ml$")
_ACTIONS_PREFIX = "external:github-actions:"


def _other_in_edges_note(store: Any, pattern: str, target: str, node: Any) -> str | None:
    """Say which in-edges the target does have when the pattern reads another kind.

    ``references_to`` reads REFERENCES only, so a method with 128 bound CALLS answers 0.
    That 0 is true of REFERENCES and says nothing about use: name the kinds and the
    pattern that reads them.
    """
    read = _PATTERN_IN_KINDS.get(pattern)
    if read is None:
        return None
    rows = store._conn.execute(
        "SELECT kind, COUNT(*) FROM edges WHERE target_qualified = ? GROUP BY kind",
        (node.qualified_name,),
    ).fetchall()
    others = sorted(
        (str(kind), int(count)) for kind, count in rows
        if kind in _KIND_PATTERN and kind not in read and count
    )
    if not others:
        return None
    counts = ", ".join(f"{count} {kind}" for kind, count in others)
    use = ", ".join(dict.fromkeys(_KIND_PATTERN[kind] for kind, _count in others))
    return _interpolated_target(
        "'", target,
        f"' has {counts} in-edge(s), which {pattern} does not read: use {use}",
    )


def _language_links_exist(store: Any, language: str) -> bool:
    """Whether any link edge ends at a node of *language* (one indexed probe per kind)."""
    marks = ",".join("?" for _ in _LINK_KINDS)
    row = store._conn.execute(
        "SELECT 1 FROM nodes n WHERE n.language = ? AND EXISTS ("  # nosec B608
        f"SELECT 1 FROM edges e WHERE e.target_qualified = n.qualified_name "
        f"AND e.kind IN ({marks})) LIMIT 1",
        (language, *_LINK_KINDS),
    ).fetchone()
    return row is not None


def _unlinked_kind_note(store: Any, pattern: str, target: str, node: Any) -> str | None:
    """Say a zero is about a node kind the graph does not link, not about the code.

    Three cases, each checked against the graph so the sentence stops being said the day
    an indexer starts writing those links: SQL tables and routines (nodes only), HCL
    blocks asked for callees (their links are REFERENCES, never CALLS), and GitHub
    Actions workflow files (a ``uses:`` is stored as ``external:github-actions:...``).
    """
    language = str(getattr(node, "language", "") or "").lower()
    file_path = normalize_file_path(str(getattr(node, "file_path", "") or ""))
    if language == "sql" and pattern in _SQL_UNLINKED_PATTERNS:
        if _language_links_exist(store, "sql"):
            return None
        return _interpolated_target(
            "'", target,
            "' is SQL: tables and routines are indexed but not linked to their users, "
            "so this 0 is not evidence; search the code",
        )
    if language == "hcl" and pattern == "callees_of":
        # A file is asked about through its blocks: the edges carry the file they are in.
        column = "file_path" if getattr(node, "kind", "") == "File" else "source_qualified"
        row = store._conn.execute(
            f"SELECT COUNT(*) FROM edges WHERE {column} = ? AND kind = 'REFERENCES'",  # nosec B608
            (node.file_path if column == "file_path" else node.qualified_name,),
        ).fetchone()
        count = int(row[0])
        if not count:
            return None
        return _interpolated_target(
            "'", target,
            f"' is HCL: its {count} outgoing link(s) are REFERENCES, which callees_of "
            "does not read",
        )
    if (
        language == "yaml"
        and pattern in ("importers_of", "references_to", "callers_of")
        and _WORKFLOW_DIR.search(file_path)
    ):
        tail = "/.github/workflows/" + file_path.rsplit("/", 1)[-1]
        like = tail.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        row = store._conn.execute(
            "SELECT COUNT(*) FROM edges WHERE kind = 'IMPORTS_FROM' "
            "AND (target_qualified LIKE ? ESCAPE '\\' OR target_qualified LIKE ? ESCAPE '\\')",
            (f"{_ACTIONS_PREFIX}%{like}", f"{_ACTIONS_PREFIX}%{like}@%"),
        ).fetchone()
        return (
            "GitHub Actions `uses:` links are not file edges "
            f"({int(row[0])} here name this file); ask cross_repo_requests_tool origin=workflow"
        )
    return None


def _live_git_head(root: Path) -> str | None:
    """Read the checked-out commit.

    Imported lazily: ``tools._common`` pulls in the tool modules, which import
    this module, so a module-level import would be circular. The call costs a
    subprocess, which is why staleness is only ever checked on an empty result
    and never on the hot path.
    """
    from .tools._common import _read_live_git_head

    return _read_live_git_head(root)


def _untracked_sources(root: Path, store: GraphStore) -> int | None:
    """Count source files git has never seen, which the index cannot contain.

    ``update`` discovers changes through git, so a file that was never added
    is absent from the graph however current the build is. Neither signal in
    ``_staleness`` can see it: the build commit still matches HEAD, and a file
    the graph holds no row for has no mtime to compare against. The gap is
    widest exactly when it matters most, because the files an agent has just
    written are the ones it is about to ask about.

    "Source" is calibrated from the graph rather than a fixed extension list,
    so a repo whose languages this build does not parse never reports a file
    the index was never going to hold. ``--exclude-standard`` honours
    ``.gitignore``, and the graph's own ignore rules are applied on top, since
    ``git add`` cannot bring in a file the graph is told to skip.

    A file the graph already holds is not counted: ``watch`` indexes a new
    file whether or not git has seen it. ``ls-files`` lists only what lies
    under ``root`` (``-- .`` says so explicitly), so a graph rooted below the
    repository top level never counts its siblings, and it prints paths
    relative to ``root``. ``git status --porcelain`` does neither: it reports
    the whole repository relative to the top level, and those paths never
    match a stored one once the graph root is a subfolder.

    Returns ``None`` when the scan could not run, which proves nothing either
    way. A clean tree returns before the graph's file inventory is read.
    """
    try:
        result = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard", "-z", "--", "."],
            capture_output=True,
            cwd=str(root),
            timeout=GIT_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    candidates = [os.fsdecode(record) for record in result.stdout.split(b"\0") if record]
    if not candidates:
        return 0
    # Stored paths may be absolute or repo-relative; anchoring handles both.
    indexed_files = {normalize_file_path(root / stored) for stored in store.get_all_files()}
    # Lowercased because that is how the parser picks a language by suffix.
    indexed_suffixes = {
        suffix for suffix in (Path(stored).suffix.lower() for stored in indexed_files) if suffix
    }
    if not indexed_suffixes:
        return 0
    ignore_patterns = _load_ignore_patterns(root)
    return sum(
        1 for relative in candidates
        if Path(relative).suffix.lower() in indexed_suffixes
        and normalize_file_path(root / relative) not in indexed_files
        and not _should_ignore(relative, ignore_patterns)
    )


def _is_untracked_note(note: str) -> bool:
    """Distinguish the untracked signal from the two commit/mtime ones.

    An unresolved target on a stale graph is rewritten into wording about the
    target; that rewrite would drop the file count, which is the actionable
    part here.
    """
    return "untracked by git" in note


def _untracked_note(count: int) -> str:
    """Say the working tree holds source the index was never offered."""
    # The suffix has to leave room for the count: at 140 characters it left
    # none, and _fragment clipped every count past 9 to "1~" — the one part of
    # the sentence an agent can act on. 128 leaves twelve digits.
    return _interpolated(
        "",
        str(count),
        " source file(s) untracked by git, absent from the index, so this 0 "
        "may be short; `git add` them, then `code-review-graph update`",
    )


def _settled(root: Path, store: GraphStore, verified: bool) -> tuple[str | None, bool]:
    """Last check before a caller is allowed to treat the graph as current.

    Reached from both places where the commit and mtime signals find nothing
    wrong, including the early return taken when a graph carries no build
    timestamp. Untracked source is the only remaining way for the index to be
    missing content, so it has to be answered on every such path rather than
    on the one that happens to have metadata.
    """
    untracked = _untracked_sources(root, store)
    if untracked is None:
        # The scan failed, so the caller may not claim a real absence.
        return None, False
    if untracked:
        return _untracked_note(untracked), False
    return None, verified


def _staleness(
    store: GraphStore, root: Path, file_path: str | None,
) -> tuple[str | None, bool]:
    """Return ``(stale_note, currency_verified)`` for the graph.

    Two independent signals, either of which can prove staleness: the build
    commit versus the checked-out commit, and the target file's mtime versus
    the build timestamp. The second matters because a commit match says
    nothing about uncommitted edits. ``currency_verified`` is only ``True``
    when a check actually ran and passed, so callers never confuse "checked
    and fresh" with "could not check".
    """
    stored_sha = store.get_metadata("git_head_sha")
    live_sha = _live_git_head(root) if stored_sha else None
    if stored_sha and live_sha and live_sha != stored_sha:
        return (
            "graph is stale: built at an older commit than HEAD, so this "
            f"0 may be out of date; {_UPDATE_HINT}"
        ), False
    commit_verified = bool(stored_sha and live_sha)

    built_at_raw = store.get_metadata("last_updated")
    if not built_at_raw or not file_path:
        return _settled(root, store, commit_verified and not file_path)
    try:
        # Graphs store absolute or repo-relative paths depending on how they
        # were built, so anchor relative ones rather than stat-ing the CWD.
        path = Path(file_path)
        if not path.is_absolute():
            path = root / path
        built_at = datetime.fromisoformat(built_at_raw)
        mtime = os.stat(path).st_mtime
        # Match the stored timestamp's awareness so the comparison is valid
        # for both naive (legacy) and timezone-aware build records.
        changed_at = datetime.fromtimestamp(mtime, tz=built_at.tzinfo)
    except (OSError, OverflowError, TypeError, ValueError):
        return None, False
    if changed_at > built_at:
        return _interpolated(
            "graph is stale: ",
            path.name,
            f" changed after the last build; {_UPDATE_HINT}",
        ), False
    # Last, so every message this function already produced is unchanged. It
    # only fires where the two checks above found nothing wrong — which is
    # precisely where the caller would otherwise claim a real absence.
    return _settled(root, store, commit_verified)


# ---------------------------------------------------------------------------
# Public entry points, one per tool that can return an empty result
# ---------------------------------------------------------------------------


def _amqp_unindexed_note(store: GraphStore, pattern: str, target: str) -> str | None:
    """Say a zero for an AMQP exchange means nothing when no AMQP edge is indexed at all.

    ``listeners_of`` and ``publishers_of`` on ``external:rabbitmq:<exchange>`` answer from
    edges that end at an exchange. A graph with none (an older index, or a repo that does not
    use RabbitMQ) cannot say whether the exchange has listeners, so the 0 is about the graph,
    not the brokers. An empty graph keeps its own note. When some AMQP edge is indexed this
    returns ``None`` and the usual note applies.
    """
    if pattern not in ("listeners_of", "publishers_of") or not target.startswith(EXCHANGE_PREFIX):
        return None
    if store.get_stats().total_nodes == 0 or has_amqp_edges(store):
        return None
    return (
        "no AMQP bindings are indexed in this graph (no edge ends at "
        f"{EXCHANGE_PREFIX}...), so this 0 says nothing about the brokers; rebuild the graph "
        "with a version that indexes exchange bindings, or search the code directly"
    )


def _edge_only_target_note(store: GraphStore, pattern: str, target: str) -> str | None:
    """Say an ``external:`` target is in the graph as an edge end even though it has no node.

    Queues, topics and exchanges are written as the end of edges and never as nodes, so
    "no node matches" would wrongly call a target the graph knows "not indexed". When other
    edges end there, say which kinds, so the 0 is read as "none of the kind asked for".
    """
    if not target.startswith("external:"):
        return None
    rows = store._conn.execute(
        "SELECT kind, COUNT(*) FROM edges WHERE target_qualified = ? GROUP BY kind ORDER BY kind",
        (target,),
    ).fetchall()
    if not rows:
        return None
    kinds = ", ".join(f"{kind} {count}" for kind, count in rows)
    return _interpolated_target(
        f"no {pattern} edge ends at '",
        target,
        f"', but other edges do ({kinds}): the target is in the graph",
    )


def empty_query_confidence(
    store: GraphStore,
    root: Path,
    pattern: str,
    target: str,
    node: Any | None = None,
) -> str | None:
    """Return the marker for an empty ``query_graph`` result, or ``None``.

    The priority order is deliberate: an unresolved target makes the zero
    meaningless, a stale graph makes it untrustworthy, and a known language
    gap makes it incomplete. Only when none of those hold is the zero worth
    believing, and saying so is what stops an agent grepping anyway.
    """
    try:
        amqp_note = _amqp_unindexed_note(store, pattern, target)
        if amqp_note:
            return _bounded(amqp_note)
        if node is None:
            edge_only_note = _edge_only_target_note(store, pattern, target)
            if edge_only_note:
                return _bounded(edge_only_note)
            if store.get_stats().total_nodes == 0:
                return _bounded(
                    "graph is empty: nothing is indexed, so this 0 says "
                    "nothing about the code; run `code-review-graph build`"
                )
            stale, _unused = _staleness(store, root, None)
            if stale:
                return _bounded(stale if _is_untracked_note(stale)
                                else unresolved_stale_note(target))
            if target.startswith("external:"):
                return _bounded(_interpolated_target(
                    "no edges for this target: nothing ends at '", target,
                    "' (an edge end, not a node)",
                ))
            return _bounded(not_indexed_note(target))

        stale, current = _staleness(store, root, getattr(node, "file_path", None))
        if stale:
            return _bounded(stale)

        # What the pattern does not read comes before the language caveats: it is a
        # fact about this target with a next step, where a caveat is only a maybe.
        for unread in (_other_in_edges_note, _unlinked_kind_note):
            unread_note = unread(store, pattern, target, node)
            if unread_note:
                return _bounded(unread_note)

        gap = gap_note(getattr(node, "language", None), pattern)
        if gap:
            return _bounded(gap)

        route_note = _route_note(pattern, target, node, store)
        if route_note:
            return _bounded(route_note)

        return _bounded(_confirmed_note(target, current))
    except Exception:
        # An advisory marker must never turn a working tool call into an
        # error. Degrading to "no marker" restores exactly today's response.
        logger.debug("Could not compute empty-result confidence", exc_info=True)
        return None


def empty_impact_confidence(
    store: GraphStore,
    root: Path,
    changed_files: list[str],
    resolved_files: list[str],
    language: str | None = None,
) -> str | None:
    """Return the marker for an empty ``get_impact_radius`` blast radius."""
    try:
        if not resolved_files:
            unknown = changed_files[0] if changed_files else ""
            return _bounded(not_indexed_note(Path(unknown).name if unknown else ""))

        stale, current = _staleness(store, root, resolved_files[0])
        if stale:
            return _bounded(stale)

        gap = gap_note(language, IMPACT_PATTERN)
        if gap:
            return _bounded(gap)

        if current:
            return _bounded(
                "changed files are indexed and the graph is current, so this "
                "0 is a real absence"
            )
        return _bounded(
            "changed files are indexed and nothing depends on them; graph "
            "currency unverified"
        )
    except Exception:
        logger.debug("Could not compute empty-impact confidence", exc_info=True)
        return None


def guessed_calls_confidence(split: dict[str, int] | None) -> str | None:
    """Return the marker for call-site rows that are only name matches.

    A row marked ``target_resolution`` says it is a guess; this says how much of
    the answer is, and how to ask for the rest.
    """
    if not split or not split.get("unresolved"):
        return None
    total = split["unresolved"] + split.get("direct", 0)
    return _bounded(
        f"{split['unresolved']} of {total} call sites match by name only and may "
        "be wrong; resolution='direct' keeps the confirmed ones"
    )


def empty_search_confidence(
    store: GraphStore,
    root: Path,
    query: str,
) -> str | None:
    """Return the marker for a ``semantic_search_nodes`` run with zero hits."""
    try:
        if store.get_stats().total_nodes == 0:
            return _bounded(
                "graph is empty: nothing is indexed, so this 0 says nothing "
                "about the code; run `code-review-graph build`"
            )

        stale, _current = _staleness(store, root, None)
        if stale:
            return _bounded(stale)

        return _bounded(_interpolated(
            "no indexed node matches '",
            query,
            "'; search covers names, paths and signatures, not source text",
        ))
    except Exception:
        logger.debug("Could not compute empty-search confidence", exc_info=True)
        return None
