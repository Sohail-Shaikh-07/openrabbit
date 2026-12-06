"""Incremental codebase symbol, call, and import dependency graph (OP-170).

Builds a cross-file structural index across all 12 supported Tree-sitter AST
languages (Python, JavaScript, TypeScript, TSX, Go, Rust, Java, C, C++, C#,
Ruby, and PHP). Each scanned source/test file yields:

* :class:`SymbolNode` definitions (functions, methods, classes/interfaces/structs)
  with 1-based line spans, compact declaration signatures, outgoing call targets,
  and raised/thrown error contracts.
* :class:`ImportEdge` module/header dependencies resolved to intra-repository
  POSIX paths where possible.

Persisted incrementally in ``<repo>/.openrabbit/code_graph.db`` (SQLite with
per-file SHA-256 caching) so unchanged files are skipped on repeat runs, and
queryable standalone even when Qdrant is offline.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tree_sitter import Node

from rag.chunker import SUPPORTED_AST_LANGUAGES
from rag.scanner import FileKind, FileRecord, RepositoryScanner

logger = logging.getLogger(__name__)

DEFAULT_GRAPH_DB_RELATIVE = Path(".openrabbit") / "code_graph.db"

_TRIVIAL_CALLEES: frozenset[str] = frozenset(
    {
        "len",
        "str",
        "int",
        "float",
        "bool",
        "list",
        "dict",
        "set",
        "tuple",
        "print",
        "println",
        "printf",
        "sprintf",
        "super",
        "isinstance",
        "getattr",
        "setattr",
        "hasattr",
        "range",
        "enumerate",
        "zip",
        "min",
        "max",
        "sum",
        "sorted",
        "any",
        "all",
        "require",
        "require_once",
        "include",
        "include_once",
    }
)

_CLASS_NODE_TYPES: frozenset[str] = frozenset(
    {
        "class_definition",
        "class_declaration",
        "interface_declaration",
        "enum_declaration",
        "record_declaration",
        "trait_declaration",
        "struct_declaration",
        "struct_item",
        "enum_item",
        "trait_item",
        "class",
    }
)

_METHOD_CONTEXT_TYPES: frozenset[str] = _CLASS_NODE_TYPES | frozenset(
    {
        "impl_item",
        "struct_specifier",
        "class_specifier",
        "module",
    }
)

_FUNCTION_LIKE_TYPES: frozenset[str] = frozenset(
    {
        "function_definition",
        "function_declaration",
        "local_function_statement",
        "function_item",
        "method_definition",
        "method_declaration",
        "constructor_declaration",
        "method",
        "singleton_method",
    }
)

_CALL_NODE_TYPES: frozenset[str] = frozenset(
    {
        "call",
        "call_expression",
        "method_invocation",
        "invocation_expression",
        "function_call_expression",
        "member_call_expression",
        "scoped_call_expression",
        "object_creation_expression",
    }
)

_DIFF_SYMBOL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:async\s+def|def|class)\s+([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(
        r"^\s*(?:export\s+)?(?:async\s+)?(?:function|class|interface|enum)\s+([A-Za-z_$][A-Za-z0-9_$]*)"
    ),
    re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?(?:fn|struct|enum|trait)\s+([A-Za-z_][A-Za-z0-9_]*)"),
)


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SymbolNode:
    """One named definition indexed in the codebase graph."""

    symbol_id: str
    name: str
    qualified_name: str
    kind: str
    path: str
    language: str
    start_line: int
    end_line: int
    signature: str
    calls: tuple[str, ...] = ()
    error_contracts: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol_id": self.symbol_id,
            "name": self.name,
            "qualified_name": self.qualified_name,
            "kind": self.kind,
            "path": self.path,
            "language": self.language,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "signature": self.signature,
            "calls": list(self.calls),
            "error_contracts": list(self.error_contracts),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> SymbolNode:
        return cls(
            symbol_id=str(raw["symbol_id"]),
            name=str(raw["name"]),
            qualified_name=str(raw["qualified_name"]),
            kind=str(raw["kind"]),
            path=str(raw["path"]),
            language=str(raw["language"]),
            start_line=int(raw["start_line"]),
            end_line=int(raw["end_line"]),
            signature=str(raw["signature"]),
            calls=tuple(str(item) for item in raw.get("calls", ())),
            error_contracts=tuple(str(item) for item in raw.get("error_contracts", ())),
        )


@dataclass(frozen=True)
class ImportEdge:
    """One module/file import statement and its optional intra-repo target."""

    source_path: str
    specifier: str
    imported_symbols: tuple[str, ...] = ()
    resolved_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_path": self.source_path,
            "specifier": self.specifier,
            "imported_symbols": list(self.imported_symbols),
            "resolved_path": self.resolved_path,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ImportEdge:
        resolved = raw.get("resolved_path")
        return cls(
            source_path=str(raw["source_path"]),
            specifier=str(raw["specifier"]),
            imported_symbols=tuple(str(item) for item in raw.get("imported_symbols", ())),
            resolved_path=str(resolved) if resolved else None,
        )


@dataclass(frozen=True)
class CallEdge:
    """Resolved or unresolved call edge between a caller symbol and target name."""

    caller: SymbolNode
    callee_name: str
    resolved_callees: tuple[SymbolNode, ...] = ()
    hop: int = 1


@dataclass(frozen=True)
class CodeGraphSyncResult:
    """Summary of an incremental repository graph sync."""

    graph: CodeGraph
    files_reindexed: int
    files_cached: int
    files_removed: int

    @property
    def total_symbols(self) -> int:
        return len(self.graph.symbols)

    @property
    def total_imports(self) -> int:
        return len(self.graph.imports)


# ---------------------------------------------------------------------------
# CodeGraph query engine
# ---------------------------------------------------------------------------


class CodeGraph:
    """In-memory queryable symbol, call, and import dependency graph."""

    def __init__(
        self,
        symbols: Iterable[SymbolNode] = (),
        imports: Iterable[ImportEdge] = (),
    ) -> None:
        self._symbols: tuple[SymbolNode, ...] = tuple(symbols)
        self._imports: tuple[ImportEdge, ...] = tuple(imports)

        by_id: dict[str, SymbolNode] = {}
        by_path: dict[str, list[SymbolNode]] = {}
        by_name: dict[str, list[SymbolNode]] = {}
        callers_by_callee: dict[str, list[SymbolNode]] = {}

        for sym in self._symbols:
            by_id[sym.symbol_id] = sym
            by_path.setdefault(sym.path, []).append(sym)
            by_name.setdefault(sym.name, []).append(sym)
            if sym.qualified_name != sym.name:
                by_name.setdefault(sym.qualified_name, []).append(sym)
            for called in sym.calls:
                callers_by_callee.setdefault(called, []).append(sym)

        imports_by_source: dict[str, list[ImportEdge]] = {}
        importers_by_target: dict[str, list[ImportEdge]] = {}
        for edge in self._imports:
            imports_by_source.setdefault(edge.source_path, []).append(edge)
            if edge.resolved_path:
                importers_by_target.setdefault(edge.resolved_path, []).append(edge)

        self._by_id = by_id
        self._by_path = by_path
        self._by_name = by_name
        self._callers_by_callee = callers_by_callee
        self._imports_by_source = imports_by_source
        self._importers_by_target = importers_by_target

    @property
    def symbols(self) -> tuple[SymbolNode, ...]:
        return self._symbols

    @property
    def imports(self) -> tuple[ImportEdge, ...]:
        return self._imports

    def symbols_in_file(self, path: str) -> list[SymbolNode]:
        return list(self._by_path.get(_norm_posix(path), ()))

    def find_definitions(self, name: str) -> list[SymbolNode]:
        return list(self._by_name.get(name, ()))

    def symbols_at_lines(self, path: str, lines: Iterable[int]) -> list[SymbolNode]:
        """Return symbols in *path* whose line spans cover any 1-based line in *lines*."""
        line_set = {line for line in lines if line > 0}
        if not line_set:
            return []
        matched: list[SymbolNode] = []
        for sym in self.symbols_in_file(path):
            if any(sym.start_line <= ln <= sym.end_line for ln in line_set):
                matched.append(sym)
        # Prefer narrower (function/method) symbols before enclosing class spans.
        return sorted(
            matched,
            key=lambda s: (0 if s.kind != "class" else 1, s.end_line - s.start_line, s.start_line),
        )

    def imports_from(self, path: str) -> list[ImportEdge]:
        return list(self._imports_by_source.get(_norm_posix(path), ()))

    def importers_of(
        self,
        path: str,
        *,
        exclude_paths: set[str] | None = None,
    ) -> list[ImportEdge]:
        excluded = {_norm_posix(item) for item in (exclude_paths or set())}
        return [
            edge
            for edge in self._importers_by_target.get(_norm_posix(path), ())
            if edge.source_path not in excluded
        ]

    def resolve_callees(self, caller: SymbolNode, callee_name: str) -> tuple[SymbolNode, ...]:
        """Resolve *callee_name* called inside *caller* using imports, file scope, then repo."""
        candidates = self._by_name.get(callee_name, [])
        if not candidates:
            return ()

        imported_paths = {
            edge.resolved_path
            for edge in self._imports_by_source.get(caller.path, ())
            if edge.resolved_path
            and (not edge.imported_symbols or callee_name in edge.imported_symbols)
        }
        all_imported_paths = {
            edge.resolved_path
            for edge in self._imports_by_source.get(caller.path, ())
            if edge.resolved_path
        }

        imported_matches = [
            c for c in candidates if c.symbol_id != caller.symbol_id and c.path in imported_paths
        ]
        if imported_matches:
            return tuple(sorted(imported_matches, key=lambda c: (c.path, c.start_line)))

        same_file_matches = [
            c for c in candidates if c.symbol_id != caller.symbol_id and c.path == caller.path
        ]
        if same_file_matches:
            return tuple(sorted(same_file_matches, key=lambda c: c.start_line))

        def rank_target(target: SymbolNode) -> tuple[int, str, int]:
            if target.path in all_imported_paths:
                tier = 0
            elif target.language == caller.language:
                tier = 1
            else:
                tier = 2
            return (tier, target.path, target.start_line)

        ordered = sorted(
            (c for c in candidates if c.symbol_id != caller.symbol_id),
            key=rank_target,
        )
        return tuple(ordered)

    def callers_of(
        self,
        symbol_name: str,
        *,
        target_path: str | None = None,
        exclude_paths: set[str] | None = None,
        max_hops: int = 1,
    ) -> list[CallEdge]:
        """Return upstream callers referencing *symbol_name* up to *max_hops*."""
        if max_hops < 1 or not symbol_name:
            return []
        excluded = {_norm_posix(item) for item in (exclude_paths or set())}
        normalized_target = _norm_posix(target_path) if target_path else None

        edges: list[CallEdge] = []
        seen_caller_ids: set[str] = set()
        frontier: list[tuple[str, str | None, int]] = [(symbol_name, normalized_target, 1)]

        while frontier:
            current_name, current_target_path, hop = frontier.pop(0)
            raw_callers = list(self._callers_by_callee.get(current_name, ()))
            # Prefer callers whose file explicitly imports current_target_path.
            raw_callers.sort(
                key=lambda caller: (
                    (
                        0
                        if current_target_path
                        and any(
                            edge.resolved_path == current_target_path
                            for edge in self._imports_by_source.get(caller.path, ())
                        )
                        else (0 if caller.path == current_target_path else 1)
                    ),
                    0 if caller.path not in excluded else 1,
                    caller.path,
                    caller.start_line,
                )
            )
            for caller in raw_callers:
                if caller.symbol_id in seen_caller_ids:
                    continue
                if caller.path in excluded:
                    continue
                resolved = self.resolve_callees(caller, current_name)
                if (
                    current_target_path
                    and resolved
                    and all(item.path != current_target_path for item in resolved)
                ):
                    continue
                seen_caller_ids.add(caller.symbol_id)
                edges.append(
                    CallEdge(
                        caller=caller,
                        callee_name=current_name,
                        resolved_callees=resolved,
                        hop=hop,
                    )
                )
                if hop < max_hops:
                    frontier.append((caller.name, caller.path, hop + 1))

        return edges

    def callees_of(
        self,
        symbol: SymbolNode | str,
        *,
        max_hops: int = 1,
    ) -> list[SymbolNode]:
        """Return downstream resolved symbol definitions called by *symbol*."""
        if max_hops < 1:
            return []
        roots: list[SymbolNode]
        if isinstance(symbol, SymbolNode):
            roots = [symbol]
        elif symbol in self._by_id:
            roots = [self._by_id[symbol]]
        else:
            roots = self.find_definitions(symbol)

        collected: list[SymbolNode] = []
        seen_ids: set[str] = {r.symbol_id for r in roots}
        frontier: list[tuple[SymbolNode, int]] = [(r, 1) for r in roots]

        while frontier:
            current, hop = frontier.pop(0)
            for callee_name in current.calls:
                resolved = self.resolve_callees(current, callee_name)
                for target in resolved[:2]:
                    if target.symbol_id in seen_ids:
                        continue
                    seen_ids.add(target.symbol_id)
                    collected.append(target)
                    if hop < max_hops:
                        frontier.append((target, hop + 1))

        return collected

    def impact_context_for_pr(
        self,
        pr: Any,
        *,
        max_hops: int = 1,
        max_items: int = 10,
    ) -> list[dict[str, Any]]:
        """Build ranked RAG-compatible cross-file ripple-effect context items for *pr*."""
        changed_paths, touched_nodes, diff_symbol_names = _extract_pr_graph_targets(self, pr)
        if not changed_paths and not touched_nodes and not diff_symbol_names:
            return []

        changed_path_set = set(changed_paths)
        hits: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        # 1. Upstream callers in untouched files (highest priority for breaking changes).
        target_queries: list[tuple[str, str | None]] = [
            (node.name, node.path) for node in touched_nodes if node.kind != "class"
        ]
        seen_names = {name for name, _ in target_queries}
        for sym_name in diff_symbol_names:
            if sym_name not in seen_names:
                target_queries.append((sym_name, None))
                seen_names.add(sym_name)

        for sym_name, sym_path in target_queries:
            for call_edge in self.callers_of(
                sym_name,
                target_path=sym_path,
                exclude_paths=changed_path_set,
                max_hops=max_hops,
            ):
                caller = call_edge.caller
                key = f"caller:{caller.symbol_id}"
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                score = round(max(0.70, 0.96 - 0.06 * (call_edge.hop - 1)), 2)
                err_note = (
                    f" raises/throws: {', '.join(caller.error_contracts)}."
                    if caller.error_contracts
                    else ""
                )
                text = (
                    f"Upstream caller {caller.qualified_name} ({caller.path}:{caller.start_line}) "
                    f"calls modified symbol `{call_edge.callee_name}` "
                    f"(hop {call_edge.hop}). Signature: `{caller.signature}`.{err_note}"
                )
                hits.append(
                    {
                        "id": key,
                        "score": score,
                        "payload": {
                            "source_path": caller.path,
                            "name": caller.qualified_name,
                            "kind": "call_graph_caller",
                            "language": caller.language,
                            "signature": caller.signature,
                            "error_contracts": ",".join(caller.error_contracts),
                            "retrieval_reason": "call_graph_caller",
                            "hop": call_edge.hop,
                            "text": text,
                        },
                    }
                )
                if len(hits) >= max_items:
                    return hits

        # 2. Downstream callees invoked by touched definitions (contracts & exceptions).
        for node in touched_nodes:
            for callee in self.callees_of(node, max_hops=max_hops):
                key = f"callee:{callee.symbol_id}"
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                err_note = (
                    f" Error contracts: {', '.join(callee.error_contracts)}."
                    if callee.error_contracts
                    else ""
                )
                text = (
                    f"Downstream callee {callee.qualified_name} ({callee.path}:{callee.start_line}) "
                    f"called by `{node.qualified_name}`. Signature: `{callee.signature}`.{err_note}"
                )
                hits.append(
                    {
                        "id": key,
                        "score": 0.89,
                        "payload": {
                            "source_path": callee.path,
                            "name": callee.qualified_name,
                            "kind": "call_graph_callee",
                            "language": callee.language,
                            "signature": callee.signature,
                            "error_contracts": ",".join(callee.error_contracts),
                            "retrieval_reason": "call_graph_callee",
                            "text": text,
                        },
                    }
                )
                if len(hits) >= max_items:
                    return hits

        # 3. Untouched module importers of modified files.
        for changed_path in changed_paths:
            for imp in self.importers_of(changed_path, exclude_paths=changed_path_set):
                key = f"importer:{imp.source_path}->{changed_path}"
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                imported_syms = (
                    f" (imports: {', '.join(imp.imported_symbols)})" if imp.imported_symbols else ""
                )
                text = (
                    f"Dependent module {imp.source_path} imports modified file "
                    f"`{changed_path}` via `{imp.specifier}`{imported_syms}."
                )
                hits.append(
                    {
                        "id": key,
                        "score": 0.82,
                        "payload": {
                            "source_path": imp.source_path,
                            "name": PurePosixPath(imp.source_path).name,
                            "kind": "module_importer",
                            "retrieval_reason": "module_importer",
                            "text": text,
                        },
                    }
                )
                if len(hits) >= max_items:
                    return hits

        return hits

    def chunk_metadata_for(self, source_path: Path | str, symbol_name: str) -> dict[str, str]:
        """Return graph metadata fields to enrich a :class:`~rag.chunker.Chunk`."""
        posix = _norm_posix(
            source_path.as_posix() if isinstance(source_path, Path) else source_path
        )
        for sym in self._by_path.get(posix, ()):
            if sym.name == symbol_name or sym.qualified_name == symbol_name:
                meta: dict[str, str] = {
                    "qualified_name": sym.qualified_name,
                    "signature": sym.signature,
                    "start_line": str(sym.start_line),
                    "end_line": str(sym.end_line),
                }
                if sym.calls:
                    meta["callees"] = ",".join(sym.calls[:20])
                if sym.error_contracts:
                    meta["error_contracts"] = ",".join(sym.error_contracts[:10])
                return meta
        return {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbols": [sym.to_dict() for sym in self._symbols],
            "imports": [imp.to_dict() for imp in self._imports],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CodeGraph:
        return cls(
            symbols=[SymbolNode.from_dict(item) for item in raw.get("symbols", ())],
            imports=[ImportEdge.from_dict(item) for item in raw.get("imports", ())],
        )


# ---------------------------------------------------------------------------
# Incremental SQLite persistence
# ---------------------------------------------------------------------------

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS file_hashes (
    path TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    language TEXT
);

CREATE TABLE IF NOT EXISTS symbols (
    symbol_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    qualified_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    path TEXT NOT NULL,
    language TEXT NOT NULL,
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    signature TEXT NOT NULL,
    calls_json TEXT NOT NULL,
    errors_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_symbols_path ON symbols(path);
CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);

CREATE TABLE IF NOT EXISTS imports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_path TEXT NOT NULL,
    specifier TEXT NOT NULL,
    imported_symbols_json TEXT NOT NULL,
    resolved_path TEXT
);

CREATE INDEX IF NOT EXISTS idx_imports_source ON imports(source_path);
CREATE INDEX IF NOT EXISTS idx_imports_resolved ON imports(resolved_path);
"""


class CodeGraphStore:
    """SQLite-backed incremental store for :class:`CodeGraph`."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path

    @property
    def db_path(self) -> Path:
        return self._db_path

    @classmethod
    def for_repository(cls, repo_root: Path) -> CodeGraphStore:
        return cls(repo_root.resolve() / DEFAULT_GRAPH_DB_RELATIVE)

    def sync_repository(
        self,
        repo_root: Path,
        *,
        records: Iterable[FileRecord] | None = None,
    ) -> CodeGraphSyncResult:
        """Incrementally index *repo_root* into SQLite and return the loaded graph."""
        root = repo_root.resolve()
        scanned = list(records) if records is not None else list(RepositoryScanner().scan(root))
        code_records = [
            rec
            for rec in scanned
            if rec.kind in (FileKind.source, FileKind.tests)
            and _normalize_language(rec.language, rec.path) in SUPPORTED_AST_LANGUAGES
        ]
        all_repo_paths = {rec.path.as_posix() for rec in scanned}

        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(self._db_path)) as conn:
            conn.executescript(_SCHEMA_SQL)
            existing_hashes = {
                str(row[0]): str(row[1])
                for row in conn.execute("SELECT path, sha256 FROM file_hashes").fetchall()
            }
            current_paths = {rec.path.as_posix() for rec in code_records}
            removed_paths = sorted(set(existing_hashes) - current_paths)
            added_paths = current_paths - set(existing_hashes)

            affected_import_sources: set[str] = set()
            if added_paths:
                affected_import_sources.update(
                    str(row[0])
                    for row in conn.execute("SELECT DISTINCT source_path FROM imports").fetchall()
                )
            elif removed_paths:
                placeholders = ",".join("?" for _ in removed_paths)
                affected_import_sources.update(
                    str(row[0])
                    for row in conn.execute(
                        f"SELECT DISTINCT source_path FROM imports WHERE resolved_path IN ({placeholders})",
                        removed_paths,
                    ).fetchall()
                )

            files_reindexed = 0
            files_cached = 0

            with conn:
                for dead_path in removed_paths:
                    conn.execute("DELETE FROM file_hashes WHERE path = ?", (dead_path,))
                    conn.execute("DELETE FROM symbols WHERE path = ?", (dead_path,))
                    conn.execute("DELETE FROM imports WHERE source_path = ?", (dead_path,))

                for rec in code_records:
                    posix = rec.path.as_posix()
                    try:
                        raw_bytes = rec.absolute_path.read_bytes()
                    except OSError:
                        logger.warning("cannot read %s for code graph", rec.absolute_path)
                        continue
                    digest = hashlib.sha256(raw_bytes).hexdigest()
                    needs_reparse = (
                        existing_hashes.get(posix) != digest or posix in affected_import_sources
                    )
                    if not needs_reparse:
                        files_cached += 1
                        continue

                    lang = _normalize_language(rec.language, rec.path)
                    assert lang is not None
                    try:
                        file_symbols, file_imports = extract_file_graph(
                            raw_bytes.decode("utf-8", errors="replace"),
                            path=posix,
                            language=lang,
                            all_repo_paths=all_repo_paths,
                            raise_on_parser_error=True,
                        )
                    except Exception:
                        logger.warning(
                            "skipping code graph update for %s due to parser failure", posix
                        )
                        continue

                    conn.execute("DELETE FROM symbols WHERE path = ?", (posix,))
                    conn.execute("DELETE FROM imports WHERE source_path = ?", (posix,))
                    conn.execute(
                        "INSERT OR REPLACE INTO file_hashes(path, sha256, language) VALUES (?, ?, ?)",
                        (posix, digest, lang),
                    )
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO symbols(
                            symbol_id, name, qualified_name, kind, path, language,
                            start_line, end_line, signature, calls_json, errors_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                sym.symbol_id,
                                sym.name,
                                sym.qualified_name,
                                sym.kind,
                                sym.path,
                                sym.language,
                                sym.start_line,
                                sym.end_line,
                                sym.signature,
                                json.dumps(list(sym.calls)),
                                json.dumps(list(sym.error_contracts)),
                            )
                            for sym in file_symbols
                        ],
                    )
                    conn.executemany(
                        """
                        INSERT INTO imports(source_path, specifier, imported_symbols_json, resolved_path)
                        VALUES (?, ?, ?, ?)
                        """,
                        [
                            (
                                imp.source_path,
                                imp.specifier,
                                json.dumps(list(imp.imported_symbols)),
                                imp.resolved_path,
                            )
                            for imp in file_imports
                        ],
                    )
                    files_reindexed += 1

            graph = _load_from_connection(conn)

        return CodeGraphSyncResult(
            graph=graph,
            files_reindexed=files_reindexed,
            files_cached=files_cached,
            files_removed=len(removed_paths),
        )

    def load(self) -> CodeGraph | None:
        """Load persisted :class:`CodeGraph` if the SQLite database exists."""
        if not self._db_path.is_file():
            return None
        try:
            with contextlib.closing(sqlite3.connect(self._db_path)) as conn:
                conn.executescript(_SCHEMA_SQL)
                return _load_from_connection(conn)
        except sqlite3.Error:
            logger.warning("failed to read code graph database at %s", self._db_path)
            return None


def build_code_graph(repo_root: Path) -> CodeGraph:
    """Build an in-memory :class:`CodeGraph` for *repo_root* without writing to disk."""
    root = repo_root.resolve()
    scanned = list(RepositoryScanner().scan(root))
    all_repo_paths = {rec.path.as_posix() for rec in scanned}
    symbols: list[SymbolNode] = []
    imports: list[ImportEdge] = []
    for rec in scanned:
        lang = _normalize_language(rec.language, rec.path)
        if rec.kind not in (FileKind.source, FileKind.tests) or lang not in SUPPORTED_AST_LANGUAGES:
            continue
        try:
            source = rec.absolute_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        assert lang is not None
        file_syms, file_imps = extract_file_graph(
            source,
            path=rec.path.as_posix(),
            language=lang,
            all_repo_paths=all_repo_paths,
        )
        symbols.extend(file_syms)
        imports.extend(file_imps)
    return CodeGraph(symbols=symbols, imports=imports)


def _load_from_connection(conn: sqlite3.Connection) -> CodeGraph:
    sym_rows = conn.execute("""
        SELECT symbol_id, name, qualified_name, kind, path, language,
               start_line, end_line, signature, calls_json, errors_json
        FROM symbols
        ORDER BY path, start_line, symbol_id
        """).fetchall()
    imp_rows = conn.execute("""
        SELECT source_path, specifier, imported_symbols_json, resolved_path
        FROM imports
        ORDER BY source_path, id
        """).fetchall()
    symbols = [
        SymbolNode(
            symbol_id=str(row[0]),
            name=str(row[1]),
            qualified_name=str(row[2]),
            kind=str(row[3]),
            path=str(row[4]),
            language=str(row[5]),
            start_line=int(row[6]),
            end_line=int(row[7]),
            signature=str(row[8]),
            calls=tuple(str(x) for x in json.loads(str(row[9]))),
            error_contracts=tuple(str(x) for x in json.loads(str(row[10]))),
        )
        for row in sym_rows
    ]
    imports = [
        ImportEdge(
            source_path=str(row[0]),
            specifier=str(row[1]),
            imported_symbols=tuple(str(x) for x in json.loads(str(row[2]))),
            resolved_path=str(row[3]) if row[3] is not None else None,
        )
        for row in imp_rows
    ]
    return CodeGraph(symbols=symbols, imports=imports)


# ---------------------------------------------------------------------------
# Multi-language Tree-sitter symbol, call, error, and import extraction
# ---------------------------------------------------------------------------


def extract_file_graph(
    source: str,
    *,
    path: str,
    language: str,
    all_repo_paths: set[str] | None = None,
    raise_on_parser_error: bool = False,
) -> tuple[list[SymbolNode], list[ImportEdge]]:
    """Extract symbols and imports from one file across all 12 AST languages."""
    normalized_lang = _normalize_language(language, Path(path))
    if normalized_lang not in SUPPORTED_AST_LANGUAGES or not source.strip():
        return [], []

    try:
        from tree_sitter_language_pack import get_parser

        parser = get_parser(normalized_lang)
    except Exception:
        if raise_on_parser_error:
            raise
        logger.warning("failed to load Tree-sitter parser for %s", normalized_lang)
        return [], []

    source_bytes = source.encode("utf-8")
    root = parser.parse(source_bytes).root_node
    posix_path = _norm_posix(path)
    repo_paths = all_repo_paths or set()

    symbols: list[SymbolNode] = []
    imports: list[ImportEdge] = []
    _walk_definitions(
        root,
        source_bytes=source_bytes,
        path=posix_path,
        language=normalized_lang,
        enclosing_class=None,
        out=symbols,
    )
    _walk_imports(
        root,
        source_bytes=source_bytes,
        path=posix_path,
        language=normalized_lang,
        repo_paths=repo_paths,
        out=imports,
    )
    return symbols, imports


def _walk_definitions(
    node: Node,
    *,
    source_bytes: bytes,
    path: str,
    language: str,
    enclosing_class: str | None,
    out: list[SymbolNode],
) -> None:
    for child in node.named_children:
        ctype = child.type
        next_enclosing = enclosing_class

        if ctype in _CLASS_NODE_TYPES or (
            ctype in {"struct_specifier", "class_specifier"}
            and child.child_by_field_name("body") is not None
        ):
            name = _extract_symbol_name(child, source_bytes)
            if name != "<anonymous>":
                qual = f"{enclosing_class}.{name}" if enclosing_class else name
                out.append(
                    _build_symbol_node(
                        child,
                        name=name,
                        qualified_name=qual,
                        kind="class",
                        path=path,
                        language=language,
                        source_bytes=source_bytes,
                    )
                )
                next_enclosing = qual
        elif ctype == "type_spec":
            name = _extract_symbol_name(child, source_bytes)
            if name != "<anonymous>":
                out.append(
                    _build_symbol_node(
                        child,
                        name=name,
                        qualified_name=name,
                        kind="class",
                        path=path,
                        language=language,
                        source_bytes=source_bytes,
                    )
                )
        elif ctype == "impl_item":
            type_node = child.child_by_field_name("type")
            if type_node is not None:
                next_enclosing = _decode(type_node, source_bytes).strip()
        elif ctype in _FUNCTION_LIKE_TYPES:
            name, cpp_scope = _extract_callable_name_and_scope(child, source_bytes, language)
            if name != "<anonymous>":
                effective_class = cpp_scope or enclosing_class
                is_method = bool(effective_class) or ctype in {
                    "method_declaration",
                    "constructor_declaration",
                }
                if ctype == "method_definition":
                    parent = child.parent
                    is_method = parent is not None and parent.type == "class_body"
                    if not is_method:
                        effective_class = None
                qual = f"{effective_class}.{name}" if effective_class else name
                out.append(
                    _build_symbol_node(
                        child,
                        name=name,
                        qualified_name=qual,
                        kind="method" if is_method else "function",
                        path=path,
                        language=language,
                        source_bytes=source_bytes,
                    )
                )
                # Nested functions inside a function are functions, not class methods.
                next_enclosing = None
        elif ctype == "variable_declarator" and _is_arrow_declarator(child):
            name = _extract_symbol_name(child, source_bytes)
            if name != "<anonymous>":
                out.append(
                    _build_symbol_node(
                        child,
                        name=name,
                        qualified_name=name,
                        kind="function",
                        path=path,
                        language=language,
                        source_bytes=source_bytes,
                    )
                )
                next_enclosing = None

        _walk_definitions(
            child,
            source_bytes=source_bytes,
            path=path,
            language=language,
            enclosing_class=next_enclosing,
            out=out,
        )


def _build_symbol_node(
    node: Node,
    *,
    name: str,
    qualified_name: str,
    kind: str,
    path: str,
    language: str,
    source_bytes: bytes,
) -> SymbolNode:
    start_line = node.start_point.row + 1
    end_line = node.end_point.row + 1
    calls: list[str] = []
    errors: list[str] = []
    if kind != "class":
        _collect_calls_and_errors(
            node,
            source_bytes=source_bytes,
            language=language,
            calls=calls,
            errors=errors,
        )
    signature = _extract_signature(node, source_bytes)
    return SymbolNode(
        symbol_id=f"{path}::{qualified_name}:{start_line}:{node.start_point.column}",
        name=name,
        qualified_name=qualified_name,
        kind=kind,
        path=path,
        language=language,
        start_line=start_line,
        end_line=end_line,
        signature=signature,
        calls=tuple(dict.fromkeys(calls)),
        error_contracts=tuple(dict.fromkeys(errors)),
    )


_NESTED_CLOSURE_TYPES: frozenset[str] = frozenset(
    {
        "arrow_function",
        "function_expression",
        "generator_function",
        "lambda",
        "closure_expression",
        "anonymous_function",
        "anonymous_method_expression",
        "lambda_expression",
    }
)


def _collect_calls_and_errors(
    root: Node,
    *,
    source_bytes: bytes,
    language: str,
    calls: list[str],
    errors: list[str],
) -> None:
    effective_root = _unwrap_arrow_node(root) if root.type == "variable_declarator" else root
    if effective_root is None:
        effective_root = root

    ruby_locals: set[str] = set()
    if language == "ruby":
        params = effective_root.child_by_field_name("parameters")
        if params is not None:
            for pchild in params.named_children:
                if pchild.type == "identifier":
                    ruby_locals.add(_decode(pchild, source_bytes).strip())

    stack: list[Node] = list(reversed(effective_root.named_children))
    while stack:
        current = stack.pop()
        ctype = current.type

        # Do not attribute calls inside nested functions, classes, or closures to the outer symbol.
        if (
            ctype in _FUNCTION_LIKE_TYPES
            or ctype in _CLASS_NODE_TYPES
            or ctype in _NESTED_CLOSURE_TYPES
            or (ctype == "variable_declarator" and _is_arrow_declarator(current))
        ):
            continue

        if language == "ruby" and ctype == "assignment":
            left = current.child_by_field_name("left")
            if left is not None and left.type == "identifier":
                ruby_locals.add(_decode(left, source_bytes).strip())

        if ctype in _CALL_NODE_TYPES:
            callee = _extract_callee_name(current, source_bytes)
            if callee and callee not in _TRIVIAL_CALLEES:
                calls.append(callee)
                if callee in {"Errorf", "New", "panic", "raise", "fail"}:
                    errors.append(callee)
        elif (
            language == "ruby"
            and ctype == "identifier"
            and current.parent is not None
            and current.parent.type in {"body_statement", "then", "else"}
        ):
            callee = _decode(current, source_bytes).strip()
            if callee and callee not in _TRIVIAL_CALLEES and callee not in ruby_locals:
                calls.append(callee)

        if ctype in {"raise_statement", "throw_statement", "throw_expression"}:
            err_name = _extract_raised_error_name(current, source_bytes)
            if err_name:
                errors.append(err_name)
        elif ctype == "macro_invocation":
            macro_node = current.child_by_field_name("macro")
            if macro_node is not None:
                macro_name = _decode(macro_node, source_bytes).strip()
                if macro_name in {"panic", "bail", "anyhow", "ensure"}:
                    errors.append(f"{macro_name}!")

        stack.extend(reversed(current.named_children))


def _extract_callee_name(node: Node, source_bytes: bytes) -> str | None:
    if node.type == "object_creation_expression":
        type_node = node.child_by_field_name("type")
        if type_node is not None:
            return _last_identifier(type_node, source_bytes)

    for field_name in ("name", "method", "function"):
        target = node.child_by_field_name(field_name)
        if target is not None:
            ident = _last_identifier(target, source_bytes)
            if ident:
                return ident

    if node.named_children:
        return _last_identifier(node.named_children[0], source_bytes)
    return None


def _extract_raised_error_name(node: Node, source_bytes: bytes) -> str | None:
    for child in node.named_children:
        if child.type in _CALL_NODE_TYPES:
            callee = _extract_callee_name(child, source_bytes)
            if callee:
                return callee
        ident = _last_identifier(child, source_bytes)
        if ident:
            return ident
    return None


def _last_identifier(node: Node, source_bytes: bytes) -> str | None:
    if node.type in {
        "identifier",
        "property_identifier",
        "field_identifier",
        "type_identifier",
        "constant",
        "name",
    }:
        text = _decode(node, source_bytes).strip()
        return text or None

    for field_name in ("attribute", "property", "field", "name", "member"):
        sub = node.child_by_field_name(field_name)
        if sub is not None:
            found = _last_identifier(sub, source_bytes)
            if found:
                return found

    for child in reversed(node.named_children):
        if child.type == "argument_list" or child.type == "arguments":
            continue
        found = _last_identifier(child, source_bytes)
        if found:
            return found
    return None


def _extract_signature(node: Node, source_bytes: bytes) -> str:
    target = _unwrap_arrow_node(node) if node.type == "variable_declarator" else node
    body = (target.child_by_field_name("body") if target is not None else None) or (
        node.child_by_field_name("body")
    )
    if body is not None and body.start_byte > node.start_byte:
        raw = source_bytes[node.start_byte : body.start_byte].decode("utf-8", errors="replace")
    else:
        raw = _decode(node, source_bytes)
    cleaned = raw.strip()
    if cleaned.endswith("{"):
        cleaned = cleaned[:-1].rstrip()
    collapsed = " ".join(cleaned.split())
    return collapsed[:240]


def _extract_callable_name_and_scope(
    node: Node,
    source_bytes: bytes,
    language: str,
) -> tuple[str, str | None]:
    if language in {"c", "cpp"} and node.type == "function_definition":
        current: Node | None = node.child_by_field_name("declarator")
        visited = 0
        while current is not None and visited < 8:
            visited += 1
            if current.type in {"identifier", "field_identifier", "destructor_name"}:
                return _decode(current, source_bytes), None
            if current.type == "qualified_identifier":
                full = _decode(current, source_bytes)
                parts = [p.strip() for p in full.split("::") if p.strip()]
                if len(parts) >= 2:
                    return parts[-1], ".".join(parts[:-1])
                return full, None
            current = current.child_by_field_name("declarator")
    return _extract_symbol_name(node, source_bytes), None


def _extract_symbol_name(node: Node, source_bytes: bytes) -> str:
    name_node = node.child_by_field_name("name")
    if name_node is not None:
        return _decode(name_node, source_bytes).strip()
    for child in node.named_children:
        if child.type in {
            "identifier",
            "property_identifier",
            "type_identifier",
            "field_identifier",
            "constant",
            "name",
        }:
            return _decode(child, source_bytes).strip()
    return "<anonymous>"


def _unwrap_arrow_node(node: Node) -> Node | None:
    value = node.child_by_field_name("value")
    while value is not None and value.type in {
        "parenthesized_expression",
        "as_expression",
        "satisfies_expression",
        "type_assertion",
    }:
        if not value.named_children:
            return None
        value = (
            value.named_children[-1] if value.type == "type_assertion" else value.named_children[0]
        )
    if value is not None and value.type in {"arrow_function", "function_expression"}:
        return value
    return None


def _is_arrow_declarator(node: Node) -> bool:
    return _unwrap_arrow_node(node) is not None


# ---------------------------------------------------------------------------
# Import extraction and intra-repo resolution
# ---------------------------------------------------------------------------


def _walk_imports(
    root: Node,
    *,
    source_bytes: bytes,
    path: str,
    language: str,
    repo_paths: set[str],
    out: list[ImportEdge],
) -> None:
    if language == "python":
        _extract_python_imports(root, source_bytes, path, repo_paths, out)
        return
    if language in {"javascript", "typescript", "tsx"}:
        _extract_js_ts_imports(root, source_bytes, path, repo_paths, out)
        return

    stack: list[Node] = list(reversed(root.named_children))
    while stack:
        node = stack.pop()
        ntype = node.type
        if "comment" in ntype:
            continue

        if language == "go" and ntype == "import_spec":
            path_node = node.child_by_field_name("path") or (
                node.named_children[-1] if node.named_children else None
            )
            if path_node is not None:
                spec = _strip_quotes(_decode(path_node, source_bytes))
                if spec:
                    resolved = _resolve_segment_import(spec, repo_paths, extensions=(".go",))
                    out.append(ImportEdge(source_path=path, specifier=spec, resolved_path=resolved))
            continue

        if language == "rust" and ntype == "use_declaration":
            raw = _decode(node, source_bytes).strip()
            spec = re.sub(r"^(?:pub(?:\([^)]*\))?\s+)?use\s+", "", raw).rstrip(";").strip()
            if spec:
                cleaned = spec.replace("crate::", "").replace("self::", "").replace("::", "/")
                base = cleaned.split("{")[0].rstrip("/")
                resolved = _resolve_segment_import(base, repo_paths, extensions=(".rs",))
                out.append(ImportEdge(source_path=path, specifier=spec, resolved_path=resolved))
            continue

        if language == "java" and ntype == "import_declaration":
            raw = _decode(node, source_bytes).strip()
            match = re.match(r"^import\s+(?:static\s+)?([\w.*]+)\s*;", raw)
            if match:
                spec = match.group(1)
                resolved = _resolve_segment_import(
                    spec.replace(".", "/"), repo_paths, extensions=(".java",)
                )
                sym_name = spec.rsplit(".", 1)[-1]
                syms = () if sym_name == "*" else (sym_name,)
                out.append(
                    ImportEdge(
                        source_path=path,
                        specifier=spec,
                        imported_symbols=syms,
                        resolved_path=resolved,
                    )
                )
            continue

        if language in {"c", "cpp"} and ntype == "preproc_include":
            path_node = node.child_by_field_name("path")
            raw_path = (
                _decode(path_node, source_bytes)
                if path_node is not None
                else _decode(node, source_bytes)
            )
            match = re.search(r'[<"]([^>"]+)[>"]', raw_path)
            if match:
                spec = match.group(1).strip()
                resolved = _resolve_c_include(path, spec, repo_paths)
                out.append(ImportEdge(source_path=path, specifier=spec, resolved_path=resolved))
            continue

        if language == "csharp" and ntype == "using_directive":
            raw = _decode(node, source_bytes).strip()
            match = re.match(r"^using\s+(?:static\s+|global\s+)*([\w.]+)\s*;", raw)
            if match:
                spec = match.group(1)
                resolved = _resolve_segment_import(
                    spec.replace(".", "/"), repo_paths, extensions=(".cs",)
                )
                out.append(ImportEdge(source_path=path, specifier=spec, resolved_path=resolved))
            continue

        if language == "ruby" and ntype == "call":
            method_node = node.child_by_field_name("method")
            args_node = node.child_by_field_name("arguments")
            if method_node is not None and args_node is not None:
                kind = _decode(method_node, source_bytes).strip()
                if kind in {"require", "require_relative"} and args_node.named_children:
                    first_arg = args_node.named_children[0]
                    if first_arg.type in {"string", "simple_symbol"}:
                        spec = _strip_quotes(_decode(first_arg, source_bytes)).lstrip(":")
                        if spec:
                            resolved = (
                                _resolve_relative_import(
                                    path, spec, repo_paths, extensions=(".rb",)
                                )
                                if kind == "require_relative"
                                else _resolve_segment_import(spec, repo_paths, extensions=(".rb",))
                            )
                            out.append(
                                ImportEdge(
                                    source_path=path,
                                    specifier=spec,
                                    resolved_path=resolved,
                                )
                            )
                            continue

        if language == "php" and ntype == "namespace_use_declaration":
            raw = _decode(node, source_bytes).strip()
            match = re.match(r"^use\s+(?:function\s+|const\s+)?([\w\\]+)\s*;", raw)
            if match:
                spec = match.group(1).lstrip("\\")
                resolved = _resolve_segment_import(
                    spec.replace("\\", "/"), repo_paths, extensions=(".php",)
                )
                sym_name = spec.rsplit("\\", 1)[-1]
                out.append(
                    ImportEdge(
                        source_path=path,
                        specifier=spec,
                        imported_symbols=(sym_name,),
                        resolved_path=resolved,
                    )
                )
            continue

        # Skip string literals so embedded sample code never produces fake imports.
        if "string" in ntype:
            continue

        stack.extend(reversed(node.named_children))


def _strip_quotes(raw: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) >= 2 and cleaned[0] in {'"', "'", "`"} and cleaned[-1] == cleaned[0]:
        return cleaned[1:-1]
    return cleaned


def _extract_python_imports(
    root: Node,
    source_bytes: bytes,
    path: str,
    repo_paths: set[str],
    out: list[ImportEdge],
) -> None:
    stack: list[Node] = list(reversed(root.named_children))
    while stack:
        child = stack.pop()
        if child.type == "import_statement":
            raw = _decode(child, source_bytes)
            for mod in re.findall(r"\bimport\s+([\w.,\s]+)", raw):
                for part in mod.split(","):
                    spec = part.strip().split()[0]
                    if spec:
                        resolved = _resolve_python_module_only(path, spec, repo_paths)
                        out.append(
                            ImportEdge(source_path=path, specifier=spec, resolved_path=resolved)
                        )
            continue
        if child.type == "import_from_statement":
            module_spec, imported_syms = _parse_python_import_from(child, source_bytes)
            if not module_spec:
                continue
            remaining_syms: list[str] = []
            emitted_submodule = False
            for sym in imported_syms:
                sub_resolved = _resolve_python_submodule_only(path, module_spec, sym, repo_paths)
                if sub_resolved is not None:
                    emitted_submodule = True
                    out.append(
                        ImportEdge(
                            source_path=path,
                            specifier=module_spec,
                            imported_symbols=(sym,),
                            resolved_path=sub_resolved,
                        )
                    )
                else:
                    remaining_syms.append(sym)
            if remaining_syms or not emitted_submodule:
                mod_resolved = _resolve_python_module_only(path, module_spec, repo_paths)
                out.append(
                    ImportEdge(
                        source_path=path,
                        specifier=module_spec,
                        imported_symbols=tuple(remaining_syms),
                        resolved_path=mod_resolved,
                    )
                )
            continue
        if child.type in {"if_statement", "try_statement", "block", "else_clause"}:
            stack.extend(reversed(child.named_children))


def _parse_python_import_from(
    node: Node,
    source_bytes: bytes,
) -> tuple[str, tuple[str, ...]]:
    module_node = node.child_by_field_name("module_name")
    module_spec = _decode(module_node, source_bytes).strip() if module_node is not None else ""
    module_span = (
        (module_node.start_byte, module_node.end_byte) if module_node is not None else None
    )
    imported_syms: list[str] = []
    for sub in node.named_children:
        if (sub.start_byte, sub.end_byte) == module_span or sub.type == "comment":
            continue
        if sub.type == "aliased_import":
            name_node = sub.child_by_field_name("name")
            if name_node is not None:
                val = _decode(name_node, source_bytes).strip()
                if val and val != "*":
                    imported_syms.append(val)
        elif sub.type in {"dotted_name", "identifier"}:
            val = _decode(sub, source_bytes).strip()
            if val and val != "*":
                imported_syms.append(val)
    return module_spec, tuple(dict.fromkeys(imported_syms))


def _extract_js_ts_imports(
    root: Node,
    source_bytes: bytes,
    path: str,
    repo_paths: set[str],
    out: list[ImportEdge],
) -> None:
    js_exts = (".ts", ".tsx", ".js", ".jsx", ".mts", ".mjs")
    stack: list[Node] = list(reversed(root.named_children))
    while stack:
        node = stack.pop()
        ntype = node.type
        if "comment" in ntype or "string" in ntype:
            continue

        if ntype in {"import_statement", "export_statement"}:
            source_node = node.child_by_field_name("source")
            if source_node is not None:
                spec = _strip_quotes(_decode(source_node, source_bytes))
                if spec:
                    syms = _extract_js_clause_symbols(node, source_bytes)
                    resolved = (
                        _resolve_relative_import(path, spec, repo_paths, extensions=js_exts)
                        if spec.startswith(".")
                        else _resolve_segment_import(spec, repo_paths, extensions=js_exts)
                    )
                    out.append(
                        ImportEdge(
                            source_path=path,
                            specifier=spec,
                            imported_symbols=syms,
                            resolved_path=resolved,
                        )
                    )
                continue

        if ntype == "call_expression":
            fn_node = node.child_by_field_name("function")
            args_node = node.child_by_field_name("arguments")
            if (
                fn_node is not None
                and fn_node.type == "identifier"
                and _decode(fn_node, source_bytes).strip() == "require"
                and args_node is not None
                and args_node.named_children
                and args_node.named_children[0].type == "string"
            ):
                spec = _strip_quotes(_decode(args_node.named_children[0], source_bytes))
                if spec:
                    resolved = (
                        _resolve_relative_import(path, spec, repo_paths, extensions=js_exts)
                        if spec.startswith(".")
                        else _resolve_segment_import(spec, repo_paths, extensions=js_exts)
                    )
                    out.append(ImportEdge(source_path=path, specifier=spec, resolved_path=resolved))
                    continue

        stack.extend(reversed(node.named_children))


def _extract_js_clause_symbols(node: Node, source_bytes: bytes) -> tuple[str, ...]:
    syms: list[str] = []
    stack: list[Node] = list(reversed(node.named_children))
    while stack:
        cur = stack.pop()
        if cur.type == "string":
            continue
        if cur.type in {"import_specifier", "export_specifier"}:
            name_node = cur.child_by_field_name("name")
            if name_node is not None:
                val = _decode(name_node, source_bytes).strip()
                if val:
                    syms.append(val)
            continue
        if (
            cur.type == "identifier"
            and cur.parent is not None
            and cur.parent.type == "import_clause"
        ):
            val = _decode(cur, source_bytes).strip()
            if val:
                syms.append(val)
            continue
        stack.extend(reversed(cur.named_children))
    return tuple(dict.fromkeys(syms))


def _python_relative_base(source_path: str, module_spec: str) -> str | None:
    dots = len(module_spec) - len(module_spec.lstrip("."))
    remainder = module_spec.lstrip(".").replace(".", "/")
    parent_parts = list(PurePosixPath(source_path).parent.parts)
    up = max(0, dots - 1)
    if up > len(parent_parts):
        return None
    base_parts = parent_parts[: len(parent_parts) - up]
    return "/".join([*base_parts, *([remainder] if remainder else [])])


def _resolve_python_submodule_only(
    source_path: str,
    module_spec: str,
    symbol: str,
    repo_paths: set[str],
) -> str | None:
    if not repo_paths or not module_spec or not symbol:
        return None
    if module_spec.startswith("."):
        rel_base = _python_relative_base(source_path, module_spec)
        if rel_base is None:
            return None
        prefix = f"{rel_base}/{symbol}" if rel_base else symbol
        for cand in (f"{prefix}.py", f"{prefix}/__init__.py"):
            cleaned = cand.strip("/")
            if cleaned in repo_paths:
                return cleaned
        return None

    rel = module_spec.replace(".", "/")
    for prefix in ("", "src/", "app/"):
        for cand in (f"{prefix}{rel}/{symbol}.py", f"{prefix}{rel}/{symbol}/__init__.py"):
            if cand in repo_paths:
                return cand
    return None


def _resolve_python_module_only(
    source_path: str,
    module_spec: str,
    repo_paths: set[str],
) -> str | None:
    if not repo_paths or not module_spec:
        return None
    if module_spec.startswith("."):
        rel_base = _python_relative_base(source_path, module_spec)
        if rel_base is None or not rel_base:
            return None
        for cand in (f"{rel_base}.py", f"{rel_base}/__init__.py"):
            cleaned = cand.strip("/")
            if cleaned in repo_paths:
                return cleaned
        return None

    rel = module_spec.replace(".", "/")
    for prefix in ("", "src/", "app/"):
        for cand in (f"{prefix}{rel}.py", f"{prefix}{rel}/__init__.py"):
            if cand in repo_paths:
                return cand
    return None


def _resolve_relative_import(
    source_path: str,
    specifier: str,
    repo_paths: set[str],
    *,
    extensions: tuple[str, ...],
) -> str | None:
    if not repo_paths:
        return None
    base_dir = PurePosixPath(source_path).parent
    combined_parts: list[str] = []
    for token in (base_dir / specifier).parts:
        if token in {"", "."}:
            continue
        if token == "..":
            if combined_parts:
                combined_parts.pop()
            continue
        combined_parts.append(token)
    joined = "/".join(combined_parts)
    if joined in repo_paths:
        return joined
    for ext in extensions:
        if f"{joined}{ext}" in repo_paths:
            return f"{joined}{ext}"
        if f"{joined}/index{ext}" in repo_paths:
            return f"{joined}/index{ext}"
    return None


def _resolve_c_include(source_path: str, spec: str, repo_paths: set[str]) -> str | None:
    if not repo_paths:
        return None
    rel_dir = PurePosixPath(source_path).parent.as_posix()
    candidates = [
        f"{rel_dir}/{spec}" if rel_dir != "." else spec,
        spec,
        f"include/{spec}",
        f"src/{spec}",
    ]
    for cand in candidates:
        cleaned = _norm_posix(cand)
        if cleaned in repo_paths:
            return cleaned
    return None


def _resolve_segment_import(
    specifier: str,
    repo_paths: set[str],
    *,
    extensions: tuple[str, ...],
) -> str | None:
    if not repo_paths or not specifier:
        return None
    cleaned = specifier.strip("/")
    for ext in extensions:
        exact = cleaned if cleaned.endswith(ext) else f"{cleaned}{ext}"
        if exact in repo_paths:
            return exact
        suffix = f"/{exact}"
        matches = sorted(p for p in repo_paths if p.endswith(suffix))
        if len(matches) == 1:
            return matches[0]
    # Go package directory imports match files inside the target directory.
    dir_suffix = f"/{cleaned}/"
    dir_matches = sorted(
        p
        for p in repo_paths
        if (p.startswith(f"{cleaned}/") or dir_suffix in f"/{p}")
        and any(p.endswith(ext) for ext in extensions)
        and not p.endswith("_test.go")
    )
    if dir_matches:
        return dir_matches[0]
    return None


# ---------------------------------------------------------------------------
# PR target extraction helpers
# ---------------------------------------------------------------------------


def _extract_pr_graph_targets(
    graph: CodeGraph,
    pr: Any,
) -> tuple[list[str], list[SymbolNode], list[str]]:
    files = getattr(pr, "files", None)
    if not isinstance(files, list):
        return [], [], []

    changed_paths: list[str] = []
    touched_nodes: list[SymbolNode] = []
    seen_node_ids: set[str] = set()
    diff_symbols: list[str] = []

    for file_ in files:
        path = _norm_posix(str(getattr(file_, "path", "") or ""))
        if not path:
            continue
        changed_paths.append(path)
        touched_lines: set[int] = set()
        for hunk in getattr(file_, "hunks", None) or []:
            new_line = int(getattr(hunk, "new_start", 1) or 1)
            for line in getattr(hunk, "lines", None) or []:
                kind = str(getattr(line, "kind", ""))
                text = str(getattr(line, "text", "") or "")
                if kind in {"addition", "deletion"}:
                    touched_lines.add(max(1, new_line))
                    for pattern in _DIFF_SYMBOL_PATTERNS:
                        match = pattern.match(text)
                        if match:
                            diff_symbols.append(match.group(1))
                if kind in {"addition", "context"}:
                    new_line += 1

        for sym in graph.symbols_at_lines(path, touched_lines):
            if sym.symbol_id not in seen_node_ids:
                seen_node_ids.add(sym.symbol_id)
                touched_nodes.append(sym)

    return (
        list(dict.fromkeys(changed_paths)),
        touched_nodes,
        list(dict.fromkeys(diff_symbols)),
    )


def _normalize_language(language: str | None, path: Path) -> str | None:
    if path.suffix.lower() == ".tsx":
        return "tsx"
    if language == "c_sharp":
        return "csharp"
    return language


def _decode(node: Node, source_bytes: bytes) -> str:
    return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _norm_posix(path: str) -> str:
    cleaned = path.replace("\\", "/").strip()
    parts: list[str] = []
    for token in cleaned.split("/"):
        if token in {"", "."}:
            continue
        if token == "..":
            if parts:
                parts.pop()
            continue
        parts.append(token)
    return "/".join(parts)
