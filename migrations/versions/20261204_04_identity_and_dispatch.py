"""P0/P1 remediation: employer identity registry and durable, content-bound email dispatch ledger.

Additive: two new tables; no existing table, column or row is changed. New application status
values (SENDING, SEND_UNCERTAIN) live in the existing ``applications.status`` string column.

Both tables are **security and audit history** (who verified which employer, and every send
attempt with the exact message digest), so this migration never deletes them:

* ``downgrade`` renames them to ``archived_20261204_04_*`` (with their indexes and constraints)
  instead of dropping them, and refuses to run while any dispatch is unresolved (reserved,
  dispatching, uncertain) or any packet is SENDING / SEND_UNCERTAIN: older code cannot finish
  or reconcile those, so a rollback then would lose track of e-mails that may have been sent;
* ``upgrade`` restores archived tables when present (forward recovery after a rollback), and
  creates them otherwise.

Constraints: CHECK constraints on kind, status, basis and dispatch state; a self foreign key
from derived boards to their parent domain and ``email_dispatches.application_id`` → applications
with ``ON DELETE RESTRICT`` (an application with send history cannot be deleted).

This revision was revised before release (it exists only on the unmerged
``feature/p0-autonomy-hardening`` branch). A database upgraded with the earlier draft of it must
be restored from its pre-upgrade backup; ``20261205_05`` refuses to run on such a schema.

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
ARCHIVES = {
    "employer_identity_links": "archived_20261204_04_employer_identity_links",
    "email_dispatches": "archived_20261204_04_email_dispatches",
}


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _create_identity_links() -> None:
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
        sa.Column("last_observed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by", sa.String(100), nullable=False, server_default=""),
        sa.Column("revoked_reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("key_version", sa.String(40), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("company_key", "kind", "value", name="uq_employer_identity_link"),
        sa.ForeignKeyConstraint(["parent_id"], ["employer_identity_links.id"], ondelete="RESTRICT",
                                name="fk_identity_link_parent"),
        sa.CheckConstraint("kind IN ('domain', 'ats_board')", name="ck_identity_link_kind"),
        sa.CheckConstraint("status IN ('verified', 'revoked', 'expired')", name="ck_identity_link_status"),
        sa.CheckConstraint(
            "basis IN ('user_confirmed', 'trusted_configuration', 'linked_from_verified_domain')",
            name="ck_identity_link_basis",
        ),
        sa.CheckConstraint("basis != 'linked_from_verified_domain' OR parent_id IS NOT NULL",
                           name="ck_identity_link_parent"),
    )
    op.create_index("ix_employer_identity_links_company_key", "employer_identity_links", ["company_key"])
    op.create_index("ix_employer_identity_links_parent_id", "employer_identity_links", ["parent_id"])


def _create_dispatches() -> None:
    op.create_table(
        "email_dispatches",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("application_id", sa.Integer(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("action", sa.String(40), nullable=False, server_default="email_send"),
        sa.Column("state", sa.String(30), nullable=False, server_default="reserved"),
        sa.Column("reservation_token", sa.String(64), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("rfc822_sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("rfc822_message_id", sa.String(250), nullable=False, server_default=""),
        sa.Column("draft_id", sa.String(200), nullable=False, server_default=""),
        sa.Column("draft_message_id", sa.String(200), nullable=False, server_default=""),
        sa.Column("draft_cleanup", sa.String(40), nullable=False, server_default=""),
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
        sa.ForeignKeyConstraint(["application_id"], ["applications.id"], ondelete="RESTRICT",
                                name="fk_email_dispatch_application"),
        sa.CheckConstraint(
            "state IN ('reserved', 'dispatching', 'dispatched', 'failed', 'uncertain', 'cancelled', "
            "'aborted', 'expired')",
            name="ck_email_dispatch_state",
        ),
        sa.CheckConstraint("attempt >= 1", name="ck_email_dispatch_attempt"),
        sa.CheckConstraint("state != 'dispatched' OR provider_message_id != ''",
                           name="ck_email_dispatch_dispatched_has_id"),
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


def upgrade() -> None:
    tables = _tables()
    for live, archive in ARCHIVES.items():
        if archive in tables:
            if live in tables:
                raise RuntimeError(f"Both {live} and its archive {archive} exist; resolve this by hand.")
            op.rename_table(archive, live)  # forward recovery: restore the preserved history
        elif live not in tables:
            (_create_identity_links if live == "employer_identity_links" else _create_dispatches)()


def downgrade() -> None:
    bind = op.get_bind()
    unresolved = bind.execute(sa.text(
        "SELECT COUNT(*) FROM email_dispatches WHERE state IN ('reserved', 'dispatching', 'uncertain')"
    )).scalar_one()
    in_flight = bind.execute(sa.text(
        "SELECT COUNT(*) FROM applications WHERE status IN ('SENDING', 'SEND_UNCERTAIN')"
    )).scalar_one()
    if unresolved or in_flight:
        raise RuntimeError(
            f"Refusing to downgrade: {unresolved} dispatch(es) and {in_flight} packet(s) have an unresolved "
            "send. Older code cannot reconcile them. Resolve them first (reconcile-send / resolve-send)."
        )
    for live, archive in ARCHIVES.items():
        op.rename_table(live, archive)  # preserved, not dropped: security and audit history
