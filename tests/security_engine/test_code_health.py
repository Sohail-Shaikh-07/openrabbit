"""Unit and integration tests for 12-language AST Code Health Analyzer (OP-200)."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from agents.architecture import ArchitectureAgent
from agents.llm import LLMClient
from agents.models import ReviewState
from quality.models import ToolStatus
from rag.code_graph import CodeGraph, ImportEdge, SymbolNode
from security_engine.code_health import (
    ALL_CODE_HEALTH_RULES,
    CodeHealthConfig,
    ReferenceIndex,
    analyze_function_metrics,
    find_duplicate_blocks,
    run_code_health_gate,
    scan_code_health_text,
    scan_pr_code_health,
    scan_workspace_code_health,
)


@dataclass
class _StubLine:
    kind: str
    text: str


@dataclass
class _StubHunk:
    new_start: int
    lines: list[_StubLine]


@dataclass
class _StubFile:
    path: str
    status: str = "added"
    is_binary: bool = False
    source_text: str | None = None
    hunks: list[_StubHunk] | None = None


@dataclass
class _StubPR:
    files: list[_StubFile]


class _EmptyLLMClient(LLMClient):
    async def generate(self, prompt: str) -> str:
        del prompt
        return '{"findings": []}'


def _make_added_file(path: str, content: str) -> _StubFile:
    hunk_lines = [_StubLine(kind="addition", text=line) for line in content.splitlines()]
    return _StubFile(
        path=path,
        status="added",
        source_text=content,
        hunks=[_StubHunk(new_start=1, lines=hunk_lines)],
    )


# ---------------------------------------------------------------------------
# Rule catalog & configuration validation
# ---------------------------------------------------------------------------


def test_code_health_rules_and_config_validation() -> None:
    assert [r.rule_id for r in ALL_CODE_HEALTH_RULES] == [
        "HLTH001",
        "HLTH002",
        "HLTH003",
        "HLTH004",
    ]
    for rule in ALL_CODE_HEALTH_RULES:
        assert rule.cwe_ids
        assert rule.soc2_controls
        assert rule.remediation

    with pytest.raises(ValueError, match="max_cyclomatic"):
        CodeHealthConfig(max_cyclomatic=0)
    with pytest.raises(ValueError, match="min_duplicate_lines"):
        CodeHealthConfig(min_duplicate_lines=0)


# ---------------------------------------------------------------------------
# Cyclomatic & SonarQube Cognitive Complexity across 12 languages (HLTH001/002)
# ---------------------------------------------------------------------------


def test_python_cyclomatic_and_sonarqube_cognitive_complexity() -> None:
    source = """def evaluate(items, flag_a, flag_b, flag_c):
    total = 0
    for item in items:              # cyc +1, cog +1 (nesting=0 -> body=1)
        if item > 0:                # cyc +1, cog +2 (1 + nesting=1 -> body=2)
            if flag_a and flag_b or flag_c:  # cyc +3 (if + and + or), cog +3 (1+2) +2 (and->or) = +5
                total += item
        elif item == 0:             # cyc +1, cog +1 (hybrid, no nesting penalty)
            total += 1
        else:                       # cyc +0, cog +1 (hybrid)
            total -= 1
    return total
"""
    metrics = analyze_function_metrics("src/calc.py", source)
    assert len(metrics) == 1
    m = metrics[0]
    assert m.name == "evaluate"
    assert m.language == "python"
    assert m.cyclomatic == 7
    assert m.cognitive == 10


@pytest.mark.parametrize(
    ("file_path", "source", "expected_name", "min_cyc", "min_cog"),
    [
        (
            "src/app.js",
            "function check(a, b) { if (a && b) { while (a) { a--; } } else if (b) { return 1; } return 0; }\n",
            "check",
            5,
            5,
        ),
        (
            "src/svc.ts",
            "export class Svc { handler = (a: boolean, b: boolean) => { if (a) { return b ? 1 : 2; } return 0; }; }\n",
            "handler",
            3,
            3,
        ),
        (
            "src/View.tsx",
            "export function Card({ ok, err }: { ok: boolean; err: boolean }) { if (ok && !err) { return <div />; } return <span />; }\n",
            "Card",
            3,
            2,
        ),
        (
            "pkg/main.go",
            "package main\nfunc route(x int) int { if x > 0 { switch x { case 1: return 1; default: return 2 } } else if x < 0 { return -1 }; return 0 }\n",
            "route",
            4,
            4,
        ),
        (
            "src/lib.rs",
            "pub fn parse(v: Option<i32>) -> i32 { if let Some(x) = v { match x { 1 => 10, _ => 0 } } else { 0 } }\n",
            "parse",
            3,
            4,
        ),
        (
            "src/Order.java",
            "class Order { int score(int a, boolean ok) { outer: for (int i = 0; i < a; i++) { if (ok) { break outer; } } return switch(a) { case 1 -> 10; default -> 0; }; } }\n",
            "score",
            4,
            5,
        ),
        (
            "src/core.c",
            "int run(int a) { if (a > 0) { goto done; } switch (a) { case 1: return 1; default: break; } done: return 0; }\n",
            "run",
            3,
            3,
        ),
        (
            "src/core.cpp",
            "int compute(int a, int b) { if (a > 0 && b > 0) { for (int i = 0; i < a; ++i) { if (i == b) return i; } } return 0; }\n",
            "compute",
            5,
            7,
        ),
        (
            "src/Service.cs",
            "class Service { int Eval(int a, int? b) { if (a > 0) { switch (a) { case 1: return b ?? 0; default: return 1; } } return 0; } }\n",
            "Eval",
            4,
            4,
        ),
        (
            "lib/worker.rb",
            "def process(a, b)\n  if a && b\n    while a\n      return 1 if b\n    end\n  elsif b\n    return 2\n  end\n  0\nend\n",
            "process",
            6,
            8,
        ),
        (
            "src/util.php",
            "<?php\nfunction check($a, $b) { if ($a && $b) { foreach ($a as $v) { if ($v) { return 1; } } } elseif ($b) { return 2; } return 0; }\n",
            "check",
            6,
            8,
        ),
    ],
)
def test_12_language_ast_metrics_extraction(
    file_path: str,
    source: str,
    expected_name: str,
    min_cyc: int,
    min_cog: int,
) -> None:
    metrics = analyze_function_metrics(file_path, source)
    assert len(metrics) == 1
    assert metrics[0].name == expected_name
    assert metrics[0].cyclomatic >= min_cyc
    assert metrics[0].cognitive >= min_cog


def test_complexity_thresholds_and_nosonar_suppression() -> None:
    source = """def complex_one(x, y):
    if x:
        if y:
            for i in range(x):
                if i > 1:
                    return i
    return 0

def suppressed_one(x, y):  # NOSONAR
    if x:
        if y:
            for i in range(x):
                if i > 1:
                    return i
    return 0
"""
    cfg = CodeHealthConfig(max_cyclomatic=3, max_cognitive=4)
    detections = scan_code_health_text("src/logic.py", source, config=cfg)
    assert {(d.resource, d.rule.rule_id) for d in detections} == {
        ("complex_one()", "HLTH001"),
        ("complex_one()", "HLTH002"),
    }


# ---------------------------------------------------------------------------
# Dead export detection (HLTH003) across Python, TS, Go, and Rust
# ---------------------------------------------------------------------------


def test_dead_exports_respect_code_graph_same_file_refs_and_decorators() -> None:
    py_source = """from dataclasses import dataclass

@dataclass
class UnusedPayload:
    value: int

@dataclass
class UsedLocallyPayload:
    value: int

REGISTRY = [UsedLocallyPayload]

@router.get("/items")
def list_items():
    return []

def used_via_graph():
    return 1

def dead_helper():
    return dead_helper()
"""
    sym_used = SymbolNode(
        symbol_id="src/api.py:used_via_graph:17",
        name="used_via_graph",
        qualified_name="used_via_graph",
        kind="function",
        path="src/api.py",
        language="python",
        start_line=17,
        end_line=18,
        signature="def used_via_graph()",
    )
    sym_caller = SymbolNode(
        symbol_id="src/consumer.py:run:1",
        name="run",
        qualified_name="run",
        kind="function",
        path="src/consumer.py",
        language="python",
        start_line=1,
        end_line=3,
        signature="def run()",
        calls=("used_via_graph",),
    )
    graph = CodeGraph(
        symbols=[sym_used, sym_caller],
        imports=[
            ImportEdge(
                source_path="src/consumer.py",
                specifier="src.api",
                imported_symbols=("used_via_graph",),
                resolved_path="src/api.py",
            )
        ],
    )

    detections = scan_code_health_text("src/api.py", py_source, graph=graph)
    dead_names = {d.resource for d in detections if d.rule.rule_id == "HLTH003"}
    # UnusedPayload and self-recursive dead_helper are flagged; UsedLocallyPayload, @router.get list_items, and used_via_graph are not!
    assert dead_names == {"UnusedPayload", "dead_helper"}


def test_dead_exports_across_ts_go_and_rust_with_reference_index() -> None:
    ts_src = "export const UNUSED_FLAG = true;\nexport function usedFn() { return 1; }\n"
    go_src = "package billing\ntype UnusedInvoice struct { Amount int }\nfunc UsedCalc() int { return 1 }\n"
    rs_src = "pub(crate) fn unused_internal() -> i32 { 1 }\npub fn used_api() -> i32 { 2 }\n"
    caller_src = "import { usedFn } from './mod';\n// UsedCalc and used_api referenced\nusedFn(); UsedCalc(); used_api();\n"

    refs = ReferenceIndex(
        {
            "src/mod.ts": ts_src,
            "pkg/billing.go": go_src,
            "src/worker.rs": rs_src,
            "src/caller.ts": caller_src,
        }
    )

    ts_dead = [d.resource for d in scan_code_health_text("src/mod.ts", ts_src, references=refs)]
    go_dead = [d.resource for d in scan_code_health_text("pkg/billing.go", go_src, references=refs)]
    rs_dead = [d.resource for d in scan_code_health_text("src/worker.rs", rs_src, references=refs)]

    assert ts_dead == ["UNUSED_FLAG"]
    assert go_dead == ["UnusedInvoice"]
    assert rs_dead == ["unused_internal"]


# ---------------------------------------------------------------------------
# Token-normalized Type-1 / Type-2 duplicate code block detection (HLTH004)
# ---------------------------------------------------------------------------


def test_type2_renamed_identifier_and_literal_duplicate_block_detection() -> None:
    original = """def compute_invoice_totals(orders):
    subtotal = 0
    discount = 0
    for order in orders:
        if order.amount > 100:
            discount += order.amount * 10
        else:
            discount += 0
        subtotal += order.amount - discount
        if subtotal < 0:
            subtotal = 0
    return subtotal
"""
    # Type-2 clone: every variable name and numeric literal is renamed, structure is identical!
    cloned = """def calculate_cart_summary(entries):
    running_sum = 0
    rebate = 0
    for entry in entries:
        if entry.amount > 250:
            rebate += entry.amount * 15
        else:
            rebate += 5
        running_sum += entry.amount - rebate
        if running_sum < 1:
            running_sum = 1
    return running_sum
"""
    cfg = CodeHealthConfig(min_duplicate_tokens=35, min_duplicate_lines=8)
    blocks = find_duplicate_blocks(
        targets=[("src/cart.py", cloned)],
        corpus=[("src/invoice.py", original)],
        config=cfg,
    )
    assert len(blocks) == 1
    assert blocks[0].file == "src/cart.py"
    assert blocks[0].other_file == "src/invoice.py"
    assert blocks[0].start_line == 1
    assert blocks[0].end_line == 12


def test_go_func_literal_not_collapsed_into_single_literal_token() -> None:
    go_a = """package handler
func registerA() {
    fn := func(x int, y int) int {
        total := 0
        for i := 0; i < x; i++ {
            if i > y {
                total += i * 2
            } else {
                total += i
            }
        }
        return total
    }
    _ = fn
}
"""
    go_b = go_a.replace("registerA", "registerB").replace("total", "acc")
    cfg = CodeHealthConfig(min_duplicate_tokens=30, min_duplicate_lines=8)
    blocks = find_duplicate_blocks(
        targets=[("pkg/b.go", go_b)],
        corpus=[("pkg/a.go", go_a)],
        config=cfg,
    )
    assert len(blocks) == 1
    assert blocks[0].token_count >= 35


# ---------------------------------------------------------------------------
# PR scoping, Check Run gate, Workspace scan, Fresh import, ArchitectureAgent
# ---------------------------------------------------------------------------


def test_scan_pr_code_health_gate_and_workspace_scan(tmp_path: Path) -> None:
    complex_and_dead = """def messy_unused(a, b, c, d):
    if a:
        if b:
            if c:
                if d:
                    return 1
    return 0
"""
    cfg = CodeHealthConfig(max_cyclomatic=3, max_cognitive=5)
    pr = _StubPR(files=[_make_added_file("src/feature.py", complex_and_dead)])

    # Without corpus/graph, complexity fires while HLTH003 stays conservatively off; with corpus, HLTH003 also fires
    no_corpus_dets = scan_pr_code_health(pr, config=cfg)
    assert {d.rule.rule_id for d in no_corpus_dets} == {"HLTH001", "HLTH002"}

    with_corpus_dets = scan_pr_code_health(
        pr,
        config=cfg,
        corpus={"src/main.py": "print('hello')\n"},
    )
    assert {d.rule.rule_id for d in with_corpus_dets} == {"HLTH001", "HLTH002", "HLTH003"}

    gate = run_code_health_gate(pr, config=cfg, corpus={"src/main.py": "print('hello')\n"})
    assert gate.status == ToolStatus.failed
    assert gate.exit_code == 1
    assert len(gate.diagnostics) == 3

    # Workspace scan
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "feature.py").write_text(complex_and_dead, encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_feature.py").write_text(
        "def test_ok():\n    assert 1 == 1\n", encoding="utf-8"
    )
    ws_dets = scan_workspace_code_health(tmp_path, config=cfg)
    assert {d.rule.rule_id for d in ws_dets} == {"HLTH001", "HLTH002", "HLTH003"}

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import security_engine; assert hasattr(security_engine, 'scan_pr_code_health')",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.asyncio
async def test_architecture_agent_surfaces_deterministic_code_health_findings() -> None:
    lines = ["def deeply_nested(a, b, c, d, e, f):"]
    indent = "    "
    for idx, var in enumerate(("a", "b", "c", "d", "e", "f"), start=1):
        lines.append(f"{indent * idx}if {var} and ({var} > {idx} or {var} < -{idx}):")
    lines.append(f"{indent * 7}return 1")
    lines.append("    return 0")
    source = "\n".join(lines) + "\n"

    pr = _StubPR(files=[_make_added_file("src/deep.py", source)])
    agent = ArchitectureAgent(client=_EmptyLLMClient())
    state: ReviewState = {
        "pr_payload": pr,  # type: ignore[typeddict-item]
        "retrieval_result": None,
        "agent_results": [],
        "error": None,
    }
    result = await agent.run(state)
    codes = {f.title.split("[")[-1].rstrip("]") for f in result.findings if "[" in f.title}
    assert "HLTH002" in codes
