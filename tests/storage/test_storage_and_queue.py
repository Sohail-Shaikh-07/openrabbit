"""Tests for OP-174 dual SQLite/PostgreSQL storage and background worker queue."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from configs.schema import StorageSettings
from configs.settings import Settings
from storage import (
    JobStatus,
    MissingPostgresDriverError,
    MissingPostgresDSNError,
    PostgresStorageBackend,
    ReviewJob,
    ReviewJobQueue,
    ReviewRunRecord,
    SQLiteStorageBackend,
    build_storage_backend,
)


@pytest.mark.asyncio
async def test_sqlite_storage_job_lifecycle_and_runs(tmp_path: Path) -> None:
    backend = SQLiteStorageBackend(tmp_path / "openrabbit_platform.db")
    await backend.initialize()

    job = await backend.enqueue_job(
        repo="Sohail-Shaikh-07/openrabbit",
        pr_number=316,
        head_sha="abc123",
        detection_mode="precise",
        max_attempts=2,
        payload={"trigger": "webhook"},
    )
    assert job.status is JobStatus.pending
    assert job.attempts == 0

    claimed = await backend.claim_next_job(worker_id="w-1")
    assert claimed is not None
    assert claimed.job_id == job.job_id
    assert claimed.status is JobStatus.running
    assert claimed.attempts == 1
    assert claimed.worker_id == "w-1"

    # Second concurrent claim must return None while only 1 job exists.
    assert await backend.claim_next_job(worker_id="w-2") is None

    # First failure under max_attempts=2 requeues as pending.
    requeued = await backend.fail_job(job.job_id, "transient error")
    assert requeued is not None
    assert requeued.status is JobStatus.pending
    assert requeued.last_error == "transient error"

    reclaimed = await backend.claim_next_job(worker_id="w-2")
    assert reclaimed is not None
    assert reclaimed.attempts == 2

    completed = await backend.complete_job(job.job_id)
    assert completed is not None
    assert completed.status is JobStatus.completed

    run = await backend.record_review_run(
        ReviewRunRecord(
            run_id="run-1",
            repo="Sohail-Shaikh-07/openrabbit",
            pr_number=316,
            head_sha="abc123",
            detection_mode="precise",
            findings_count=2,
            confidence_score=4,
            merge_risk="low",
            input_tokens=500,
            output_tokens=120,
            total_tokens=620,
            estimated_cost_usd=0.0018,
            latency_ms=1450.5,
            metadata={"critic_dropped": 1},
        )
    )
    assert run.run_id == "run-1"
    runs = await backend.list_review_runs(repo="Sohail-Shaikh-07/openrabbit")
    assert len(runs) == 1
    assert runs[0].confidence_score == 4
    assert runs[0].metadata == {"critic_dropped": 1}
    await backend.close()


@pytest.mark.asyncio
async def test_review_job_queue_processes_and_fails_jobs(tmp_path: Path) -> None:
    backend = SQLiteStorageBackend(tmp_path / "queue.db")
    queue = ReviewJobQueue(backend, worker_id="worker-a", poll_interval_seconds=0.05)

    ok_job = await queue.enqueue(repo="o/r", pr_number=1, head_sha="aaa")
    bad_job = await queue.enqueue(repo="o/r", pr_number=2, head_sha="bbb", max_attempts=1)

    seen: list[int] = []

    async def handler(job: ReviewJob) -> None:
        seen.append(job.pr_number)
        if job.pr_number == 2:
            raise RuntimeError("boom")

    first = await queue.process_one(handler)
    assert first is not None and first.job_id == ok_job.job_id
    assert first.status is JobStatus.completed

    second = await queue.process_one(handler)
    assert second is not None and second.job_id == bad_job.job_id
    assert second.status is JobStatus.failed
    assert second.last_error == "RuntimeError: boom"
    assert seen == [1, 2]

    stop_event = asyncio.Event()
    await queue.enqueue(repo="o/r", pr_number=3, head_sha="ccc")

    async def stop_after_three(job: ReviewJob) -> None:
        seen.append(job.pr_number)
        stop_event.set()

    await queue.run_worker(stop_after_three, stop_event=stop_event)
    assert seen == [1, 2, 3]


@pytest.mark.asyncio
async def test_postgres_backend_and_factory_validation(tmp_path: Path) -> None:
    sqlite_settings = Settings(
        storage=StorageSettings(backend="sqlite", sqlite_path=str(tmp_path / "s.db"))
    )
    assert isinstance(build_storage_backend(sqlite_settings), SQLiteStorageBackend)

    pg_settings = Settings(storage=StorageSettings(backend="postgres", postgres_dsn_env="PG_DSN"))
    with pytest.raises(MissingPostgresDSNError, match="PG_DSN"):
        build_storage_backend(pg_settings, env={})

    pg_backend = build_storage_backend(pg_settings, env={"PG_DSN": "postgresql://u:p@localhost/db"})
    assert isinstance(pg_backend, PostgresStorageBackend)

    # Without asyncpg installed in local test env, initialize raises MissingPostgresDriverError.
    with pytest.raises(MissingPostgresDriverError, match="asyncpg"):
        await pg_backend.initialize()

    # With an injected pool, PostgreSQL queries execute cleanly.
    conn = MagicMock()
    conn.execute = AsyncMock()
    conn.fetchrow = AsyncMock(return_value=None)
    acquire_ctx = MagicMock()
    acquire_ctx.__aenter__ = AsyncMock(return_value=conn)
    acquire_ctx.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.acquire.return_value = acquire_ctx
    pool.close = AsyncMock()

    injected = PostgresStorageBackend("postgresql://u:p@localhost/db", pool=pool)
    await injected.initialize()
    conn.execute.assert_awaited_once()
    assert await injected.claim_next_job(worker_id="w-pg") is None
    await injected.close()
    pool.close.assert_awaited_once()
