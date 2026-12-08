"""
app/orchestrator/leases.py
--------------------------
Execution ownership, lease acquisition, heartbeat renewal, and fencing tokens
to prevent split-brain or stale worker writes.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Job, TaskLease

logger = logging.getLogger(__name__)


class FencingError(Exception):
    """Raised when a worker loses its lease or is fenced by a newer execution generation."""


class LeaseManager:
    """Manages atomic SQL-backed execution leases and fencing tokens."""

    @staticmethod
    def _utcnow() -> datetime:
        return datetime.now(UTC).replace(tzinfo=None)

    @classmethod
    async def acquire_lease(
        cls,
        db: AsyncSession,
        *,
        task_id: str,
        job_id: int,
        worker_id: str,
        stage: str,
        attempt_number: int,
        lease_seconds: float = 60.0,
    ) -> TaskLease | None:
        """
        Atomically acquire an execution lease for (job_id, stage) and increment
        Job.execution_generation as the monotonic fencing token.
        Returns None if the job is cancelled or another active non-expired lease exists.
        """
        now = cls._utcnow()
        expires_at = now + timedelta(seconds=lease_seconds)

        # Expire any stale active leases for this job/stage or task
        await db.execute(
            update(TaskLease)
            .where(
                TaskLease.job_id == job_id,
                TaskLease.status == "active",
                TaskLease.lease_expires_at < now,
            )
            .values(status="expired", updated_at=now)
            .execution_options(synchronize_session=False)
        )

        # Check if an active non-expired lease already exists for this job/stage
        active_stmt = select(TaskLease).where(
            TaskLease.job_id == job_id,
            TaskLease.stage == stage,
            TaskLease.status == "active",
            TaskLease.lease_expires_at >= now,
        )
        existing_active = (await db.execute(active_stmt)).scalars().first()
        if existing_active is not None:
            return None

        # Atomically advance Job.execution_generation only if not cancelled
        job = (await db.execute(select(Job).where(Job.id == job_id))).scalars().first()
        if job is None or job.cancellation_requested:
            return None

        current_gen = job.execution_generation or 0
        new_gen = current_gen + 1
        gen_res = await db.execute(
            update(Job)
            .where(
                Job.id == job_id,
                Job.execution_generation == current_gen,
                Job.cancellation_requested.is_(False),
            )
            .values(execution_generation=new_gen)
            .execution_options(synchronize_session=False)
        )
        if getattr(gen_res, "rowcount", 0) == 0:
            return None
        job.execution_generation = new_gen

        # Reuse existing TaskLease row for task_id on retry, or create a new one
        existing_task_lease = (
            (await db.execute(select(TaskLease).where(TaskLease.task_id == task_id)))
            .scalars()
            .first()
        )
        if existing_task_lease is not None:
            existing_task_lease.worker_id = worker_id
            existing_task_lease.stage = stage
            existing_task_lease.fencing_token = new_gen
            existing_task_lease.attempt_number = attempt_number
            existing_task_lease.lease_expires_at = expires_at
            existing_task_lease.heartbeat_at = now
            existing_task_lease.status = "active"
            lease = existing_task_lease
        else:
            lease = TaskLease(
                task_id=task_id,
                job_id=job_id,
                worker_id=worker_id,
                stage=stage,
                fencing_token=new_gen,
                attempt_number=attempt_number,
                lease_expires_at=expires_at,
                heartbeat_at=now,
                status="active",
            )
            db.add(lease)

        await db.commit()
        await db.refresh(lease)
        return lease

    @classmethod
    async def renew_lease(
        cls,
        db: AsyncSession,
        *,
        lease_id: int,
        worker_id: str,
        fencing_token: int,
        lease_seconds: float = 60.0,
    ) -> bool:
        """Extend lease expiration if still active and owned by (worker_id, fencing_token)."""
        now = cls._utcnow()
        new_expiry = now + timedelta(seconds=lease_seconds)
        res = await db.execute(
            update(TaskLease)
            .where(
                TaskLease.id == lease_id,
                TaskLease.worker_id == worker_id,
                TaskLease.fencing_token == fencing_token,
                TaskLease.status == "active",
            )
            .values(lease_expires_at=new_expiry, heartbeat_at=now, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        return bool(getattr(res, "rowcount", 0) > 0)

    @classmethod
    async def verify_lease(
        cls,
        db: AsyncSession,
        *,
        lease_id: int,
        worker_id: str,
        fencing_token: int,
    ) -> TaskLease:
        """
        Verify that the caller still holds a valid, active, unfenced lease
        and that the parent Job has not been cancelled. Raises FencingError otherwise.
        """
        now = cls._utcnow()
        lease = (
            (await db.execute(select(TaskLease).where(TaskLease.id == lease_id))).scalars().first()
        )
        if lease is None:
            raise FencingError(f"Lease {lease_id} no longer exists.")
        if lease.status != "active":
            raise FencingError(f"Lease {lease_id} is no longer active (status={lease.status}).")
        if lease.worker_id != worker_id or lease.fencing_token != fencing_token:
            raise FencingError(
                f"Stale worker fenced on lease {lease_id}: expected token {lease.fencing_token}, "
                f"got {fencing_token}."
            )
        if lease.lease_expires_at < now:
            raise FencingError(f"Lease {lease_id} expired at {lease.lease_expires_at}.")

        job = (await db.execute(select(Job).where(Job.id == lease.job_id))).scalars().first()
        if job is None or job.cancellation_requested:
            raise FencingError(f"Job {lease.job_id} has been cancelled.")
        if (job.execution_generation or 0) != fencing_token:
            raise FencingError(
                f"Job {lease.job_id} generation advanced to {job.execution_generation}; "
                f"worker token {fencing_token} is stale."
            )
        return lease

    @classmethod
    async def release_lease(
        cls,
        db: AsyncSession,
        *,
        lease_id: int,
        fencing_token: int,
        status: str = "released",
    ) -> None:
        """Release an active lease if the fencing token matches."""
        now = cls._utcnow()
        await db.execute(
            update(TaskLease)
            .where(
                TaskLease.id == lease_id,
                TaskLease.fencing_token == fencing_token,
                TaskLease.status == "active",
            )
            .values(status=status, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        await db.commit()

    @classmethod
    async def reclaim_expired_leases(cls, db: AsyncSession) -> list[TaskLease]:
        """Mark expired active leases as 'expired' and return them for task recovery."""
        now = cls._utcnow()
        expired = list(
            (
                await db.execute(
                    select(TaskLease).where(
                        TaskLease.status == "active",
                        TaskLease.lease_expires_at < now,
                    )
                )
            )
            .scalars()
            .all()
        )
        if expired:
            for lease in expired:
                lease.status = "expired"
                lease.updated_at = now
            await db.commit()
        return expired
