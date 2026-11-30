"""Graph-powered refactoring operations.

Provides rename previews, dead code detection, refactoring suggestions,
and safe application of refactoring edits to source files. All file writes
go through a preview-then-apply workflow with expiry enforcement and path
traversal prevention.
"""

from __future__ import annotations

import ast
import functools
import io
import json
import logging
import os
import re
import sys
import threading
import time
import tokenize
import uuid
import warnings
from collections import deque
from pathlib import Path, PurePosixPath
from typing import Any, Optional, Union

from .analysis import is_generated_file
from .constants import (
    CLAIMED_ENDPOINT_KEY,
    INHERITED_ENDPOINT_KEY,
    INHERITED_THROUGH_KEY,
)
from .flows import _has_framework_decorator, _has_override_decorator, _matches_entry_name
from .graph import GraphNode, GraphStore, _compatible_edge_languages, _sanitize_name
from .parser import _STORYBOOK_FILE_RE, CodeParser, normalize_file_path
from .parser import is_test_file as _is_test_file
from .parser import repo_relative_path as _repo_relative

logger = logging.getLogger(__name__)

# Base class names that indicate a framework-managed class (ORM models,
# Pydantic schemas, settings).  Classes inheriting from these are invoked
# via metaclass/framework magic and should not be flagged as dead code.
_FRAMEWORK_BASE_CLASSES = frozenset({
    "Base", "DeclarativeBase", "Model", "BaseModel", "BaseSettings",
    "db.Model", "TableBase",
    # AWS CDK constructs -- instantiated by CDK app wiring, not explicit CALLS.
    "Stack", "NestedStack", "Construct", "Resource",
})

# Class name suffixes that indicate CDK/IaC constructs.
# These are instantiated by framework wiring, not direct CALLS edges.
# Used as fallback when INHERITS edges to external base classes are absent.
_CDK_CLASS_SUFFIXES = ("Stack", "Construct", "Pipeline", "Resources", "Layer")

# Patterns for mock/stub variables in test files that should not be flagged dead.
_MOCK_NAME_RE = re.compile(
    r"^(mock[A-Z_]|Mock[A-Z]|createMock[A-Z])|"  # mockDynamoClient, MockService, createMockX
    r"(Mock|Stub|Fake|Spy)$",                      # s3ClientMock, dbStub
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Thread-safe pending refactors storage
# ---------------------------------------------------------------------------

_refactor_lock = threading.Lock()
_pending_refactors: dict[str, dict] = {}
# Edit files of a pending refactor that the graph reached through a followed
# symlinked folder outside the repository (#269). Kept out of the preview so
# it never reaches a tool response.
_followed_edit_files: dict[str, frozenset[str]] = {}
REFACTOR_EXPIRY_SECONDS = 600  # 10 minutes


def _cleanup_expired() -> int:
    """Remove expired refactors from the pending dict.  Returns count removed."""
    now = time.time()
    expired = [
        rid for rid, r in _pending_refactors.items()
        if now - r["created_at"] > REFACTOR_EXPIRY_SECONDS
    ]
    for rid in expired:
        del _pending_refactors[rid]
    for rid in [rid for rid in _followed_edit_files if rid not in _pending_refactors]:
        del _followed_edit_files[rid]
    return len(expired)


# ---------------------------------------------------------------------------
# 1. rename_preview
# ---------------------------------------------------------------------------

# Lines searched below ``line_start`` for a definition's name. Decorators,
# annotations and modifiers can start a definition above the line that
# names it.
_DEF_SEARCH_LINES = 20

_PY_SUFFIXES = (".py", ".pyi", ".pyw")
_PY_MODULE_ENDINGS = (".py", ".pyi", ".pyw", "/__init__.py", "/__init__.pyi")
_JS_FAMILY = frozenset({"javascript", "typescript", "tsx"})
_STAR_IMPORT_RE = re.compile(rb"\bimport\s+\*")
_DEF_KEYWORD_RE = re.compile(r"(?:async\s+)?def\s+|class\s+")
# Tree-sitter leaf types that spell a name in code (never a string or comment).
_JS_NAME_LEAVES = frozenset({
    "identifier", "type_identifier",
    "shorthand_property_identifier", "shorthand_property_identifier_pattern",
})
# A JS/TS identifier is a declaration when it fills one of these fields...
_JS_DECLARATION_FIELDS: dict[str, tuple[str, ...]] = {
    "variable_declarator": ("name",),
    "function_declaration": ("name",),
    "function_signature": ("name",),
    "generator_function_declaration": ("name",),
    "function_expression": ("name",),
    "function": ("name",),
    "generator_function": ("name",),
    "class_declaration": ("name",),
    "abstract_class_declaration": ("name",),
    "class": ("name",),
    "interface_declaration": ("name",),
    "type_alias_declaration": ("name",),
    "enum_declaration": ("name",),
    "type_parameter": ("name",),
    "required_parameter": ("pattern",),
    "optional_parameter": ("pattern",),
    "arrow_function": ("parameter",),
    "catch_clause": ("parameter",),
    "assignment_pattern": ("left",),
    "pair_pattern": ("value",),
    "for_in_statement": ("left",),
}
# ...or sits directly inside one of these.
_JS_DECLARATION_PARENTS = frozenset({
    "formal_parameters", "array_pattern", "rest_pattern",
    "import_clause", "namespace_import",
})
# Where a JS/TS declaration is visible: ``var`` and parameters to the
# function, ``let``/``const``/``function``/``class`` to the enclosing block.
_JS_FUNCTION_SCOPES = frozenset({
    "program", "function_declaration", "function_expression", "function",
    "arrow_function", "method_definition", "generator_function_declaration",
    "generator_function",
})
_JS_BLOCK_SCOPES = _JS_FUNCTION_SCOPES | frozenset({
    "statement_block", "for_statement", "for_in_statement", "catch_clause",
    "class_body", "switch_body",
})
_JS_NAMED_EXPRESSIONS = frozenset({
    "function_expression", "function", "generator_function", "class",
})


def _ident_pattern(name: str) -> re.Pattern[str]:
    """Match *name* as a whole identifier, never inside a longer one."""
    left = r"(?<![\w$])" if re.match(r"[\w$]", name[:1]) else ""
    right = r"(?![\w$])" if re.match(r"[\w$]", name[-1:]) else ""
    return re.compile(left + re.escape(name) + right)


def _decode_source(data: bytes) -> Optional[tuple[str, bool]]:
    """Decode *data* as UTF-8, returning ``(text, had_bom)``.

    ``None`` means the file is not UTF-8. Such a file is never rewritten:
    decoding it with replacement characters and writing it back would
    corrupt every byte that did not decode.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if text.startswith("\ufeff"):
        return text[1:], True
    return text, False


class _Source:
    """One file as a rename preview sees it, read once.

    Lines are split on ``\\n`` only, so a CRLF line keeps its ``\\r`` and
    line numbers agree with the parsers. Columns are 0-based characters.
    """

    def __init__(self, path: str, text: str) -> None:
        self.path = path
        self.text = text
        self.lines = text.split("\n")
        self.data = text.encode("utf-8")
        self._py_tree: Optional[ast.Module] = None
        self._py_parsed = False
        self._py_tokens: Optional[list[tuple[int, int, bool]]] = None
        self._py_tokens_for: Optional[str] = None
        self._py_calls: dict[int, list[tuple[int, int, bool]]] = {}
        self._py_calls_for: Optional[str] = None

    def line(self, lineno: int) -> str:
        if 1 <= lineno <= len(self.lines):
            return self.lines[lineno - 1]
        return ""

    def char_col(self, lineno: int, byte_col: int) -> int:
        """Character column of a UTF-8 byte column on *lineno*."""
        raw = self.line(lineno).encode("utf-8")[:byte_col]
        return len(raw.decode("utf-8", errors="replace"))

    def python_tree(self) -> Optional[ast.Module]:
        if not self._py_parsed:
            self._py_parsed = True
            # A lone CR is a line break to Python but not to ``split("\n")``,
            # so line numbers would disagree; leave such a file to the
            # lexical fallback.
            if "\r" not in self.text.replace("\r\n", ""):
                try:
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        self._py_tree = ast.parse(self.text, filename=self.path)
                except (SyntaxError, ValueError, RecursionError, MemoryError):
                    self._py_tree = None
        return self._py_tree

    def python_name_tokens(self, name: str) -> Optional[list[tuple[int, int, bool]]]:
        """``(line, col, is_attribute)`` for every NAME token spelling *name*.

        Comments and strings are separate tokens, so they never match.
        """
        if self._py_tokens_for != name:
            self._py_tokens_for = name
            found: list[tuple[int, int, bool]] = []
            prev = ""
            skip = {tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT,
                    tokenize.INDENT, tokenize.DEDENT}
            try:
                for tok in tokenize.generate_tokens(io.StringIO(self.text).readline):
                    if tok.type == tokenize.NAME and tok.string == name:
                        found.append((tok.start[0], tok.start[1], prev == "."))
                    if tok.type not in skip:
                        prev = tok.string
                if sys.version_info < (3, 12):
                    # An f-string is one STRING token before 3.12; the names
                    # in its expressions come from the AST instead.
                    found.extend(self._python_fstring_names(name))
                self._py_tokens = found
            except (tokenize.TokenError, SyntaxError):
                self._py_tokens = None
        return self._py_tokens

    def _python_name_at(self, node: ast.AST, name: str) -> Optional[tuple[int, int, bool]]:
        """``(line, col, is_attribute)`` where *node* spells *name*, if it does."""
        if isinstance(node, ast.Name) and node.id == name:
            return node.lineno, self.char_col(node.lineno, node.col_offset), False
        if (
            isinstance(node, ast.Attribute) and node.attr == name
            and node.end_lineno is not None and node.end_col_offset is not None
        ):
            # The attribute ends the expression, whatever spacing precedes it.
            start = node.end_col_offset - len(name.encode("utf-8"))
            return node.end_lineno, self.char_col(node.end_lineno, start), True
        return None

    def _python_fstring_names(self, name: str) -> list[tuple[int, int, bool]]:
        tree = self.python_tree()
        found: set[tuple[int, int, bool]] = set()
        for node in ast.walk(tree) if tree is not None else ():
            if isinstance(node, ast.JoinedStr):
                for inner in ast.walk(node):
                    site = self._python_name_at(inner, name)
                    if site is not None:
                        found.add(site)
        return sorted(found)

    def python_call_names(self, name: str) -> dict[int, list[tuple[int, int, bool]]]:
        """Calls of *name*, keyed by the line their call expression starts on.

        The parser dates a call edge by that line, so a call chained over
        several lines (``(obj  # comment`` then ``.name())``) sits on the
        receiver's line while the name is on a later one.
        """
        if self._py_calls_for != name:
            self._py_calls_for = name
            calls: dict[int, list[tuple[int, int, bool]]] = {}
            tree = self.python_tree()
            for node in ast.walk(tree) if tree is not None else ():
                if isinstance(node, ast.Call):
                    site = self._python_name_at(node.func, name)
                    if site is not None:
                        calls.setdefault(node.lineno, []).append(site)
            self._py_calls = calls
        return self._py_calls


class _Sources:
    """Files read, parsed and language-detected at most once per preview."""

    def __init__(self, repo_root: Optional[str]) -> None:
        self._root = repo_root
        self._files: dict[str, Optional[_Source]] = {}
        self._trees: dict[str, Any] = {}
        self._parser: Optional[CodeParser] = None

    @property
    def parser(self) -> CodeParser:
        if self._parser is None:
            self._parser = CodeParser(Path(self._root) if self._root else None)
        return self._parser

    def get(self, path: str) -> Optional[_Source]:
        if path not in self._files:
            source: Optional[_Source] = None
            try:
                decoded = _decode_source(Path(path).read_bytes())
            except OSError:
                decoded = None
            if decoded is not None:
                source = _Source(path, decoded[0])
            self._files[path] = source
        return self._files[path]

    def language(self, path: str) -> Optional[str]:
        try:
            return self.parser.detect_language(Path(path))
        except (OSError, ValueError):
            return None

    def tree(self, path: str) -> Any:
        """Tree-sitter tree for *path*, or ``None`` without a grammar."""
        if path not in self._trees:
            tree = None
            source = self.get(path)
            language = self.language(path)
            if source is not None and language:
                ts_parser = self.parser._get_parser(language)
                if ts_parser is not None:
                    try:
                        tree = ts_parser.parse(source.data)
                    except (ValueError, TypeError, RuntimeError):
                        tree = None
            self._trees[path] = tree
        return self._trees[path]

    def resolve_js_module(self, spec: str, from_file: str) -> Optional[str]:
        language = self.language(from_file) or "typescript"
        try:
            return self.parser._resolve_module_to_file(spec, from_file, language)
        except (OSError, ValueError):
            return None


# One exact place to rename: (line, 0-based column, site, replacement text).
# The replacement is ``None`` for the plain new name.
_Occurrence = tuple[int, int, str, Optional[str]]


def _import_targets_by_line(store: GraphStore, file_path: str) -> dict[int, set[str]]:
    """IMPORTS_FROM targets of *file_path*, keyed by the statement's line."""
    by_line: dict[int, set[str]] = {}
    for edge in store.get_edges_by_source(file_path):
        if edge.kind == "IMPORTS_FROM":
            by_line.setdefault(edge.line, set()).add(edge.target_qualified)
    return by_line


def _importer_files(store: GraphStore, module_file: str) -> list[str]:
    """Files with an IMPORTS_FROM edge into *module_file*."""
    return sorted({
        edge.file_path for edge in store.get_edges_by_target(module_file)
        if edge.kind == "IMPORTS_FROM"
    })


# --- Python: one name, resolved by scope ----------------------------------


class _PyScope:
    """A Python scope, as far as one name is concerned."""

    __slots__ = ("kind", "parent", "binds", "bound_yet", "declared", "target", "star")

    def __init__(self, kind: str, parent: Optional[_PyScope]) -> None:
        self.kind = kind
        self.parent = parent
        self.binds = False      # the name is bound somewhere in this scope
        self.bound_yet = False  # ...by a statement already run (class bodies)
        self.declared = ""      # "global" or "nonlocal" when declared that way
        self.target = False     # one of those bindings is the renamed symbol
        self.star = False       # a star import from an exporting module

    def bind(self, target: bool = False) -> None:
        self.binds = self.bound_yet = True
        if target:
            self.target = True

    def outside_class(self) -> _PyScope:
        """Where a class body looks up a name it has not bound yet."""
        scope = self.parent or self
        while scope.kind == "class" and scope.parent is not None:
            scope = scope.parent
        return scope


def _py_module_matches(target: str, module_path: str, exact: bool) -> bool:
    """Whether *target* is the file of the module spelled *module_path*."""
    for ending in _PY_MODULE_ENDINGS:
        candidate = module_path + ending
        if target == candidate or (not exact and target.endswith("/" + candidate)):
            return True
    return False


def _py_module_base(dotted: str, targets: set[str]) -> Optional[str]:
    """The directory that holds the top package of *dotted*, from the
    files the graph resolved an import of it to (``/repo`` for
    ``pkg.util`` resolved to ``/repo/pkg/util.py``)."""
    rel = "/" + dotted.replace(".", "/")
    for target in sorted(targets):
        for ending in ("/__init__.py", "/__init__.pyi", ".py", ".pyi", ".pyw"):
            if target.endswith(ending):
                module = target[: -len(ending)]
                if module.endswith(rel):
                    return module[: -len(rel)]
                break
    return None


def _dotted(expr: ast.expr) -> Optional[str]:
    """``a.b.c`` for a Name/Attribute chain, else ``None``."""
    parts: list[str] = []
    while isinstance(expr, ast.Attribute):
        parts.append(expr.attr)
        expr = expr.value
    if not isinstance(expr, ast.Name):
        return None
    parts.append(expr.id)
    return ".".join(reversed(parts))


class _PyRenameScan:
    """Every place one Python module spells the symbol being renamed.

    Python resolves a name per scope, so this does too: an occurrence is
    renamed when it resolves to a scope whose binding of the name is the
    symbol itself -- its definition, or an import of it from a module that
    exports it. A parameter, a local variable or a class attribute that
    happens to share the name resolves elsewhere and is left alone.
    Comments and strings are not names at all, except the string entries of
    ``__all__``, which are renamed where the module's own binding is.
    """

    def __init__(
        self,
        source: _Source,
        name: str,
        *,
        target_def: Optional[ast.AST],
        import_targets: dict[int, set[str]],
        exporters: set[str],
    ) -> None:
        self.src = source
        self.name = name
        self.name_bytes = len(name.encode("utf-8"))
        self.word = _ident_pattern(name)
        self.target_def = target_def
        self.import_targets = import_targets
        self.exporters = exporters
        self.root = _PyScope("module", None)
        # Occurrences whose fate depends on the scope they resolve to.
        self.uses: list[tuple[_PyScope, int, int, str]] = []
        # Occurrences renamed whatever the scope: names imported from an
        # exporting module.
        self.fixed: list[_Occurrence] = []
        self.attributes: list[ast.Attribute] = []
        self.module_prefixes: set[str] = set()
        # Names bound to a module, by the module's path without its ending
        # (``pkg`` -> ``/repo/pkg`` after ``import pkg``), so that
        # ``pkg.util.name`` is followed to ``/repo/pkg/util.py``.
        self.module_paths: dict[str, str] = {}
        self.all_entries: list[ast.Constant] = []
        self.called: set[int] = set()  # ids of Name nodes that are called

    # -- driver ------------------------------------------------------------

    def run(self, tree: ast.Module) -> tuple[list[_Occurrence], bool]:
        """Return the occurrences to rename and whether the module binds it.

        The second value says the module's own global name is renamed, so
        the module now exports the new name and its importers must follow.
        """
        for stmt in tree.body:
            self._collect_all(stmt)
            self._visit(stmt, self.root)
        root = self.root
        if root.star and not root.binds:
            root.bind(target=True)
        found = list(self.fixed)
        for scope, line, col, site in self.uses:
            if self._owner(scope).target:
                found.append((line, col, site, None))
        if root.target:
            for const in self.all_entries:
                col = self._string_entry_col(const)
                if col is not None:
                    found.append((const.lineno, col, "__all__", None))
        for attr in self.attributes:
            if self._names_exporter(_dotted(attr.value)) and attr.end_lineno is not None:
                line = attr.end_lineno
                end = attr.end_col_offset or 0
                found.append(
                    (line, self.src.char_col(line, end - self.name_bytes), "attribute", None)
                )
        return found, root.target

    def _names_exporter(self, dotted: Optional[str]) -> bool:
        """Whether ``dotted`` is a module that exports the symbol."""
        if dotted is None:
            return False
        if dotted in self.module_prefixes:
            return True
        root, _, rest = dotted.partition(".")
        path = self.module_paths.get(root)
        if path is None:
            return False
        if rest:
            path = f"{path}/{rest.replace('.', '/')}"
        return any(_py_module_matches(e, path, True) for e in self.exporters)

    def _owner(self, scope: _PyScope) -> _PyScope:
        """The scope whose binding an occurrence in *scope* refers to."""
        current = scope
        while True:
            if current.declared == "global":
                return self.root
            if current.parent is None or (current.binds and current.declared != "nonlocal"):
                return current
            current = current.parent
            # A nested scope never sees a class body's names.
            while current.kind == "class" and current.parent is not None:
                current = current.parent

    # -- positions ---------------------------------------------------------

    def _use(self, scope: _PyScope, line: int, byte_col: int, site: str = "reference") -> None:
        self.uses.append((scope, line, self.src.char_col(line, byte_col), site))

    def _use_after(self, scope: _PyScope, line: int, byte_col: int, prefix: str = "") -> None:
        """Record the first whole-word occurrence after a byte column."""
        text = self.src.line(line)
        start = self.src.char_col(line, byte_col)
        pattern = re.compile(prefix + self.word.pattern) if prefix else self.word
        match = pattern.search(text, start)
        if match:
            col = match.end() - len(self.name)
            self.uses.append((scope, line, col, "reference"))

    def _def_name_col(self, node: Union[ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef]
                      ) -> Optional[int]:
        text = self.src.line(node.lineno)
        match = _DEF_KEYWORD_RE.match(text, self.src.char_col(node.lineno, node.col_offset))
        if match and text.startswith(self.name, match.end()):
            return match.end()
        return None

    def _string_entry_col(self, const: ast.Constant) -> Optional[int]:
        """Column of the name inside a one-line ``"name"`` literal."""
        if const.end_lineno != const.lineno or const.end_col_offset is None:
            return None
        raw = self.src.line(const.lineno).encode("utf-8")[const.col_offset:const.end_col_offset]
        match = re.fullmatch(r"([rRuU]?)('''|\"\"\"|'|\")(.*)\2", raw.decode("utf-8", "replace"))
        if not match or match.group(3) != self.name:
            return None
        start = self.src.char_col(const.lineno, const.col_offset)
        return start + len(match.group(1)) + len(match.group(2))

    # -- __all__ -----------------------------------------------------------

    def _collect_all(self, stmt: ast.stmt) -> None:
        """Remember ``__all__`` string entries spelling the name."""
        values: list[ast.AST] = []
        if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
                if stmt.value is not None:
                    values.append(stmt.value)
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            func = stmt.value.func
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "__all__"
            ):
                values.extend(stmt.value.args)
        elif isinstance(stmt, (ast.If, ast.Try)):
            for child in ast.iter_child_nodes(stmt):
                if isinstance(child, ast.stmt):
                    self._collect_all(child)
                elif isinstance(child, ast.ExceptHandler):
                    for inner in child.body:
                        self._collect_all(inner)
        for value in values:
            for node in ast.walk(value):
                if isinstance(node, ast.Constant) and node.value == self.name:
                    self.all_entries.append(node)

    # -- visitor -----------------------------------------------------------

    def _visit(self, node: ast.AST, scope: _PyScope) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._visit_function(node, scope)
        elif isinstance(node, ast.ClassDef):
            self._visit_class(node, scope)
        elif isinstance(node, ast.Lambda):
            self._visit_arguments(node.args, scope)
            inner = _PyScope("function", scope)
            self._bind_arguments(node.args, inner)
            self._visit(node.body, inner)
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            self._visit_comprehension(node, scope)
        elif isinstance(node, ast.Name):
            if node.id == self.name:
                site = "call" if id(node) in self.called else "reference"
                if not isinstance(node.ctx, ast.Load):
                    scope.bind()
                elif scope.kind == "class" and not scope.bound_yet:
                    # A class body reads names dynamically: before the class
                    # binds the name, ``x = f(name)`` reads the outer one.
                    scope = scope.outside_class()
                self._use(scope, node.lineno, node.col_offset, site)
        elif isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            if isinstance(node, ast.Assign):
                self._bind_import_module(node)
            # Evaluation order: the value runs before the target is bound.
            if isinstance(node, ast.AnnAssign):
                self._visit(node.annotation, scope)
            if node.value is not None:
                self._visit(node.value, scope)
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                self._visit(target, scope)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            self._visit(node.iter, scope)
            self._visit(node.target, scope)
            for stmt in (*node.body, *node.orelse):
                self._visit(stmt, scope)
        elif isinstance(node, ast.NamedExpr):
            self._visit(node.value, scope)
            owner = scope
            while owner.kind == "comprehension" and owner.parent is not None:
                owner = owner.parent
            self._visit(node.target, owner)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            if self.name in node.names:
                keyword = "global" if isinstance(node, ast.Global) else "nonlocal"
                scope.declared = keyword
                self._use_after(scope, node.lineno, node.col_offset + len(keyword))
        elif isinstance(node, ast.Import):
            self._visit_import(node, scope)
        elif isinstance(node, ast.ImportFrom):
            self._visit_import_from(node, scope)
        elif isinstance(node, ast.ExceptHandler):
            if node.type is not None:
                self._visit(node.type, scope)
            if node.name == self.name:
                scope.bind()
                anchor = node.type if node.type is not None else node
                line = anchor.end_lineno or anchor.lineno
                self._use_after(scope, line, anchor.end_col_offset or 0, prefix=r"\bas\s+")
            for stmt in node.body:
                self._visit(stmt, scope)
        elif isinstance(node, ast.Attribute):
            self._visit(node.value, scope)
            if node.attr == self.name:
                self.attributes.append(node)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                self.called.add(id(node.func))
            for child in ast.iter_child_nodes(node):
                self._visit(child, scope)
        else:
            if getattr(node, "name", None) == self.name or getattr(node, "rest", None) == self.name:
                # A match-statement capture: a binding with no reported
                # position. It only matters if it rebinds the renamed name.
                if isinstance(node, (ast.MatchAs, ast.MatchStar, ast.MatchMapping)):
                    scope.bind()
            for child in ast.iter_child_nodes(node):
                self._visit(child, scope)

    def _bind_import_module(self, node: ast.Assign) -> None:
        """``mod = importlib.import_module("pkg.util")`` binds a module."""
        call = node.value
        if not (
            len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
            and isinstance(call, ast.Call) and len(call.args) == 1 and not call.keywords
            and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str)
            and _dotted(call.func) in ("importlib.import_module", "import_module")
        ):
            return
        module_path = call.args[0].value.replace(".", "/")
        if not module_path.startswith("/") and any(
            _py_module_matches(e, module_path, False) for e in self.exporters
        ):
            self.module_prefixes.add(node.targets[0].id)

    def _visit_function(
        self, node: Union[ast.FunctionDef, ast.AsyncFunctionDef], scope: _PyScope,
    ) -> None:
        # Decorators, defaults and annotations run in the enclosing scope.
        for decorator in node.decorator_list:
            self._visit(decorator, scope)
        self._visit_arguments(node.args, scope)
        if node.returns is not None:
            self._visit(node.returns, scope)
        self._bind_definition(node, scope)
        inner = _PyScope("function", scope)
        self._bind_arguments(node.args, inner)
        for stmt in node.body:
            self._visit(stmt, inner)

    def _visit_class(self, node: ast.ClassDef, scope: _PyScope) -> None:
        for decorator in node.decorator_list:
            self._visit(decorator, scope)
        for base in node.bases:
            self._visit(base, scope)
        for keyword in node.keywords:
            self._visit(keyword.value, scope)
        self._bind_definition(node, scope)
        inner = _PyScope("class", scope)
        for stmt in node.body:
            self._visit(stmt, inner)

    def _bind_definition(
        self,
        node: Union[ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef],
        scope: _PyScope,
    ) -> None:
        if node.name != self.name:
            return
        is_target = node is self.target_def
        scope.bind(target=is_target)
        col = self._def_name_col(node)
        if col is not None:
            site = "definition" if is_target else "reference"
            self.uses.append((scope, node.lineno, col, site))

    def _visit_arguments(self, args: ast.arguments, scope: _PyScope) -> None:
        for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg):
            if arg is not None and arg.annotation is not None:
                self._visit(arg.annotation, scope)
        for default in (*args.defaults, *args.kw_defaults):
            if default is not None:
                self._visit(default, scope)

    def _bind_arguments(self, args: ast.arguments, inner: _PyScope) -> None:
        for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg):
            if arg is not None and arg.arg == self.name:
                inner.bind()
                self._use(inner, arg.lineno, arg.col_offset)

    def _visit_comprehension(
        self,
        node: Union[ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp],
        scope: _PyScope,
    ) -> None:
        generators = node.generators
        # The first iterable is evaluated in the enclosing scope.
        self._visit(generators[0].iter, scope)
        inner = _PyScope("comprehension", scope)
        for index, generator in enumerate(generators):
            if index:
                self._visit(generator.iter, inner)
            self._visit(generator.target, inner)
            for condition in generator.ifs:
                self._visit(condition, inner)
        if isinstance(node, ast.DictComp):
            self._visit(node.key, inner)
            self._visit(node.value, inner)
        else:
            self._visit(node.elt, inner)

    # -- imports -----------------------------------------------------------

    def _alias_name_col(self, alias: ast.alias) -> int:
        return self.src.char_col(alias.lineno, alias.col_offset)

    def _alias_asname_col(self, alias: ast.alias) -> tuple[int, int]:
        line = alias.end_lineno or alias.lineno
        end = alias.end_col_offset or 0
        return line, self.src.char_col(line, end - self.name_bytes)

    def _visit_import(self, node: ast.Import, scope: _PyScope) -> None:
        targets = self.import_targets.get(node.lineno, set())
        exporting = targets & self.exporters
        for alias in node.names:
            module_path = alias.name.replace(".", "/")
            if any(_py_module_matches(t, module_path, False) for t in exporting) or (
                exporting and len(node.names) == 1
            ):
                self.module_prefixes.add(alias.asname or alias.name)
            bound = alias.asname or alias.name.split(".", 1)[0]
            base = _py_module_base(alias.name, targets)
            if base is not None:
                module = alias.name if alias.asname else bound
                self.module_paths[bound] = f"{base}/{module.replace('.', '/')}"
            if bound == self.name:
                scope.bind()
                if alias.asname is not None:
                    line, col = self._alias_asname_col(alias)
                    self.uses.append((scope, line, col, "import"))

    def _visit_import_from(self, node: ast.ImportFrom, scope: _PyScope) -> None:
        targets = self.import_targets.get(node.lineno, set())
        module_path = (node.module or "").replace(".", "/")
        exact = node.level > 0
        if exact:
            base = PurePosixPath(self.src.path).parent
            for _ in range(node.level - 1):
                base = base.parent
            module_path = str(base / module_path) if module_path else str(base)

        def submodule_of(target: str, imported: str) -> bool:
            prefix = f"{module_path}/{imported}" if module_path else imported
            return _py_module_matches(target, prefix, exact)

        module_targets = {t for t in targets if _py_module_matches(t, module_path, exact)}
        if not module_targets:
            # A resolution these rules do not spell: every target that is
            # not one of the submodules the statement names.
            module_targets = {
                t for t in targets
                if not any(submodule_of(t, alias.name) for alias in node.names)
            }
        from_exporter = bool(module_targets & self.exporters)
        absolute: Optional[str] = module_path if exact else None
        if not exact and node.module:
            for dotted in [node.module, *(f"{node.module}.{a.name}" for a in node.names)]:
                top = _py_module_base(dotted, targets)
                if top is not None:
                    absolute = f"{top}/{module_path}"
                    break

        for alias in node.names:
            if alias.name == "*":
                if from_exporter and scope is self.root:
                    scope.star = True
                continue
            bound = alias.asname or alias.name
            if absolute is not None:
                # ``from pkg import sub`` then ``sub.util.name``.
                self.module_paths[bound] = f"{absolute}/{alias.name}"
            if any(submodule_of(t, alias.name) for t in targets & self.exporters):
                # ``from pkg import util``: a module whose attribute is renamed.
                self.module_prefixes.add(bound)
            elif alias.name == self.name and from_exporter:
                # The imported name itself, whatever it is bound as locally.
                self.fixed.append(
                    (alias.lineno, self._alias_name_col(alias), "import", None)
                )
                if bound == self.name:
                    scope.bind(target=True)
                    if alias.asname is not None:  # ``import name as name``
                        line, col = self._alias_asname_col(alias)
                        self.uses.append((scope, line, col, "import"))
                continue
            if bound == self.name:
                # Something else bound under the name. Its local alias can
                # follow a consistent rename; the imported name cannot.
                scope.bind()
                if alias.asname is not None:
                    line, col = self._alias_asname_col(alias)
                    self.uses.append((scope, line, col, "import"))


def _py_find_definition(
    tree: ast.Module, name: str, line: int,
) -> tuple[Optional[ast.AST], str]:
    """The ``def``/``class`` named *name* at *line*, and where it lives.

    The place is ``"module"``, ``"function"`` (nested in a function) or
    ``"class"`` (a method or nested class, reached as an attribute).
    """
    stack: list[tuple[ast.AST, str]] = [(tree, "module")]
    while stack:
        current, place = stack.pop()
        for child in ast.iter_child_nodes(current):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                first = min([d.lineno for d in child.decorator_list] + [child.lineno])
                if child.name == name and first <= line <= child.lineno:
                    return child, place
                inner = "class" if isinstance(child, ast.ClassDef) else "function"
                stack.append((child, inner))
            elif isinstance(child, (ast.stmt, ast.ExceptHandler, ast.match_case)):
                stack.append((child, place))
    return None, ""


def _python_rename_sites(
    store: GraphStore, node: GraphNode, sources: _Sources, call_files: set[str],
) -> Optional[dict[str, list[_Occurrence]]]:
    """Exact sites for a Python function or class reached by its name.

    Covers the defining module and, for a module-level symbol, every module
    that imports it -- directly, through a package that re-exports it, or
    through ``import module`` and attribute access -- and every module in
    *call_files* (those with a call edge to the bare name), where a call
    such as ``pkg.util.name()`` after ``import pkg``, or through a module
    bound by ``importlib``, reaches it without an import that names it.
    Returns ``None`` when the symbol is a method (reached as an attribute,
    so only the graph's call sites can find it) or the source cannot be
    parsed; the caller then falls back to the graph.
    """
    name = node.name
    home = node.file_path
    if not home.endswith(_PY_SUFFIXES):
        return None
    source = sources.get(home)
    tree = source.python_tree() if source is not None else None
    if source is None or tree is None:
        return None
    target_def, place = _py_find_definition(tree, name, node.line_start)
    if target_def is None or place == "class":
        return None

    results: dict[str, list[_Occurrence]] = {}
    exporters = {home}
    marker = name.encode("utf-8")

    def scan(path: str) -> Optional[bool]:
        src = sources.get(path)
        parsed = src.python_tree() if src is not None else None
        if src is None or parsed is None:
            return None
        scanner = _PyRenameScan(
            src, name,
            target_def=target_def if path == home else None,
            import_targets=_import_targets_by_line(store, path) if path != home else {},
            exporters=exporters,
        )
        try:
            found, exports = scanner.run(parsed)
        except RecursionError:
            return None
        results[path] = found
        return exports

    if not scan(home) or place != "module":
        # A nested function is invisible outside its module.
        return results if home in results else None

    pending: deque[str] = deque()
    queued: set[str] = set()
    for path in [
        *_importer_files(store, home),
        *(edge.file_path for edge in store.get_edges_by_target(node.qualified_name)
          if edge.kind == "IMPORTS_FROM"),
        *sorted(call_files),
    ]:
        if path not in queued:
            queued.add(path)
            pending.append(path)
    while pending:
        path = pending.popleft()
        queued.discard(path)
        if path == home or not path.endswith(_PY_SUFFIXES):
            continue
        src = sources.get(path)
        if src is None:
            continue
        if marker not in src.data and not _STAR_IMPORT_RE.search(src.data):
            # Cannot name the symbol, so cannot import or re-export it.
            results.setdefault(path, [])
            continue
        exports = scan(path)
        if exports and path not in exporters:
            # This module now re-exports the symbol: its importers follow.
            exporters.add(path)
            for importer in _importer_files(store, path):
                if importer not in queued:
                    queued.add(importer)
                    pending.append(importer)
    return results


# --- JavaScript / TypeScript ----------------------------------------------


def _ts_text(node: Any) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


def _ts_same(a: Any, b: Any) -> bool:
    return a is not None and b is not None and (
        a.start_byte, a.end_byte) == (b.start_byte, b.end_byte)


def _ts_string_value(node: Any) -> str:
    text = _ts_text(node)
    return text[1:-1] if len(text) >= 2 and text[0] in "'\"`" else text


def _js_module_call_spec(node: Any) -> Any:
    """The specifier string of ``import('./m')`` or ``require('./m')``."""
    if node is None or node.type != "call_expression":
        return None
    func = node.child_by_field_name("function")
    if func is None or not (
        func.type == "import" or (func.type == "identifier" and _ts_text(func) == "require")
    ):
        return None
    args = node.child_by_field_name("arguments")
    first = args.named_children[0] if args is not None and args.named_children else None
    return first if first is not None and first.type == "string" else None


def _js_is_declaration(leaf: Any) -> bool:
    if leaf.type == "shorthand_property_identifier_pattern":
        return True
    parent = leaf.parent
    if parent is None:
        return False
    if parent.type in _JS_DECLARATION_PARENTS:
        return True
    return any(
        _ts_same(parent.child_by_field_name(field), leaf)
        for field in _JS_DECLARATION_FIELDS.get(parent.type, ())
    )


def _ts_ancestor(node: Any, kinds: frozenset[str]) -> Any:
    """The nearest strict ancestor of one of *kinds*, else the root."""
    current = node.parent
    last = node
    while current is not None:
        if current.type in kinds:
            return current
        last, current = current, current.parent
    return last


def _js_declaration_scope(leaf: Any) -> Any:
    """The syntax node whose extent a JS/TS declaration is visible in."""
    child, current = leaf, leaf.parent
    while current is not None:
        kind = current.type
        if kind == "formal_parameters" or (
            kind == "arrow_function"
            and _ts_same(current.child_by_field_name("parameter"), child)
        ):
            return current if kind == "arrow_function" else current.parent
        if kind in ("catch_clause", "for_in_statement"):
            return current
        if kind == "variable_declarator":
            declaration = current.parent
            if declaration is not None and declaration.type == "variable_declaration":
                return _ts_ancestor(declaration, _JS_FUNCTION_SCOPES)  # ``var`` hoists
            return _ts_ancestor(current, _JS_BLOCK_SCOPES)
        if kind in _JS_NAMED_EXPRESSIONS and _ts_same(current.child_by_field_name("name"), child):
            return current  # a named function/class expression sees only itself
        if kind in _JS_DECLARATION_FIELDS and _ts_same(current.child_by_field_name("name"), child):
            return _ts_ancestor(current, _JS_BLOCK_SCOPES)
        if kind in ("import_statement", "program"):
            return _ts_ancestor(current, frozenset({"program"}))
        child, current = current, current.parent
    return child


class _JsScan:
    """Import, export and reference sites of one name in one JS/TS module.

    Each declaration of the name is visible in a syntax range (a function,
    a block, the module). A plain occurrence belongs to the innermost range
    containing it, so a parameter or local that reuses the name shadows the
    symbol inside its own function and nowhere else.
    """

    def __init__(
        self,
        source: _Source,
        name: str,
        new_name: str,
        *,
        def_lines: Optional[range],
        import_targets: dict[int, set[str]],
        exporters: set[str],
        resolve: Any,
    ) -> None:
        self.src = source
        self.name = name
        self.new_name = new_name
        self.def_lines = def_lines
        self.import_targets = import_targets
        self.exporters = exporters
        self.resolve = resolve
        self.renames: list[_Occurrence] = []
        # Plain occurrences, decided once every declaration is known:
        # (occurrence, start byte, end byte, a local ``export { name }``).
        self.plain: list[tuple[_Occurrence, int, int, bool]] = []
        # (line, column) of plain occurrences bound by another declaration
        # (a default import, a ``require`` destructuring, a local): the
        # graph's call edges must not rename them either.
        self.kept: set[tuple[int, int]] = set()
        # Declaration ranges: (start byte, end byte, is the renamed symbol).
        self.scopes: list[tuple[int, int, bool]] = []
        # ``obj.name`` uses: (obj, obj's start byte, the name's leaf).
        self.members: list[tuple[str, int, Any]] = []
        # Names bound to an exporting module's namespace, and the byte
        # ranges they are bound in.
        self.prefixes: dict[str, list[tuple[int, int]]] = {}
        self.barrels: set[str] = set()
        self.reexports = False      # ``export { name } from`` an exporter
        self.local_export = False   # ``export { name }`` of the symbol
        self.found_definition = False
        # ``export function name``: the module exports the symbol under its
        # name (a default export is ``default``, whatever it is called).
        self.exported_definition = False
        self.commonjs = False  # ``module.exports`` or ``exports.x`` appears
        self.root: Any = None

    def occurrence(self, leaf: Any, site: str, new: Optional[str] = None) -> _Occurrence:
        line = leaf.start_point[0] + 1
        return line, self.src.char_col(line, leaf.start_point[1]), site, new

    def declare(self, node: Any, target: bool) -> None:
        self.scopes.append((node.start_byte, node.end_byte, target))

    def statement_targets(self, statement: Any) -> set[str]:
        line = statement.start_point[0] + 1
        targets = set(self.import_targets.get(line, set()))
        source = statement.child_by_field_name("source")
        if not targets and source is not None:
            resolved = self.resolve(_ts_string_value(source))
            if resolved:
                targets.add(resolved)
        return targets

    def run(self, root: Any) -> None:
        self.root = root
        stack = [root]
        while stack:
            current = stack.pop()
            kind = current.type
            if kind == "import_statement":
                self.visit_import(current)
                continue
            if kind == "export_statement" and current.child_by_field_name("source") is not None:
                self.visit_reexport(current)
                continue
            if kind == "variable_declarator":
                self.visit_module_value(current)
            elif kind == "call_expression":
                self.visit_import_then(current)
            if kind in ("member_expression", "nested_identifier"):
                obj = current.child_by_field_name("object")
                prop = current.child_by_field_name("property")
                if obj is None and current.named_child_count == 2:
                    obj, prop = current.named_children
                if prop is not None and obj is not None:
                    if obj.type == "identifier" and _ts_text(prop) == self.name:
                        self.members.append((_ts_text(obj), obj.start_byte, prop))
                    if obj.type == "identifier" and (
                        _ts_text(obj) == "exports"
                        or (_ts_text(obj) == "module" and _ts_text(prop) == "exports")
                    ):
                        self.commonjs = True
                    # ``x.name`` is a property of x, never the binding.
                    stack.append(obj)
                    continue
            if current.child_count == 0:
                if kind in _JS_NAME_LEAVES and _ts_text(current) == self.name:
                    self.visit_name(current)
                continue
            # Source order: the definition is the first declaration of the
            # name in its line window, before any local that reuses it.
            stack.extend(reversed(current.children))

        for obj_name, obj_start, prop in self.members:
            if any(s <= obj_start < e for s, e in self.prefixes.get(obj_name, ())):
                self.renames.append(self.occurrence(prop, "attribute"))
        for occurrence, start, end, exported in self.plain:
            resolved = self.resolves_to_symbol(start, end)
            if resolved:
                self.renames.append(occurrence)
                self.local_export = self.local_export or exported
            elif resolved is False:
                self.kept.add((occurrence[0], occurrence[1]))

    def resolves_to_symbol(self, start: int, end: int) -> Optional[bool]:
        """Whether the innermost declaration around a range is the symbol.

        ``None`` when no declaration of the name is in scope there.
        """
        best: Optional[tuple[int, bool]] = None
        for scope_start, scope_end, target in self.scopes:
            if scope_start <= start and end <= scope_end:
                size = scope_end - scope_start
                # On a tie the other declaration wins: renaming is the risk.
                if best is None or size < best[0] or (size == best[0] and not target):
                    best = (size, target)
        return None if best is None else best[1]

    @property
    def bound(self) -> bool:
        return any(target for _s, _e, target in self.scopes)

    @property
    def authoritative(self) -> bool:
        """The scan resolved every plain occurrence, so call sites add nothing."""
        return self.bound

    @property
    def exports_by_name(self) -> bool:
        """An ES module export of the symbol under its own name."""
        return self.reexports or self.local_export or self.exported_definition

    @property
    def exports(self) -> bool:
        """Importers of this module name the symbol as the rename changes it.

        A CommonJS home keeps its key (``module.exports = { name: new }``),
        so its importers keep the old name; any other home is taken to
        export the name, as an import of it would be an error otherwise.
        """
        return self.exports_by_name or (self.def_lines is not None and not self.commonjs)

    def visit_name(self, leaf: Any) -> None:
        if _js_is_declaration(leaf):
            line = leaf.start_point[0] + 1
            is_target = (
                self.def_lines is not None and line in self.def_lines
                and not self.found_definition
            )
            if is_target:
                self.found_definition = True
                export = _ts_ancestor(leaf, frozenset({"export_statement"}))
                self.exported_definition = export.type == "export_statement" and not any(
                    c.type == "default" for c in export.children
                )
                self.renames.append(self.occurrence(leaf, "definition"))
            self.declare(_js_declaration_scope(leaf), is_target)
            return
        replacement = None
        site = "reference"
        exported = False
        parent = leaf.parent
        if leaf.type == "shorthand_property_identifier":
            # ``{ name }`` is ``{ name: name }``: keep the key, rename the value.
            replacement = f"{self.name}: {self.new_name}"
        elif parent is not None and parent.type == "export_specifier":
            name = parent.child_by_field_name("name")
            alias = parent.child_by_field_name("alias")
            if not _ts_same(name, leaf) and _ts_text(name) != self.name:
                return  # ``export { other as name }`` exports something else
            site = "export"
            exported = alias is None or _ts_text(alias) == self.name
        self.plain.append(
            (self.occurrence(leaf, site, replacement), leaf.start_byte, leaf.end_byte, exported)
        )

    def namespace(self, ident: Any, targets: set[str], scope: Any) -> None:
        """Bind *ident* to a module namespace within *scope*.

        A module that is not (yet) known to export the symbol is a barrel
        candidate: if it turns out to re-export it, this file is scanned
        again and ``ident.name`` is renamed then.
        """
        if targets & self.exporters:
            self.prefixes.setdefault(_ts_text(ident), []).append(
                (scope.start_byte, scope.end_byte)
            )
        else:
            self.barrels.update(targets)

    def module_targets(self, spec: Any) -> set[str]:
        """Files a module specifier (a string node) resolves to."""
        if spec is None:
            return set()
        resolved = self.resolve(_ts_string_value(spec))
        if resolved:
            return {resolved}
        return set(self.import_targets.get(spec.start_point[0] + 1, set()))

    def visit_module_value(self, declarator: Any) -> None:
        """``const ns = await import('./m')`` or ``const ns = require('./m')``."""
        ident = declarator.child_by_field_name("name")
        value = declarator.child_by_field_name("value")
        if ident is None or ident.type != "identifier" or value is None:
            return
        if value.type == "await_expression" and value.named_child_count == 1:
            value = value.named_children[0]
        spec = _js_module_call_spec(value)
        if spec is not None:
            self.namespace(ident, self.module_targets(spec), _js_declaration_scope(ident))

    def visit_import_then(self, call: Any) -> None:
        """``import('./m').then((ns) => ns.name())``."""
        func = call.child_by_field_name("function")
        if func is None or func.type != "member_expression":
            return
        prop = func.child_by_field_name("property")
        spec = _js_module_call_spec(func.child_by_field_name("object"))
        args = call.child_by_field_name("arguments")
        if spec is None or _ts_text(prop) != "then" or args is None or not args.named_children:
            return
        callback = args.named_children[0]
        if callback.type not in ("arrow_function", "function_expression", "function"):
            return
        param = callback.child_by_field_name("parameter")
        if param is None:
            params = callback.child_by_field_name("parameters")
            first = (
                params.named_children[0]
                if params is not None and params.named_children else None
            )
            if first is not None and first.type in ("required_parameter", "optional_parameter"):
                first = first.child_by_field_name("pattern")
            param = first
        if param is not None and param.type == "identifier":
            self.namespace(param, self.module_targets(spec), callback)

    def visit_import(self, statement: Any) -> None:
        targets = self.statement_targets(statement)
        from_exporter = bool(targets & self.exporters)
        require = next(
            (c for c in statement.children if c.type == "import_require_clause"), None,
        )
        if require is not None:
            # TypeScript ``import ns = require('./m')``.
            ident = next((c for c in require.children if c.type == "identifier"), None)
            if ident is not None:
                spec = require.child_by_field_name("source")
                self.namespace(ident, targets or self.module_targets(spec), self.root)
                if _ts_text(ident) == self.name:
                    self.declare(self.root, False)
            return
        clause = next((c for c in statement.children if c.type == "import_clause"), None)
        if clause is None:
            return
        for part in clause.children:
            if part.type == "identifier":
                if _ts_text(part) == self.name:
                    self.declare(self.root, False)  # a default import under the name
            elif part.type == "namespace_import":
                ident = next((c for c in part.children if c.type == "identifier"), None)
                if ident is not None:
                    self.namespace(ident, targets, self.root)
                    if _ts_text(ident) == self.name:
                        self.declare(self.root, False)
            elif part.type == "named_imports":
                for spec in part.children:
                    if spec.type == "import_specifier":
                        self.visit_import_specifier(spec, targets, from_exporter)

    def visit_import_specifier(self, spec: Any, targets: set[str], from_exporter: bool) -> None:
        name = spec.child_by_field_name("name")
        alias = spec.child_by_field_name("alias")
        alias_is_name = alias is not None and _ts_text(alias) == self.name
        if _ts_text(name) != self.name:
            if alias_is_name:
                self.declare(self.root, False)
            return
        if not from_exporter:
            if alias is None or alias_is_name:
                self.declare(self.root, False)
            self.barrels.update(targets)
            return
        self.renames.append(self.occurrence(name, "import"))
        if alias is None or alias_is_name:
            self.declare(self.root, True)
            if alias_is_name:
                self.renames.append(self.occurrence(alias, "import"))

    def visit_reexport(self, statement: Any) -> None:
        targets = self.statement_targets(statement)
        clause = next((c for c in statement.children if c.type == "export_clause"), None)
        if not targets & self.exporters:
            # A barrel re-exporting another barrel: once that one is known
            # to export the symbol, this file is scanned again.
            if clause is None or any(
                _ts_text(spec.child_by_field_name("name")) == self.name
                for spec in clause.children if spec.type == "export_specifier"
            ):
                self.barrels.update(targets)
            return
        if clause is None:
            if any(c.type == "*" for c in statement.children) and not any(
                c.type == "namespace_export" for c in statement.children
            ):
                self.reexports = True  # ``export * from`` passes the name through
            return
        for spec in clause.children:
            if spec.type != "export_specifier":
                continue
            name = spec.child_by_field_name("name")
            alias = spec.child_by_field_name("alias")
            if _ts_text(name) != self.name:
                continue
            self.renames.append(self.occurrence(name, "export"))
            if alias is None:
                self.reexports = True
            elif _ts_text(alias) == self.name:
                self.reexports = True
                self.renames.append(self.occurrence(alias, "export"))


def _js_reexport_files(
    store: GraphStore, sources: _Sources, name: str, home: str,
) -> list[str]:
    """JS/TS files that spell ``export { name } from``.

    A re-export carries no graph edge, so a barrel that no file imports
    the name from by name (a package's public ``index.ts``) is found only
    by reading the files.
    """
    marker = name.encode("utf-8")
    pattern = re.compile(
        rb"\bexport\s+(?:type\s+)?\{[^}]*?(?<![\w$])" + re.escape(marker)
        + rb"(?![\w$])[^}]*\}\s*from\b"
    )
    found = []
    for path in store.get_all_files():
        if path == home or sources.language(path) not in _JS_FAMILY:
            continue
        try:
            data = Path(path).read_bytes()
        except OSError:
            continue
        if marker in data and pattern.search(data):
            found.append(path)
    return sorted(found)


def _js_rename_sites(
    store: GraphStore,
    node: GraphNode,
    new_name: str,
    sources: _Sources,
    graph_files: set[str],
) -> Optional[dict[str, _JsScan]]:
    """Exact sites for a top-level JS/TS symbol.

    Follows named imports (``import { name }``, ``import { name as x }``),
    namespace objects (``import * as ns``, ``import ns = require()``,
    ``const ns = require()``, ``await import()`` and ``import().then``,
    then ``ns.name``), local export lists and re-exporting barrels
    (``export { name } from``, ``export * from``). Re-exports carry no
    import edge, so barrels are found from the consumers that import
    through them and, for an exported symbol, by reading the files that
    spell ``export { name } from``. *graph_files* are the files with a call
    edge to the name; they are scanned too, so a namespace object there is
    followed.
    """
    home = node.file_path
    if sources.tree(home) is None or sources.get(home) is None:
        return None
    window = range(node.line_start, min(node.line_end, node.line_start + _DEF_SEARCH_LINES) + 1)
    # Modules whose export of the name the rename changes; the home module
    # joins once its scan shows it is not CommonJS.
    exporters: set[str] = set()
    results: dict[str, _JsScan] = {}
    pending: deque[str] = deque([home])
    queued = {home}

    def enqueue(paths: Any) -> None:
        for path in paths:
            if path not in queued:
                queued.add(path)
                pending.append(path)

    enqueue(_importer_files(store, home))
    enqueue(sorted(graph_files))
    while pending:
        path = pending.popleft()
        queued.discard(path)
        if sources.language(path) not in _JS_FAMILY:
            continue
        src = sources.get(path)
        tree = sources.tree(path)
        if src is None or tree is None:
            continue
        scan = _JsScan(
            src, node.name, new_name,
            def_lines=window if path == home else None,
            import_targets=_import_targets_by_line(store, path),
            exporters=exporters,
            resolve=functools.partial(sources.resolve_js_module, from_file=path),
        )
        scan.run(tree.root_node)
        results[path] = scan
        if path == home:
            if not scan.found_definition:
                return None
            if scan.exports_by_name:
                enqueue(_js_reexport_files(store, sources, node.name, home))
        if scan.exports and path not in exporters:
            exporters.add(path)
            enqueue(_importer_files(store, path))
            # Consumers already scanned against the old exporter set.
            enqueue(p for p, other in results.items() if path in other.barrels)
        enqueue(sorted(b for b in scan.barrels if b not in exporters and b not in results))
    return results


# --- Lexical fallback: the graph's line, the name as a code token --------


def _ts_is_name_leaf(kind: str) -> bool:
    return "identifier" in kind or kind in ("name", "constant")


def _ts_call_row(leaf: Any) -> Optional[int]:
    """The row where the call that *leaf* names as its callee starts.

    ``None`` when *leaf* is not a callee: an argument, or a name in a
    statement that is not a call.
    """
    current = leaf.parent
    while current is not None:
        kind = current.type
        if "argument" in kind:
            return None
        if "call" in kind or "invocation" in kind:
            return int(current.start_point[0])
        if kind.endswith(("statement", "declaration", "declarator")) or kind == "program":
            return None
        current = current.parent
    return None


def _ts_in_comment_or_string(tree: Any, row: int, start: int, end: int) -> bool:
    """Whether bytes ``start:end`` of *row* lie in a comment or a string.

    Code embedded in a string (``"$(name)"`` in a shell script, ``"#{name}"``)
    is code: the walk stops at the substitution or interpolation.
    """
    current = tree.root_node.descendant_for_point_range((row, start), (row, end))
    while current is not None:
        kind = current.type
        if "substitution" in kind or "interpolation" in kind:
            return False
        if "comment" in kind or "string" in kind:
            return True
        current = current.parent
    return False


def _lexical_sites(
    sources: _Sources,
    source: _Source,
    lines: dict[int, str],
    name: str,
    new_name: str,
    mode: str = "any",
) -> list[_Occurrence]:
    """The name as a code token on each of *lines* (line -> site).

    Python files are tokenized and other files read through their
    Tree-sitter grammar, so a comment, a string or a longer identifier
    never matches. A call the parser dates by the line its expression
    starts on (a chain split over several lines) is found where its name
    is. *mode* ``"attribute"`` keeps only ``x.name`` (Python) and
    ``"bare"`` only the plain name. In a file that is not Python, a line
    where no token spells the name falls back to the first whole-word
    match outside comments and strings, so a grammar that hides embedded
    code (a Vue template, a notebook) still gets its edit.
    """
    found: list[_Occurrence] = []
    tokened: set[int] = set()
    path = source.path
    if path.endswith(_PY_SUFFIXES):
        tokens = source.python_name_tokens(name)
        if tokens is not None:
            # Every name is a token, so a line without one has none to rename.
            tokened.update(lines)
            hits = [(line, col, attr, lines[line]) for line, col, attr in tokens if line in lines]
            calls = source.python_call_names(name)
            for start in lines:
                hits.extend(
                    (line, col, attr, lines[start]) for line, col, attr in calls.get(start, ())
                )
            for line, col, is_attribute, site in hits:
                if mode == "any" or (mode == "attribute") == is_attribute:
                    found.append((line, col, site, None))
    else:
        tree = sources.tree(path)
        if tree is not None and lines:
            wanted = name.encode("utf-8")
            stack = [tree.root_node]
            while stack:
                current = stack.pop()
                if current.child_count:
                    stack.extend(current.children)
                    continue
                kind = current.type
                if current.text != wanted or not _ts_is_name_leaf(kind):
                    continue
                line = current.start_point[0] + 1
                site_line: Optional[int] = line
                if line not in lines:
                    row = _ts_call_row(current)
                    site_line = row + 1 if row is not None and row + 1 in lines else None
                if site_line is None:
                    continue
                tokened.add(site_line)
                if mode == "bare" and kind == "property_identifier":
                    continue  # ``x.name`` or a ``name:`` key, not the binding
                replacement = (
                    f"{name}: {new_name}" if kind == "shorthand_property_identifier" else None
                )
                col = source.char_col(line, current.start_point[1])
                found.append((line, col, lines[site_line], replacement))
    word = _ident_pattern(name)
    fallback_tree = None
    for line, site in lines.items():
        if line in tokened:
            continue
        text = source.line(line)
        for match in word.finditer(text):
            if fallback_tree is None:
                fallback_tree = sources.tree(path) or False
            if fallback_tree:
                start = len(text[:match.start()].encode("utf-8"))
                end = start + len(name.encode("utf-8"))
                if _ts_in_comment_or_string(fallback_tree, line - 1, start, end):
                    continue
            found.append((line, match.start(), site, None))
            break
    return found


def _locate_definition(
    sources: _Sources, source: _Source, node: GraphNode, new_name: str,
) -> Optional[_Occurrence]:
    """The definition's name as a code token, searching past decorators."""
    last = max(node.line_start, min(node.line_end or node.line_start,
                                    node.line_start + _DEF_SEARCH_LINES))
    lines = {line: "definition" for line in range(node.line_start, last + 1)}
    hits = _lexical_sites(sources, source, lines, node.name, new_name)
    return min(hits, key=lambda hit: (hit[0], hit[1])) if hits else None


# --- Target resolution and the preview -------------------------------------


def _rename_target(store: GraphStore, old_name: str) -> Optional[GraphNode]:
    """The node *old_name* names exactly, or ``None``.

    A qualified name (absolute, or ``path/to/file.py::Symbol`` relative to
    the repository) picks one node. Otherwise the name must equal a symbol
    (``helper``, ``Widget.render``) or, failing that, a node's bare name;
    of several such nodes the first by file and line is taken, and the
    preview's ``qualified_name`` says which. There is no fuzzy fallback:
    the edits rename the node's own name, so asking for ``helper`` must
    never rename ``helper_count``.
    """
    node = store.get_node(old_name)
    if node is None and "::" in old_name:
        root = store.get_repo_root()
        if root:
            node = store.get_node(normalize_file_path(Path(root) / old_name))
    if node is not None or "::" in old_name:
        return node if node is not None and node.kind != "File" else None
    candidates = [
        n for n in store.search_nodes_by_qualified_tail(old_name, limit=500)
        if n.kind != "File"
    ] or [
        n for n in store.search_nodes(old_name, limit=500)
        if n.name == old_name and n.kind != "File"
    ]
    if not candidates:
        return None
    if len(candidates) > 1:
        logger.info(
            "rename_preview: %r names %d symbols; pass a qualified name to pick another",
            old_name, len(candidates),
        )
    return min(candidates, key=lambda n: (n.file_path, n.line_start))


def _build_rename(
    store: GraphStore, old_name: str, new_name: str,
) -> Optional[tuple[GraphNode, list[dict[str, Any]], dict[str, int]]]:
    """The target node, its edits and their confidence counts; stores nothing."""
    node = _rename_target(store, old_name)
    if node is None:
        logger.warning("rename_preview: node %r not found", old_name)
        return None

    edits = _rename_edits(store, node, new_name)
    if edits is None:
        logger.warning(
            "rename_preview: %s is not at %s:%d any more; the graph is stale",
            node.name, node.file_path, node.line_start,
        )
        return None

    stats = {"high": 0, "medium": 0, "low": 0}
    for e in edits:
        stats[e["confidence"]] += 1
    return node, edits, stats


def rename_edit_list(
    store: GraphStore, old_name: str, new_name: str,
) -> Optional[dict[str, Any]]:
    """Recompute a rename's edits for reading a later page of them.

    Read-only: unlike :func:`rename_preview` it registers nothing, so it issues no
    ``refactor_id`` and starts no expiry clock. A preview can be applied only through
    the id its first call returned, and only until that id expires.

    Returns:
        ``type``, ``old_name``, ``new_name``, ``qualified_name``, ``edits`` and
        ``stats``, or ``None`` when :func:`rename_preview` would return ``None``.
    """
    built = _build_rename(store, old_name, new_name)
    if built is None:
        return None
    node, edits, stats = built
    return {
        "type": "rename",
        "old_name": _sanitize_name(old_name),
        "new_name": _sanitize_name(new_name),
        "qualified_name": _sanitize_name(node.qualified_name),
        "edits": edits,
        "stats": stats,
    }


def rename_preview(
    store: GraphStore,
    old_name: str,
    new_name: str,
) -> Optional[dict[str, Any]]:
    """Build a rename edit list for *old_name* -> *new_name*.

    *old_name* is a symbol name, a dotted symbol (``Widget.render``) or a
    qualified name (``pkg/util.py::helper``). Every edit names one exact
    place: a line and a 1-based ``column`` where the old name starts as a
    code token, plus the ``site`` it is (``definition``, ``call``,
    ``reference``, ``import``, ``export``, ``attribute`` or ``__all__``).
    Import statements are covered: ``from module import name``, its
    multi-line and aliased forms, relative imports, package re-exports with
    their ``__all__`` entries, ``import module`` with ``module.name``, and
    the JS/TS ``import { name }`` family. An alias keeps its own name, and
    a comment, a string or an unrelated name that contains the old one is
    never an edit. An edit carries no ``column`` only when its file could
    not be read; applying it then takes the first whole-word match.

    Returns:
        The preview dict, stored for ``apply_refactor``; ``None`` if no
        symbol has that name or its definition is no longer where the graph
        says (the graph is stale).
    """
    built = _build_rename(store, old_name, new_name)
    if built is None:
        return None
    node, edits, stats = built

    refactor_id = uuid.uuid4().hex[:8]
    preview: dict[str, Any] = {
        "refactor_id": refactor_id,
        "type": "rename",
        "old_name": _sanitize_name(old_name),
        "new_name": _sanitize_name(new_name),
        "qualified_name": _sanitize_name(node.qualified_name),
        "edits": edits,
        "stats": stats,
        "created_at": time.time(),
    }

    from .incremental import followed_files

    followed = followed_files(store)
    with _refactor_lock:
        _cleanup_expired()
        _pending_refactors[refactor_id] = preview
        if followed:
            _followed_edit_files[refactor_id] = frozenset(
                normalize_file_path(edit["file"]) for edit in edits
                if normalize_file_path(edit["file"]) in followed
            )

    logger.info(
        "rename_preview: created refactor %s (%s -> %s, %d edits)",
        refactor_id, old_name, new_name, len(edits),
    )
    return preview


def _rename_edits(
    store: GraphStore, node: GraphNode, new_name: str,
) -> Optional[list[dict[str, Any]]]:
    """Every edit renaming *node*, sorted; ``None`` if its definition moved."""
    name = node.name
    sources = _Sources(store.get_repo_root())

    # Lines the graph knows about: the definition, and call, reference and
    # symbol-level import edges that target this exact node.
    graph_lines: dict[str, dict[int, str]] = {}

    def note(path: str, line: int, site: str) -> None:
        graph_lines.setdefault(path, {}).setdefault(line, site)

    note(node.file_path, node.line_start, "definition")
    resolved_files: set[str] = set()
    for edge in store.get_edges_by_target(node.qualified_name):
        site = {"CALLS": "call", "REFERENCES": "reference", "IMPORTS_FROM": "import"}.get(
            edge.kind
        )
        if site:
            note(edge.file_path, edge.line, site)
            resolved_files.add(edge.file_path)

    language = node.language or ""
    exact: dict[str, list[_Occurrence]] = {}
    authoritative: set[str] = set()
    # Places a scan resolved to another binding of the name.
    kept: dict[str, set[tuple[int, int]]] = {}
    member = bool(node.parent_name)
    js_module_symbol = False
    # A bare-name CALLS edge is a guess about which same-named symbol a
    # call means, but it is the only evidence for a call no import spells.
    # A settled edge named a class, ``h.build()`` on a ``Helper``, and a
    # same-named method of another class is not what it called.
    bare_edges = [
        edge for edge in store.search_edges_by_target_name(
            name, kind="CALLS", language=language or None,
        )
        if CLAIMED_ENDPOINT_KEY not in edge.extra
        or store.receiver_evidence_admits(edge.extra, node)
    ]
    bare_files = {edge.file_path for edge in bare_edges}
    python_sites = (
        _python_rename_sites(store, node, sources, bare_files)
        if language == "python" else None
    )

    if python_sites is not None:
        # The scan read the modules with a call edge to the name as well as
        # those that import it, and resolved each use by scope.
        exact.update(python_sites)
        authoritative.update(python_sites)
    else:
        for edge in bare_edges:
            note(edge.file_path, edge.line, "call")
        if language in _JS_FAMILY and not member:
            scans = _js_rename_sites(store, node, new_name, sources, resolved_files | bare_files)
            if scans is not None:
                js_module_symbol = True
                for path, scan in scans.items():
                    exact[path] = scan.renames
                    kept[path] = scan.kept
                    if scan.authoritative:
                        authoritative.add(path)

    # A Python method is only ever reached as ``something.name``; a JS/TS
    # module-level symbol never is, except through the namespace objects
    # the scan already followed.
    mode = "any"
    if language == "python" and member:
        mode = "attribute"
    elif js_module_symbol:
        mode = "bare"

    occurrences: dict[str, list[_Occurrence]] = {
        path: list(found) for path, found in exact.items()
    }
    unreadable: dict[str, dict[int, str]] = {}
    for path, sites in graph_lines.items():
        if path in authoritative:
            continue
        source = sources.get(path)
        if source is None:
            unreadable[path] = sites
            continue
        file_occurrences = occurrences.setdefault(path, [])
        if path == node.file_path and not any(
            occ[2] == "definition" for occ in file_occurrences
        ):
            definition = _locate_definition(sources, source, node, new_name)
            if definition is None:
                return None
            file_occurrences.append(definition)
            sites = {ln: kind for ln, kind in sites.items() if ln != node.line_start}
        skip = kept.get(path, set())
        file_occurrences.extend(
            occ for occ in _lexical_sites(sources, source, sites, name, new_name, mode)
            if (occ[0], occ[1]) not in skip
        )

    if node.file_path not in unreadable and not any(
        occ[2] == "definition" for occ in occurrences.get(node.file_path, [])
    ):
        # Renaming the uses without the definition would break every one.
        return None

    edits: list[dict[str, Any]] = []
    for path, file_occurrences in occurrences.items():
        placed: set[tuple[int, int]] = set()
        for line, col, site, replacement in sorted(file_occurrences, key=lambda o: (o[0], o[1])):
            if (line, col) in placed:
                continue
            placed.add((line, col))
            edits.append({
                "file": path,
                "line": line,
                "column": col + 1,
                "old": name,
                "new": replacement or new_name,
                "site": site,
                "confidence": "high",
            })
    # Files that could not be read keep the graph's line; applying such an
    # edit takes the first whole-word match on that line.
    for path, sites in unreadable.items():
        for ln, kind in sorted(sites.items()):
            edits.append({
                "file": path, "line": ln, "old": name, "new": new_name,
                "site": kind, "confidence": "high",
            })
    edits.sort(key=lambda e: (e["file"], e["line"], e.get("column", 0)))
    return edits


# ---------------------------------------------------------------------------
# 2. find_dead_code
# ---------------------------------------------------------------------------


def _is_entry_point(node: Any) -> bool:
    """Check if a node looks like an entry point by name or decorator.

    Unlike ``flows.detect_entry_points()`` which treats ALL uncalled functions
    as entry points, this checks only for conventional name patterns and
    framework decorators -- the indicators that a function is *intentionally*
    an entry point rather than simply unreferenced dead code.
    """
    if _has_framework_decorator(node) or _has_override_decorator(node):
        return True
    if _matches_entry_name(node):
        return True
    return _is_runtime_wired(node)


#: Names a framework or the runtime calls, so "nothing calls it" says nothing: hook
#: registration (``register_hooks``) and hook callbacks (``_on_after_tool_call``), a
#: CommonJS ``exports.handler`` Lambda entry, and Terragrunt/Terraform ``local`` values,
#: which are values, not callable code.
_RUNTIME_WIRED_NAMES = re.compile(
    r"^(register_hooks|_?on_[a-z0-9_]+|exports\.(handler|[a-z]\w*Handler))$"
)


#: Ember resolves these directories by naming convention, so nothing imports or calls the
#: symbols in them directly (lifecycle hooks, ``{{action}}``, route actions, templates).
_EMBER_CONVENTION_DIRS = (
    "components|controllers|routes|models|services|adapters|serializers|transforms|"
    "modifiers|mixins|helpers|initializers|instance-initializers|templates|exports|commons"
)
_EMBER_CONVENTION_PATH = re.compile(rf"^(?:app|addon)/(?:{_EMBER_CONVENTION_DIRS})/")
_EMBER_TOOLING_PATH = re.compile(
    r"^(?:server/|blueprints/|mirage/|ember-cli-build\.js$|testem\.js$|config/[^/]+\.js$)"
)
_EMBER_ROUTE_PATH = re.compile(r"^app/routes/(.+)\.(?:js|ts)$")
_ROUTE_IMPLICIT = {"application", "index", "loading", "error"}
#: Hooks and events Ember calls on a route (round 15). A route file that ``app/router.js``
#: does not name is an abstract base other routes extend, so the file stays visible, but
#: these members of it are still run by the framework.
_EMBER_ROUTE_HOOKS = frozenset({
    "model", "beforeModel", "afterModel", "setupController", "resetController",
    "redirect", "activate", "deactivate", "renderTemplate", "serialize", "queryParams",
    "init", "willDestroy", "willTransition", "didTransition", "error", "loading",
    "buildRouteInfoMetadata", "resolvedModelFor",
})
_ANTLR_HEADER = re.compile(r"Generated from\b.*\bby ANTLR\b|ANTLR.*Generated from\b", re.I)


def _is_antlr_generated(path: str, cache: dict[str, bool]) -> bool:
    """True when the first lines of *path* carry an ANTLR ``Generated from`` header."""
    hit = cache.get(path)
    if hit is None:
        hit = False
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                head = "".join(fh.readline() for _ in range(5))
            hit = bool(_ANTLR_HEADER.search(head))
        except OSError:
            hit = False
        cache[path] = hit
    return hit


def _read_router_source(root: Optional[Union[str, Path]]) -> Optional[str]:
    """``app/router.js`` with comments removed, or ``None`` when it cannot be read."""
    if root is None:
        return None
    for name in ("router.js", "router.ts"):
        try:
            text = (Path(root) / "app" / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
        return re.sub(r"(?m)(?<!:)//.*$", "", text)
    return None


def _make_ember_checker(root: Optional[Union[str, Path]]):
    """Return ``is_ember_wired(file_path, kind)`` for the Ember convention rule.

    Applies only when *root* is known and holds ``ember-cli-build.js``.  A route file
    whose name is absent from ``app/router.js`` (a route commented out or removed) is
    left to the normal checks so a truly dead route stays visible.
    """
    if root is None or not (Path(root) / "ember-cli-build.js").is_file():
        return lambda file_path, kind, name=None: False
    router: list[Optional[str]] = []

    def route_declared(name: str) -> bool:
        if not router:
            router.append(_read_router_source(root))
        src = router[0]
        if src is None:
            return True
        segment = name.rsplit("/", 1)[-1]
        if segment in _ROUTE_IMPLICIT or segment.endswith(("-loading", "-error")):
            return True
        if re.search(rf"(?<![\w-]){re.escape(segment)}(?![\w-])", src) is not None:
            return True
        # ``res-gpt.js`` is the route written ``this.route('resGPT')``.
        flat = segment.replace("-", "").lower()
        return any(
            m.group(1).replace("-", "").lower() == flat
            for m in re.finditer(r"""route\(\s*['"]([\w-]+)['"]""", src)
        )

    def is_ember_wired(
        file_path: str, language: Optional[str], name: Optional[str] = None,
    ) -> bool:
        if language not in ("javascript", "typescript"):
            return False
        rel = _repo_relative(file_path, root)
        if not rel:
            return False
        if _EMBER_TOOLING_PATH.match(rel):
            return True
        if not _EMBER_CONVENTION_PATH.match(rel):
            return False
        m = _EMBER_ROUTE_PATH.match(rel)
        if not m:
            return True
        if route_declared(m.group(1)):
            return True
        return name in _EMBER_ROUTE_HOOKS

    return is_ember_wired


def _is_runtime_wired(node: Any) -> bool:
    if _RUNTIME_WIRED_NAMES.match(node.name or ""):
        return True
    if getattr(node, "language", None) == "hcl":
        return (node.extra or {}).get("hcl_type") == "local"
    return False


def _is_imported_commonjs_default_export(
    node: Any, incoming_kinds: dict[str, set[str]],
) -> bool:
    """True for ``module.exports = function ...`` in a file some other file imports.

    The default export has no name a caller could use, so no CALLS edge reaches it;
    the file's own IMPORTS_FROM edges are the evidence that it is used. A named
    export (``exports.foo``) is called by name and goes through the normal checks.
    """
    if node.name != "module.exports" or node.language not in ("javascript", "typescript"):
        return False
    return "IMPORTS_FROM" in incoming_kinds.get(node.file_path, ())


#: Class annotations (as the parser stores them in ``extra["decorators"]``) whose
#: members a framework invokes: Spring advice classes and picocli commands.
_MANAGED_CLASS_ANNOTATION = re.compile(
    r"^(?:[\w.]+\.)?(?:ControllerAdvice|RestControllerAdvice|Command)(?:\s*\(.*)?$",
    re.DOTALL,
)
_MIGRATION_PATH = re.compile(r"(^|/)(db/)?migrations?/|(^|/)V\d+(_\d+)*__[^/]*\.sql$", re.I)


#: Class annotations that make Spring create and wire the class: nothing in the
#: code names it, so a missing caller says nothing about whether it is used.
_SPRING_WIRED_CLASS_ANNOTATION = re.compile(
    r"^(?:[\w.]+\.)?(?:Component|Service|Repository|Controller|RestController|Configuration"
    r"|ConfigurationProperties|ConfigurationPropertiesScan|SpringBootApplication)"
    r"(?:\s*\(.*)?$",
    re.DOTALL,
)
#: Beans whose properties are bound by name (``setFoo`` for ``foo``) or through a
#: record's constructor, so their setters and record accessors have no caller.
_SPRING_BOUND_CLASS_ANNOTATION = re.compile(
    r"^(?:[\w.]+\.)?(?:ConfigurationProperties|Component)(?:\s*\(.*)?$", re.DOTALL,
)
# Flyway Java migrations: ``V1_25__Add_index`` (versioned) and ``R__Refresh_views`` (repeatable).
# The migration runner finds them by class name and reflects on them; no code calls them.
_FLYWAY_MIGRATION_NAME = re.compile(r"^(?:V\d+(?:[._]\d+)*|R)__\w+$")

_JAVA_SETTER_NAME = re.compile(r"^set[A-Z]")


def _java_class_annotations(cls: Any) -> list[str]:
    """Annotations the parser stored on a Java class node, as written."""
    names: list[str] = []
    for key in ("decorators", "spring_annotations"):
        value = cls.extra.get(key) or ()
        names.extend([value] if isinstance(value, str) else value)
    return names


def _framework_managed_classes(store: GraphStore) -> set[str]:
    """Qualified names of Java classes whose members a framework invokes."""
    managed: set[str] = set()
    for cls in store.get_nodes_by_kind(kinds=["Class"]):
        if cls.language != "java":
            continue
        decorators = cls.extra.get("decorators") or ()
        if isinstance(decorators, str):
            decorators = [decorators]
        if any(_MANAGED_CLASS_ANNOTATION.match(d) for d in decorators):
            managed.add(cls.qualified_name)
    return managed


class _JavaWiring:
    """Java classes Spring creates, and the record components of Java records."""

    def __init__(self, store: GraphStore) -> None:
        self.wired: set[str] = set()
        self.property_bound: set[str] = set()
        self.record_components: dict[str, frozenset[str]] = {}
        for cls in store.get_nodes_by_kind(kinds=["Class"]):
            if cls.language != "java":
                continue
            annotations = _java_class_annotations(cls)
            if any(_SPRING_WIRED_CLASS_ANNOTATION.match(a) for a in annotations):
                self.wired.add(cls.qualified_name)
            if any(_SPRING_BOUND_CLASS_ANNOTATION.match(a) for a in annotations):
                self.property_bound.add(cls.qualified_name)
            components = cls.extra.get("record_components")
            if components:
                self.record_components[cls.qualified_name] = frozenset(components)

    def skips(self, node: Any) -> bool:
        """Is *node* something Java or Spring reaches without a call in the code?

        * a constructor (``new C(...)``, an enum constant, a record's canonical
          constructor, a private constructor of a utility class) -- the class is
          judged on its own evidence;
        * a class Spring wires (``@Component``, ``@RestController`` ...);
        * the public setter of a ``@ConfigurationProperties`` / ``@Component``
          class, which binding calls by property name;
        * an accessor a record declares for one of its own components, which
          serialisation, binding and ``record.component()`` reach;
        * a Flyway Java migration (``V1_25__Add_index``, ``R__Refresh_views``) and its
          methods, which the migration runner finds by class name.
        """
        if node.language != "java":
            return False
        if (node.extra or {}).get("synthesized"):
            # Written by the compiler (Lombok, a record, an enum): nothing to delete.
            return True
        if node.kind == "Class":
            return node.qualified_name in self.wired or bool(
                _FLYWAY_MIGRATION_NAME.match(node.name)
            )
        if node.kind != "Function" or not node.parent_name:
            return False
        if _FLYWAY_MIGRATION_NAME.match(node.parent_name):
            return True
        extra = node.extra or {}
        if extra.get("java_constructor"):
            return True
        parent_qn = f"{node.file_path}::{node.parent_name}"
        params = (node.params or "").strip("() ")
        if node.name in self.record_components.get(parent_qn, ()) and not params:
            return True
        return (
            parent_qn in self.property_bound
            and bool(_JAVA_SETTER_NAME.match(node.name))
            and bool(params)
        )


def _is_framework_managed_member(node: Any, managed_classes: set[str]) -> bool:
    """Is this a method of a class a framework drives (see ``_framework_managed_classes``)?"""
    if node.kind != "Function" or not node.parent_name or not managed_classes:
        return False
    return f"{node.file_path}::{node.parent_name}" in managed_classes


def _is_migration_table(node: Any) -> bool:
    """Is this a table or view a SQL migration file creates? Nothing calls those."""
    return (
        node.kind == "Class"
        and (node.extra or {}).get("sql_kind") in ("table", "view")
        and bool(_MIGRATION_PATH.search(node.file_path.replace("\\", "/")))
    )


_MIN_PKG_SEGMENT_LEN = 4  # ignore short dirs like "src", "lib", "app"


@functools.lru_cache(maxsize=4096)
def _path_segments(file_path: str) -> tuple[str, ...]:
    """Return directory segments long enough to serve as package-name anchors."""
    parts = file_path.replace("\\", "/").split("/")
    return tuple(
        p for p in parts[:-1]  # skip the filename itself
        if len(p) >= _MIN_PKG_SEGMENT_LEN and p not in ("home", "src", "lib", "app")
    )


# Matches identifiers inside type annotations (e.g. "GoalCreate" in
# "body: GoalCreate", "Optional[UserResponse]", "list[Item]").
_TYPE_IDENT_RE = re.compile(r"[A-Z][A-Za-z0-9_]*")


def _collect_type_referenced_names(store: GraphStore) -> set[str]:
    """Collect class names that appear in function params or return types."""
    funcs = store.get_nodes_by_kind(kinds=["Function", "Test"])
    names: set[str] = set()
    for f in funcs:
        for text in (f.params, f.return_type):
            if text:
                names.update(_TYPE_IDENT_RE.findall(text))
    return names


_ASCII_FOLD = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz",
)


def _ascii_fold(text: str) -> str:
    """Fold case the way SQLite ``LIKE`` does: ASCII letters only.

    ``str.lower`` also folds other scripts, which merges distinct names and,
    because a final sigma lowers differently from an inner one, can make
    ``"\u039f\u03a3"`` miss itself inside ``"\u039f\u03a3.run"``.
    """
    return text.lower() if text.isascii() else text.translate(_ASCII_FOLD)


def _csharp_member_scopes(conn: Any) -> dict[str, set[str]]:
    """Map each C# type's leaf name to the parent names its members use."""
    scopes: dict[str, set[str]] = {}
    for (parent,) in conn.execute(
        "SELECT DISTINCT parent_name FROM nodes WHERE language = 'csharp' "
        "AND parent_name IS NOT NULL AND kind IN ('Function', 'Test')"
    ):
        scopes.setdefault(parent.rpartition(".")[2], set()).add(parent)
    return scopes


_HCL_APPLIED_TYPES = frozenset({"resource", "module", "output", "provider"})

# Files whose functions a browser handler string can name.
_HANDLER_LANGUAGES = frozenset({
    "html", "javascript", "typescript", "tsx", "vue", "svelte", "jsx",
})


def _collect_use_evidence(conn: Any) -> tuple[dict[str, set[str]], set[str]]:
    """Re-exported names per source file, and function names handler strings call.

    ``reexport_names`` is set by the parser on the import edge of an
    ``__init__.py`` or an ``export ... from`` statement; ``["*"]`` means every
    public name of the target file. ``inline_handler`` marks a bare
    ``REFERENCES`` edge made from ``onclick="fn(...)"`` text.
    """
    reexported: dict[str, set[str]] = {}
    handlers: set[str] = set()
    for kind, target, extra in conn.execute(
        "SELECT kind, target_qualified, extra FROM edges "
        "WHERE (kind = 'IMPORTS_FROM' AND instr(extra, 'reexport_names')) "
        "OR (kind = 'REFERENCES' AND instr(extra, 'inline_handler'))"
    ):
        try:
            data = json.loads(extra) if extra else {}
        except ValueError:
            continue
        if kind == "REFERENCES":
            if data.get("inline_handler"):
                handlers.add(target.rsplit("::", 1)[-1])
            continue
        names = data.get("reexport_names")
        if isinstance(names, list):
            reexported.setdefault(target.split("::", 1)[0], set()).update(
                n for n in names if isinstance(n, str)
            )
    return reexported, handlers


def _is_reexported(node: Any, reexported: dict[str, set[str]]) -> bool:
    names = reexported.get(node.file_path)
    if not names:
        return False
    if node.name in names:
        return True
    return "*" in names and not node.name.startswith("_")


class _SubtypeIndex:
    """The classes that extend or implement a type, for the base-method rule.

    An ``INHERITS`` target is either the base type's qualified name or, more often, the
    bare name the source spelled. A bare name is followed only when exactly one type in
    the graph carries it, so two unrelated ``Base`` classes never share inheritors.
    """

    #: How many inheritance levels below the declaring type are searched.
    _MAX_DEPTH = 8

    def __init__(self, conn: Any, base_targets: dict[str, set[str]]) -> None:
        self._by_name: dict[str, set[str]] = {}
        self._by_qualified: dict[str, set[str]] = {}
        for source, targets in base_targets.items():
            for target in targets:
                if "::" in target:
                    self._by_qualified.setdefault(target, set()).add(source)
                else:
                    # ``Base<T>`` and ``pkg.Base`` both name the type ``Base``.
                    bare = target.split("<", 1)[0].split("[", 1)[0].rsplit(".", 1)[-1].strip()
                    if bare:
                        self._by_name.setdefault(bare, set()).add(source)
        self._types: dict[str, list[str]] = {}
        for name, qualified_name in conn.execute(
            "SELECT name, qualified_name FROM nodes WHERE kind = 'Class'"
        ):
            self._types.setdefault(name, []).append(qualified_name)
        self._memo: dict[str, tuple[str, ...]] = {}

    def _direct(self, type_qn: str) -> set[str]:
        found = set(self._by_qualified.get(type_qn, ()))
        name = type_qn.rsplit("::", 1)[-1].rsplit(".", 1)[-1]
        if self._types.get(name) == [type_qn]:
            found |= self._by_name.get(name, set())
        return found

    def subtypes_of(self, method: Any) -> tuple[str, ...]:
        """Qualified names of every type below the type that declares *method*."""
        suffix = "." + method.name
        if not method.qualified_name.endswith(suffix):
            return ()
        type_qn = method.qualified_name[: -len(suffix)]
        cached = self._memo.get(type_qn)
        if cached is not None:
            return cached
        seen: set[str] = set()
        frontier = {type_qn}
        for _depth in range(self._MAX_DEPTH):
            frontier = {
                sub for one in frontier for sub in self._direct(one)
                if sub not in seen and sub != type_qn
            }
            if not frontier:
                break
            seen |= frontier
        result = self._memo[type_qn] = tuple(sorted(seen))
        return result


class _ServiceProviders:
    """Java classes registered for ``ServiceLoader`` in a ``META-INF/services`` file.

    The index does not hold those files, so they are read from the checkout: for a class
    in ``<root>/java/<package path>/X.java`` the registry is ``<root>/resources/META-INF/
    services`` (or ``<root>/java/META-INF/services``). Nothing is read when the checkout
    is not on disk. ``reads`` lists every path looked at, for the source signature.
    """

    _MAX_FILES = 200
    _MAX_BYTES = 64_000

    def __init__(self) -> None:
        self._registries: dict[str, dict[str, str]] = {}
        self.reads: set[str] = set()

    def _registry(self, directory: str) -> dict[str, str]:
        known = self._registries.get(directory)
        if known is not None:
            return known
        found: dict[str, str] = {}
        self.reads.add(directory)
        try:
            entries = sorted(os.listdir(directory))[: self._MAX_FILES]
        except OSError:
            entries = []
        for entry in entries:
            path = os.path.join(directory, entry)
            self.reads.add(path)
            try:
                if not os.path.isfile(path) or os.path.getsize(path) > self._MAX_BYTES:
                    continue
                text = Path(path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
                provider = line.split("#", 1)[0].strip()
                if provider:
                    found.setdefault(provider, path)
        self._registries[directory] = found
        return found

    def registered_in(self, node: Any) -> Optional[str]:
        """The ``META-INF/services`` file that names the Java class *node*, or ``None``."""
        package = node.extra.get("java_package")
        if node.language != "java" or node.kind != "Class" or not isinstance(package, str):
            return None
        directory = node.file_path.replace("\\", "/").rpartition("/")[0]
        package_path = package.replace(".", "/")
        if not package or not directory.endswith("/" + package_path):
            return None
        source_root = directory[: -len(package_path) - 1]
        owner = f"{node.parent_name.replace('.', '$')}$" if node.parent_name else ""
        provider = f"{package}.{owner}{node.name}"
        for services in (
            source_root.rpartition("/")[0] + "/resources/META-INF/services",
            source_root + "/META-INF/services",
        ):
            path = self._registry(services).get(provider)
            if path:
                return path
        return None


def _is_scala_entry_point(
    node: Any,
    base_targets: dict[str, set[str]],
    class_methods: dict[tuple[str, str], set[str]],
) -> bool:
    """``main`` in an object, ``object ... extends App``, or an object with ``main``."""
    if node.language != "scala":
        return False
    if node.kind == "Function":
        return node.name == "main" and bool(node.parent_name)
    if node.extra.get("scala_kind") != "object":
        return False
    parents = node.extra.get("scala_parents") or ()
    bases = {
        t.rsplit("::", 1)[-1].rsplit(".", 1)[-1]
        for t in base_targets.get(node.qualified_name, ())
    }
    if "App" in bases or "App" in parents:
        return True
    return "main" in class_methods.get((node.file_path, node.name), ())


# ``declare module 'x' {`` / ``declare global {`` at column 0: a TypeScript
# augmentation block. Its members extend a type declared elsewhere.
_TS_AUGMENTATION_RE = re.compile(
    r"^(?:export\s+)?declare\s+(?:module\s+['\"][^'\"]+['\"]|global)\s*\{"
)
_JSX_LANGUAGES = frozenset({"javascript", "typescript", "tsx"})


def _read_lines(path: str, cache: dict[str, Optional[list[str]]]) -> Optional[list[str]]:
    """Source lines of *path*, read once per call; ``None`` if unreadable."""
    if path not in cache:
        try:
            cache[path] = Path(path).read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            cache[path] = None
    return cache[path]


def _in_ts_augmentation(node: GraphNode, cache: dict[str, Optional[list[str]]]) -> bool:
    """True if *node* sits inside an unclosed column-0 augmentation block."""
    lines = _read_lines(node.file_path, cache)
    if not lines or not node.line_start:
        return False
    for idx in range(min(node.line_start, len(lines)) - 1, -1, -1):
        line = lines[idx]
        if idx != node.line_start - 1 and line.startswith("}"):
            return False
        if _TS_AUGMENTATION_RE.match(line):
            return True
    return False


def _used_as_jsx_value(
    node: GraphNode, cache: dict[str, Optional[list[str]]], regexes: dict[str, re.Pattern[str]],
) -> bool:
    """True if the file uses ``attr={name}`` on a line other than the definition."""
    lines = _read_lines(node.file_path, cache)
    if not lines:
        return False
    pattern = regexes.get(node.name)
    if pattern is None:
        pattern = regexes[node.name] = re.compile(
            r"\w[\w.-]*\s*=\s*\{\s*" + re.escape(node.name) + r"\s*\}"
        )
    for idx, line in enumerate(lines, start=1):
        if idx == node.line_start:
            continue
        stripped = line.lstrip()
        if stripped.startswith(("//", "/*", "*")):
            continue
        for match in pattern.finditer(line):
            before = line[:match.start()]
            # A match inside a string literal is text, not a JSX attribute.
            if any(before.count(q) % 2 for q in ("'", '"', "`")):
                continue
            return True
    return False


# --- Next.js conventions, tooling-run files, same-file value references -------------------

_NEXT_CONFIG_NAMES = ("next.config.js", "next.config.mjs", "next.config.ts")
_NEXT_ROUTE_FILE = re.compile(
    r"^(?:src/)?app/(?:.+/)?"
    r"(?:page|layout|template|loading|error|global-error|not-found|default|route)"
    r"\.(?:ts|tsx|js|jsx)$"
)
_NEXT_PAGES_FILE = re.compile(r"^(?:src/)?pages/.+\.(?:ts|tsx|js|jsx)$")
_NEXT_ROOT_FILE = re.compile(
    r"^(?:src/)?(?:middleware|proxy|instrumentation|instrumentation-client)\.(?:ts|js|mjs)$"
)
_NEXT_CONFIG_FILE = re.compile(r"^next\.config\.(?:js|mjs|ts)$")
_NEXT_HTTP_VERBS = frozenset(
    {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
)
_NEXT_ROUTE_EXPORTS = frozenset(
    {"generateMetadata", "generateStaticParams", "generateViewport", "metadata", "viewport"}
)
_NEXT_PAGES_EXPORTS = frozenset({"getServerSideProps", "getStaticProps", "getStaticPaths"})
_NEXT_ROOT_EXPORTS = frozenset(
    {"middleware", "proxy", "register", "onRequestError", "onRouterTransitionStart"}
)
_JS_TS_LANGUAGES = frozenset({"javascript", "typescript", "tsx"})
_TOOLING_DIR_RE = re.compile(r"(?:^|/)(?:scripts|public|vendor|codemods)/")
_TOOLING_GLOBAL_RE = re.compile(
    r"(?:^|/)(?:global-setup|global-teardown|globalSetup|globalTeardown)\.[A-Za-z]+$"
)
_TOOLING_CONFIG_RE = re.compile(r"(?:^|/)(?:playwright[^/]*|vitest)\.config\.[A-Za-z]+$")
_TEST_SUPPORT_RE = re.compile(
    r"(?:^|/)(?:e2e|stories|__mocks__|\.storybook|cypress)/|\.(?:stories|spec|test)\.[^/]+$"
)


def is_test_support_path(file_path: str) -> bool:
    """True for e2e/story/mock/spec paths, so a reviewer can triage them."""
    return _TEST_SUPPORT_RE.search(file_path.replace("\\", "/")) is not None


def _has_default_export(
    node: GraphNode, cache: dict[str, Optional[list[str]]],
) -> bool:
    """True if the file default-exports *node* (``export default function Name``)."""
    lines = _read_lines(node.file_path, cache)
    if not lines:
        return False
    name = re.escape(node.name)
    direct = re.compile(
        rf"^\s*export\s+default\s+(?:async\s+)?(?:function\s*\*?|class|abstract\s+class)\s+{name}\b"
    )
    indirect = re.compile(rf"^\s*export\s+default\s+{name}\s*;?\s*$")
    named = re.compile(rf"^\s*export\s*\{{[^}}]*\b{name}\s+as\s+default\b")
    return any(direct.match(ln) or indirect.match(ln) or named.match(ln) for ln in lines)


def _make_tooling_checker(
    root: Optional[Union[str, Path]], cache: dict[str, Optional[list[str]]],
):
    """Return ``is_tooling_entry(node)`` for Next.js conventions and tooling-run files.

    Next.js rules apply only when *root* holds ``next.config.{js,mjs,ts}`` (checked once).
    Tooling rules (``scripts/``, ``public/``, ``vendor/``, ``codemods/``, Playwright and
    Vitest config / global setup) apply to every JS/TS repo.  Any rule that must inspect
    source reads it through *cache* and does not suppress when the file is unreadable.
    """
    has_next: list[bool] = []

    def next_repo() -> bool:
        if not has_next:
            has_next.append(
                root is not None and any((Path(root) / n).is_file() for n in _NEXT_CONFIG_NAMES)
            )
        return has_next[0]

    def is_tooling_entry(node: GraphNode) -> bool:
        if node.language not in _JS_TS_LANGUAGES:
            return False
        rel = _repo_relative(node.file_path, root) if root is not None else None
        rel = (rel or "").replace("\\", "/")
        if not rel:
            return False
        if _TOOLING_DIR_RE.search(rel) or _TOOLING_CONFIG_RE.search(rel):
            return True
        if _TOOLING_GLOBAL_RE.search(rel):
            return _has_default_export(node, cache)
        if not next_repo():
            return False
        if _NEXT_CONFIG_FILE.match(rel):
            return True
        if _NEXT_ROUTE_FILE.match(rel):
            if node.name in _NEXT_HTTP_VERBS or node.name in _NEXT_ROUTE_EXPORTS:
                return True
            return _has_default_export(node, cache)
        if _NEXT_PAGES_FILE.match(rel):
            if node.name in _NEXT_PAGES_EXPORTS:
                return True
            return _has_default_export(node, cache)
        if _NEXT_ROOT_FILE.match(rel):
            return node.name in _NEXT_ROOT_EXPORTS or _has_default_export(node, cache)
        return False

    return is_tooling_entry


def _used_as_value(
    node: GraphNode, cache: dict[str, Optional[list[str]]], regexes: dict[str, re.Pattern[str]],
) -> bool:
    """True if the file passes ``name`` around as a value on a line other than its definition.

    Covers ``arr.map(name)``, ``addEventListener('x', name)``, ``{ key: name }``,
    ``alias = name;`` and ``name.bind(``.  Comment-only lines and matches inside string
    literals (odd-quote guard) do not count.
    """
    lines = _read_lines(node.file_path, cache)
    if not lines:
        return False
    pattern = regexes.get(node.name)
    if pattern is None:
        name = re.escape(node.name)
        pattern = regexes[node.name] = re.compile(
            rf"[(,]\s*{name}\s*[,)]|:\s*{name}\s*[,}}]|=\s*{name}\s*;"
            rf"|(?<![\w$.]){name}\.bind\("
        )
    for idx, line in enumerate(lines, start=1):
        if idx == node.line_start:
            continue
        if line.lstrip().startswith(("//", "/*", "*")):
            continue
        for match in pattern.finditer(line):
            before = line[:match.start()]
            if any(before.count(q) % 2 for q in ("'", '"', "`")):
                continue
            return True
    return False


def find_dead_code(
    store: GraphStore,
    kind: Optional[str] = None,
    file_pattern: Optional[str] = None,
    root: Optional[Union[str, Path]] = None,
    include_generated: bool = False,
    source_reads: Optional[set[str]] = None,
) -> list[dict[str, Any]]:
    """Find functions/classes with no callers, no test refs, no importers, and no references.

    Entry points (functions matching framework decorators or conventional name
    patterns like ``main``, ``test_*``, ``handle_*``) are excluded.

    .. note::

        **Caveats — dynamic dispatch patterns.**  Static analysis cannot track
        all runtime-determined call patterns.  Functions registered via fully
        dynamic keys (``map[computedKey()] = fn``), ``Reflect.apply``, or
        runtime ``require()`` may still appear as dead code.  Treat results as
        hints, especially for TypeScript projects that use map-based dispatch,
        plugin registries, or dynamic requires.

    Args:
        store: The GraphStore instance.
        kind: Optional filter (e.g. ``"Function"`` or ``"Class"``).
        file_pattern: Optional file-path substring filter.
        root: Optional repo root path for computing ``relative_path``.
        include_generated: Also report symbols in generated code (jOOQ, protobuf,
            ``generated/`` directories). Left out by default: nobody edits those files,
            so an unused generated accessor is not a deletion candidate.
        source_reads: Optional out-parameter. When given, it receives every path whose
            content or existence the answer depended on besides the graph (source files
            read for JSX/value/augmentation/default-export checks, the ANTLR header of
            each candidate file, and the repo-root config files). ``source_signature``
            turns it into a value that changes when any of them changes.

    Returns:
        List of dead-code dicts with name, qualified_name, kind, file_path,
        relative_path, line, and language fields.
    """
    managed_classes = _framework_managed_classes(store)
    java_wiring = _JavaWiring(store)
    # Query candidate nodes.
    candidates = store.get_nodes_by_kind(
        kinds=[kind] if kind else ["Function", "Class"],
        file_pattern=file_pattern,
    )

    # Stored file paths are absolute. Test-ness is read from the path
    # relative to this root so ``tests/`` means the repository's own tests
    # and not a directory above the checkout (#1023).
    test_root = root or store.get_repo_root()
    ember_wired = _make_ember_checker(test_root)
    antlr_cache: dict[str, bool] = {}
    # Per-file checks are pure in the path, and a file holds many candidates.
    test_file_memo: dict[str, bool] = {}
    generated_memo: dict[str, bool] = {}
    ember_memo: dict[tuple[str, Optional[str], Optional[str]], bool] = {}
    # Written call targets already folded into ``member_call_names``.
    folded_targets: set[str] = set()

    def _package_segments(file_path: str) -> tuple[str, ...]:
        """Directory segments of *file_path* that could name a package.

        Only the part inside the repository counts. The directories above a
        checkout belong to whoever cloned it, so matching them against an
        import specifier makes the answer depend on where the repository
        happens to live: a job directory named "test" or "common" would
        accept callers that a checkout elsewhere rejects (#1023). When the
        root is unknown there is nothing better than the whole path, which is
        what this did before roots were recorded.
        """
        return _path_segments(_repo_relative(file_path, test_root) or file_path)

    def _in_test_file(file_path: str) -> bool:
        """Whether *file_path* is test code, for dead-code purposes.

        Dead-code detection opts into the ambiguous ``test-utils/`` and
        ``test_utils/`` directories, which the shared default leaves out
        because shared libraries are published from them. Here the trade is
        the other way round: a wrong "this is dead" report sends a reviewer
        to delete working code, while over-suppressing only costs a hint.
        """
        hit = test_file_memo.get(file_path)
        if hit is None:
            hit = test_file_memo[file_path] = _is_test_file(
                file_path, test_root, include_helper_dirs=True,
            )
        return hit

    def _is_generated(file_path: str) -> bool:
        hit = generated_memo.get(file_path)
        if hit is None:
            hit = generated_memo[file_path] = is_generated_file(file_path, test_root)
        return hit

    # Build set of class names referenced in function type annotations.
    type_ref_names = _collect_type_referenced_names(store)

    # Read edge evidence once. In particular, suffix/member LIKE lookups inside
    # the candidate loop scan the entire edges table once per symbol (#982).
    # Store only the fields needed for evidence, deduplicated across call sites.
    incoming_kinds: dict[str, set[str]] = {}
    bare_files_by_language: dict[tuple[str, str, str | None], set[str]] = {}
    bare_files_all: dict[tuple[str, str], set[str]] = {}
    suffix_call_files: dict[str, set[str]] = {}
    tested_files: dict[str, set[str]] = {}
    member_call_names: set[str] = set()
    class_names = {_ascii_fold(node.name) for node in candidates if node.kind == "Class"}
    max_class_name_length = max(map(len, class_names), default=0)
    class_bases: dict[str, list[str]] = {}
    base_targets: dict[str, set[str]] = {}
    importer_files: dict[str, set[str]] = {}
    csharp_member_scopes: dict[str, set[str]] | None = None
    subtype_index: _SubtypeIndex | None = None
    service_providers = _ServiceProviders()
    conn = store._conn
    reexported_names, inline_handler_names = _collect_use_evidence(conn)
    for row in conn.execute(
        "SELECT e.kind, e.source_qualified, e.target_qualified, e.file_path, n.language, "
        f"CASE WHEN instr(e.extra, '\"{CLAIMED_ENDPOINT_KEY}\"') AND json_valid(e.extra) "
        f"THEN json_extract(e.extra, '$.{CLAIMED_ENDPOINT_KEY}') "
        f"WHEN instr(e.extra, '\"{INHERITED_ENDPOINT_KEY}\"') AND json_valid(e.extra) "
        f"THEN json_extract(e.extra, '$.{INHERITED_ENDPOINT_KEY}') END, "
        f"CASE WHEN instr(e.extra, '\"{INHERITED_THROUGH_KEY}\"') AND json_valid(e.extra) "
        f"THEN json_extract(e.extra, '$.{INHERITED_THROUGH_KEY}') END, "
        "CASE WHEN e.kind = 'CALLS' AND instr(e.extra, '\"class_receiver\"') "
        "AND json_valid(e.extra) THEN json_extract(e.extra, '$.receiver_type') END "
        "FROM edges e LEFT JOIN nodes n ON n.qualified_name = e.source_qualified "
        "WHERE e.kind IN ('CALLS', 'TESTED_BY', 'IMPORTS_FROM', 'INHERITS', 'REFERENCES')"
    ):
        edge_kind, source, target, file_path, language, claimed, through, class_receiver = row
        # The class hierarchy and import graph describe the code, not its use,
        # so a story still counts here. Only liveness evidence skips stories.
        if edge_kind == "INHERITS":
            class_bases.setdefault(source, []).append(target.rsplit("::", 1)[-1])
            base_targets.setdefault(source, set()).add(target)
        elif edge_kind == "IMPORTS_FROM":
            importer_files.setdefault(file_path, set()).add(target)
        if _STORYBOOK_FILE_RE.search(file_path):
            continue
        incoming_kinds.setdefault(target, set()).add(edge_kind)
        if edge_kind in ("CALLS", "INHERITS") or (
            # A type or ``Name.member`` use written without an import (Java and
            # Scala same-package classes) names only the class.
            edge_kind == "REFERENCES" and "/" not in target and "::" not in target
        ):
            bare_files_by_language.setdefault((edge_kind, target, language), set()).add(file_path)
            bare_files_all.setdefault((edge_kind, target), set()).add(file_path)
        if isinstance(class_receiver, str) and language == "java":
            # ``Util.make()``: the file names ``Util`` as the receiver, whether or
            # not the call itself resolved to one overload. That is a use of the class.
            leaf = class_receiver.rsplit(".", 1)[-1]
            bare_files_by_language.setdefault(("REFERENCES", leaf, language), set()).add(file_path)
            bare_files_all.setdefault(("REFERENCES", leaf), set()).add(file_path)
        if edge_kind == "CALLS":
            # ``Util.make()`` with ``make`` inherited names no node, so its
            # target went back to ``make``, or on to ``Base.make`` when the
            # graph knows the ancestor. It still shows ``Util`` is in use.
            named = {target}
            if isinstance(claimed, str):
                named.add(claimed)
            if isinstance(through, str):
                named.add(f"{through}.{target.rsplit('.', 1)[-1]}")
            for written_target in named:
                if "::" in written_target:
                    suffix_call_files.setdefault(
                        _ascii_fold(written_target.rsplit("::", 1)[-1]), set(),
                    ).add(file_path)
                # Preserve the old substring heuristic: Widget. also matches
                # MyWidget. (conservative for dead-code deletion suggestions).
                # Every dot can terminate a class name, including a dotted
                # Elixir module. Bound suffixes by candidate name length, so
                # long file paths do not create a quadratic set of irrelevant
                # substrings.
                # The result depends on the target alone, and 153k edges name far fewer
                # distinct targets, so each is folded once.
                if written_target in folded_targets:
                    continue
                folded_targets.add(written_target)
                lowered_target = _ascii_fold(written_target)
                for end, character in enumerate(lowered_target):
                    if character == ".":
                        member_call_names.update(
                            lowered_target[start:end]
                            for start in range(max(0, end - max_class_name_length), end)
                            if lowered_target[start:end] in class_names
                        )
        elif edge_kind == "TESTED_BY":
            tested_files.setdefault(source, set()).add(file_path)

    def _bare_files(name: str, language: str, edge_kind: str = "CALLS") -> set[str]:
        languages = _compatible_edge_languages(language) if language else None
        if languages is None:
            return bare_files_all.get((edge_kind, name), set())
        return set().union(*(
            bare_files_by_language.get((edge_kind, name, lang), set()) for lang in languages
        ))

    # Build set of globally unique names (only one non-test node with that name).
    # For unique names, any bare-name CALLS edge is reliable — no ambiguity.
    name_counts: dict[str, int] = {}
    for row in conn.execute(
        "SELECT name, COUNT(*) FROM nodes "
        "WHERE kind IN ('Function', 'Class') AND is_test = 0 "
        "GROUP BY name"
    ).fetchall():
        name_counts[row[0]] = row[1]

    plausible_pairs: dict[tuple[str, str], bool] = {}

    def _is_plausible_caller(
        edge_file: str, node_file: str, node_name: str = "", same_package: bool = False,
    ) -> bool:
        """A bare-name edge is plausible if it comes from the same file,
        from a file that has an IMPORTS_FROM edge whose target matches
        the node's file path, or the name is globally unique (no ambiguity)."""
        if edge_file == node_file:
            return True
        if (
            same_package
            and edge_file.endswith(".java")
            and node_file.endswith(".java")
            and edge_file.rpartition("/")[0] == node_file.rpartition("/")[0]
        ):
            # Java: two files in one directory share a package, so a class name
            # one writes without an import can only mean the other's class.
            return True
        # Unique names (only one definition) have no ambiguity -- accept all callers.
        if node_name and name_counts.get(node_name, 0) == 1:
            return True
        # Past this point the answer depends only on the two files, never on the name, and a
        # name shared by many definitions asks the same file pair once per definition.
        pair = (edge_file, node_file)
        cached = plausible_pairs.get(pair)
        if cached is None:
            cached = plausible_pairs[pair] = _plausible_by_imports(edge_file, node_file)
        return cached

    def _plausible_by_imports(edge_file: str, node_file: str) -> bool:
        for imp_target in importer_files.get(edge_file, ()):
            # Strip "::name" suffix — workspace-resolved imports may include it
            imp_path = imp_target.split("::")[0] if "::" in imp_target else imp_target
            # __init__.py represents its parent package directory
            if imp_path.endswith("/__init__.py"):
                imp_dir = imp_path[:-12]  # strip "/__init__.py"
                if node_file.startswith(imp_dir + "/"):
                    return True
            if imp_path.startswith(node_file) or node_file.startswith(imp_path + "/"):
                return True
            # 2-hop: edge_file imports X, X re-exports from node_file (barrel files)
            for imp2 in importer_files.get(imp_target, ()):
                imp2_path = imp2.split("::")[0] if "::" in imp2 else imp2
                if imp2_path.endswith("/__init__.py"):
                    imp2_dir = imp2_path[:-12]
                    if node_file.startswith(imp2_dir + "/"):
                        return True
                if imp2_path.startswith(node_file) or node_file.startswith(imp2_path + "/"):
                    return True
            # Package-alias heuristic: monorepo imports like "@scope/pkg-name"
            # contain the directory name of the target package.  Check if the
            # import target string contains a significant directory segment from
            # the node's file path (e.g. "lambda-common" in both the import
            # "@cova-utils/lambda-common" and the path "libraries/lambda-common/...").
            if not imp_target.startswith("/"):
                # imp_target is a package specifier, not a file path
                for seg in _package_segments(node_file):
                    if seg in imp_target:
                        return True
        return False

    class_methods: dict[tuple[str, str], set[str]] = {}
    for method_file, method_parent, method_name in conn.execute(
        "SELECT file_path, parent_name, name FROM nodes "
        "WHERE kind = 'Function' AND language = 'scala' AND parent_name IS NOT NULL"
    ):
        class_methods.setdefault((method_file, method_parent), set()).add(method_name)

    dead: list[dict[str, Any]] = []
    source_cache: dict[str, Optional[list[str]]] = {}
    jsx_regexes: dict[str, re.Pattern[str]] = {}
    value_regexes: dict[str, re.Pattern[str]] = {}
    tooling_entry = _make_tooling_checker(test_root, source_cache)

    for node in candidates:

        # Skip test nodes and anything defined in test files.
        if node.is_test or _in_test_file(node.file_path):
            continue

        if not include_generated and _is_generated(node.file_path):
            continue

        # Skip ambient type declarations (.d.ts) — they describe external APIs.
        if node.file_path.endswith(".d.ts"):
            continue

        # Interfaces and type aliases (stored as Class) inside a
        # ``declare module '...' {}`` / ``declare global {}`` block augment a
        # type declared elsewhere (e.g. MUI theme), so nothing references them.
        if (
            node.kind == "Class"
            and node.language in ("typescript", "tsx")
            and _in_ts_augmentation(node, source_cache)
        ):
            continue

        # A function handed to a JSX attribute (``onClick={handler}``) creates no
        # call edge in graphs built before the parser learned that pattern.
        if (
            node.kind == "Function"
            and node.language in _JSX_LANGUAGES
            and _used_as_jsx_value(node, source_cache, jsx_regexes)
        ):
            continue

        # Next.js file conventions and files run by external tooling (codemods,
        # Playwright global setup, vendored/public assets) have no in-repo caller.
        if tooling_entry(node):
            continue

        # A local function passed by name (``items.map(fn)``) has no call edge.
        if (
            node.kind == "Function"
            and node.language in _JS_TS_LANGUAGES
            and _used_as_value(node, source_cache, value_regexes)
        ):
            continue

        # Skip dunder methods -- invoked by runtime, never have explicit callers.
        if node.name.startswith("__") and node.name.endswith("__"):
            continue

        # Skip JS/TS/Java constructors -- invoked via `new ClassName()`, which
        # creates a CALLS edge to the class, not to `constructor`.
        if node.name == "constructor" and node.parent_name:
            continue

        # Skip mock/stub variables in test files -- these are test helpers
        # referenced via variable assignment, not function calls.
        if node.is_test or _in_test_file(node.file_path):
            if _MOCK_NAME_RE.search(node.name):
                continue

        if node.extra.get("verilog_kind"):
            continue

        # A Step Functions state machine and its states run when the service
        # executes them, so no CALLS edge reaches one: it is not dead code.
        if node.language == "asl":
            continue

        # A Dockerfile build stage (``stage:0``, ``stage:builder``) is a Class
        # node, but the builder runs it, not a call: nothing "uses" it in the
        # CALLS sense, so it is never dead code. (CI jobs are not modelled as
        # nodes, so they need no exclusion here.)
        if node.language == "dockerfile" or node.extra.get("dockerfile_type"):
            continue

        # The XSLT processor picks a template with a match from the input
        # document, named or not, so nothing calling it says nothing about
        # whether it runs.
        if node.extra.get("xslt_kind") in ("match_template", "named_template") and (
            node.extra.get("match")
        ):
            continue

        # A TS abstract signature is a contract with no body, reached through
        # its implementations, so it cannot be dead on its own (like Python's
        # @abstractmethod, handled below).
        if node.extra.get("abstract"):
            continue

        # Terraform applies a root-module resource, module call, output and
        # provider; nothing references them, so "unreferenced" says nothing.
        # Variables and locals stay: an unused one really is dead.
        if node.extra.get("hcl_type") in _HCL_APPLIED_TYPES:
            continue

        # Scala: ``main`` in an object, and an object that has one or extends
        # ``App``, is a ``spark-submit --class`` / JVM entry point.
        if _is_scala_entry_point(node, base_targets, class_methods):
            continue

        # Scala: a ``case object`` that extends a type is one value of an enumeration,
        # used by its bare name (``Strategy.PreferX``), which leaves no edge. One with
        # no parent type stays a candidate.
        if node.extra.get("scala_kind") == "case_object" and node.extra.get("scala_parents"):
            continue

        # Re-exported from a package ``__init__.py`` or a ``export ... from``.
        if not node.parent_name and _is_reexported(node, reexported_names):
            continue

        # Named by an inline handler string (``onclick="fn(...)"``).
        if (
            node.kind == "Function"
            and not node.parent_name
            and node.language in _HANDLER_LANGUAGES
            and node.name in inline_handler_names
        ):
            continue

        # Skip entry points (by name pattern or decorator, not just "uncalled").
        if _is_entry_point(node):
            continue

        # Generated parser code (ANTLR) and Ember convention-resolved files.
        ember_key = (node.file_path, node.language, node.name)
        ember_hit = ember_memo.get(ember_key)
        if ember_hit is None:
            ember_hit = ember_memo[ember_key] = bool(
                ember_wired(node.file_path, node.language, node.name)
            )
        if _is_antlr_generated(node.file_path, antlr_cache) or ember_hit:
            continue

        # A CommonJS default export is what a ``require`` of the file receives, and
        # nothing calls it by that name, so a file that other files import keeps it.
        if _is_imported_commonjs_default_export(node, incoming_kinds):
            continue

        # Java constructors, Spring-wired classes, bound setters and record accessors.
        if java_wiring.skips(node):
            continue

        # Members of a Spring advice class or a picocli @Command class are reached
        # through the framework, and a table created by a migration is never "called".
        if _is_framework_managed_member(node, managed_classes) or _is_migration_table(node):
            continue

        # A @FeignClient interface is instantiated by Spring and reached through
        # injection, never through a direct reference to the interface itself.
        if node.extra.get("spring_feign_client"):
            continue

        # Check for callers (CALLS), test refs (TESTED_BY), importers (IMPORTS_FROM),
        # and value references (REFERENCES -- function-as-value in maps, arrays, etc.).

        # Skip classes referenced in type annotations (Pydantic schemas, etc.).
        if node.kind == "Class" and node.name in type_ref_names:
            continue

        # Skip Angular/NestJS decorated classes -- they are framework-managed
        # and instantiated by the DI container, not direct CALLS edges.
        if node.kind == "Class" and _has_framework_decorator(node):
            continue

        # Skip classes (and their methods) inheriting from known framework bases.
        _is_framework_class = False
        _check_qn = node.qualified_name if node.kind == "Class" else (
            node.qualified_name.rsplit(".", 1)[0] if node.parent_name else None
        )
        if _check_qn:
            base_names = {
                target.rsplit("::", 1)[-1]
                for target in base_targets.get(_check_qn, ())
            }
            if base_names & _FRAMEWORK_BASE_CLASSES:
                _is_framework_class = True
        if node.kind == "Class":
            if _is_framework_class:
                continue
            # Fallback: CDK class name suffixes (no INHERITS edge for external bases)
            if any(node.name.endswith(s) for s in _CDK_CLASS_SUFFIXES):
                continue
        if node.kind == "Function" and _is_framework_class:
            continue
        # Also skip methods whose parent class name matches CDK suffixes
        # (fallback for external base classes without INHERITS edges).
        if (
            node.kind == "Function"
            and node.parent_name
            and any(node.parent_name.endswith(s) for s in _CDK_CLASS_SUFFIXES)
        ):
            continue

        # Skip decorated functions/classes that are invoked implicitly rather
        # than via explicit CALLS edges.
        decorators = node.extra.get("decorators", ())
        if isinstance(decorators, (list, tuple)) and decorators:
            if node.kind in ("Function", "Test"):
                # @property -- invoked via attribute access
                # @abstractmethod -- polymorphic dispatch, never called directly
                # @classmethod/@staticmethod -- called via Class.method()
                if any(
                    d in ("property", "abstractmethod", "classmethod", "staticmethod")
                    or d.endswith(".abstractmethod")
                    # Angular @HostListener -- method called by framework event system
                    or d.startswith("HostListener")
                    for d in decorators
                ):
                    continue
            if node.kind == "Class":
                # @dataclass classes are instantiated as types, not via CALLS
                if any("dataclass" in d for d in decorators):
                    continue

        # Skip methods that override an @abstractmethod in a base class --
        # they are called polymorphically via the base class reference.
        if node.kind == "Function" and node.parent_name:
            parent_qn = node.qualified_name.rsplit(".", 1)[0]
            base_class_names = list(base_targets.get(parent_qn, ()))
            for base_name in base_class_names:
                # Try fully-qualified base first, then bare name match
                base_method_qn = f"{base_name}.{node.name}"
                base_nodes = store.get_node(base_method_qn)
                if base_nodes is None:
                    # Base class may be bare name -- search in same file
                    base_method_qn2 = (
                        node.file_path + "::" + base_name + "." + node.name
                    )
                    base_nodes = store.get_node(base_method_qn2)
                if base_nodes is not None:
                    base_decos = base_nodes.extra.get("decorators", ())
                    if isinstance(base_decos, (list, tuple)) and any(
                        "abstractmethod" in d for d in base_decos
                    ):
                        break
            else:
                base_name = None  # no abstract override found
            if base_name is not None:
                continue

        incoming = set(incoming_kinds.get(node.qualified_name, ()))
        # Also check class-qualified edges (e.g. "ClassName::method") which
        # lack the file-path prefix used in node.qualified_name.
        if "CALLS" not in incoming and node.parent_name:
            class_qn = f"{node.parent_name}::{node.name}"
            incoming.update(incoming_kinds.get(class_qn, ()))
        # Also check bare-name and partially-qualified edges.
        # CALLS targets may be bare ("funcName"), class-qualified
        # ("Class::method"), or workspace-qualified ("pkg/dir::funcName").
        if "CALLS" not in incoming:
            bare_files = _bare_files(node.name, node.language or "")
            suffix_files = suffix_call_files.get(_ascii_fold(node.name), set())
            if any(_is_plausible_caller(file, node.file_path, node.name)
                   for file in bare_files | suffix_files):
                incoming.add("CALLS")
        # TESTED_BY edges are stored as source=production, target=test by the
        # parser, so a tested production node is the *source* of its TESTED_BY
        # edge -- look outgoing, not incoming. See: #515
        outgoing_tb = bool(tested_files.get(node.qualified_name))
        if not outgoing_tb and node.parent_name:
            # Class-qualified source (e.g. "ClassName::method") which lacks the
            # file-path prefix used in node.qualified_name.
            class_qn = f"{node.parent_name}::{node.name}"
            outgoing_tb = bool(tested_files.get(class_qn))
        if not outgoing_tb:
            # Bare-name source fallback: unresolved TESTED_BY edges may store the
            # production function by its plain name (e.g. "authenticate").
            outgoing_tb = any(
                _is_plausible_caller(file, node.file_path, node.name)
                for file in tested_files.get(node.name, ())
            )
        # Check INHERITS -- classes with subclasses are not dead.
        if node.kind == "Class" and "INHERITS" not in incoming:
            if ("INHERITS" in incoming_kinds.get(node.name, ())
                    and _bare_files(node.name, node.language or "", "INHERITS")):
                incoming.add("INHERITS")
        if node.kind == "Class" and "REFERENCES" not in incoming and any(
            _is_plausible_caller(file, node.file_path, node.name, same_package=True)
            for file in _bare_files(node.name, node.language or "", "REFERENCES")
        ):
            incoming.add("REFERENCES")
        has_callers = "CALLS" in incoming
        has_test_refs = bool(outgoing_tb)
        has_importers = "IMPORTS_FROM" in incoming
        has_references = "REFERENCES" in incoming
        has_subclasses = "INHERITS" in incoming

        # For classes with no direct references, check if any member has callers.
        no_refs = not (
            has_callers or has_test_refs or has_importers
            or has_references or has_subclasses
        )
        if node.kind == "Class" and no_refs:
            if _ascii_fold(node.name) in member_call_names:
                has_callers = True

        if not (
            has_callers or has_test_refs or has_importers
            or has_references or has_subclasses
        ):
            # Check if this is a method override where the base class method
            # has callers (polymorphic dispatch: callers of Base.method()
            # implicitly call SubClass.method() at runtime).
            if node.kind == "Function" and node.parent_name and not has_callers:
                method_suffix = "." + node.name
                if node.qualified_name.endswith(method_suffix):
                    class_qn = node.qualified_name[: -len(method_suffix)]
                    for base_name in class_bases.get(class_qn, []):
                        base_parents = [base_name]
                        if node.language == "csharp":
                            # C# parent names carry the namespace while the
                            # INHERITS target keeps its source spelling, so
                            # ``ISink`` names ``Lib.ISink`` (#964).
                            if csharp_member_scopes is None:
                                csharp_member_scopes = _csharp_member_scopes(conn)
                            base_parents += [
                                scope for scope in csharp_member_scopes.get(
                                    base_name.rpartition(".")[2], (),
                                )
                                if scope != base_name and scope.endswith("." + base_name)
                            ]
                        rows = [
                            row for parent in base_parents
                            for row in conn.execute(
                                "SELECT n.qualified_name FROM nodes n "
                                "WHERE n.parent_name = ? AND n.name = ? "
                                "AND n.kind IN ('Function', 'Test')",
                                (parent, node.name),
                            ).fetchall()
                        ]
                        for (base_method_qn,) in rows:
                            if "CALLS" in incoming_kinds.get(base_method_qn, ()):
                                has_callers = True
                                break
                        if has_callers:
                            break

            # The reverse: a method declared on a base class or interface is reached
            # through an inheritor's override, so callers of ``Sub.method()`` keep
            # ``Base.method()`` alive.
            if node.kind == "Function" and node.parent_name and not has_callers:
                if subtype_index is None:
                    subtype_index = _SubtypeIndex(conn, base_targets)
                has_callers = any(
                    "CALLS" in incoming_kinds.get(f"{subtype_qn}.{node.name}", ())
                    for subtype_qn in subtype_index.subtypes_of(node)
                )

            if not has_callers:
                if root:
                    try:
                        rel = str(Path(node.file_path).relative_to(root))
                    except ValueError:
                        rel = node.file_path
                else:
                    rel = node.file_path
                dead_row = {
                    "name": _sanitize_name(node.name),
                    "qualified_name": _sanitize_name(node.qualified_name),
                    "kind": node.kind,
                    "file": node.file_path,
                    "file_path": node.file_path,
                    "relative_path": rel,
                    "line": node.line_start,
                    "language": node.language,
                    "test_support": is_test_support_path(rel),
                }
                # ``ServiceLoader`` reads the class name from a resource file, which
                # leaves no edge: name the file so the row says where it is registered.
                provider_file = service_providers.registered_in(node)
                if provider_file:
                    dead_row["service_provider_file"] = (
                        _repo_relative(provider_file, test_root) or provider_file
                    )
                dead.append(dead_row)

    if source_reads is not None:
        source_reads.update(service_providers.reads)
        source_reads.update(source_cache)
        source_reads.update(antlr_cache)
        if test_root is not None:
            root_path = Path(test_root)
            source_reads.update(
                str(root_path / name)
                for name in (
                    *_NEXT_CONFIG_NAMES, "ember-cli-build.js",
                    "app/router.js", "app/router.ts",
                )
            )
    logger.info("find_dead_code: found %d dead symbols", len(dead))
    return dead


def source_signature(paths: Any) -> tuple[tuple[str, Optional[int], Optional[int]], ...]:
    """``(path, mtime_ns, size)`` for each path, ``None`` fields when it cannot be read.

    Two equal signatures mean the files ``find_dead_code`` read are unchanged.
    """
    out: list[tuple[str, Optional[int], Optional[int]]] = []
    for path in sorted(paths):
        try:
            st = Path(path).stat()
            out.append((path, st.st_mtime_ns, st.st_size))
        except OSError:
            out.append((path, None, None))
    return tuple(out)


# ---------------------------------------------------------------------------
# 3. suggest_refactorings
# ---------------------------------------------------------------------------


def suggest_refactorings(store: GraphStore) -> list[dict[str, Any]]:
    """Produce community-driven refactoring suggestions.

    Currently two categories:
    - **move**: Functions in Community A only called by Community B.
    - **remove**: Dead code (no callers, tests, or importers and not entry points).

    Returns:
        List of suggestion dicts with type, description, symbols, rationale.
    """
    suggestions: list[dict[str, Any]] = []

    # --- Dead code suggestions ---
    dead = find_dead_code(store)
    for d in dead:
        suggestions.append({
            "type": "remove",
            "description": f"Remove unused {d['kind'].lower()} '{d['name']}'",
            "symbols": [d["qualified_name"]],
            "rationale": "No callers, no test references, no importers, not an entry point.",
        })

    # --- Cross-community move suggestions ---
    # Only attempt if communities table exists and has data.
    community_rows = store.get_communities_list()

    if community_rows:
        # Build node -> community_id mapping.
        node_community: dict[str, int] = {}
        for crow in community_rows:
            cid = crow["id"]
            member_qns = store.get_community_member_qns(cid)
            for qn in member_qns:
                node_community[qn] = cid

        community_names: dict[int, str] = {
            r["id"]: r["name"] for r in community_rows
        }

        # Check functions called only by members of a different community.
        all_funcs = [
            node for node in store.get_nodes_by_kind(["Function"])
            if not node.extra.get("verilog_kind")
        ]

        for fnode in all_funcs:
            f_community = node_community.get(fnode.qualified_name)
            if f_community is None:
                continue

            incoming_calls = [
                e for e in store.get_edges_by_target(fnode.qualified_name)
                if e.kind == "CALLS"
            ]
            if not incoming_calls:
                continue

            caller_communities = set()
            for edge in incoming_calls:
                c_community = node_community.get(edge.source_qualified)
                if c_community is not None:
                    caller_communities.add(c_community)

            # If ALL callers are from a single *different* community, suggest move.
            if len(caller_communities) == 1:
                target_community = next(iter(caller_communities))
                if target_community != f_community:
                    src_name = community_names.get(f_community, f"community-{f_community}")
                    tgt_name = community_names.get(
                        target_community, f"community-{target_community}"
                    )
                    suggestions.append({
                        "type": "move",
                        "description": (
                            f"Move '{_sanitize_name(fnode.name)}' from "
                            f"'{src_name}' to '{tgt_name}'"
                        ),
                        "symbols": [_sanitize_name(fnode.qualified_name)],
                        "rationale": (
                            f"Function is in community '{src_name}' but only "
                            f"called by members of community '{tgt_name}'."
                        ),
                    })

    logger.info("suggest_refactorings: produced %d suggestions", len(suggestions))
    return suggestions


# ---------------------------------------------------------------------------
# 4. apply_refactor
# ---------------------------------------------------------------------------


def _apply_file_edits(
    text: str, file_edits: list[dict[str, Any]],
) -> tuple[str, int, int]:
    """Apply one file's rename edits; return ``(new_text, applied, skipped)``.

    An edit with a ``column`` replaces the old name at exactly that place and
    is skipped if the file no longer has it there. An edit without one (a
    preview of a file that could not be read) takes the first whole-word
    match on its line that no other edit claimed. Nothing is ever replaced
    outside the edit's own line, and never inside a longer identifier.
    Every edit is located against the original text and the replacements
    are made right to left, so edits on one line cannot shift each other.
    """
    lines = text.split("\n")
    claimed: dict[tuple[int, int], tuple[str, str]] = {}
    applied = skipped = 0
    ordered = sorted(file_edits, key=lambda e: e.get("column") is None)
    for edit in ordered:
        old_text = str(edit.get("old", ""))
        new_text = str(edit.get("new", ""))
        index = int(edit.get("line") or 0) - 1
        if not old_text or not 0 <= index < len(lines):
            skipped += 1
            continue
        line = lines[index]
        word = _ident_pattern(old_text)
        column = edit.get("column")
        start: Optional[int] = None
        if column is not None:
            candidate = int(column) - 1
            match = word.match(line, candidate) if candidate >= 0 else None
            # ``match`` anchors the start; the lookbehind still sees the
            # character before it, so a longer identifier cannot match.
            if match is not None and match.start() == candidate:
                start = candidate
        else:
            start = next(
                (m.start() for m in word.finditer(line) if (index, m.start()) not in claimed),
                None,
            )
        if start is None:
            skipped += 1
            continue
        if (index, start) in claimed:
            continue  # the same place twice: one replacement
        claimed[(index, start)] = (old_text, new_text)
        applied += 1

    by_line: dict[int, list[tuple[int, str, str]]] = {}
    for (index, start), (old_text, new_text) in claimed.items():
        by_line.setdefault(index, []).append((start, old_text, new_text))
    for index, replacements in by_line.items():
        line = lines[index]
        for start, old_text, new_text in sorted(replacements, reverse=True):
            line = line[:start] + new_text + line[start + len(old_text):]
        lines[index] = line
    return "\n".join(lines), applied, skipped


def apply_refactor(
    refactor_id: str,
    repo_root: Path,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Apply a previously previewed refactoring to source files.

    Validates the refactor_id, checks expiry, ensures all edit paths are
    within the repo root, then performs exact string replacements on the
    target files.

    Args:
        refactor_id: ID from a prior ``rename_preview`` call.
        repo_root: Validated repository root path.
        dry_run: If True, compute the would-be changes and return a
            unified-diff representation per affected file, but do NOT
            write anything to disk. The ``refactor_id`` is preserved so
            the same preview can be committed afterwards via a second
            call without ``dry_run``. See: #176

    Returns:
        Status dict with applied count and modified files. When
        ``dry_run=True`` the dict additionally contains:

        - ``dry_run``: ``True``
        - ``would_modify``: list of file paths that would be changed
        - ``diffs``: map of file path → unified diff string showing the
          proposed change
    """
    repo_root = repo_root.resolve()

    with _refactor_lock:
        _cleanup_expired()
        preview = _pending_refactors.get(refactor_id)

    if preview is None:
        logger.warning("apply_refactor: unknown or expired refactor_id %s", refactor_id)
        return {"status": "error", "error": f"Refactor '{refactor_id}' not found or expired."}

    # Check expiry explicitly.
    age = time.time() - preview["created_at"]
    if age > REFACTOR_EXPIRY_SECONDS:
        with _refactor_lock:
            _pending_refactors.pop(refactor_id, None)
        logger.warning("apply_refactor: refactor %s expired (%.0fs old)", refactor_id, age)
        return {"status": "error", "error": f"Refactor '{refactor_id}' has expired."}

    edits = preview.get("edits", [])
    if not edits:
        if dry_run:
            return {
                "status": "ok", "dry_run": True, "applied": 0,
                "files_modified": [], "edits_applied": 0,
                "would_modify": [], "diffs": {},
            }
        return {"status": "ok", "applied": 0, "files_modified": [], "edits_applied": 0}

    # --- Path traversal validation ---
    from .incremental import path_within_repo

    with _refactor_lock:
        followed = _followed_edit_files.get(refactor_id, frozenset())
    for edit in edits:
        edit_path = Path(edit["file"]).resolve()
        try:
            edit_path.relative_to(repo_root)
        except ValueError:
            # A file behind a followed symlinked folder is edited through its
            # in-repo path; nothing else outside the repository is.
            if followed and path_within_repo(repo_root, edit["file"], followed):
                continue
            logger.error(
                "apply_refactor: path traversal blocked for %s (repo_root=%s)",
                edit_path, repo_root,
            )
            return {
                "status": "error",
                "error": f"Edit path '{edit['file']}' is outside repo root.",
            }

    # --- Compute new content for every edit (shared by dry-run and write paths) ---
    # Group edits by file so multiple edits to the same file apply
    # sequentially against the updated content rather than stomping each
    # other. Dry-run and write modes then share this computation.
    from collections import defaultdict
    edits_by_file: dict[str, list[dict]] = defaultdict(list)
    for edit in edits:
        edits_by_file[edit["file"]].append(edit)

    # file -> (old_content, new_content, edit_count, had_bom)
    planned: dict[str, tuple[str, str, int, bool]] = {}
    edits_skipped = 0
    for file_str, file_edits in edits_by_file.items():
        file_path = Path(file_str)
        if not file_path.is_file():
            logger.warning("apply_refactor: file not found: %s", file_path)
            edits_skipped += len(file_edits)
            continue
        try:
            decoded = _decode_source(file_path.read_bytes())
        except OSError as exc:
            logger.warning("apply_refactor: could not read %s: %s", file_path, exc)
            edits_skipped += len(file_edits)
            continue
        if decoded is None:
            # Rewriting a file that is not UTF-8 would replace every byte
            # that failed to decode, so it is left untouched.
            logger.warning("apply_refactor: %s is not UTF-8; not rewritten", file_path)
            edits_skipped += len(file_edits)
            continue
        original, had_bom = decoded
        content, applied, skipped = _apply_file_edits(original, file_edits)
        edits_skipped += skipped
        if skipped:
            logger.warning(
                "apply_refactor: %d edit(s) in %s no longer match the file",
                skipped, file_path,
            )
        if applied > 0:
            planned[file_str] = (original, content, applied, had_bom)

    # --- Dry-run path: return diffs, no writes ---
    if dry_run:
        import difflib
        diffs: dict[str, str] = {}
        for file_str, (original, new_content, _count, _bom) in planned.items():
            diff_lines = list(difflib.unified_diff(
                original.splitlines(keepends=True),
                new_content.splitlines(keepends=True),
                fromfile=f"a/{file_str}",
                tofile=f"b/{file_str}",
                n=3,
            ))
            diffs[file_str] = "".join(diff_lines)
        total_edits = sum(count for _o, _n, count, _b in planned.values())
        result = {
            "status": "ok",
            "dry_run": True,
            "applied": 0,
            "edits_applied": total_edits,
            "would_modify": sorted(planned.keys()),
            "files_modified": [],
            "diffs": diffs,
        }
        if edits_skipped:
            result["edits_skipped"] = edits_skipped
        logger.info(
            "apply_refactor: dry-run %s — %d edits would be applied to %d files",
            refactor_id, total_edits, len(planned),
        )
        # Do NOT pop the pending refactor — let the user commit via a
        # second call with dry_run=False.
        return result

    # --- Real-write path: write the pre-computed new content ---
    files_modified: set[str] = set()
    edits_applied = 0
    for file_str, (_original, new_content, count, had_bom) in planned.items():
        file_path = Path(file_str)
        try:
            # Bytes, not text mode: text mode would turn CRLF into LF.
            prefix = "\ufeff" if had_bom else ""
            file_path.write_bytes((prefix + new_content).encode("utf-8"))
            edits_applied += count
            files_modified.add(str(file_path))
            logger.info("apply_refactor: applied %d edit(s) to %s", count, file_path)
        except OSError as exc:
            logger.error("apply_refactor: could not write %s: %s", file_path, exc)

    # Remove from pending after successful application.
    with _refactor_lock:
        _pending_refactors.pop(refactor_id, None)

    result = {
        "status": "ok",
        "applied": edits_applied,
        "files_modified": sorted(files_modified),
        "edits_applied": edits_applied,
    }
    if edits_skipped:
        result["edits_skipped"] = edits_skipped
    logger.info("apply_refactor: completed %s — %d edits applied", refactor_id, edits_applied)
    return result


# ---------------------------------------------------------------------------
# dead_code reply helpers (query-only, additive)
# ---------------------------------------------------------------------------

DEAD_CODE_CONFIDENCE = (
    "Graph-only check: it cannot see Spring Data fragment classes (XImpl) extended by a "
    "repository interface, META-INF/services entries, entity names used only in HQL/JPQL "
    "strings, or reflection. Confirm those before deleting."
)

#: Returned as ``confidence_sql`` when the list holds SQL tables, views or routines.
DEAD_CODE_SQL_CONFIDENCE = (
    "SQL tables and routines are not linked to the code that uses them; search the code "
    "for the name before treating one as unused."
)


#: Closed set of ``reason`` values on a dead-code row.
DEAD_CODE_REASONS = (
    "no_callers",
    "test_support_code",
    "interface_method_declaration_check_implementation",
    "sql_routine",
    "decorated_function_check_registration",
    "nested_function_check_value_use",
    "prototype_method_check_instance_dispatch",
    "bean_accessor_check_reflection",
    "subclass_method_check_base_dispatch",
    "service_loader_provider_check_meta_inf",
    "jpa_entity_check_query_strings",
    "spring_data_impl_check_repository_interface",
    "sql_object_check_code_usage",
)

#: The reasons a SQL row can carry. No edge joins application code to a SQL object, so
#: "no callers" says nothing about whether one is used.
DEAD_CODE_SQL_REASONS = frozenset({"sql_routine", "sql_object_check_code_usage"})

#: The ``counts_by_kind_group`` keys that hold SQL rows.
DEAD_CODE_SQL_KIND_GROUPS = frozenset({"sql_routine", "sql_table"})

#: The suffix Spring Data looks for to find a repository's hand-written implementation.
_SPRING_DATA_IMPL_SUFFIX = "Impl"

#: ``get``/``is``/``set`` followed by an upper-case letter: a JavaBean accessor name.
_BEAN_ACCESSOR_RE = re.compile(r"^(?:get|is|set)[A-Z]\w*$")
#: The most lines a method may span and still count as a plain accessor.
_BEAN_ACCESSOR_MAX_LINES = 5


def is_sql_dead_code_row(row: dict[str, Any]) -> bool:
    """True for a row whose symbol a SQL file defines (table, view or routine)."""
    return str(row.get("language") or "").lower() == "sql"


def dead_code_kind_group(row: dict[str, Any]) -> str:
    """``sql_routine`` for a SQL function/procedure/trigger, ``sql_table`` for a SQL table
    or view, else the lowercase kind."""
    kind = str(row.get("kind") or "")
    if is_sql_dead_code_row(row):
        if kind == "Function":
            return "sql_routine"
        if kind == "Class":
            return "sql_table"
    return kind.lower() or "unknown"


def _is_bean_accessor(node: GraphNode) -> bool:
    """A Java method named ``getX``/``isX``/``setX`` with a bean-shaped signature and size.

    Getters take no parameter, setters exactly one, and the body is a few lines. Jackson,
    Spring data binding, JPA and Geode call these by reflection, so the graph sees no caller.
    """
    if node.language != "java" or not node.parent_name:
        return False
    if not _BEAN_ACCESSOR_RE.match(node.name):
        return False
    if (node.line_end or 0) - (node.line_start or 0) + 1 > _BEAN_ACCESSOR_MAX_LINES:
        return False
    params = (node.params or "").strip()
    inner = params[1:-1].strip() if params.startswith("(") and params.endswith(")") else None
    if inner is None:
        return False
    count = 0 if not inner else inner.count(",") + 1
    return count == (1 if node.name.startswith("set") else 0)


def _enclosing_function(store: GraphStore, node: GraphNode, spans: dict[str, list[Any]]) -> bool:
    """True if another Function node of the same file spans *node* (a local ``def``)."""
    if node.file_path not in spans:
        spans[node.file_path] = [
            (n.qualified_name, n.line_start or 0, n.line_end or 0)
            for n in store.get_nodes_by_file(node.file_path)
            if n.kind == "Function"
        ]
    start, end = node.line_start or 0, node.line_end or 0
    return any(
        qn != node.qualified_name and s <= start and e >= end and (s, e) != (start, end)
        for qn, s, e in spans[node.file_path]
    )


def _dead_code_node_reason(
    store: GraphStore,
    row: dict[str, Any],
    spans: dict[str, list[Any]],
    base_cache: dict[str, bool],
) -> Optional[str]:
    """Reason for a row left at ``no_callers``, read from its node and edges, or ``None``."""
    if row.get("kind") != "Function":
        return None
    node = store.get_node(str(row.get("qualified_name") or ""))
    if node is None:
        return None
    decorators = node.extra.get("decorators")
    if decorators:
        return "decorated_function_check_registration"
    if ".prototype." in node.name:
        return "prototype_method_check_instance_dispatch"
    if not node.parent_name and _enclosing_function(store, node, spans):
        return "nested_function_check_value_use"
    if _is_bean_accessor(node):
        return "bean_accessor_check_reflection"
    if node.parent_name:
        parent_qn = f"{node.file_path}::{node.parent_name}"
        if parent_qn not in base_cache:
            base_cache[parent_qn] = any(
                e.kind in ("IMPLEMENTS", "INHERITS") for e in store.get_edges_by_source(parent_qn)
            )
        if base_cache[parent_qn]:
            return "subclass_method_check_base_dispatch"
    return None


def _dead_code_class_reason(store: GraphStore, row: dict[str, Any]) -> Optional[str]:
    """Reason for a Java class row left at ``no_callers`` that a framework reaches by name."""
    if row.get("kind") != "Class" or row.get("language") != "java":
        return None
    if row.get("service_provider_file"):
        return "service_loader_provider_check_meta_inf"
    node = store.get_node(str(row.get("qualified_name") or ""))
    if node is None:
        return None
    decorators = node.extra.get("decorators")
    if isinstance(decorators, (list, tuple)) and any(
        isinstance(d, str) and d.split("(", 1)[0].rsplit(".", 1)[-1] == "Entity"
        for d in decorators
    ):
        return "jpa_entity_check_query_strings"
    name = node.name
    if (
        not node.parent_name
        and name.endswith(_SPRING_DATA_IMPL_SUFFIX)
        and len(name) > len(_SPRING_DATA_IMPL_SUFFIX)
    ):
        directory = node.file_path.rpartition("/")[0]
        for other in store.get_nodes_by_name(name[: -len(_SPRING_DATA_IMPL_SUFFIX)]):
            if (
                other.kind == "Class"
                and other.language == "java"
                and other.extra.get("java_kind") == "interface"
                and other.file_path.rpartition("/")[0] == directory
            ):
                return "spring_data_impl_check_repository_interface"
    return None


def dead_code_reasons(store: GraphStore, rows: list[dict[str, Any]]) -> list[str]:
    """Return a short reason per dead-code row, from :data:`DEAD_CODE_REASONS`.

    ``sql_routine``: a SQL routine, which application code rarely calls by name.
    ``sql_object_check_code_usage``: a SQL table or view. Nothing in the graph joins
    application code to a SQL object, so the row means "search the code for the name",
    not "unused".
    ``interface_method_declaration_check_implementation``: a method whose parent type
    has implementors/subtypes, so the declaration may be reached through an
    implementation. ``test_support_code``: the symbol sits in a test helper path.
    Five more reasons mark a row that is probably still in use although the graph sees no
    caller; each stays in the list under its own name: ``decorated_function_check_registration``
    (a decorator may register it), ``nested_function_check_value_use`` (a local function,
    usually passed or returned by name), ``prototype_method_check_instance_dispatch``
    (a JavaScript ``X.prototype.m``, called through an instance),
    ``bean_accessor_check_reflection`` (a short Java getter or setter) and
    ``subclass_method_check_base_dispatch`` (a method of a class that extends or implements
    another type, so a call through the base type reaches it).
    Three reasons mark a Java class that a framework finds by name:
    ``service_loader_provider_check_meta_inf`` (named in a ``META-INF/services`` file, which
    the row gives as ``service_provider_file``), ``jpa_entity_check_query_strings`` (an
    ``@Entity``, which HQL/JPQL strings and mappings name; one no query names is unused) and
    ``spring_data_impl_check_repository_interface`` (``XImpl`` beside an interface ``X``:
    Spring Data wires it into the repository).
    ``no_callers`` is the general case. Best effort: any lookup failure falls back to
    ``no_callers``.
    """
    reasons: list[str] = []
    parent_cache: dict[str, bool] = {}
    spans: dict[str, list[Any]] = {}
    base_cache: dict[str, bool] = {}
    for row in rows:
        reason = "no_callers"
        try:
            qn = str(row.get("qualified_name") or "")
            group = dead_code_kind_group(row)
            if group == "sql_routine":
                reason = "sql_routine"
            elif group == "sql_table":
                reason = "sql_object_check_code_usage"
            elif row.get("kind") == "Function" and "." in qn.split("::", 1)[-1]:
                file_part, _, scoped = qn.partition("::")
                parent_qn = f"{file_part}::{scoped.rsplit('.', 1)[0]}"
                if parent_qn not in parent_cache:
                    parent_cache[parent_qn] = any(
                        e.kind in ("IMPLEMENTS", "INHERITS")
                        for e in store.get_edges_by_target(parent_qn)
                    )
                if parent_cache[parent_qn]:
                    reason = "interface_method_declaration_check_implementation"
            if reason == "no_callers" and row.get("test_support"):
                reason = "test_support_code"
            if reason == "no_callers":
                reason = (
                    _dead_code_node_reason(store, row, spans, base_cache)
                    or _dead_code_class_reason(store, row)
                    or reason
                )
        except Exception:  # best effort only
            reason = "no_callers"
        reasons.append(reason)
    return reasons


def annotate_dead_code(store: GraphStore, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copies of *rows*, in the same order, each with its ``reason``.

    The input rows are not changed (they are shared through the snapshot cache).
    """
    return [
        {**row, "reason": reason}
        for row, reason in zip(rows, dead_code_reasons(store, rows))
    ]
