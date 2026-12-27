"""Hand-off evidence and non-retryable uncertainty (Codex review of 08fc5e6, finding 1).

Codex reproduced a double send on 08fc5e6:

1. the provider accepts the message;
2. the hand-off marker file is deleted;
3. the process crashes;
4. recovery concludes "not sent" and returns the packet to APPROVED;
5. a second send is accepted.

The database is now authoritative. A ``handoff`` row in the append-only
``email_dispatch_events`` table is committed before the provider is called. Marker files are
supplementary evidence: their absence proves nothing. Every interrupted dispatch except a
``reserved`` one with no evidence at all becomes ``SEND_UNCERTAIN``, which is never retried and
needs Gmail evidence or the owner's resolution. Any "not sent" decision then needs a fresh
approval.

Everything is local: a temporary file-backed SQLite database, a mocked Gmail transport and
deterministic hooks. There are no sleeps.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from job_hunter import api, email_dispatch, orchestrator
from job_hunter.email_dispatch import (
    CHECKPOINTS,
    DispatchRefused,
    handoff,
    handoff_marker,
    recover_stale_dispatches,
    release_reservation,
    reserve_email_dispatch,
    resolve_uncertain_dispatch,
    set_emergency_stop,
)
from job_hunter.employer_identity import revoke_employer_link
from job_hunter.gmail import GMAIL_COMPOSE_SCOPE, GMAIL_READONLY_SCOPE, GmailDraftClient
from job_hunter.models import Application, EmailDispatch, EmailDispatchEvent, Job
from job_hunter.schemas import ApplicationReviewRequest, ApprovalRequest, PipelineStatusUpdate
from job_hunter.statuses import ApplicationStatus, InvalidTransition, transition_application
from tests import test_content_bound_dispatch as base

# These tests exercise the send and hand-off machinery; the verifier gate is tested in test_verifier.py.
pytestmark = pytest.mark.usefixtures("verifier_passes")

# Fixtures and helpers shared with the content-bound dispatch tests (same mocked Gmail, same
# temporary database); assigned rather than imported so pytest registers the fixtures here.
mail = base.mail
_clear_checkpoints = base._clear_checkpoints
_reserve_and_begin, _send, _send_expect, _state, _withdraw = (
    base._reserve_and_begin, base._send, base._send_expect, base._state, base._withdraw)

LATER = timedelta(hours=1)


def _later() -> datetime:
    return datetime.now(UTC) + LATER


def _recover(mail) -> dict[str, int]:
    with mail.factory() as session:
        return recover_stale_dispatches(session, now=_later())


def _restart(mail) -> None:
    """A process restart, as far as the database is concerned: every pooled connection is gone."""
    CHECKPOINTS.clear()
    mail.factory.kw["bind"].dispose()


def _accept_then_crash(mail, before_crash: Callable[[str], None] = lambda token: None) -> str:
    """Gmail accepts the message; ``before_crash`` runs; the process dies before the outcome commits."""
    with mail.factory() as session:
        authorization = _reserve_and_begin(mail, session)
        token = authorization.token

        def transmit(raw: bytes, ticket) -> dict[str, str]:
            mail.gmail.sent.append(raw)  # accepted by the provider
            before_crash(token)
            raise KeyboardInterrupt  # simulated crash: nothing after this point runs

        with pytest.raises(KeyboardInterrupt):
            handoff(authorization, transmit)
    return token


def _recovery_evidence(mail) -> dict[str, Any]:
    with mail.factory() as session:
        row = session.scalar(select(EmailDispatchEvent).where(EmailDispatchEvent.kind == "recovery")
                             .order_by(EmailDispatchEvent.id.desc()))
        return dict(row.details)


def _assert_uncertain_and_never_resent(mail, *, acceptances: int = 1) -> None:
    state = _state(mail)
    assert state.status == "SEND_UNCERTAIN" and state.dispatches == [(1, "uncertain")]
    for _ in range(2):
        detail = _send_expect(mail, 409)
        assert "unknown outcome" in str(detail) or "uncertain" in str(detail).casefold()
    assert _recover(mail) == {"expired_not_sent": 0, "uncertain": 0}  # repeated recovery changes nothing
    _restart(mail)
    _send_expect(mail, 409)
    assert _recover(mail) == {"expired_not_sent": 0, "uncertain": 0}
    assert len(mail.gmail.sent) == acceptances, "the provider accepted the message more than once"
    assert _state(mail).status == "SEND_UNCERTAIN"


# ================================================================ reproduction (Codex)
def test_repro_provider_accepts_marker_deleted_crash_never_sends_twice(mail):
    # On 08fc5e6 this sent twice: dispatches [(1, 'expired'), (2, 'dispatched')].
    _accept_then_crash(mail, lambda token: handoff_marker(mail.settings, token).unlink())
    assert _recover(mail) == {"expired_not_sent": 0, "uncertain": 1}
    try:
        _send(mail)
    except HTTPException:
        pass  # a refusal is the correct outcome
    assert len(mail.gmail.sent) == 1, f"provider accepted {len(mail.gmail.sent)} messages; {_state(mail).dispatches}"


# ================================================= every kind of missing or bad evidence
def _corrupt(mail, token: str) -> None:
    handoff_marker(mail.settings, token).write_bytes(b"\x00\xffnot a marker")


def _truncate(mail, token: str) -> None:
    handoff_marker(mail.settings, token).write_bytes(b"")


def _inconsistent(mail, token: str) -> None:
    handoff_marker(mail.settings, token).write_text(json.dumps(
        {"v": 2, "dispatch_id": 999, "application_id": mail.app_id, "rfc822_sha256": "0" * 64}))


SCENARIOS: dict[str, tuple[Callable[[Any, str], None], str]] = {
    "marker_deleted": (lambda mail, token: handoff_marker(mail.settings, token).unlink(), "absent"),
    "marker_corrupted": (_corrupt, "corrupt"),
    "marker_truncated": (_truncate, "corrupt"),
    "marker_inconsistent_with_database": (_inconsistent, "inconsistent"),
    "marker_intact": (lambda mail, token: None, "valid"),
}


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_provider_accepts_then_crash_is_uncertain_whatever_the_marker(mail, scenario):
    damage, expected_marker = SCENARIOS[scenario]
    _accept_then_crash(mail, lambda token: damage(mail, token))
    assert _recover(mail) == {"expired_not_sent": 0, "uncertain": 1}
    evidence = _recovery_evidence(mail)
    assert evidence["handoff_record"] is True and evidence["marker"] == expected_marker
    assert evidence["result"] == "uncertain"
    _assert_uncertain_and_never_resent(mail)


def test_marker_missing_before_recovery_is_still_uncertain(mail):
    token = _accept_then_crash(mail)  # crash with the marker intact ...
    handoff_marker(mail.settings, token).unlink()  # ... then a clean-up removes it before recovery
    assert _recover(mail) == {"expired_not_sent": 0, "uncertain": 1}
    assert _recovery_evidence(mail)["marker"] == "absent"
    _assert_uncertain_and_never_resent(mail)


def test_provider_accepts_after_marker_creation_was_interrupted(mail, monkeypatch):
    # The marker write "succeeds" but its content is lost (a torn write at power loss); Gmail
    # still accepts the message and the process then dies. The database record decides.
    def torn_write(settings, dispatch) -> None:
        path = handoff_marker(settings, dispatch.reservation_token)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'{"v": 2, "dispa')

    monkeypatch.setattr(email_dispatch, "_write_marker", torn_write)
    _accept_then_crash(mail)
    assert _recover(mail) == {"expired_not_sent": 0, "uncertain": 1}
    assert _recovery_evidence(mail)["marker"] == "corrupt"
    _assert_uncertain_and_never_resent(mail)


def test_marker_creation_failure_aborts_before_the_provider_is_called(mail, monkeypatch):
    def failing_write(settings, dispatch) -> None:
        path = handoff_marker(settings, dispatch.reservation_token)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"{")  # partially created, then the write fails
        raise OSError("No space left on device")

    original = email_dispatch._write_marker
    monkeypatch.setattr(email_dispatch, "_write_marker", failing_write)
    _send_expect(mail, 403)
    assert mail.gmail.sent == []  # the hand-off record was never committed: provably not sent
    state = _state(mail)
    assert state.dispatches == [(1, "aborted")] and state.status == "APPROVED"
    with mail.factory() as session:
        assert session.scalar(select(EmailDispatchEvent).where(EmailDispatchEvent.kind == "handoff")) is None
    monkeypatch.setattr(email_dispatch, "_write_marker", original)
    assert _send(mail)["sent"] is True and len(mail.gmail.sent) == 1


def test_crash_before_the_handoff_record_without_any_marker_is_uncertain(mail):
    # The process stopped between begin and the hand-off. The database has no hand-off row,
    # but a stopped process is never taken as proof: uncertain, not retried.
    with mail.factory() as session:
        _reserve_and_begin(mail, session)
    assert _recover(mail) == {"expired_not_sent": 0, "uncertain": 1}
    evidence = _recovery_evidence(mail)
    assert evidence["handoff_record"] is False and evidence["marker"] == "absent"
    _assert_uncertain_and_never_resent(mail, acceptances=0)


@pytest.mark.parametrize("stage", ["reserved", "dispatching"])
def test_marker_present_but_database_shows_no_handoff_is_uncertain(mail, stage):
    # For example, the database was restored from a backup taken before the hand-off, or the
    # process died after writing the marker and before its commit.
    with mail.factory() as session:
        if stage == "reserved":
            authorization = reserve_email_dispatch(session, mail.app_id, message_fn=api._outbound_message,
                                                   settings=mail.settings)
        else:
            authorization = _reserve_and_begin(mail, session)
        dispatch = session.get(EmailDispatch, authorization.dispatch_id)
        email_dispatch._write_marker(mail.settings, dispatch)
    assert _recover(mail) == {"expired_not_sent": 0, "uncertain": 1}
    evidence = _recovery_evidence(mail)
    assert evidence["handoff_record"] is False and evidence["marker"] == "valid" and evidence["stage"] == stage
    _assert_uncertain_and_never_resent(mail, acceptances=0)


def test_existing_marker_at_the_handoff_refuses_and_marks_uncertain(mail):
    with mail.factory() as session:
        authorization = _reserve_and_begin(mail, session)
        email_dispatch._write_marker(mail.settings, session.get(EmailDispatch, authorization.dispatch_id))
        with pytest.raises(DispatchRefused) as refused:
            handoff(authorization, lambda raw, ticket: mail.gmail.sent.append(raw) or {"message_id": "m"})
    assert refused.value.code == "uncertain" and mail.gmail.sent == []
    _assert_uncertain_and_never_resent(mail, acceptances=0)


@pytest.mark.parametrize("content", ["this_packet", "unreadable"])
def test_marker_unknown_to_the_database_blocks_the_packet(mail, content):
    # A hand-off the database does not know (restored backup): the message may have been sent.
    directory = mail.settings.private_data_dir / "dispatch_handoff"
    directory.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps({"v": 2, "dispatch_id": 77, "application_id": mail.app_id, "rfc822_sha256": "a" * 64})
               if content == "this_packet" else "\x00garbage")
    (directory / f"{secrets.token_hex(16)}.handoff").write_text(payload)
    detail = _send_expect(mail, 409)
    assert "not in the database" in str(detail) and mail.gmail.sent == []
    assert _state(mail).status == "APPROVED"  # unchanged; the owner resolves it (docs/DEPLOYMENT.md)


def test_marker_of_another_packet_or_a_settled_dispatch_does_not_block(mail):
    directory = mail.settings.private_data_dir / "dispatch_handoff"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{secrets.token_hex(16)}.handoff").write_text(json.dumps(
        {"v": 2, "dispatch_id": 77, "application_id": mail.app_id + 100, "rfc822_sha256": "a" * 64}))
    assert _send(mail)["sent"] is True and len(mail.gmail.sent) == 1


# ===================================================== recovery never returns to approval
UNCERTAIN_MAKERS: dict[str, Callable[[Any], None]] = {
    "accepted_marker_deleted": lambda mail: _accept_then_crash(
        mail, lambda token: handoff_marker(mail.settings, token).unlink()),
    "accepted_marker_corrupted": lambda mail: _accept_then_crash(mail, lambda token: _corrupt(mail, token)),
    "stopped_before_handoff": lambda mail: _reserve_and_begin_in_new_session(mail),
}


def _reserve_and_begin_in_new_session(mail) -> None:
    with mail.factory() as session:
        _reserve_and_begin(mail, session)


def _make_uncertain(mail, maker: str) -> None:
    UNCERTAIN_MAKERS[maker](mail)
    assert _recover(mail)["uncertain"] == 1
    assert _state(mail).status == "SEND_UNCERTAIN"


@pytest.mark.parametrize("maker", sorted(UNCERTAIN_MAKERS))
@pytest.mark.parametrize("path", ["withdraw", "emergency_stop", "approve", "revoke_approval", "review",
                                  "job_closed", "orchestrator", "identity_revoked", "status_transition",
                                  "form_result", "recover_route", "release", "second_dispatch_row"])
def test_no_path_returns_an_uncertain_send_to_retryable_approval(mail, maker, path):
    _make_uncertain(mail, maker)
    acceptances = len(mail.gmail.sent)
    with mail.factory() as session:
        application = session.get(Application, mail.app_id)
        if path == "withdraw":
            outcome = api.withdraw_application_packet(mail.app_id, session, {})
            assert outcome["prevented"] is False and "may have been sent" in outcome["detail"]
        elif path == "emergency_stop":
            report = set_emergency_stop(session, True, actor="test")
            assert mail.app_id in report["not_prevented"] and mail.app_id not in report["prevented"]
            set_emergency_stop(session, False, actor="test")
        elif path in {"approve", "revoke_approval"}:
            decision = "approved" if path == "approve" else "revoked"
            try:
                api.approve_application(mail.app_id, ApprovalRequest(action="email_send", decision=decision), session)
            except HTTPException as exc:
                assert exc.status_code == 409
        elif path == "review":
            for decision in ("reviewed", "dismissed"):
                with pytest.raises(HTTPException) as error:
                    api.review_application(mail.app_id, ApplicationReviewRequest(decision=decision), session)
                assert error.value.status_code == 409
        elif path == "job_closed":
            api.update_job_outcome(mail.job_id, PipelineStatusUpdate(status="CLOSED"), session)
        elif path == "orchestrator":
            job = session.get(Job, mail.job_id)
            orchestrator.PersistentOrchestrator(session)._withdraw_stale_packets(job, ["India eligibility lost."])
        elif path == "identity_revoked":
            revoke_employer_link(session, "Example AI", "domain", "example.ai", reason="not the employer")
            session.commit()
        elif path == "status_transition":
            for target in (ApplicationStatus.APPROVED, ApplicationStatus.AWAITING_APPROVAL, ApplicationStatus.SENT,
                           ApplicationStatus.DISMISSED, ApplicationStatus.CLOSED):
                with pytest.raises(InvalidTransition):
                    transition_application(session, application, target)
            session.rollback()
        elif path == "form_result":
            with pytest.raises(HTTPException):
                api.record_form_result(mail.app_id, session, {"status": "submitted_confirmed", "submitted": True})
        elif path == "recover_route":
            assert api.recover_email_dispatches(session) == {"expired_not_sent": 0, "uncertain": 0}
        elif path == "release":
            dispatch = session.scalar(select(EmailDispatch).where(EmailDispatch.application_id == mail.app_id))
            authorization = email_dispatch.DispatchAuthorization(
                session=session, dispatch_id=dispatch.id, application_id=mail.app_id,
                token=dispatch.reservation_token, draft_id="draft-1", content_sha256=dispatch.content_sha256,
                settings=mail.settings, message_fn=api._outbound_message)
            assert release_reservation(authorization, "forged release") is False
        elif path == "second_dispatch_row":
            now = datetime.now(UTC)
            session.add(EmailDispatch(application_id=mail.app_id, attempt=9, state="reserved",
                                      reservation_token="forged", reserved_at=now, lease_expires_at=now))
            with pytest.raises(IntegrityError):  # one active dispatch per packet, enforced by the database
                session.commit()
            session.rollback()
    state = _state(mail)
    assert state.status == "SEND_UNCERTAIN" and state.dispatches == [(1, "uncertain")], path
    _send_expect(mail, 409)
    assert len(mail.gmail.sent) == acceptances


# ================================================== resolution needs evidence or the owner
def _with_readonly_scope(mail) -> None:
    GmailDraftClient(mail.settings)._save_token({
        "refresh_token": "r", "scope": f"{GMAIL_COMPOSE_SCOPE} {GMAIL_READONLY_SCOPE}", "access_token": "a",
        "expires_at": 9999999999})


def test_not_finding_the_message_in_gmail_is_not_proof(mail):
    _make_uncertain(mail, "stopped_before_handoff")
    _with_readonly_scope(mail)
    with mail.factory() as session:
        result = api.reconcile_application_send(mail.app_id, session)
    assert result["resolved"] is False and _state(mail).status == "SEND_UNCERTAIN"
    _send_expect(mail, 409)


def test_reconciliation_finding_the_message_settles_it_as_sent_and_never_resends(mail):
    _make_uncertain(mail, "accepted_marker_deleted")
    _with_readonly_scope(mail)
    with mail.factory() as session:
        result = api.reconcile_application_send(mail.app_id, session)
    assert result["resolved"] is True and result["outcome"] == "sent"
    assert _state(mail).status == "SENT" and _state(mail).dispatches == [(1, "dispatched")]
    assert _send(mail) == {"id": mail.app_id, "sent": True, "already_sent": True}
    assert len(mail.gmail.sent) == 1


def test_the_owner_can_confirm_an_uncertain_send_as_sent(mail):
    # On 08fc5e6 this failed the "dispatched has a message ID" constraint and stayed stuck.
    _make_uncertain(mail, "stopped_before_handoff")
    with mail.factory() as session:
        result = resolve_uncertain_dispatch(session, mail.app_id, outcome="sent", note="It is in my Sent folder.")
    assert result["resolved"] is True and result["state"] == "SENT"
    row = _state(mail).rows[0]
    assert row.state == "dispatched" and row.provider_message_id.startswith("confirmed-by-local_user:<jh-")
    assert _send(mail) == {"id": mail.app_id, "sent": True, "already_sent": True}
    assert mail.gmail.sent == []


def test_confirmed_not_sent_requires_a_fresh_approval(mail):
    _make_uncertain(mail, "stopped_before_handoff")
    with mail.factory() as session:
        result = resolve_uncertain_dispatch(session, mail.app_id, outcome="not_sent",
                                            note="Checked the Sent folder: not there.")
    assert result["state"] == "AWAITING_APPROVAL"
    state = _state(mail)
    assert state.approved is False and state.dispatches == [(1, "failed")]
    detail = _send_expect(mail, 409)  # the old approval was revoked
    assert "AWAITING_APPROVAL" in str(detail) and mail.gmail.sent == []
    with mail.factory() as session:
        api.approve_application(mail.app_id, ApprovalRequest(action="email_send"), session)
    assert _send(mail)["sent"] is True
    assert _state(mail).dispatches == [(1, "failed"), (2, "dispatched")] and len(mail.gmail.sent) == 1


def test_resolution_and_reconcile_only_act_on_uncertain_dispatches(mail):
    with mail.factory() as session:
        _reserve_and_begin(mail, session)  # live, not yet recovered
        assert resolve_uncertain_dispatch(session, mail.app_id, outcome="not_sent")["resolved"] is False
    assert _state(mail).status == "SENDING"


# =========================================== a provider answer that arrives after recovery
@pytest.mark.parametrize("response,expected_status,expected_state", [
    (lambda request: httpx.Response(200, json={"id": "m-1", "threadId": "t-1", "labelIds": ["SENT"]}),
     "SENT", "dispatched"),
    (lambda request: httpx.Response(403), "AWAITING_APPROVAL", "failed"),
    (lambda request: httpx.Response(500), "SEND_UNCERTAIN", "uncertain"),
])
def test_a_late_provider_answer_after_recovery_is_recorded_truthfully(mail, response, expected_status, expected_state):
    # The request hangs past its lease; recovery marks it uncertain; then Gmail answers.
    mail.gmail.during_send = lambda: _recover(mail)
    mail.gmail.respond = response
    try:
        _send(mail)
    except HTTPException:
        pass
    state = _state(mail)
    assert state.status == expected_status and state.dispatches == [(1, expected_state)]
    assert len(mail.gmail.sent) == 1
    if expected_status == "AWAITING_APPROVAL":
        assert state.approved is False
    _send_expect(mail, 409) if expected_status != "SENT" else None
    assert len(mail.gmail.sent) == 1


# ============================================================ append-only evidence
def test_handoff_evidence_is_committed_before_the_provider_is_called_and_is_append_only(mail):
    seen: dict[str, Any] = {}

    def look_from_another_connection() -> None:
        with mail.factory() as other:
            seen["handoff"] = other.scalar(select(EmailDispatchEvent).where(EmailDispatchEvent.kind == "handoff"))

    CHECKPOINTS["before_provider_request"] = look_from_another_connection
    assert _send(mail)["sent"] is True
    assert seen["handoff"] is not None and seen["handoff"].application_id == mail.app_id
    with mail.factory() as session:
        kinds = [row.kind for row in session.scalars(select(EmailDispatchEvent).order_by(EmailDispatchEvent.id))]
        assert kinds == ["handoff", "outcome"]
        for statement in ("UPDATE email_dispatch_events SET kind = 'outcome'", "DELETE FROM email_dispatch_events"):
            with pytest.raises(DBAPIError):
                session.execute(text(statement))
                session.commit()
            session.rollback()
        dispatch_id = session.scalar(select(EmailDispatch.id))
        session.add(EmailDispatchEvent(dispatch_id=dispatch_id, application_id=mail.app_id, kind="handoff"))
        with pytest.raises(IntegrityError):  # one hand-off record per dispatch
            session.commit()
        session.rollback()
    assert not handoff_marker(mail.settings, _state(mail).rows[0].reservation_token).exists()


def test_withdrawal_racing_the_handoff_commit_is_truthful_either_way(mail):
    # Before the hand-off record: prevented. Checked again from the same boundary after it.
    before: dict[str, Any] = {}
    CHECKPOINTS["after_begin"] = lambda: before.update(_withdraw(mail))
    _send_expect(mail, 409)
    assert before["prevented"] is True and mail.gmail.sent == []
    assert _state(mail).dispatches == [(1, "cancelled")]
