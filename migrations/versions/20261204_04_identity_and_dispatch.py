"""P0 remediation: employer identity registry and durable email dispatch ledger.

Additive only: two new tables, no existing table, column or row is changed. ``downgrade``
drops only these two tables. New application status values (SENDING, SEND_UNCERTAIN) live in
the existing ``applications.status`` string column and need no schema change.

Revision ID: 20261204_04
Revises: 20261202_03
Create Date: 2026-12-04
"""

import sqlalchemy as sa
from alembic import op

revision = "20261204_04"
down_revision = "20261202_03"
branch_labels = None
depends_on = None

ACTIVE = "state IN ('reserved', 'dispatching', 'uncertain', 'dispatched')"


def upgrade() -> None:
    op.create_table(
        "employer_identity_links",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_key", sa.String(300), nullable=False),
        sa.Column("company", sa.String(300), nullable=False, server_default=""),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("value", sa.String(300), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="verified"),
        sa.Column("basis", sa.String(60), nullable=False, server_default=""),
        sa.Column("evidence_url", sa.String(1000), nullable=False, server_default=""),
        sa.Column("verified_by", sa.String(100), nullable=False, server_default=""),
        sa.Column("parent_id", sa.Integer(), nullable=True),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("company_key", "kind", "value", name="uq_employer_identity_link"),
    )
    op.create_index("ix_employer_identity_links_company_key", "employer_identity_links", ["company_key"])

    op.create_table(
        "email_dispatches",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "application_id", sa.Integer(), sa.ForeignKey("applications.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("action", sa.String(40), nullable=False, server_default="email_send"),
        sa.Column("state", sa.String(30), nullable=False, server_default="reserved"),
        sa.Column("reservation_token", sa.String(64), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("draft_id", sa.String(200), nullable=False, server_default=""),
        sa.Column("draft_message_id", sa.String(200), nullable=False, server_default=""),
        sa.Column("recipient", sa.String(320), nullable=False, server_default=""),
        sa.Column("actor", sa.String(100), nullable=False, server_default=""),
        sa.Column("reserved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("dispatch_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("withdrawal_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provider_message_id", sa.String(200), nullable=False, server_default=""),
        sa.Column("provider_thread_id", sa.String(200), nullable=False, server_default=""),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("outcome_note", sa.Text(), nullable=False, server_default=""),
        sa.UniqueConstraint("application_id", "attempt", name="uq_email_dispatch_attempt"),
        sa.UniqueConstraint("reservation_token", name="uq_email_dispatch_token"),
    )
    op.create_index("ix_email_dispatches_application_id", "email_dispatches", ["application_id"])
    op.create_index("ix_email_dispatches_state", "email_dispatches", ["state"])
    op.create_index(
        "uq_email_dispatch_active",
        "email_dispatches",
        ["application_id"],
        unique=True,
        sqlite_where=sa.text(ACTIVE),
        postgresql_where=sa.text(ACTIVE),
    )


def downgrade() -> None:
    op.drop_index("uq_email_dispatch_active", table_name="email_dispatches")
    op.drop_index("ix_email_dispatches_state", table_name="email_dispatches")
    op.drop_index("ix_email_dispatches_application_id", table_name="email_dispatches")
    op.drop_table("email_dispatches")
    op.drop_index("ix_employer_identity_links_company_key", table_name="employer_identity_links")
    op.drop_table("employer_identity_links")
