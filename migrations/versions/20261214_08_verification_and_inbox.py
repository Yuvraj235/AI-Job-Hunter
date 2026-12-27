"""Independent verifier records and the read-only Gmail inbox.

Additive: two new tables. No existing table, column or row changes.

* ``verification_records``: append-only verdicts of the independent verifier (triggers refuse
  UPDATE and DELETE on SQLite). ``require_fresh_verification`` reads them before any external
  action; with every outbound switch off, nothing reads them for a live action today.
* ``inbox_messages``: messages read from Gmail with the read-only scope (Naukri alert leads,
  application confirmations, employer replies), used for duplicate prevention and follow-up.

``downgrade`` refuses while a *live* verification record exists: older code has no verifier
gate, so rolling back would silently drop the mandatory check in front of an external action.
Otherwise both tables are renamed to ``archived_20261214_08_*`` with their rows; nothing is
dropped. ``upgrade`` restores those archives when present, and stops for a manual decision if a
table and its archive both exist.

Revision ID: 20261214_08
Revises: 20261207_07
Create Date: 2026-12-14
"""

import sqlalchemy as sa
from alembic import op

revision = "20261214_08"
down_revision = "20261207_07"
branch_labels = None
depends_on = None

TABLES = ("verification_records", "inbox_messages")
ARCHIVES = {name: f"archived_20261214_08_{name}" for name in TABLES}
# Frozen copy of job_hunter.models.VERIFICATION_RECORD_TRIGGERS (a migration never imports app code).
TRIGGERS = (
    "CREATE TRIGGER IF NOT EXISTS verification_records_no_update BEFORE UPDATE ON verification_records "
    "BEGIN SELECT RAISE(ABORT, 'verification_records is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS verification_records_no_delete BEFORE DELETE ON verification_records "
    "BEGIN SELECT RAISE(ABORT, 'verification_records is append-only'); END",
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _create_verification_records() -> None:
    op.create_table(
        "verification_records",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("entity_type", sa.String(40), nullable=False),
        sa.Column("entity_id", sa.String(64), nullable=False),
        sa.Column("action", sa.String(40), nullable=False),
        sa.Column("mode", sa.String(10), nullable=False, server_default="shadow"),
        sa.Column("content_sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("verdict", sa.String(10), nullable=False),
        sa.Column("reasons", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("checks", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("verifier_version", sa.String(40), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor", sa.String(100), nullable=False, server_default=""),
        sa.CheckConstraint("verdict IN ('pass', 'hold', 'reject')", name="ck_verification_verdict"),
        sa.CheckConstraint("mode IN ('shadow', 'live')", name="ck_verification_mode"),
    )
    op.create_index("ix_verification_lookup", "verification_records", ["entity_type", "entity_id", "action", "id"])
    op.create_index("ix_verification_records_completed_at", "verification_records", ["completed_at"])


def _create_inbox_messages() -> None:
    op.create_table(
        "inbox_messages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("gmail_message_id", sa.String(64), nullable=False),
        sa.Column("thread_id", sa.String(64), nullable=False, server_default=""),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("sender_domain", sa.String(300), nullable=False, server_default=""),
        sa.Column("subject", sa.String(300), nullable=False, server_default=""),
        sa.Column("company", sa.String(300), nullable=False, server_default=""),
        sa.Column("company_key", sa.String(300), nullable=False, server_default=""),
        sa.Column("application_id", sa.Integer(), nullable=True),
        sa.Column("job_id", sa.Integer(), nullable=True),
        sa.Column("parsed", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("gmail_message_id", name="uq_inbox_message_gmail_id"),
        sa.CheckConstraint(
            "kind IN ('naukri_alert', 'application_confirmation', 'employer_reply', 'other')",
            name="ck_inbox_message_kind",
        ),
    )
    op.create_index("ix_inbox_messages_kind", "inbox_messages", ["kind"])
    op.create_index("ix_inbox_messages_company_key", "inbox_messages", ["company_key"])
    op.create_index("ix_inbox_messages_application_id", "inbox_messages", ["application_id"])
    op.create_index("ix_inbox_messages_received_at", "inbox_messages", ["received_at"])


CREATORS = {"verification_records": _create_verification_records, "inbox_messages": _create_inbox_messages}


def upgrade() -> None:
    tables = _tables()
    for live, archive in ARCHIVES.items():
        if archive in tables and live in tables:
            raise RuntimeError(f"Both {live} and its archive {archive} exist; resolve this by hand.")
    for live in TABLES:
        if ARCHIVES[live] in tables:
            op.rename_table(ARCHIVES[live], live)  # forward recovery
        elif live not in tables:
            CREATORS[live]()
    if op.get_bind().dialect.name == "sqlite":
        for statement in TRIGGERS:
            op.execute(statement)


def downgrade() -> None:
    bind = op.get_bind()
    live = bind.execute(sa.text("SELECT COUNT(*) FROM verification_records WHERE mode = 'live'")).scalar_one()
    if live:
        raise RuntimeError(
            f"Refusing to downgrade: {live} live verification record(s) exist and older code has no verifier "
            "gate. Fix forward instead."
        )
    if bind.dialect.name == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS verification_records_no_update")
        op.execute("DROP TRIGGER IF EXISTS verification_records_no_delete")
    for name in TABLES:
        op.rename_table(name, ARCHIVES[name])
