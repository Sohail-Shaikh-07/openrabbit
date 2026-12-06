"""Tests for ``rag.code_graph`` (OP-170)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from rag.code_graph import (
    CodeGraph,
    CodeGraphStore,
    build_code_graph,
    extract_file_graph,
)


def _write(root: Path, rel: str, text: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def test_extract_file_graph_across_twelve_languages() -> None:
    samples = [
        (
            "src/svc.py",
            "python",
            "from pkg.db import fetch\n\nclass UserService:\n    def get_user(self, uid: int):\n        if uid < 0:\n            raise ValueError('bad')\n        return fetch(uid)\n",
            "get_user",
            "UserService.get_user",
            "fetch",
            "ValueError",
        ),
        (
            "src/api.js",
            "javascript",
            "import { load } from './loader';\nexport function handler(id) { if (!id) throw new RangeError('x'); return load(id); }\n",
            "handler",
            "handler",
            "load",
            "RangeError",
        ),
        (
            "src/repo.ts",
            "typescript",
            "import { query } from './db';\nexport class Repo { find(id: string) { return query(id); } }\n",
            "find",
            "Repo.find",
            "query",
            None,
        ),
        (
            "src/Card.tsx",
            "tsx",
            "import { fmt } from './fmt';\nexport const Card = ({ name }: { name: string }) => <div>{fmt(name)}</div>;\n",
            "Card",
            "Card",
            "fmt",
            None,
        ),
        (
            "pkg/srv/server.go",
            "go",
            'package srv\nimport "fmt"\ntype Srv struct{}\nfunc (s *Srv) Handle() error { return fmt.Errorf("boom") }\n',
            "Handle",
            "Handle",
            "Errorf",
            "Errorf",
        ),
        (
            "src/lib.rs",
            "rust",
            'use crate::db::save;\nstruct Store;\nimpl Store { fn persist(&self) { if false { panic!("bad"); } save(); } }\n',
            "persist",
            "Store.persist",
            "save",
            "panic!",
        ),
        (
            "src/App.java",
            "java",
            "import com.app.Dao;\npublic class App { public void run(Dao d) { if (d == null) throw new IllegalArgumentException(); d.exec(); } }\n",
            "run",
            "App.run",
            "exec",
            "IllegalArgumentException",
        ),
        (
            "src/calc.c",
            "c",
            '#include "helper.h"\nint compute(int x) { return scale(x); }\n',
            "compute",
            "compute",
            "scale",
            None,
        ),
        (
            "src/eng.cpp",
            "cpp",
            '#include "eng.hpp"\nvoid ns::Engine::step() { tick(); }\n',
            "step",
            "ns.Engine.step",
            "tick",
            None,
        ),
        (
            "src/OrderSvc.cs",
            "csharp",
            "using MyApp.Data;\nnamespace MyApp;\npublic class OrderSvc { public void Save() { Repo.Flush(); } }\n",
            "Save",
            "OrderSvc.Save",
            "Flush",
            None,
        ),
        (
            "lib/worker.rb",
            "ruby",
            "require_relative 'mailer'\nclass Worker\n  def perform\n    deliver_mail\n  end\nend\n",
            "perform",
            "Worker.perform",
            "deliver_mail",
            None,
        ),
        (
            "src/Auth.php",
            "php",
            "<?php\nuse App\\Token;\nclass Auth { public function check($t) { return Token::verify($t); } }\n",
            "check",
            "Auth.check",
            "verify",
            None,
        ),
    ]

    for path, lang, code, expected_name, expected_qual, expected_call, expected_err in samples:
        symbols, imports = extract_file_graph(code, path=path, language=lang)
        by_name = {sym.name: sym for sym in symbols}
        assert expected_name in by_name, f"Missing {expected_name} in {lang}: {symbols}"
        sym = by_name[expected_name]
        assert sym.qualified_name == expected_qual
        assert expected_call in sym.calls, f"Missing call {expected_call} in {lang}: {sym.calls}"
        if expected_err:
            assert expected_err in sym.error_contracts
        assert len(imports) >= 1, f"Expected import in {lang}"


def test_code_graph_store_incremental_caching_and_removal(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "src/core/tokens.py",
        "def verify_token(token: str) -> dict:\n    if not token:\n        raise ValueError('missing token')\n    return {'sub': token}\n",
    )
    _write(
        tmp_path,
        "src/api/routes.py",
        "from core.tokens import verify_token\n\ndef authenticate(header: str) -> dict:\n    return verify_token(header)\n",
    )
    obsolete = _write(tmp_path, "src/legacy.py", "def old_fn():\n    return 1\n")

    store = CodeGraphStore.for_repository(tmp_path)
    first = store.sync_repository(tmp_path)
    assert first.files_reindexed == 3
    assert first.files_cached == 0
    assert first.files_removed == 0
    assert first.total_symbols == 3

    # Second sync with no file edits uses SHA-256 cache.
    second = store.sync_repository(tmp_path)
    assert second.files_reindexed == 0
    assert second.files_cached == 3
    assert second.files_removed == 0

    # Delete obsolete file and modify tokens.py.
    obsolete.unlink()
    _write(
        tmp_path,
        "src/core/tokens.py",
        "def verify_token(token: str, *, audience: str) -> dict:\n    return {'sub': token, 'aud': audience}\n",
    )
    third = store.sync_repository(tmp_path)
    assert third.files_reindexed == 1
    assert third.files_cached == 1
    assert third.files_removed == 1
    assert third.graph.find_definitions("old_fn") == []

    # Round-trip serialization and SQLite reload.
    reloaded = store.load()
    assert reloaded is not None
    roundtrip = CodeGraph.from_dict(reloaded.to_dict())
    callers = roundtrip.callers_of("verify_token", target_path="src/core/tokens.py")
    assert [edge.caller.name for edge in callers] == ["authenticate"]


def test_import_disambiguation_and_multi_hop_pr_impact(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "src/payments/charge.py",
        "def validate_amount(cents: int) -> None:\n    if cents <= 0:\n        raise ValueError('non-positive')\n\ndef charge_card(cents: int) -> str:\n    validate_amount(cents)\n    return 'ok'\n",
    )
    _write(
        tmp_path,
        "src/shipping/charge.py",
        "def charge_card(weight: int) -> str:\n    return 'shipped'\n",
    )
    _write(
        tmp_path,
        "src/checkout/service.py",
        "from payments.charge import charge_card\n\ndef complete_order(total: int) -> str:\n    return charge_card(total)\n",
    )
    _write(
        tmp_path,
        "src/api/controller.py",
        "from checkout.service import complete_order\n\ndef post_checkout(total: int) -> str:\n    return complete_order(total)\n",
    )
    _write(
        tmp_path,
        "src/warehouse/dispatch.py",
        "from shipping.charge import charge_card\n\ndef ship_box(w: int) -> str:\n    return charge_card(w)\n",
    )

    graph = build_code_graph(tmp_path)

    # Disambiguate callers of payments/charge.py::charge_card vs shipping/charge.py::charge_card!
    payment_callers = graph.callers_of(
        "charge_card",
        target_path="src/payments/charge.py",
        max_hops=2,
    )
    caller_names = [(edge.caller.name, edge.hop) for edge in payment_callers]
    assert ("complete_order", 1) in caller_names
    assert ("post_checkout", 2) in caller_names
    assert all(edge.caller.name != "ship_box" for edge in payment_callers)

    pr = SimpleNamespace(
        files=[
            SimpleNamespace(
                path="src/payments/charge.py",
                hunks=[
                    SimpleNamespace(
                        new_start=5,
                        lines=[
                            SimpleNamespace(
                                kind="addition",
                                text="def charge_card(cents: int, currency: str) -> str:",
                            ),
                        ],
                    )
                ],
            )
        ]
    )
    impact = graph.impact_context_for_pr(pr, max_hops=2, max_items=10)
    reasons = {item["payload"]["name"]: item["payload"]["retrieval_reason"] for item in impact}
    assert reasons["complete_order"] == "call_graph_caller"
    assert reasons["post_checkout"] == "call_graph_caller"
    assert reasons["validate_amount"] == "call_graph_callee"
    assert "ship_box" not in reasons


def test_same_line_nested_symbols_multiline_signatures_and_nested_closures(
    tmp_path: Path,
) -> None:
    # Same-line nested functions named `inner` must get distinct column-qualified symbol_ids.
    _write(
        tmp_path,
        "src/minified.js",
        "function a(){ function inner(){ return one(); } } function b(){ function inner(){ return two(); } }\n",
    )
    # Multiline signature + nested arrow callback vs top-level arrow function.
    _write(
        tmp_path,
        "src/handler.ts",
        (
            "// import { ghost } from './ghost';\n"
            "const sample = \"import { fake } from './fake'\";\n"
            "export function processItems(\n"
            "  items: string[],\n"
            "  strict: boolean,\n"
            "): number {\n"
            "  const mapped = items.map((x) => nestedCall(x));\n"
            "  return directCall(mapped);\n"
            "}\n"
            "export const topArrow = (v: string): string => arrowTarget(v);\n"
        ),
    )

    store = CodeGraphStore.for_repository(tmp_path)
    synced = store.sync_repository(tmp_path)
    inners = synced.graph.find_definitions("inner")
    assert len(inners) == 2
    assert inners[0].symbol_id != inners[1].symbol_id

    proc = synced.graph.find_definitions("processItems")[0]
    assert "items: string[]" in proc.signature
    assert "strict: boolean" in proc.signature
    assert "): number" in proc.signature
    assert "directCall" in proc.calls
    assert "nestedCall" not in proc.calls

    arrow = synced.graph.find_definitions("topArrow")[0]
    assert "arrowTarget" in arrow.calls

    # Commented-out and string-literal imports must not produce ImportEdges.
    assert synced.graph.imports_from("src/handler.ts") == []


def test_multi_submodule_python_imports_and_stale_target_refresh(tmp_path: Path) -> None:
    alpha = _write(tmp_path, "src/pkg/alpha.py", "def run_alpha() -> int:\n    return 1\n")
    _write(tmp_path, "src/pkg/beta.py", "def run_beta() -> int:\n    return 2\n")
    _write(
        tmp_path,
        "src/consumer.py",
        "from pkg import alpha, beta\n\ndef execute() -> int:\n    return 0\n",
    )

    store = CodeGraphStore.for_repository(tmp_path)
    first = store.sync_repository(tmp_path)
    resolved_targets = {edge.resolved_path for edge in first.graph.imports_from("src/consumer.py")}
    assert resolved_targets == {"src/pkg/alpha.py", "src/pkg/beta.py"}

    # Removing alpha.py must refresh consumer.py's previously resolved import edge.
    alpha.unlink()
    second = store.sync_repository(tmp_path)
    assert second.graph.importers_of("src/pkg/alpha.py") == []
    assert [e.source_path for e in second.graph.importers_of("src/pkg/beta.py")] == [
        "src/consumer.py"
    ]


def test_multiline_python_import_with_comments_and_relative_c_include(
    tmp_path: Path,
    monkeypatch,
) -> None:
    _write(tmp_path, "src/pkg/alpha.py", "def a() -> int:\n    return 1\n")
    _write(tmp_path, "src/pkg/beta.py", "def b() -> int:\n    return 2\n")
    _write(
        tmp_path,
        "src/consumer.py",
        (
            "from pkg import (\n"
            "    alpha,  # first submodule\n"
            "    beta as beta_mod,  # second submodule\n"
            ")\n"
            "def run() -> int:\n"
            "    return alpha.a() + beta_mod.b()\n"
        ),
    )
    _write(tmp_path, "include/helper.h", "int help_fn(int v);\n")
    _write(tmp_path, "src/main.c", '#include "../include/helper.h"\nint main(void) { return 0; }\n')

    store = CodeGraphStore.for_repository(tmp_path)
    synced = store.sync_repository(tmp_path)
    assert {e.resolved_path for e in synced.graph.imports_from("src/consumer.py")} == {
        "src/pkg/alpha.py",
        "src/pkg/beta.py",
    }
    assert [e.resolved_path for e in synced.graph.imports_from("src/main.c")] == [
        "include/helper.h"
    ]

    # Simulate parser failure on updated file: existing symbols and hash must be preserved.
    _write(tmp_path, "src/pkg/alpha.py", "def a() -> int:\n    return 99\n")

    import tree_sitter_language_pack

    real_get_parser = tree_sitter_language_pack.get_parser

    def failing_parser(lang: str):
        raise RuntimeError("parser unavailable")

    monkeypatch.setattr(tree_sitter_language_pack, "get_parser", failing_parser)
    failed_sync = store.sync_repository(tmp_path)
    assert [s.name for s in failed_sync.graph.symbols_in_file("src/pkg/alpha.py")] == ["a"]

    monkeypatch.setattr(tree_sitter_language_pack, "get_parser", real_get_parser)
    recovered_sync = store.sync_repository(tmp_path)
    assert recovered_sync.files_reindexed == 1
    assert [s.name for s in recovered_sync.graph.symbols_in_file("src/pkg/alpha.py")] == ["a"]
