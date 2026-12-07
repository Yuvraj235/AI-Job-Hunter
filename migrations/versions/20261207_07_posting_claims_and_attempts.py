"""Phase B: canonical posting claims and the owner-assisted application-attempt ledger.

Additive: three new tables. No existing table, column or row changes.

* ``posting_claims``: which packet owns a canonical employer posting, so the same vacancy
  listed by several sources never gets two packets (one active claim per posting and per
  packet, partial unique indexes).
* ``application_attempts``: one row per owner-assisted attempt (reserved → handed_off →
  awaiting_owner_confirmation / uncertain → submitted / not_submitted, or cancelled / expired
  before the hand-off). At most one active attempt per packet and per posting.
* ``application_attempt_events``: append-only evidence (triggers refuse UPDATE and DELETE on
  SQLite). The ``handoff`` row is committed before the CV is uploaded or the form is handed to
  the owner.

Existing data: packets prepared by older code have no claim; the new code claims a posting the
next time a packet is prepared or an attempt is reserved, and refuses either when another packet
already holds the posting.

* ``downgrade`` refuses whenever the ledger holds a record whose duplicate prevention older code
  (schema 06) cannot enforce, because it has no posting claims and no attempt ledger:

  - any attempt that is open (reserved, handed_off, awaiting_owner_confirmation, uncertain) or
    was ever handed to the owner (submitted, not_submitted, or any row with ``handed_off_at``):
    the application may have reached the employer, and only this ledger says so;
  - any active posting claim (``released_at IS NULL``): older code could prepare a second packet
    for a posting that a packet already owns.

  It changes nothing when it refuses; fix forward instead (docs/DEPLOYMENT.md, "Rolling back
  Phase B"). Only a ledger holding nothing enforceable (attempts cancelled or expired before any
  hand-off, released claims) is archived: the three tables are renamed to
  ``archived_20261207_07_*`` with their rows and triggers. Nothing is ever dropped.
* ``upgrade`` restores those archives when present (forward recovery) and creates the tables
  otherwise. If a table and its archive both exist, it stops for a manual decision.

Revision ID: 20261207_07
Revises: 20261206_06
Create Date: 2026-12-07
"""

import sqlalchemy as sa
from alembic import op

revision = "20261207_07"
down_revision = "20261206_06"
branch_labels = None
depends_on = None

TABLES = ("posting_claims", "application_attempts", "application_attempt_events")
ARCHIVES = {name: f"archived_20261207_07_{name}" for name in TABLES}
ACTIVE = "state IN ('reserved', 'handed_off', 'awaiting_owner_confirmation', 'uncertain')"
#: Attempts older code cannot represent: anything not closed before a hand-off.
ENFORCED_ATTEMPTS = "state NOT IN ('cancelled', 'expired') OR handed_off_at IS NOT NULL"
ACTIVE_CLAIMS = "released_at IS NULL"
# Frozen copy of job_hunter.models.ATTEMPT_EVENT_TRIGGERS (a migration never imports app code).
TRIGGERS = (
    "CREATE TRIGGER IF NOT EXISTS application_attempt_events_no_update BEFORE UPDATE ON application_attempt_events "
    "BEGIN SELECT RAISE(ABORT, 'application_attempt_events is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS application_attempt_events_no_delete BEFORE DELETE ON application_attempt_events "
    "BEGIN SELECT RAISE(ABORT, 'application_attempt_events is append-only'); END",
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _create_claims() -> None:
    op.create_table(
        "posting_claims",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("posting_key", sa.String(300), nullable=False),
        sa.Column("application_id", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("release_reason", sa.Text(), nullable=False, server_default=""),
        sa.ForeignKeyConstraint(["application_id"], ["applications.id"], ondelete="RESTRICT",
                                name="fk_posting_claim_application"),
    )
    op.create_index("ix_posting_claims_posting_key", "posting_claims", ["posting_key"])
    op.create_index("ix_posting_claims_application_id", "posting_claims", ["application_id"])
    op.create_index("ix_posting_claims_job_id", "posting_claims", ["job_id"])
    op.create_index("uq_posting_claim_active_key", "posting_claims", ["posting_key"], unique=True,
                    sqlite_where=sa.text("released_at IS NULL"), postgresql_where=sa.text("released_at IS NULL"))
    op.create_index("uq_posting_claim_active_application", "posting_claims", ["application_id"], unique=True,
                    sqlite_where=sa.text("released_at IS NULL"), postgresql_where=sa.text("released_at IS NULL"))


def _create_attempts() -> None:
    op.create_table(
        "application_attempts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("application_id", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("mode", sa.String(20), nullable=False, server_default="assisted"),
        sa.Column("state", sa.String(30), nullable=False, server_default="reserved"),
        sa.Column("reservation_token", sa.String(64), nullable=False),
        sa.Column("posting_key", sa.String(300), nullable=False, server_default=""),
        sa.Column("application_url", sa.String(1000), nullable=False, server_default=""),
        sa.Column("content_sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("approval_id", sa.Integer(), nullable=True),
        sa.Column("vacancy_status", sa.String(20), nullable=False, server_default=""),
        sa.Column("vacancy_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("vacancy_evidence", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("actor", sa.String(100), nullable=False, server_default=""),
        sa.Column("reserved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("handed_off_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome_reported_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_by", sa.String(100), nullable=False, server_default=""),
        sa.Column("withdrawal_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome", sa.String(40), nullable=False, server_default=""),
        sa.Column("evidence", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.ForeignKeyConstraint(["application_id"], ["applications.id"], ondelete="RESTRICT",
                                name="fk_application_attempt_application"),
        sa.UniqueConstraint("application_id", "attempt", name="uq_application_attempt_number"),
        sa.UniqueConstraint("reservation_token", name="uq_application_attempt_token"),
        sa.CheckConstraint(
            "state IN ('reserved', 'handed_off', 'awaiting_owner_confirmation', 'uncertain', 'submitted', "
            "'not_submitted', 'cancelled', 'expired')", name="ck_application_attempt_state"),
        sa.CheckConstraint("attempt >= 1", name="ck_application_attempt_number"),
        sa.CheckConstraint("state NOT IN ('handed_off', 'awaiting_owner_confirmation', 'submitted') "
                           "OR handed_off_at IS NOT NULL", name="ck_application_attempt_handoff_time"),
    )
    op.create_index("ix_application_attempts_application_id", "application_attempts", ["application_id"])
    op.create_index("ix_application_attempts_job_id", "application_attempts", ["job_id"])
    op.create_index("ix_application_attempts_state", "application_attempts", ["state"])
    op.create_index("uq_application_attempt_active", "application_attempts", ["application_id"], unique=True,
                    sqlite_where=sa.text(ACTIVE), postgresql_where=sa.text(ACTIVE))
    op.create_index("uq_application_attempt_active_posting", "application_attempts", ["posting_key"], unique=True,
                    sqlite_where=sa.text(f"{ACTIVE} AND posting_key != ''"),
                    postgresql_where=sa.text(f"{ACTIVE} AND posting_key != ''"))


def _create_events() -> None:
    op.create_table(
        "application_attempt_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("attempt_id", sa.Integer(), nullable=False),
        sa.Column("application_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("actor", sa.String(100), nullable=False, server_default=""),
        sa.Column("details", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["attempt_id"], ["application_attempts.id"], ondelete="RESTRICT",
                                name="fk_application_attempt_event_attempt"),
        sa.CheckConstraint(
            "kind IN ('reservation', 'handoff', 'release', 'outcome', 'recovery', 'resolution', 'withdrawal')",
            name="ck_application_attempt_event_kind"),
    )
    op.create_index("ix_application_attempt_events_attempt_id", "application_attempt_events", ["attempt_id"])
    op.create_index("ix_application_attempt_events_application_id", "application_attempt_events",
                    ["application_id"])
    op.create_index("uq_application_attempt_event_handoff", "application_attempt_events", ["attempt_id"],
                    unique=True, sqlite_where=sa.text("kind = 'handoff'"),
                    postgresql_where=sa.text("kind = 'handoff'"))


CREATORS = {"posting_claims": _create_claims, "application_attempts": _create_attempts,
            "application_attempt_events": _create_events}


def upgrade() -> None:
    tables = _tables()
    for live, archive in ARCHIVES.items():
        if archive in tables and live in tables:
            raise RuntimeError(f"Both {live} and its archive {archive} exist; resolve this by hand.")
    for live in TABLES:  # parents first: the events reference the attempts
        if ARCHIVES[live] in tables:
            op.rename_table(ARCHIVES[live], live)  # forward recovery: the preserved history returns
        elif live not in tables:
            CREATORS[live]()
    if op.get_bind().dialect.name == "sqlite":
        for statement in TRIGGERS:
            op.execute(statement)


def _enforced_history(bind: sa.engine.Connection) -> list[str]:
    """What the ledger enforces that schema 06 code could not ([] when nothing would be lost)."""
    found = []
    states = bind.execute(sa.text(
        f"SELECT state, COUNT(*) FROM application_attempts WHERE {ENFORCED_ATTEMPTS} GROUP BY state ORDER BY state"
    )).all()
    if states:
        found.append("application attempts that are open or were handed to the owner ("
                     + ", ".join(f"{count} {state}" for state, count in states)
                     + "): the application may have reached the employer, and only this ledger records it")
    claims = bind.execute(sa.text(f"SELECT COUNT(*) FROM posting_claims WHERE {ACTIVE_CLAIMS}")).scalar_one()
    if claims:
        found.append(f"{claims} active posting claim(s): each keeps a second packet from being prepared for a "
                     "posting another packet already owns")
    return found


def downgrade() -> None:
    bind = op.get_bind()
    if enforced := _enforced_history(bind):
        raise RuntimeError(
            "Refusing to downgrade below 20261207_07. Code at schema 20261206_06 has no posting claims and no "
            "application-attempt ledger, so it would silently stop enforcing: " + "; ".join(enforced) + ". "
            "Nothing was changed. Do not restore an older backup over this database either (it would erase these "
            "records). Fix forward instead, with DRY_RUN=true, ASSISTED_SUBMIT_ENABLED=false and the emergency "
            "stop on in the meantime (docs/DEPLOYMENT.md, \"Rolling back Phase B\")."
        )
    for live in reversed(TABLES):
        op.rename_table(live, ARCHIVES[live])  # preserved with triggers and rows, never dropped
