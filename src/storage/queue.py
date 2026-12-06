"""Background worker queue built on :class:`~storage.repository.StorageBackend`."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from storage.models import ReviewJob
from storage.repository import StorageBackend

logger = logging.getLogger(__name__)

JobHandler = Callable[[ReviewJob], Awaitable[None]]


class ReviewJobQueue:
    """Async background worker loop for persistent PR review jobs."""

    def __init__(
        self,
        backend: StorageBackend,
        *,
        worker_id: str = "worker-1",
        poll_interval_seconds: float = 0.5,
    ) -> None:
        self._backend = backend
        self._worker_id = worker_id
        self._poll_interval_seconds = max(0.05, poll_interval_seconds)

    async def enqueue(
        self,
        *,
        repo: str,
        pr_number: int,
        head_sha: str,
        detection_mode: str = "balanced",
        max_attempts: int = 3,
        payload: dict[str, Any] | None = None,
    ) -> ReviewJob:
        return await self._backend.enqueue_job(
            repo=repo,
            pr_number=pr_number,
            head_sha=head_sha,
            detection_mode=detection_mode,
            max_attempts=max_attempts,
            payload=payload,
        )

    async def process_one(self, handler: JobHandler) -> ReviewJob | None:
        """Claim and execute at most one pending job."""
        job = await self._backend.claim_next_job(worker_id=self._worker_id)
        if job is None:
            return None
        try:
            await handler(job)
        except Exception as exc:
            logger.warning("ReviewJobQueue job %s failed: %s", job.job_id, exc)
            return await self._backend.fail_job(job.job_id, f"{type(exc).__name__}: {exc}")
        return await self._backend.complete_job(job.job_id)

    async def run_worker(
        self,
        handler: JobHandler,
        *,
        stop_event: asyncio.Event | None = None,
    ) -> None:
        """Poll and process jobs until *stop_event* is set."""
        stopper = stop_event or asyncio.Event()
        while not stopper.is_set():
            processed = await self.process_one(handler)
            if processed is None:
                try:
                    await asyncio.wait_for(stopper.wait(), timeout=self._poll_interval_seconds)
                except TimeoutError:
                    continue
