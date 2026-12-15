"""Blast radius of a pull request, worked out from its changed files alone.

A review bot cannot index every pull request: the graph a server holds is built from the
default branch, so a file the pull request adds is not in it. This module reads only the
files the pull request touches, straight from Git, parses each one in memory with the same
parser a build uses, and compares the result with the graph of the base. Nothing is
written to the graph.

* A symbol that the base graph also has and that a changed line overlaps is **changed**;
  the graph then says what reaches it.
* A symbol only the new file has is **added**: nothing in the base calls it yet.
* A symbol only the base graph has, in a file the pull request changes or deletes, is
  **removed**: its callers in the base graph are the ones that would break.
* Routes come from the parse, so a route the pull request adds is listed even though no
  graph holds it.

Where the answer rests on a guess the result says so (``notes``): a stacked pull request,
a Python route whose router prefix lives in a file the pull request does not touch, a
shallow clone without a merge base.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, NamedTuple, Optional

from .changes import _SAFE_GIT_REF, DiffRanges, _parse_unified_diff
from .constants import (
    GIT_TIMEOUT,
    IMPACT_DEFAULT_EDGE_DIRECTION,
    IMPACT_DIRECTION_INCOMING,
    IMPACT_EDGE_DIRECTIONS,
)
from .endpoint_index import extract_endpoints
from .graph import GraphNode, GraphStore
from .new_code import NewSymbol
from .new_code import collect as collect_new_symbols

logger = logging.getLogger(__name__)

#: Files parsed for one pull request. Past this the rest are listed unparsed.
MAX_PARSED_FILES = 300
#: A file larger than this is listed, not parsed.
MAX_FILE_BYTES = 1_000_000
#: Bytes of file content read for one pull request; past this the rest are listed unparsed.
MAX_TOTAL_BYTES = 32_000_000
#: Output Git may produce for one command (a diff, a file list) before the run is refused.
MAX_GIT_OUTPUT = 16_000_000
#: Changed files looked at for one pull request; the rest are counted, not read.
MAX_CHANGED_FILES = 5_000
#: Hops the reach walk follows from a changed symbol.
DEFAULT_DEPTH = 4
#: Edges that say a node is used by another (the rest are structure or test links).
_NON_USE_EDGES = frozenset({"CONTAINS", "TESTED_BY"})
#: Nodes one reach walk may visit.
MAX_REACHED_NODES = 5_000
#: Nodes all the reach walks of one request may visit together.
MAX_REACH_VISITS = 50_000

#: Config nodes read for one pull request, per file and in all; the rest are counted, not listed.
MAX_ADDED_CALLS_PER_FILE = 500
MAX_CONFIG_PATHS_PER_FILE = 200
MAX_CONFIG_PATHS = 1_000
#: Config files compared (head against base) for one pull request.
MAX_CONFIG_FILES = 50

#: Node kinds that count as a symbol a pull request can change, add or remove.
_SYMBOL_KINDS = ("Function", "Test", "Class")
#: Of those, the kinds a changed line marks as changed. A class holds its methods, so a
#: line inside a method would otherwise mark the whole class.
_CHANGEABLE_KINDS = ("Function", "Test")

#: A Flyway-style migration: SQL under a ``migration`` directory, at any depth below it (Flyway
#: reads subfolders such as ``db/migration/common/``).
_MIGRATION_RE = re.compile(r"(^|/)(db/)?migrations?/(?:[^/]+/)*[^/]+\.sql$", re.IGNORECASE)
_SQL_STATEMENT_RE = re.compile(
    r"\b(create(?:\s+unique)?\s+(?:table|index|view|sequence)(?:\s+if\s+not\s+exists)?"
    r"|alter\s+table(?:\s+if\s+exists)?|drop\s+(?:table|index|view|column|constraint)"
    r"(?:\s+if\s+exists)?)\s+([\w.\"]+)",
    re.IGNORECASE,
)
#: A data statement at the start of a statement (the start of a line, or right after a ``;``),
#: so a clause inside another statement is not read as one.
_SQL_DATA_RE = re.compile(
    r"(?:^|;)[ \t]*(insert\s+into|update|delete\s+from|truncate(?:\s+table)?)\s+"
    r"(?!set\b)([\w.\"]+)",
    re.IGNORECASE | re.MULTILINE,
)
#: A line comment, or a block comment to its ``*/`` or, when it never closes, to the end of the
#: text. The body is read once with no lazy scan, so a file of unterminated ``/*`` openers (the
#: text is untrusted) costs one pass, not one pass per opener.
_SQL_COMMENT_RE = re.compile(r"--[^\n]*|/\*(?:[^*]|\*(?!/))*(?:\*/|$)")


_URL_USERINFO_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@\s]*@")


def _scrub(text: str) -> str:
    """Drop the user and password of any URL in *text*; Git echoes the remote on a failed fetch."""
    return _URL_USERINFO_RE.sub(r"\1", text)


class PullRequestError(ValueError):
    """The pull request's files could not be read; the message says why."""


class AddedCall(NamedTuple):
    """One call an added file makes out of itself, as the in-memory parse read it.

    ``form`` says how the source writes it: ``"bare"`` (``foo(x)``), ``"self"``
    (``this.foo``, ``self.foo``, ``super.foo``), ``"receiver"`` (``obj.foo``, ``Type.foo``,
    ``a().foo``) or ``""`` when the line does not show it. ``receiver`` is the receiver text
    when it is one plain identifier, ``receiver_type`` the type the parser bound it to.
    """

    caller: str
    target: str
    line: int
    form: str = ""
    receiver: str = ""
    receiver_type: str = ""


@dataclass(frozen=True)
class FileChange:
    """One file the pull request touches."""

    status: str  # added, modified, deleted, renamed
    path: str
    old_path: Optional[str] = None


_STATUS_NAMES = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed", "C": "added",
                 "T": "modified"}


def _git(
    repo_root: str, *args: str, binary: bool = False, stdin: Optional[bytes] = None,
    limit: int = MAX_GIT_OUTPUT, real: bool = False, config: Optional[dict[str, str]] = None,
) -> Any:
    """Run one read-only Git command in *repo_root*; raise ``PullRequestError`` on failure.

    Output past *limit* bytes stops the command and is refused, so a very large diff or
    blob cannot fill the server's memory.

    While a scratch session holds fetched objects (:func:`scratch_session`) the command runs
    against that throwaway repository, which borrows the checkout's objects; *real* runs it
    against the checkout itself (for its branches and remote settings).
    """
    scratch = None if real else _SCRATCH_DIR.get()
    env = {**os.environ, "GIT_DIR": scratch} if scratch else None
    if config:
        # Settings go through Git's environment, not argv, so a value such as a remote URL
        # with credentials in it never shows in the process list.
        env = dict(env if env is not None else os.environ)
        index = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
        for key, value in config.items():
            env[f"GIT_CONFIG_KEY_{index}"] = key
            env[f"GIT_CONFIG_VALUE_{index}"] = value
            index += 1
        env["GIT_CONFIG_COUNT"] = str(index)
    try:
        with tempfile.TemporaryFile() as errors:
            proc = subprocess.Popen(  # nosec B603 B607 - fixed argv, no shell
                ["git", *args],
                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=errors, cwd=repo_root, env=env,
            )
            timer = threading.Timer(GIT_TIMEOUT, proc.kill)
            timer.start()
            try:
                if stdin is not None and proc.stdin is not None:
                    try:
                        proc.stdin.write(stdin)
                    except BrokenPipeError:
                        pass
                    finally:
                        proc.stdin.close()
                assert proc.stdout is not None
                out = proc.stdout.read(limit + 1)
                if len(out) > limit:
                    proc.kill()
                    proc.wait()
                    raise PullRequestError(f"git {args[0]} produced more than {limit} bytes")
                code = proc.wait()
            finally:
                timer.cancel()
                if proc.stdout is not None:
                    proc.stdout.close()
            errors.seek(0)
            detail = errors.read().decode("utf-8", errors="replace").strip().splitlines()
    except OSError as exc:
        raise PullRequestError("git could not be run") from exc
    if code != 0:
        raise PullRequestError(
            f"git {args[0]} failed: {_scrub(detail[-1])[:200] if detail else 'no detail'}"
        )
    return out if binary else out.decode("utf-8", errors="replace")


_COMMIT_RE = re.compile(r"[0-9a-f]{40,64}")


def _safe_ref(ref: str, what: str) -> str:
    """A ref that is safe to hand to Git: no leading dash, only ref characters."""
    if not ref or ref.startswith("-") or not _SAFE_GIT_REF.fullmatch(ref):
        raise PullRequestError(f"{what} is not a usable Git ref: {ref!r}")
    return ref


def resolve_commit(repo_root: str, ref: str, what: str) -> str:
    """The commit a ref names, as a full SHA; every later Git call uses only the SHA.

    A full SHA and a ref under ``refs/crg/`` are looked up where fetched objects live (the
    scratch repository, when a session is open); any other name is looked up in the checkout.
    The error names the ref that failed and carries Git's own message.
    """
    _safe_ref(ref, what)
    full_sha = bool(_COMMIT_RE.fullmatch(ref))
    session = _SESSION.get()
    if full_sha and session is not None and (repo_root, ref) in session.verified:
        # Already resolved by this call (every later step gets the SHA back from here), and
        # the objects of a session do not change: skip the repeated ``git rev-parse``.
        return ref
    scratch = full_sha or ref.startswith("refs/crg/")
    try:
        sha = _git(
            repo_root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}",
            limit=256, real=not scratch,
        ).strip()
    except PullRequestError as exc:
        raise PullRequestError(f"{what} {ref!r} could not be resolved: {exc}") from exc
    if not _COMMIT_RE.fullmatch(sha):
        raise PullRequestError(f"{what} does not name a commit: {ref!r}")
    if session is not None:
        session.verified.add((repo_root, sha))
    return sha


_SCRATCH_DIR: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "crg_pr_scratch_dir", default=None,
)
_SESSION: contextvars.ContextVar[Optional["ScratchSession"]] = contextvars.ContextVar(
    "crg_pr_scratch_session", default=None,
)
SCRATCH_PREFIX = "crg-pr-"
#: ``ext::`` and similar remote-helper URLs run a command; never fetch from one.
_REMOTE_HELPER_RE = re.compile(r"^[A-Za-z0-9+.-]+::")
#: A scratch directory older than this is left over from a call that never finished.
SCRATCH_MAX_AGE = 3600.0
#: Refs an earlier version wrote into the checkout itself; removed when found.
_LEGACY_REF_PREFIX = "refs/crg/"


class ScratchSession:
    """A throwaway bare repository that fetched objects land in, removed when the call ends.

    It borrows the checkout's object store (Git alternates), so only the objects the checkout
    lacks are written, and they go to the temporary directory, never into the checkout. The
    checkout gains no refs and no objects, so repeated calls cannot fill the server's disk.
    """

    def __init__(self) -> None:
        self.path: Optional[str] = None
        #: ``(repo_root, sha)`` pairs :func:`resolve_commit` already confirmed in this session.
        self.verified: set[tuple[str, str]] = set()

    def ensure(self, repo_root: str) -> str:
        if self.path:
            return self.path
        path = tempfile.mkdtemp(prefix=SCRATCH_PREFIX)
        self.path = path
        try:
            common = _git(repo_root, "rev-parse", "--git-common-dir", limit=4096, real=True)
            objects = os.path.join(os.path.abspath(os.path.join(repo_root, common.strip())),
                                   "objects")
            subprocess.run(  # nosec B603 B607 - fixed argv, no shell
                ["git", "init", "--bare", "--quiet", path], check=True, capture_output=True,
                timeout=GIT_TIMEOUT,
            )
            info = os.path.join(path, "objects", "info")
            os.makedirs(info, exist_ok=True)
            with open(os.path.join(info, "alternates"), "w", encoding="utf-8") as handle:
                handle.write(objects + "\n")
        except (OSError, subprocess.SubprocessError) as exc:
            self.close()
            raise PullRequestError("could not set up a scratch repository for the fetch") from exc
        _SCRATCH_DIR.set(path)
        return path

    def close(self) -> None:
        if self.path:
            shutil.rmtree(self.path, ignore_errors=True)
            self.path = None
        _SCRATCH_DIR.set(None)


def _sweep_stale_scratch() -> None:
    """Remove scratch directories a killed call left behind."""
    root = tempfile.gettempdir()
    cutoff = time.time() - SCRATCH_MAX_AGE
    try:
        names = os.listdir(root)
    except OSError:
        return
    for name in names:
        if not name.startswith(SCRATCH_PREFIX):
            continue
        full = os.path.join(root, name)
        try:
            if os.path.isdir(full) and os.path.getmtime(full) < cutoff:
                shutil.rmtree(full, ignore_errors=True)
        except OSError:
            continue


def _drop_legacy_refs(repo_root: str) -> None:
    """Delete ``refs/crg/*`` refs an earlier version fetched into the checkout, if any."""
    try:
        out = _git(repo_root, "for-each-ref", "--format=%(refname)", _LEGACY_REF_PREFIX,
                   limit=1_000_000, real=True)
    except PullRequestError:
        return
    refs = [line for line in out.splitlines() if line.startswith(_LEGACY_REF_PREFIX)]
    if not refs:
        return
    commands = "".join(f"delete {ref}\n" for ref in refs).encode()
    try:
        _git(repo_root, "update-ref", "--stdin", stdin=commands, limit=1024, real=True)
    except PullRequestError as exc:
        logger.warning("could not remove %d leftover refs/crg refs: %s", len(refs), exc)


@contextlib.contextmanager
def scratch_session(repo_root: str) -> Iterator[ScratchSession]:
    """Everything fetched for one request lives in this session and is removed on exit."""
    _sweep_stale_scratch()
    _drop_legacy_refs(repo_root)
    session = ScratchSession()
    token = _SESSION.set(session)
    try:
        yield session
    finally:
        _SESSION.reset(token)
        session.close()


def _scratch_fetch(repo_root: str, refspec: str, what: str) -> None:
    session = _SESSION.get()
    if session is None:
        raise PullRequestError("internal error: a fetch needs a scratch session")
    session.ensure(repo_root)
    url = _validated_origin_url(repo_root, what)
    _git(repo_root, "fetch", "--no-tags", "--quiet", "origin", refspec,
         config={"remote.origin.url": url})


def _validated_origin_url(repo_root: str, what: str) -> str:
    """The checkout's ``origin`` URL, refused when it could be read as an option or a helper.

    Shared by the fetch and :func:`remote_ref_sha`, so both apply one rule.
    """
    url = _git(repo_root, "config", "--get", "remote.origin.url", limit=4096, real=True).strip()
    if not url:
        raise PullRequestError(
            f"{what} is not in this checkout and there is no origin to fetch it from"
        )
    if url.startswith("-") or "\n" in url or "\0" in url or _REMOTE_HELPER_RE.match(url):
        raise PullRequestError(
            f"{what} cannot be fetched: the checkout's origin is not a usable URL"
        )
    return url


def remote_ref_sha(repo_root: str, ref: str) -> Optional[str]:
    """The commit ``origin`` has at *ref* (``refs/pull/7/head``, ``refs/heads/main``), or None.

    One ``git ls-remote``: it reads a ref name and a SHA and fetches no object, so a caller
    can ask whether a pull request moved before paying for a fetch. None on any failure (no
    origin, an unusable URL, no network, the ref absent, odd output): the caller then falls
    back to the path that fetches. Run it outside a scratch session.
    """
    if not _SAFE_GIT_REF.fullmatch(ref) or ref.startswith("-"):
        return None
    try:
        url = _validated_origin_url(repo_root, "ref")
        out = _git(
            repo_root, "ls-remote", "origin", ref, limit=4096, real=True,
            config={"remote.origin.url": url},
        )
    except PullRequestError:
        return None
    lines = [line for line in out.splitlines() if line.strip()]
    if len(lines) != 1:
        return None
    sha, _, name = lines[0].partition("\t")
    if name.strip() != ref or not _COMMIT_RE.fullmatch(sha.strip()):
        return None
    return sha.strip()


def ensure_commit(repo_root: str, ref: str, what: str) -> str:
    """The commit *ref* names, fetching it from ``origin`` when the checkout lacks it.

    A branch name or full SHA the checkout already has is used as it stands. Otherwise a full
    SHA is fetched by value and a branch name from ``refs/heads/``. An abbreviated SHA cannot
    be fetched, and the error says so.
    """
    _safe_ref(ref, what)
    try:
        return resolve_commit(repo_root, ref, what)
    except PullRequestError as first:
        local_error = first
    if _COMMIT_RE.fullmatch(ref):
        dest, spec = f"refs/crg/{what}/{ref}", f"{ref}:refs/crg/{what}/{ref}"
    elif re.fullmatch(r"[0-9a-fA-F]{7,39}", ref):
        raise PullRequestError(
            f"{what} {ref!r} is an abbreviated commit id that this checkout does not have; "
            "give the full 40-character SHA so it can be fetched"
        ) from local_error
    else:
        dest, spec = f"refs/crg/{what}/branch", f"+refs/heads/{ref}:refs/crg/{what}/branch"
    try:
        _scratch_fetch(repo_root, spec, what)
        return resolve_commit(repo_root, dest, what)
    except PullRequestError as exc:
        raise PullRequestError(
            f"{what} {ref!r} is not in this checkout and could not be fetched from origin: {exc}"
        ) from exc


def fetch_pull_request(repo_root: str, pr: int, base: Optional[str]) -> tuple[str, str]:
    """Fetch ``refs/pull/<pr>/head`` (and the base branch) and return ``(base_sha, head_sha)``.

    The objects land in the request's scratch repository, so the checkout's refs, branches,
    objects and working tree are not touched. *base* is a branch name; omitted, the remote's
    default branch is used. Call it inside :func:`scratch_session`.
    """
    if not isinstance(pr, int) or pr <= 0:
        raise PullRequestError("pr must be a positive pull request number")
    pull_ref = f"refs/crg/pull/{pr}"
    _scratch_fetch(repo_root, f"+pull/{pr}/head:{pull_ref}", "head")
    head = resolve_commit(repo_root, pull_ref, "head")
    if base:
        _safe_ref(base, "base")
        return _fetch_base(repo_root, base, f"refs/crg/base/{pr}"), head
    return resolve_commit(repo_root, default_branch(repo_root), "base"), head


_ABBREVIATED_SHA = re.compile(r"[0-9a-fA-F]{7,39}")


def _fetch_base(repo_root: str, base: str, dest: str) -> str:
    """The commit of a pull request's ``base``: a branch, or a commit id of the base's history.

    A full 40-character SHA that the checkout has is used as it stands, else it is fetched by
    value (GitHub accepts that for a reachable commit). An abbreviated id is looked up in the
    checkout, then tried as a branch name. A failure says to pass the branch name.
    """
    hint = "pass the base as a branch name (for example 'main') or a full 40-character SHA"
    hexlike = bool(_COMMIT_RE.fullmatch(base) or _ABBREVIATED_SHA.fullmatch(base))
    if hexlike:
        try:
            return resolve_commit(repo_root, base, "base")
        except PullRequestError:
            pass
    spec = f"{base}:{dest}" if _COMMIT_RE.fullmatch(base) else f"+refs/heads/{base}:{dest}"
    try:
        _scratch_fetch(repo_root, spec, "base")
        return resolve_commit(repo_root, dest, "base")
    except PullRequestError as exc:
        if _ABBREVIATED_SHA.fullmatch(base):
            raise PullRequestError(
                f"base {base!r} looks like an abbreviated commit id: it is not in this checkout "
                f"and no branch has that name, and Git cannot fetch an abbreviated id; {hint}"
            ) from exc
        raise PullRequestError(
            f"base {base!r} could not be fetched from origin: {exc}; {hint}"
        ) from exc


def default_branch(repo_root: str) -> str:
    """The remote's default branch as a ref name (``origin/main`` when Git does not say)."""
    try:
        return _git(
            repo_root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", limit=1024,
            real=True,
        ).strip()
    except PullRequestError:
        return "origin/main"


def changed_files(repo_root: str, base_ref: str, head: str) -> tuple[list[FileChange], bool]:
    """The files that differ between *base_ref* and *head*, and whether a merge base was used.

    Three dots (changes since the branches diverged) when Git has the merge base, else two
    dots with the flag set to ``False``; a shallow clone often lacks the merge base.
    """
    base_ref = resolve_commit(repo_root, base_ref, "base")
    head = resolve_commit(repo_root, head, "head")
    merge_based = True
    try:
        out = _git(repo_root, "diff", "--name-status", "-z", "-M", f"{base_ref}...{head}", "--")
    except PullRequestError:
        merge_based = False
        out = _git(repo_root, "diff", "--name-status", "-z", "-M", base_ref, head, "--")
    parts = out.split("\0")
    changes: list[FileChange] = []
    index = 0
    while index < len(parts) and parts[index]:
        status = parts[index][0]
        if status in ("R", "C"):
            old, new = parts[index + 1], parts[index + 2]
            index += 3
            changes.append(FileChange("renamed" if status == "R" else "added", new, old))
        else:
            changes.append(FileChange(_STATUS_NAMES.get(status, "modified"), parts[index + 1]))
            index += 2
    return changes, merge_based


def diff_ranges(repo_root: str, base_ref: str, head: str, merge_based: bool) -> DiffRanges:
    """New-side changed line ranges per file."""
    base_ref = resolve_commit(repo_root, base_ref, "base")
    head = resolve_commit(repo_root, head, "head")
    dots = "..." if merge_based else ".."
    out = _git(repo_root, "diff", "--unified=0", "--no-color", f"{base_ref}{dots}{head}", "--")
    return _parse_unified_diff(out)


def diff_numstat(
    repo_root: str, base_ref: str, head: str, merge_based: bool,
) -> dict[str, tuple[int, int]]:
    """``path -> (added, deleted)`` lines per file; a binary file counts as ``(0, 0)``."""
    base_ref = resolve_commit(repo_root, base_ref, "base")
    head = resolve_commit(repo_root, head, "head")
    dots = "..." if merge_based else ".."
    out = _git(
        repo_root, "diff", "--numstat", "-z", "-M", f"{base_ref}{dots}{head}", "--",
    )
    parts = out.split("\0")
    rows: dict[str, tuple[int, int]] = {}
    index = 0
    while index < len(parts) and parts[index]:
        added, _tab, rest = parts[index].partition("\t")
        deleted, _tab, path = rest.partition("\t")
        if not path:  # a rename: the next two fields are the old and the new path
            path = parts[index + 2] if index + 2 < len(parts) else ""
            index += 3
        else:
            index += 1
        if path:
            rows[path] = (int(added) if added.isdigit() else 0,
                          int(deleted) if deleted.isdigit() else 0)
    return rows


#: Languages whose private members are marked by a leading underscore (not a dunder name).
_UNDERSCORE_PRIVATE = frozenset({"python", "javascript", "typescript", "tsx", "jsx"})


def is_private_symbol(sym: Any) -> bool:
    """Whether the language marks *sym* private: a ``private`` modifier, a leading underscore in
    Python and JavaScript or TypeScript (``#name`` too), or an unexported (lower-case) Go name.
    A package-private Java member is not private here: other code in its package can use it."""
    name = str(getattr(sym, "name", "") or "")
    language = str(getattr(sym, "language", "") or "").lower()
    modifiers = str(getattr(sym, "modifiers", "") or "").lower().replace(",", " ").split()
    if "private" in modifiers:
        return True
    if language in _UNDERSCORE_PRIVATE:
        dunder = name.startswith("__") and name.endswith("__")
        return (name.startswith("_") and not dunder) or name.startswith("#")
    if language == "go":
        return bool(name) and name[0].islower()
    return False


_HISTORY_COMMITS = 200
_HISTORY_CACHE: dict[tuple[str, str], list[tuple[int, int]]] = {}
_LOCKFILES = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "uv.lock",
              "Cargo.lock", "go.sum", "Pipfile.lock", "composer.lock", "Gemfile.lock")


def recent_change_sizes(repo_root: str, base_ref: str) -> list[tuple[int, int]]:
    """``(lines changed, files changed)`` of each of the last commits on the base's first-parent
    line (one per merged pull request in a squash or merge workflow). Lock files are left out.
    Empty when Git cannot say. Cached per base commit."""
    try:
        base = resolve_commit(repo_root, base_ref, "base")
    except PullRequestError:
        return []
    key = (repo_root, base)
    if key in _HISTORY_CACHE:
        return _HISTORY_CACHE[key]
    try:
        out = _git(
            repo_root, "log", base, "--first-parent", "-m", "--numstat", "--no-renames",
            f"-n{_HISTORY_COMMITS}", "--format=@@%H",
        )
    except PullRequestError:
        return []
    sizes: list[tuple[int, int]] = []
    lines = files = 0
    started = False
    for row in out.splitlines():
        if row.startswith("@@"):
            if started and files:
                sizes.append((lines, files))
            lines = files = 0
            started = True
            continue
        added, _tab, rest = row.partition("\t")
        deleted, _tab, path = rest.partition("\t")
        if not path or path.rsplit("/", 1)[-1] in _LOCKFILES:
            continue
        lines += (int(added) if added.isdigit() else 0) + (int(deleted) if deleted.isdigit() else 0)
        files += 1
    if started and files:
        sizes.append((lines, files))
    if len(_HISTORY_CACHE) >= 32:
        _HISTORY_CACHE.pop(next(iter(_HISTORY_CACHE)))
    _HISTORY_CACHE[key] = sizes
    return sizes


class BlobReader:
    """A reader of files' bytes at one commit: ``reader(path)`` is the bytes or ``None``.

    ``None`` means the file cannot be read or is larger than :data:`MAX_FILE_BYTES`. A path
    given to :meth:`prime` is read, with the others, by one ``git cat-file --batch`` instead of
    one ``git show`` process each; any other path (or one a batch could not answer) is read the
    old way, so the bytes returned are the same either way.
    """

    def __init__(self, repo_root: str, head: str) -> None:
        self.repo_root = repo_root
        self.head = head
        self._primed: dict[str, Optional[bytes]] = {}

    def prime(self, paths: list[str], max_bytes: Optional[int] = None) -> None:
        """Read *paths* in as few Git calls as possible, up to *max_bytes* of content."""
        if max_bytes is None:
            max_bytes = MAX_TOTAL_BYTES
        wanted = list(dict.fromkeys(
            p for p in paths if "\n" not in p and p not in self._primed
        ))
        if not wanted:
            return
        try:
            checked = _git(
                self.repo_root, "cat-file", "--batch-check", binary=True,
                stdin="".join(f"{self.head}:{p}\n" for p in wanted).encode(),
            ).split(b"\n")
        except PullRequestError:
            return
        if len(checked) < len(wanted):
            return
        batch: list[str] = []
        batch_bytes = 0
        spent = 0
        for path, line in zip(wanted, checked):
            fields = line.split()
            if len(fields) != 3 or fields[1] != b"blob" or not fields[2].isdigit():
                if len(fields) == 2 and fields[1] == b"missing":
                    self._primed[path] = None  # ``git show`` fails on it too
                continue
            size = int(fields[2])
            if size > MAX_FILE_BYTES + 1:
                self._primed[path] = None  # ``git show`` refuses it by size
                continue
            if spent + size > max_bytes:
                break
            if batch_bytes + size > MAX_GIT_OUTPUT // 2 and batch:
                self._read_batch(batch)
                batch, batch_bytes = [], 0
            batch.append(path)
            batch_bytes += size
            spent += size
        if batch:
            self._read_batch(batch)

    def _read_batch(self, batch: list[str]) -> None:
        try:
            out = _git(
                self.repo_root, "cat-file", "--batch", binary=True,
                stdin="".join(f"{self.head}:{p}\n" for p in batch).encode(),
            )
        except PullRequestError:
            return
        pos = 0
        for path in batch:
            end = out.find(b"\n", pos)
            if end < 0:
                return
            fields = out[pos:end].split()
            if len(fields) != 3 or fields[1] != b"blob" or not fields[2].isdigit():
                return
            size = int(fields[2])
            start = end + 1
            if start + size > len(out):
                return
            self._primed[path] = out[start:start + size]
            pos = start + size + 1

    def __call__(self, path: str) -> Optional[bytes]:
        if path in self._primed:
            return self._primed.pop(path)
        try:
            return _git(
                self.repo_root, "show", f"{self.head}:{path}", binary=True,
                limit=MAX_FILE_BYTES + 1,
            )
        except PullRequestError:
            return None


def git_file_reader(repo_root: str, head: str) -> BlobReader:
    """A reader of a file's bytes at *head*; ``None`` when it cannot be read or is too big."""
    return BlobReader(repo_root, resolve_commit(repo_root, head, "head"))


def merge_base(repo_root: str, base_ref: str, head: str) -> Optional[str]:
    """The commit the base and the head last share, or ``None`` when Git cannot say.

    A shallow clone often lacks it. When it equals the head, the head is an ancestor of the
    base: the pull request is already merged (or has nothing the base lacks).
    """
    base_ref = resolve_commit(repo_root, base_ref, "base")
    head = resolve_commit(repo_root, head, "head")
    try:
        out = _git(repo_root, "merge-base", base_ref, head, limit=256).strip()
    except PullRequestError:
        return None
    return out if _COMMIT_RE.fullmatch(out) else None


def blob_sizes(repo_root: str, head: str, paths: list[str]) -> dict[str, Optional[int]]:
    """The size in bytes of each path at *head* (``None`` if absent), in one Git call.

    Sizes are asked for before any file is read, so a huge blob is never pulled into memory.
    """
    head = resolve_commit(repo_root, head, "head")
    if not paths:
        return {}
    request = "".join(f"{head}:{path}\n" for path in paths if "\n" not in path).encode()
    try:
        out = _git(repo_root, "cat-file", "--batch-check", stdin=request, limit=MAX_GIT_OUTPUT)
    except PullRequestError:
        return {}
    sizes: dict[str, Optional[int]] = {}
    valid = [path for path in paths if "\n" not in path]
    for path, line in zip(valid, out.splitlines()):
        fields = line.split()
        sizes[path] = int(fields[2]) if len(fields) == 3 and fields[2].isdigit() else None
    return sizes


def _as_graph_node(info: Any) -> GraphNode:
    """A parser node as the graph-node shape ``extract_endpoints`` reads."""
    return GraphNode(
        id=0, kind=info.kind, name=info.name,
        qualified_name=f"{info.file_path}::{info.name}",
        file_path=info.file_path, line_start=info.line_start or 0, line_end=info.line_end or 0,
        language=info.language or "", parent_name=info.parent_name, params=info.params,
        return_type=info.return_type, is_test=bool(info.is_test), file_hash=None,
        extra=dict(info.extra or {}),
    )


def _key(kind: str, name: str, parent: Optional[str]) -> tuple[str, str, str]:
    return (kind, name, parent or "")


#: Node kinds that are one path of a configuration document.
CONFIG_KINDS = ("YamlPath", "JsonPath", "ConfigProperty")
_CONFIG_SUFFIXES = (".yml", ".yaml", ".json", ".properties")
#: Generated lock files: huge, and no one reviews their paths.
_CONFIG_SKIP_NAMES = frozenset({"package-lock.json", "npm-shrinkwrap.json"})
#: Value types of a node that holds other nodes; its own value is the sum of theirs.
_CONTAINER_TYPES = frozenset({"mapping", "object", "array", "sequence", "mixed"})
_TRAILING_COMMENT_RE = re.compile(r"\s+#.*$")


#: Folders of agent and editor tooling settings. No runtime, build or pipeline reads them, so a
#: changed key there reaches no other code. ``.github`` is not listed: a workflow or an action
#: is a CI and deploy contract (triggers, permissions, secrets), so its paths still count.
_TOOLING_DIRS = frozenset({
    ".claude", ".gemini", ".qoder", ".codebuddy", ".codex", ".cursor", ".windsurf",
    ".vscode", ".idea",
})


def is_config_file(path: str) -> bool:
    """A YAML, JSON or ``.properties`` file whose paths a pull request review lists.

    Settings files of agent and editor tooling (``.claude/``, ``.vscode/`` and the like, at
    any depth) are left out; ``.github/`` workflows are not.
    """
    *folders, name = path.lower().split("/")
    if any(folder in _TOOLING_DIRS for folder in folders):
        return False
    return name.endswith(_CONFIG_SUFFIXES) and name not in _CONFIG_SKIP_NAMES


def is_migration(path: str) -> bool:
    """A Flyway-style SQL migration, whose statements a pull request review lists."""
    return bool(_MIGRATION_RE.search(path))


def _signature(node: Any) -> tuple[str, str]:
    """A function's parameters and return type as parsed, whitespace folded."""
    return (" ".join((node.params or "").split()),
            " ".join((node.return_type or "").split()))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def _json_value_hashes(text: str) -> dict[str, str]:
    """Hash of the value at each path the parser names, read from the JSON text itself.

    A minified JSON file has every path on one line, so line text cannot tell which value
    changed. Paths are spelled as the parser spells them; an array's items share one path
    (``a[*]``), hashed together in sorted order.
    """
    from .parser import _yaml_path_child

    try:
        root = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    out: dict[str, str] = {}

    def walk(value: Any, path: str, depth: int) -> str:
        if depth > 64:
            return ""
        if isinstance(value, dict):
            parts = sorted(
                f"{key}={walk(item, _yaml_path_child(path, str(key)), depth + 1)}"
                for key, item in value.items()
            )
            digest = _digest("{" + ",".join(parts) + "}")
        elif isinstance(value, list):
            items = sorted(walk(item, f"{path}[*]", depth + 1) for item in value)
            digest = _digest("[" + ",".join(items) + "]")
        else:
            digest = _digest(json.dumps(value, sort_keys=True, default=str))
        previous = out.get(path)
        out[path] = digest if previous is None else _digest(previous + digest)
        return digest

    walk(root, "$", 0)
    return out


def _config_signatures(
    path: str, text: str, nodes: list[Any],
) -> dict[tuple[str, str, int], tuple[Any, Optional[str]]]:
    """Config nodes of one parsed file by ``(kind, path, document)``, each with a value hash.

    A node that holds others (a mapping, a list) has no hash of its own: it is added or
    removed with its path, and a changed value shows on the leaf below it. A leaf is hashed
    from its own source lines with a trailing comment dropped; in a JSON file from the parsed
    value. The hash never leaves this module, so no value reaches a client.
    """
    lines = text.splitlines()
    json_values = _json_value_hashes(text) if path.lower().endswith(".json") else {}
    out: dict[tuple[str, str, int], tuple[Any, Optional[str]]] = {}
    for node in nodes:
        if node.kind not in CONFIG_KINDS:
            continue
        extra = node.extra or {}
        index = extra.get("document_index")
        key = (node.kind, node.name, index if isinstance(index, int) else 0)
        if key in out:
            continue
        digest: Optional[str] = None
        if extra.get("value_type") not in _CONTAINER_TYPES:
            if node.name in json_values:
                digest = json_values[node.name]
            elif node.line_start and node.line_end:
                chunk = lines[node.line_start - 1:node.line_end]
                digest = _digest("\n".join(_TRAILING_COMMENT_RE.sub("", ln).strip()
                                           for ln in chunk))
        out[key] = (node, digest)
    return out


def _config_graph_node(root: Path, rel: str, info: Any) -> GraphNode:
    """A parsed config node as a graph node under the checkout's absolute path."""
    index = (info.extra or {}).get("document_index")
    suffix = f"#doc{index}" if isinstance(index, int) and index else ""
    absolute = str(root / rel)
    return GraphNode(
        id=0, kind=info.kind, name=info.name,
        qualified_name=f"{absolute}::{info.name}{suffix}",
        file_path=absolute, line_start=info.line_start or 0, line_end=info.line_end or 0,
        language=info.language or "", parent_name=info.parent_name, params=info.params,
        return_type=info.return_type, is_test=False, file_hash=None,
        extra=dict(info.extra or {}),
    )


def config_diff(
    root: Path, change: "FileChange", head_nodes: list[Any], head_text: str,
    base_nodes: list[Any], base_text: str, limit: int = MAX_CONFIG_PATHS_PER_FILE,
) -> tuple[list[tuple[str, GraphNode]], bool]:
    """The config paths a file adds, changes or removes, as ``(change, node)`` rows.

    Paths are matched by kind, path and document; a path in both is changed when the hash of
    its value differs. Added and changed rows carry the head's node, removed rows the base's.
    Returns the rows (at most *limit*) and whether more were left out.
    """
    head = _config_signatures(change.path, head_text, head_nodes)
    base = _config_signatures(change.old_path or change.path, base_text, base_nodes)
    rows: list[tuple[str, GraphNode]] = []
    for key, (node, digest) in head.items():
        before = base.get(key)
        if before is None:
            rows.append(("added", _config_graph_node(root, change.path, node)))
        elif digest is not None and before[1] is not None and digest != before[1]:
            rows.append(("changed", _config_graph_node(root, change.path, node)))
    for key, (node, _digest_) in base.items():
        if key not in head:
            rows.append(
                ("removed", _config_graph_node(root, change.old_path or change.path, node))
            )
    return rows[:limit], len(rows) > limit


@dataclass
class FileReport:
    """What one changed file does to the graph."""

    path: str
    status: str
    changed: list[str]
    added: list[str]
    removed: list[str]
    seeds: list[str]
    changed_qns: list[str] = None  # type: ignore[assignment]
    parsed: bool = True
    note: Optional[str] = None
    reached: int = 0
    reached_tests: int = 0
    same_repo_files: int = 0
    untested: list[str] = None  # type: ignore[assignment]
    #: Added production symbols and every test symbol of the file, for ``new_code`` scoring.
    new_symbols: list[NewSymbol] = field(default_factory=list)
    #: Config paths the file adds, changes or removes: ``(change, node)`` rows.
    config: list[tuple[str, GraphNode]] = field(default_factory=list)
    config_truncated: bool = False
    #: For a file the pull request adds: ``(caller, target, line)`` of each call it makes
    #: that does not stay inside the file, as the in-memory parse read it (a bare name, or
    #: a qualified name the parser bound inside the file). Empty for every other status.
    added_calls: list[AddedCall] = field(default_factory=list)
    #: For an added file: the import targets the parse recorded (paths or dotted names).
    added_imports: list[str] = field(default_factory=list)
    #: For an added file: whether it is test code (a test path, or every symbol a test).
    added_is_test: bool = False
    #: For any file: whether its path is a test file. Symbols added in one are test code, not
    #: a change other code can depend on.
    is_test_file: bool = False
    #: For an added file: the names of the classes it extends or implements.
    added_bases: list[str] = field(default_factory=list)
    #: Lines of the file at the head (0 when it was not read).
    lines: int = 0
    #: For a ``.tf`` file: the resources it declares or names at the head, as
    #: ``terraform_name_links`` rows (joined to the other units by ``pr_blast_radius_tool``).
    terraform_rows: list[dict[str, Any]] = field(default_factory=list)
    #: Changed functions whose parameters or return type differ from the base's.
    signature_changed: list[str] = field(default_factory=list)
    #: Removed symbol name to the base-graph qualified names it had.
    removed_nodes: dict[str, list[str]] = field(default_factory=dict)
    #: Removed symbol name to how many production symbols outside the changed files use it.
    removed_callers: dict[str, int] = field(default_factory=dict)
    #: Names of the added or signature-changed symbols the language marks private.
    private_names: set[str] = field(default_factory=set)
    #: Signature-changed function name to its ``(first, last)`` head line, to find the
    #: endpoint it handles.
    signature_spans: dict[str, tuple[int, int]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.untested is None:
            self.untested = []
        if self.changed_qns is None:
            self.changed_qns = []


_IN_CHUNK = 400  # well under SQLite's default limit of 999 variables


class _GraphReads:
    """The base graph's rows one request reads, fetched in batches and kept for the request.

    The walks of one request overlap a great deal: the walk of each file starts inside the
    neighbourhood the whole-request walk already visited. Looking each node up on its own
    costs one query per node, per walk. This reads a frontier in one ``IN`` query, answers
    repeats from memory, and returns the rows in the order the one-by-one queries did
    (``ORDER BY id`` per node). The graph is not written during a request.
    """

    def __init__(self, store: GraphStore) -> None:
        self._conn = store._conn
        self._store = store
        self._incoming: dict[str, list[tuple[str, str]]] = {}
        self._nodes: dict[str, Optional[tuple[str, bool, str, str]]] = {}
        self._out: dict[str, list[tuple[str, str]]] = {}

    def _chunks(self, names: list[str]) -> Iterator[list[str]]:
        for i in range(0, len(names), _IN_CHUNK):
            yield names[i:i + _IN_CHUNK]

    def prefetch_incoming(self, names: list[str]) -> None:
        todo = [n for n in dict.fromkeys(names) if n not in self._incoming]
        for chunk in self._chunks(todo):
            for n in chunk:
                self._incoming[n] = []
            marks = ",".join("?" for _ in chunk)
            rows = self._conn.execute(  # nosec B608 - placeholders only
                "SELECT target_qualified, kind, source_qualified FROM edges "
                f"WHERE target_qualified IN ({marks}) ORDER BY id", chunk,
            )
            for target, kind, source in rows:
                self._incoming[target].append((kind, source))

    def incoming(self, name: str) -> list[tuple[str, str]]:
        """``(kind, source)`` of every edge that ends at *name*."""
        if name not in self._incoming:
            self.prefetch_incoming([name])
        return self._incoming[name]

    def prefetch_nodes(self, names: list[str]) -> None:
        todo = [n for n in dict.fromkeys(names) if n not in self._nodes]
        for chunk in self._chunks(todo):
            found: set[str] = set()
            marks = ",".join("?" for _ in chunk)
            rows = self._conn.execute(  # nosec B608 - placeholders only
                "SELECT qualified_name, file_path, is_test, kind, name FROM nodes "
                f"WHERE qualified_name IN ({marks})", chunk,
            )
            for qn, file_path, is_test, kind, name in rows:
                found.add(qn)
                self._nodes[qn] = (file_path, bool(is_test), kind, name)
            for qn in chunk:
                if qn not in found:
                    # The same lookup (with its path-spelling bridge) as before.
                    node = self._store.get_node(qn)
                    self._nodes[qn] = (
                        (node.file_path, bool(node.is_test), node.kind, node.name)
                        if node is not None else None
                    )

    def node(self, name: str) -> Optional[tuple[str, bool, str, str]]:
        """``(file_path, is_test, kind, name)`` of the node *name*, or ``None``."""
        if name not in self._nodes:
            self.prefetch_nodes([name])
        return self._nodes[name]

    def prefetch_out(self, names: list[str]) -> None:
        """Outgoing ``HANDLES`` and ``TESTED_BY`` edges (all the walks below read)."""
        todo = [n for n in dict.fromkeys(names) if n not in self._out]
        for chunk in self._chunks(todo):
            for n in chunk:
                self._out[n] = []
            marks = ",".join("?" for _ in chunk)
            rows = self._conn.execute(  # nosec B608 - placeholders only
                "SELECT source_qualified, kind, target_qualified FROM edges "
                f"WHERE source_qualified IN ({marks}) AND kind IN ('HANDLES', 'TESTED_BY') "
                "ORDER BY id", chunk,
            )
            for source, kind, target in rows:
                self._out[source].append((kind, target))

    def outgoing(self, name: str) -> list[tuple[str, str]]:
        """``(kind, target)`` of the ``HANDLES`` and ``TESTED_BY`` edges that start at *name*."""
        if name not in self._out:
            self.prefetch_out([name])
        return self._out[name]


def reach_from(
    store: GraphStore, seeds: list[str], depth: int = DEFAULT_DEPTH,
    max_nodes: int = MAX_REACHED_NODES, budget: Optional[list[int]] = None,
    reads: Optional[_GraphReads] = None,
) -> dict[str, int]:
    """Qualified names that depend on *seeds*, with the hop count of each (seeds are 0).

    Follows the same edge kinds and directions as the graph's impact radius, from the base
    graph. A call bound to no indexed node cannot be followed, as there.

    *budget* is a one-item list shared by every walk of a request: each node visited takes
    one from it, and the walk stops when it is spent, so many small walks cannot add up to
    more work than one large one. *reads* shares the fetched rows between walks.
    """
    if reads is None:
        reads = _GraphReads(store)
    hops = {qn: 0 for qn in seeds}
    frontier = list(seeds)
    for hop in range(1, max(0, depth) + 1):
        following: list[str] = []
        reads.prefetch_incoming(frontier)
        for qn in frontier:
            for kind, source in reads.incoming(qn):
                direction = IMPACT_EDGE_DIRECTIONS.get(kind, IMPACT_DEFAULT_EDGE_DIRECTION)
                if direction != IMPACT_DIRECTION_INCOMING:
                    continue
                if budget is not None and budget[0] <= 0:
                    return hops
                if source not in hops and len(hops) < max_nodes:
                    hops[source] = hop
                    following.append(source)
                    if budget is not None:
                        budget[0] -= 1
        frontier = following
        if not frontier:
            break
    return hops


def sql_changes(path: str, text: str, limit: int = 25) -> list[dict[str, str]]:
    """The statements a migration file holds, as ``{"file", "change", "target"}``.

    DDL (create, alter, drop) is read anywhere in the text; data statements (insert, update,
    delete, truncate) only where a statement starts, so ``ON DELETE CASCADE`` and
    ``DO UPDATE SET`` are not read as one. Comments are removed first. Repeats of the same
    statement on the same target are listed once, so a file of many inserts into one table
    cannot push the rest out of *limit*.
    """
    text = _SQL_COMMENT_RE.sub(" ", text)
    found: list[tuple[int, str, str]] = []
    for match in _SQL_STATEMENT_RE.finditer(text):
        found.append((match.start(), match.group(1), match.group(2)))
    for match in _SQL_DATA_RE.finditer(text):
        found.append((match.start(1), match.group(1), match.group(2)))
    rows: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for _start, statement, target in sorted(found, key=lambda item: item[0]):
        change = " ".join(statement.lower().split())
        target = target.strip('"')
        if (change, target) in seen:
            continue
        seen.add((change, target))
        rows.append({"file": path, "change": change, "target": target})
        if len(rows) >= limit:
            break
    return rows


_SELF_RECEIVERS = frozenset({"this", "self", "super", "cls", "base"})
#: Lines longer than this are not read for a call form (the file text is untrusted input:
#: a minified or padded line must not cost more than a bounded scan).
MAX_FORM_LINE = 4096
#: Characters of text before a call that :func:`call_form` looks at. Enough for the longest
#: receiver identifier (a few dozen characters), the separator (``?.``, ``::``, ``->``), the
#: whitespace around it and ``new`` plus a qualified type name; text further back never
#: changes the answer.
_FORM_TAIL = 256
#: Occurrences of the call name checked on one line.
_FORM_MAX_MATCHES = 50
_IDENT_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$")
_NAME_CALL_RE: dict[str, "re.Pattern[str]"] = {}


def _is_new_before(before: str) -> bool:
    """Whether *before* ends with ``new `` or ``new pkg.Type.`` (a constructor call)."""
    if before[-1:].isspace():
        head = before.rstrip()
    elif before.endswith("."):
        cut = len(before)
        while cut > 0 and (before[cut - 1] in _IDENT_CHARS or before[cut - 1] == "."):
            cut -= 1
        if cut == len(before) or not before[:cut][-1:].isspace():
            return False
        head = before[:cut].rstrip()
    else:
        return False
    return head.endswith("new") and head[:-3][-1:] not in _IDENT_CHARS


def _separator_receiver(before: str) -> Optional[tuple[str, int]]:
    """``(identifier, start)`` before a trailing ``.``, ``?.``, ``::`` or ``->`` of *before*.

    ``None`` when the text does not end in a separator; the identifier is ``""`` when the
    separator follows something that is not a plain name (``a().foo``, a line start).
    """
    text = before.rstrip()
    for sep in ("?.", "::", "->", "."):
        if text.endswith(sep):
            text = text[:-len(sep)].rstrip()
            break
    else:
        return None
    end = len(text)
    cut = end
    while cut > 0 and text[cut - 1] in _IDENT_CHARS:
        cut -= 1
    return text[cut:end], cut


def call_form(line_text: str, name: str) -> tuple[str, str]:
    """How *line_text* writes the call to *name*: ``(form, receiver)``.

    ``form`` is ``"bare"``, ``"self"``, ``"receiver"``, ``"new"`` (a constructor) or ``""``
    when the name is not on the line, the line is longer than ``MAX_FORM_LINE`` or the call
    is written both ways. ``receiver`` is the one plain identifier before the dot, if there
    is one. The work is linear in the line and bounded by ``MAX_FORM_LINE``.
    """
    if len(line_text) > MAX_FORM_LINE or not name:
        return "", ""
    pattern = _NAME_CALL_RE.get(name)
    if pattern is None:
        if len(_NAME_CALL_RE) > 2048:
            _NAME_CALL_RE.clear()
        pattern = _NAME_CALL_RE[name] = re.compile(
            r"(?<![\w$])" + re.escape(name) + r"[ \t]*\(",
        )
    forms: set[tuple[str, str]] = set()
    for count, match in enumerate(pattern.finditer(line_text)):
        if count >= _FORM_MAX_MATCHES:
            return "", ""
        before = line_text[max(0, match.start() - _FORM_TAIL):match.start()]
        if _is_new_before(before):
            forms.add(("new", ""))
            continue
        joined = _separator_receiver(before)
        if joined is None:
            forms.add(("bare", ""))
            continue
        ident, start = joined
        if not ident:
            forms.add(("receiver", ""))
        elif ident in _SELF_RECEIVERS and not before[:start].rstrip().endswith((".", "::")):
            forms.add(("self", ident))
        else:
            forms.add(("receiver", ident))
    return forms.pop() if len(forms) == 1 else ("", "")


def added_file_calls(
    edges: list[Any], file_path: str, text: str = "",
) -> list[AddedCall]:
    """The calls an in-memory parse of one file makes out of it.

    A call the parser bound to a symbol of the same file stays inside it and is left out;
    a bare name is kept for the caller to resolve against a graph. With the file's *text*
    each row also says how the call is written (:func:`call_form`), which the edge alone
    does not: a chained ``a.b().c()`` has no receiver on the edge. At most
    ``MAX_ADDED_CALLS_PER_FILE`` rows, in source order.
    """
    prefix = f"{file_path}::"
    lines = text.splitlines() if text else []
    rows: list[AddedCall] = []
    for edge in edges:
        if edge.kind != "CALLS" or edge.target.startswith(prefix):
            continue
        caller = edge.source[len(prefix):] if edge.source.startswith(prefix) else edge.source
        extra = getattr(edge, "extra", None) or {}
        receiver = str(extra.get("receiver") or "")
        receiver_type = str(extra.get("receiver_type") or "")
        form, seen = "", ""
        name = re.split(r"::|\.", edge.target)[-1]
        line_no = edge.line or 0
        if 0 < line_no <= len(lines):
            form, seen = call_form(lines[line_no - 1], name)
        if receiver:
            # The parser recorded a receiver: it is a receiver call unless it is the object itself.
            form = "self" if receiver in _SELF_RECEIVERS else "receiver"
        elif form in ("receiver", "self") and not receiver:
            receiver = seen
        rows.append(AddedCall(caller, edge.target, line_no, form, receiver, receiver_type))
        if len(rows) >= MAX_ADDED_CALLS_PER_FILE:
            break
    return rows


def added_file_bases(edges: list[Any]) -> list[str]:
    """Names (last segment) of what the file's classes extend or implement."""
    seen: dict[str, None] = {}
    for edge in edges:
        if edge.kind in ("INHERITS", "IMPLEMENTS") and edge.target:
            seen[re.split(r"::|\.", edge.target)[-1]] = None
    return list(seen)


def added_file_imports(edges: list[Any]) -> list[str]:
    """The import targets (resolved paths or dotted names) the parse recorded for a file."""
    seen: dict[str, None] = {}
    for edge in edges:
        if edge.kind == "IMPORTS_FROM" and edge.target:
            seen[edge.target] = None
    return list(seen)


def _is_test_path(absolute: str, root: Path) -> bool:
    """Whether *absolute* is a test file by its path (a test directory or file name)."""
    from .parser import is_test_file

    return bool(is_test_file(absolute, root))


def _is_test_added(absolute: str, root: Path, nodes: list[Any]) -> bool:
    """Whether an added file is test code: a test path, or every symbol it defines a test."""
    if _is_test_path(absolute, root):
        return True
    symbols = [n for n in nodes if n.kind in _SYMBOL_KINDS]
    return bool(symbols) and all(getattr(n, "is_test", False) for n in symbols)


def analyse(
    store: GraphStore,
    repo_root: str,
    changes: list[FileChange],
    ranges: DiffRanges,
    read_head: Callable[[str], Optional[bytes]],
    *,
    depth: int = DEFAULT_DEPTH,
    parser: Any = None,
    sizes: Optional[dict[str, Optional[int]]] = None,
    read_base: Optional[Callable[[str], Optional[bytes]]] = None,
    added_only: bool = False,
    added_limit: Optional[int] = None,
) -> dict[str, Any]:
    """Compare the pull request's files with the base *store* and return the raw findings.

    *added_only* reads only the files the pull request adds: a file of any other status still
    takes a parse slot and its bytes from the request's budgets (so the same added files are
    read as in a full run) but is not parsed, and no graph walk is done. *added_limit* stops
    parsing added files after that many were read; the rest are counted in ``added_unread``.

    Returns ``files`` (a :class:`FileReport` per file), ``reached`` (qualified name to
    hops), ``endpoints_head`` (server endpoints of the new and changed files),
    ``endpoints_base`` (those the base graph held in the same files), ``endpoints_reached``
    (nodes of kind ``Endpoint`` the changed symbols reach) and ``schema`` rows.

    A file is read only after its size (*sizes*, from :func:`blob_sizes`) is known to be within
    the limit, the parse limit has room, and the per-request byte budget is not spent.

    *read_base* reads a file as the base had it; with it, the YAML, JSON and ``.properties``
    files of the pull request are compared path by path (``FileReport.config``). Without it,
    config files are not compared. ``endpoints_touched`` holds the new-side endpoints whose
    handler the pull request adds or changes, or whose own lines it edits.
    """
    if parser is None:
        from .parser import CodeParser

        parser = CodeParser()
    root = Path(repo_root)
    reports: list[FileReport] = []
    head_endpoint_nodes: list[GraphNode] = []
    touched_endpoint_nodes: list[GraphNode] = []
    config_files = 0
    config_total = 0
    base_endpoint_nodes: list[GraphNode] = []
    schema: list[dict[str, str]] = []
    all_seeds: list[str] = []
    parsed_count = 0
    bytes_read = 0
    added_read = 0
    added_unread = 0

    def fetch(
        path: str, reader: Optional[Callable[[str], Optional[bytes]]] = None,
    ) -> tuple[Optional[bytes], Optional[str]]:
        """The file's bytes, or why they were not read; checks come before the read."""
        nonlocal bytes_read
        size = sizes.get(path) if sizes else None
        if size is not None and size > MAX_FILE_BYTES:
            return None, "larger than the parse limit"
        if bytes_read >= MAX_TOTAL_BYTES:
            return None, "past the per-request byte limit"
        blob = (reader or read_head)(path)
        if blob is None:
            return None, "could not read the file"
        if len(blob) > MAX_FILE_BYTES:
            return None, "larger than the parse limit"
        bytes_read += len(blob)
        return blob, None

    for change in changes:
        base_path = change.old_path or change.path
        absolute = str(root / change.path)
        base_nodes = store.get_nodes_by_file(str(root / base_path)) or store.get_nodes_by_file(
            base_path
        )
        base_symbols = [n for n in base_nodes if n.kind in _SYMBOL_KINDS]
        base_endpoint_nodes.extend(n for n in base_nodes if n.kind == "Endpoint")
        report = FileReport(change.path, change.status, [], [], [], [])
        report.is_test_file = _is_test_path(absolute, root)

        head_symbols: list[Any] = []
        head_endpoints: list[Any] = []
        head_nodes: list[Any] = []
        head_edges: list[Any] = []
        head_text = ""
        if added_only and change.status != "added":
            if change.status != "deleted" and parsed_count < MAX_PARSED_FILES:
                parsed_count += 1
                bytes_read += (sizes.get(change.path) if sizes else None) or 0
            report.parsed, report.note = False, "not read (added files only)"
            reports.append(report)
            continue
        if change.status == "added" and added_limit is not None and added_read >= added_limit:
            added_unread += 1
            report.parsed, report.note = False, "past the added-file read limit"
            reports.append(report)
            continue
        if change.status != "deleted":
            is_migration = bool(_MIGRATION_RE.search(change.path))
            room_to_parse = parsed_count < MAX_PARSED_FILES
            if not room_to_parse:
                report.parsed, report.note = False, "past the per-request parse limit"
            blob: Optional[bytes] = None
            if room_to_parse or is_migration:
                blob, why = fetch(change.path)
                if blob is None and room_to_parse:
                    report.parsed, report.note = False, why
            if blob is not None and is_migration:
                schema.extend(sql_changes(change.path, blob.decode("utf-8", errors="replace")))
            if blob is not None and room_to_parse:
                try:
                    nodes, edges = parser.parse_bytes(Path(absolute), blob)
                except Exception as exc:  # noqa: BLE001 - a parse failure must not fail the PR
                    logger.warning("Could not parse %s: %s", change.path, exc)
                    report.parsed, report.note = False, "the parser could not read it"
                else:
                    parsed_count += 1
                    head_nodes, head_edges = nodes, edges
                    head_text = blob.decode("utf-8", errors="replace")
                    report.lines = head_text.count("\n") + 1
                    head_symbols = [n for n in nodes if n.kind in _SYMBOL_KINDS]
                    head_endpoints = [n for n in nodes if n.kind == "Endpoint"]
                    head_endpoint_nodes.extend(_as_graph_node(n) for n in head_endpoints)
                    if change.path.endswith(".tf"):
                        from .terraform_name_links import rows_from_edges

                        report.terraform_rows = rows_from_edges(edges, change.path)
        if not report.parsed:
            reports.append(report)
            continue

        if read_base is not None and is_config_file(change.path):
            if config_files >= MAX_CONFIG_FILES or config_total >= MAX_CONFIG_PATHS:
                report.config_truncated = True
            else:
                config_files += 1
                base_blob, _why = fetch(base_path, read_base)
                if base_blob is not None or change.status == "added":
                    try:
                        base_cfg = parser.parse_bytes(
                            Path(str(root / base_path)), base_blob or b"",
                        )[0]
                    except Exception as exc:  # noqa: BLE001 - the config diff is best effort
                        logger.warning("Could not parse base %s: %s", base_path, exc)
                    else:
                        report.config, report.config_truncated = config_diff(
                            root, change, head_nodes, head_text, base_cfg,
                            (base_blob or b"").decode("utf-8", errors="replace"),
                            min(MAX_CONFIG_PATHS_PER_FILE, MAX_CONFIG_PATHS - config_total),
                        )
                        config_total += len(report.config)
                else:
                    report.config_truncated = True

        by_key: dict[tuple[str, str, str], list[GraphNode]] = {}
        for node in base_symbols:
            by_key.setdefault(_key(node.kind, node.name, node.parent_name), []).append(node)
        head_keys = set()
        added_keys: set[tuple[str, str, str]] = set()
        file_ranges = ranges.get(change.path, [])
        touched_spans: list[tuple[int, int]] = []
        for sym in head_symbols:
            key = _key(sym.kind, sym.name, sym.parent_name)
            head_keys.add(key)
            matches = by_key.get(key)
            if not matches:
                report.added.append(sym.name)
                if is_private_symbol(sym):
                    report.private_names.add(sym.name)
                added_keys.add(key)
                touched_spans.append((sym.line_start or 0, sym.line_end or 0))
            elif sym.kind in _CHANGEABLE_KINDS and any(
                sym.line_start <= end and sym.line_end >= start for start, end in file_ranges
            ):
                report.changed.append(sym.name)
                if sym.kind == "Function" and not sym.is_test and _signature(sym) not in {
                    _signature(m) for m in matches
                }:
                    report.signature_changed.append(sym.name)
                    report.signature_spans[sym.name] = (sym.line_start or 0, sym.line_end or 0)
                    if is_private_symbol(sym):
                        report.private_names.add(sym.name)
                touched_spans.append((sym.line_start or 0, sym.line_end or 0))
                report.seeds.extend(m.qualified_name for m in matches)
                report.changed_qns.extend(m.qualified_name for m in matches)
        for ep in head_endpoints:
            at = ep.line_start or 0
            if any(lo <= at <= hi for lo, hi in touched_spans) or any(
                start <= (ep.line_end or at) and end >= at for start, end in file_ranges
            ):
                touched_endpoint_nodes.append(_as_graph_node(ep))
        for key, nodes_ in by_key.items():
            if key not in head_keys:
                report.removed.append(key[1])
                report.seeds.extend(n.qualified_name for n in nodes_)
                if key[0] != "Test":
                    report.removed_nodes.setdefault(key[1], []).extend(
                        n.qualified_name for n in nodes_
                    )
        report.new_symbols = collect_new_symbols(
            change.path, head_nodes, head_edges, head_text, added_keys,
        )
        if change.status == "added":
            added_read += 1
            report.added_calls = added_file_calls(head_edges, absolute, head_text)
            report.added_imports = added_file_imports(head_edges)
            report.added_bases = added_file_bases(head_edges)
            report.added_is_test = _is_test_added(absolute, root, head_nodes)
        all_seeds.extend(report.seeds)
        reports.append(report)

    budget = [MAX_REACH_VISITS]
    reads = _GraphReads(store)
    reached = (
        reach_from(store, list(dict.fromkeys(all_seeds)), depth, budget=budget, reads=reads)
        if all_seeds else {}
    )

    reached_endpoints: dict[str, GraphNode] = {}
    reads.prefetch_out(list(reached))
    for qn in reached:
        for kind, target in reads.outgoing(qn):
            if kind == "HANDLES" and target not in reached_endpoints:
                found = store.get_node(target)
                if found is not None and found.kind == "Endpoint":
                    reached_endpoints[target] = found

    changed_paths = {c.path for c in changes}
    changed_abs = {str(root / p) for p in changed_paths} | changed_paths
    for report in reports:
        own = (
            reach_from(store, report.seeds, depth, budget=budget, reads=reads)
            if report.seeds else {}
        )
        seeds = set(report.seeds)
        files: set[str] = set()
        production = tests = 0
        reads.prefetch_nodes(list(own))
        for qn in own:
            reached_node = reads.node(qn)
            if reached_node is None:
                continue
            file_path, is_test, node_kind, _name = reached_node
            if file_path not in changed_abs:
                files.add(file_path)
            if qn in seeds:
                continue
            if is_test or node_kind == "Test":
                tests += 1
            else:
                production += 1
        report.reached, report.reached_tests = production, tests
        report.same_repo_files = len(files)
        if report.removed_nodes:
            reads.prefetch_incoming([q for qs in report.removed_nodes.values() for q in qs])
            users_of = {
                name: {s for q in qs for k, s in reads.incoming(q) if k not in _NON_USE_EDGES}
                for name, qs in report.removed_nodes.items()
            }
            reads.prefetch_nodes([s for users in users_of.values() for s in users])
            for name, users in users_of.items():
                outside = 0
                for user in users:
                    info = reads.node(user)
                    if info is not None and not info[1] and info[0] not in changed_abs:
                        outside += 1
                if outside:
                    report.removed_callers[name] = outside
        reads.prefetch_nodes(report.seeds)
        reads.prefetch_out(report.seeds)
        for qn in report.seeds:
            seed_node = reads.node(qn)
            if seed_node is None or seed_node[2] not in _CHANGEABLE_KINDS:
                continue
            if seed_node[2] == "Test":
                continue
            if not any(kind == "TESTED_BY" for kind, _t in reads.outgoing(qn)):
                report.untested.append(seed_node[3])

    _clients_h, servers_head = extract_endpoints(head_endpoint_nodes, root)
    _clients_t, servers_touched = extract_endpoints(touched_endpoint_nodes, root)
    _clients_b, servers_base = extract_endpoints(base_endpoint_nodes, root)
    _c, servers_reached = extract_endpoints(list(reached_endpoints.values()), root)
    return {
        "files": reports,
        "reached": reached,
        "endpoints_head": servers_head,
        "endpoints_touched": servers_touched,
        "endpoints_base": servers_base,
        "endpoints_reached": servers_reached,
        "schema": schema,
        "parsed_files": parsed_count,
        "added_unread": added_unread,
        "reach_truncated": budget[0] <= 0,
    }
