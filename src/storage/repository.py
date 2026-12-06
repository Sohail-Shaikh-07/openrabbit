"""Dual SQLite and PostgreSQL async storage backends."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from storage.models import JobStatus, ReviewJob, ReviewRunRecord

if TYPE_CHECKING:
    from configs.settings import Settings


class MissingPostgresDriverError(ImportError):
    """Raised when PostgreSQL storage is configured without ``asyncpg`` installed."""


class MissingPostgresDSNError(ValueError):
    """Raised when PostgreSQL storage is configured without a DSN env var."""


class StorageBackend(Protocol):
    """Async persistence contract implemented by SQLite and PostgreSQL backends."""

    async def initialize(self) -> None: ...

    async def enqueue_job(
        self,
        *,
        repo: str,
        pr_number: int,
        head_sha: str,
        detection_mode: str = "balanced",
        max_attempts: int = 3,
        payload: dict[str, Any] | None = None,
    ) -> ReviewJob: ...

    async def claim_next_job(self, *, worker_id: str) -> ReviewJob | None: ...

    async def complete_job(self, job_id: str) -> ReviewJob | None: ...

    async def fail_job(
        self,
        job_id: str,
        error: str,
        *,
        retry_if_under_max: bool = True,
    ) -> ReviewJob | None: ...

    async def get_job(self, job_id: str) -> ReviewJob | None: ...

    async def list_jobs(
        self,
        *,
        repo: str | None = None,
        status: JobStatus | None = None,
        limit: int = 50,
    ) -> list[ReviewJob]: ...

    async def record_review_run(self, run: ReviewRunRecord) -> ReviewRunRecord: ...

    async def list_review_runs(
        self,
        *,
        repo: str | None = None,
        limit: int = 50,
    ) -> list[ReviewRunRecord]: ...

    async def close(self) -> None: ...


_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS review_jobs (
    job_id TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    detection_mode TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    worker_id TEXT,
    last_error TEXT,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_review_jobs_status ON review_jobs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_review_jobs_repo ON review_jobs(repo, pr_number);

CREATE TABLE IF NOT EXISTS review_runs (
    run_id TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    detection_mode TEXT NOT NULL,
    findings_count INTEGER NOT NULL,
    confidence_score INTEGER,
    merge_risk TEXT,
    budget_skipped INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
    latency_ms REAL NOT NULL DEFAULT 0.0,
    metadata_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_review_runs_repo ON review_runs(repo, created_at);
"""


_POSTGRES_SCHEMA = """
CREATE TABLE IF NOT EXISTS review_jobs (
    job_id TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    detection_mode TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    worker_id TEXT,
    last_error TEXT,
    payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_review_jobs_status ON review_jobs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_review_jobs_repo ON review_jobs(repo, pr_number);

CREATE TABLE IF NOT EXISTS review_runs (
    run_id TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    detection_mode TEXT NOT NULL,
    findings_count INTEGER NOT NULL,
    confidence_score INTEGER,
    merge_risk TEXT,
    budget_skipped BOOLEAN NOT NULL DEFAULT FALSE,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    latency_ms DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_review_runs_repo ON review_runs(repo, created_at);
"""


class SQLiteStorageBackend:
    """Zero-config local SQLite storage backend with atomic job claiming."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._lock = asyncio.Lock()

    @property
    def db_path(self) -> Path:
        return self._db_path

    async def initialize(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._init_sync)

    async def enqueue_job(
        self,
        *,
        repo: str,
        pr_number: int,
        head_sha: str,
        detection_mode: str = "balanced",
        max_attempts: int = 3,
        payload: dict[str, Any] | None = None,
    ) -> ReviewJob:
        now = _utc_now_iso()
        job = ReviewJob(
            job_id=str(uuid.uuid4()),
            repo=repo,
            pr_number=pr_number,
            head_sha=head_sha,
            detection_mode=detection_mode,
            status=JobStatus.pending,
            attempts=0,
            max_attempts=max(1, max_attempts),
            created_at=now,
            updated_at=now,
            payload=dict(payload or {}),
        )
        async with self._lock:
            await asyncio.to_thread(self._insert_job_sync, job)
        return job

    async def claim_next_job(self, *, worker_id: str) -> ReviewJob | None:
        async with self._lock:
            return await asyncio.to_thread(self._claim_next_job_sync, worker_id)

    async def complete_job(self, job_id: str) -> ReviewJob | None:
        async with self._lock:
            return await asyncio.to_thread(self._finish_job_sync, job_id, JobStatus.completed, None)

    async def fail_job(
        self,
        job_id: str,
        error: str,
        *,
        retry_if_under_max: bool = True,
    ) -> ReviewJob | None:
        async with self._lock:
            return await asyncio.to_thread(self._fail_job_sync, job_id, error, retry_if_under_max)

    async def get_job(self, job_id: str) -> ReviewJob | None:
        async with self._lock:
            return await asyncio.to_thread(self._get_job_sync, job_id)

    async def list_jobs(
        self,
        *,
        repo: str | None = None,
        status: JobStatus | None = None,
        limit: int = 50,
    ) -> list[ReviewJob]:
        async with self._lock:
            return await asyncio.to_thread(self._list_jobs_sync, repo, status, limit)

    async def record_review_run(self, run: ReviewRunRecord) -> ReviewRunRecord:
        created_at = run.created_at or _utc_now_iso()
        stored = ReviewRunRecord(
            run_id=run.run_id or str(uuid.uuid4()),
            repo=run.repo,
            pr_number=run.pr_number,
            head_sha=run.head_sha,
            detection_mode=run.detection_mode,
            findings_count=run.findings_count,
            confidence_score=run.confidence_score,
            merge_risk=run.merge_risk,
            budget_skipped=run.budget_skipped,
            input_tokens=run.input_tokens,
            output_tokens=run.output_tokens,
            total_tokens=run.total_tokens,
            estimated_cost_usd=run.estimated_cost_usd,
            latency_ms=run.latency_ms,
            created_at=created_at,
            metadata=dict(run.metadata),
        )
        async with self._lock:
            await asyncio.to_thread(self._insert_run_sync, stored)
        return stored

    async def list_review_runs(
        self,
        *,
        repo: str | None = None,
        limit: int = 50,
    ) -> list[ReviewRunRecord]:
        async with self._lock:
            return await asyncio.to_thread(self._list_runs_sync, repo, limit)

    async def close(self) -> None:
        return None

    # ------------------------------------------------------------------
    # Sync SQLite primitives
    # ------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_sync(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.executescript(_SQLITE_SCHEMA)

    def _insert_job_sync(self, job: ReviewJob) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.executescript(_SQLITE_SCHEMA)
            with conn:
                conn.execute(
                    """
                    INSERT INTO review_jobs (
                        job_id, repo, pr_number, head_sha, detection_mode, status,
                        attempts, max_attempts, worker_id, last_error, payload_json,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job.job_id,
                        job.repo,
                        job.pr_number,
                        job.head_sha,
                        job.detection_mode,
                        job.status.value,
                        job.attempts,
                        job.max_attempts,
                        job.worker_id,
                        job.last_error,
                        json.dumps(job.payload),
                        job.created_at,
                        job.updated_at,
                    ),
                )

    def _claim_next_job_sync(self, worker_id: str) -> ReviewJob | None:
        now = _utc_now_iso()
        with contextlib.closing(self._connect()) as conn:
            conn.executescript(_SQLITE_SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT * FROM review_jobs
                WHERE status = ?
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (JobStatus.pending.value,),
            ).fetchone()
            if row is None:
                conn.rollback()
                return None
            job_id = str(row["job_id"])
            conn.execute(
                """
                UPDATE review_jobs
                SET status = ?, worker_id = ?, attempts = attempts + 1, updated_at = ?
                WHERE job_id = ?
                """,
                (JobStatus.running.value, worker_id, now, job_id),
            )
            updated = conn.execute(
                "SELECT * FROM review_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            conn.commit()
            return _row_to_job(updated) if updated is not None else None

    def _finish_job_sync(
        self,
        job_id: str,
        status: JobStatus,
        error: str | None,
    ) -> ReviewJob | None:
        now = _utc_now_iso()
        with contextlib.closing(self._connect()) as conn:
            conn.executescript(_SQLITE_SCHEMA)
            with conn:
                conn.execute(
                    """
                    UPDATE review_jobs
                    SET status = ?, last_error = ?, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (status.value, error, now, job_id),
                )
            row = conn.execute(
                "SELECT * FROM review_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            return _row_to_job(row) if row is not None else None

    def _fail_job_sync(
        self,
        job_id: str,
        error: str,
        retry_if_under_max: bool,
    ) -> ReviewJob | None:
        now = _utc_now_iso()
        with contextlib.closing(self._connect()) as conn:
            conn.executescript(_SQLITE_SCHEMA)
            row = conn.execute(
                "SELECT attempts, max_attempts FROM review_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                return None
            attempts = int(row["attempts"])
            max_attempts = int(row["max_attempts"])
            next_status = (
                JobStatus.pending
                if retry_if_under_max and attempts < max_attempts
                else JobStatus.failed
            )
            with conn:
                conn.execute(
                    """
                    UPDATE review_jobs
                    SET status = ?, last_error = ?, worker_id = NULL, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (next_status.value, error, now, job_id),
                )
            updated = conn.execute(
                "SELECT * FROM review_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            return _row_to_job(updated) if updated is not None else None

    def _get_job_sync(self, job_id: str) -> ReviewJob | None:
        with contextlib.closing(self._connect()) as conn:
            conn.executescript(_SQLITE_SCHEMA)
            row = conn.execute(
                "SELECT * FROM review_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            return _row_to_job(row) if row is not None else None

    def _list_jobs_sync(
        self,
        repo: str | None,
        status: JobStatus | None,
        limit: int,
    ) -> list[ReviewJob]:
        clauses: list[str] = []
        params: list[Any] = []
        if repo is not None:
            clauses.append("repo = ?")
            params.append(repo)
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, limit))
        with contextlib.closing(self._connect()) as conn:
            conn.executescript(_SQLITE_SCHEMA)
            rows = conn.execute(
                f"SELECT * FROM review_jobs {where} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
            return [_row_to_job(row) for row in rows]

    def _insert_run_sync(self, run: ReviewRunRecord) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.executescript(_SQLITE_SCHEMA)
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO review_runs (
                        run_id, repo, pr_number, head_sha, detection_mode,
                        findings_count, confidence_score, merge_risk, budget_skipped,
                        input_tokens, output_tokens, total_tokens,
                        estimated_cost_usd, latency_ms, metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run.run_id,
                        run.repo,
                        run.pr_number,
                        run.head_sha,
                        run.detection_mode,
                        run.findings_count,
                        run.confidence_score,
                        run.merge_risk,
                        1 if run.budget_skipped else 0,
                        run.input_tokens,
                        run.output_tokens,
                        run.total_tokens,
                        run.estimated_cost_usd,
                        run.latency_ms,
                        json.dumps(run.metadata),
                        run.created_at,
                    ),
                )

    def _list_runs_sync(self, repo: str | None, limit: int) -> list[ReviewRunRecord]:
        params: list[Any] = []
        where = ""
        if repo is not None:
            where = "WHERE repo = ?"
            params.append(repo)
        params.append(max(1, limit))
        with contextlib.closing(self._connect()) as conn:
            conn.executescript(_SQLITE_SCHEMA)
            rows = conn.execute(
                f"SELECT * FROM review_runs {where} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
            return [_row_to_run(row) for row in rows]


class PostgresStorageBackend:
    """Async PostgreSQL storage backend backed by ``asyncpg``."""

    def __init__(self, dsn: str, *, pool: Any | None = None) -> None:
        if not dsn.strip():
            raise MissingPostgresDSNError("PostgreSQL DSN must be non-empty")
        self._dsn = dsn
        self._pool = pool

    async def _get_pool(self) -> Any:
        if self._pool is None:
            try:
                import asyncpg  # type: ignore[import-not-found]
            except ImportError as exc:
                raise MissingPostgresDriverError(
                    "PostgreSQL storage backend requires 'asyncpg' to be installed."
                ) from exc
            self._pool = await asyncpg.create_pool(dsn=self._dsn)
        return self._pool

    async def initialize(self) -> None:
        pool = await self._get_pool()
        async with pool.acquire() as conn:
            await conn.execute(_POSTGRES_SCHEMA)

    async def enqueue_job(
        self,
        *,
        repo: str,
        pr_number: int,
        head_sha: str,
        detection_mode: str = "balanced",
        max_attempts: int = 3,
        payload: dict[str, Any] | None = None,
    ) -> ReviewJob:
        pool = await self._get_pool()
        job_id = str(uuid.uuid4())
        now = _utc_now_iso()
        job_payload = dict(payload or {})
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO review_jobs (
                    job_id, repo, pr_number, head_sha, detection_mode, status,
                    attempts, max_attempts, payload_json
                ) VALUES ($1, $2, $3, $4, $5, $6, 0, $7, $8::jsonb)
                """,
                job_id,
                repo,
                pr_number,
                head_sha,
                detection_mode,
                JobStatus.pending.value,
                max(1, max_attempts),
                json.dumps(job_payload),
            )
        return ReviewJob(
            job_id=job_id,
            repo=repo,
            pr_number=pr_number,
            head_sha=head_sha,
            detection_mode=detection_mode,
            status=JobStatus.pending,
            attempts=0,
            max_attempts=max(1, max_attempts),
            created_at=now,
            updated_at=now,
            payload=job_payload,
        )

    async def claim_next_job(self, *, worker_id: str) -> ReviewJob | None:
        pool = await self._get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                WITH next_job AS (
                    SELECT job_id FROM review_jobs
                    WHERE status = $1
                    ORDER BY created_at ASC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE review_jobs j
                SET status = $2, worker_id = $3, attempts = j.attempts + 1, updated_at = NOW()
                FROM next_job
                WHERE j.job_id = next_job.job_id
                RETURNING j.*
                """,
                JobStatus.pending.value,
                JobStatus.running.value,
                worker_id,
            )
        return _pg_row_to_job(row) if row is not None else None

    async def complete_job(self, job_id: str) -> ReviewJob | None:
        pool = await self._get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE review_jobs
                SET status = $1, last_error = NULL, updated_at = NOW()
                WHERE job_id = $2
                RETURNING *
                """,
                JobStatus.completed.value,
                job_id,
            )
        return _pg_row_to_job(row) if row is not None else None

    async def fail_job(
        self,
        job_id: str,
        error: str,
        *,
        retry_if_under_max: bool = True,
    ) -> ReviewJob | None:
        pool = await self._get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE review_jobs
                SET status = CASE
                        WHEN $1::boolean AND attempts < max_attempts THEN $2
                        ELSE $3
                    END,
                    last_error = $4,
                    worker_id = NULL,
                    updated_at = NOW()
                WHERE job_id = $5
                RETURNING *
                """,
                retry_if_under_max,
                JobStatus.pending.value,
                JobStatus.failed.value,
                error,
                job_id,
            )
        return _pg_row_to_job(row) if row is not None else None

    async def get_job(self, job_id: str) -> ReviewJob | None:
        pool = await self._get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM review_jobs WHERE job_id = $1", job_id)
        return _pg_row_to_job(row) if row is not None else None

    async def list_jobs(
        self,
        *,
        repo: str | None = None,
        status: JobStatus | None = None,
        limit: int = 50,
    ) -> list[ReviewJob]:
        pool = await self._get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT * FROM review_jobs
                WHERE ($1::text IS NULL OR repo = $1)
                  AND ($2::text IS NULL OR status = $2)
                ORDER BY created_at DESC
                LIMIT $3
                """,
                repo,
                status.value if status is not None else None,
                max(1, limit),
            )
        return [_pg_row_to_job(row) for row in rows]

    async def record_review_run(self, run: ReviewRunRecord) -> ReviewRunRecord:
        pool = await self._get_pool()
        run_id = run.run_id or str(uuid.uuid4())
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO review_runs (
                    run_id, repo, pr_number, head_sha, detection_mode,
                    findings_count, confidence_score, merge_risk, budget_skipped,
                    input_tokens, output_tokens, total_tokens,
                    estimated_cost_usd, latency_ms, metadata_json
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15::jsonb)
                ON CONFLICT (run_id) DO UPDATE SET
                    findings_count = EXCLUDED.findings_count,
                    confidence_score = EXCLUDED.confidence_score,
                    merge_risk = EXCLUDED.merge_risk
                """,
                run_id,
                run.repo,
                run.pr_number,
                run.head_sha,
                run.detection_mode,
                run.findings_count,
                run.confidence_score,
                run.merge_risk,
                run.budget_skipped,
                run.input_tokens,
                run.output_tokens,
                run.total_tokens,
                run.estimated_cost_usd,
                run.latency_ms,
                json.dumps(run.metadata),
            )
        return ReviewRunRecord(
            run_id=run_id,
            repo=run.repo,
            pr_number=run.pr_number,
            head_sha=run.head_sha,
            detection_mode=run.detection_mode,
            findings_count=run.findings_count,
            confidence_score=run.confidence_score,
            merge_risk=run.merge_risk,
            budget_skipped=run.budget_skipped,
            input_tokens=run.input_tokens,
            output_tokens=run.output_tokens,
            total_tokens=run.total_tokens,
            estimated_cost_usd=run.estimated_cost_usd,
            latency_ms=run.latency_ms,
            created_at=run.created_at or _utc_now_iso(),
            metadata=dict(run.metadata),
        )

    async def list_review_runs(
        self,
        *,
        repo: str | None = None,
        limit: int = 50,
    ) -> list[ReviewRunRecord]:
        pool = await self._get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT * FROM review_runs
                WHERE ($1::text IS NULL OR repo = $1)
                ORDER BY created_at DESC
                LIMIT $2
                """,
                repo,
                max(1, limit),
            )
        return [_pg_row_to_run(row) for row in rows]

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None


def build_storage_backend(
    settings: Settings,
    *,
    env: dict[str, str] | None = None,
) -> StorageBackend:
    """Instantiate the configured storage backend (SQLite default or PostgreSQL)."""
    if settings.storage.backend == "postgres":
        dsn = settings.resolved_postgres_dsn(env=env)
        if not dsn:
            raise MissingPostgresDSNError(
                f"PostgreSQL backend requires DSN in {settings.storage.postgres_dsn_env}."
            )
        return PostgresStorageBackend(dsn=dsn)
    return SQLiteStorageBackend(settings.resolved_storage_path())


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _row_to_job(row: sqlite3.Row) -> ReviewJob:
    raw_payload = row["payload_json"]
    payload = json.loads(str(raw_payload)) if raw_payload else {}
    return ReviewJob(
        job_id=str(row["job_id"]),
        repo=str(row["repo"]),
        pr_number=int(row["pr_number"]),
        head_sha=str(row["head_sha"]),
        detection_mode=str(row["detection_mode"]),
        status=JobStatus(str(row["status"])),
        attempts=int(row["attempts"]),
        max_attempts=int(row["max_attempts"]),
        worker_id=str(row["worker_id"]) if row["worker_id"] is not None else None,
        last_error=str(row["last_error"]) if row["last_error"] is not None else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        payload=payload if isinstance(payload, dict) else {},
    )


def _row_to_run(row: sqlite3.Row) -> ReviewRunRecord:
    raw_meta = row["metadata_json"]
    meta = json.loads(str(raw_meta)) if raw_meta else {}
    return ReviewRunRecord(
        run_id=str(row["run_id"]),
        repo=str(row["repo"]),
        pr_number=int(row["pr_number"]),
        head_sha=str(row["head_sha"]),
        detection_mode=str(row["detection_mode"]),
        findings_count=int(row["findings_count"]),
        confidence_score=(
            int(row["confidence_score"]) if row["confidence_score"] is not None else None
        ),
        merge_risk=str(row["merge_risk"]) if row["merge_risk"] is not None else None,
        budget_skipped=bool(row["budget_skipped"]),
        input_tokens=int(row["input_tokens"]),
        output_tokens=int(row["output_tokens"]),
        total_tokens=int(row["total_tokens"]),
        estimated_cost_usd=float(row["estimated_cost_usd"]),
        latency_ms=float(row["latency_ms"]),
        created_at=str(row["created_at"]),
        metadata=meta if isinstance(meta, dict) else {},
    )


def _pg_row_to_job(row: Any) -> ReviewJob:
    raw_payload = row["payload_json"]
    payload = json.loads(raw_payload) if isinstance(raw_payload, str) else dict(raw_payload or {})
    return ReviewJob(
        job_id=str(row["job_id"]),
        repo=str(row["repo"]),
        pr_number=int(row["pr_number"]),
        head_sha=str(row["head_sha"]),
        detection_mode=str(row["detection_mode"]),
        status=JobStatus(str(row["status"])),
        attempts=int(row["attempts"]),
        max_attempts=int(row["max_attempts"]),
        worker_id=str(row["worker_id"]) if row["worker_id"] is not None else None,
        last_error=str(row["last_error"]) if row["last_error"] is not None else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        payload=payload,
    )


def _pg_row_to_run(row: Any) -> ReviewRunRecord:
    raw_meta = row["metadata_json"]
    meta = json.loads(raw_meta) if isinstance(raw_meta, str) else dict(raw_meta or {})
    return ReviewRunRecord(
        run_id=str(row["run_id"]),
        repo=str(row["repo"]),
        pr_number=int(row["pr_number"]),
        head_sha=str(row["head_sha"]),
        detection_mode=str(row["detection_mode"]),
        findings_count=int(row["findings_count"]),
        confidence_score=(
            int(row["confidence_score"]) if row["confidence_score"] is not None else None
        ),
        merge_risk=str(row["merge_risk"]) if row["merge_risk"] is not None else None,
        budget_skipped=bool(row["budget_skipped"]),
        input_tokens=int(row["input_tokens"]),
        output_tokens=int(row["output_tokens"]),
        total_tokens=int(row["total_tokens"]),
        estimated_cost_usd=float(row["estimated_cost_usd"]),
        latency_ms=float(row["latency_ms"]),
        created_at=str(row["created_at"]),
        metadata=meta,
    )
