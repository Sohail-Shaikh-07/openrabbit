"""Tests for AST-scoped review instructions."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from configs.schema import AstInstruction, ReviewSettings
from github_.diff import DiffLine, Hunk
from review_controls import apply_review_controls
from review_controls.ast import (
    AstParseError,
    added_lines,
    extract_ast_symbols,
    language_for_path,
    match_ast_instructions,
)


def _parsed_file(path: str, *, source: str, hunk: Hunk) -> object:
    return SimpleNamespace(path=path, source_text=source, hunks=[hunk])


def _rule(**overrides: object) -> AstInstruction:
    values: dict[str, object] = {
        "path": "**",
        "languages": [],
        "symbols": ["function"],
        "name_pattern": "*",
        "instructions": "Review this symbol.",
    }
    values.update(overrides)
    return AstInstruction(**values)


def test_extract_python_symbols_with_one_based_spans() -> None:
    source = """def top():
    return 1

class Service:
    def update_task(self):
        def nested():
            return 2
        return nested()
"""

    symbols = extract_ast_symbols(source, "python")

    assert [(item.kind.value, item.name, item.start_line, item.end_line) for item in symbols] == [
        ("function", "top", 1, 2),
        ("class", "Service", 4, 8),
        ("method", "update_task", 5, 8),
        ("function", "nested", 6, 7),
    ]


def test_extract_javascript_symbols_including_methods_and_arrow_functions() -> None:
    source = """function named() {
  return 1;
}

const arrow = () => 2;

class Service {
  updateTask() {
    return arrow();
  }
}
"""

    symbols = extract_ast_symbols(source, "javascript")

    assert [(item.kind.value, item.name, item.start_line, item.end_line) for item in symbols] == [
        ("function", "named", 1, 3),
        ("function", "arrow", 5, 5),
        ("class", "Service", 7, 11),
        ("method", "updateTask", 8, 10),
    ]


@pytest.mark.parametrize("language", ["javascript", "typescript"])
def test_extract_object_methods_and_named_function_initializers_as_functions(
    language: str,
) -> None:
    source = """const handlers = {
  onStart() {
    return 1;
  },
  onStop: function namedHandler() {
    return 2;
  },
  onEvent: consume(function namedCallback() {
    return 3;
  }),
};

class Service {
  updateTask() {
    return 4;
  }

  handlers = {
    nested() {
      return 5;
    },
  };
}

const named = function innerName() {
  return 6;
};
"""

    symbols = extract_ast_symbols(source, language)

    assert [(item.kind.value, item.name) for item in symbols] == [
        ("function", "onStart"),
        ("class", "Service"),
        ("method", "updateTask"),
        ("function", "nested"),
        ("function", "named"),
    ]


def test_extract_typescript_symbols() -> None:
    source = """function parseTask(input: string): string {
  return input;
}

class TaskService {
  getTask(id: string): string {
    return id;
  }
}
"""

    symbols = extract_ast_symbols(source, "typescript")

    assert [(item.kind.value, item.name, item.start_line, item.end_line) for item in symbols] == [
        ("function", "parseTask", 1, 3),
        ("class", "TaskService", 5, 9),
        ("method", "getTask", 6, 8),
    ]


def test_extract_ast_symbols_handles_deeply_nested_javascript() -> None:
    depth = 1_204
    source = "const value = " + "wrap(" * depth + "0" + ")" * depth + ";\n"

    assert extract_ast_symbols(source, "javascript") == []


def test_extract_javascript_arrow_symbols_require_direct_initializer() -> None:
    source = """const direct = () => 1;
const parenthesized = (() => 2);
const value = consume(() => 3);
"""

    symbols = extract_ast_symbols(source, "javascript")

    assert [item.name for item in symbols] == ["direct", "parenthesized"]


def test_extract_typescript_arrow_symbols_allow_type_assertion_wrapper() -> None:
    source = """const typed = (() => 2) as () => number;
const value = consume(() => 3);
"""

    symbols = extract_ast_symbols(source, "typescript")

    assert [item.name for item in symbols] == ["typed"]


@pytest.mark.parametrize(
    ("path", "language"),
    [
        ("app.py", "python"),
        ("web/app.jsx", "javascript"),
        ("web/app.tsx", "typescript"),
        ("main.go", "go"),
        ("lib.rs", "rust"),
        ("App.java", "java"),
        ("core.c", "c"),
        ("engine.cpp", "cpp"),
        ("Order.cs", "csharp"),
        ("worker.rb", "ruby"),
        ("auth.php", "php"),
        ("main.zig", None),
    ],
)
def test_language_for_path(path: str, language: str | None) -> None:
    assert language_for_path(path) == language


def test_extract_ast_symbols_returns_no_symbols_for_unsupported_language() -> None:
    assert extract_ast_symbols("fn main() void {}", "zig") == []


def test_extract_ast_symbols_across_systems_and_backend_languages() -> None:
    assert [
        (s.kind.value, s.name)
        for s in extract_ast_symbols(
            "package p\ntype Srv struct{}\nfunc (s *Srv) Start() {}\nfunc Run() {}\n", "go"
        )
    ] == [
        ("class", "Srv"),
        ("method", "Start"),
        ("function", "Run"),
    ]
    assert [
        (s.kind.value, s.name)
        for s in extract_ast_symbols(
            "struct User {}\nimpl User { fn login(&self) {} }\nfn helper() {}\n", "rust"
        )
    ] == [
        ("class", "User"),
        ("method", "login"),
        ("function", "helper"),
    ]
    assert [
        (s.kind.value, s.name)
        for s in extract_ast_symbols("public class Svc { public void save() {} }\n", "java")
    ] == [
        ("class", "Svc"),
        ("method", "save"),
    ]
    assert [
        (s.kind.value, s.name)
        for s in extract_ast_symbols(
            "struct Pt { int x; };\nint *alloc_pt(void) { return 0; }\n", "c"
        )
    ] == [
        ("class", "Pt"),
        ("function", "alloc_pt"),
    ]
    assert [
        (s.kind.value, s.name)
        for s in extract_ast_symbols(
            "namespace n { class Eng { public: void run() {} }; }\nvoid n::Eng::stop() {}\n", "cpp"
        )
    ] == [
        ("class", "Eng"),
        ("method", "run"),
        ("method", "stop"),
    ]
    assert [
        (s.kind.value, s.name)
        for s in extract_ast_symbols("public class OrderSvc { public void Save() {} }\n", "c_sharp")
    ] == [
        ("class", "OrderSvc"),
        ("method", "Save"),
    ]
    assert [
        (s.kind.value, s.name)
        for s in extract_ast_symbols(
            "class Worker\n  def perform\n  end\nend\ndef boot\nend\n", "ruby"
        )
    ] == [
        ("class", "Worker"),
        ("method", "perform"),
        ("function", "boot"),
    ]
    assert [
        (s.kind.value, s.name)
        for s in extract_ast_symbols(
            "<?php\nclass Auth { public function verify() {} }\nfunction init_app() {}\n", "php"
        )
    ] == [
        ("class", "Auth"),
        ("method", "verify"),
        ("function", "init_app"),
    ]
    assert [
        (s.kind.value, s.name)
        for s in extract_ast_symbols("export function Card() { return <div/>; }\n", "tsx")
    ] == [
        ("function", "Card"),
    ]


@pytest.mark.parametrize(
    ("language", "source"),
    [
        ("python", "def broken(:\n    return secret\n"),
        ("javascript", "function broken( { return secret; }\n"),
        ("typescript", "function broken(value: string { return value; }\n"),
    ],
)
def test_extract_ast_symbols_rejects_tree_sitter_parse_errors(
    language: str,
    source: str,
) -> None:
    with pytest.raises(AstParseError):
        extract_ast_symbols(source, language)


def test_added_lines_counts_only_additions() -> None:
    file_ = _parsed_file(
        "src/api/tasks.py",
        source="",
        hunk=Hunk(
            old_start=2,
            old_lines=3,
            new_start=2,
            new_lines=3,
            lines=[
                DiffLine(kind="context", text="before"),
                DiffLine(kind="deletion", text="removed"),
                DiffLine(kind="addition", text="added"),
                DiffLine(kind="context", text="after"),
            ],
        ),
    )

    assert added_lines(file_) == frozenset({3})


def test_match_ast_rule_only_when_added_line_overlaps_symbol() -> None:
    file_ = _parsed_file(
        "src/api/tasks.py",
        source="def update_task():\n    return changed\n",
        hunk=Hunk(
            old_start=1,
            old_lines=2,
            new_start=1,
            new_lines=2,
            lines=[
                DiffLine(kind="context", text="def update_task():"),
                DiffLine(kind="addition", text="    return changed"),
                DiffLine(kind="deletion", text="    return old"),
            ],
        ),
    )
    rule = _rule(
        path="src/api/**",
        languages=["python"],
        symbols=["function"],
        name_pattern="update_*",
        instructions="Require authorization.",
    )

    matches = match_ast_instructions(file_, [rule])

    assert [(item.path, item.symbol.name, item.instructions) for item in matches] == [
        ("src/api/tasks.py", "update_task", "Require authorization.")
    ]


def test_match_ast_rules_ignore_deletion_only_hunks() -> None:
    file_ = _parsed_file(
        "src/api/tasks.py",
        source="def update_task():\n    return current\n",
        hunk=Hunk(
            old_start=1,
            old_lines=2,
            new_start=1,
            new_lines=2,
            lines=[
                DiffLine(kind="context", text="def update_task():"),
                DiffLine(kind="deletion", text="    return removed"),
            ],
        ),
    )

    assert match_ast_instructions(file_, [_rule()]) == []


def test_match_ast_rules_require_matching_path_language_kind_and_name() -> None:
    file_ = _parsed_file(
        "src/api/tasks.py",
        source="class Service:\n    def update_task(self):\n        return 1\n",
        hunk=Hunk(
            old_start=1,
            old_lines=3,
            new_start=1,
            new_lines=3,
            lines=[
                DiffLine(kind="context", text="class Service:"),
                DiffLine(kind="context", text="    def update_task(self):"),
                DiffLine(kind="addition", text="        return 1"),
            ],
        ),
    )
    rules = [
        _rule(path="src/web/**", symbols=["method"]),
        _rule(languages=["javascript"], symbols=["method"]),
        _rule(symbols=["function"], name_pattern="update_*"),
        _rule(symbols=["method"], name_pattern="create_*"),
        _rule(symbols=["method"], name_pattern="update_*", instructions="Authorize updates."),
    ]

    matches = match_ast_instructions(file_, rules)

    assert [
        (item.rule_index, item.symbol.kind.value, item.symbol.name, item.instructions)
        for item in matches
    ] == [(4, "method", "update_task", "Authorize updates.")]


def test_match_ast_rules_preserve_configuration_order_and_deduplicate() -> None:
    file_ = _parsed_file(
        "src/api/tasks.py",
        source="def update_task():\n    first = changed\n    return first\n",
        hunk=Hunk(
            old_start=1,
            old_lines=3,
            new_start=1,
            new_lines=3,
            lines=[
                DiffLine(kind="context", text="def update_task():"),
                DiffLine(kind="addition", text="    first = changed"),
                DiffLine(kind="addition", text="    return first"),
            ],
        ),
    )
    rules = [
        _rule(instructions="First instruction."),
        _rule(instructions="Second instruction."),
    ]

    matches = match_ast_instructions(file_, rules)

    assert [(item.rule_index, item.instructions) for item in matches] == [
        (0, "First instruction."),
        (1, "Second instruction."),
    ]


def test_match_ast_rules_use_case_sensitive_repository_path_globs() -> None:
    file_ = _parsed_file(
        "src/api/tasks.py",
        source="def update_task():\n    return changed\n",
        hunk=Hunk(
            old_start=1,
            old_lines=2,
            new_start=1,
            new_lines=2,
            lines=[
                DiffLine(kind="context", text="def update_task():"),
                DiffLine(kind="addition", text="    return changed"),
            ],
        ),
    )
    rules = [
        _rule(path="src/API/**", instructions="Path case mismatch."),
        _rule(path="src/*.py", instructions="Single star crosses directories."),
        _rule(path="src/**/*.py", name_pattern="UPDATE_*", instructions="Name case mismatch."),
        _rule(path="src/**/*.py", name_pattern="update_*", instructions="Matching rule."),
    ]

    matches = match_ast_instructions(file_, rules)

    assert [(item.rule_index, item.instructions) for item in matches] == [(3, "Matching rule.")]


def test_apply_review_controls_counts_path_matched_unsupported_ast_files() -> None:
    files = [
        SimpleNamespace(path="src/main.zig", source_text="pub fn main() void {}", hunks=[]),
        SimpleNamespace(path="docs/readme.md", source_text="# Readme", hunks=[]),
    ]

    result = apply_review_controls(
        SimpleNamespace(files=files),
        ReviewSettings(ast_instructions=[_rule(path="src/**")]),
    )

    assert result.unsupported_paths == ["src/main.zig"]
