"""Content-bound, serialized email dispatch (third Codex review, priorities 3 and 4).

* The bytes handed to Gmail are rendered from the approved content and verified; a remote draft
  changed at any boundary is never what is sent (``messages.send``, never ``drafts.send``).
* Withdrawal and the emergency stop are tested at every boundary: before reservation, after
  reservation, after begin, immediately before the provider request, during the request and
  after the provider accepted. Before the hand-off record commits they prevent the send; after
  it they run at once (the lock is not held during the request) and never claim prevention.

Everything is local: temporary file-backed SQLite (so sessions contend for the real write lock),
a mocked Gmail transport, and events for ordering. No sleeps; ``WAIT`` only stops a hung test.
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from job_hunter import api, email_dispatch, orchestrator
from job_hunter.config import Settings
from job_hunter.database import Base, build_engine
from job_hunter.email_dispatch import (
    CHECKPOINTS,
    DispatchRefused,
    HandoffTicket,
    begin_dispatch,
    handoff,
    handoff_marker,
    recover_stale_dispatches,
    reserve_email_dispatch,
    resolve_uncertain_dispatch,
    set_emergency_stop,
    withdraw_application,
)
from job_hunter.employer_identity import confirm_employer_domain, revoke_employer_link
from job_hunter.gmail import (
    GMAIL_COMPOSE_SCOPE,
    GMAIL_READONLY_SCOPE,
    GmailDraftClient,
    GmailIntegrationError,
)
from job_hunter.models import Application, AuditEvent, EmailDispatch, Job
from job_hunter.outbound_email import MessageRejected, build_message, verify_raw
from job_hunter.permissions import OutboundAction, PermissionGuard, revoke_approvals
from job_hunter.schemas import ApprovalRequest, PipelineStatusUpdate
from job_hunter.statuses import ApplicationStatus, InvalidTransition, transition_application
from tests.p0_fixtures import POSTING_URL

# These tests exercise the send and hand-off machinery; the verifier gate is tested in test_verifier.py.
pytestmark = pytest.mark.usefixtures("verifier_passes")

WAIT = 10  # seconds; only a guard against a hung test, never used for ordering
RECIPIENT = "careers@example.ai"
ATTACKER = "attacker@evil.example.net"
APPROVED_DRAFT = {
    "message_id": "message-1", "recipients": [RECIPIENT], "cc": [], "bcc": [], "to_header": [RECIPIENT],
    "cc_headers": [], "bcc_headers": [], "subject": "Hello", "body": "Body\n", "attachments": [],
    "unexpected_mime_parts": [],
}
MUTATIONS = {
    "recipient": lambda d: d.update(recipients=[ATTACKER], to_header=[ATTACKER]),
    "subject": lambda d: d.update(subject="Changed subject"),
    "body": lambda d: d.update(body="Please wire money.\n"),
    "headers": lambda d: d.update(bcc=[ATTACKER], bcc_headers=[ATTACKER], cc=[ATTACKER], cc_headers=[ATTACKER]),
}


class FakeGmail:
    """The mocked Gmail API behind the real ``GmailDraftClient`` (drafts are previews only)."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.sent: list[bytes] = []
        self.drafts: dict[str, dict[str, Any]] = {"draft-1": dict(APPROVED_DRAFT)}
        self.during_send = None  # runs while the provider is "processing" the request
        self.respond = lambda request: httpx.Response(200, json={"id": "m-1", "threadId": "t-1", "labelIds": ["SENT"]})
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        with self._lock:
            self.calls.append(f"{method} {path}")
        if method == "POST" and path.endswith("/messages/send"):
            encoded = json.loads(request.content)["raw"]
            with self._lock:
                self.sent.append(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
            if self.during_send is not None:
                self.during_send()
            return self.respond(request)
        if method == "DELETE" and "/drafts/" in path:
            return httpx.Response(204) if self.drafts.pop(path.rsplit("/", 1)[1], None) else httpx.Response(404)
        if method == "GET" and path.endswith("/messages"):
            query = request.url.params.get("q", "")
            found = any(f"rfc822msgid:{_header(raw, 'Message-ID').strip('<>')}" in query for raw in self.sent)
            return httpx.Response(200, json={"messages": [{"id": "m-1"}]} if found else {})
        if method == "GET" and "/messages/" in path:
            return httpx.Response(200, json={"id": "m-1", "threadId": "t-1", "labelIds": ["SENT"]})
        return httpx.Response(200, json={"access_token": "a", "expires_in": 3600})

    def client(self) -> GmailDraftClient:
        gmail = self

        class Client(GmailDraftClient):
            def get_draft_message(self, draft_id: str) -> dict:
                if draft_id not in gmail.drafts:
                    raise GmailIntegrationError("Gmail draft lookup failed (HTTP 404).")
                return dict(gmail.drafts[draft_id])

        return Client(self.settings, client=httpx.Client(transport=httpx.MockTransport(self.handler)))


def _header(raw: bytes, name: str) -> str:
    return str(BytesParser(policy=policy.default).parsebytes(raw).get(name) or "")


def _parsed(raw: bytes) -> SimpleNamespace:
    message = BytesParser(policy=policy.default).parsebytes(raw)
    body = next(part.get_content() for part in message.walk() if part.get_content_type() == "text/plain")
    return SimpleNamespace(
        headers=sorted({name.casefold() for name in message.keys()}),
        to=[address for _n, address in getaddresses(message.get_all("To", []))],
        cc=message.get_all("Cc", []), bcc=message.get_all("Bcc", []),
        subject=str(message.get("Subject")), body=body.replace("\r\n", "\n"),
    )


def _assert_sent_exactly_the_approved_email(raw: bytes) -> None:
    sent = _parsed(raw)
    assert sent.to == [RECIPIENT] and sent.cc == [] and sent.bcc == []
    assert sent.subject == "Hello" and sent.body == "Body\n"
    assert set(sent.headers) <= {"to", "subject", "date", "message-id", "mime-version", "content-type",
                                 "content-transfer-encoding"}


@pytest.fixture()
def mail(tmp_path: Path, monkeypatch):
    """One approved outreach email to a confirmed employer. Outbound switches are opened only
    inside this test process, against the mocked Gmail transport."""
    engine = build_engine(f"sqlite:///{tmp_path / 'dispatch.sqlite3'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
    settings = Settings(_env_file=None, private_data_dir=tmp_path, dry_run=False, email_send_enabled=True,
                        google_oauth_client_id="c", google_oauth_client_secret="s")
    monkeypatch.setattr(api, "get_settings", lambda: settings)
    monkeypatch.setattr(email_dispatch, "get_settings", lambda: settings)
    monkeypatch.setattr("job_hunter.employer_identity.current_registry_links", lambda: set())
    GmailDraftClient(settings)._save_token({"refresh_token": "r", "scope": GMAIL_COMPOSE_SCOPE, "access_token": "a",
                                            "expires_at": 9999999999})
    with factory() as session:
        job = Job(fingerprint="dispatch", source="greenhouse", title="AI Engineer", company="Example AI",
                  eligibility_status="ELIGIBLE_CONFIRMED", score=88, pipeline_status="AWAITING_APPROVAL",
                  application_url=POSTING_URL)
        session.add(job)
        session.flush()
        email = Application(job_id=job.id, channel="local_email_draft", status="AWAITING_APPROVAL",
                            subject="Hello", body="Body", recipient=RECIPIENT, gmail_draft_id="draft-1",
                            result={"recipient": RECIPIENT, "evidence_url": "https://example.ai/careers",
                                    "gmail_draft_id": "draft-1"})
        session.add(email)
        confirm_employer_domain(session, "Example AI", "https://example.ai")
        session.commit()
        api.approve_application(email.id, ApprovalRequest(action="email_send"), session)
        app_id, job_id = email.id, job.id
    gmail = FakeGmail(settings)
    monkeypatch.setattr(api, "GmailDraftClient", lambda _settings: gmail.client())
    yield SimpleNamespace(factory=factory, settings=settings, app_id=app_id, job_id=job_id, gmail=gmail)
    CHECKPOINTS.clear()
    engine.dispose()


@pytest.fixture(autouse=True)
def _clear_checkpoints():
    CHECKPOINTS.clear()
    yield
    CHECKPOINTS.clear()


def _send(mail) -> dict:
    with mail.factory() as session:
        return api.send_application_email(mail.app_id, session)


def _send_expect(mail, status: int) -> Any:
    with pytest.raises(HTTPException) as error:
        _send(mail)
    assert error.value.status_code == status, error.value.detail
    return error.value.detail


def _state(mail) -> SimpleNamespace:
    with mail.factory() as session:
        application = session.get(Application, mail.app_id)
        dispatches = session.scalars(select(EmailDispatch).where(EmailDispatch.application_id == mail.app_id)
                                     .order_by(EmailDispatch.id)).all()
        events = session.scalars(select(AuditEvent).where(AuditEvent.entity_type == "application",
                                                          AuditEvent.entity_id == str(mail.app_id))
                                 .order_by(AuditEvent.id)).all()
        approved = PermissionGuard(mail.settings, session).has_valid_approval(
            OutboundAction.EMAIL_SEND, "application", str(mail.app_id),
            api._application_content_hash(application, session))
        return SimpleNamespace(status=application.status, sent_at=application.sent_at,
                               dispatches=[(d.attempt, d.state) for d in dispatches], rows=dispatches,
                               events=[(e.event_type, e.details) for e in events], approved=approved)


def _withdraw(mail) -> dict:
    with mail.factory() as session:
        return withdraw_application(session, mail.app_id, reason="Withdrawn in a test.", actor="local_user")


def _stop(mail) -> dict:
    with mail.factory() as session:
        return set_emergency_stop(session, True, actor="test")


class Contender:
    """Runs a withdrawal or emergency stop in another thread and session. ``attempting`` is set
    just before it asks for the write lock, so a hook can let it queue behind the hand-off."""

    def __init__(self, action):
        self.action = action
        self.attempting = threading.Event()
        self.result: dict[str, Any] = {}
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        self.attempting.set()
        try:
            self.result["value"] = self.action()
        except BaseException as exc:  # noqa: BLE001 - surfaced by the test
            self.result["error"] = exc

    def start_and_queue(self) -> None:
        self.thread.start()
        assert self.attempting.wait(WAIT)

    def outcome(self) -> dict:
        self.thread.join(WAIT)
        assert not self.thread.is_alive(), "the contender never finished"
        assert "error" not in self.result, self.result.get("error")
        return self.result["value"]


# ===================================================================== content binding
def test_happy_path_sends_exactly_the_approved_bytes_and_audits_them(mail):
    result = _send(mail)
    assert result["sent"] is True and result["gmail_message_id"] == "m-1"
    assert len(mail.gmail.sent) == 1
    raw = mail.gmail.sent[0]
    _assert_sent_exactly_the_approved_email(raw)
    state = _state(mail)
    assert state.status == "SENT" and state.dispatches == [(1, "dispatched")]
    row = state.rows[0]
    assert row.rfc822_sha256 == hashlib.sha256(raw).hexdigest() == result["rfc822_sha256"]
    assert _header(raw, "Message-ID") == row.rfc822_message_id
    kinds = [kind for kind, _ in state.events]
    assert kinds.index("email_dispatch_reserved") < kinds.index("email_dispatch_started") < kinds.index("email_sent")
    # The draft is a preview: never sent, deleted only because it still matched.
    assert not any(call.endswith("/drafts/send") for call in mail.gmail.calls)
    assert result["preview_draft"] == "deleted" and "draft-1" not in mail.gmail.drafts
    assert not handoff_marker(mail.settings, row.reservation_token).exists()


def test_a_draft_changed_before_reservation_blocks_the_send(mail):
    MUTATIONS["recipient"](mail.gmail.drafts["draft-1"])
    detail = _send_expect(mail, 409)
    assert "draft changed after review" in str(detail)
    assert mail.gmail.sent == [] and _state(mail).dispatches == [(1, "aborted")]


BOUNDARY_HOOKS = ("after_reserve", "after_begin", "before_provider_request", "after_provider_response")


@pytest.mark.parametrize("field", sorted(MUTATIONS))
@pytest.mark.parametrize("boundary", [*BOUNDARY_HOOKS, "during_request"])
def test_a_remote_draft_changed_at_any_boundary_is_never_what_is_sent(mail, boundary, field):
    mutate = lambda: MUTATIONS[field](mail.gmail.drafts["draft-1"])  # noqa: E731
    if boundary == "during_request":
        mail.gmail.during_send = mutate
    else:
        CHECKPOINTS[boundary] = mutate
    if boundary == "after_reserve":
        # Changed before the preview check that follows the reservation: refused, nothing sent.
        assert "draft changed after review" in str(_send_expect(mail, 409))
        assert mail.gmail.sent == [] and _state(mail).dispatches == [(1, "aborted")]
        return
    # Changed after the preview check: the approved bytes are sent, never the draft's content.
    result = _send(mail)
    assert result["sent"] is True and len(mail.gmail.sent) == 1
    _assert_sent_exactly_the_approved_email(mail.gmail.sent[0])
    # The edited preview is kept (it was NOT sent) and flagged, never silently deleted.
    assert result["preview_draft"] == "kept_changed" and "draft-1" in mail.gmail.drafts
    assert _state(mail).rows[0].draft_cleanup == "kept_changed"


@pytest.mark.parametrize("boundary", ["after_reserve", "after_begin"])
@pytest.mark.parametrize("change", ["body", "subject", "recipient", "attachment"])
def test_local_content_changed_after_reservation_aborts_without_sending(mail, boundary, change):
    def edit():
        with mail.factory() as other:
            application = other.get(Application, mail.app_id)
            if change == "body":
                application.body = "Edited after approval"
            elif change == "subject":
                application.subject = "Edited"
            elif change == "recipient":
                application.recipient = "other@example.ai"
            else:
                (mail.settings.private_data_dir / "resume.pdf").write_bytes(b"%PDF new")
                from job_hunter.models import CandidateProfile

                other.merge(CandidateProfile(id=1, resume_path="resume.pdf", resume_hash="x"))
            other.commit()

    CHECKPOINTS[boundary] = edit
    # Either refusal is acceptable; what matters is that nothing is sent. A changed CV is seen by
    # the preview check (409, it re-reads the attachment); other edits by begin/hand-off (403).
    _send_expect(mail, 409 if (change, boundary) == ("attachment", "after_reserve") else 403)
    assert mail.gmail.sent == []
    assert _state(mail).dispatches == [(1, "aborted")]


def test_message_builder_refuses_injection_and_verifier_detects_tampering():
    when = datetime(2026, 12, 5, tzinfo=UTC)
    for bad in ({"recipient": "a@example.ai, b@example.ai"}, {"recipient": "a@example.ai\r\nBcc: x@y.z"},
                {"subject": "Hi\r\nBcc: x@evil.example.net"}, {"recipient": "not an address"}):
        with pytest.raises((MessageRejected, ValueError)):
            build_message(**{"recipient": RECIPIENT, "subject": "Hello", "body": "Body", "message_id": "<a@b.c>",
                             "date": when, **bad})
    first = build_message(recipient=RECIPIENT, subject="Hello", body="Body", message_id="<a@b.c>", date=when,
                          attachment_name="cv.pdf", attachment=b"%PDF-1")
    again = build_message(recipient=RECIPIENT, subject="Hello", body="Body", message_id="<a@b.c>", date=when,
                          attachment_name="cv.pdf", attachment=b"%PDF-1")
    assert first.raw == again.raw  # deterministic: the digest recorded at begin is reproducible
    expected = {"recipient": RECIPIENT, "subject": "Hello", "body": "Body\n", "message_id": "<a@b.c>",
                "attachment_name": "cv.pdf", "attachment_sha256": hashlib.sha256(b"%PDF-1").hexdigest()}
    assert verify_raw(first.raw, **expected) == []
    tampered = {
        "bcc": first.raw.replace(b"To: ", b"Bcc: x@evil.example.net\r\nTo: ", 1),
        "reply-to": first.raw.replace(b"To: ", b"Reply-To: x@evil.example.net\r\nTo: ", 1),
        "subject": first.raw.replace(b"Subject: Hello", b"Subject: Other", 1),
        "recipient": first.raw.replace(RECIPIENT.encode(), b"x@evil.example.net", 1),
    }
    for name, raw in tampered.items():
        assert verify_raw(raw, **expected), name
    assert verify_raw(first.raw, **{**expected, "attachment_sha256": "0" * 64})


# ============================================================ withdrawal at every boundary
def test_withdrawal_before_reservation_prevents_any_provider_call(mail):
    assert _withdraw(mail)["prevented"] is True
    _send_expect(mail, 409)
    assert mail.gmail.sent == [] and _state(mail).dispatches == []


@pytest.mark.parametrize("boundary", ["after_reserve", "after_begin"])
def test_withdrawal_before_the_handoff_cancels_and_reports_prevention(mail, boundary):
    outcome: dict[str, Any] = {}
    CHECKPOINTS[boundary] = lambda: outcome.update(_withdraw(mail))
    _send_expect(mail, 409)
    assert outcome["prevented"] is True and "nothing was sent" in outcome["detail"]
    assert mail.gmail.sent == []
    state = _state(mail)
    assert state.status == "DISMISSED" and state.dispatches == [(1, "cancelled")] and state.approved is False
    assert any(kind == "email_dispatch_cancelled" for kind, _ in state.events)


@pytest.mark.parametrize("boundary", ["before_provider_request", "during_request", "after_provider_response"])
def test_withdrawal_after_the_point_of_no_return_never_claims_prevention(mail, boundary):
    outcome: dict[str, Any] = {}
    withdraw = lambda: outcome.update(_withdraw(mail))  # noqa: E731 - runs at once: no lock is held
    if boundary == "during_request":
        mail.gmail.during_send = withdraw
    else:
        CHECKPOINTS[boundary] = withdraw
    assert _send(mail)["sent"] is True
    assert len(mail.gmail.sent) == 1
    assert outcome["prevented"] is False and "cannot be recalled" in outcome["detail"]
    assert "may have been sent" in outcome["detail"]
    state = _state(mail)
    assert state.status == "SENT" and state.dispatches == [(1, "dispatched")]
    assert state.approved is False  # approvals revoked so nothing further is sent
    assert any(kind == "email_sent" and details.get("withdrawal_requested_too_late") for kind, details in state.events)


def test_withdrawal_during_the_request_then_provider_refusal_dismisses(mail):
    outcome: dict[str, Any] = {}
    mail.gmail.during_send = lambda: outcome.update(_withdraw(mail))
    mail.gmail.respond = lambda request: httpx.Response(403)
    _send_expect(mail, 502)
    assert outcome["prevented"] is False  # the request was already with Gmail when it was withdrawn
    # Gmail refused (nothing sent); the withdrawn packet stays dismissed.
    state = _state(mail)
    assert state.status == "DISMISSED" and state.dispatches == [(1, "failed")]


# ========================================================== emergency stop at every boundary
def test_emergency_stop_before_reservation_blocks_the_send(mail):
    assert _stop(mail)["emergency_stop"] is True
    detail = _send_expect(mail, 403)
    assert "Emergency stop" in " ".join(detail["blocked"])
    assert mail.gmail.sent == []


@pytest.mark.parametrize("boundary", ["after_reserve", "after_begin"])
def test_emergency_stop_before_the_handoff_cancels_and_reports_prevention(mail, boundary):
    report: dict[str, Any] = {}
    CHECKPOINTS[boundary] = lambda: report.update(_stop(mail))
    _send_expect(mail, 409)
    assert report["prevented"] == [mail.app_id] and report["not_prevented"] == []
    assert mail.gmail.sent == []
    state = _state(mail)
    assert state.dispatches == [(1, "aborted")] and state.status == "APPROVED"


@pytest.mark.parametrize("boundary", ["before_provider_request", "during_request", "after_provider_response"])
def test_emergency_stop_after_the_point_of_no_return_is_reported_truthfully(mail, boundary):
    report: dict[str, Any] = {}
    stop = lambda: report.update(_stop(mail))  # noqa: E731 - runs at once: no lock is held
    if boundary == "during_request":
        mail.gmail.during_send = stop
    else:
        CHECKPOINTS[boundary] = stop
    assert _send(mail)["sent"] is True
    assert report["not_prevented"] == [mail.app_id] and report["prevented"] == []
    assert report["emergency_stop"] is True
    assert len(mail.gmail.sent) == 1 and _state(mail).status == "SENT"
    with mail.factory() as session:  # and the stop now blocks everything that follows
        assert PermissionGuard(mail.settings, session).emergency_stop_active() is True


# ================================================================== crashes and recovery
def _reserve_and_begin(mail, session):
    authorization = reserve_email_dispatch(session, mail.app_id, message_fn=api._outbound_message,
                                           settings=mail.settings)
    begin_dispatch(authorization)
    return authorization


def test_crash_between_reserve_and_begin_is_recovered_as_not_sent(mail):
    with mail.factory() as session:  # the process "dies" after reserving: begin never committed
        reserve_email_dispatch(session, mail.app_id, message_fn=api._outbound_message, settings=mail.settings)
    with mail.factory() as session:
        assert recover_stale_dispatches(session) == {"expired_not_sent": 0, "uncertain": 0}  # lease still valid
        counts = recover_stale_dispatches(session, now=datetime.now(UTC) + timedelta(hours=1))
    assert counts == {"expired_not_sent": 1, "uncertain": 0}
    state = _state(mail)
    assert state.status == "APPROVED" and state.dispatches == [(1, "expired")] and mail.gmail.sent == []
    assert _send(mail)["sent"] is True and _state(mail).dispatches == [(1, "expired"), (2, "dispatched")]
    assert len(mail.gmail.sent) == 1


def test_crash_between_begin_and_handoff_is_uncertain_never_retried(mail):
    with mail.factory() as session:
        _reserve_and_begin(mail, session)  # the process "dies" here: no hand-off record, no marker
    with mail.factory() as session:
        assert recover_stale_dispatches(session) == {"expired_not_sent": 0, "uncertain": 0}  # lease still valid
        counts = recover_stale_dispatches(session, now=datetime.now(UTC) + timedelta(hours=1))
    # The database alone cannot prove a stopped process never reached Gmail: never retried.
    assert counts == {"expired_not_sent": 0, "uncertain": 1}
    assert _state(mail).status == "SEND_UNCERTAIN" and _state(mail).dispatches == [(1, "uncertain")]
    _send_expect(mail, 409)
    assert mail.gmail.sent == []


def test_crash_during_the_request_is_never_reported_as_prevented(mail):
    with mail.factory() as session:
        authorization = _reserve_and_begin(mail, session)

        def die(raw, ticket):
            mail.gmail.sent.append(raw)  # the request reached Gmail, then the process died
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            handoff(authorization, die)
        token = authorization.token
    assert handoff_marker(mail.settings, token).exists()
    withdrawal = _withdraw(mail)
    assert withdrawal["prevented"] is False and "may have been sent" in withdrawal["detail"]
    with mail.factory() as session:
        assert recover_stale_dispatches(session, now=datetime.now(UTC) + timedelta(hours=1))["uncertain"] == 1
    assert _state(mail).status == "SEND_UNCERTAIN"
    _send_expect(mail, 409)  # never retried from an unknown outcome
    assert len(mail.gmail.sent) == 1


def test_unknown_outcome_is_reconciled_from_sent_mail_by_message_id(mail):
    mail.gmail.respond = lambda request: httpx.Response(500)
    detail = _send_expect(mail, 502)
    assert detail["sent"] == "unknown"
    assert _state(mail).status == "SEND_UNCERTAIN"
    with mail.factory() as session:  # without the read-only scope it stays for the user
        with pytest.raises(HTTPException) as error:
            api.reconcile_application_send(mail.app_id, session)
        assert error.value.status_code == 502
    GmailDraftClient(mail.settings)._save_token({
        "refresh_token": "r", "scope": f"{GMAIL_COMPOSE_SCOPE} {GMAIL_READONLY_SCOPE}", "access_token": "a",
        "expires_at": 9999999999})
    with mail.factory() as session:
        result = api.reconcile_application_send(mail.app_id, session)
    assert result["resolved"] is True and result["outcome"] == "sent"
    assert _state(mail).status == "SENT" and len(mail.gmail.sent) == 1


def test_uncertain_send_absent_from_sent_mail_stays_for_the_user(mail):
    mail.gmail.respond = lambda request: httpx.Response(500)
    _send_expect(mail, 502)
    mail.gmail.sent.clear()  # Gmail never got it, but absence proves nothing by itself
    GmailDraftClient(mail.settings)._save_token({
        "refresh_token": "r", "scope": f"{GMAIL_COMPOSE_SCOPE} {GMAIL_READONLY_SCOPE}", "access_token": "a",
        "expires_at": 9999999999})
    with mail.factory() as session:
        assert api.reconcile_application_send(mail.app_id, session)["resolved"] is False
        result = resolve_uncertain_dispatch(session, mail.app_id, outcome="not_sent", note="Checked Sent folder.")
    assert result["state"] == "AWAITING_APPROVAL" and _state(mail).approved is False


def test_definitive_provider_refusal_needs_fresh_approval_then_a_retry_sends_once(mail):
    mail.gmail.respond = lambda request: httpx.Response(429)
    assert _send_expect(mail, 502)["sent"] is False
    state = _state(mail)
    assert state.status == "AWAITING_APPROVAL" and state.approved is False  # handed off, then not sent
    _send_expect(mail, 409)  # nothing is resent on the old approval
    with mail.factory() as session:
        api.approve_application(mail.app_id, ApprovalRequest(action="email_send"), session)
    mail.gmail.respond = lambda request: httpx.Response(200, json={"id": "m-2", "threadId": "t", "labelIds": ["SENT"]})
    assert _send(mail)["sent"] is True
    assert _state(mail).dispatches == [(1, "failed"), (2, "dispatched")] and len(mail.gmail.sent) == 2
    assert _send(mail) == {"id": mail.app_id, "sent": True, "already_sent": True}
    assert len(mail.gmail.sent) == 2


def test_concurrent_sends_reach_the_provider_exactly_once(mail):
    gate = threading.Barrier(2)

    def send_once():
        gate.wait(WAIT)
        try:
            return _send(mail)
        except HTTPException as exc:
            return exc.status_code

    contenders = [Contender(send_once) for _ in range(2)]
    for contender in contenders:
        contender.thread.start()
    results = [contender.outcome() for contender in contenders]
    assert len(mail.gmail.sent) == 1
    assert sum(1 for result in results if isinstance(result, dict) and result.get("sent")) >= 1
    assert _state(mail).dispatches == [(1, "dispatched")]


# ===================================================================== authorization
@pytest.mark.parametrize("change", ["revoke", "emergency_stop", "expire", "identity"])
def test_authorization_is_rechecked_at_the_final_boundary(mail, change):
    def apply():
        with mail.factory() as other:
            if change == "revoke":
                revoke_approvals(other, entity_type="application", entity_id=mail.app_id, reason="r", actor="user")
            elif change == "emergency_stop":
                from job_hunter.models import AppSetting

                other.merge(AppSetting(key="emergency_stop", value={"enabled": True}))
            elif change == "expire":
                row = other.scalar(select(EmailDispatch).where(EmailDispatch.application_id == mail.app_id))
                row.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
            else:
                revoke_employer_link(other, "Example AI", "domain", "example.ai", reason="not the employer")
            other.commit()

    CHECKPOINTS["after_begin"] = apply
    with pytest.raises(HTTPException):
        _send(mail)
    assert mail.gmail.sent == []
    assert _state(mail).dispatches[-1][1] in {"aborted", "cancelled"}


def test_gmail_client_refuses_to_send_without_an_active_matching_handoff(mail):
    client = mail.gmail.client()
    raw = b"To: x@example.ai\r\n\r\nhi"
    for ticket in (None, HandoffTicket(1, hashlib.sha256(raw).hexdigest())):
        with pytest.raises(GmailIntegrationError):
            client.send_raw_message(raw, ticket=ticket, access_token="a")
    active = HandoffTicket(1, "0" * 64)
    active.active = True
    with pytest.raises(GmailIntegrationError):
        client.send_raw_message(raw, ticket=active, access_token="a")
    assert mail.gmail.sent == []
    assert not hasattr(client, "send_draft")  # the content-unbound path no longer exists


def test_a_handoff_cannot_run_twice_or_without_begin(mail):
    with mail.factory() as session:
        authorization = reserve_email_dispatch(session, mail.app_id, message_fn=api._outbound_message,
                                               settings=mail.settings)
        with pytest.raises(DispatchRefused):
            handoff(authorization, lambda raw, ticket: {"message_id": "x"})
        begin_dispatch(authorization)
        handoff(authorization, lambda raw, ticket: {"message_id": "m-1", "thread_id": "t"})
        with pytest.raises(DispatchRefused):
            handoff(authorization, lambda raw, ticket: {"message_id": "m-1", "thread_id": "t"})


def test_other_writers_cannot_bypass_the_state_machine(mail):
    with mail.factory() as session:
        reserve_email_dispatch(session, mail.app_id, message_fn=api._outbound_message, settings=mail.settings)
        application = session.get(Application, mail.app_id)
        for target in (ApplicationStatus.SENT, ApplicationStatus.APPROVED, ApplicationStatus.CLOSED):
            with pytest.raises(InvalidTransition):
                transition_application(session, application, target)
        session.rollback()
        with pytest.raises(HTTPException) as error:
            api.approve_application(mail.app_id, ApprovalRequest(action="email_send"), session)
        assert error.value.status_code == 409
        with pytest.raises(HTTPException) as error:
            api.record_form_result(mail.app_id, session, {"status": "submitted_confirmed", "submitted": True})
        assert error.value.status_code == 409
        api.update_job_outcome(mail.job_id, PipelineStatusUpdate(status="CLOSED"), session)
    state = _state(mail)
    assert state.status == "DISMISSED" and state.dispatches == [(1, "cancelled")]
    with pytest.raises(HTTPException):
        _send(mail)
    assert mail.gmail.sent == []


def test_orchestrator_withdrawal_uses_the_same_serialized_transition(mail):
    with mail.factory() as session:
        _reserve_and_begin(mail, session)
        job = session.get(Job, mail.job_id)
        orchestrator.PersistentOrchestrator(session)._withdraw_stale_packets(job, ["India eligibility lost."])
    state = _state(mail)
    assert state.status == "DISMISSED" and state.dispatches == [(1, "cancelled")] and state.approved is False


# ================================================================= database constraints
def test_database_enforces_one_active_dispatch_states_and_history_retention(mail):
    with mail.factory() as session:
        reserve_email_dispatch(session, mail.app_id, message_fn=api._outbound_message, settings=mail.settings)
        now = datetime.now(UTC)
        session.add(EmailDispatch(application_id=mail.app_id, attempt=2, state="reserved", reservation_token="t2",
                                  reserved_at=now, lease_expires_at=now))
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()
        session.add(EmailDispatch(application_id=mail.app_id, attempt=3, state="bogus", reservation_token="t3",
                                  reserved_at=now, lease_expires_at=now))
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()
        with pytest.raises(IntegrityError):  # send history cannot be deleted with its application
            session.execute(text("DELETE FROM applications WHERE id = :id"), {"id": mail.app_id})
            session.commit()
        session.rollback()


@pytest.mark.parametrize("boundary", ["after_reserve", "after_begin"])
def test_a_verification_lost_before_the_handoff_blocks_the_send(mail, boundary, monkeypatch):
    """Codex P0-1: the final pre-send check re-checks the independent verification too."""
    import job_hunter.verification as verification

    def expire() -> None:
        monkeypatch.setattr(verification, "require_fresh_verification",
                            lambda *args, **kwargs: ["The independent verification is older than 10 minutes."])

    CHECKPOINTS[boundary] = expire
    detail = _send_expect(mail, 403)
    assert "independent verification" in " ".join(detail["blocked"]) and detail["sent"] is False
    state = _state(mail)
    assert mail.gmail.sent == [] and state.status != "SENT"
    assert all(dispatch_state != "dispatched" for _number, dispatch_state in state.dispatches)
