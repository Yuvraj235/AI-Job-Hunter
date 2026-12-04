"""Serialized, durable email send lifecycle (P0 remediation after the second Codex review).

The previous flow checked permission, then handed a permission *snapshot* to the Gmail client;
a withdrawal committed in between was not seen. Now every send goes through a durable ledger
(``email_dispatches``) and two compare-and-set transitions, each in a write-locked transaction
(``BEGIN IMMEDIATE`` on SQLite, ``SELECT … FOR UPDATE`` elsewhere) with the authorization
re-checked from the database inside the lock:

``reserve``  application ``APPROVED`` → ``SENDING``; dispatch row ``reserved``.
``begin``    dispatch ``reserved`` → ``dispatching``, immediately before the provider request.
             This is the point of no return; the Gmail client cannot send without it.
``complete`` dispatch → ``dispatched``; application → ``SENT`` (Gmail confirmed the SENT label).
``fail``     provider refused (nothing sent) → dispatch ``failed``; application back to
             ``APPROVED`` (or ``DISMISSED`` if a withdrawal was requested meanwhile).
             Outcome unknown (timeout, 5xx, crash) → dispatch ``uncertain``; application
             ``SEND_UNCERTAIN``. Nothing is ever retried automatically from an unknown outcome.

Withdrawal is serialized against both transitions:

* before reservation (``APPROVED`` or earlier): the packet becomes ``DISMISSED``, approvals are
  revoked, and a later reservation fails its compare-and-set: no provider call;
* after reservation but before ``begin``: the reservation is ``cancelled`` (``begin`` then
  fails): no provider call, and the withdrawal truthfully reports ``prevented=True``;
* after ``begin`` (or ``SEND_UNCERTAIN``/``SENT``): the request is recorded and approvals are
  revoked so nothing further is sent, but the withdrawal reports ``prevented=False``: a message
  handed to the provider cannot be recalled.

At most one active dispatch per application is enforced by a partial unique index, so
concurrent or repeated send attempts cannot dispatch the same email twice. Expired leases are
recovered (``reserved`` → ``expired``, not sent; ``dispatching`` → ``uncertain``) and an
uncertain outcome is resolved by reconciling with Gmail or by the local user's explicit
resolution after checking the Sent folder. Every step is in the audit log.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from job_hunter.config import Settings, get_settings
from job_hunter.employer_identity import identity_snapshot
from job_hunter.models import ACTIVE_DISPATCH_STATES, Application, AuditEvent, EmailDispatch
from job_hunter.outreach_policy import contact_on_verified_employer
from job_hunter.permissions import OutboundAction, PermissionGuard, revoke_approvals
from job_hunter.statuses import ApplicationStatus, record_transition

A = ApplicationStatus
EMAIL_CHANNELS = frozenset({"local_email_draft", "speculative_email"})
RESERVED_LEASE = timedelta(minutes=5)
DISPATCH_LEASE = timedelta(minutes=10)
#: States from which a packet has never been handed to a provider.
PRE_DISPATCH_STATUSES = frozenset(
    {"DRAFT_READY", "AWAITING_APPROVAL", "APPROVED", "MANUAL_ACTION_REQUIRED", "FAILED", "prepared", "draft_only"}
)
ContentHashFn = Callable[[Application, Session], str]


class DispatchRefused(RuntimeError):
    """The state machine refused a transition; ``code`` says why."""

    def __init__(self, code: str, reasons: list[str]):
        self.code = code
        self.reasons = reasons
        super().__init__(f"{code}: {'; '.join(reasons)}")


@dataclass
class DispatchAuthorization:
    """Proof of one durable reservation. The Gmail client calls :meth:`begin` immediately before
    the provider request; ``begin`` re-checks everything in the database under a write lock."""

    session: Session
    dispatch_id: int
    application_id: int
    token: str
    draft_id: str
    content_sha256: str
    settings: Settings
    content_hash_fn: ContentHashFn
    draft_message_id: str = ""
    begun: bool = field(default=False)

    def begin(self) -> None:
        begin_dispatch(self)


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def run_locked(session: Session, work: Callable[[], Any]) -> Any:
    """Run ``work`` in one write-locked transaction and commit it. Lock conflicts are retried
    from scratch (a fresh snapshot), so a decision is never made on stale data."""
    for attempt in range(6):
        try:
            session.commit()  # nothing from the caller leaks into (or out of) this transaction
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            session.expire_all()
            result = work()
            session.commit()
            return result
        except OperationalError as exc:
            session.rollback()
            text = str(exc).casefold()
            if attempt == 5 or not ("locked" in text or "busy" in text):
                raise
        except BaseException:
            session.rollback()
            raise
    raise RuntimeError("unreachable")


_locked = run_locked


def locked_application(session: Session, application_id: int) -> Application | None:
    """Re-read an application inside :func:`run_locked` (row locked where the database supports it)."""
    return _application(session, application_id)


def _application(session: Session, application_id: int) -> Application | None:
    return session.get(Application, application_id, with_for_update=True, populate_existing=True)


def _audit(session: Session, event_type: str, application_id: int, **details: Any) -> None:
    session.add(AuditEvent(event_type=event_type, entity_type="application", entity_id=str(application_id),
                           details={key: value for key, value in details.items() if value not in (None, "")}))


def _move(session: Session, application: Application, target: str, *, reason: str, actor: str) -> None:
    """Record a lifecycle move made by this state machine (the only writer of these states)."""
    previous = application.status or ""
    if previous == target:
        return
    application.status = target
    record_transition(session, entity_type="application", entity_id=application.id, from_status=previous,
                      to_status=target, reason=reason[:2000], actor=actor)


def _note(application: Application, dispatch: EmailDispatch, **extra: Any) -> None:
    application.result = {
        **(application.result or {}),
        "dispatch": {
            "dispatch_id": dispatch.id, "attempt": dispatch.attempt, "state": dispatch.state,
            "reserved_at": _aware(dispatch.reserved_at).isoformat() if dispatch.reserved_at else "", **extra,
        },
    }


def _active_dispatch(session: Session, application_id: int) -> EmailDispatch | None:
    return session.scalar(
        select(EmailDispatch)
        .where(EmailDispatch.application_id == application_id, EmailDispatch.state.in_(ACTIVE_DISPATCH_STATES))
        .order_by(EmailDispatch.id.desc())
        .limit(1)
    )


# ------------------------------------------------------------------------------ reserve
def reserve_email_dispatch(
    session: Session,
    application_id: int,
    *,
    content_hash_fn: ContentHashFn,
    settings: Settings | None = None,
    actor: str = "local_user",
) -> DispatchAuthorization:
    """``APPROVED`` → ``SENDING`` with a durable reservation, or :class:`DispatchRefused`.

    The application row is locked first; the full permission check then runs against the
    current database state (approval for the exact content, no revocation, not withdrawn, job
    gates, switches, emergency stop, daily cap). A stale permission snapshot is never used.
    """
    settings = settings or get_settings()

    def work() -> DispatchAuthorization | DispatchRefused:
        application = _application(session, application_id)
        if application is None:
            return DispatchRefused("not_found", ["The application packet does not exist."])
        if application.channel not in EMAIL_CHANNELS:
            return DispatchRefused("not_email", ["Only outreach email packets can be sent."])
        status = application.status or ""
        refusal = None
        if application.sent_at or status in {A.SENT.value, A.REPLY_RECEIVED.value}:
            refusal = DispatchRefused("already_sent", ["This email was already sent."])
        elif status == A.SENDING.value:
            refusal = DispatchRefused("in_progress", ["A dispatch for this email is already in progress."])
        elif status == A.SEND_UNCERTAIN.value:
            refusal = DispatchRefused(
                "uncertain", ["A previous send has an unknown outcome; reconcile it before any retry."]
            )
        elif status != A.APPROVED.value or (application.result or {}).get("withdrawn_by_system"):
            refusal = DispatchRefused(
                "not_approved",
                [f"The packet is {status}; only a currently approved, non-withdrawn email can be sent."],
            )
        elif _active_dispatch(session, application_id) is not None:
            refusal = DispatchRefused("in_progress", ["An earlier dispatch of this email is still active or done."])
        draft_id = application.gmail_draft_id or str((application.result or {}).get("gmail_draft_id") or "")
        if refusal is None and not draft_id:
            refusal = DispatchRefused("no_draft", ["Create and review the Gmail draft first."])
        content_hash = content_hash_fn(application, session) if refusal is None else ""
        if refusal is None:
            decision = PermissionGuard(settings, session).check(
                OutboundAction.EMAIL_SEND, entity_type="application", entity_id=application.id,
                content_hash=content_hash,
            )
            if not decision.allowed:
                refusal = DispatchRefused("denied", decision.reasons)
        if refusal is None and (identity_problems := recipient_reasons(session, application)):
            refusal = DispatchRefused("denied", identity_problems)
        if refusal is not None:
            _audit(session, "email_dispatch_refused", application_id, stage="reserve", code=refusal.code,
                   reasons=refusal.reasons, actor=actor)
            return refusal
        attempt = int(session.scalar(
            select(func.max(EmailDispatch.attempt)).where(EmailDispatch.application_id == application_id)
        ) or 0) + 1
        now = _now()
        dispatch = EmailDispatch(
            application_id=application_id, attempt=attempt, state="reserved", reservation_token=secrets.token_hex(16),
            content_sha256=content_hash, draft_id=draft_id, recipient=application.recipient or "", actor=actor,
            reserved_at=now, lease_expires_at=now + RESERVED_LEASE,
        )
        session.add(dispatch)
        session.flush()
        _move(session, application, A.SENDING.value, reason=f"Dispatch reserved (attempt {attempt}).", actor=actor)
        _note(application, dispatch)
        _audit(session, "email_dispatch_reserved", application_id, dispatch_id=dispatch.id, attempt=attempt,
               content_sha256=content_hash, actor=actor)
        return DispatchAuthorization(
            session=session, dispatch_id=dispatch.id, application_id=application_id,
            token=dispatch.reservation_token, draft_id=draft_id, content_sha256=content_hash,
            settings=settings, content_hash_fn=content_hash_fn,
        )

    result = _locked(session, work)
    if isinstance(result, DispatchRefused):
        raise result
    return result


def recipient_reasons(session: Session, application: Application) -> list[str]:
    """The recipient must be published by the *currently* verified employer identity.

    Read from the database each time, so an email approved before identity was revoked (or
    approved under the old rule that trusted a job source's company URL) cannot be sent.
    """
    job = application.job
    if job is None:
        return ["The email has no job, so its employer cannot be verified."]
    job_view = {
        "company": job.company, "company_url": job.company_url, "metadata": dict(job.metadata_json or {}),
        "employer_identity": identity_snapshot(session, job.company),
    }
    if job_view["employer_identity"]["status"] != "verified":
        return ["The employer's identity is not independently verified; nothing may be sent to it."]
    result = dict(application.result or {})
    contact = {"email": application.recipient or str(result.get("recipient") or ""),
               "evidence_url": str(result.get("evidence_url") or ""),
               "channel_type": str(result.get("channel_type") or "")}
    if not contact_on_verified_employer(contact, job_view):
        return ["The recipient is not published by the independently verified employer."]
    return []


# -------------------------------------------------------------------------------- begin
def _boundary_reasons(
    session: Session, auth: DispatchAuthorization, dispatch: EmailDispatch, application: Application
) -> list[str]:
    """Durable authorization at the dispatch boundary (never a stale snapshot)."""
    reasons: list[str] = []
    lease = _aware(dispatch.lease_expires_at)
    if lease is None or lease < _now():
        reasons.append("The reservation expired before dispatch.")
    if application.status != A.SENDING.value:
        reasons.append(f"The packet is {application.status}, not SENDING.")
    current_draft = application.gmail_draft_id or str((application.result or {}).get("gmail_draft_id") or "")
    if dispatch.draft_id != auth.draft_id or current_draft != dispatch.draft_id:
        reasons.append("The Gmail draft changed after the reservation.")
    if auth.content_hash_fn(application, session) != dispatch.content_sha256:
        reasons.append("The email content changed after it was reserved.")
    guard = PermissionGuard(auth.settings, session)
    if guard.emergency_stop_active():
        reasons.append("Emergency stop is active.")
    if auth.settings.dry_run:
        reasons.append("DRY_RUN is true; nothing may be transmitted.")
    enabled, why = guard._action_flag(OutboundAction.EMAIL_SEND)
    if not enabled:
        reasons.append(why)
    if auth.settings.outbound_approval_required and not guard.has_valid_approval(
        OutboundAction.EMAIL_SEND, "application", str(application.id), dispatch.content_sha256
    ):
        reasons.append("No current human approval for this exact email (revoked, changed or expired).")
    if (application.result or {}).get("withdrawn_by_system"):
        reasons.append("The packet was withdrawn.")
    job = application.job
    if job is not None and ((job.metadata_json or {}).get("application_gates") or {}).get("decision") == "reject":
        reasons.append("The job now fails a hard application gate.")
    reasons.extend(recipient_reasons(session, application))
    return reasons


def begin_dispatch(auth: DispatchAuthorization) -> None:
    """``reserved`` → ``dispatching`` (compare-and-set), re-checking authorization in the lock.

    Raises :class:`DispatchRefused` when the reservation was cancelled (withdrawal), already
    used, expired, or is no longer authorized; in that case the provider must not be called.
    """
    session = auth.session

    def work() -> DispatchRefused | None:
        dispatch = session.get(EmailDispatch, auth.dispatch_id, with_for_update=True, populate_existing=True)
        application = _application(session, auth.application_id)
        if dispatch is None or application is None or dispatch.reservation_token != auth.token:
            return DispatchRefused("unknown_reservation", ["No such dispatch reservation."])
        if dispatch.state != "reserved":
            _audit(session, "email_dispatch_refused", auth.application_id, stage="begin", dispatch_id=dispatch.id,
                   code="not_reserved", state=dispatch.state)
            return DispatchRefused("not_reserved", [f"The reservation is {dispatch.state}; dispatch may not begin."])
        reasons = _boundary_reasons(session, auth, dispatch, application)
        now = _now()
        if reasons:
            dispatch.state, dispatch.completed_at, dispatch.error = "aborted", now, "; ".join(reasons)[:2000]
            if (application.result or {}).get("withdrawn_by_system"):
                target = A.DISMISSED.value
            elif any(reason.startswith("No current human approval") for reason in reasons):
                target = A.AWAITING_APPROVAL.value  # the approval is gone: a fresh one is required
            else:
                target = A.APPROVED.value
            if application.status == A.SENDING.value:
                _move(session, application, target, reason="Dispatch aborted before the provider was called: "
                      + "; ".join(reasons), actor="email_dispatch")
            _note(application, dispatch, aborted_reasons=reasons)
            _audit(session, "email_dispatch_aborted", auth.application_id, dispatch_id=dispatch.id,
                   reasons=reasons, provider_called=False)
            return DispatchRefused("denied", reasons)
        dispatch.state, dispatch.dispatch_started_at = "dispatching", now
        dispatch.lease_expires_at = now + DISPATCH_LEASE
        dispatch.draft_message_id = auth.draft_message_id[:200]
        _note(application, dispatch, dispatch_started_at=now.isoformat())
        _audit(session, "email_dispatch_started", auth.application_id, dispatch_id=dispatch.id,
               note="Point of no return: the provider may receive this message from now on.")
        return None

    refusal = _locked(session, work)
    if refusal is not None:
        raise refusal
    auth.begun = True


def release_reservation(auth: DispatchAuthorization, reason: str) -> None:
    """Abort a reservation that never reached ``begin`` (nothing was handed to the provider)."""
    session = auth.session

    def work() -> None:
        dispatch = session.get(EmailDispatch, auth.dispatch_id, with_for_update=True, populate_existing=True)
        application = _application(session, auth.application_id)
        if dispatch is None or application is None or dispatch.reservation_token != auth.token:
            return
        if dispatch.state != "reserved":
            return
        dispatch.state, dispatch.completed_at, dispatch.error = "aborted", _now(), reason[:2000]
        if application.status == A.SENDING.value:
            _move(session, application, A.APPROVED.value, reason=f"Reservation released: {reason}",
                  actor="email_dispatch")
        _note(application, dispatch, released=reason[:300])
        _audit(session, "email_dispatch_aborted", auth.application_id, dispatch_id=dispatch.id, reasons=[reason],
               provider_called=False)

    _locked(session, work)


# ----------------------------------------------------------------------------- finalize
def complete_dispatch(auth: DispatchAuthorization, *, message_id: str, thread_id: str) -> None:
    """The provider confirmed the message as SENT."""
    session = auth.session

    def work() -> DispatchRefused | None:
        dispatch = session.get(EmailDispatch, auth.dispatch_id, with_for_update=True, populate_existing=True)
        application = _application(session, auth.application_id)
        if dispatch is None or application is None or dispatch.reservation_token != auth.token:
            return DispatchRefused("unknown_reservation", ["No such dispatch reservation."])
        if dispatch.state not in {"dispatching", "uncertain"}:
            # A "success" for a dispatch that never began means something bypassed the state
            # machine: record it as uncertain for a human, never as a clean send.
            dispatch.state, dispatch.error = "uncertain", f"Provider reported success while {dispatch.state}."
            _move(session, application, A.SEND_UNCERTAIN.value, reason=dispatch.error, actor="email_dispatch")
            _audit(session, "email_dispatch_protocol_violation", auth.application_id, dispatch_id=dispatch.id)
            return DispatchRefused("protocol_violation", [dispatch.error])
        now = _now()
        dispatch.state, dispatch.completed_at = "dispatched", now
        dispatch.provider_message_id, dispatch.provider_thread_id = message_id[:200], thread_id[:200]
        late = dispatch.withdrawal_requested_at is not None
        if late:
            dispatch.outcome_note = "A withdrawal was requested after dispatch began; it could not be prevented."
        application.gmail_message_id, application.gmail_thread_id, application.sent_at = message_id, thread_id, now
        _move(session, application, A.SENT.value, reason="Gmail confirmed SENT.", actor="gmail")
        _note(application, dispatch, completed_at=now.isoformat(), withdrawal_too_late=late or None)
        _audit(session, "email_sent", auth.application_id, dispatch_id=dispatch.id, gmail_message_id=message_id,
               confirmed_by="gmail_api", withdrawal_requested_too_late=late or None)
        return None

    refusal = _locked(session, work)
    if refusal is not None:
        raise refusal


def fail_dispatch(auth: DispatchAuthorization, error: str, *, definitive: bool) -> str:
    """Record a failed provider call. ``definitive`` means the provider refused and nothing was
    sent; otherwise the outcome is unknown and the email becomes ``SEND_UNCERTAIN``."""
    session = auth.session

    def work() -> str:
        dispatch = session.get(EmailDispatch, auth.dispatch_id, with_for_update=True, populate_existing=True)
        application = _application(session, auth.application_id)
        if dispatch is None or application is None or dispatch.reservation_token != auth.token:
            return "unknown_reservation"
        if dispatch.state == "reserved":
            definitive_now = True  # the provider was never called
        elif dispatch.state in {"dispatching", "uncertain"}:
            definitive_now = definitive
        else:
            return dispatch.state
        now = _now()
        dispatch.error = error[:2000]
        if definitive_now:
            dispatch.state, dispatch.completed_at = "failed", now
            withdrawn = dispatch.withdrawal_requested_at is not None or bool(
                (application.result or {}).get("withdrawn_by_system")
            )
            target = A.DISMISSED.value if withdrawn else A.APPROVED.value
            _move(session, application, target, reason=f"Not sent (provider refused): {error}", actor="email_dispatch")
            application.result = {**(application.result or {}), "last_send_error": error[:500]}
            _note(application, dispatch, error=error[:300], sent=False)
            _audit(session, "email_dispatch_failed_not_sent", auth.application_id, dispatch_id=dispatch.id,
                   error=error[:500], withdrawn=withdrawn or None)
            return "failed"
        dispatch.state = "uncertain"
        _move(session, application, A.SEND_UNCERTAIN.value,
              reason=f"Send outcome unknown: {error}. Not retried; reconcile with Gmail.", actor="email_dispatch")
        application.result = {**(application.result or {}), "last_send_error": error[:500]}
        _note(application, dispatch, error=error[:300], sent="unknown")
        _audit(session, "email_dispatch_outcome_uncertain", auth.application_id, dispatch_id=dispatch.id,
               error=error[:500])
        return "uncertain"

    return _locked(session, work)


# ---------------------------------------------------------------------------- withdraw
def withdraw_application(
    session: Session,
    application_id: int,
    *,
    reason: str,
    actor: str = "orchestrator",
    only_if_status: set[str] | frozenset[str] | None = None,
    result_update: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Withdraw a packet, serialized against reservation and dispatch.

    Returns ``{"prevented": bool, "state": str, "detail": str}``. ``prevented`` is True only when
    nothing was or can be handed to a provider; it is never claimed for a dispatch that began.
    ``only_if_status`` refuses (``refused: True``, nothing changed) unless the packet is, under
    the lock, in one of those states; ``result_update`` is merged into ``result`` in the lock.
    """

    def revoke(application: Application) -> None:
        revoke_approvals(session, entity_type="application", entity_id=application.id, reason=reason, actor=actor)

    def work() -> dict[str, Any]:
        application = _application(session, application_id)
        if application is None:
            return {"prevented": False, "state": "missing", "detail": "No such packet."}
        status = application.status or ""
        now = _now()
        if only_if_status is not None and status not in only_if_status:
            return {"prevented": False, "state": status, "refused": True,
                    "detail": f"The packet is {status}; it cannot be changed here."}
        if result_update:
            application.result = {**(application.result or {}), **result_update}
        if status in PRE_DISPATCH_STATUSES and not application.sent_at:
            result = dict(application.result or {})
            if "human_review" in result:
                result["human_review_revoked"] = result.pop("human_review")
            application.result = {**result, "withdrawn_by_system": True, "approvals_revoked_at": now.isoformat(),
                                  "send_blocked": True}
            application.authorized_at = None
            prefix = "Withdrawn automatically" if actor == "orchestrator" else "Withdrawn"
            application.next_action = f"{prefix}: {reason}"[:300]
            _move(session, application, A.DISMISSED.value, reason=f"Withdrawn before dispatch: {reason}", actor=actor)
            revoke(application)
            _audit(session, "application_withdrawn", application_id, prevented=True, previous=status, actor=actor,
                   reason=reason[:500])
            return {"prevented": True, "state": A.DISMISSED.value,
                    "detail": "Withdrawn before any dispatch; nothing was or can be sent."}
        dispatch = _active_dispatch(session, application_id)
        if status == A.SENDING.value and dispatch is not None and dispatch.state == "reserved":
            dispatch.state, dispatch.completed_at, dispatch.withdrawal_requested_at = "cancelled", now, now
            dispatch.error = f"Cancelled by withdrawal: {reason}"[:2000]
            application.result = {**(application.result or {}), "withdrawn_by_system": True,
                                  "approvals_revoked_at": now.isoformat(), "send_blocked": True}
            application.authorized_at = None
            _move(session, application, A.DISMISSED.value,
                  reason=f"Withdrawn; the reserved dispatch was cancelled before the provider was called: {reason}",
                  actor=actor)
            _note(application, dispatch, cancelled=True)
            revoke(application)
            _audit(session, "email_dispatch_cancelled", application_id, dispatch_id=dispatch.id, prevented=True,
                   provider_called=False, actor=actor, reason=reason[:500])
            return {"prevented": True, "state": A.DISMISSED.value,
                    "detail": "The reserved dispatch was cancelled before the provider was called."}
        if dispatch is not None and dispatch.state in {"dispatching", "uncertain"}:
            dispatch.withdrawal_requested_at = dispatch.withdrawal_requested_at or now
        revoke(application)
        sent = bool(application.sent_at) or status in {A.SENT.value, A.REPLY_RECEIVED.value} or (
            dispatch is not None and dispatch.state == "dispatched"
        )
        if sent:
            detail = "Already sent; a sent email cannot be recalled. Approvals were revoked so nothing further is sent."
        elif status == A.SENDING.value:
            detail = ("Dispatch had already begun; the message may already be with Gmail and cannot be recalled. "
                      "If Gmail refuses it, the packet will be dismissed; it will never be retried.")
        elif status == A.SEND_UNCERTAIN.value:
            detail = ("The send outcome is unknown; if it was delivered it cannot be recalled. "
                      "It will never be retried.")
        elif status in {A.DISMISSED.value, A.CLOSED.value}:
            detail = f"The packet was already {status}."
        else:
            detail = f"The packet is {status}; withdrawal recorded."
        prevented = not sent and status in {A.DISMISSED.value, A.CLOSED.value} and dispatch is None
        _audit(session, "withdrawal_after_dispatch" if not prevented else "application_withdrawn", application_id,
               prevented=prevented, state=status, dispatch_state=dispatch.state if dispatch else None, actor=actor,
               reason=reason[:500])
        return {"prevented": prevented, "state": status, "detail": detail}

    return _locked(session, work)


# ---------------------------------------------------------------------------- recovery
def recover_stale_dispatches(session: Session, *, now: datetime | None = None) -> dict[str, int]:
    """Recover dispatches whose process stopped: never-begun reservations are released (not
    sent); begun ones become ``uncertain`` (never retried until reconciled)."""
    current = _aware(now) or _now()

    def work() -> dict[str, int]:
        counts = {"expired_not_sent": 0, "uncertain": 0}
        rows = session.scalars(
            select(EmailDispatch).where(EmailDispatch.state.in_(("reserved", "dispatching")))
        ).all()
        for dispatch in rows:
            lease = _aware(dispatch.lease_expires_at)
            if lease is not None and lease >= current:
                continue
            application = _application(session, dispatch.application_id)
            if application is None:
                continue
            if dispatch.state == "reserved":
                dispatch.state, dispatch.completed_at = "expired", current
                dispatch.error = "Lease expired before dispatch began; the provider was never called."
                withdrawn = bool((application.result or {}).get("withdrawn_by_system"))
                if application.status == A.SENDING.value:
                    _move(session, application, A.DISMISSED.value if withdrawn else A.APPROVED.value,
                          reason=dispatch.error, actor="recovery")
                _note(application, dispatch, recovered="expired_not_sent")
                _audit(session, "email_dispatch_expired_not_sent", application.id, dispatch_id=dispatch.id,
                       provider_called=False)
                counts["expired_not_sent"] += 1
            else:
                dispatch.state = "uncertain"
                dispatch.error = "The process stopped during dispatch; the provider may have received the message."
                if application.status == A.SENDING.value:
                    _move(session, application, A.SEND_UNCERTAIN.value, reason=dispatch.error, actor="recovery")
                _note(application, dispatch, recovered="uncertain")
                _audit(session, "email_dispatch_outcome_uncertain", application.id, dispatch_id=dispatch.id,
                       error=dispatch.error)
                counts["uncertain"] += 1
        return counts

    return _locked(session, work)


def _uncertain_dispatch(session: Session, application_id: int) -> EmailDispatch | None:
    return session.scalar(
        select(EmailDispatch)
        .where(EmailDispatch.application_id == application_id, EmailDispatch.state == "uncertain")
        .order_by(EmailDispatch.id.desc())
        .limit(1)
    )


def _settle_uncertain(
    session: Session, application_id: int, dispatch_id: int, outcome: str, *, actor: str, note: str,
    message_id: str = "", thread_id: str = "",
) -> dict[str, Any]:
    def work() -> dict[str, Any]:
        dispatch = session.get(EmailDispatch, dispatch_id, with_for_update=True, populate_existing=True)
        application = _application(session, application_id)
        if dispatch is None or application is None or dispatch.state != "uncertain":
            return {"resolved": False, "state": dispatch.state if dispatch else "missing"}
        now = _now()
        if outcome == "sent":
            dispatch.state, dispatch.completed_at, dispatch.outcome_note = "dispatched", now, note[:2000]
            dispatch.provider_message_id = message_id[:200] or dispatch.provider_message_id
            application.sent_at = application.sent_at or now
            application.gmail_message_id = message_id or application.gmail_message_id
            application.gmail_thread_id = thread_id or application.gmail_thread_id
            _move(session, application, A.SENT.value, reason=f"Send confirmed: {note}", actor=actor)
            _audit(session, "email_sent", application_id, dispatch_id=dispatch.id, confirmed_by=actor,
                   gmail_message_id=message_id, note=note[:300])
        else:
            dispatch.state, dispatch.completed_at, dispatch.outcome_note = "failed", now, note[:2000]
            withdrawn = dispatch.withdrawal_requested_at is not None or bool(
                (application.result or {}).get("withdrawn_by_system")
            )
            if withdrawn:
                target = A.DISMISSED.value
            elif actor == "local_user":
                # A human's "not sent" needs a fresh approval before anything is sent again.
                target = A.AWAITING_APPROVAL.value
                revoke_approvals(session, entity_type="application", entity_id=application_id,
                                 reason="Uncertain send resolved as not sent; re-approve to retry.", actor=actor)
            else:
                target = A.APPROVED.value
            _move(session, application, target, reason=f"Not sent: {note}", actor=actor)
            _audit(session, "email_dispatch_failed_not_sent", application_id, dispatch_id=dispatch.id,
                   confirmed_by=actor, note=note[:300])
        _note(application, dispatch, resolved=outcome, resolved_by=actor)
        return {"resolved": True, "outcome": outcome, "state": application.status}

    return _locked(session, work)


def reconcile_uncertain_dispatch(session: Session, application_id: int, client: Any) -> dict[str, Any]:
    """Resolve ``SEND_UNCERTAIN`` from Gmail itself: a draft that still exists was never sent;
    a message carrying the SENT label was. Anything else stays uncertain for the user."""
    dispatch = _uncertain_dispatch(session, application_id)
    if dispatch is None:
        return {"resolved": False, "state": "no_uncertain_dispatch"}
    if client.draft_exists(dispatch.draft_id):
        return _settle_uncertain(session, application_id, dispatch.id, "not_sent", actor="gmail_reconcile",
                                 note="The Gmail draft still exists, so it was never sent.")
    labels = client.message_labels(dispatch.draft_message_id) if dispatch.draft_message_id else None
    if labels is not None and "SENT" in labels:
        return _settle_uncertain(session, application_id, dispatch.id, "sent", actor="gmail_reconcile",
                                 note="Gmail shows the message with the SENT label.",
                                 message_id=dispatch.draft_message_id)
    session.add(AuditEvent(event_type="email_dispatch_reconcile_inconclusive", entity_type="application",
                           entity_id=str(application_id), details={"dispatch_id": dispatch.id, "labels": labels}))
    session.commit()
    return {"resolved": False, "state": A.SEND_UNCERTAIN.value,
            "detail": "Gmail could not confirm either way; check the Sent folder and resolve it yourself."}


def resolve_uncertain_dispatch(
    session: Session, application_id: int, *, outcome: str, note: str = "", actor: str = "local_user"
) -> dict[str, Any]:
    """The local user's explicit resolution after checking Gmail's Sent folder."""
    if outcome not in {"sent", "not_sent"}:
        raise ValueError("outcome must be 'sent' or 'not_sent'")
    dispatch = _uncertain_dispatch(session, application_id)
    if dispatch is None:
        return {"resolved": False, "state": "no_uncertain_dispatch"}
    return _settle_uncertain(session, application_id, dispatch.id, outcome, actor=actor,
                             note=note or f"Resolved by the local user as {outcome}.")
