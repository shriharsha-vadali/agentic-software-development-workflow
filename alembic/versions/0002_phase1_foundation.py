"""Phase 1 foundation: optimistic locking, approval bindings, git metadata, idempotency.

Revision ID: 0002_phase1_foundation
Revises: 0001_initial_schema
Create Date: 2026-12-08 00:01:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_phase1_foundation"
down_revision: str | Sequence[str] | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("version", sa.Integer(), server_default="1", nullable=False))
    op.add_column("jobs", sa.Column("base_branch", sa.String(length=255), nullable=True))
    op.add_column("jobs", sa.Column("base_commit_sha", sa.String(length=64), nullable=True))
    op.add_column("jobs", sa.Column("feature_branch", sa.String(length=255), nullable=True))
    op.add_column("jobs", sa.Column("head_commit_sha", sa.String(length=64), nullable=True))
    op.add_column("jobs", sa.Column("approved_diff_hash", sa.String(length=64), nullable=True))

    op.add_column("plans", sa.Column("revision", sa.Integer(), server_default="1", nullable=False))
    op.add_column("plans", sa.Column("content_hash", sa.String(length=64), nullable=True))
    op.add_column("plans", sa.Column("approved_plan_hash", sa.String(length=64), nullable=True))
    op.add_column(
        "plans", sa.Column("approved_base_commit_sha", sa.String(length=64), nullable=True)
    )
    op.add_column("plans", sa.Column("approved_at", sa.DateTime(), nullable=True))

    op.create_table(
        "idempotency_records",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("caller_scope", sa.String(length=128), nullable=False),
        sa.Column("operation", sa.String(length=128), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("response_status_code", sa.Integer(), nullable=True),
        sa.Column("response_body", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_idempotency_scope_op_key",
        "idempotency_records",
        ["caller_scope", "operation", "idempotency_key"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_idempotency_scope_op_key", table_name="idempotency_records")
    op.drop_table("idempotency_records")

    op.drop_column("plans", "approved_at")
    op.drop_column("plans", "approved_base_commit_sha")
    op.drop_column("plans", "approved_plan_hash")
    op.drop_column("plans", "content_hash")
    op.drop_column("plans", "revision")

    op.drop_column("jobs", "approved_diff_hash")
    op.drop_column("jobs", "head_commit_sha")
    op.drop_column("jobs", "feature_branch")
    op.drop_column("jobs", "base_commit_sha")
    op.drop_column("jobs", "base_branch")
    op.drop_column("jobs", "version")
