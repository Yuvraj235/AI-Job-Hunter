"""Serialized, durable, content-bound email send lifecycle.

Every send goes through a durable ledger (``email_dispatches``), append-only evidence
(``email_dispatch_events``) and write-locked transactions (``BEGIN IMMEDIATE`` on SQLite,
``SELECT … FOR UPDATE`` elsewhere) that re-check authorization from the database, never from a
snapshot:

``reserve``  application ``APPROVED`` → ``SENDING``; dispatch ``reserved``.
``begin``    dispatch ``reserved`` → ``dispatching``. The exact message is rendered from the
             approved content (``job_hunter.outbound_email``) and its SHA-256 recorded.
``handoff``  1. One write-locked transaction runs the final authorization check: withdrawal,
                emergency stop, approval of exactly this content, switches, gates, verified
                recipient, and message bytes unchanged since ``begin``. It writes a
                supplementary marker file, then commits a ``handoff`` evidence row. The commit
                is durable before it returns (``PRAGMA synchronous=FULL``).
             2. The provider request with exactly those bytes, outside any transaction.
             3. A second write-locked transaction records the outcome (``dispatched`` +
                ``SENT`` / ``failed`` / ``uncertain``).

Point of no return
------------------
The commit of the ``handoff`` row is the point of no return.

* Before it, a withdrawal or emergency stop that commits first changes the dispatch state. The
  hand-off's locked check then refuses without calling the provider, so "prevented" is true.
* After it, nothing is reported as prevented. Withdrawal and the stop no longer wait for the
  request: they run at once and report that the message may already be with Gmail.

Nothing is retried after the request may have reached the provider.

Evidence and recovery
---------------------
The database is authoritative. The marker file is supplementary evidence only, and a missing
marker never proves that a message was not sent. When a process stops, recovery (after the
lease expires) decides as follows:

* A ``reserved`` dispatch with no hand-off row and no marker becomes ``expired``, and the packet
  returns to ``APPROVED``. ``begin`` never committed, and the hand-off needs a committed
  ``dispatching`` row, so no message was fixed or handed over.
* Every other interrupted dispatch becomes ``uncertain`` / ``SEND_UNCERTAIN``. That covers any
  ``dispatching`` row with or without a hand-off row, and any marker that is present, corrupt,
  unreadable or inconsistent with the database. Such a dispatch is never retried and never
  returned to approval automatically. The partial unique index keeps it the packet's only
  active dispatch.

``SEND_UNCERTAIN`` leaves only through positive evidence or the owner's decision:

* ``reconcile``: Gmail's Sent mail holds this dispatch's unique ``Message-ID`` with the ``SENT``
  label. Not finding it proves nothing.
* ``resolve``: the owner decides after checking the Sent folder.

Every "not sent" outcome after a hand-off revokes the approval, whether it comes from a provider
refusal or the owner's resolution. A fresh approval is needed before anything is sent again.

Unavoidable uncertainty
-----------------------
A request that reached Gmail cannot be recalled. A crash between Gmail accepting the message
and the outcome commit cannot be told apart from a crash before Gmail received it. That window
is recorded as ``uncertain`` and is never guessed. A restored database backup loses the
evidence written after the backup. Markers outside the database for hand-offs the database
does not know block sends to that packet until the owner resolves them (see
docs/DEPLOYMENT.md).
"""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from job_hunter.config import Settings, get_settings
from job_hunter.employer_identity import identity_snapshot
from job_hunter.models import (
    ACTIVE_DISPATCH_STATES,
    Application,
    AppSetting,
    AuditEvent,
    EmailDispatch,
    EmailDispatchEvent,
)
from job_hunter.outbound_email import MessageRejected, OutboundMessage
from job_hunter.outreach_policy import contact_on_verified_employer
from job_hunter.permissions import OutboundAction, PermissionGuard, revoke_approvals
from job_hunter.statuses import ApplicationStatus, record_transition

A = ApplicationStatus
EMAIL_CHANNELS = frozenset({"local_email_draft", "speculative_email"})
#: Dispatch states that are settled: their hand-off evidence no longer gates anything.
TERMINAL_DISPATCH_STATES = frozenset({"dispatched", "failed", "cancelled", "aborted", "expired"})
RESERVED_LEASE = timedelta(minutes=5)
DISPATCH_LEASE = timedelta(minutes=10)
#: States from which a packet has never been handed to a provider.
PRE_DISPATCH_STATUSES = frozenset(
    {"DRAFT_READY", "AWAITING_APPROVAL", "APPROVED", "MANUAL_ACTION_REQUIRED", "FAILED", "prepared", "draft_only"}
)
#: ``(application, session, message_id, date) -> (exact message, content hash of exactly that content)``
MessageFn = Callable[[Application, Session, str, datetime], tuple[OutboundMessage, str]]
#: Test barriers at the dispatch boundaries (see tests); production leaves this empty.
CHECKPOINTS: dict[str, Callable[[], None]] = {}


def _checkpoint(name: str) -> None:
    hook = CHECKPOINTS.get(name)
    if hook is not None:
        hook()


class DispatchRefused(RuntimeError):
    """The state machine refused a transition; ``code`` says why. Nothing was sent."""

    def __init__(self, code: str, reasons: list[str]):
        self.code = code
        self.reasons = reasons
        super().__init__(f"{code}: {'; '.join(reasons)}")


class ProviderRefused(Exception):
    """Raised by a transmit function when the provider definitively did not accept the message
    (it was never sent). Any other exception from a transmit function means the outcome is unknown."""


@dataclass
class DispatchAuthorization:
    """Proof of one durable reservation; consumed by :func:`begin_dispatch` and :func:`handoff`."""

    session: Session
    dispatch_id: int
    application_id: int
    token: str
    draft_id: str
    content_sha256: str
    settings: Settings
    message_fn: MessageFn
    begun: bool = field(default=False)
    handed_off: bool = field(default=False)
    message: OutboundMessage | None = None


class HandoffTicket:
    """Issued only inside :func:`handoff`, under the write lock, for exactly one message. The Gmail
    client refuses to send without an active ticket whose digest matches the bytes."""

    __slots__ = ("dispatch_id", "raw_sha256", "active")

    def __init__(self, dispatch_id: int, raw_sha256: str):
        self.dispatch_id = dispatch_id
        self.raw_sha256 = raw_sha256
        self.active = False


Transmit = Callable[[bytes, HandoffTicket], dict[str, str]]


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _is_lock_error(exc: OperationalError) -> bool:
    text = str(exc).casefold()
    return "locked" in text or "busy" in text


def _acquire_write_lock(session: Session) -> None:
    """Start a write-locked transaction on a fresh snapshot (lock conflicts retried)."""
    for attempt in range(6):
        try:
            session.commit()  # nothing from the caller leaks into (or out of) this transaction
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            session.expire_all()
            return
        except OperationalError as exc:
            session.rollback()
            if attempt == 5 or not _is_lock_error(exc):
                raise
    raise RuntimeError("unreachable")


def run_locked(session: Session, work: Callable[[], Any]) -> Any:
    """Run ``work`` in one write-locked transaction and commit it. Lock conflicts are retried
    from scratch (a fresh snapshot), so a decision is never made on stale data. ``work`` must
    have no side effects outside the database (it may run more than once)."""
    for attempt in range(6):
        try:
            _acquire_write_lock(session)
            result = work()
            session.commit()
            return result
        except OperationalError as exc:
            session.rollback()
            if attempt == 5 or not _is_lock_error(exc):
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


def _dispatch(session: Session, dispatch_id: int) -> EmailDispatch | None:
    return session.get(EmailDispatch, dispatch_id, with_for_update=True, populate_existing=True)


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


# ------------------------------------------------------------------- hand-off evidence
def handoff_marker(settings: Settings, token: str) -> Path:
    return settings.private_data_dir / "dispatch_handoff" / f"{token}.handoff"


def _marker_payload(dispatch: EmailDispatch) -> bytes:
    return (json.dumps({
        "v": 2, "dispatch_id": dispatch.id, "application_id": dispatch.application_id,
        "rfc822_sha256": dispatch.rfc822_sha256, "rfc822_message_id": dispatch.rfc822_message_id,
    }, sort_keys=True) + "\n").encode("ascii")


def _parse_marker(data: bytes) -> dict[str, Any] | None:
    """The marker's content, or None when it is corrupt (also reads the 08fc5e6 format)."""
    try:
        text = data.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        parts = text.split()  # legacy: "<dispatch id> <rfc822 sha256>"
        if len(parts) == 2 and parts[0].isdigit() and len(parts[1]) == 64:
            return {"dispatch_id": int(parts[0]), "rfc822_sha256": parts[1]}
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("dispatch_id"), int):
        return None
    return parsed


def marker_state(settings: Settings, dispatch: EmailDispatch) -> str:
    """``absent``, ``valid``, ``corrupt``, ``unreadable`` or ``inconsistent`` (with the database).
    Only ``absent`` is ever read as "no marker", and even that proves nothing on its own."""
    try:
        data = handoff_marker(settings, dispatch.reservation_token).read_bytes()
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unreadable"
    parsed = _parse_marker(data)
    if parsed is None:
        return "corrupt"
    application = parsed.get("application_id")
    digest = str(parsed.get("rfc822_sha256") or "")
    if (parsed["dispatch_id"] != dispatch.id or (application is not None and application != dispatch.application_id)
            or (digest and dispatch.rfc822_sha256 and digest != dispatch.rfc822_sha256)):
        return "inconsistent"
    return "valid"


def handoff_record(session: Session, dispatch_id: int) -> EmailDispatchEvent | None:
    """The durable hand-off row: the authoritative record that the provider may have the message."""
    return session.scalar(
        select(EmailDispatchEvent)
        .where(EmailDispatchEvent.dispatch_id == dispatch_id, EmailDispatchEvent.kind == "handoff")
        .limit(1)
    )


def _evidence(session: Session, settings: Settings, dispatch: EmailDispatch) -> dict[str, Any]:
    return {"handoff_record": handoff_record(session, dispatch.id) is not None,
            "marker": marker_state(settings, dispatch), "stage": dispatch.state}


def _provably_not_handed_off(
    session: Session, settings: Settings, dispatch: EmailDispatch | None, *, now: datetime,
    owner_never_handed_off: bool = False,
) -> bool:
    """Whether the database *proves* the provider was never given this dispatch, so it may be
    cancelled and reported as prevented. Call it under the write lock.

    True only when there is no hand-off row, no marker of any kind, and either:

    * the dispatch is ``reserved`` (the hand-off needs a committed ``dispatching`` row); or
    * it is ``dispatching`` with a live lease. The hand-off re-checks the state and the lease
      under the same lock, so it will refuse once this transaction changes the state; or
    * the in-process owner of the authorization never entered the hand-off
      (``owner_never_handed_off``).

    A stale ``dispatching`` row is never proof: its process may have stopped at any point.
    """
    if dispatch is None or dispatch.state not in {"reserved", "dispatching"}:
        return False
    if handoff_record(session, dispatch.id) is not None or marker_state(settings, dispatch) != "absent":
        return False
    if dispatch.state == "reserved" or owner_never_handed_off:
        return True
    lease = _aware(dispatch.lease_expires_at)
    return lease is not None and lease >= now


def _write_marker(settings: Settings, dispatch: EmailDispatch) -> None:
    """Supplementary evidence outside the database (fsync'd); survives a database restore."""
    path = handoff_marker(settings, dispatch.reservation_token)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(descriptor, _marker_payload(dispatch))
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _remove_marker(settings: Settings, dispatch_token: str) -> None:
    """Remove the marker once the database holds a settled outcome."""
    try:
        handoff_marker(settings, dispatch_token).unlink(missing_ok=True)
    except OSError:
        pass  # harmless: a marker of a settled dispatch gates nothing


def unresolved_marker_reasons(session: Session, settings: Settings, application_id: int) -> list[str]:
    """Hand-off markers that the database cannot account for, such as after restoring a backup
    taken before the hand-off. They block sends to their packet (to every packet when the marker
    cannot be read) until the owner resolves them (docs/DEPLOYMENT.md)."""
    directory = settings.private_data_dir / "dispatch_handoff"
    try:
        paths = sorted(directory.glob("*.handoff")) if directory.exists() else []
    except OSError as exc:
        return [f"The hand-off evidence directory cannot be read ({exc}); nothing may be sent."]
    reasons: list[str] = []
    for path in paths:
        row = session.scalar(select(EmailDispatch).where(EmailDispatch.reservation_token == path.stem))
        if row is not None:
            if row.state not in TERMINAL_DISPATCH_STATES and row.application_id == application_id:
                reasons.append(f"Dispatch {row.id} of this packet is still {row.state}.")
            continue
        try:
            parsed = _parse_marker(path.read_bytes())
        except OSError:
            parsed = None
        if parsed is None or parsed.get("application_id") in (None, application_id):
            reasons.append(
                f"Hand-off evidence {path.name} is not in the database (a restored backup?). The message may "
                "have been sent: check Gmail's Sent folder and resolve it before sending (docs/DEPLOYMENT.md)."
            )
    return reasons


def _event(session: Session, dispatch: EmailDispatch, kind: str, *, actor: str, **details: Any) -> None:
    session.add(EmailDispatchEvent(
        dispatch_id=dispatch.id, application_id=dispatch.application_id, kind=kind,
        rfc822_sha256=dispatch.rfc822_sha256 or "", actor=actor[:100],
        details={key: value for key, value in details.items() if value not in (None, "")}, created_at=_now(),
    ))


def _message_id(token: str) -> str:
    return f"<jh-{token}@job-hunter.invalid>"


# ------------------------------------------------------------------------------ reserve
def reserve_email_dispatch(
    session: Session,
    application_id: int,
    *,
    message_fn: MessageFn,
    settings: Settings | None = None,
    actor: str = "local_user",
) -> DispatchAuthorization:
    """``APPROVED`` → ``SENDING`` with a durable reservation, or :class:`DispatchRefused`.

    The application row is locked first; the full permission check then runs against the
    current database state (approval for exactly the content that would be sent, no
    revocation, not withdrawn, job gates, switches, emergency stop, daily cap, verified
    recipient). A stale permission snapshot is never used.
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
        elif evidence := unresolved_marker_reasons(session, settings, application_id):
            refusal = DispatchRefused("unresolved_handoff", evidence)
        draft_id = application.gmail_draft_id or str((application.result or {}).get("gmail_draft_id") or "")
        if refusal is None and not draft_id:
            refusal = DispatchRefused("no_draft", ["Create and review the Gmail draft first."])
        token = secrets.token_hex(16)
        now = _now()
        content_hash = ""
        if refusal is None:
            try:
                message, content_hash = message_fn(application, session, _message_id(token), now)
            except (MessageRejected, OSError) as exc:
                refusal = DispatchRefused("invalid_message", [f"The approved content cannot be sent: {exc}"])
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
        dispatch = EmailDispatch(
            application_id=application_id, attempt=attempt, state="reserved", reservation_token=token,
            content_sha256=content_hash, draft_id=draft_id, recipient=message.recipient, actor=actor,
            reserved_at=now, lease_expires_at=now + RESERVED_LEASE, rfc822_message_id=message.message_id,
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
            settings=settings, message_fn=message_fn,
        )

    result = _locked(session, work)
    if isinstance(result, DispatchRefused):
        raise result
    _checkpoint("after_reserve")
    return result


def recipient_reasons(session: Session, application: Application) -> list[str]:
    """The recipient must be published by the *currently* verified employer identity.

    Read from the database each time (expired, unflagged-registry and revoked links excluded),
    so an email approved before identity was lost cannot be sent.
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


# --------------------------------------------------------------- authorization checks
def _authorization_reasons(
    session: Session, auth: DispatchAuthorization, dispatch: EmailDispatch, application: Application,
) -> tuple[list[str], OutboundMessage | None]:
    """Durable authorization of exactly the bytes that would be sent (never a stale snapshot)."""
    reasons: list[str] = []
    lease = _aware(dispatch.lease_expires_at)
    if lease is None or lease < _now():
        reasons.append("The reservation expired before dispatch.")
    if application.status != A.SENDING.value:
        reasons.append(f"The packet is {application.status}, not SENDING.")
    if dispatch.withdrawal_requested_at is not None or (application.result or {}).get("withdrawn_by_system"):
        reasons.append("The packet was withdrawn.")
    message: OutboundMessage | None = None
    try:
        message, content_hash = auth.message_fn(application, session, dispatch.rfc822_message_id,
                                                _aware(dispatch.reserved_at) or _now())
    except (MessageRejected, OSError) as exc:
        reasons.append(f"The approved content cannot be rendered: {exc}")
        content_hash = ""
    if message is not None:
        if content_hash != dispatch.content_sha256:
            reasons.append("The email content changed after it was reserved.")
        if dispatch.rfc822_sha256 and message.raw_sha256 != dispatch.rfc822_sha256:
            reasons.append("The message bytes differ from the ones fixed when dispatch began.")
        if message.recipient.casefold() != (dispatch.recipient or "").casefold():
            reasons.append("The recipient changed after the reservation.")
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
    # The independent verification is re-checked here too, immediately before the hand-off to
    # Gmail (Codex P0-1: the final step re-checks every gate), for exactly the reserved content.
    from job_hunter.verification import require_fresh_verification

    reasons.extend(require_fresh_verification(
        session, action=OutboundAction.EMAIL_SEND.value, entity_type="application", entity_id=application.id,
        content_sha256=dispatch.content_sha256,
    ))
    job = application.job
    if job is not None and ((job.metadata_json or {}).get("application_gates") or {}).get("decision") == "reject":
        reasons.append("The job now fails a hard application gate.")
    reasons.extend(recipient_reasons(session, application))
    return reasons, message


def _abort(session: Session, dispatch: EmailDispatch, application: Application, reasons: list[str], *,
           stage: str) -> DispatchRefused:
    """End a dispatch the provider never saw (``aborted``) and return the packet to the right state."""
    dispatch.state, dispatch.completed_at, dispatch.error = "aborted", _now(), "; ".join(reasons)[:2000]
    if dispatch.withdrawal_requested_at is not None or (application.result or {}).get("withdrawn_by_system"):
        target = A.DISMISSED.value
    elif any(reason.startswith("No current human approval") for reason in reasons):
        target = A.AWAITING_APPROVAL.value  # the approval is gone: a fresh one is required
    else:
        target = A.APPROVED.value
    if application.status == A.SENDING.value:
        _move(session, application, target, reason="Dispatch aborted before the provider was called: "
              + "; ".join(reasons), actor="email_dispatch")
    _note(application, dispatch, aborted_reasons=reasons)
    _audit(session, "email_dispatch_aborted", application.id, dispatch_id=dispatch.id, stage=stage,
           reasons=reasons, provider_called=False)
    return DispatchRefused("denied", reasons)


# -------------------------------------------------------------------------------- begin
def begin_dispatch(auth: DispatchAuthorization) -> OutboundMessage:
    """``reserved`` → ``dispatching``: render and fix the exact message, re-checking everything
    under the lock. Raises :class:`DispatchRefused` (nothing sent) when not allowed."""
    session = auth.session

    def work() -> OutboundMessage | DispatchRefused:
        dispatch = _dispatch(session, auth.dispatch_id)
        application = _application(session, auth.application_id)
        if dispatch is None or application is None or dispatch.reservation_token != auth.token:
            return DispatchRefused("unknown_reservation", ["No such dispatch reservation."])
        if dispatch.state != "reserved":
            _audit(session, "email_dispatch_refused", auth.application_id, stage="begin", dispatch_id=dispatch.id,
                   code="not_reserved", state=dispatch.state)
            return DispatchRefused("not_reserved", [f"The reservation is {dispatch.state}; dispatch may not begin."])
        reasons, message = _authorization_reasons(session, auth, dispatch, application)
        if reasons or message is None:
            return _abort(session, dispatch, application, reasons or ["No message."], stage="begin")
        now = _now()
        dispatch.state, dispatch.dispatch_started_at = "dispatching", now
        dispatch.lease_expires_at = now + DISPATCH_LEASE
        dispatch.rfc822_sha256 = message.raw_sha256
        _note(application, dispatch, dispatch_started_at=now.isoformat(), rfc822_sha256=message.raw_sha256)
        _audit(session, "email_dispatch_started", auth.application_id, dispatch_id=dispatch.id,
               rfc822_sha256=message.raw_sha256,
               note="Message fixed; it is handed to the provider only by the locked hand-off.")
        return message

    outcome = _locked(session, work)
    if isinstance(outcome, DispatchRefused):
        raise outcome
    auth.begun, auth.message = True, outcome
    _checkpoint("after_begin")
    return outcome


# ------------------------------------------------------------------------------ handoff
def handoff(auth: DispatchAuthorization, transmit: Transmit) -> dict[str, Any]:
    """Commit the hand-off evidence, call the provider once, record the outcome.

    Returns ``{"outcome": "sent", "message_id", "thread_id"}``, ``{"outcome": "refused", "error"}``
    (provider definitively refused: nothing sent) or ``{"outcome": "uncertain", "error"}``. Raises
    :class:`DispatchRefused` when the final check fails: the provider was never called.
    The request is never retried.
    """
    if not auth.begun or auth.handed_off:
        raise DispatchRefused("not_begun", ["Dispatch must begin exactly once before the hand-off."])
    auth.handed_off = True
    message = _commit_handoff(auth)
    # ---- point of no return: the hand-off row is durably committed ----
    _checkpoint("before_provider_request")
    ticket = HandoffTicket(auth.dispatch_id, message.raw_sha256)
    ticket.active = True
    try:
        sent = transmit(message.raw, ticket)
        outcome: dict[str, Any] = {"outcome": "sent", "message_id": str(sent.get("message_id") or ""),
                                   "thread_id": str(sent.get("thread_id") or "")}
        if not outcome["message_id"]:
            outcome = {"outcome": "uncertain", "error": "The provider returned no message ID."}
    except ProviderRefused as exc:
        outcome = {"outcome": "refused", "error": str(exc)[:500]}
    except Exception as exc:  # noqa: BLE001 - every other failure leaves the outcome unknown
        outcome = {"outcome": "uncertain", "error": f"{type(exc).__name__}: {exc}"[:500]}
    finally:
        ticket.active = False
    _checkpoint("after_provider_response")
    settled = _locked(auth.session, lambda: _record_outcome_locked(auth, outcome))
    if settled:
        _remove_marker(auth.settings, auth.token)
    return outcome


def _commit_handoff(auth: DispatchAuthorization) -> OutboundMessage:
    """Step 1 of the hand-off, in one write-locked transaction. Either it refuses (the dispatch is
    aborted or marked uncertain, and the provider is never called) or it commits the ``handoff``
    row and returns the exact message to send.

    Not retried on a lock error: the marker file is a side effect outside the database."""
    session, settings = auth.session, auth.settings
    _acquire_write_lock(session)
    try:
        dispatch = _dispatch(session, auth.dispatch_id)
        application = _application(session, auth.application_id)
        if dispatch is None or application is None or dispatch.reservation_token != auth.token:
            session.rollback()
            raise DispatchRefused("unknown_reservation", ["No such dispatch reservation."])
        if dispatch.state != "dispatching":
            _audit(session, "email_dispatch_refused", auth.application_id, stage="handoff", dispatch_id=dispatch.id,
                   code="not_dispatching", state=dispatch.state)
            session.commit()
            raise DispatchRefused("not_dispatching", [
                f"The dispatch is {dispatch.state} (withdrawn, stopped or recovered before the hand-off); "
                "nothing was sent."
            ])
        evidence = _evidence(session, settings, dispatch)
        if evidence["handoff_record"] or evidence["marker"] != "absent":
            # Evidence of an earlier hand-off that the state does not show: never send again.
            _mark_uncertain(session, dispatch, application, actor="email_dispatch", evidence=evidence,
                            error="Hand-off evidence already exists for a dispatch that was not handed off; "
                                  "the provider may have the message. Not sent again.")
            session.commit()
            raise DispatchRefused("uncertain", ["Existing hand-off evidence makes the outcome unknown; reconcile it."])
        reasons, message = _authorization_reasons(session, auth, dispatch, application)
        if not reasons and (message is None or message.raw_sha256 != dispatch.rfc822_sha256):
            reasons = ["The message bytes differ from the ones fixed when dispatch began."]
        if reasons or message is None:
            refusal = _abort(session, dispatch, application, reasons, stage="handoff")
            session.commit()
            raise refusal
        try:
            _write_marker(settings, dispatch)
        except OSError as exc:
            # Nothing was created or the file was left partial; the provider is never called.
            refusal = _abort(session, dispatch, application, [f"The hand-off marker could not be written ({exc})."],
                             stage="handoff")
            session.commit()
            raise refusal from exc
        now = _now()
        _event(session, dispatch, "handoff", actor=dispatch.actor or "local_user", provider="gmail",
               rfc822_message_id=dispatch.rfc822_message_id, recipient=dispatch.recipient,
               content_sha256=dispatch.content_sha256)
        _note(application, dispatch, handed_off_at=now.isoformat(), rfc822_sha256=dispatch.rfc822_sha256)
        _audit(session, "email_dispatch_handed_off", auth.application_id, dispatch_id=dispatch.id,
               rfc822_sha256=dispatch.rfc822_sha256,
               note="Durable hand-off record committed; the provider is called next. From here the message "
                    "may be sent and nothing can prevent it.")
        session.commit()
        return message
    except BaseException:
        if session.in_transaction():
            session.rollback()
        raise


def _record_outcome_locked(auth: DispatchAuthorization, outcome: dict[str, Any]) -> bool:
    """Step 3 of the hand-off (inside :func:`run_locked`). Returns True when the dispatch is now
    settled (``dispatched`` or ``failed``), so the marker is no longer needed."""
    session = auth.session
    dispatch = _dispatch(session, auth.dispatch_id)
    application = _application(session, auth.application_id)
    if dispatch is None or application is None:
        return False
    _event(session, dispatch, "outcome", actor="email_dispatch", outcome=outcome["outcome"],
           provider_message_id=outcome.get("message_id"), error=outcome.get("error"),
           state_before=dispatch.state)
    if dispatch.state == "dispatching":
        _record_outcome(session, dispatch, application, outcome)
    else:
        _late_outcome(session, auth.settings, dispatch, application, outcome)
    return dispatch.state in {"dispatched", "failed"}


def _record_outcome(session: Session, dispatch: EmailDispatch, application: Application, outcome: dict[str, Any]) -> None:
    if outcome["outcome"] == "sent":
        _confirm_sent(session, dispatch, application, outcome, actor="gmail", confirmed_by="gmail_api")
        return
    dispatch.error = outcome["error"][:2000]
    application.result = {**(application.result or {}), "last_send_error": outcome["error"][:500]}
    if outcome["outcome"] == "refused":
        _settle_not_sent(session, dispatch, application, actor="email_dispatch",
                         note=f"Not sent (provider refused): {outcome['error']}")
        return
    _mark_uncertain(session, dispatch, application, actor="email_dispatch", evidence=None,
                    error=f"Send outcome unknown: {outcome['error']}. Not retried; reconcile with Gmail.")


def _confirm_sent(session: Session, dispatch: EmailDispatch, application: Application, outcome: dict[str, Any], *,
                  actor: str, confirmed_by: str, note: str = "") -> None:
    now = _now()
    dispatch.state, dispatch.completed_at = "dispatched", now
    # The owner may confirm a send from the Sent folder without Gmail's internal ID; the unique
    # Message-ID header identifies it (a dispatched row must name its message).
    dispatch.provider_message_id = (outcome.get("message_id") or dispatch.provider_message_id
                                    or f"confirmed-by-{actor}:{dispatch.rfc822_message_id or dispatch.id}")[:200]
    dispatch.provider_thread_id = (outcome.get("thread_id") or dispatch.provider_thread_id or "")[:200]
    if note:
        dispatch.outcome_note = note[:2000]
    application.gmail_message_id = outcome.get("message_id") or application.gmail_message_id
    application.gmail_thread_id = outcome.get("thread_id") or application.gmail_thread_id
    application.sent_at = application.sent_at or now
    _move(session, application, A.SENT.value, reason=note or "Gmail confirmed SENT.", actor=actor)
    _note(application, dispatch, completed_at=now.isoformat(), rfc822_sha256=dispatch.rfc822_sha256)
    _audit(session, "email_sent", application.id, dispatch_id=dispatch.id, gmail_message_id=outcome.get("message_id"),
           confirmed_by=confirmed_by, rfc822_sha256=dispatch.rfc822_sha256, note=note[:300] or None,
           withdrawal_requested_too_late=dispatch.withdrawal_requested_at is not None or None)


def _settle_not_sent(session: Session, dispatch: EmailDispatch, application: Application, *, actor: str,
                     note: str) -> None:
    """A dispatch that was handed off is definitively not sent. The packet needs a fresh approval
    (or stays dismissed when it was withdrawn): nothing is resent on an old approval."""
    dispatch.state, dispatch.completed_at, dispatch.outcome_note = "failed", _now(), note[:2000]
    withdrawn = dispatch.withdrawal_requested_at is not None or bool((application.result or {}).get("withdrawn_by_system"))
    if withdrawn:
        target = A.DISMISSED.value
    else:
        target = A.AWAITING_APPROVAL.value
        application.authorized_at = None
        revoke_approvals(session, entity_type="application", entity_id=application.id,
                         reason="A handed-off send was not delivered; re-approve before any retry.", actor=actor)
    if application.status not in {A.SENT.value, A.REPLY_RECEIVED.value}:
        _move(session, application, target, reason=note, actor=actor)
    _note(application, dispatch, error=note[:300], sent=False)
    _audit(session, "email_dispatch_failed_not_sent", application.id, dispatch_id=dispatch.id, confirmed_by=actor,
           note=note[:500], withdrawn=withdrawn or None, fresh_approval_required=not withdrawn or None)


def _mark_uncertain(session: Session, dispatch: EmailDispatch, application: Application, *, actor: str, error: str,
                    evidence: dict[str, Any] | None) -> None:
    """Possibly sent: never retried, never returned to approval automatically."""
    dispatch.state, dispatch.error = "uncertain", error[:2000]
    if application.status not in {A.SENT.value, A.REPLY_RECEIVED.value}:
        _move(session, application, A.SEND_UNCERTAIN.value, reason=error, actor=actor)
    _note(application, dispatch, error=error[:300], sent="unknown", evidence=evidence)
    _audit(session, "email_dispatch_outcome_uncertain", application.id, dispatch_id=dispatch.id, error=error[:500],
           evidence=evidence, actor=actor)


def _late_outcome(session: Session, settings: Settings, dispatch: EmailDispatch, application: Application,
                  outcome: dict[str, Any]) -> None:
    """The provider answered after the dispatch moved on (recovered as uncertain once its lease
    expired, or resolved by the owner). Positive or definitive provider evidence is recorded;
    an unknown result changes nothing."""
    if outcome["outcome"] == "sent" and dispatch.state in {"uncertain", "failed"}:
        for other in session.scalars(select(EmailDispatch).where(
            EmailDispatch.application_id == dispatch.application_id, EmailDispatch.id != dispatch.id,
            EmailDispatch.state.in_(ACTIVE_DISPATCH_STATES),
        )).all():
            if not _provably_not_handed_off(session, settings, other, now=_now()):
                _audit(session, "email_dispatch_late_acceptance_conflict", application.id, dispatch_id=dispatch.id,
                       other_dispatch_id=other.id, other_state=other.state,
                       note="Gmail accepted an earlier attempt while a later one may also have been handed over.")
                return
            other.state, other.completed_at = "aborted", _now()
            other.error = "An earlier attempt of this email was confirmed sent; this one was never handed over."
            _audit(session, "email_dispatch_aborted", application.id, dispatch_id=other.id, reasons=[other.error],
                   provider_called=False)
        _confirm_sent(session, dispatch, application, outcome, actor="gmail", confirmed_by="gmail_api_late",
                      note="Gmail accepted the message after the dispatch had been recovered or resolved.")
        return
    if outcome["outcome"] == "refused" and dispatch.state == "uncertain":
        _settle_not_sent(session, dispatch, application, actor="email_dispatch",
                         note=f"Not sent (provider refused, after recovery): {outcome['error']}")
        return
    _audit(session, "email_dispatch_late_outcome", application.id, dispatch_id=dispatch.id, state=dispatch.state,
           outcome=outcome["outcome"], error=outcome.get("error"))


def release_reservation(auth: DispatchAuthorization, reason: str) -> bool:
    """Abort a dispatch that this process never handed off (an error before the hand-off).
    Returns False (and changes nothing) when there is any evidence it may have been handed over."""
    session = auth.session

    def work() -> bool:
        dispatch = _dispatch(session, auth.dispatch_id)
        application = _application(session, auth.application_id)
        if dispatch is None or application is None or dispatch.reservation_token != auth.token:
            return False
        if not _provably_not_handed_off(session, auth.settings, dispatch, now=_now(),
                                        owner_never_handed_off=not auth.handed_off):
            return False
        dispatch.state, dispatch.completed_at, dispatch.error = "aborted", _now(), reason[:2000]
        if application.status == A.SENDING.value:
            withdrawn = bool((application.result or {}).get("withdrawn_by_system"))
            _move(session, application, A.DISMISSED.value if withdrawn else A.APPROVED.value,
                  reason=f"Dispatch released before the hand-off: {reason}", actor="email_dispatch")
        _note(application, dispatch, released=reason[:300])
        _audit(session, "email_dispatch_aborted", auth.application_id, dispatch_id=dispatch.id, reasons=[reason],
               provider_called=False)
        return True

    return bool(_locked(session, work))


def record_draft_cleanup(session: Session, dispatch_id: int, result: str) -> None:
    """Record what happened to the Gmail preview draft after a send (it is never sent)."""

    def work() -> None:
        dispatch = _dispatch(session, dispatch_id)
        if dispatch is not None:
            dispatch.draft_cleanup = result[:40]
            _audit(session, "gmail_preview_draft_" + result[:40], dispatch.application_id, dispatch_id=dispatch_id)

    _locked(session, work)


# ---------------------------------------------------------------------------- recovery
def _stale(dispatch: EmailDispatch, now: datetime) -> bool:
    lease = _aware(dispatch.lease_expires_at)
    return lease is None or lease < now


def _recover_one(session: Session, settings: Settings, dispatch: EmailDispatch, application: Application, *,
                 now: datetime, actor: str) -> str:
    """Settle one interrupted dispatch (under the write lock). Only a ``reserved`` dispatch with
    no evidence of any kind is released; everything else becomes ``uncertain``."""
    evidence = _evidence(session, settings, dispatch)
    stage = dispatch.state
    if stage == "reserved" and not evidence["handoff_record"] and evidence["marker"] == "absent":
        dispatch.state, dispatch.completed_at = "expired", now
        dispatch.error = "Lease expired while reserved: begin never committed, so no message was fixed or handed over."
        withdrawn = bool((application.result or {}).get("withdrawn_by_system"))
        if application.status == A.SENDING.value:
            _move(session, application, A.DISMISSED.value if withdrawn else A.APPROVED.value,
                  reason=dispatch.error, actor=actor)
        _note(application, dispatch, recovered="expired_not_sent")
        _event(session, dispatch, "recovery", actor=actor, result="expired_not_sent", **evidence)
        _audit(session, "email_dispatch_expired_not_sent", application.id, dispatch_id=dispatch.id,
               provider_called=False, stage=stage)
        return "expired_not_sent"
    if evidence["handoff_record"]:
        error = "The process stopped after the durable hand-off record; the provider may have the message."
    elif evidence["marker"] != "absent":
        error = f"The process stopped with hand-off marker evidence ({evidence['marker']}); the provider may have the message."
    else:
        error = (f"The process stopped while {stage}; without positive evidence the send is treated as possibly "
                 "delivered.")
    _mark_uncertain(session, dispatch, application, actor=actor, error=error, evidence=evidence)
    _event(session, dispatch, "recovery", actor=actor, result="uncertain", **evidence)
    return "uncertain"


def recover_stale_dispatches(
    session: Session, *, now: datetime | None = None, settings: Settings | None = None
) -> dict[str, int]:
    """Recover dispatches whose process stopped (their lease expired). A ``reserved`` dispatch
    with no evidence is released (never handed over); every other one becomes ``uncertain``,
    which is never retried and needs reconciliation or the owner's resolution."""
    current = _aware(now) or _now()
    settings = settings or get_settings()

    def work() -> dict[str, int]:
        counts = {"expired_not_sent": 0, "uncertain": 0}
        rows = session.scalars(
            select(EmailDispatch).where(EmailDispatch.state.in_(("reserved", "dispatching")))
        ).all()
        for dispatch in rows:
            if not _stale(dispatch, current):
                continue
            application = _application(session, dispatch.application_id)
            if application is not None:
                counts[_recover_one(session, settings, dispatch, application, now=current, actor="recovery")] += 1
        return counts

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
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Withdraw a packet, serialized against reservation, begin and the hand-off.

    Returns ``{"prevented": bool, "state": str, "detail": str}``. ``prevented`` is True only when
    the database proves nothing was or can be handed to a provider; it is never claimed once the
    hand-off record exists or the dispatch was interrupted. ``only_if_status`` refuses
    (``refused: True``, nothing changed) unless the packet is, under the lock, in one of those
    states; ``result_update`` is merged into ``result`` in the lock.
    """
    settings = settings or get_settings()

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
        if application.channel not in EMAIL_CHANNELS:
            # Owner-assisted application attempts: a reservation is cancelled; once the form was
            # handed to the owner it may have been submitted, so the packet is left for the owner.
            from job_hunter.application_attempts import withdraw_attempt_locked

            attempt = withdraw_attempt_locked(session, application_id, reason=reason, actor=actor, now=now)
            if attempt is not None and not attempt["prevented"]:
                revoke(application)
                application.authorized_at = None
                _audit(session, "withdrawal_after_handoff", application_id, prevented=False, state=status,
                       attempt_state=attempt["state"], actor=actor, reason=reason[:500])
                return {"prevented": False, "state": status, "detail": attempt["detail"]}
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
        if status == A.SENDING.value and _provably_not_handed_off(session, settings, dispatch, now=now):
            stage = dispatch.state
            dispatch.state, dispatch.completed_at, dispatch.withdrawal_requested_at = "cancelled", now, now
            dispatch.error = f"Cancelled by withdrawal ({stage}, before the hand-off): {reason}"[:2000]
            application.result = {**(application.result or {}), "withdrawn_by_system": True,
                                  "approvals_revoked_at": now.isoformat(), "send_blocked": True}
            application.authorized_at = None
            _move(session, application, A.DISMISSED.value,
                  reason=f"Withdrawn; the {stage} dispatch was cancelled before the provider was called: {reason}",
                  actor=actor)
            _note(application, dispatch, cancelled=True)
            revoke(application)
            _audit(session, "email_dispatch_cancelled", application_id, dispatch_id=dispatch.id, prevented=True,
                   stage=stage, provider_called=False, actor=actor, reason=reason[:500])
            return {"prevented": True, "state": A.DISMISSED.value,
                    "detail": f"The {stage} dispatch was cancelled before it was handed to Gmail; nothing was sent."}
        if dispatch is not None and dispatch.state in {"reserved", "dispatching"} and _stale(dispatch, now):
            _recover_one(session, settings, dispatch, application, now=now, actor=actor)
            status = application.status or ""
        if dispatch is not None and dispatch.state in {"dispatching", "uncertain"}:
            dispatch.withdrawal_requested_at = dispatch.withdrawal_requested_at or now
        revoke(application)
        sent = bool(application.sent_at) or status in {A.SENT.value, A.REPLY_RECEIVED.value} or (
            dispatch is not None and dispatch.state == "dispatched"
        )
        if sent:
            detail = "Already sent; a sent email cannot be recalled. Approvals were revoked so nothing further is sent."
        elif status == A.SENDING.value:
            detail = ("The message may already have been handed to Gmail (the request may be in flight or the "
                      "process may have stopped during it); it may have been sent and cannot be recalled. "
                      "It will never be retried.")
        elif status == A.SEND_UNCERTAIN.value:
            detail = ("The send outcome is unknown; it may have been sent, and if it was delivered it cannot be "
                      "recalled. It will never be retried.")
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


# ----------------------------------------------------------------------- emergency stop
def set_emergency_stop(
    session: Session, enabled: bool, *, actor: str, settings: Settings | None = None
) -> dict[str, Any]:
    """Set the emergency stop under the dispatch write lock.

    Turning it on cancels every dispatch the database proves was never handed to Gmail (the
    packets return to ``APPROVED``), marks interrupted ones ``uncertain``, and reports truthfully
    what could not be stopped: anything with a hand-off record may already be with Gmail.
    """
    settings = settings or get_settings()

    def work() -> dict[str, Any]:
        setting = session.get(AppSetting, "emergency_stop", with_for_update=True, populate_existing=True)
        if setting is None:
            session.add(AppSetting(key="emergency_stop", value={"enabled": enabled}))
        else:
            setting.value = {"enabled": enabled}
        report: dict[str, Any] = {"emergency_stop": enabled, "prevented": [], "not_prevented": []}
        if enabled:
            now = _now()
            for dispatch in session.scalars(
                select(EmailDispatch).where(EmailDispatch.state.in_(("reserved", "dispatching")))
            ).all():
                application = _application(session, dispatch.application_id)
                if application is None:
                    continue
                if _provably_not_handed_off(session, settings, dispatch, now=now):
                    stage = dispatch.state
                    dispatch.state, dispatch.completed_at = "aborted", now
                    dispatch.error = f"Emergency stop before the hand-off ({stage}); the provider was never called."
                    if application.status == A.SENDING.value:
                        _move(session, application, A.APPROVED.value, reason=dispatch.error, actor=actor)
                    _note(application, dispatch, aborted_reasons=[dispatch.error])
                    _audit(session, "email_dispatch_aborted", application.id, dispatch_id=dispatch.id,
                           stage=stage, reasons=[dispatch.error], provider_called=False, actor=actor)
                    report["prevented"].append(application.id)
                else:
                    if _stale(dispatch, now):
                        _recover_one(session, settings, dispatch, application, now=now, actor=actor)
                    report["not_prevented"].append(application.id)
            for dispatch in session.scalars(select(EmailDispatch).where(EmailDispatch.state == "uncertain")).all():
                if dispatch.application_id not in report["not_prevented"]:
                    report["not_prevented"].append(dispatch.application_id)
            from job_hunter.application_attempts import stop_attempts_locked

            stopped, handed_off = stop_attempts_locked(session, actor=actor, now=now)
            report["prevented"].extend(stopped)
            report["not_prevented"].extend(item for item in handed_off if item not in report["not_prevented"])
        session.add(AuditEvent(event_type="emergency_stop_changed", entity_type="setting", entity_id="emergency_stop",
                               details={"enabled": enabled, "actor": actor, "prevented": report["prevented"],
                                        "not_prevented": report["not_prevented"]}))
        return report

    report = _locked(session, work)
    report["detail"] = (
        "Emergency stop is on. Dispatches never handed to Gmail and application attempts never handed to "
        "you were cancelled; anything listed under not_prevented may already be with Gmail or submitted on "
        "an employer form (or has an unknown outcome) and cannot be recalled."
        if enabled else "Emergency stop is off."
    )
    return report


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
        dispatch = _dispatch(session, dispatch_id)
        application = _application(session, application_id)
        if dispatch is None or application is None or dispatch.state != "uncertain":
            return {"resolved": False, "state": dispatch.state if dispatch else "missing"}
        _event(session, dispatch, "resolution", actor=actor, outcome=outcome, note=note[:500],
               provider_message_id=message_id)
        if outcome == "sent":
            _confirm_sent(session, dispatch, application, {"message_id": message_id, "thread_id": thread_id},
                          actor=actor, confirmed_by=actor, note=f"Send confirmed: {note}")
        else:
            # "Not sent" needs a fresh approval before anything is sent again.
            _settle_not_sent(session, dispatch, application, actor=actor, note=f"Not sent: {note}")
        _note(application, dispatch, resolved=outcome, resolved_by=actor)
        return {"resolved": True, "outcome": outcome, "state": application.status, "token": dispatch.reservation_token}

    result = _locked(session, work)
    token = result.pop("token", "")
    if result.get("resolved") and token:
        _remove_marker(get_settings(), token)
    return result


def reconcile_uncertain_dispatch(session: Session, application_id: int, client: Any) -> dict[str, Any]:
    """Resolve ``SEND_UNCERTAIN`` from Gmail itself (read-only): a message in Sent mail carrying
    this dispatch's unique ``Message-ID`` proves it was sent. Absence never proves anything (the
    search index lags), so anything else stays uncertain for the user to resolve."""
    dispatch = _uncertain_dispatch(session, application_id)
    if dispatch is None:
        return {"resolved": False, "state": "no_uncertain_dispatch"}
    found = client.find_sent_message(dispatch.rfc822_message_id) if dispatch.rfc822_message_id else None
    if found and "SENT" in (found.get("label_ids") or []):
        return _settle_uncertain(session, application_id, dispatch.id, "sent", actor="gmail_reconcile",
                                 note="Gmail's Sent mail holds the message with this dispatch's Message-ID.",
                                 message_id=str(found.get("message_id") or ""),
                                 thread_id=str(found.get("thread_id") or ""))
    session.add(AuditEvent(event_type="email_dispatch_reconcile_inconclusive", entity_type="application",
                           entity_id=str(application_id), details={"dispatch_id": dispatch.id}))
    session.commit()
    return {"resolved": False, "state": A.SEND_UNCERTAIN.value,
            "detail": "Gmail could not confirm it was sent; check the Sent folder and resolve it yourself."}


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
