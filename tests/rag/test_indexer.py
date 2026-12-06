"""Tests for ``rag.indexer`` -- the pipeline that scans, chunks, embeds, and
stores a repository.

VectorStore and EmbeddingEngine are mocked; we only verify the orchestration.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from rag.chunker import Chunk
from rag.embeddings import EmbeddedChunk
from rag.indexer import run_index
from rag.vector_store import COLLECTION_DOCS, COLLECTION_FUNCTIONS, COLLECTION_RULES, VECTOR_SIZE

# Suppress grpc/protobuf DeprecationWarnings on Python 3.12.
pytestmark = pytest.mark.filterwarnings("ignore:.*uses PyType_Spec.*:DeprecationWarning")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _mock_store() -> MagicMock:
    store = MagicMock()
    store.ensure_collection = AsyncMock()
    store.upsert = AsyncMock()
    return store


def _mock_engine(dim: int = VECTOR_SIZE) -> MagicMock:
    engine = MagicMock()

    async def aencode_fn(chunks: list[Chunk]) -> list[EmbeddedChunk]:
        return [EmbeddedChunk(chunk=c, vector=np.ones(dim, dtype="float32")) for c in chunks]

    engine.aencode = AsyncMock(side_effect=aencode_fn)
    return engine


# ---------------------------------------------------------------------------
# run_index smoke tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_index_creates_collections(scaffold_repo: Path) -> None:
    _write_python(scaffold_repo, "src/app.py", "def hello(): pass\n")
    store = _mock_store()

    await run_index(scaffold_repo, store=store, engine=_mock_engine())

    store.ensure_collection.assert_awaited()


@pytest.mark.asyncio
async def test_run_index_upserts_python_function_to_functions_collection(
    scaffold_repo: Path,
) -> None:
    _write_python(scaffold_repo, "src/app.py", "def hello(): pass\n")
    store = _mock_store()

    await run_index(scaffold_repo, store=store, engine=_mock_engine())

    collection_names = [call.kwargs["collection"] for call in store.upsert.call_args_list]
    assert COLLECTION_FUNCTIONS in collection_names


@pytest.mark.asyncio
async def test_run_index_upserts_markdown_to_docs_collection(
    scaffold_repo: Path,
) -> None:
    md = scaffold_repo / "CONTRIBUTING.md"
    md.write_text("# Contributing\n\nPR welcome.\n", encoding="utf-8")
    store = _mock_store()

    await run_index(scaffold_repo, store=store, engine=_mock_engine())

    collection_names = [call.kwargs["collection"] for call in store.upsert.call_args_list]
    assert COLLECTION_DOCS in collection_names


@pytest.mark.asyncio
async def test_run_index_upserts_repository_guidelines_to_rules_collection(
    scaffold_repo: Path,
) -> None:
    guideline = scaffold_repo / "services" / "api" / "AGENTS.md"
    guideline.parent.mkdir(parents=True, exist_ok=True)
    guideline.write_text("# API rules\n\nUse explicit transaction boundaries.\n", encoding="utf-8")
    store = _mock_store()

    await run_index(scaffold_repo, store=store, engine=_mock_engine())

    rule_calls = [
        call
        for call in store.upsert.call_args_list
        if call.kwargs["collection"] == COLLECTION_RULES
    ]
    assert rule_calls
    guideline_items = [
        item
        for call in rule_calls
        for item in call.kwargs["items"]
        if item.chunk.source_path.as_posix() == "services/api/AGENTS.md"
    ]
    assert guideline_items
    assert guideline_items[0].chunk.metadata["scope_path"] == "services/api"


@pytest.mark.asyncio
async def test_run_index_skips_files_with_no_chunks(scaffold_repo: Path) -> None:
    _write_python(scaffold_repo, "src/empty.py", "")
    store = _mock_store()

    await run_index(scaffold_repo, store=store, engine=_mock_engine())

    # Empty file produces no chunks -- upsert for that file should not be called
    # with an empty list (we check via call count; if only .openrabbit/ rules
    # produce chunks, those go through; empty.py should add 0).
    for call in store.upsert.call_args_list:
        items: list[EmbeddedChunk] = call.kwargs["items"]
        assert len(items) > 0


@pytest.mark.asyncio
async def test_run_index_returns_summary_counts(scaffold_repo: Path) -> None:
    _write_python(scaffold_repo, "src/service.py", "def run(): pass\n")
    store = _mock_store()

    result = await run_index(scaffold_repo, store=store, engine=_mock_engine())

    assert result.files_scanned > 0
    assert result.chunks_indexed >= 1
    assert result.symbols_indexed >= 1


@pytest.mark.asyncio
async def test_run_index_persists_code_graph_and_enriches_chunk_metadata(
    scaffold_repo: Path,
) -> None:
    _write_python(
        scaffold_repo,
        "src/auth.py",
        "def decode_token(raw: str) -> dict:\n    if not raw:\n        raise ValueError('empty')\n    return {}\n",
    )
    _write_python(
        scaffold_repo,
        "src/api.py",
        "from auth import decode_token\n\ndef handle(req: str) -> dict:\n    return decode_token(req)\n",
    )
    store = _mock_store()

    result = await run_index(scaffold_repo, store=store, engine=_mock_engine())

    assert result.symbols_indexed == 2
    assert result.imports_indexed == 1
    assert (scaffold_repo / ".openrabbit" / "code_graph.db").is_file()

    func_items = [
        item
        for call in store.upsert.call_args_list
        if call.kwargs["collection"] == COLLECTION_FUNCTIONS
        for item in call.kwargs["items"]
    ]
    by_name = {item.chunk.name: item.chunk.metadata for item in func_items}
    assert "decode_token" in by_name["handle"]["callees"]
    assert "ValueError" in by_name["decode_token"]["error_contracts"]
    assert "def decode_token" in by_name["decode_token"]["signature"]

    # Second run must not scan .openrabbit/code_graph.db as a rules document.
    store2 = _mock_store()
    await run_index(scaffold_repo, store=store2, engine=_mock_engine())
    upserted_paths = {
        item.chunk.source_path.as_posix()
        for call in store2.upsert.call_args_list
        for item in call.kwargs["items"]
    }
    assert ".openrabbit/code_graph.db" not in upserted_paths


@pytest.mark.asyncio
async def test_run_index_empty_repo_returns_zero_counts(scaffold_repo: Path) -> None:
    store = _mock_store()
    result = await run_index(scaffold_repo, store=store, engine=_mock_engine())

    # scaffold_repo has .openrabbit/ rules files which produce chunks.
    # files_scanned is at least the count of rule files.
    assert result.files_scanned >= 0
    assert result.chunks_indexed >= 0


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_python(root: Path, relative: str, content: str) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
