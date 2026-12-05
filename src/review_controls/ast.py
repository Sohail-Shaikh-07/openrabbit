"""Tree-sitter symbol extraction for AST-scoped review instructions across 12 languages."""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from tree_sitter import Node
from tree_sitter_language_pack import get_parser

from configs.schema import AstInstruction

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


class AstSymbolKind(StrEnum):
    """Kinds of source symbols supported by AST review instructions."""

    function = "function"
    method = "method"
    klass = "class"


class AstParseError(ValueError):
    """Raised when Tree-sitter cannot parse the complete source tree."""


@dataclass(frozen=True)
class AstSymbol:
    """A named source symbol with a one-based inclusive line span."""

    language: str
    kind: AstSymbolKind
    name: str
    start_line: int
    end_line: int


@dataclass(frozen=True)
class AstInstructionMatch:
    """One AST instruction that applies to a changed source symbol."""

    rule_index: int
    path: str
    symbol: AstSymbol
    instructions: str


_CLASS_NODES: frozenset[str] = frozenset(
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
        "class",  # Ruby (named AST node)
    }
)

_METHOD_CONTEXT_NODES: frozenset[str] = _CLASS_NODES | frozenset(
    {
        "impl_item",
        "struct_specifier",
        "class_specifier",
        "module",
    }
)

_SUFFIX_TO_LANGUAGE: dict[str, str] = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".hxx": "cpp",
    ".cs": "csharp",
    ".rb": "ruby",
    ".php": "php",
}


def language_for_path(path: str) -> str | None:
    """Return the supported Tree-sitter language identifier for a file path."""
    return _SUFFIX_TO_LANGUAGE.get(Path(path).suffix.lower())


def _parser_language_for_path(path: str, language: str) -> str:
    if Path(path).suffix.lower() == ".tsx":
        return "tsx"
    return "csharp" if language == "c_sharp" else language


def extract_ast_symbols(
    source: str,
    language: str,
    *,
    parser_language: str | None = None,
) -> list[AstSymbol]:
    """Extract supported named symbols from source in source order."""
    normalized = "csharp" if language == "c_sharp" else language
    if normalized not in SUPPORTED_AST_LANGUAGES:
        return []
    grammar = parser_language or normalized
    parser = get_parser(grammar)
    source_bytes = source.encode("utf-8")
    root = parser.parse(source_bytes).root_node
    if root.has_error:
        raise AstParseError
    symbols: list[AstSymbol] = []
    _walk(root, source_bytes, normalized, symbols, inside_class=False)
    return symbols


def added_lines(file_: Any) -> frozenset[int]:
    """Return one-based new-file line numbers represented by additions."""
    changed: set[int] = set()
    for hunk in getattr(file_, "hunks", []):
        new_line = hunk.new_start
        for line in hunk.lines:
            if line.kind == "addition":
                changed.add(new_line)
                new_line += 1
            elif line.kind == "context":
                new_line += 1
    return frozenset(changed)


def match_ast_instructions(
    file_: Any,
    rules: list[AstInstruction],
) -> list[AstInstructionMatch]:
    """Match AST instructions whose constraints cover an added source line."""
    path = str(getattr(file_, "path", ""))
    source = getattr(file_, "source_text", None)
    language = language_for_path(path)
    additions = added_lines(file_)
    if not source or language is None or not additions:
        return []

    parser_lang = _parser_language_for_path(path, language)
    symbols = extract_ast_symbols(source, language, parser_language=parser_lang)
    accepted_rule_langs = {language, parser_lang}

    matches: list[AstInstructionMatch] = []
    seen: set[tuple[int, str, AstSymbolKind, str, int, int]] = set()
    for rule_index, rule in enumerate(rules):
        if not _matches_repository_path(path, rule.path):
            continue
        if rule.languages and not (accepted_rule_langs & set(rule.languages)):
            continue
        for symbol in symbols:
            if symbol.kind.value not in rule.symbols:
                continue
            if not fnmatch.fnmatchcase(symbol.name, rule.name_pattern):
                continue
            if not any(symbol.start_line <= line <= symbol.end_line for line in additions):
                continue
            key = (
                rule_index,
                path,
                symbol.kind,
                symbol.name,
                symbol.start_line,
                symbol.end_line,
            )
            if key in seen:
                continue
            seen.add(key)
            matches.append(
                AstInstructionMatch(
                    rule_index=rule_index,
                    path=path,
                    symbol=symbol,
                    instructions=rule.instructions,
                )
            )
    return matches


def _decode(node: Node, source_bytes: bytes) -> str:
    return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _extract_c_declarator_info(node: Node, source_bytes: bytes) -> tuple[str | None, bool]:
    """Return ``(symbol_name, is_qualified_method)`` for a C/C++ function_definition."""
    current: Node | None = node.child_by_field_name("declarator")
    visited = 0
    while current is not None and visited < 8:
        visited += 1
        if current.type in {"identifier", "field_identifier", "destructor_name"}:
            return _decode(current, source_bytes), current.type in {
                "field_identifier",
                "destructor_name",
            }
        if current.type == "qualified_identifier":
            name_part = current.child_by_field_name("name")
            while name_part is not None and name_part.type == "qualified_identifier":
                name_part = name_part.child_by_field_name("name")
            return _decode(name_part or current, source_bytes), True
        nxt = current.child_by_field_name("declarator")
        if nxt is not None:
            current = nxt
            continue
        break
    return None, False


def _node_name(node: Node, source_bytes: bytes) -> str:
    name = node.child_by_field_name("name")
    if name is not None:
        return _decode(name, source_bytes)
    c_name, _ = _extract_c_declarator_info(node, source_bytes)
    if c_name:
        return c_name
    for child in node.children:
        if child.type in {
            "identifier",
            "property_identifier",
            "type_identifier",
            "field_identifier",
            "constant",
            "name",
        }:
            return _decode(child, source_bytes)
    return "<anonymous>"


def _is_callable_function_declarator(node: Node) -> bool:
    value = node.child_by_field_name("value")
    while value is not None and value.type in {
        "parenthesized_expression",
        "as_expression",
        "satisfies_expression",
        "type_assertion",
    }:
        named_children = value.named_children
        if not named_children:
            return False
        value = named_children[-1] if value.type == "type_assertion" else named_children[0]
    return value is not None and value.type in {"arrow_function", "function_expression"}


def _is_class_method(node: Node) -> bool:
    parent = node.parent
    return parent is not None and parent.type == "class_body"


def _append_symbol(
    out: list[AstSymbol],
    *,
    node: Node,
    language: str,
    kind: AstSymbolKind,
    source_bytes: bytes,
    name_override: str | None = None,
) -> None:
    out.append(
        AstSymbol(
            language=language,
            kind=kind,
            name=name_override or _node_name(node, source_bytes),
            start_line=node.start_point.row + 1,
            end_line=node.end_point.row + 1,
        )
    )


def _walk(
    node: Node,
    source_bytes: bytes,
    language: str,
    out: list[AstSymbol],
    *,
    inside_class: bool,
) -> None:
    stack: list[tuple[Node, bool]] = [
        (child, inside_class) for child in reversed(node.named_children)
    ]
    while stack:
        current, current_inside_class = stack.pop()
        if not current.is_named:
            continue
        ctype = current.type
        child_inside_class = current_inside_class and ctype not in {
            "function_definition",
            "function_declaration",
            "function_item",
        }

        if ctype in _CLASS_NODES:
            _append_symbol(
                out,
                node=current,
                language=language,
                kind=AstSymbolKind.klass,
                source_bytes=source_bytes,
            )
            child_inside_class = True
        elif ctype in {"struct_specifier", "class_specifier"}:
            if current.child_by_field_name("body") is not None:
                _append_symbol(
                    out,
                    node=current,
                    language=language,
                    kind=AstSymbolKind.klass,
                    source_bytes=source_bytes,
                )
                child_inside_class = True
        elif ctype == "type_spec":
            _append_symbol(
                out,
                node=current,
                language=language,
                kind=AstSymbolKind.klass,
                source_bytes=source_bytes,
            )
        elif ctype in _METHOD_CONTEXT_NODES:
            child_inside_class = True
        elif ctype == "function_definition":
            c_name, is_qualified = _extract_c_declarator_info(current, source_bytes)
            is_method = current_inside_class or is_qualified
            _append_symbol(
                out,
                node=current,
                language=language,
                kind=AstSymbolKind.method if is_method else AstSymbolKind.function,
                source_bytes=source_bytes,
                name_override=c_name if language in {"c", "cpp"} and c_name else None,
            )
        elif ctype in {"function_declaration", "local_function_statement"}:
            _append_symbol(
                out,
                node=current,
                language=language,
                kind=AstSymbolKind.function,
                source_bytes=source_bytes,
            )
        elif ctype == "function_item":
            _append_symbol(
                out,
                node=current,
                language=language,
                kind=AstSymbolKind.method if current_inside_class else AstSymbolKind.function,
                source_bytes=source_bytes,
            )
        elif ctype == "method_definition":
            _append_symbol(
                out,
                node=current,
                language=language,
                kind=(
                    AstSymbolKind.method if _is_class_method(current) else AstSymbolKind.function
                ),
                source_bytes=source_bytes,
            )
        elif ctype in {"method_declaration", "constructor_declaration"}:
            _append_symbol(
                out,
                node=current,
                language=language,
                kind=AstSymbolKind.method,
                source_bytes=source_bytes,
            )
        elif ctype in {"method", "singleton_method"}:
            _append_symbol(
                out,
                node=current,
                language=language,
                kind=AstSymbolKind.method if current_inside_class else AstSymbolKind.function,
                source_bytes=source_bytes,
            )
        elif ctype == "variable_declarator" and _is_callable_function_declarator(current):
            _append_symbol(
                out,
                node=current,
                language=language,
                kind=AstSymbolKind.function,
                source_bytes=source_bytes,
            )
        stack.extend((child, child_inside_class) for child in reversed(current.named_children))


def _matches_repository_path(path: str, pattern: str) -> bool:
    path_parts = _repository_path_parts(path)
    pattern_parts = _repository_path_parts(pattern)
    stack = [(0, 0)]
    seen: set[tuple[int, int]] = set()

    while stack:
        pattern_index, path_index = stack.pop()
        state = (pattern_index, path_index)
        if state in seen:
            continue
        seen.add(state)
        if pattern_index == len(pattern_parts):
            if path_index == len(path_parts):
                return True
            continue

        part = pattern_parts[pattern_index]
        if part == "**":
            stack.append((pattern_index + 1, path_index))
            if path_index < len(path_parts):
                stack.append((pattern_index, path_index + 1))
        elif path_index < len(path_parts) and fnmatch.fnmatchcase(path_parts[path_index], part):
            stack.append((pattern_index + 1, path_index + 1))
    return False


def _repository_path_parts(value: str) -> list[str]:
    normalized = value.replace("\\", "/")
    return normalized.split("/") if normalized else []
