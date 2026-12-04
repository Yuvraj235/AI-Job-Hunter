"""Canonical job pipeline and application status machines with an audit trail."""

from __future__ import annotations

from enum import StrEnum

from sqlalchemy.orm import Session


class PipelineStatus(StrEnum):
    DISCOVERED = "DISCOVERED"
    COMPANY_VERIFIED = "COMPANY_VERIFIED"
    ELIGIBILITY_PENDING = "ELIGIBILITY_PENDING"
    ELIGIBLE = "ELIGIBLE"
    MATCHED = "MATCHED"
    PREPARATION_PENDING = "PREPARATION_PENDING"
    CV_TAILORED = "CV_TAILORED"
    DRAFT_READY = "DRAFT_READY"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    SUBMITTED = "SUBMITTED"
    FAILED = "FAILED"
    REJECTED = "REJECTED"
    INTERVIEW = "INTERVIEW"
    OFFER = "OFFER"
    CLOSED = "CLOSED"


class ApplicationStatus(StrEnum):
    DRAFT_READY = "DRAFT_READY"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    APPROVED = "APPROVED"
    MANUAL_ACTION_REQUIRED = "MANUAL_ACTION_REQUIRED"
    SUBMITTED = "SUBMITTED"
    SENT = "SENT"
    # Email send lifecycle (job_hunter.email_dispatch is the only writer of these states).
    SENDING = "SENDING"
    SEND_UNCERTAIN = "SEND_UNCERTAIN"
    REPLY_RECEIVED = "REPLY_RECEIVED"
    FAILED = "FAILED"
    DISMISSED = "DISMISSED"
    CLOSED = "CLOSED"


P = PipelineStatus
# Discovery stages may be re-run on every scan, so earlier "research" states can be
# revisited. Once a job has been submitted it can only move forward to outcomes.
_RESEARCH_STATES = {
    P.DISCOVERED,
    P.COMPANY_VERIFIED,
    P.ELIGIBILITY_PENDING,
    P.ELIGIBLE,
    P.MATCHED,
    P.PREPARATION_PENDING,
    P.CV_TAILORED,
    P.DRAFT_READY,
    P.AWAITING_APPROVAL,
    P.REJECTED,
    P.FAILED,
}
PIPELINE_TRANSITIONS: dict[PipelineStatus, set[PipelineStatus]] = {
    **{state: _RESEARCH_STATES | {P.SUBMITTED, P.CLOSED} for state in _RESEARCH_STATES},
    P.SUBMITTED: {P.INTERVIEW, P.REJECTED, P.OFFER, P.CLOSED, P.SUBMITTED},
    P.INTERVIEW: {P.INTERVIEW, P.OFFER, P.REJECTED, P.CLOSED},
    P.OFFER: {P.OFFER, P.CLOSED},
    P.CLOSED: {P.CLOSED, P.DISCOVERED},  # a reopened vacancy may be rediscovered
}
# Submitted jobs must never be "un-submitted" by a later re-scan.
_TERMINAL_FOR_RESCAN = {P.SUBMITTED, P.INTERVIEW, P.OFFER}

A = ApplicationStatus
APPLICATION_TRANSITIONS: dict[ApplicationStatus, set[ApplicationStatus]] = {
    A.DRAFT_READY: {A.DRAFT_READY, A.AWAITING_APPROVAL, A.DISMISSED, A.FAILED, A.CLOSED},
    A.AWAITING_APPROVAL: {
        A.AWAITING_APPROVAL,
        A.APPROVED,
        A.DRAFT_READY,
        A.DISMISSED,
        A.MANUAL_ACTION_REQUIRED,
        A.CLOSED,
    },
    # SENT is reached only through the email dispatch state machine (APPROVED → SENDING →
    # SENT), never by a generic transition.
    A.APPROVED: {
        A.APPROVED,
        A.SUBMITTED,
        A.FAILED,
        A.MANUAL_ACTION_REQUIRED,
        A.DRAFT_READY,
        A.DISMISSED,
        A.CLOSED,
    },
    A.MANUAL_ACTION_REQUIRED: {
        A.MANUAL_ACTION_REQUIRED,
        A.SUBMITTED,
        A.DISMISSED,
        A.AWAITING_APPROVAL,
        A.CLOSED,
    },
    A.SUBMITTED: {A.SUBMITTED, A.REPLY_RECEIVED, A.CLOSED},
    A.SENT: {A.SENT, A.REPLY_RECEIVED, A.CLOSED},
    # In-flight and uncertain sends leave only through job_hunter.email_dispatch (complete,
    # fail, cancel, recover, reconcile); a generic transition (review, outcome, close) cannot.
    A.SENDING: {A.SENDING},
    A.SEND_UNCERTAIN: {A.SEND_UNCERTAIN},
    A.REPLY_RECEIVED: {A.REPLY_RECEIVED, A.CLOSED},
    A.FAILED: {A.FAILED, A.DRAFT_READY, A.AWAITING_APPROVAL, A.DISMISSED, A.CLOSED},
    A.DISMISSED: {A.DISMISSED, A.DRAFT_READY, A.AWAITING_APPROVAL},
    A.CLOSED: {A.CLOSED},
}

# Pre-Phase-2 application status values.
LEGACY_APPLICATION_STATUS = {
    "prepared": A.DRAFT_READY,
    "draft_only": A.DRAFT_READY,
    "submitted": A.SUBMITTED,
    "reply_received": A.REPLY_RECEIVED,
    "interview": A.SUBMITTED,
}


class InvalidTransition(ValueError):
    pass


def normalize_application_status(value: str) -> ApplicationStatus:
    if value in LEGACY_APPLICATION_STATUS:
        return LEGACY_APPLICATION_STATUS[value]
    return ApplicationStatus(value)


def can_transition_pipeline(current: str, target: str) -> bool:
    try:
        return PipelineStatus(target) in PIPELINE_TRANSITIONS[PipelineStatus(current)]
    except (KeyError, ValueError):
        return False


def is_locked_after_submission(current: str) -> bool:
    try:
        return PipelineStatus(current) in _TERMINAL_FOR_RESCAN
    except ValueError:
        return False


def record_transition(
    session: Session,
    *,
    entity_type: str,
    entity_id: int | str,
    from_status: str,
    to_status: str,
    reason: str = "",
    actor: str = "system",
    run_id: str = "",
) -> None:
    from job_hunter.models import StatusTransition

    session.add(
        StatusTransition(
            entity_type=entity_type,
            entity_id=str(entity_id),
            from_status=from_status or "",
            to_status=to_status,
            reason=reason[:2000],
            actor=actor,
            run_id=run_id,
        )
    )


def transition_job(session: Session, job, target: PipelineStatus | str, *, reason: str = "",
                   actor: str = "orchestrator", run_id: str = "", strict: bool = False) -> bool:
    """Move a job to ``target`` if allowed. Returns True when the status changed."""
    target = PipelineStatus(target)
    current = job.pipeline_status or PipelineStatus.DISCOVERED.value
    if current == target.value:
        return False
    if not can_transition_pipeline(current, target.value):
        if strict:
            raise InvalidTransition(f"Job {job.id}: {current} → {target.value} is not allowed.")
        return False
    job.pipeline_status = target.value
    record_transition(
        session,
        entity_type="job",
        entity_id=job.id,
        from_status=current,
        to_status=target.value,
        reason=reason,
        actor=actor,
        run_id=run_id,
    )
    return True


def transition_application(session: Session, application, target: ApplicationStatus | str, *,
                           reason: str = "", actor: str = "system") -> bool:
    target = ApplicationStatus(target)
    current = normalize_application_status(application.status or "DRAFT_READY")
    if current == target and application.status == target.value:
        return False
    if target not in APPLICATION_TRANSITIONS[current]:
        raise InvalidTransition(
            f"Application {application.id}: {current.value} → {target.value} is not allowed."
        )
    application.status = target.value
    record_transition(
        session,
        entity_type="application",
        entity_id=application.id,
        from_status=current.value,
        to_status=target.value,
        reason=reason,
        actor=actor,
    )
    return True
