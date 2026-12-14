from __future__ import annotations

import ast
from functools import wraps
import os
import threading
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


GENERIC_SOURCE_SUFFIXES = frozenset({
    ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx",
    ".rs", ".go", ".java", ".cs", ".c", ".h", ".cc",
    ".cpp", ".cxx", ".hpp", ".hxx", ".verse",
})
SUPPORTED_SOURCE_SUFFIXES = GENERIC_SOURCE_SUFFIXES | {".py"}


@dataclass(frozen=True)
class CodeSymbol:
    name: str
    qualified_name: str
    kind: str
    file_path: str
    line: int


@dataclass(frozen=True)
class CodeImport:
    module: str
    imported_names: tuple[str, ...]
    file_path: str
    line: int


@dataclass(frozen=True)
class CodeReference:
    name: str
    file_path: str
    line: int
    enclosing_symbol: str | None = None
    is_call: bool = False


class CodeIntelligenceProvider(Protocol):
    """Provider-independent repository code-intelligence contract."""

    def search_symbols(self, query: str) -> tuple[CodeSymbol, ...]: ...
    def find_references(self, name: str) -> tuple[CodeReference, ...]: ...
    def get_imports(self, file_path: str) -> tuple[CodeImport, ...]: ...
    def get_callers(self, name: str) -> tuple[CodeReference, ...]: ...


class _PythonVisitor(ast.NodeVisitor):
    def __init__(self, relative_path: str) -> None:
        self.relative_path = relative_path
        self.symbols: list[CodeSymbol] = []
        self.imports: list[CodeImport] = []
        self.references: list[CodeReference] = []
        self.scope: list[str] = []

    @property
    def qualified_scope(self) -> str:
        return ".".join(self.scope)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        qualified = ".".join((*self.scope, node.name))
        self.symbols.append(
            CodeSymbol(node.name, qualified, "class", self.relative_path, node.lineno)
        )
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node, "function")

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node, "async_function")

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef, kind: str) -> None:
        qualified = ".".join((*self.scope, node.name))
        self.symbols.append(
            CodeSymbol(node.name, qualified, kind, self.relative_path, node.lineno)
        )
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_Import(self, node: ast.Import) -> None:
        self.imports.append(
            CodeImport(
                module=", ".join(alias.name for alias in node.names),
                imported_names=tuple(alias.asname or alias.name for alias in node.names),
                file_path=self.relative_path,
                line=node.lineno,
            )
        )

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = "." * node.level + (node.module or "")
        self.imports.append(
            CodeImport(
                module=module,
                imported_names=tuple(
                    alias.asname or alias.name for alias in node.names
                ),
                file_path=self.relative_path,
                line=node.lineno,
            )
        )

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name):
            name = node.func.id
        elif isinstance(node.func, ast.Attribute):
            name = node.func.attr
        else:
            name = None

        if name:
            self.references.append(
                CodeReference(
                    name=name,
                    file_path=self.relative_path,
                    line=node.lineno,
                    enclosing_symbol=self.qualified_scope or None,
                    is_call=True,
                )
            )
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        self.references.append(
            CodeReference(
                name=node.id,
                file_path=self.relative_path,
                line=node.lineno,
                enclosing_symbol=self.qualified_scope or None,
            )
        )



def _synchronized_context_method(method):
    """Serialize access to mutable context-engine state."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper

class LocalCodeIntelligence:
    """Bounded local provider. Initial semantic indexing supports Python."""

    def __init__(
        self,
        source_root: str | Path,
        *,
        max_files: int = 5000,
        max_file_bytes: int = 256 * 1024,
    ) -> None:
        self.root = Path(source_root).resolve()
        self.max_files = max_files
        self.max_file_bytes = max_file_bytes

        if not self.root.is_dir():
            raise ValueError(f"Code intelligence root is not a directory: {self.root}")
        if max_files <= 0 or max_file_bytes <= 0:
            raise ValueError("Code intelligence limits must be positive.")

        self._symbols: list[CodeSymbol] = []
        self._imports: list[CodeImport] = []
        self._references: list[CodeReference] = []
        self._indexed = False
        self._indexed_fingerprint: tuple | None = None
        self._lock = threading.RLock()

    @_synchronized_context_method
    def search_symbols(self, query: str) -> tuple[CodeSymbol, ...]:
        self._ensure_indexed()
        needle = query.casefold().strip()
        if not needle:
            return ()
        return tuple(
            item for item in self._symbols
            if needle in item.name.casefold()
            or needle in item.qualified_name.casefold()
        )

    @_synchronized_context_method
    def find_references(self, name: str) -> tuple[CodeReference, ...]:
        self._ensure_indexed()
        return tuple(item for item in self._references if item.name == name)

    @_synchronized_context_method
    def get_imports(self, file_path: str) -> tuple[CodeImport, ...]:
        self._ensure_indexed()
        normalized = Path(file_path).as_posix()
        return tuple(
            item for item in self._imports if item.file_path == normalized
        )

    @_synchronized_context_method
    def get_callers(self, name: str) -> tuple[CodeReference, ...]:
        self._ensure_indexed()
        return tuple(
            item for item in self._references
            if item.name == name and item.is_call
        )

    @_synchronized_context_method
    def invalidate(self) -> None:
        """Clear the cached index so the next query rebuilds it."""
        self._symbols.clear()
        self._imports.clear()
        self._references.clear()
        self._indexed = False
        self._indexed_fingerprint = None

    def _index_generic_source(self, source: str, relative: str) -> None:
        """Extract conservative declarations, imports and call sites.

        This is lexical indexing, not compiler-grade parsing or name resolution.
        Python continues to use its AST visitor.
        """
        declaration_patterns = (
            re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function|class|interface|type|enum|const|let|var)\s+([A-Za-z_$][\w$]*)"),
            re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|struct|enum|trait|type|mod|const|static)\s+([A-Za-z_]\w*)"),
            re.compile(r"^\s*(?:pub\s+)?(?:func|type)\s+([A-Za-z_]\w*)"),
            re.compile(r"^\s*(?:(?:public|private|protected|internal|static|abstract|final|sealed|partial|async|\s)+)?(?:class|interface|enum|record|struct)\s+([A-Za-z_]\w*)"),
            re.compile(r"^\s*(?:#\s*)?(?:class|struct|interface|enum)\s+([A-Za-z_]\w*)"),
            re.compile(r"^\s*(?:[A-Za-z_]\w*(?:<[^;{}]+>)?\s+)+([A-Za-z_]\w*)\s*\([^;]*\)\s*(?:\{|=>)"),
        )
        import_patterns = (
            re.compile(r"^\s*(?:import|export)\s+.*?\s+from\s+['\"]([^'\"]+)['\"]"),
            re.compile(r"^\s*import\s+['\"]([^'\"]+)['\"]"),
            re.compile(r"^\s*(?:const|let|var)\s+.*?=\s*require\(['\"]([^'\"]+)['\"]\)"),
            re.compile(r"^\s*(?:use|import)\s+([^;]+);?"),
            re.compile(r"^\s*#\s*include\s*[<\"]([^>\"]+)[>\"]"),
            re.compile(r"^\s*using\s+([A-Za-z_][\w.]*)\s*;"),
        )

        for line_number, line in enumerate(source.splitlines(), start=1):
            stripped = line.strip()
            if not stripped or stripped.startswith(("//", "/*", "*", "# ")):
                continue

            for pattern in declaration_patterns:
                match = pattern.match(line)
                if match:
                    name = match.group(1)
                    self._symbols.append(CodeSymbol(
                        name, name, "declaration", relative, line_number
                    ))
                    break

            for pattern in import_patterns:
                match = pattern.match(line)
                if match:
                    imported = match.group(1).strip()
                    names = tuple(re.findall(r"[A-Za-z_]\w*", imported))
                    self._imports.append(CodeImport(
                        imported, names, relative, line_number
                    ))
                    break

            # Call-shaped identifiers only; general variable references
            # are intentionally omitted to avoid excessive false positives.
            for match in re.finditer(r"\b([A-Za-z_$][\w$]*)\s*\(", line):
                name = match.group(1)
                if name in {"if", "for", "while", "switch", "catch", "function"}:
                    continue
                self._references.append(CodeReference(
                    name, relative, line_number, None, True
                ))

    def _current_fingerprint(self) -> tuple:
        """Return a bounded metadata fingerprint of Python source files."""
        entries = []
        scanned = 0

        for directory, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(
                name for name in dirnames
                if name not in {
                    ".git", ".venv", "venv", "__pycache__", ".pytest_cache",
                    ".mypy_cache", ".ruff_cache", "node_modules", "dist", "build",
                }
                and not name.startswith(".")
            )

            for filename in sorted(filenames):
                if Path(filename).suffix.casefold() not in SUPPORTED_SOURCE_SUFFIXES:
                    continue

                scanned += 1
                if scanned > self.max_files:
                    break

                path = Path(directory) / filename
                try:
                    stat = path.stat()
                    relative = path.relative_to(self.root).as_posix()
                except (OSError, ValueError):
                    continue

                entries.append((
                    relative, stat.st_dev, stat.st_ino, stat.st_size,
                    stat.st_mtime_ns, stat.st_ctime_ns,
                ))

            if scanned > self.max_files:
                break

        return tuple(entries)

    @_synchronized_context_method
    def _ensure_indexed(self) -> None:
        fingerprint = self._current_fingerprint()
        if self._indexed and fingerprint == self._indexed_fingerprint:
            return

        self._symbols.clear()
        self._imports.clear()
        self._references.clear()
        self._indexed = False

        scanned = 0
        for directory, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(
                name for name in dirnames
                if name not in {
                    ".git", ".venv", "venv", "__pycache__", ".pytest_cache",
                    ".mypy_cache", ".ruff_cache", "node_modules", "dist", "build",
                }
                and not name.startswith(".")
            )

            for filename in sorted(filenames):
                if Path(filename).suffix.casefold() not in SUPPORTED_SOURCE_SUFFIXES:
                    continue

                scanned += 1
                if scanned > self.max_files:
                    break

                path = Path(directory) / filename
                try:
                    if path.stat().st_size > self.max_file_bytes:
                        continue
                    source = path.read_text(encoding="utf-8-sig")
                    relative = path.relative_to(self.root).as_posix()
                    if path.suffix.casefold() == ".py":
                        tree = ast.parse(source, filename=relative)
                    else:
                        tree = None
                except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
                    continue

                if tree is not None:
                    visitor = _PythonVisitor(relative)
                    visitor.visit(tree)
                    self._symbols.extend(visitor.symbols)
                    self._imports.extend(visitor.imports)
                    self._references.extend(visitor.references)
                else:
                    self._index_generic_source(source, relative)

            if scanned > self.max_files:
                break

        self._indexed_fingerprint = fingerprint
        self._indexed = True
