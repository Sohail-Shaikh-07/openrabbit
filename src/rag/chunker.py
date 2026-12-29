"""Chunking engine for the OpenRabbit RAG pipeline.

Converts raw :class:`~rag.scanner.FileRecord` objects into vector-store-ready
:class:`Chunk` instances. Three strategies are implemented:

* **AST chunking** (12 languages: Python, JavaScript, TypeScript, TSX, Go,
  Rust, Java, C, C++, C#, Ruby, PHP) -- top-level functions, methods, classes,
  structs, interfaces, traits, and impl blocks are extracted via Tree-sitter.
  Each becomes its own chunk so that retrieval returns semantically complete
  units of code.

* **Section chunking** (Markdown) -- the text is split on ATX headings
  (``#``, ``##``, ...). Sections that exceed the window size are further split
  with a configurable overlap so that no context is lost at section boundaries.

* **Pass-through** for documentation file kinds that are not Markdown and for
  rules files: they fall through to section chunking since the content is
  almost always structured text.

Files classified as :attr:`~rag.scanner.FileKind.other` are returned as an
empty list; the retriever has no use for binary or lock files.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tree_sitter import Node

from rag.scanner import FileKind, FileRecord

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------

_CHUNK_WINDOW = 1000
_CHUNK_OVERLAP = 150

SUPPORTED_AST_LANGUAGES: frozenset[str] = frozenset(
    {
        "python",
        "javascript",
        "typescript",
        "tsx",
        "go",
        "rust",
        "java",
        "c",
        "cpp",
        "csharp",
        "ruby",
        "php",
    }
)
_AST_LANGUAGES = SUPPORTED_AST_LANGUAGES


class ChunkKind(StrEnum):
    """Classification for a :class:`Chunk`."""

    function = "function"
    klass = "class"
    section = "section"


@dataclass(frozen=True)
class Chunk:
    """One unit of content ready to be embedded."""

    source_path: Path
    kind: ChunkKind
    name: str
    text: str
    language: str | None = None
    byte_span: tuple[int, int] = field(default_factory=lambda: (0, 0))
    metadata: dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Main chunker
# ---------------------------------------------------------------------------


class Chunker:
    """Converts a :class:`~rag.scanner.FileRecord` into a list of :class:`Chunk` objects."""

    def chunk(self, record: FileRecord) -> list[Chunk]:
        """Return chunks for *record*."""
        if record.kind is FileKind.other:
            return []

        try:
            text = record.absolute_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            logger.warning("cannot read %s", record.absolute_path)
            return []

        if not text.strip():
            return []

        normalized_lang = _normalize_ast_language(record.language, record.path)
        if (
            record.kind in (FileKind.source, FileKind.tests)
            and normalized_lang in SUPPORTED_AST_LANGUAGES
        ):
            return _ast_chunks(text, record, parser_language=normalized_lang)

        suffix = record.path.suffix.lower()
        if suffix in {".md", ".mdx", ".rst"}:
            return _markdown_chunks(text, record)

        return [
            Chunk(
                source_path=record.path,
                kind=ChunkKind.section,
                name=record.path.name,
                text=text,
                language=record.language,
                byte_span=(0, len(text.encode())),
                metadata=dict(record.metadata),
            )
        ]


# ---------------------------------------------------------------------------
# AST chunking (12 languages)
# ---------------------------------------------------------------------------

_FUNCTION_NODE_TYPES: frozenset[str] = frozenset(
    {
        "function_definition",  # Python, C, C++, PHP
        "function_declaration",  # JS, TS, TSX, Go
        "method_definition",  # JS, TS, TSX
        "method_declaration",  # Go, Java, C#, PHP
        "constructor_declaration",  # Java, C#
        "function_item",  # Rust
        "method",  # Ruby
        "singleton_method",  # Ruby
    }
)

_CLASS_NODE_TYPES: frozenset[str] = frozenset(
    {
        "class_definition",  # Python
        "class_declaration",  # JS, TS, TSX, Java, C#, PHP
        "interface_declaration",  # TS, TSX, Java, C#, PHP
        "enum_declaration",  # TS, TSX, Java, C#, PHP
        "record_declaration",  # Java, C#
        "trait_declaration",  # PHP
        "struct_declaration",  # C#
        "struct_item",  # Rust
        "enum_item",  # Rust
        "trait_item",  # Rust
        "impl_item",  # Rust
        "class",  # Ruby
    }
)

_CONTAINER_NODE_TYPES: frozenset[str] = frozenset(
    {
        "export_statement",
        "namespace_definition",
        "namespace_declaration",
        "file_scoped_namespace_declaration",
        "declaration_list",
        "mod_item",
        "module",
        "body_statement",
    }
)

_ARROW_FUNCTION_TYPES: frozenset[str] = frozenset({"arrow_function", "function_expression"})
_VARIABLE_DECLARATOR_TYPE = "variable_declarator"
_LEXICAL_DECLARATION_TYPES: frozenset[str] = frozenset(
    {"lexical_declaration", "variable_declaration"}
)


def _normalize_ast_language(language: str | None, path: Path) -> str | None:
    if path.suffix.lower() == ".tsx":
        return "tsx"
    if language == "c_sharp":
        return "csharp"
    return language


def _get_parser(language: str) -> Any:
    """Return a Tree-sitter parser for *language*."""
    from tree_sitter_language_pack import get_parser

    return get_parser(language)


def get_ast_parser(language: str) -> Any:
    """Return a Tree-sitter parser for a normalized AST *language* name."""
    return _get_parser(language)


def normalize_ast_language(language: str | None, path: Path) -> str | None:
    """Map scanner language names and suffixes onto Tree-sitter parser names."""
    return _normalize_ast_language(language, path)


def node_display_name(node: Node, source_bytes: bytes) -> str:
    """Return a human-readable definition name for a Tree-sitter *node*."""
    return _node_name(node, source_bytes)


def _decode(node: Node, source_bytes: bytes) -> str:
    return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _extract_c_declarator_name(node: Node, source_bytes: bytes) -> str | None:
    current: Node | None = node.child_by_field_name("declarator")
    visited = 0
    while current is not None and visited < 8:
        visited += 1
        if current.type in {
            "identifier",
            "field_identifier",
            "qualified_identifier",
            "destructor_name",
        }:
            return _decode(current, source_bytes)
        nxt = current.child_by_field_name("declarator")
        if nxt is not None:
            current = nxt
            continue
        name_field = current.child_by_field_name("name")
        if name_field is not None:
            return _decode(name_field, source_bytes)
        break
    return None


def _node_name(node: Node, source_bytes: bytes) -> str:
    """Extract a human-readable name from a Tree-sitter node across 12 languages."""
    name_field = node.child_by_field_name("name")
    if name_field is not None:
        return _decode(name_field, source_bytes)

    type_field = node.child_by_field_name("type")
    if node.type == "impl_item" and type_field is not None:
        return _decode(type_field, source_bytes)

    c_name = _extract_c_declarator_name(node, source_bytes)
    if c_name:
        return c_name

    name_types = (
        "identifier",
        "property_identifier",
        "type_identifier",
        "field_identifier",
        "constant",
        "name",
    )
    for child in node.children:
        if child.type in name_types:
            return _decode(child, source_bytes)
    return "<anonymous>"


def _ast_chunks(text: str, record: FileRecord, *, parser_language: str) -> list[Chunk]:
    """Parse *text* with Tree-sitter and return one chunk per top-level definition."""
    try:
        parser = _get_parser(parser_language)
    except Exception:
        logger.exception("failed to load Tree-sitter parser for %s", parser_language)
        return []

    source_bytes = text.encode("utf-8")
    tree = parser.parse(source_bytes)
    root = tree.root_node

    chunks: list[Chunk] = []
    _walk_top_level(root, source_bytes, record, chunks)
    return chunks


def _walk_top_level(node: Node, source_bytes: bytes, record: FileRecord, out: list[Chunk]) -> None:
    """Walk top-level definitions (unwrapping module/namespace/export wrappers)."""
    for child in node.named_children:
        node_type: str = child.type

        if node_type == "decorated_definition":
            _handle_decorated_definition(child, source_bytes, record, out)
            continue

        if node_type == "template_declaration":
            _handle_template_declaration(child, source_bytes, record, out)
            continue

        if node_type in _FUNCTION_NODE_TYPES:
            name = _node_name(child, source_bytes)
            out.append(_make_code_chunk(child, name, ChunkKind.function, source_bytes, record))
            continue

        if node_type in _CLASS_NODE_TYPES:
            name = _node_name(child, source_bytes)
            out.append(_make_code_chunk(child, name, ChunkKind.klass, source_bytes, record))
            continue

        if node_type in {"struct_specifier", "class_specifier"}:
            if child.child_by_field_name("body") is not None:
                name = _node_name(child, source_bytes)
                out.append(_make_code_chunk(child, name, ChunkKind.klass, source_bytes, record))
            continue

        if node_type == "type_declaration":
            _handle_go_type_declaration(child, source_bytes, record, out)
            continue

        if node_type in _LEXICAL_DECLARATION_TYPES:
            _handle_lexical_declaration(child, source_bytes, record, out)
            continue

        if node_type == "expression_statement":
            _handle_expression_statement(child, source_bytes, record, out)
            continue

        if node_type in _CONTAINER_NODE_TYPES:
            _walk_top_level(child, source_bytes, record, out)


def _handle_decorated_definition(
    node: Node,
    source_bytes: bytes,
    record: FileRecord,
    out: list[Chunk],
) -> None:
    definition = node.child_by_field_name("definition")
    if definition is None:
        return
    if definition.type in _FUNCTION_NODE_TYPES:
        out.append(
            _make_code_chunk(
                node,
                _node_name(definition, source_bytes),
                ChunkKind.function,
                source_bytes,
                record,
            )
        )
    elif definition.type in _CLASS_NODE_TYPES:
        out.append(
            _make_code_chunk(
                node,
                _node_name(definition, source_bytes),
                ChunkKind.klass,
                source_bytes,
                record,
            )
        )


def _handle_template_declaration(
    node: Node,
    source_bytes: bytes,
    record: FileRecord,
    out: list[Chunk],
) -> None:
    for child in node.named_children:
        if child.type in _FUNCTION_NODE_TYPES:
            out.append(
                _make_code_chunk(
                    node,
                    _node_name(child, source_bytes),
                    ChunkKind.function,
                    source_bytes,
                    record,
                )
            )
            return
        if child.type in _CLASS_NODE_TYPES or (
            child.type in {"struct_specifier", "class_specifier"}
            and child.child_by_field_name("body") is not None
        ):
            out.append(
                _make_code_chunk(
                    node,
                    _node_name(child, source_bytes),
                    ChunkKind.klass,
                    source_bytes,
                    record,
                )
            )
            return


def _handle_go_type_declaration(
    node: Node,
    source_bytes: bytes,
    record: FileRecord,
    out: list[Chunk],
) -> None:
    for child in node.children:
        if child.type == "type_spec":
            name = _node_name(child, source_bytes)
            out.append(_make_code_chunk(node, name, ChunkKind.klass, source_bytes, record))
            return


def _handle_lexical_declaration(
    node: Node,
    source_bytes: bytes,
    record: FileRecord,
    out: list[Chunk],
) -> None:
    """Extract arrow/function expressions from ``const/let/var name = () => ...``."""
    for child in node.children:
        if child.type == _VARIABLE_DECLARATOR_TYPE:
            name = _node_name(child, source_bytes)
            for sub in child.children:
                if sub.type in _ARROW_FUNCTION_TYPES:
                    out.append(
                        _make_code_chunk(node, name, ChunkKind.function, source_bytes, record)
                    )
                    return


def _handle_expression_statement(
    node: Node,
    source_bytes: bytes,
    record: FileRecord,
    out: list[Chunk],
) -> None:
    """Extract arrow functions from expression statements."""
    for child in node.children:
        if child.type == "assignment_expression":
            name_node: Node | None = None
            has_arrow = False
            for sub in child.children:
                if sub.type == "identifier" and name_node is None:
                    name_node = sub
                if sub.type in _ARROW_FUNCTION_TYPES:
                    has_arrow = True
            if has_arrow and name_node is not None:
                name = _decode(name_node, source_bytes)
                out.append(_make_code_chunk(node, name, ChunkKind.function, source_bytes, record))


def _make_code_chunk(
    node: Node,
    name: str,
    kind: ChunkKind,
    source_bytes: bytes,
    record: FileRecord,
) -> Chunk:
    start: int = node.start_byte
    end: int = node.end_byte
    text = source_bytes[start:end].decode("utf-8", errors="replace")
    return Chunk(
        source_path=record.path,
        kind=kind,
        name=name,
        text=text,
        language=record.language,
        byte_span=(start, end),
        metadata=dict(record.metadata),
    )


# ---------------------------------------------------------------------------
# Markdown section chunking
# ---------------------------------------------------------------------------

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)", re.MULTILINE)


def _markdown_chunks(text: str, record: FileRecord) -> list[Chunk]:
    """Split Markdown text on ATX headings."""
    boundaries = list(_HEADING_RE.finditer(text))

    if not boundaries:
        return _split_section(text, "document", 0, record)

    chunks: list[Chunk] = []
    for i, match in enumerate(boundaries):
        heading_text = match.group(2).strip()
        start = match.start()
        end = boundaries[i + 1].start() if i + 1 < len(boundaries) else len(text)
        section_text = text[start:end]
        chunks.extend(_split_section(section_text, heading_text, start, record))

    return chunks


def _split_section(text: str, name: str, byte_offset: int, record: FileRecord) -> list[Chunk]:
    """Return one or more :class:`Chunk` objects for a single section."""
    if len(text) <= _CHUNK_WINDOW:
        if not text.strip():
            return []
        return [
            Chunk(
                source_path=record.path,
                kind=ChunkKind.section,
                name=name,
                text=text,
                language=None,
                byte_span=(byte_offset, byte_offset + len(text.encode())),
                metadata=dict(record.metadata),
            )
        ]

    chunks: list[Chunk] = []
    pos = 0
    while pos < len(text):
        window = text[pos : pos + _CHUNK_WINDOW]
        if not window.strip():
            break
        chunk_start = byte_offset + len(text[:pos].encode())
        chunk_end = chunk_start + len(window.encode())
        chunks.append(
            Chunk(
                source_path=record.path,
                kind=ChunkKind.section,
                name=name,
                text=window,
                language=None,
                byte_span=(chunk_start, chunk_end),
                metadata=dict(record.metadata),
            )
        )
        pos += _CHUNK_WINDOW - _CHUNK_OVERLAP
        if pos + _CHUNK_OVERLAP >= len(text):
            break

    return chunks
