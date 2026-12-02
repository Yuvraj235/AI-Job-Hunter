"""Persist job status and eligibility history.

Revision ID: 20261202_02
Revises: efdc86c9aa21
Create Date: 2026-12-02
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import sqlite

revision = "20261202_02"
down_revision = "efdc86c9aa21"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "job_history",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.String(length=36), nullable=False),
        sa.Column("from_status", sa.String(length=50), nullable=False),
        sa.Column("to_status", sa.String(length=50), nullable=False),
        sa.Column("from_eligibility", sa.String(length=80), nullable=False),
        sa.Column("to_eligibility", sa.String(length=80), nullable=False),
        sa.Column("from_score", sa.Integer(), nullable=False),
        sa.Column("to_score", sa.Integer(), nullable=False),
        sa.Column("snapshot", sqlite.JSON(), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_job_history_job_id", "job_history", ["job_id"], unique=False)
    op.create_index("ix_job_history_run_id", "job_history", ["run_id"], unique=False)
    op.create_index(
        "ix_job_history_job_changed", "job_history", ["job_id", "changed_at"], unique=False
    )
    op.execute(
        sa.text(
            """
            INSERT INTO job_history (
                job_id, run_id, from_status, to_status, from_eligibility, to_eligibility,
                from_score, to_score, snapshot, changed_at
            )
            SELECT id, '00000000-0000-0000-0000-000000000000', 'untracked', status,
                   '', eligibility_status, 0, score, '{}', updated_at
            FROM jobs
            """
        )
    )


def downgrade() -> None:
    op.drop_index("ix_job_history_job_changed", table_name="job_history")
    op.drop_index("ix_job_history_run_id", table_name="job_history")
    op.drop_index("ix_job_history_job_id", table_name="job_history")
    op.drop_table("job_history")
