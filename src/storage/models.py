"""Data models for persistent review jobs and review run telemetry."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class JobStatus(StrEnum):
    """Lifecycle status of a queued review job."""

    pending = "pending"
    running = "running"
    completed = "completed"
    failed = "failed"


@dataclass(frozen=True)
class ReviewJob:
    """One persistent background review job."""

    job_id: str
    repo: str
    pr_number: int
    head_sha: str
    detection_mode: str = "balanced"
    status: JobStatus = JobStatus.pending
    attempts: int = 0
    max_attempts: int = 3
    worker_id: str | None = None
    last_error: str | None = None
    created_at: str = ""
    updated_at: str = ""
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReviewRunRecord:
    """Persisted summary and telemetry for a completed or skipped PR review."""

    run_id: str
    repo: str
    pr_number: int
    head_sha: str
    detection_mode: str
    findings_count: int
    confidence_score: int | None = None
    merge_risk: str | None = None
    budget_skipped: bool = False
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    latency_ms: float = 0.0
    created_at: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
