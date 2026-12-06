"""Durable, append-only email hand-off evidence (Codex review of 08fc5e6, finding 1).

Additive: one new table, ``email_dispatch_events``. No existing table, column or row changes.

The email dispatch state machine commits a ``handoff`` row here *before* it calls Gmail. That row,
not a marker file, is the authoritative record that a message may have reached the provider.
Rows are never updated or deleted: on SQLite, two triggers refuse both. A partial unique index
allows one hand-off row per dispatch.

Existing data: dispatches created by older code have no hand-off rows. The new code treats every
interrupted ``dispatching`` dispatch as possibly sent (``uncertain``), with or without evidence,
so nothing that older code handed over can be retried.

* ``downgrade`` refuses while any dispatch is unresolved (reserved, dispatching or uncertain), or
  any packet is SENDING or SEND_UNCERTAIN. Older code recovers a ``dispatching`` row without a
  marker file as "not sent", which is the double-send defect this revision fixes. Otherwise it
  renames the table to ``archived_20261206_06_email_dispatch_events``. The rows and their
  triggers stay; the table is never dropped.
* ``upgrade`` restores that archive when present (forward recovery), and creates the table
  otherwise. If both the table and the archive exist, it stops for a manual decision.

Revision ID: 20261206_06
Revises: 20261205_05
Create Date: 2026-12-06
"""

import sqlalchemy as sa
from alembic import op

revision = "20261206_06"
down_revision = "20261205_05"
branch_labels = None
depends_on = None

LIVE = "email_dispatch_events"
ARCHIVE = "archived_20261206_06_email_dispatch_events"
# Frozen copy of job_hunter.models.DISPATCH_EVENT_TRIGGERS (a migration never imports app code).
TRIGGERS = (
    "CREATE TRIGGER IF NOT EXISTS email_dispatch_events_no_update BEFORE UPDATE ON email_dispatch_events "
    "BEGIN SELECT RAISE(ABORT, 'email_dispatch_events is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS email_dispatch_events_no_delete BEFORE DELETE ON email_dispatch_events "
    "BEGIN SELECT RAISE(ABORT, 'email_dispatch_events is append-only'); END",
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _create() -> None:
    op.create_table(
        LIVE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("dispatch_id", sa.Integer(), nullable=False),
        sa.Column("application_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("rfc822_sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("actor", sa.String(100), nullable=False, server_default=""),
        sa.Column("details", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["dispatch_id"], ["email_dispatches.id"], ondelete="RESTRICT",
                                name="fk_email_dispatch_event_dispatch"),
        sa.CheckConstraint("kind IN ('handoff', 'outcome', 'recovery', 'resolution')",
                           name="ck_email_dispatch_event_kind"),
    )
    op.create_index("ix_email_dispatch_events_dispatch_id", LIVE, ["dispatch_id"])
    op.create_index("ix_email_dispatch_events_application_id", LIVE, ["application_id"])
    op.create_index("uq_email_dispatch_event_handoff", LIVE, ["dispatch_id"], unique=True,
                    sqlite_where=sa.text("kind = 'handoff'"), postgresql_where=sa.text("kind = 'handoff'"))


def upgrade() -> None:
    tables = _tables()
    if ARCHIVE in tables:
        if LIVE in tables:
            raise RuntimeError(f"Both {LIVE} and its archive {ARCHIVE} exist; resolve this by hand.")
        op.rename_table(ARCHIVE, LIVE)  # forward recovery: the preserved evidence returns
    elif LIVE not in tables:
        _create()
    if op.get_bind().dialect.name == "sqlite":
        for statement in TRIGGERS:
            op.execute(statement)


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
            "send. Older code may treat an interrupted hand-off as not sent and send it again. Resolve them "
            "first (reconcile-send / resolve-send)."
        )
    op.rename_table(LIVE, ARCHIVE)  # preserved with its triggers, never dropped: send evidence
