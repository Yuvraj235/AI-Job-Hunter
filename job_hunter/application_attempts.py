"""Durable ledger for owner-assisted application attempts (Phase B).

The system never submits an application. The browser assistant fills an offline reference copy
of an employer's form from an approved packet (its browser cannot send anything; see
``job_hunter.browser.network_guard``) and hands the attempt to the owner, who submits it in
their own browser. This ledger records every attempt so that nothing is ever submitted twice and
nothing is ever assumed.

States (``application_attempts.state``)::

    reserved ──handoff──▶ handed_off ──outcome──▶ awaiting_owner_confirmation ─┐
       │                      │                 └▶ uncertain ──────────────────┤
       ├─release─▶ cancelled  └─(lease expired)─▶ uncertain                    ├─owner─▶ submitted
       └─(lease expired)─▶ expired                                             └─owner─▶ not_submitted

``reserve``  One write-locked transaction checks, against the database: the packet is an
             approved official application, its content hash matches the hash the assistant is
             about to fill (and the approval), the employer's identity is verified *now* in the
             identity registry (unexpired, unrevoked, and the application URL is on a verified
             employer domain or ATS board), ``ASSISTED_SUBMIT`` is permitted by the central
             guard (switches, emergency stop, daily cap, gates), no attempt for this packet or
             this posting is active or uncertain, nothing was submitted for the posting before,
             every required ATS question has an approved answer, and the vacancy was re-checked
             OPEN moments ago. It then holds the posting claim and writes a ``reserved`` attempt.
``handoff``  The point of no return. A second locked transaction re-runs every check (identity
             included) and commits a ``handoff`` evidence row *before* the CV is attached or the
             attempt is handed to the owner. After it, the owner may submit in their own browser.
``outcome``  The assistant reports that it handed over (``uncertain``: it cannot see whether the
             owner submitted). It never records a submission itself.
``resolve``  Only the owner (dashboard, ``review`` scope) records ``submitted`` (the packet and
             job become SUBMITTED, an auditable record of the owner's confirmation) or
             ``not_submitted`` (approvals are revoked: a fresh approval is needed before another
             attempt).

A crash or a closed browser after the hand-off leaves the attempt active; once its lease
expires recovery marks it ``uncertain``, which is never retried and blocks every new attempt
for the packet and the posting until the owner reconciles it.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from job_hunter.config import Settings, get_settings
from job_hunter.email_dispatch import _application, _audit, _move, run_locked
from job_hunter.employer_identity import company_key, identity_snapshot
from job_hunter.models import (
    ACTIVE_ATTEMPT_STATES,
    Application,
    ApplicationAttempt,
    ApplicationAttemptEvent,
    Approval,
    PostingClaim,
)
from job_hunter.permissions import (
    APPROVAL_ACTION,
    OutboundAction,
    PermissionGuard,
    revoke_approvals,
)
from job_hunter.postings import canonical_posting_key
from job_hunter.statuses import ApplicationStatus, PipelineStatus, transition_job
from job_hunter.vacancy import url_origin

A = ApplicationStatus
OFFICIAL_CHANNELS = frozenset({"official_application_url"})
RESERVATION_LEASE = timedelta(minutes=10)
OWNER_LEASE = timedelta(minutes=60)
#: How old the OPEN vacancy check may be when an attempt is reserved.
VACANCY_MAX_AGE = timedelta(minutes=15)
POST_HANDOFF_STATES = frozenset({"handed_off", "awaiting_owner_confirmation", "uncertain"})
#: ``(application, session) -> content hash`` of exactly what the owner approved (api.py).
ContentFn = Callable[[Application, Session], str]


class AttemptRefused(RuntimeError):
    """The ledger refused a transition; ``code`` says why. Nothing was filled or uploaded."""

    def __init__(self, code: str, reasons: list[str]):
        self.code = code
        self.reasons = reasons
        super().__init__(f"{code}: {'; '.join(reasons)}")


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str:
    value = _aware(value)
    return value.isoformat(timespec="seconds") if value else ""


def _event(session: Session, attempt: ApplicationAttempt, kind: str, *, actor: str, **details: Any) -> None:
    session.add(ApplicationAttemptEvent(
        attempt_id=attempt.id, application_id=attempt.application_id, kind=kind, actor=actor[:100],
        details={key: value for key, value in details.items() if value not in (None, "")},
    ))


def _locked_attempt(session: Session, attempt_id: int) -> ApplicationAttempt | None:
    return session.get(ApplicationAttempt, attempt_id, with_for_update=True, populate_existing=True)


def active_attempt(session: Session, application_id: int) -> ApplicationAttempt | None:
    return session.scalar(
        select(ApplicationAttempt)
        .where(ApplicationAttempt.application_id == application_id,
               ApplicationAttempt.state.in_(ACTIVE_ATTEMPT_STATES))
        .order_by(ApplicationAttempt.id.desc())
        .limit(1)
    )


def attempts_for(session: Session, application_id: int) -> list[ApplicationAttempt]:
    return list(session.scalars(
        select(ApplicationAttempt)
        .where(ApplicationAttempt.application_id == application_id)
        .order_by(ApplicationAttempt.id.desc())
    ).all())


def attempt_events(session: Session, attempt_id: int) -> list[ApplicationAttemptEvent]:
    return list(session.scalars(
        select(ApplicationAttemptEvent)
        .where(ApplicationAttemptEvent.attempt_id == attempt_id)
        .order_by(ApplicationAttemptEvent.id)
    ).all())


def attempt_payload(attempt: ApplicationAttempt, *, events: list[ApplicationAttemptEvent] | None = None,
                    include_token: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": attempt.id,
        "application_id": attempt.application_id,
        "job_id": attempt.job_id,
        "attempt": attempt.attempt,
        "mode": attempt.mode,
        "state": attempt.state,
        "active": attempt.state in ACTIVE_ATTEMPT_STATES,
        "posting_key": attempt.posting_key,
        "application_url": attempt.application_url,
        "content_sha256": attempt.content_sha256,
        "approval_id": attempt.approval_id,
        "vacancy_status": attempt.vacancy_status,
        "vacancy_checked_at": _iso(attempt.vacancy_checked_at),
        "vacancy_evidence": attempt.vacancy_evidence or {},
        "reserved_at": _iso(attempt.reserved_at),
        "lease_expires_at": _iso(attempt.lease_expires_at),
        "handed_off_at": _iso(attempt.handed_off_at),
        "outcome_reported_at": _iso(attempt.outcome_reported_at),
        "resolved_at": _iso(attempt.resolved_at),
        "resolved_by": attempt.resolved_by,
        "withdrawal_requested_at": _iso(attempt.withdrawal_requested_at),
        "outcome": attempt.outcome,
        "evidence": attempt.evidence or {},
        "error": attempt.error,
        "may_have_been_submitted": attempt.handed_off_at is not None and attempt.state != "not_submitted",
    }
    if include_token:
        payload["reservation_token"] = attempt.reservation_token
    if events is not None:
        payload["events"] = [
            {"kind": row.kind, "actor": row.actor, "details": row.details or {}, "at": _iso(row.created_at)}
            for row in events
        ]
    return payload


# ---------------------------------------------------------------------------- posting claims
def active_claim(session: Session, posting_key: str) -> PostingClaim | None:
    if not posting_key:
        return None
    return session.scalar(
        select(PostingClaim).where(PostingClaim.posting_key == posting_key, PostingClaim.released_at.is_(None))
    )


def claim_for_application(session: Session, application_id: int) -> PostingClaim | None:
    return session.scalar(
        select(PostingClaim).where(PostingClaim.application_id == application_id, PostingClaim.released_at.is_(None))
    )


def ensure_posting_claim(session: Session, application: Application, posting_key: str) -> PostingClaim | None:
    """Hold ``posting_key`` for ``application`` (flushes, so the unique index decides races).

    Returns the claim, or None when another packet already holds the posting. A packet that
    held a different posting (its URL changed) releases that claim first. Must run inside a
    transaction the caller commits (or a SAVEPOINT it can roll back on IntegrityError).
    """
    if not posting_key:
        return None
    holder = active_claim(session, posting_key)
    if holder is not None:
        return holder if holder.application_id == application.id else None
    own = claim_for_application(session, application.id)
    now = _now()
    if own is not None and own.posting_key != posting_key:
        own.released_at, own.release_reason = now, f"The packet now targets {posting_key}."[:2000]
    claim = PostingClaim(posting_key=posting_key, application_id=application.id, job_id=application.job_id,
                         created_at=now)
    session.add(claim)
    session.flush()
    return claim


def posting_submitted_elsewhere(session: Session, posting_key: str, application_id: int) -> list[str]:
    """Reasons another packet's attempt for the same posting blocks this one."""
    if not posting_key:
        return []
    rows = session.scalars(
        select(ApplicationAttempt).where(
            ApplicationAttempt.posting_key == posting_key,
            ApplicationAttempt.application_id != application_id,
            ApplicationAttempt.state.in_((*ACTIVE_ATTEMPT_STATES, "submitted")),
        )
    ).all()
    return [
        f"Packet {row.application_id} already has a {row.state} attempt for this posting." for row in rows
    ]


# ---------------------------------------------------------------------------- checks
def _latest_approval_id(session: Session, application_id: int) -> int | None:
    action = APPROVAL_ACTION[OutboundAction.ASSISTED_SUBMIT].value
    return session.scalar(
        select(Approval.id)
        .where(Approval.entity_type == "application", Approval.entity_id == str(application_id),
               Approval.action == action, Approval.decision == "approved")
        .order_by(Approval.id.desc())
        .limit(1)
    )


def ats_blocking(application: Application) -> list[str]:
    form = dict((application.answers or {}).get("_ats_form") or {})
    return [
        f"Required question not answered ({item.get('status')}): {item.get('label') or item.get('field')}"
        for item in form.get("blocking") or []
    ]


def _vacancy_reasons(vacancy: dict[str, Any], now: datetime) -> list[str]:
    status = str(vacancy.get("status") or "unknown")
    if status != "open":
        detail = str(vacancy.get("evidence") or "")
        return [f"The vacancy re-check did not confirm the posting is open ({status}). {detail}".strip()]
    checked = str(vacancy.get("checked_at") or "")
    try:
        checked_at = _aware(datetime.fromisoformat(checked.replace("Z", "+00:00")))
    except ValueError:
        checked_at = None
    if checked_at is None or now - checked_at > VACANCY_MAX_AGE or checked_at - now > timedelta(minutes=2):
        return ["The vacancy re-check is missing or older than 15 minutes; re-check immediately before applying."]
    return []


def current_identity_problems(session: Session, application: Application, *,
                              now: datetime | None = None) -> list[str]:
    """Why the employer's identity does not hold *right now* for this packet ([] when it does).

    Read live from the identity registry rows: expired, revoked, replaced and registry-removed
    links, and boards derived from a domain that is no longer verified, are excluded at read
    time, before any sweep records them. Nothing saved earlier is trusted as proof of identity:
    not the job's stored gates or identity snapshot, not the packet's approval, not an earlier
    reservation. The packet's application URL must be on a domain or ATS board verified for
    the employer now.
    """
    job = application.job
    company = str(job.company if job is not None else "")
    if not company_key(company):
        return ["The employer is unknown, so its identity cannot be verified."]
    snapshot = identity_snapshot(session, company, now=now)
    if snapshot["status"] != "verified":
        stale = "; ".join(f"{item['kind']} {item['value']}: {item['problem']}" for item in snapshot["stale"][:3])
        return [f"{company}'s identity is not verified now ({stale or 'no verified domain or ATS board'})."]
    url = str(application.application_url or "")
    origin = url_origin(url, {"company": company, "employer_identity": snapshot})
    if origin not in {"ats", "employer_domain"}:
        return [f"The application URL is not on a domain or ATS board verified for {company} now ({origin})."]
    return []


def _attempt_reasons(session: Session, settings: Settings, application: Application, content_fn: ContentFn,
                     expected_hash: str) -> tuple[str, list[str], str]:
    """(code, reasons, server content hash) for the checks shared by reserve and hand-off."""
    if application.channel not in OFFICIAL_CHANNELS:
        return "not_official", ["Only official employer application packets can be filled."], ""
    status = application.status or ""
    if application.submitted_at or status in {A.SUBMITTED.value, A.REPLY_RECEIVED.value}:
        return "already_submitted", ["This application was already submitted."], ""
    if status != A.APPROVED.value or (application.result or {}).get("withdrawn_by_system"):
        return "not_approved", [f"The packet is {status}; only a currently approved packet can be filled."], ""
    content_hash = content_fn(application, session)
    if not expected_hash or expected_hash != content_hash:
        return "content_changed", [
            "The packet changed since the assistant loaded it (or since it was approved); reload and review it."
        ], content_hash
    if identity := current_identity_problems(session, application):
        return "identity_not_verified", identity, content_hash
    decision = PermissionGuard(settings, session).check(
        OutboundAction.ASSISTED_SUBMIT, entity_type="application", entity_id=application.id,
        content_hash=content_hash,
    )
    if not decision.allowed:
        return "denied", decision.reasons, content_hash
    job = application.job
    if job is not None and (job.pipeline_status or "") in {
        PipelineStatus.SUBMITTED.value, PipelineStatus.INTERVIEW.value, PipelineStatus.OFFER.value,
    }:
        return "already_submitted", ["This job is already recorded as submitted."], content_hash
    if blocking := ats_blocking(application):
        return "unanswered_questions", blocking, content_hash
    return "", [], content_hash


# ---------------------------------------------------------------------------- recovery
def _stale(attempt: ApplicationAttempt, now: datetime) -> bool:
    lease = _aware(attempt.lease_expires_at)
    return lease is not None and lease <= now


def _recover_one(session: Session, attempt: ApplicationAttempt, *, now: datetime, actor: str) -> str:
    if attempt.state == "reserved":
        # No hand-off row: the CV was never uploaded and the form never handed over.
        attempt.state, attempt.error = "expired", "The reservation lease expired before the hand-off."
        _event(session, attempt, "recovery", actor=actor, to="expired")
        return "expired"
    if attempt.state == "handed_off":
        attempt.state = "uncertain"
        attempt.error = ("The assistant stopped after handing the form to the owner; the application may have "
                         "been submitted. The owner must record what happened.")
        _event(session, attempt, "recovery", actor=actor, to="uncertain")
        _audit(session, "application_attempt_uncertain", attempt.application_id, attempt_id=attempt.id, actor=actor)
        return "uncertain"
    return attempt.state


def recover_stale_attempts(session: Session, *, now: datetime | None = None, actor: str = "recovery") -> dict[str, int]:
    """Expire stale reservations; mark stale hand-offs ``uncertain`` (never retried)."""
    def work() -> dict[str, int]:
        current = now or _now()
        counts = {"expired": 0, "uncertain": 0}
        for attempt in session.scalars(
            select(ApplicationAttempt).where(ApplicationAttempt.state.in_(("reserved", "handed_off")))
        ).all():
            if _stale(attempt, current):
                result = _recover_one(session, attempt, now=current, actor=actor)
                if result in counts:
                    counts[result] += 1
        return counts

    return run_locked(session, work)


# ---------------------------------------------------------------------------- reserve
def reserve_attempt(
    session: Session,
    application_id: int,
    *,
    content_sha256: str,
    vacancy: dict[str, Any],
    content_fn: ContentFn,
    actor: str = "form_assistant",
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Reserve the packet's single attempt slot, or raise :class:`AttemptRefused`."""
    settings = settings or get_settings()

    def work() -> dict[str, Any] | AttemptRefused:
        application = _application(session, application_id)
        if application is None:
            return AttemptRefused("not_found", ["The application packet does not exist."])
        now = _now()
        current = active_attempt(session, application_id)
        if current is not None and current.state in {"reserved", "handed_off"} and _stale(current, now):
            _recover_one(session, current, now=now, actor=actor)
        if current is not None and current.state in ACTIVE_ATTEMPT_STATES:
            code = "uncertain" if current.state in POST_HANDOFF_STATES else "in_progress"
            refusal = AttemptRefused(code, [
                f"Attempt {current.attempt} is {current.state}; the owner must resolve it before another attempt."
                if code == "uncertain" else "An attempt for this packet is already reserved."
            ])
        else:
            refusal = None
        submitted = session.scalar(
            select(ApplicationAttempt.id).where(ApplicationAttempt.application_id == application_id,
                                                ApplicationAttempt.state == "submitted").limit(1)
        )
        if refusal is None and submitted:
            refusal = AttemptRefused("already_submitted", ["This application was already submitted."])
        content_hash = ""
        if refusal is None:
            code, reasons, content_hash = _attempt_reasons(session, settings, application, content_fn, content_sha256)
            if code:
                refusal = AttemptRefused(code, reasons)
        posting_key = canonical_posting_key(application.application_url)
        if refusal is None and not posting_key:
            refusal = AttemptRefused("no_posting", ["The packet has no usable employer application URL."])
        if refusal is None and (elsewhere := posting_submitted_elsewhere(session, posting_key, application_id)):
            refusal = AttemptRefused("duplicate_posting", elsewhere)
        if refusal is None and (vacancy_problems := _vacancy_reasons(vacancy, now)):
            refusal = AttemptRefused("vacancy_not_open", vacancy_problems)
        if refusal is None:
            # Under the write lock no other writer can take the claim between check and insert.
            claim = ensure_posting_claim(session, application, posting_key)
            if claim is None:
                holder = active_claim(session, posting_key)
                refusal = AttemptRefused("duplicate_posting", [
                    f"Packet {holder.application_id if holder else '?'} already holds this posting ({posting_key})."
                ])
        if refusal is not None:
            _audit(session, "application_attempt_refused", application_id, stage="reserve", code=refusal.code,
                   reasons=refusal.reasons, actor=actor)
            return refusal
        number = len(attempts_for(session, application_id)) + 1
        attempt = ApplicationAttempt(
            application_id=application_id, job_id=application.job_id, attempt=number, mode="assisted",
            state="reserved", reservation_token=secrets.token_hex(16), posting_key=posting_key,
            application_url=application.application_url[:1000], content_sha256=content_hash,
            approval_id=_latest_approval_id(session, application_id),
            vacancy_status=str(vacancy.get("status") or ""), vacancy_checked_at=now,
            vacancy_evidence={key: str(vacancy.get(key) or "")[:1000]
                              for key in ("status", "checked_url", "evidence", "checked_at")},
            actor=actor[:100], reserved_at=now, lease_expires_at=now + RESERVATION_LEASE,
        )
        session.add(attempt)
        session.flush()
        _event(session, attempt, "reservation", actor=actor, content_sha256=content_hash, posting_key=posting_key,
               vacancy=attempt.vacancy_evidence)
        _audit(session, "application_attempt_reserved", application_id, attempt_id=attempt.id, attempt=number,
               content_sha256=content_hash, actor=actor)
        return attempt_payload(attempt, include_token=True)

    result = run_locked(session, work)
    if isinstance(result, AttemptRefused):
        raise result
    return result


def _attempt_by_token(session: Session, application_id: int, token: str) -> ApplicationAttempt | None:
    attempt_id = session.scalar(
        select(ApplicationAttempt.id).where(ApplicationAttempt.application_id == application_id,
                                            ApplicationAttempt.reservation_token == token)
    ) if token else None
    return _locked_attempt(session, attempt_id) if attempt_id else None


# ---------------------------------------------------------------------------- hand-off
def handoff_attempt(
    session: Session,
    application_id: int,
    token: str,
    *,
    content_sha256: str,
    vacancy: dict[str, Any],
    content_fn: ContentFn,
    actor: str = "form_assistant",
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Commit the point of no return before the CV upload and the owner hand-off.

    ``vacancy`` is a second re-check made immediately before this call: the last system step
    before the owner can submit, so a posting that closed while the form was filled is caught."""
    settings = settings or get_settings()

    def work() -> dict[str, Any] | AttemptRefused:
        attempt = _attempt_by_token(session, application_id, token)
        application = _application(session, application_id)
        if attempt is None or application is None:
            return AttemptRefused("not_found", ["No such reservation for this packet."])
        if attempt.state != "reserved":
            return AttemptRefused("not_reserved", [f"The attempt is {attempt.state}, not reserved."])
        now = _now()
        if _stale(attempt, now):
            _recover_one(session, attempt, now=now, actor=actor)
            return AttemptRefused("expired", ["The reservation expired; reserve again (the vacancy is re-checked)."])
        code, reasons, content_hash = _attempt_reasons(session, settings, application, content_fn, content_sha256)
        if not code and content_hash != attempt.content_sha256:
            code, reasons = "content_changed", ["The packet changed after the reservation."]
        if not code and (vacancy_problems := _vacancy_reasons(vacancy, now)):
            code, reasons = "vacancy_not_open", vacancy_problems
        if not code:
            attempt.vacancy_status, attempt.vacancy_checked_at = str(vacancy.get("status") or ""), now
            attempt.vacancy_evidence = {key: str(vacancy.get(key) or "")[:1000]
                                        for key in ("status", "checked_url", "evidence", "checked_at")}
        if code:
            attempt.state, attempt.error = "cancelled", f"Refused at hand-off ({code}): {'; '.join(reasons)}"[:2000]
            _event(session, attempt, "release", actor=actor, reason=attempt.error)
            _audit(session, "application_attempt_refused", application_id, stage="handoff", code=code,
                   reasons=reasons, actor=actor)
            return AttemptRefused(code, reasons)
        attempt.state, attempt.handed_off_at, attempt.lease_expires_at = "handed_off", now, now + OWNER_LEASE
        _event(session, attempt, "handoff", actor=actor, content_sha256=content_hash, vacancy=attempt.vacancy_evidence)
        _audit(session, "application_attempt_handed_off", application_id, attempt_id=attempt.id, actor=actor)
        return attempt_payload(attempt)

    result = run_locked(session, work)
    if isinstance(result, AttemptRefused):
        raise result
    return result


# ---------------------------------------------------------------------------- release
def release_attempt(session: Session, application_id: int, token: str, *, reason: str,
                    actor: str = "form_assistant") -> dict[str, Any]:
    """Cancel a reservation that was never handed off (the assistant stopped before filling)."""
    def work() -> dict[str, Any] | AttemptRefused:
        attempt = _attempt_by_token(session, application_id, token)
        if attempt is None:
            return AttemptRefused("not_found", ["No such reservation for this packet."])
        if attempt.state in {"cancelled", "expired"}:
            return attempt_payload(attempt)
        if attempt.state != "reserved":
            return AttemptRefused("handed_off", [
                f"The attempt is {attempt.state}: after the hand-off it may have been submitted. Report the outcome "
                "or let the owner resolve it."
            ])
        attempt.state, attempt.error = "cancelled", f"Released before the hand-off: {reason}"[:2000]
        _event(session, attempt, "release", actor=actor, reason=reason[:500])
        return attempt_payload(attempt)

    result = run_locked(session, work)
    if isinstance(result, AttemptRefused):
        raise result
    return result


# ---------------------------------------------------------------------------- outcome
def record_attempt_outcome(session: Session, application_id: int, token: str, *, confirmation_detected: bool,
                           evidence: dict[str, Any], actor: str = "form_assistant") -> dict[str, Any]:
    """What the assistant observed after the owner acted. Never records a submission itself."""
    def work() -> dict[str, Any] | AttemptRefused:
        attempt = _attempt_by_token(session, application_id, token)
        if attempt is None:
            return AttemptRefused("not_found", ["No such attempt for this packet."])
        if attempt.state not in {"handed_off", "uncertain"}:
            return AttemptRefused("not_handed_off", [f"The attempt is {attempt.state}."])
        now = _now()
        attempt.outcome_reported_at = now
        attempt.outcome = "confirmation_detected" if confirmation_detected else "no_confirmation"
        attempt.state = "awaiting_owner_confirmation" if confirmation_detected else "uncertain"
        attempt.evidence = {**(attempt.evidence or {}), **{key: evidence[key] for key in list(evidence)[:20]}}
        if not confirmation_detected:
            attempt.error = "No confirmation page was observed; the owner must record whether it was submitted."
        _event(session, attempt, "outcome", actor=actor, outcome=attempt.outcome,
               final_url=str(evidence.get("final_url") or "")[:1000],
               screenshot=str(evidence.get("post_submit_screenshot_path") or "")[:500])
        _audit(session, "application_attempt_outcome", application_id, attempt_id=attempt.id,
               outcome=attempt.outcome, actor=actor)
        return attempt_payload(attempt)

    result = run_locked(session, work)
    if isinstance(result, AttemptRefused):
        raise result
    return result


# ---------------------------------------------------------------------------- owner resolution
def resolve_attempt(session: Session, application_id: int, *, outcome: str, note: str = "",
                    actor: str = "local_user") -> dict[str, Any]:
    """The owner's record of what happened after the hand-off (``submitted`` / ``not_submitted``)."""
    if outcome not in {"submitted", "not_submitted"}:
        raise ValueError("outcome must be 'submitted' or 'not_submitted'")

    def work() -> dict[str, Any] | AttemptRefused:
        application = _application(session, application_id)
        current = active_attempt(session, application_id)
        attempt = _locked_attempt(session, current.id) if current is not None else None
        if application is None or attempt is None or attempt.state not in POST_HANDOFF_STATES:
            return AttemptRefused("nothing_to_resolve", ["This packet has no attempt waiting for your decision."])
        now = _now()
        attempt.state, attempt.resolved_at, attempt.resolved_by = outcome, now, actor[:100]
        _event(session, attempt, "resolution", actor=actor, outcome=outcome, note=note[:500],
               observed=attempt.outcome)
        if outcome == "submitted":
            if application.status != A.SUBMITTED.value:
                _move(session, application, A.SUBMITTED.value,
                      reason=f"The owner confirmed submitting attempt {attempt.attempt}.", actor=actor)
            application.submitted_at = application.submitted_at or now
            application.next_action = "Submitted by the owner; wait for the employer's reply."
            application.result = {**(application.result or {}), "submission": {
                "attempt_id": attempt.id, "attempt": attempt.attempt, "confirmed_by": actor,
                "confirmed_at": _iso(now), "observed": attempt.outcome, "note": note[:500],
                "content_sha256": attempt.content_sha256, "approval_id": attempt.approval_id,
                "final_url": str((attempt.evidence or {}).get("final_url") or ""),
                "screenshot": str((attempt.evidence or {}).get("post_submit_screenshot_path") or ""),
            }}
            if application.job is not None:
                transition_job(session, application.job, PipelineStatus.SUBMITTED,
                               reason="The owner confirmed the application was submitted.", actor=actor)
            _audit(session, "application_submission_confirmed", application_id, attempt_id=attempt.id,
                   content_sha256=attempt.content_sha256, actor=actor)
        else:
            # "Not submitted" after a hand-off needs a fresh approval before another attempt.
            revoke_approvals(session, entity_type="application", entity_id=application_id,
                             reason=f"Attempt {attempt.attempt} was not submitted: {note}"[:500], actor=actor)
            application.authorized_at = None
            if attempt.withdrawal_requested_at is not None:
                application.result = {**(application.result or {}), "withdrawn_by_system": True}
                target = A.DISMISSED.value
                application.next_action = "Withdrawn while the form was with you; not submitted."
            else:
                target = A.AWAITING_APPROVAL.value
                application.next_action = "Not submitted. Review and approve again before another attempt."
            if application.status in {A.APPROVED.value, A.MANUAL_ACTION_REQUIRED.value}:
                _move(session, application, target, reason=f"Attempt {attempt.attempt} not submitted.", actor=actor)
            _audit(session, "application_attempt_not_submitted", application_id, attempt_id=attempt.id, actor=actor)
        return {"resolved": True, "outcome": outcome, "status": application.status,
                "attempt": attempt_payload(attempt)}

    result = run_locked(session, work)
    if isinstance(result, AttemptRefused):
        raise result
    return result


# ---------------------------------------------------------------------------- withdrawal / stop hooks
def withdraw_attempt_locked(session: Session, application_id: int, *, reason: str, actor: str,
                            now: datetime) -> dict[str, Any] | None:
    """Called inside a locked withdrawal. Returns None when no attempt is active, ``{"prevented":
    True}`` when a reservation was cancelled before the hand-off, and ``{"prevented": False}``
    (packet left as it is) when the form may already have been submitted."""
    attempt = active_attempt(session, application_id)
    if attempt is None:
        return None
    attempt = _locked_attempt(session, attempt.id)
    if attempt is None:
        return None
    if attempt.state == "reserved":
        attempt.state, attempt.withdrawal_requested_at = "cancelled", now
        attempt.error = f"Cancelled by withdrawal before the hand-off: {reason}"[:2000]
        _event(session, attempt, "withdrawal", actor=actor, reason=reason[:500], prevented=True)
        return {"prevented": True}
    if attempt.withdrawal_requested_at is None:  # one evidence row, however often it is re-requested
        attempt.withdrawal_requested_at = now
        _event(session, attempt, "withdrawal", actor=actor, reason=reason[:500], prevented=False)
    return {"prevented": False, "state": attempt.state,
            "detail": (f"The form was handed to the owner (attempt {attempt.state}); it may already have been "
                       "submitted. Approvals were revoked; record what happened in the decision queue.")}


def stop_attempts_locked(session: Session, *, actor: str, now: datetime) -> tuple[list[int], list[int]]:
    """Emergency stop: cancel every reservation not yet handed off; report the rest."""
    prevented: list[int] = []
    not_prevented: list[int] = []
    for attempt in session.scalars(
        select(ApplicationAttempt).where(ApplicationAttempt.state.in_(ACTIVE_ATTEMPT_STATES))
    ).all():
        if attempt.state == "reserved":
            attempt.state, attempt.error = "cancelled", "Emergency stop before the hand-off."
            _event(session, attempt, "release", actor=actor, reason="emergency_stop")
            prevented.append(attempt.application_id)
        else:
            not_prevented.append(attempt.application_id)
    return prevented, not_prevented


def unresolved_attempts(session: Session) -> list[ApplicationAttempt]:
    """Attempts the owner must reconcile (handed off, awaiting confirmation or uncertain)."""
    return list(session.scalars(
        select(ApplicationAttempt).where(ApplicationAttempt.state.in_(sorted(POST_HANDOFF_STATES)))
        .order_by(ApplicationAttempt.id)
    ).all())
