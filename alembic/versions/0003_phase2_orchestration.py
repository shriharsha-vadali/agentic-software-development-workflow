"""Phase 2 orchestration: outbox, task leases, worker heartbeats, dead-letter, cancellation.

Revision ID: 0003_phase2_orchestration
Revises: 0002_phase1_foundation
Create Date: 2026-12-08 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_phase2_orchestration"
down_revision: str | Sequence[str] | None = "0002_phase1_foundation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "jobs",
        sa.Column("execution_generation", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "jobs",
        sa.Column("cancellation_requested", sa.Boolean(), server_default="0", nullable=False),
    )
    op.add_column("jobs", sa.Column("cancellation_reason", sa.Text(), nullable=True))
    op.add_column("jobs", sa.Column("cancelled_at", sa.DateTime(), nullable=True))

    op.create_table(
        "task_dispatches",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("stage", sa.String(length=50), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("outbox_status", sa.String(length=20), nullable=False),
        sa.Column("publish_attempts", sa.Integer(), nullable=False),
        sa.Column("last_publish_error", sa.Text(), nullable=True),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.Column("task_status", sa.String(length=20), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("next_retry_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("error_classification", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key"),
    )
    op.create_index("ix_task_dispatches_job_id", "task_dispatches", ["job_id"])
    op.create_index("ix_task_dispatches_outbox_status", "task_dispatches", ["outbox_status"])
    op.create_index("ix_task_dispatches_task_status", "task_dispatches", ["task_status"])

    op.create_table(
        "task_leases",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("task_id", sa.String(length=64), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("worker_id", sa.String(length=128), nullable=False),
        sa.Column("stage", sa.String(length=50), nullable=False),
        sa.Column("fencing_token", sa.Integer(), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(), nullable=False),
        sa.Column("heartbeat_at", sa.DateTime(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["task_id"], ["task_dispatches.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("task_id"),
    )
    op.create_index("ix_task_leases_job_id", "task_leases", ["job_id"])
    op.create_index("ix_task_leases_lease_expires_at", "task_leases", ["lease_expires_at"])
    op.create_index("ix_task_leases_worker_id", "task_leases", ["worker_id"])

    op.create_table(
        "worker_heartbeats",
        sa.Column("worker_id", sa.String(length=128), nullable=False),
        sa.Column("hostname", sa.String(length=255), nullable=False),
        sa.Column("pid", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("active_tasks", sa.Integer(), nullable=False),
        sa.Column("last_heartbeat_at", sa.DateTime(), nullable=False),
        sa.Column("started_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("worker_id"),
    )

    op.create_table(
        "dead_letter_tasks",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("task_id", sa.String(length=64), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("stage", sa.String(length=50), nullable=False),
        sa.Column("failure_classification", sa.String(length=32), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=False),
        sa.Column("attempts_exhausted", sa.Integer(), nullable=False),
        sa.Column("replayed", sa.Boolean(), nullable=False),
        sa.Column("replayed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["task_id"], ["task_dispatches.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("task_id"),
    )
    op.create_index("ix_dead_letter_tasks_job_id", "dead_letter_tasks", ["job_id"])


def downgrade() -> None:
    op.drop_index("ix_dead_letter_tasks_job_id", table_name="dead_letter_tasks")
    op.drop_table("dead_letter_tasks")
    op.drop_table("worker_heartbeats")
    op.drop_index("ix_task_leases_worker_id", table_name="task_leases")
    op.drop_index("ix_task_leases_lease_expires_at", table_name="task_leases")
    op.drop_index("ix_task_leases_job_id", table_name="task_leases")
    op.drop_table("task_leases")
    op.drop_index("ix_task_dispatches_task_status", table_name="task_dispatches")
    op.drop_index("ix_task_dispatches_outbox_status", table_name="task_dispatches")
    op.drop_index("ix_task_dispatches_job_id", table_name="task_dispatches")
    op.drop_table("task_dispatches")

    op.drop_column("jobs", "cancelled_at")
    op.drop_column("jobs", "cancellation_reason")
    op.drop_column("jobs", "cancellation_requested")
    op.drop_column("jobs", "execution_generation")
