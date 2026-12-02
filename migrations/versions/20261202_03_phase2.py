"""Phase 2: pipeline statuses, eligibility details, approvals, source health, ATS boards,
tailored CVs, contact forms, contact hierarchy and Gmail tracking.

Additive only: no table or row is deleted. Eligibility values are mapped to the Phase 2
taxonomy; ``downgrade`` maps them back.

Revision ID: 20261202_03
Revises: 20261202_02
Create Date: 2026-12-02
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import sqlite

revision = "20261202_03"
down_revision = "20261202_02"
branch_labels = None
depends_on = None

FORWARD = {
    "CONFIRMED_REMOTE_INDIA": "ELIGIBLE_CONFIRMED",
    "CONFIRMED_INTERNATIONAL_CONTRACTOR": "ELIGIBLE_CONTRACTOR",
    "CONFIRMED_INDIA_EOR": "ELIGIBLE_EOR",
    "REJECTED_COUNTRY_RESTRICTION": "INELIGIBLE",
    "REJECTED_RELOCATION": "INELIGIBLE",
    "UNKNOWN_REQUIRES_INVESTIGATION": "UNKNOWN_REQUIRES_REVIEW",
}
BACKWARD = {
    "ELIGIBLE_CONFIRMED": "CONFIRMED_REMOTE_INDIA",
    "ELIGIBLE_CONTRACTOR": "CONFIRMED_INTERNATIONAL_CONTRACTOR",
    "ELIGIBLE_EOR": "CONFIRMED_INDIA_EOR",
    "INELIGIBLE": "REJECTED_COUNTRY_RESTRICTION",
    "UNKNOWN_REQUIRES_REVIEW": "UNKNOWN_REQUIRES_INVESTIGATION",
}


def _map(table: str, column: str, mapping: dict[str, str]) -> None:
    for old, new in mapping.items():
        op.execute(sa.text(f"UPDATE {table} SET {column} = :new WHERE {column} = :old").bindparams(old=old, new=new))


def upgrade() -> None:
    with op.batch_alter_table("jobs") as batch:
        batch.add_column(sa.Column("pipeline_status", sa.String(40), nullable=False, server_default="DISCOVERED"))
        batch.add_column(sa.Column("eligibility_details", sqlite.JSON(), nullable=False, server_default="{}"))
        batch.add_column(sa.Column("eligibility_confidence", sa.Float(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("eligibility_verified_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("seniority", sa.String(40), nullable=False, server_default="unknown"))
        batch.add_column(sa.Column("min_years_required", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("is_relevant", sa.Boolean(), nullable=True))
        batch.add_column(sa.Column("official_vacancy_status", sa.String(30), nullable=False, server_default="unknown"))
        batch.add_column(sa.Column("official_vacancy_url", sa.String(1000), nullable=False, server_default=""))
        batch.add_column(sa.Column("official_verified_at", sa.DateTime(timezone=True), nullable=True))
        batch.create_index("ix_jobs_pipeline_status", ["pipeline_status"])

    with op.batch_alter_table("company_research") as batch:
        batch.add_column(sa.Column("official_url", sa.String(1000), nullable=False, server_default=""))
        batch.add_column(sa.Column("speculative_status", sa.String(40), nullable=False, server_default="unknown"))
        batch.add_column(sa.Column("researched_at", sa.DateTime(timezone=True), nullable=True))

    with op.batch_alter_table("contacts") as batch:
        batch.add_column(sa.Column("channel_type", sa.String(60), nullable=False, server_default=""))
        batch.add_column(sa.Column("rank", sa.Integer(), nullable=False, server_default="99"))
        batch.add_column(sa.Column("confidence", sa.Float(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True))

    with op.batch_alter_table("applications") as batch:
        batch.add_column(sa.Column("tailored_cv_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("cover_letter", sa.Text(), nullable=False, server_default=""))
        batch.add_column(sa.Column("answers", sqlite.JSON(), nullable=False, server_default="{}"))
        batch.add_column(sa.Column("recipient", sa.String(320), nullable=False, server_default=""))
        batch.add_column(sa.Column("gmail_draft_id", sa.String(200), nullable=False, server_default=""))
        batch.add_column(sa.Column("gmail_message_id", sa.String(200), nullable=False, server_default=""))
        batch.add_column(sa.Column("gmail_thread_id", sa.String(200), nullable=False, server_default=""))
        batch.add_column(sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("reply_received_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("next_action", sa.String(300), nullable=False, server_default=""))
        batch.add_column(sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True))

    with op.batch_alter_table("follow_ups") as batch:
        batch.add_column(sa.Column("sequence", sa.Integer(), nullable=False, server_default="1"))
        batch.add_column(sa.Column("subject", sa.String(500), nullable=False, server_default=""))
        batch.add_column(sa.Column("reason", sa.Text(), nullable=False, server_default=""))

    op.create_table(
        "status_transitions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("entity_type", sa.String(40), nullable=False),
        sa.Column("entity_id", sa.String(100), nullable=False),
        sa.Column("from_status", sa.String(40), nullable=False, server_default=""),
        sa.Column("to_status", sa.String(40), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("actor", sa.String(100), nullable=False, server_default="system"),
        sa.Column("run_id", sa.String(36), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_status_transitions_entity", "status_transitions", ["entity_type", "entity_id"])
    op.create_index("ix_status_transitions_created_at", "status_transitions", ["created_at"])

    op.create_table(
        "approvals",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("entity_type", sa.String(40), nullable=False),
        sa.Column("entity_id", sa.String(100), nullable=False),
        sa.Column("action", sa.String(40), nullable=False),
        sa.Column("decision", sa.String(20), nullable=False, server_default="approved"),
        sa.Column("content_sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("actor", sa.String(100), nullable=False, server_default="local_user"),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_approvals_entity", "approvals", ["entity_type", "entity_id", "action"])

    op.create_table(
        "source_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("run_id", sa.String(36), nullable=False),
        sa.Column("source", sa.String(120), nullable=False),
        sa.Column("method", sa.String(120), nullable=False, server_default=""),
        sa.Column("ok", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("rate_limited", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("discovered", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("valid", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("filtered_irrelevant", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("duplicates", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("selected", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_source_runs_run_id", "source_runs", ["run_id"])
    op.create_index("ix_source_runs_source_started", "source_runs", ["source", "started_at"])

    op.create_table(
        "ats_boards",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("provider", sa.String(40), nullable=False),
        sa.Column("slug", sa.String(200), nullable=False),
        sa.Column("company", sa.String(300), nullable=False, server_default=""),
        sa.Column("company_key", sa.String(300), nullable=False, server_default=""),
        sa.Column("company_url", sa.String(1000), nullable=False, server_default=""),
        sa.Column("discovered_from_url", sa.String(1000), nullable=False, server_default=""),
        sa.Column("status", sa.String(30), nullable=False, server_default="active"),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_job_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("provider", "slug", name="uq_ats_board"),
    )
    op.create_index("ix_ats_boards_company_key", "ats_boards", ["company_key"])

    op.create_table(
        "tailored_cvs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("source_resume_sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("content_sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("markdown_path", sa.String(500), nullable=False, server_default=""),
        sa.Column("docx_path", sa.String(500), nullable=False, server_default=""),
        sa.Column("pdf_path", sa.String(500), nullable=False, server_default=""),
        sa.Column("changes", sqlite.JSON(), nullable=False, server_default="{}"),
        sa.Column("truth_check", sqlite.JSON(), nullable=False, server_default="{}"),
        sa.Column("material_change", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("review_status", sa.String(30), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("job_id", "content_sha256", name="uq_tailored_cv_content"),
    )
    op.create_index("ix_tailored_cvs_job_id", "tailored_cvs", ["job_id"])

    op.create_table(
        "contact_forms",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_key", sa.String(300), nullable=False),
        sa.Column("company", sa.String(300), nullable=False, server_default=""),
        sa.Column("url", sa.String(1000), nullable=False),
        sa.Column("purpose", sa.String(40), nullable=False, server_default="unknown"),
        sa.Column("appropriate_for_recruitment", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("supports_file_upload", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("captcha_detected", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("fields", sqlite.JSON(), nullable=False, server_default="[]"),
        sa.Column("evidence", sa.Text(), nullable=False, server_default=""),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("company_key", "url", name="uq_contact_form"),
    )
    op.create_index("ix_contact_forms_company_key", "contact_forms", ["company_key"])

    # Data: map eligibility to the Phase 2 taxonomy and seed pipeline statuses.
    _map("jobs", "eligibility_status", FORWARD)
    _map("job_history", "from_eligibility", FORWARD)
    _map("job_history", "to_eligibility", FORWARD)
    op.execute(sa.text("UPDATE jobs SET pipeline_status = 'REJECTED' WHERE eligibility_status = 'INELIGIBLE'"))
    op.execute(
        sa.text(
            "UPDATE jobs SET pipeline_status = 'ELIGIBLE' WHERE eligibility_status IN "
            "('ELIGIBLE_CONFIRMED','ELIGIBLE_CONTRACTOR','ELIGIBLE_EOR')"
        )
    )
    op.execute(
        sa.text("UPDATE jobs SET pipeline_status = 'ELIGIBILITY_PENDING' WHERE eligibility_status = 'UNKNOWN_REQUIRES_REVIEW'")
    )
    op.execute(sa.text("UPDATE applications SET status = 'DRAFT_READY' WHERE status IN ('prepared', 'draft_only')"))
    op.execute(
        sa.text(
            "UPDATE contacts SET channel_type = 'official_recruitment_email', rank = 1, confidence = 0.8 "
            "WHERE source_type = 'generic_company_contact'"
        )
    )
    op.execute(
        sa.text(
            "UPDATE contacts SET channel_type = 'job_posting_contact', rank = 1, confidence = 0.9 "
            "WHERE source_type = 'job_posting_contact'"
        )
    )


def downgrade() -> None:
    _map("jobs", "eligibility_status", BACKWARD)
    _map("job_history", "from_eligibility", BACKWARD)
    _map("job_history", "to_eligibility", BACKWARD)
    op.execute(sa.text("UPDATE applications SET status = 'prepared' WHERE status IN ('DRAFT_READY', 'AWAITING_APPROVAL', 'APPROVED')"))
    for table in ("contact_forms", "tailored_cvs", "ats_boards", "source_runs", "approvals", "status_transitions"):
        op.drop_table(table)
    with op.batch_alter_table("follow_ups") as batch:
        for column in ("sequence", "subject", "reason"):
            batch.drop_column(column)
    with op.batch_alter_table("applications") as batch:
        for column in (
            "tailored_cv_id", "cover_letter", "answers", "recipient", "gmail_draft_id", "gmail_message_id",
            "gmail_thread_id", "sent_at", "reply_received_at", "next_action", "updated_at",
        ):
            batch.drop_column(column)
    with op.batch_alter_table("contacts") as batch:
        for column in ("channel_type", "rank", "confidence", "verified_at"):
            batch.drop_column(column)
    with op.batch_alter_table("company_research") as batch:
        for column in ("official_url", "speculative_status", "researched_at"):
            batch.drop_column(column)
    with op.batch_alter_table("jobs") as batch:
        batch.drop_index("ix_jobs_pipeline_status")
        for column in (
            "pipeline_status", "eligibility_details", "eligibility_confidence", "eligibility_verified_at",
            "seniority", "min_years_required", "is_relevant", "official_vacancy_status",
            "official_vacancy_url", "official_verified_at",
        ):
            batch.drop_column(column)
