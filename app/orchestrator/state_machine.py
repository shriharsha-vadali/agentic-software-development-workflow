"""
app/orchestrator/state_machine.py
---------------------------------
State machine rules, transition validator, and transition errors
for the Agentic Software Development Workflow.
"""

from __future__ import annotations

import logging

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Job, JobStatus
from app.services.workflow_auth import (
    StaleStateError,
    WorkflowAuthorizationError,
    WorkflowAuthorizationPolicy,
)

logger = logging.getLogger(__name__)


class InvalidTransitionError(WorkflowAuthorizationError):
    """Raised when an illegal state transition is attempted on a Job."""


# Valid state transitions across the full pipeline
VALID_JOB_TRANSITIONS: dict[JobStatus, set[JobStatus]] = {
    JobStatus.PENDING: {JobStatus.FETCHING_ISSUE, JobStatus.FAILED},
    JobStatus.FETCHING_ISSUE: {
        JobStatus.INDEXING_CODEBASE,
        JobStatus.PLANNING,
        JobStatus.FAILED,
    },
    JobStatus.INDEXING_CODEBASE: {JobStatus.PLANNING, JobStatus.FAILED},
    JobStatus.PLANNING: {JobStatus.AWAITING_APPROVAL, JobStatus.FAILED},
    JobStatus.AWAITING_APPROVAL: {
        JobStatus.GENERATING_CODE,
        JobStatus.PLANNING,
        JobStatus.FAILED,
    },
    JobStatus.GENERATING_CODE: {JobStatus.RUNNING_TESTS, JobStatus.FAILED},
    JobStatus.RUNNING_TESTS: {
        JobStatus.OPENING_PR,
        JobStatus.GENERATING_CODE,
        JobStatus.FAILED,
    },
    JobStatus.OPENING_PR: {JobStatus.COMPLETED, JobStatus.FAILED},
    JobStatus.COMPLETED: set(),  # Terminal state
    JobStatus.FAILED: set(),  # Terminal state
}


class JobStateMachine:
    """Validates and applies state transitions to Job entities."""

    @classmethod
    def can_transition(cls, current_status: JobStatus, target_status: JobStatus) -> bool:
        """Return True if transitioning from current_status to target_status is permitted."""
        allowed = VALID_JOB_TRANSITIONS.get(current_status, set())
        return target_status in allowed

    @classmethod
    def transition(
        cls,
        job: Job,
        target_status: JobStatus,
        error_message: str | None = None,
        *,
        is_external: bool = False,
        expected_version: int | None = None,
    ) -> None:
        """
        Apply a transition to the Job entity or raise
        InvalidTransitionError / StaleStateError / WorkflowAuthorizationError.
        """
        current_version = job.version if getattr(job, "version", None) is not None else 1
        if expected_version is not None and current_version != expected_version:
            raise StaleStateError(
                f"Concurrent modification detected for Job {job.id}: "
                f"expected version {expected_version}, found {current_version}."
            )

        if not cls.can_transition(job.status, target_status):
            allowed = [s.value for s in VALID_JOB_TRANSITIONS.get(job.status, set())]
            raise InvalidTransitionError(
                f"Invalid state transition from '{job.status.value}' to '{target_status.value}'. "
                f"Cannot transition job {job.id}. Allowed next states: {allowed}"
            )

        if is_external:
            WorkflowAuthorizationPolicy.authorize_external_status_update(job, target_status)

        # Enforce workflow authorization gates on transitions
        WorkflowAuthorizationPolicy.authorize_state_transition(job, target_status)

        job.status = target_status
        job.version = current_version + 1
        if target_status == JobStatus.FAILED:
            job.error_message = error_message or "Unknown failure"
        else:
            job.error_message = None

        logger.info(
            "Job %d transitioned to %s (version=%d)",
            job.id,
            target_status.value,
            job.version,
        )

    @classmethod
    async def atomic_transition(
        cls,
        db: AsyncSession,
        job: Job,
        target_status: JobStatus,
        error_message: str | None = None,
        *,
        is_external: bool = False,
    ) -> None:
        """
        Atomically transition Job in the database using optimistic locking on Job.version.
        Raises StaleStateError if another transaction modified the Job concurrently.
        """
        expected_version = job.version if getattr(job, "version", None) is not None else 1
        with db.no_autoflush:
            cls.transition(
                job,
                target_status,
                error_message,
                is_external=is_external,
                expected_version=expected_version,
            )
            stmt = (
                update(Job)
                .where(Job.id == job.id, Job.version == expected_version)
                .values(
                    status=job.status,
                    error_message=job.error_message,
                    version=job.version,
                )
                .execution_options(synchronize_session=False)
            )
            res = await db.execute(stmt)
        if getattr(res, "rowcount", 0) == 0:
            raise StaleStateError(
                f"Concurrent modification detected while updating Job {job.id} "
                f"(expected version {expected_version})."
            )
