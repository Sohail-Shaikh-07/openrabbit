"""Deterministic AST Code Health analyzer (OP-200).

Tree-sitter based maintainability checks across the 12 supported AST languages
(Python, JavaScript, TypeScript, TSX, Go, Rust, Java, C, C++, C#, Ruby, PHP):

* ``HLTH001``: McCabe cyclomatic complexity per function above a threshold.
* ``HLTH002``: SonarQube-style cognitive complexity per function above a
  threshold (structural increments, nesting increments, hybrid ``else``/``elif``
  increments, boolean operator sequences, and labeled jumps).
* ``HLTH003``: Newly added exported/public symbols that nothing references,
  resolved through :class:`~rag.code_graph.CodeGraph` callers and import edges
  plus a repository identifier index.
* ``HLTH004``: Token-normalized Type-1/Type-2 duplicated code blocks found with
  a polynomial rolling hash over identifier/literal-normalized token streams.

Rule taxonomy and default thresholds follow SonarQube's
``cognitive-complexity`` specification and CPD duplication settings, adapted
for PR-scoped review like CodeAnt AI and Macroscope.
"""

from __future__ import annotations

import logging
import re
import time
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from agents.models import Finding, Severity
from quality.models import ToolDiagnostic, ToolRunResult, ToolStatus
from security_engine.diff_utils import (
    extract_added_lines,
    extract_file_path,
    normalize_repo_rel_path,
)
from security_engine.models import SecurityRuleMetadata

if TYPE_CHECKING:
    from tree_sitter import Node

    from rag.code_graph import CodeGraph

logger = logging.getLogger(__name__)

MAX_CODE_HEALTH_FILE_BYTES = 1024 * 1024

# ---------------------------------------------------------------------------
# Rule catalog
# ---------------------------------------------------------------------------

RULE_CYCLOMATIC_COMPLEXITY = SecurityRuleMetadata(
    rule_id="HLTH001",
    slug="function-cyclomatic-complexity",
    title="Function Cyclomatic Complexity Too High",
    severity=Severity.medium,
    cwe_ids=("CWE-1121",),
    soc2_controls=("CC8.1",),
    remediation=(
        "Split the function into smaller single-purpose helpers, replace long "
        "conditional chains with lookup tables or polymorphism, and return early."
    ),
)

RULE_COGNITIVE_COMPLEXITY = SecurityRuleMetadata(
    rule_id="HLTH002",
    slug="function-cognitive-complexity",
    title="Function Cognitive Complexity Too High",
    severity=Severity.medium,
    cwe_ids=("CWE-1121",),
    soc2_controls=("CC8.1",),
    remediation=(
        "Reduce nesting with guard clauses, extract nested loops and conditionals "
        "into named helpers, and simplify mixed boolean operator chains."
    ),
)

RULE_DEAD_EXPORT = SecurityRuleMetadata(
    rule_id="HLTH003",
    slug="unused-exported-symbol",
    title="Exported Symbol Is Never Referenced",
    severity=Severity.low,
    cwe_ids=("CWE-561",),
    soc2_controls=("CC8.1",),
    remediation=(
        "Remove the unused symbol, make it private, or wire it into the caller "
        "that was meant to use it."
    ),
)

RULE_DUPLICATED_BLOCK = SecurityRuleMetadata(
    rule_id="HLTH004",
    slug="duplicated-code-block",
    title="Duplicated Code Block",
    severity=Severity.medium,
    cwe_ids=("CWE-1041",),
    soc2_controls=("CC8.1",),
    remediation=(
        "Extract the shared logic into one reusable function or module and call it "
        "from both locations."
    ),
)

ALL_CODE_HEALTH_RULES: tuple[SecurityRuleMetadata, ...] = (
    RULE_CYCLOMATIC_COMPLEXITY,
    RULE_COGNITIVE_COMPLEXITY,
    RULE_DEAD_EXPORT,
    RULE_DUPLICATED_BLOCK,
)


@dataclass(frozen=True)
class CodeHealthConfig:
    """Thresholds for deterministic code health rules."""

    max_cyclomatic: int = 15
    max_cognitive: int = 15
    min_duplicate_tokens: int = 80
    min_duplicate_lines: int = 8
    max_file_bytes: int = MAX_CODE_HEALTH_FILE_BYTES

    def __post_init__(self) -> None:
        for name in ("max_cyclomatic", "max_cognitive", "min_duplicate_tokens"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be >= 1")
        if self.min_duplicate_lines < 1:
            raise ValueError("min_duplicate_lines must be >= 1")


@dataclass(frozen=True)
class FunctionMetrics:
    """Complexity metrics for one function, method, or top-level anonymous function."""

    name: str
    file: str
    language: str
    start_line: int
    end_line: int
    cyclomatic: int
    cognitive: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "file": self.file,
            "language": self.language,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "cyclomatic": self.cyclomatic,
            "cognitive": self.cognitive,
        }


@dataclass(frozen=True)
class DuplicateBlock:
    """One duplicated token run and the earlier location it copies."""

    file: str
    start_line: int
    end_line: int
    other_file: str
    other_start_line: int
    other_end_line: int
    token_count: int


@dataclass(frozen=True)
class CodeHealthDetection:
    """One deterministic code health rule violation."""

    rule: SecurityRuleMetadata
    file: str
    line: int
    detail: str
    resource: str = ""
    metric_value: int = 0
    threshold: int = 0
    related_lines: tuple[int, ...] = ()

    def matching_diff_line(self, added_lines: set[int]) -> int | None:
        """Return the reported line if touched, else the earliest touched related line."""
        if self.line in added_lines:
            return self.line
        overlaps = [ln for ln in self.related_lines if ln in added_lines]
        return min(overlaps) if overlaps else None

    def to_finding(self) -> Finding:
        resource_prefix = f"In `{self.resource}`: " if self.resource else ""
        compliance = self.rule.format_compliance_tags()
        reason_parts = [f"{resource_prefix}{self.detail.strip().rstrip('.')}."]
        if compliance:
            reason_parts.append(f"Compliance: {compliance}.")
        return Finding(
            severity=self.rule.severity,
            category="architecture",
            file=self.file,
            line=self.line,
            confidence=0.93,
            title=f"{self.rule.title} [{self.rule.rule_id}]",
            reason=" ".join(reason_parts),
            suggestion=self.rule.remediation,
            fix="",
        )

    def to_tool_diagnostic(self) -> ToolDiagnostic:
        resource_prefix = f"[{self.resource}] " if self.resource else ""
        return ToolDiagnostic(
            severity=self.rule.severity.name,
            message=f"{resource_prefix}{self.detail}",
            file=self.file,
            line=self.line,
            column=1,
            code=self.rule.rule_id,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule.rule_id,
            "slug": self.rule.slug,
            "title": self.rule.title,
            "severity": self.rule.severity.name,
            "file": self.file,
            "line": self.line,
            "resource": self.resource,
            "detail": self.detail,
            "metric_value": self.metric_value,
            "threshold": self.threshold,
            "cwe_ids": list(self.rule.cwe_ids),
            "soc2_controls": list(self.rule.soc2_controls),
            "remediation": self.rule.remediation,
        }


@dataclass(frozen=True)
class _SourceUnit:
    """A parsed source file ready for analysis."""

    path: str
    language: str
    text: str
    source_bytes: bytes
    root: Node
    is_test: bool


_INLINE_HEALTH_ALLOWLIST_MARKERS: tuple[str, ...] = (
    "openrabbit: ignore-health",
    "openrabbit: allowlist health",
    "nosonar",
    "noqa: c901",
)

_PASSIVE_PYTHON_DECORATORS: frozenset[str] = frozenset(
    {
        "dataclass",
        "abstractmethod",
        "overload",
        "deprecated",
        "lru_cache",
        "cache",
        "total_ordering",
        "final",
        "runtime_checkable",
    }
)

_STRING_LITERAL_TYPES: frozenset[str] = frozenset(
    {
        "string",
        "string_literal",
        "raw_string_literal",
        "interpreted_string_literal",
        "char_literal",
        "character_literal",
        "rune_literal",
        "encapsed_string",
        "template_string",
        "verbatim_string_literal",
        "interpolated_string_expression",
    }
)

_SCALAR_LITERAL_TYPES: frozenset[str] = frozenset(
    {
        "integer",
        "integer_literal",
        "decimal_integer_literal",
        "hex_integer_literal",
        "octal_integer_literal",
        "binary_integer_literal",
        "float",
        "float_literal",
        "decimal_floating_point_literal",
        "number",
        "number_literal",
        "real_literal",
        "true",
        "false",
        "boolean_literal",
        "nil",
        "null",
        "null_literal",
        "none",
    }
)

# ---------------------------------------------------------------------------
# Node taxonomy
# ---------------------------------------------------------------------------

_NAMED_FUNCTION_TYPES: frozenset[str] = frozenset(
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
_ANONYMOUS_FUNCTION_TYPES: frozenset[str] = frozenset(
    {
        "arrow_function",
        "function_expression",
        "function",
        "lambda",
        "lambda_expression",
        "closure_expression",
        "func_literal",
        "anonymous_function",
        "anonymous_function_creation_expression",
    }
)
_IF_TYPES: frozenset[str] = frozenset({"if_statement", "if_expression", "if", "unless"})
_ELIF_TYPES: frozenset[str] = frozenset({"elif_clause", "elsif", "else_if_clause"})
_ELSE_TYPES: frozenset[str] = frozenset({"else_clause", "else"})
_TERNARY_TYPES: frozenset[str] = frozenset(
    {"conditional_expression", "ternary_expression", "conditional"}
)
_MODIFIER_TYPES: frozenset[str] = frozenset(
    {"if_modifier", "unless_modifier", "while_modifier", "until_modifier", "rescue_modifier"}
)
_LOOP_TYPES: frozenset[str] = frozenset(
    {
        "for_statement",
        "for_in_statement",
        "for_range_loop",
        "enhanced_for_statement",
        "foreach_statement",
        "for_expression",
        "while_statement",
        "while_expression",
        "do_statement",
        "loop_expression",
        "while",
        "until",
        "for",
    }
)
_CATCH_TYPES: frozenset[str] = frozenset({"catch_clause", "except_clause", "rescue"})
_SWITCH_TYPES: frozenset[str] = frozenset(
    {
        "switch_statement",
        "switch_expression",
        "expression_switch_statement",
        "type_switch_statement",
        "select_statement",
        "match_statement",
        "match_expression",
        "case",
    }
)
_CASE_TYPES: frozenset[str] = frozenset(
    {
        "case_clause",
        "switch_case",
        "switch_rule",
        "expression_case",
        "type_case",
        "communication_case",
        "switch_label",
        "case_statement",
        "switch_section",
        "match_arm",
        "when",
    }
)
_BOOLEAN_NODE_TYPES: frozenset[str] = frozenset({"binary_expression", "binary", "boolean_operator"})
_BOOLEAN_OPERATORS: dict[str, str] = {
    "&&": "and",
    "and": "and",
    "||": "or",
    "or": "or",
    "??": "coalesce",
}
_JUMP_LABEL_TYPES: frozenset[str] = frozenset({"statement_identifier", "label_name", "label"})
_IDENTIFIER_LEAF_TYPES: frozenset[str] = frozenset(
    {"name", "constant", "variable_name", "simple_identifier"}
)


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def _parse_source(path: str, text: str, *, max_file_bytes: int) -> _SourceUnit | None:
    from rag.chunker import SUPPORTED_AST_LANGUAGES, get_ast_parser, normalize_ast_language
    from rag.scanner import is_test_path, language_for_path

    normalized = normalize_repo_rel_path(path)
    if not normalized:
        return None
    source_bytes = text.encode("utf-8", errors="replace")
    if len(source_bytes) > max_file_bytes:
        logger.warning("Skipping oversized file for code health %s", normalized)
        return None
    language = normalize_ast_language(language_for_path(normalized), Path(normalized))
    if language is None or language not in SUPPORTED_AST_LANGUAGES:
        return None
    try:
        parser = get_ast_parser(language)
    except Exception:
        logger.exception("Failed to load Tree-sitter parser for %s", language)
        return None
    tree = parser.parse(source_bytes)
    return _SourceUnit(
        path=normalized,
        language=language,
        text=text,
        source_bytes=source_bytes,
        root=tree.root_node,
        is_test=is_test_path(normalized),
    )


def _decode(node: Node, source_bytes: bytes) -> str:
    return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _boolean_operator(node: Node) -> str | None:
    if not node.is_named or node.type not in _BOOLEAN_NODE_TYPES:
        return None
    op_node = node.child_by_field_name("operator")
    if op_node is None:
        return None
    return _BOOLEAN_OPERATORS.get(op_node.type)


def _is_default_case(node: Node, source_bytes: bytes) -> bool:
    for child in node.children:
        if child.type in {"default", "default_switch_label", "default_case"}:
            return True
        if child.type in {"case_switch_label", "switch_label"} and any(
            grand.type == "default" for grand in child.children
        ):
            return True
        if child.type in {"case_pattern", "match_pattern"} and _decode(
            child, source_bytes
        ).strip() in {"_", "default"}:
            return True
    return False


def _unwrap_parenthesized_parent(node: Node) -> Node | None:
    parent = node.parent
    while parent is not None and parent.type == "parenthesized_expression":
        parent = parent.parent
    return parent


def _boolean_sequence_increments(node: Node) -> int:
    """Return SonarQube boolean-sequence increments when *node* roots a boolean chain."""
    if _boolean_operator(node) is None:
        return 0
    parent = _unwrap_parenthesized_parent(node)
    if parent is not None and _boolean_operator(parent) is not None:
        return 0
    ops: list[str] = []

    def _collect(current: Node) -> None:
        op = _boolean_operator(current)
        if op is not None:
            left = current.child_by_field_name("left")
            right = current.child_by_field_name("right")
            if left is not None:
                _collect(left)
            ops.append(op)
            if right is not None:
                _collect(right)
            return
        if current.type == "parenthesized_expression":
            for child in current.named_children:
                _collect(child)

    _collect(node)
    runs = 0
    previous: str | None = None
    for op in ops:
        if op != previous:
            runs += 1
            previous = op
    return runs


def _is_labeled_jump(node: Node, language: str) -> bool:
    if node.type == "goto_statement":
        return True
    if node.type not in {
        "break_statement",
        "continue_statement",
        "break_expression",
        "continue_expression",
    }:
        return False
    for child in node.named_children:
        if child.type in _JUMP_LABEL_TYPES:
            return True
        if language == "java" and child.type == "identifier":
            return True
    return False


# ---------------------------------------------------------------------------
# Complexity metrics
# ---------------------------------------------------------------------------


def _cyclomatic_complexity(unit_node: Node, source_bytes: bytes) -> int:
    decisions = 0
    stack: list[Node] = list(unit_node.children)
    while stack:
        node = stack.pop()
        if node.is_named:
            node_type = node.type
            if node_type in _NAMED_FUNCTION_TYPES:
                continue
            if (
                node_type in _IF_TYPES
                or node_type in _ELIF_TYPES
                or node_type in _TERNARY_TYPES
                or node_type in _MODIFIER_TYPES
                or node_type in _LOOP_TYPES
                or node_type in _CATCH_TYPES
                or (node_type in _CASE_TYPES and not _is_default_case(node, source_bytes))
                or _boolean_operator(node) is not None
            ):
                decisions += 1
        stack.extend(node.children)
    return 1 + decisions


class _CognitiveCounter:
    """SonarQube cognitive complexity counter for one function unit."""

    def __init__(self, language: str) -> None:
        self.language = language
        self.score = 0

    def visit(self, node: Node, nesting: int) -> None:
        if not node.is_named:
            return
        node_type = node.type
        if node_type in _NAMED_FUNCTION_TYPES:
            return
        if node_type in _ANONYMOUS_FUNCTION_TYPES:
            self._visit_children(node, nesting + 1)
            return
        if node_type in _IF_TYPES:
            self.score += 1 + nesting
            self._visit_if_parts(node, nesting)
            return
        if (
            node_type in _TERNARY_TYPES
            or node_type in _MODIFIER_TYPES
            or node_type in _LOOP_TYPES
            or node_type in _CATCH_TYPES
            or node_type in _SWITCH_TYPES
        ):
            self.score += 1 + nesting
            self._visit_children(node, nesting + 1)
            return
        if _is_labeled_jump(node, self.language):
            self.score += 1
        self.score += _boolean_sequence_increments(node)
        self._visit_children(node, nesting)

    def _visit_children(self, node: Node, nesting: int) -> None:
        for child in node.children:
            self.visit(child, nesting)

    def _visit_if_parts(self, node: Node, nesting: int) -> None:
        alternative_ids = {alt.id for alt in node.children_by_field_name("alternative")}
        header_ids = {
            hdr.id
            for field_name in ("condition", "initializer", "value", "left", "right")
            for hdr in node.children_by_field_name(field_name)
        }
        for child in node.children:
            if not child.is_named:
                continue
            if (
                child.type in _ELIF_TYPES
                or child.type in _ELSE_TYPES
                or child.id in alternative_ids
            ):
                self._visit_else(child, nesting)
            elif child.id in header_ids:
                self.visit(child, nesting)
            else:
                self.visit(child, nesting + 1)

    def _visit_else(self, node: Node, nesting: int) -> None:
        self.score += 1
        if node.type in _IF_TYPES or node.type in _ELIF_TYPES:
            self._visit_if_parts(node, nesting)
            return
        named = [child for child in node.named_children if "comment" not in child.type]
        if node.type in _ELSE_TYPES and len(named) == 1 and named[0].type in _IF_TYPES:
            self._visit_if_parts(named[0], nesting)
            return
        if node.type in _ELSE_TYPES:
            self._visit_children(node, nesting + 1)
            return
        # Bare alternative statement/block (Go, C#): treat as a plain else body.
        self.visit(node, nesting + 1)


def _cognitive_complexity(unit_node: Node, language: str) -> int:
    counter = _CognitiveCounter(language)
    for child in unit_node.children:
        counter.visit(child, 0)
    return counter.score


def _anonymous_unit_name(node: Node, source_bytes: bytes) -> str:
    parent = node.parent
    if parent is None:
        return "<anonymous>"
    for field_name in ("name", "left", "key", "property"):
        target = parent.child_by_field_name(field_name)
        if target is not None and target.id != node.id:
            return _decode(target, source_bytes).strip() or "<anonymous>"
    for child in parent.named_children:
        if child.id != node.id and child.type in {"property_identifier", "identifier"}:
            return _decode(child, source_bytes).strip() or "<anonymous>"
    return "<anonymous>"


def _iter_function_units(root: Node) -> list[Node]:
    """Return named functions anywhere plus anonymous functions outside any named unit."""
    units: list[Node] = []
    stack: list[tuple[Node, bool]] = [(root, False)]
    while stack:
        node, inside_unit = stack.pop()
        is_named_unit = node.is_named and node.type in _NAMED_FUNCTION_TYPES
        is_top_anon = node.is_named and node.type in _ANONYMOUS_FUNCTION_TYPES and not inside_unit
        if is_named_unit or is_top_anon:
            units.append(node)
        child_inside = inside_unit or is_named_unit or is_top_anon
        if is_named_unit:
            # Nested named functions start their own unit scope.
            child_inside = True
        stack.extend((child, child_inside) for child in reversed(node.children))
    return sorted(units, key=lambda n: (n.start_byte, n.end_byte))


def _analyze_unit_metrics(unit: _SourceUnit) -> list[FunctionMetrics]:
    from rag.chunker import node_display_name

    metrics: list[FunctionMetrics] = []
    for node in _iter_function_units(unit.root):
        if node.type in _NAMED_FUNCTION_TYPES:
            name = node_display_name(node, unit.source_bytes)
        else:
            name = _anonymous_unit_name(node, unit.source_bytes)
        metrics.append(
            FunctionMetrics(
                name=name,
                file=unit.path,
                language=unit.language,
                start_line=node.start_point[0] + 1,
                end_line=node.end_point[0] + 1,
                cyclomatic=_cyclomatic_complexity(node, unit.source_bytes),
                cognitive=_cognitive_complexity(node, unit.language),
            )
        )
    return metrics


def analyze_function_metrics(
    file_path: str,
    source: str,
    *,
    max_file_bytes: int = MAX_CODE_HEALTH_FILE_BYTES,
) -> list[FunctionMetrics]:
    """Return cyclomatic and cognitive complexity for every function in *source*."""
    unit = _parse_source(file_path, source, max_file_bytes=max_file_bytes)
    if unit is None:
        return []
    return _analyze_unit_metrics(unit)


def _complexity_detections(
    metrics: Iterable[FunctionMetrics],
    config: CodeHealthConfig,
) -> list[CodeHealthDetection]:
    detections: list[CodeHealthDetection] = []
    for item in metrics:
        span = tuple(range(item.start_line, item.end_line + 1))
        resource = f"{item.name}()"
        if item.cyclomatic > config.max_cyclomatic:
            detections.append(
                CodeHealthDetection(
                    rule=RULE_CYCLOMATIC_COMPLEXITY,
                    file=item.file,
                    line=item.start_line,
                    resource=resource,
                    detail=(
                        f"Cyclomatic complexity is {item.cyclomatic}, above the allowed "
                        f"{config.max_cyclomatic}"
                    ),
                    metric_value=item.cyclomatic,
                    threshold=config.max_cyclomatic,
                    related_lines=span,
                )
            )
        if item.cognitive > config.max_cognitive:
            detections.append(
                CodeHealthDetection(
                    rule=RULE_COGNITIVE_COMPLEXITY,
                    file=item.file,
                    line=item.start_line,
                    resource=resource,
                    detail=(
                        f"Cognitive complexity is {item.cognitive}, above the allowed "
                        f"{config.max_cognitive}"
                    ),
                    metric_value=item.cognitive,
                    threshold=config.max_cognitive,
                    related_lines=span,
                )
            )
    return detections


# ---------------------------------------------------------------------------
# Dead export detection (HLTH003)
# ---------------------------------------------------------------------------

_IDENTIFIER_TOKEN_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_ENTRYPOINT_FILE_NAMES: frozenset[str] = frozenset(
    {
        "__init__.py",
        "__main__.py",
        "main.py",
        "setup.py",
        "conftest.py",
        "manage.py",
        "main.go",
        "main.rs",
        "lib.rs",
        "mod.rs",
        "index.js",
        "index.ts",
        "index.tsx",
        "index.mjs",
    }
)
_ENTRYPOINT_SYMBOL_NAMES: frozenset[str] = frozenset({"main", "init", "handler", "app"})


@dataclass(frozen=True)
class _ExportedSymbol:
    name: str
    start_line: int
    end_line: int


def _decorator_base_name(decorator_node: Node, source_bytes: bytes) -> str:
    raw = _decode(decorator_node, source_bytes).lstrip("@").strip()
    callee = raw.split("(", 1)[0].strip()
    return callee.rsplit(".", 1)[-1]


def _python_exports(unit: _SourceUnit) -> list[_ExportedSymbol]:
    from rag.chunker import node_display_name

    out: list[_ExportedSymbol] = []
    for child in unit.root.named_children:
        target = child
        span_node = child
        if child.type == "decorated_definition":
            decorators = [c for c in child.named_children if c.type == "decorator"]
            if any(
                _decorator_base_name(dec, unit.source_bytes) not in _PASSIVE_PYTHON_DECORATORS
                for dec in decorators
            ):
                continue
            inner = child.child_by_field_name("definition")
            if inner is None:
                continue
            target = inner
        if target.type not in {"function_definition", "class_definition"}:
            continue
        name = node_display_name(target, unit.source_bytes)
        if name.startswith("_"):
            continue
        out.append(
            _ExportedSymbol(
                name,
                target.start_point[0] + 1,
                span_node.end_point[0] + 1,
            )
        )
    return out


def _js_exports(unit: _SourceUnit) -> list[_ExportedSymbol]:
    from rag.chunker import node_display_name

    out: list[_ExportedSymbol] = []
    for child in unit.root.named_children:
        if child.type != "export_statement":
            continue
        if any(grand.type == "default" for grand in child.children):
            continue
        declaration = child.child_by_field_name("declaration")
        if declaration is None:
            continue
        span = (child.start_point[0] + 1, child.end_point[0] + 1)
        if declaration.type in {"lexical_declaration", "variable_declaration"}:
            for declarator in declaration.named_children:
                if declarator.type != "variable_declarator":
                    continue
                name_node = declarator.child_by_field_name("name")
                if name_node is not None and name_node.type == "identifier":
                    out.append(_ExportedSymbol(_decode(name_node, unit.source_bytes), *span))
            continue
        name = node_display_name(declaration, unit.source_bytes)
        if name and name != "<anonymous>":
            out.append(_ExportedSymbol(name, *span))
    return out


def _go_exports(unit: _SourceUnit) -> list[_ExportedSymbol]:
    from rag.chunker import node_display_name

    out: list[_ExportedSymbol] = []
    for child in unit.root.named_children:
        if child.type == "function_declaration":
            name = node_display_name(child, unit.source_bytes)
            if name[:1].isupper() and not name.startswith(("Test", "Benchmark", "Example", "Fuzz")):
                out.append(_ExportedSymbol(name, child.start_point[0] + 1, child.end_point[0] + 1))
        elif child.type == "type_declaration":
            for spec in child.named_children:
                if spec.type != "type_spec":
                    continue
                name = node_display_name(spec, unit.source_bytes)
                if name[:1].isupper():
                    out.append(
                        _ExportedSymbol(name, spec.start_point[0] + 1, spec.end_point[0] + 1)
                    )
    return out


def _rust_exports(unit: _SourceUnit) -> list[_ExportedSymbol]:
    from rag.chunker import node_display_name

    out: list[_ExportedSymbol] = []
    for child in unit.root.named_children:
        if child.type not in {
            "function_item",
            "struct_item",
            "enum_item",
            "trait_item",
            "type_item",
            "const_item",
        }:
            continue
        visibility = next(
            (grand for grand in child.named_children if grand.type == "visibility_modifier"),
            None,
        )
        if visibility is None:
            continue
        vis_text = _decode(visibility, unit.source_bytes).strip()
        if vis_text != "pub" and not vis_text.startswith("pub("):
            continue
        name = node_display_name(child, unit.source_bytes)
        out.append(_ExportedSymbol(name, child.start_point[0] + 1, child.end_point[0] + 1))
    return out


def _exported_symbols(unit: _SourceUnit) -> list[_ExportedSymbol]:
    if unit.is_test or PurePosixPath(unit.path).name.lower() in _ENTRYPOINT_FILE_NAMES:
        return []
    if unit.language == "python":
        candidates = _python_exports(unit)
    elif unit.language in {"javascript", "typescript", "tsx"}:
        candidates = _js_exports(unit)
    elif unit.language == "go":
        candidates = _go_exports(unit)
    elif unit.language == "rust":
        candidates = _rust_exports(unit)
    else:
        candidates = []
    return [
        item
        for item in candidates
        if item.name.lower() not in _ENTRYPOINT_SYMBOL_NAMES and not item.name.startswith("test")
    ]


class ReferenceIndex:
    """Repository-wide identifier occurrence index for dead export checks."""

    def __init__(self, corpus: Mapping[str, str]) -> None:
        self._texts: dict[str, str] = {
            normalize_repo_rel_path(path): text for path, text in corpus.items()
        }
        counts: Counter[str] = Counter()
        for text in self._texts.values():
            counts.update(_IDENTIFIER_TOKEN_RE.findall(text))
        self._counts = counts

    def __bool__(self) -> bool:
        return bool(self._texts)

    def references_outside(self, path: str, name: str, start_line: int, end_line: int) -> int:
        """Count occurrences of *name* outside its own definition span."""
        total = self._counts.get(name, 0)
        own_text = self._texts.get(normalize_repo_rel_path(path))
        in_span = 0
        if own_text is not None:
            own_lines = own_text.splitlines()
            for line in own_lines[max(0, start_line - 1) : end_line]:
                in_span += sum(1 for tok in _IDENTIFIER_TOKEN_RE.findall(line) if tok == name)
        return max(0, total - in_span)


def _graph_has_references(graph: CodeGraph, path: str, symbol: _ExportedSymbol) -> bool:
    for edge in graph.callers_of(symbol.name, target_path=path):
        caller = edge.caller
        if caller.path != path or not (symbol.start_line <= caller.start_line <= symbol.end_line):
            return True
    for import_edge in graph.importers_of(path):
        if symbol.name in import_edge.imported_symbols or "*" in import_edge.imported_symbols:
            return True
    return False


def _dead_export_detections(
    unit: _SourceUnit,
    *,
    graph: CodeGraph | None,
    references: ReferenceIndex | None,
    local_references: ReferenceIndex | None = None,
) -> list[CodeHealthDetection]:
    if graph is None and not references:
        return []
    own_refs = local_references or references or ReferenceIndex({unit.path: unit.text})
    detections: list[CodeHealthDetection] = []
    for symbol in _exported_symbols(unit):
        if graph is not None and _graph_has_references(graph, unit.path, symbol):
            continue
        if references and references.references_outside(
            unit.path, symbol.name, symbol.start_line, symbol.end_line
        ):
            continue
        if own_refs.references_outside(unit.path, symbol.name, symbol.start_line, symbol.end_line):
            continue
        detections.append(
            CodeHealthDetection(
                rule=RULE_DEAD_EXPORT,
                file=unit.path,
                line=symbol.start_line,
                resource=symbol.name,
                detail=(
                    f"Exported symbol `{symbol.name}` has no callers, importers, or other "
                    "references in the repository"
                ),
                related_lines=tuple(range(symbol.start_line, symbol.end_line + 1)),
            )
        )
    return detections


# ---------------------------------------------------------------------------
# Duplicate code detection (HLTH004)
# ---------------------------------------------------------------------------

_HASH_BASE = 1_000_003
_HASH_MOD = (1 << 61) - 1
_MAX_LOCATIONS_PER_HASH = 64


def _tokenize_for_duplication(unit: _SourceUnit) -> list[tuple[str, int, int]]:
    """Return ``(normalized_token, start_line, end_line)`` triples with identifiers/literals abstracted."""
    tokens: list[tuple[str, int, int]] = []
    stack: list[Node] = [unit.root]
    while stack:
        node = stack.pop()
        node_type = node.type
        if "comment" in node_type:
            continue
        start_line = node.start_point[0] + 1
        end_line = max(start_line, node.end_point[0] + 1)
        if node.is_named and node_type in _STRING_LITERAL_TYPES:
            tokens.append(("$STR", start_line, end_line))
            continue
        if node.is_named and node_type in _SCALAR_LITERAL_TYPES:
            tokens.append(("$LIT", start_line, end_line))
            continue
        if node.child_count == 0:
            if node.is_named and ("identifier" in node_type or node_type in _IDENTIFIER_LEAF_TYPES):
                tokens.append(("$ID", start_line, end_line))
            elif node.is_named:
                tokens.append((node_type, start_line, end_line))
            else:
                text = node_type.strip()
                if text:
                    tokens.append((text, start_line, end_line))
            continue
        stack.extend(reversed(node.children))
    return tokens


@dataclass
class _TokenStream:
    path: str
    ids: list[int]
    start_lines: list[int]
    end_lines: list[int]
    hashes: list[int]


def _build_stream(
    unit: _SourceUnit,
    vocabulary: dict[str, int],
    window: int,
    power: int,
) -> _TokenStream:
    raw = _tokenize_for_duplication(unit)
    ids = [vocabulary.setdefault(tok, len(vocabulary) + 1) for tok, _, _ in raw]
    start_lines = [s_ln for _, s_ln, _ in raw]
    end_lines = [e_ln for _, _, e_ln in raw]
    hashes: list[int] = []
    if len(ids) >= window:
        current = 0
        for tok_id in ids[:window]:
            current = (current * _HASH_BASE + tok_id) % _HASH_MOD
        hashes.append(current)
        for pos in range(window, len(ids)):
            current = (current - ids[pos - window] * power) % _HASH_MOD
            current = (current * _HASH_BASE + ids[pos]) % _HASH_MOD
            hashes.append(current)
    return _TokenStream(
        path=unit.path,
        ids=ids,
        start_lines=start_lines,
        end_lines=end_lines,
        hashes=hashes,
    )


def find_duplicate_blocks(
    targets: Sequence[tuple[str, str]],
    corpus: Sequence[tuple[str, str]] = (),
    *,
    config: CodeHealthConfig | None = None,
) -> list[DuplicateBlock]:
    """Find token-normalized duplicate blocks in *targets* against *corpus* and earlier targets.

    Each duplicate pair is reported once on the later occurrence as a maximal,
    non-overlapping token run, where corpus files precede every target file.
    """
    cfg = config or CodeHealthConfig()
    window = cfg.min_duplicate_tokens
    power = pow(_HASH_BASE, window - 1, _HASH_MOD)
    vocabulary: dict[str, int] = {}
    streams: list[_TokenStream] = []
    target_flags: list[bool] = []

    dedup_targets: dict[str, str] = {}
    for path, text in targets:
        norm = normalize_repo_rel_path(path)
        if norm:
            dedup_targets[norm] = text

    target_paths = set(dedup_targets)
    seen_corpus: set[str] = set()
    ordered: list[tuple[str, str, bool]] = []
    for path, text in corpus:
        norm = normalize_repo_rel_path(path)
        if not norm or norm in target_paths or norm in seen_corpus:
            continue
        seen_corpus.add(norm)
        ordered.append((norm, text, False))
    for norm, text in dedup_targets.items():
        ordered.append((norm, text, True))

    for norm, text, is_target in ordered:
        unit = _parse_source(norm, text, max_file_bytes=cfg.max_file_bytes)
        if unit is None or unit.is_test:
            continue
        streams.append(_build_stream(unit, vocabulary, window, power))
        target_flags.append(is_target)

    index: dict[int, list[tuple[int, int]]] = {}
    blocks: list[DuplicateBlock] = []

    def _record_hash(h_val: int, s_i: int, p_i: int) -> None:
        bucket = index.setdefault(h_val, [])
        if len(bucket) < _MAX_LOCATIONS_PER_HASH:
            bucket.append((s_i, p_i))

    for s_idx, stream in enumerate(streams):
        if not target_flags[s_idx]:
            for pos, hash_value in enumerate(stream.hashes):
                _record_hash(hash_value, s_idx, pos)
            continue

        s_ids = stream.ids
        s_len = len(s_ids)
        num_hashes = len(stream.hashes)
        skip_until = 0

        for pos, hash_value in enumerate(stream.hashes):
            if pos < skip_until:
                _record_hash(hash_value, s_idx, pos)
                continue

            best_match: tuple[int, int, int] | None = None  # (length, b_idx, b_pos)
            for b_idx, b_pos in index.get(hash_value, ()):
                if b_idx == s_idx and b_pos + window > pos:
                    continue
                b_ids = streams[b_idx].ids
                if s_ids[pos : pos + window] != b_ids[b_pos : b_pos + window]:
                    continue
                max_len = min(s_len - pos, len(b_ids) - b_pos)
                if b_idx == s_idx:
                    max_len = min(max_len, pos - b_pos)
                length = window
                while length < max_len and s_ids[pos + length] == b_ids[b_pos + length]:
                    length += 1
                if best_match is None or length > best_match[0]:
                    best_match = (length, b_idx, b_pos)

            _record_hash(hash_value, s_idx, pos)
            if best_match is None:
                continue

            length, b_idx, b_pos = best_match
            a_start_line = stream.start_lines[pos]
            a_end_line = stream.end_lines[pos + length - 1]
            if a_end_line - a_start_line + 1 >= cfg.min_duplicate_lines:
                other = streams[b_idx]
                blocks.append(
                    DuplicateBlock(
                        file=stream.path,
                        start_line=a_start_line,
                        end_line=a_end_line,
                        other_file=other.path,
                        other_start_line=other.start_lines[b_pos],
                        other_end_line=other.end_lines[b_pos + length - 1],
                        token_count=length,
                    )
                )
                skip_until = min(num_hashes, pos + length)

    return blocks


def _duplicate_detections(blocks: Iterable[DuplicateBlock]) -> list[CodeHealthDetection]:
    detections: list[CodeHealthDetection] = []
    for block in blocks:
        location = (
            f"lines {block.other_start_line}-{block.other_end_line}"
            if block.other_file == block.file
            else f"`{block.other_file}` lines {block.other_start_line}-{block.other_end_line}"
        )
        detections.append(
            CodeHealthDetection(
                rule=RULE_DUPLICATED_BLOCK,
                file=block.file,
                line=block.start_line,
                resource=f"lines {block.start_line}-{block.end_line}",
                detail=(
                    f"{block.end_line - block.start_line + 1} lines ({block.token_count} tokens) "
                    f"duplicate {location}"
                ),
                metric_value=block.token_count,
                related_lines=tuple(range(block.start_line, block.end_line + 1)),
            )
        )
    return detections


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


def _is_allowlisted_health_line(lines: Sequence[str], line_num: int) -> bool:
    if line_num < 1 or line_num > len(lines):
        return False
    candidates = [lines[line_num - 1].lower()]
    if line_num >= 2:
        prev = lines[line_num - 2].strip().lower()
        if prev.startswith(("#", "//", "/*")):
            candidates.append(prev)
    return any(marker in text for text in candidates for marker in _INLINE_HEALTH_ALLOWLIST_MARKERS)


def scan_code_health_text(
    file_path: str,
    source: str,
    *,
    config: CodeHealthConfig | None = None,
    graph: CodeGraph | None = None,
    references: ReferenceIndex | None = None,
    local_references: ReferenceIndex | None = None,
) -> list[CodeHealthDetection]:
    """Run complexity and dead export checks on one complete source file."""
    cfg = config or CodeHealthConfig()
    unit = _parse_source(file_path, source, max_file_bytes=cfg.max_file_bytes)
    if unit is None:
        return []
    lines = source.splitlines()
    detections = _complexity_detections(_analyze_unit_metrics(unit), cfg)
    detections.extend(
        _dead_export_detections(
            unit,
            graph=graph,
            references=references,
            local_references=local_references,
        )
    )
    filtered = [det for det in detections if not _is_allowlisted_health_line(lines, det.line)]
    return _deduplicate_detections(filtered)


def scan_pr_code_health(
    pr_payload: object,
    *,
    config: CodeHealthConfig | None = None,
    graph: CodeGraph | None = None,
    corpus: Mapping[str, str] | None = None,
) -> list[CodeHealthDetection]:
    """Scan added/modified source files of a PR and keep detections touching added lines.

    Files need ``source_text`` (the PR head content) because complexity and
    duplication are whole-function properties. *corpus* maps other repository
    paths to their text for duplicate and reference checks.
    """
    cfg = config or CodeHealthConfig()
    files = getattr(pr_payload, "files", None)
    if not isinstance(files, list):
        return []

    targets: list[tuple[str, str]] = []
    lines_by_path: dict[str, list[str]] = {}
    added_by_path: dict[str, set[int]] = {}
    detections: list[CodeHealthDetection] = []

    for file_obj in files:
        if bool(getattr(file_obj, "is_binary", False)):
            continue
        status = str(getattr(file_obj, "status", "") or "").lower()
        if status == "removed":
            continue
        path = normalize_repo_rel_path(extract_file_path(file_obj))
        source_text = getattr(file_obj, "source_text", None)
        if not path or not isinstance(source_text, str) or not source_text.strip():
            continue
        added = {ln for ln, _ in extract_added_lines(file_obj)}
        if not added:
            continue
        targets.append((path, source_text))
        lines_by_path[path] = source_text.splitlines()
        added_by_path.setdefault(path, set()).update(added)

    pr_local_refs = ReferenceIndex(dict(targets)) if targets else None
    references: ReferenceIndex | None = None
    if corpus:
        merged: dict[str, str] = {
            normalize_repo_rel_path(path): text for path, text in corpus.items()
        }
        merged.update(dict(targets))
        references = ReferenceIndex(merged)

    for path, text in targets:
        detections.extend(
            scan_code_health_text(
                path,
                text,
                config=cfg,
                graph=graph,
                references=references,
                local_references=pr_local_refs,
            )
        )

    corpus_items = list(corpus.items()) if corpus else []
    raw_dup_dets = _duplicate_detections(find_duplicate_blocks(targets, corpus_items, config=cfg))
    for det in raw_dup_dets:
        file_lines = lines_by_path.get(det.file, [])
        if not _is_allowlisted_health_line(file_lines, det.line):
            detections.append(det)

    scoped: list[CodeHealthDetection] = []
    for det in detections:
        file_added = added_by_path.get(det.file)
        if file_added is None:
            continue
        if det.rule is RULE_DEAD_EXPORT and det.line not in file_added:
            continue
        matched = det.matching_diff_line(file_added)
        if matched is None:
            continue
        scoped.append(det if matched == det.line else replace(det, line=matched))
    return _deduplicate_detections(scoped)


def scan_workspace_code_health(
    workspace: Path,
    *,
    config: CodeHealthConfig | None = None,
) -> list[CodeHealthDetection]:
    """Scan every supported source file in *workspace* for code health issues."""
    from rag.scanner import FileKind, RepositoryScanner

    cfg = config or CodeHealthConfig()
    sources: dict[str, str] = {}
    reference_texts: dict[str, str] = {}
    for record in RepositoryScanner().scan(workspace):
        if record.kind not in (FileKind.source, FileKind.tests):
            continue
        if record.size_bytes > cfg.max_file_bytes:
            continue
        try:
            text = record.absolute_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("Skipping unreadable file %s: %s", record.path, exc)
            continue
        rel = record.path.as_posix()
        reference_texts[rel] = text
        if record.kind is FileKind.source:
            sources[rel] = text

    references = ReferenceIndex(reference_texts)
    detections: list[CodeHealthDetection] = []
    lines_by_source: dict[str, list[str]] = {}
    for path, text in sources.items():
        lines_by_source[path] = text.splitlines()
        detections.extend(scan_code_health_text(path, text, config=cfg, references=references))
    for det in _duplicate_detections(find_duplicate_blocks(list(sources.items()), config=cfg)):
        if not _is_allowlisted_health_line(lines_by_source.get(det.file, []), det.line):
            detections.append(det)
    return _deduplicate_detections(detections)


def run_code_health_gate(
    pr_payload: object,
    *,
    config: CodeHealthConfig | None = None,
    graph: CodeGraph | None = None,
    corpus: Mapping[str, str] | None = None,
) -> ToolRunResult:
    """Run PR code health checks and package them as a Check Run :class:`ToolRunResult`."""
    started = time.perf_counter()
    detections = scan_pr_code_health(pr_payload, config=config, graph=graph, corpus=corpus)
    duration_ms = (time.perf_counter() - started) * 1000.0
    diagnostics = tuple(item.to_tool_diagnostic() for item in detections)
    status: ToolStatus
    if detections:
        status = ToolStatus.failed
        summary = f"Detected {len(detections)} code health issue(s) in PR diff."
    else:
        status = ToolStatus.passed
        summary = "No code health issues detected in PR diff."
    return ToolRunResult(
        tool="code_health",
        status=status,
        command=("openrabbit-code-health", "--diff"),
        exit_code=1 if detections else 0,
        duration_ms=duration_ms,
        summary=summary,
        diagnostics=diagnostics,
    )


def _deduplicate_detections(
    detections: Iterable[CodeHealthDetection],
) -> list[CodeHealthDetection]:
    seen: set[tuple[str, int, str, str]] = set()
    unique: list[CodeHealthDetection] = []
    for det in detections:
        key = (det.file, det.line, det.rule.rule_id, det.detail)
        if key in seen:
            continue
        seen.add(key)
        unique.append(det)
    return unique


__all__ = [
    "ALL_CODE_HEALTH_RULES",
    "MAX_CODE_HEALTH_FILE_BYTES",
    "RULE_COGNITIVE_COMPLEXITY",
    "RULE_CYCLOMATIC_COMPLEXITY",
    "RULE_DEAD_EXPORT",
    "RULE_DUPLICATED_BLOCK",
    "CodeHealthConfig",
    "CodeHealthDetection",
    "DuplicateBlock",
    "FunctionMetrics",
    "ReferenceIndex",
    "analyze_function_metrics",
    "find_duplicate_blocks",
    "run_code_health_gate",
    "scan_code_health_text",
    "scan_pr_code_health",
    "scan_workspace_code_health",
]
