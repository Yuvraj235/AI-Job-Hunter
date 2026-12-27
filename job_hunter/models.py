from datetime import UTC, datetime

from sqlalchemy import (
    DDL,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    text,
)
from sqlalchemy.dialects.sqlite import JSON
from sqlalchemy.orm import Mapped, mapped_column, relationship

from job_hunter.database import Base


def utc_now() -> datetime:
    return datetime.now(UTC)


class CandidateProfile(Base):
    __tablename__ = "candidate_profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    full_name: Mapped[str] = mapped_column(String(200), default="")
    email: Mapped[str] = mapped_column(String(320), default="")
    location: Mapped[str] = mapped_column(String(200), default="")
    resume_hash: Mapped[str] = mapped_column(String(64), default="")
    resume_path: Mapped[str] = mapped_column(String(500), default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("fingerprint", name="uq_jobs_fingerprint"),
        Index("ix_jobs_score", "score"),
        Index("ix_jobs_status", "status"),
        Index("ix_jobs_eligibility", "eligibility_status"),
        Index("ix_jobs_posted_at", "posted_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    source: Mapped[str] = mapped_column(String(80), index=True)
    source_job_id: Mapped[str] = mapped_column(String(200), default="")
    title: Mapped[str] = mapped_column(String(300), index=True)
    company: Mapped[str] = mapped_column(String(300), index=True)
    location: Mapped[str] = mapped_column(String(500), default="")
    country: Mapped[str] = mapped_column(String(100), default="")
    remote_type: Mapped[str] = mapped_column(String(80), default="unknown")
    job_type: Mapped[str] = mapped_column(String(100), default="")
    language: Mapped[str] = mapped_column(String(30), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    source_url: Mapped[str] = mapped_column(String(1000), default="")
    application_url: Mapped[str] = mapped_column(String(1000), default="")
    company_url: Mapped[str] = mapped_column(String(1000), default="")
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    industry: Mapped[str] = mapped_column(String(300), default="")
    company_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    company_stage: Mapped[str] = mapped_column(String(100), default="unknown")
    is_startup: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    eligibility_status: Mapped[str] = mapped_column(
        String(80), default="UNKNOWN_REQUIRES_REVIEW"
    )
    eligibility_reason: Mapped[str] = mapped_column(Text, default="")
    eligibility_evidence: Mapped[list] = mapped_column(JSON, default=list)
    quality_status: Mapped[str] = mapped_column(String(40), default="pending")
    score: Mapped[int] = mapped_column(Integer, default=0)
    score_breakdown: Mapped[dict] = mapped_column(JSON, default=dict)
    match_details: Mapped[dict] = mapped_column(JSON, default=dict)
    rejection_reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(50), default="discovered")
    # Phase 2: canonical lifecycle (see job_hunter.statuses.PipelineStatus).
    pipeline_status: Mapped[str] = mapped_column(String(40), default="DISCOVERED", index=True)
    eligibility_details: Mapped[dict] = mapped_column(JSON, default=dict)
    eligibility_confidence: Mapped[float] = mapped_column(Float, default=0.0)
    eligibility_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    seniority: Mapped[str] = mapped_column(String(40), default="unknown")
    min_years_required: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_relevant: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    official_vacancy_status: Mapped[str] = mapped_column(String(30), default="unknown")
    official_vacancy_url: Mapped[str] = mapped_column(String(1000), default="")
    official_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    metadata_json: Mapped[dict] = mapped_column("metadata", JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    agent_tasks: Mapped[list["AgentTask"]] = relationship(
        back_populates="job", cascade="all, delete-orphan"
    )
    applications: Mapped[list["Application"]] = relationship(
        back_populates="job", cascade="all, delete-orphan"
    )


class JobHistory(Base):
    __tablename__ = "job_history"
    __table_args__ = (Index("ix_job_history_job_changed", "job_id", "changed_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    run_id: Mapped[str] = mapped_column(String(36), index=True)
    from_status: Mapped[str] = mapped_column(String(50), default="new")
    to_status: Mapped[str] = mapped_column(String(50), default="discovered")
    from_eligibility: Mapped[str] = mapped_column(String(80), default="")
    to_eligibility: Mapped[str] = mapped_column(String(80), default="")
    from_score: Mapped[int] = mapped_column(Integer, default=0)
    to_score: Mapped[int] = mapped_column(Integer, default=0)
    snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class AgentTask(Base):
    __tablename__ = "agent_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[str] = mapped_column(String(36), unique=True, index=True)
    correlation_id: Mapped[str] = mapped_column(String(36), index=True)
    job_id: Mapped[int | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="CASCADE"), nullable=True, index=True
    )
    agent_name: Mapped[str] = mapped_column(String(100), index=True)
    task_type: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(30), default="queued", index=True)
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    input_payload: Mapped[dict] = mapped_column(JSON, default=dict)
    output_payload: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    job: Mapped[Job | None] = relationship(back_populates="agent_tasks")


class CompanyResearch(Base):
    __tablename__ = "company_research"
    __table_args__ = (UniqueConstraint("company_key", name="uq_company_research_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_key: Mapped[str] = mapped_column(String(300), nullable=False)
    company: Mapped[str] = mapped_column(String(300))
    domain: Mapped[str] = mapped_column(String(500), default="")
    careers_url: Mapped[str] = mapped_column(String(1000), default="")
    research: Mapped[dict] = mapped_column(JSON, default=dict)
    evidence: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(40), default="pending")
    official_url: Mapped[str] = mapped_column(String(1000), default="")
    speculative_status: Mapped[str] = mapped_column(String(40), default="unknown")
    researched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class Contact(Base):
    __tablename__ = "contacts"
    __table_args__ = (UniqueConstraint("company_key", "email", name="uq_contact_company_email"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_key: Mapped[str] = mapped_column(String(300), index=True)
    company: Mapped[str] = mapped_column(String(300))
    name: Mapped[str] = mapped_column(String(300), default="")
    email: Mapped[str] = mapped_column(String(320))
    role: Mapped[str] = mapped_column(String(200), default="")
    evidence_url: Mapped[str] = mapped_column(String(1000), default="")
    source_type: Mapped[str] = mapped_column(String(60), default="generic_company_contact")
    # Phase 2: contact hierarchy (lower rank = preferred channel) and verification.
    channel_type: Mapped[str] = mapped_column(String(60), default="")
    rank: Mapped[int] = mapped_column(Integer, default=99)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class Application(Base):
    __tablename__ = "applications"
    __table_args__ = (UniqueConstraint("job_id", "channel", name="uq_application_job_channel"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    channel: Mapped[str] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(40), default="prepared")
    subject: Mapped[str] = mapped_column(String(500), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    resume_variant: Mapped[str] = mapped_column(String(500), default="")
    application_url: Mapped[str] = mapped_column(String(1000), default="")
    authorized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    tailored_cv_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cover_letter: Mapped[str] = mapped_column(Text, default="")
    answers: Mapped[dict] = mapped_column(JSON, default=dict)
    recipient: Mapped[str] = mapped_column(String(320), default="")
    gmail_draft_id: Mapped[str] = mapped_column(String(200), default="")
    gmail_message_id: Mapped[str] = mapped_column(String(200), default="")
    gmail_thread_id: Mapped[str] = mapped_column(String(200), default="")
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reply_received_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    next_action: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=True
    )

    job: Mapped[Job] = relationship(back_populates="applications")


class FollowUp(Base):
    __tablename__ = "follow_ups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    application_id: Mapped[int] = mapped_column(
        ForeignKey("applications.id", ondelete="CASCADE"), index=True
    )
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    draft: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(40), default="queued")
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sequence: Mapped[int] = mapped_column(Integer, default=1)
    subject: Mapped[str] = mapped_column(String(500), default="")
    reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class AuditEvent(Base):
    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_type: Mapped[str] = mapped_column(String(100), index=True)
    entity_type: Mapped[str] = mapped_column(String(100), default="")
    entity_id: Mapped[str] = mapped_column(String(100), default="")
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class StatusTransition(Base):
    """Every lifecycle change for jobs and applications, with timestamp and reason."""

    __tablename__ = "status_transitions"
    __table_args__ = (Index("ix_status_transitions_entity", "entity_type", "entity_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[str] = mapped_column(String(100))
    from_status: Mapped[str] = mapped_column(String(40), default="")
    to_status: Mapped[str] = mapped_column(String(40))
    reason: Mapped[str] = mapped_column(Text, default="")
    actor: Mapped[str] = mapped_column(String(100), default="system")
    run_id: Mapped[str] = mapped_column(String(36), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)


class Approval(Base):
    """A human decision about one exact item (content hash) for one outbound action."""

    __tablename__ = "approvals"
    __table_args__ = (Index("ix_approvals_entity", "entity_type", "entity_id", "action"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[str] = mapped_column(String(100))
    action: Mapped[str] = mapped_column(String(40))
    decision: Mapped[str] = mapped_column(String(20), default="approved")
    content_sha256: Mapped[str] = mapped_column(String(64), default="")
    actor: Mapped[str] = mapped_column(String(100), default="local_user")
    note: Mapped[str] = mapped_column(Text, default="")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class SourceRun(Base):
    """Per-source health for every discovery run."""

    __tablename__ = "source_runs"
    __table_args__ = (Index("ix_source_runs_source_started", "source", "started_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[str] = mapped_column(String(36), index=True)
    source: Mapped[str] = mapped_column(String(120))
    method: Mapped[str] = mapped_column(String(120), default="")
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    error: Mapped[str] = mapped_column(Text, default="")
    rate_limited: Mapped[bool] = mapped_column(Boolean, default=False)
    discovered: Mapped[int] = mapped_column(Integer, default=0)
    valid: Mapped[int] = mapped_column(Integer, default=0)
    filtered_irrelevant: Mapped[int] = mapped_column(Integer, default=0)
    duplicates: Mapped[int] = mapped_column(Integer, default=0)
    selected: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AtsBoard(Base):
    """An employer's official ATS board, discovered from an application URL or configured."""

    __tablename__ = "ats_boards"
    __table_args__ = (UniqueConstraint("provider", "slug", name="uq_ats_board"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(40))
    slug: Mapped[str] = mapped_column(String(200))
    company: Mapped[str] = mapped_column(String(300), default="")
    company_key: Mapped[str] = mapped_column(String(300), default="", index=True)
    company_url: Mapped[str] = mapped_column(String(1000), default="")
    discovered_from_url: Mapped[str] = mapped_column(String(1000), default="")
    status: Mapped[str] = mapped_column(String(30), default="active")
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_job_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


#: Allowed values, enforced by CHECK constraints (migration 20261204_04).
IDENTITY_LINK_KINDS = ("domain", "ats_board")
IDENTITY_LINK_STATUSES = ("verified", "revoked", "expired")
IDENTITY_LINK_BASES = ("user_confirmed", "trusted_configuration", "linked_from_verified_domain")


class EmployerIdentityLink(Base):
    """One independently established fact about an employer's identity: a domain or an ATS board.

    Written only by trusted paths (see ``job_hunter.employer_identity``): explicit local-user
    confirmation, a board-registry entry the user marked verified, or an ATS board linked from
    an already verified employer domain. A job source's own company URL, company name, ATS URL
    or fetched page never writes here; those stay claims. Every link expires (``expires_at``)
    unless renewed; rows are revoked or expired, never deleted (security audit history).
    """

    __tablename__ = "employer_identity_links"
    __table_args__ = (
        UniqueConstraint("company_key", "kind", "value", name="uq_employer_identity_link"),
        CheckConstraint("kind IN ('domain', 'ats_board')", name="ck_identity_link_kind"),
        CheckConstraint("status IN ('verified', 'revoked', 'expired')", name="ck_identity_link_status"),
        CheckConstraint(
            "basis IN ('user_confirmed', 'trusted_configuration', 'linked_from_verified_domain')",
            name="ck_identity_link_basis",
        ),
        CheckConstraint(
            "basis != 'linked_from_verified_domain' OR parent_id IS NOT NULL", name="ck_identity_link_parent"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_key: Mapped[str] = mapped_column(String(300), index=True)
    company: Mapped[str] = mapped_column(String(300), default="")
    kind: Mapped[str] = mapped_column(String(20))  # "domain" | "ats_board"
    value: Mapped[str] = mapped_column(String(300))  # registrable domain or "provider:slug"
    status: Mapped[str] = mapped_column(String(20), default="verified")
    basis: Mapped[str] = mapped_column(String(60), default="")
    evidence_url: Mapped[str] = mapped_column(String(1000), default="")
    verified_by: Mapped[str] = mapped_column(String(100), default="")
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("employer_identity_links.id", ondelete="RESTRICT", name="fk_identity_link_parent"),
        nullable=True, index=True,
    )
    note: Mapped[str] = mapped_column(Text, default="")
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    last_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by: Mapped[str] = mapped_column(String(100), default="")
    revoked_reason: Mapped[str] = mapped_column(Text, default="")
    key_version: Mapped[str] = mapped_column(String(40), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


#: Dispatch states that hold (or may have used) the application's single send slot.
ACTIVE_DISPATCH_STATES = ("reserved", "dispatching", "uncertain", "dispatched")


DISPATCH_STATES = (
    "reserved", "dispatching", "dispatched", "failed", "uncertain", "cancelled", "aborted", "expired",
)


class EmailDispatch(Base):
    """Durable, per-attempt ledger of one email send (see ``job_hunter.email_dispatch``).

    ``reserved`` → ``dispatching`` (exact message fixed: ``rfc822_sha256``) → hand-off →
    ``dispatched`` / ``failed`` (provider refused, not sent) / ``uncertain`` (outcome unknown);
    or, before the hand-off, ``cancelled`` (withdrawn), ``aborted`` (authorization no longer
    valid, emergency stop) or ``expired`` (process stopped before the hand-off). At most one row
    per application may be in an active state (partial unique index). Rows are security audit
    history: never deleted, and an application with dispatches cannot be deleted (RESTRICT).
    """

    __tablename__ = "email_dispatches"
    __table_args__ = (
        UniqueConstraint("application_id", "attempt", name="uq_email_dispatch_attempt"),
        UniqueConstraint("reservation_token", name="uq_email_dispatch_token"),
        CheckConstraint(
            "state IN ('reserved', 'dispatching', 'dispatched', 'failed', 'uncertain', 'cancelled', "
            "'aborted', 'expired')",
            name="ck_email_dispatch_state",
        ),
        CheckConstraint("attempt >= 1", name="ck_email_dispatch_attempt"),
        CheckConstraint(
            "state != 'dispatched' OR provider_message_id != ''", name="ck_email_dispatch_dispatched_has_id"
        ),
        Index(
            "uq_email_dispatch_active",
            "application_id",
            unique=True,
            sqlite_where=text("state IN ('reserved', 'dispatching', 'uncertain', 'dispatched')"),
            postgresql_where=text("state IN ('reserved', 'dispatching', 'uncertain', 'dispatched')"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    application_id: Mapped[int] = mapped_column(
        ForeignKey("applications.id", ondelete="RESTRICT", name="fk_email_dispatch_application"), index=True
    )
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    action: Mapped[str] = mapped_column(String(40), default="email_send")
    state: Mapped[str] = mapped_column(String(30), default="reserved", index=True)
    reservation_token: Mapped[str] = mapped_column(String(64))
    content_sha256: Mapped[str] = mapped_column(String(64), default="")
    rfc822_sha256: Mapped[str] = mapped_column(String(64), default="")
    rfc822_message_id: Mapped[str] = mapped_column(String(250), default="")
    draft_id: Mapped[str] = mapped_column(String(200), default="")
    draft_message_id: Mapped[str] = mapped_column(String(200), default="")
    draft_cleanup: Mapped[str] = mapped_column(String(40), default="")
    recipient: Mapped[str] = mapped_column(String(320), default="")
    actor: Mapped[str] = mapped_column(String(100), default="")
    reserved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    dispatch_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    withdrawal_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    provider_message_id: Mapped[str] = mapped_column(String(200), default="")
    provider_thread_id: Mapped[str] = mapped_column(String(200), default="")
    error: Mapped[str] = mapped_column(Text, default="")
    outcome_note: Mapped[str] = mapped_column(Text, default="")


#: Kinds of append-only dispatch evidence (``email_dispatch_events.kind``).
DISPATCH_EVENT_KINDS = ("handoff", "outcome", "recovery", "resolution")


class EmailDispatchEvent(Base):
    """Append-only evidence for one dispatch (see ``job_hunter.email_dispatch``).

    The ``handoff`` row is committed durably *before* the provider is called. It is the
    authoritative record that the message may have reached the provider, and only one may exist
    per dispatch. A dispatch with a hand-off row is never treated as unsent without positive
    evidence. Rows are never updated or deleted: on SQLite, triggers refuse both.
    """

    __tablename__ = "email_dispatch_events"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('handoff', 'outcome', 'recovery', 'resolution')", name="ck_email_dispatch_event_kind"
        ),
        Index(
            "uq_email_dispatch_event_handoff",
            "dispatch_id",
            unique=True,
            sqlite_where=text("kind = 'handoff'"),
            postgresql_where=text("kind = 'handoff'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    dispatch_id: Mapped[int] = mapped_column(
        ForeignKey("email_dispatches.id", ondelete="RESTRICT", name="fk_email_dispatch_event_dispatch"), index=True
    )
    application_id: Mapped[int] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(20))
    rfc822_sha256: Mapped[str] = mapped_column(String(64), default="")
    actor: Mapped[str] = mapped_column(String(100), default="")
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


#: SQLite triggers that make ``email_dispatch_events`` append-only (also used by migration 06).
DISPATCH_EVENT_TRIGGERS = (
    "CREATE TRIGGER IF NOT EXISTS email_dispatch_events_no_update BEFORE UPDATE ON email_dispatch_events "
    "BEGIN SELECT RAISE(ABORT, 'email_dispatch_events is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS email_dispatch_events_no_delete BEFORE DELETE ON email_dispatch_events "
    "BEGIN SELECT RAISE(ABORT, 'email_dispatch_events is append-only'); END",
)
for _statement in DISPATCH_EVENT_TRIGGERS:
    event.listen(EmailDispatchEvent.__table__, "after_create", DDL(_statement).execute_if(dialect="sqlite"))


class PostingClaim(Base):
    """Which application packet owns one employer posting (``job_hunter.postings``).

    The same vacancy often arrives from several sources as separate jobs. A packet may be
    prepared for a canonical posting only by the packet that holds its active claim, so a second
    job for the same posting never gets its own packet (or a second submission). A claim is
    released only when its packet moves to a different posting; a packet the owner dismissed
    keeps its claim, so a duplicate listing never revives a dismissed posting.
    """

    __tablename__ = "posting_claims"
    __table_args__ = (
        Index("uq_posting_claim_active_key", "posting_key", unique=True,
              sqlite_where=text("released_at IS NULL"), postgresql_where=text("released_at IS NULL")),
        Index("uq_posting_claim_active_application", "application_id", unique=True,
              sqlite_where=text("released_at IS NULL"), postgresql_where=text("released_at IS NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    posting_key: Mapped[str] = mapped_column(String(300), index=True)
    application_id: Mapped[int] = mapped_column(
        ForeignKey("applications.id", ondelete="RESTRICT", name="fk_posting_claim_application"), index=True
    )
    job_id: Mapped[int] = mapped_column(Integer, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    release_reason: Mapped[str] = mapped_column(Text, default="")


#: Attempt states that hold the packet's (and the posting's) single attempt slot. ``uncertain``
#: and ``awaiting_owner_confirmation`` hold it until the owner reconciles the attempt.
ACTIVE_ATTEMPT_STATES = ("reserved", "handed_off", "awaiting_owner_confirmation", "uncertain")
ATTEMPT_STATES = (*ACTIVE_ATTEMPT_STATES, "submitted", "not_submitted", "cancelled", "expired")
_ACTIVE_ATTEMPT_SQL = "state IN ('reserved', 'handed_off', 'awaiting_owner_confirmation', 'uncertain')"


class ApplicationAttempt(Base):
    """Durable ledger of one owner-assisted application attempt (``job_hunter.application_attempts``).

    ``reserved`` (approval, content and a fresh OPEN vacancy check verified; nothing sent) →
    ``handed_off`` (committed *before* the CV is attached and the attempt is handed to the
    owner: the point after which the owner may submit, in their own browser) →
    ``uncertain`` (the assistant's report: it cannot see a submission; older clients could report
    ``awaiting_owner_confirmation`` for a confirmation page) → the owner records ``submitted`` or
    ``not_submitted``. Before the hand-off a
    reservation can only end ``cancelled`` (stopped, withdrawn) or ``expired`` (process stopped).
    At most one active attempt per packet and per posting (partial unique indexes); rows are
    audit history and are never deleted.
    """

    __tablename__ = "application_attempts"
    __table_args__ = (
        UniqueConstraint("application_id", "attempt", name="uq_application_attempt_number"),
        UniqueConstraint("reservation_token", name="uq_application_attempt_token"),
        CheckConstraint(
            "state IN ('reserved', 'handed_off', 'awaiting_owner_confirmation', 'uncertain', 'submitted', "
            "'not_submitted', 'cancelled', 'expired')",
            name="ck_application_attempt_state",
        ),
        CheckConstraint("attempt >= 1", name="ck_application_attempt_number"),
        CheckConstraint("state NOT IN ('handed_off', 'awaiting_owner_confirmation', 'submitted') "
                        "OR handed_off_at IS NOT NULL", name="ck_application_attempt_handoff_time"),
        Index("uq_application_attempt_active", "application_id", unique=True,
              sqlite_where=text(_ACTIVE_ATTEMPT_SQL), postgresql_where=text(_ACTIVE_ATTEMPT_SQL)),
        Index("uq_application_attempt_active_posting", "posting_key", unique=True,
              sqlite_where=text(f"{_ACTIVE_ATTEMPT_SQL} AND posting_key != ''"),
              postgresql_where=text(f"{_ACTIVE_ATTEMPT_SQL} AND posting_key != ''")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    application_id: Mapped[int] = mapped_column(
        ForeignKey("applications.id", ondelete="RESTRICT", name="fk_application_attempt_application"), index=True
    )
    job_id: Mapped[int] = mapped_column(Integer, index=True)
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    mode: Mapped[str] = mapped_column(String(20), default="assisted")
    state: Mapped[str] = mapped_column(String(30), default="reserved", index=True)
    reservation_token: Mapped[str] = mapped_column(String(64))
    posting_key: Mapped[str] = mapped_column(String(300), default="")
    application_url: Mapped[str] = mapped_column(String(1000), default="")
    content_sha256: Mapped[str] = mapped_column(String(64), default="")
    approval_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    vacancy_status: Mapped[str] = mapped_column(String(20), default="")
    vacancy_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    vacancy_evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    actor: Mapped[str] = mapped_column(String(100), default="")
    reserved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    handed_off_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    outcome_reported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by: Mapped[str] = mapped_column(String(100), default="")
    withdrawal_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    outcome: Mapped[str] = mapped_column(String(40), default="")
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str] = mapped_column(Text, default="")


#: Kinds of append-only attempt evidence (``application_attempt_events.kind``).
ATTEMPT_EVENT_KINDS = ("reservation", "handoff", "release", "outcome", "recovery", "resolution", "withdrawal")


class ApplicationAttemptEvent(Base):
    """Append-only evidence for one attempt. The ``handoff`` row is committed before the CV is
    uploaded or the form is handed to the owner, so an attempt with a hand-off row is never
    treated as not submitted without the owner's explicit resolution. On SQLite, triggers refuse
    updates and deletes."""

    __tablename__ = "application_attempt_events"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('reservation', 'handoff', 'release', 'outcome', 'recovery', 'resolution', 'withdrawal')",
            name="ck_application_attempt_event_kind",
        ),
        Index("uq_application_attempt_event_handoff", "attempt_id", unique=True,
              sqlite_where=text("kind = 'handoff'"), postgresql_where=text("kind = 'handoff'")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    attempt_id: Mapped[int] = mapped_column(
        ForeignKey("application_attempts.id", ondelete="RESTRICT", name="fk_application_attempt_event_attempt"),
        index=True,
    )
    application_id: Mapped[int] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(20))
    actor: Mapped[str] = mapped_column(String(100), default="")
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


#: SQLite triggers that make ``application_attempt_events`` append-only (also used by migration 07).
ATTEMPT_EVENT_TRIGGERS = (
    "CREATE TRIGGER IF NOT EXISTS application_attempt_events_no_update BEFORE UPDATE ON application_attempt_events "
    "BEGIN SELECT RAISE(ABORT, 'application_attempt_events is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS application_attempt_events_no_delete BEFORE DELETE ON application_attempt_events "
    "BEGIN SELECT RAISE(ABORT, 'application_attempt_events is append-only'); END",
)
for _statement in ATTEMPT_EVENT_TRIGGERS:
    event.listen(ApplicationAttemptEvent.__table__, "after_create", DDL(_statement).execute_if(dialect="sqlite"))


class TailoredCV(Base):
    """A job-specific CV version. The original CV file is never modified."""

    __tablename__ = "tailored_cvs"
    __table_args__ = (UniqueConstraint("job_id", "content_sha256", name="uq_tailored_cv_content"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    source_resume_sha256: Mapped[str] = mapped_column(String(64), default="")
    content_sha256: Mapped[str] = mapped_column(String(64), default="")
    markdown_path: Mapped[str] = mapped_column(String(500), default="")
    docx_path: Mapped[str] = mapped_column(String(500), default="")
    pdf_path: Mapped[str] = mapped_column(String(500), default="")
    changes: Mapped[dict] = mapped_column(JSON, default=dict)
    truth_check: Mapped[dict] = mapped_column(JSON, default=dict)
    material_change: Mapped[bool] = mapped_column(Boolean, default=True)
    review_status: Mapped[str] = mapped_column(String(30), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ContactForm(Base):
    """An official contact or careers form found on an employer website."""

    __tablename__ = "contact_forms"
    __table_args__ = (UniqueConstraint("company_key", "url", name="uq_contact_form"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_key: Mapped[str] = mapped_column(String(300), index=True)
    company: Mapped[str] = mapped_column(String(300), default="")
    url: Mapped[str] = mapped_column(String(1000))
    purpose: Mapped[str] = mapped_column(String(40), default="unknown")
    appropriate_for_recruitment: Mapped[bool] = mapped_column(Boolean, default=False)
    supports_file_upload: Mapped[bool] = mapped_column(Boolean, default=False)
    captcha_detected: Mapped[bool] = mapped_column(Boolean, default=False)
    fields: Mapped[list] = mapped_column(JSON, default=list)
    evidence: Mapped[str] = mapped_column(Text, default="")
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ApiCredential(Base):
    """The single local owner's password (scrypt hash only) and its login-throttling state.

    See ``job_hunter.auth``. Never holds a plaintext secret; rows are updated, never deleted.
    """

    __tablename__ = "api_credentials"
    __table_args__ = (
        UniqueConstraint("kind", name="uq_api_credential_kind"),
        CheckConstraint("kind IN ('owner_password')", name="ck_api_credential_kind"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(30))
    secret_hash: Mapped[str] = mapped_column(String(300))
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ApiToken(Base):
    """A bearer credential, stored only as a SHA-256 hash: an owner login ``session``, a scoped
    ``service`` token (n8n, form assistant) or a single-use ``ticket`` (Gmail connect link).

    Revoked and expired rows are kept as audit history; nothing is deleted.
    """

    __tablename__ = "api_tokens"
    __table_args__ = (
        UniqueConstraint("token_sha256", name="uq_api_token_hash"),
        CheckConstraint("kind IN ('session', 'service', 'ticket')", name="ck_api_token_kind"),
        Index("ix_api_tokens_kind", "kind"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(String(100), default="")
    token_sha256: Mapped[str] = mapped_column(String(64))
    scopes: Mapped[list] = mapped_column(JSON, default=list)
    created_by: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    idle_timeout_seconds: Mapped[int] = mapped_column(Integer, default=0)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_reason: Mapped[str] = mapped_column(String(300), default="")


class VerificationRecord(Base):
    """One independent-verifier verdict for one item, action and exact content hash.

    Append-only (SQLite triggers refuse UPDATE and DELETE): a later hold or reject supersedes an
    earlier pass. ``mode`` is ``shadow`` (measured, nothing sent) or ``live``; only a live pass
    by the current verifier version, for the same hash and at most 10 minutes old, satisfies
    ``job_hunter.verification.require_fresh_verification``.
    """

    __tablename__ = "verification_records"
    __table_args__ = (
        CheckConstraint("verdict IN ('pass', 'hold', 'reject')", name="ck_verification_verdict"),
        CheckConstraint("mode IN ('shadow', 'live')", name="ck_verification_mode"),
        Index("ix_verification_lookup", "entity_type", "entity_id", "action", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(40))
    mode: Mapped[str] = mapped_column(String(10), default="shadow")
    content_sha256: Mapped[str] = mapped_column(String(64), default="")
    verdict: Mapped[str] = mapped_column(String(10))
    reasons: Mapped[list] = mapped_column(JSON, default=list)
    checks: Mapped[dict] = mapped_column(JSON, default=dict)
    verifier_version: Mapped[str] = mapped_column(String(40))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    actor: Mapped[str] = mapped_column(String(100), default="")


VERIFICATION_RECORD_TRIGGERS = (
    "CREATE TRIGGER IF NOT EXISTS verification_records_no_update BEFORE UPDATE ON verification_records "
    "BEGIN SELECT RAISE(ABORT, 'verification_records is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS verification_records_no_delete BEFORE DELETE ON verification_records "
    "BEGIN SELECT RAISE(ABORT, 'verification_records is append-only'); END",
)
for _statement in VERIFICATION_RECORD_TRIGGERS:
    event.listen(VerificationRecord.__table__, "after_create", DDL(_statement).execute_if(dialect="sqlite"))


class InboxMessage(Base):
    """A message read from the candidate's Gmail with the read-only scope (never sent or changed).

    ``kind``: ``naukri_alert`` (job leads by title and company only), ``application_confirmation``,
    ``employer_reply`` or ``other``. Only the fields needed for duplicate prevention and follow-up
    are kept: sender domain, a bounded subject, the matched company and the parsed leads.
    """

    __tablename__ = "inbox_messages"
    __table_args__ = (
        UniqueConstraint("gmail_message_id", name="uq_inbox_message_gmail_id"),
        CheckConstraint(
            "kind IN ('naukri_alert', 'application_confirmation', 'employer_reply', 'other')",
            name="ck_inbox_message_kind",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    gmail_message_id: Mapped[str] = mapped_column(String(64))
    thread_id: Mapped[str] = mapped_column(String(64), default="")
    kind: Mapped[str] = mapped_column(String(30), index=True)
    sender_domain: Mapped[str] = mapped_column(String(300), default="")
    subject: Mapped[str] = mapped_column(String(300), default="")
    company: Mapped[str] = mapped_column(String(300), default="")
    company_key: Mapped[str] = mapped_column(String(300), default="", index=True)
    application_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    parsed: Mapped[dict] = mapped_column(JSON, default=dict)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
