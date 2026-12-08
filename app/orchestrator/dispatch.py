"""
app/orchestrator/dispatch.py
----------------------------
Transactional outbox task dispatcher, dead-letter repository, and
cross-worker cancellation manager.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DeadLetterTask, Job, JobStatus, TaskDispatch, TaskLease
from app.orchestrator.queue import TaskMessage, TaskQueueBackend, TaskQueueError
from app.orchestrator.state_machine import JobStateMachine

logger = logging.getLogger(__name__)


class TaskRepository:
    """Persistence operations for TaskDispatch and DeadLetterTask records."""

    @staticmethod
    def _utcnow() -> datetime:
        return datetime.now(UTC).replace(tzinfo=None)

    @classmethod
    async def get_task(cls, db: AsyncSession, task_id: str) -> TaskDispatch | None:
        return (
            (await db.execute(select(TaskDispatch).where(TaskDispatch.id == task_id)))
            .scalars()
            .first()
        )

    @classmethod
    async def create_outbox_task(
        cls,
        db: AsyncSession,
        *,
        job_id: int,
        stage: str,
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        max_attempts: int = 3,
    ) -> TaskDispatch:
        """
        Insert a TaskDispatch record inside the caller's active transaction.
        Idempotent when idempotency_key matches an existing record.
        """
        key = idempotency_key or f"job:{job_id}:stage:{stage}:{uuid.uuid4().hex[:12]}"
        existing = (
            (await db.execute(select(TaskDispatch).where(TaskDispatch.idempotency_key == key)))
            .scalars()
            .first()
        )
        if existing is not None:
            return existing

        task = TaskDispatch(
            id=uuid.uuid4().hex,
            job_id=job_id,
            stage=stage,
            idempotency_key=key,
            payload_json=json.dumps(payload or {}, sort_keys=True),
            outbox_status="pending",
            publish_attempts=0,
            task_status="queued",
            attempt_number=0,
            max_attempts=max_attempts,
        )
        db.add(task)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            existing = (
                (await db.execute(select(TaskDispatch).where(TaskDispatch.idempotency_key == key)))
                .scalars()
                .first()
            )
            if existing is not None:
                return existing
            raise
        return task

    @classmethod
    async def record_dead_letter(
        cls,
        db: AsyncSession,
        *,
        task: TaskDispatch,
        classification: str,
        error_message: str,
    ) -> DeadLetterTask:
        """Persist a terminal dead-letter record for a task."""
        task.task_status = "dead_letter"
        task.error_classification = classification
        task.last_error = error_message

        existing = (
            (await db.execute(select(DeadLetterTask).where(DeadLetterTask.task_id == task.id)))
            .scalars()
            .first()
        )
        if existing is not None:
            existing.failure_classification = classification
            existing.error_message = error_message
            existing.attempts_exhausted = task.attempt_number
            await db.commit()
            return existing

        dlq = DeadLetterTask(
            task_id=task.id,
            job_id=task.job_id,
            stage=task.stage,
            failure_classification=classification,
            error_message=error_message,
            attempts_exhausted=task.attempt_number,
        )
        db.add(dlq)
        await db.commit()
        await db.refresh(dlq)
        return dlq

    @classmethod
    async def replay_dead_letter(
        cls,
        db: AsyncSession,
        *,
        dlq_id: int,
        queue: TaskQueueBackend | None = None,
    ) -> TaskDispatch:
        """
        Re-queue a dead-lettered task for controlled administrative replay.
        Never bypasses server-side authorization gates (workers still validate).
        """
        dlq = (
            (await db.execute(select(DeadLetterTask).where(DeadLetterTask.id == dlq_id)))
            .scalars()
            .first()
        )
        if dlq is None:
            raise ValueError(f"DeadLetterTask {dlq_id} not found.")

        task = await cls.get_task(db, dlq.task_id)
        if task is None:
            raise ValueError(f"TaskDispatch {dlq.task_id} not found.")

        task.task_status = "queued"
        task.outbox_status = "pending"
        task.attempt_number = 0
        task.next_retry_at = None
        task.last_error = None
        task.error_classification = None

        dlq.replayed = True
        dlq.replayed_at = cls._utcnow()
        await db.commit()

        if queue is not None:
            await TaskDispatcher.publish_pending_outbox(db, queue)
        return task


class TaskDispatcher:
    """Transactional outbox publisher and reconciler."""

    @staticmethod
    def _utcnow() -> datetime:
        return datetime.now(UTC).replace(tzinfo=None)

    @classmethod
    async def enqueue(
        cls,
        db: AsyncSession,
        *,
        job_id: int,
        stage: str,
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        max_attempts: int = 3,
    ) -> TaskDispatch:
        """Record a pending task in the transactional outbox inside `db`."""
        return await TaskRepository.create_outbox_task(
            db,
            job_id=job_id,
            stage=stage,
            payload=payload,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
        )

    @classmethod
    async def publish_pending_outbox(
        cls,
        db: AsyncSession,
        queue: TaskQueueBackend,
        *,
        limit: int = 50,
    ) -> int:
        """
        Publish pending outbox tasks to `queue` and mark them 'published'.
        If queue publication fails, increments publish_attempts and keeps
        outbox_status='pending' for subsequent reconciliation.
        """
        now = cls._utcnow()
        stmt = (
            select(TaskDispatch)
            .where(
                TaskDispatch.outbox_status == "pending",
                TaskDispatch.task_status == "queued",
            )
            .order_by(TaskDispatch.created_at.asc())
            .limit(limit)
        )
        pending_tasks = list((await db.execute(stmt)).scalars().all())
        published_count = 0

        for task in pending_tasks:
            if task.next_retry_at is not None and task.next_retry_at > now:
                continue
            msg = TaskMessage(
                task_id=task.id,
                job_id=task.job_id,
                stage=task.stage,
                attempt_number=task.attempt_number,
            )
            try:
                await queue.publish(msg)
                task.outbox_status = "published"
                task.published_at = cls._utcnow()
                task.last_publish_error = None
                published_count += 1
            except TaskQueueError as exc:
                task.publish_attempts = (task.publish_attempts or 0) + 1
                task.last_publish_error = str(exc)
                logger.warning(
                    "Outbox publish failed for task %s (attempt %d): %s",
                    task.id,
                    task.publish_attempts,
                    exc,
                )

        if pending_tasks:
            await db.commit()
        return published_count


class CancellationManager:
    """Durable cross-worker job cancellation manager."""

    @staticmethod
    def _utcnow() -> datetime:
        return datetime.now(UTC).replace(tzinfo=None)

    @classmethod
    async def request_cancellation(
        cls,
        db: AsyncSession,
        *,
        job: Job,
        reason: str = "Job cancelled by user.",
    ) -> Job:
        """
        Persist durable cancellation intent on Job, cancel queued tasks,
        fence active leases, and atomically transition Job to FAILED.
        """
        now = cls._utcnow()
        job.cancellation_requested = True
        job.cancellation_reason = reason
        job.cancelled_at = now

        # Cancel queued or pending tasks for this job
        await db.execute(
            update(TaskDispatch)
            .where(
                TaskDispatch.job_id == job.id,
                TaskDispatch.task_status.in_(["queued", "running"]),
            )
            .values(task_status="cancelled", updated_at=now)
            .execution_options(synchronize_session=False)
        )

        # Fence any active leases so running workers cannot commit stale results
        await db.execute(
            update(TaskLease)
            .where(
                TaskLease.job_id == job.id,
                TaskLease.status == "active",
            )
            .values(status="fenced", updated_at=now)
            .execution_options(synchronize_session=False)
        )

        if job.status not in (JobStatus.COMPLETED, JobStatus.FAILED):
            await JobStateMachine.atomic_transition(
                db,
                job,
                JobStatus.FAILED,
                error_message=reason,
            )

        await db.commit()
        db.expire_all()
        await db.refresh(job)
        return job

    @staticmethod
    async def is_cancelled(db: AsyncSession, job_id: int) -> bool:
        """Check whether cancellation has been requested for `job_id`."""
        row = (
            await db.execute(select(Job.cancellation_requested, Job.status).where(Job.id == job_id))
        ).first()
        if row is None:
            return True
        return bool(row[0]) or row[1] == JobStatus.FAILED
