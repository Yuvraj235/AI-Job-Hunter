"""Phase B submission-safety ledger and canonical posting dedup (local only, no network).

The ledger never submits anything: it reserves an attempt before any external action, records
the hand-off to the owner before the CV is uploaded, and only the owner's own confirmation marks
a packet submitted. These tests drive the real service functions against an in-memory database
prepared by the fake-source pipeline.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException

from job_hunter import api, orchestrator
from job_hunter.agents import global_research
from job_hunter.application_attempts import (
    OWNER_LEASE,
    RESERVATION_LEASE,
    AttemptRefused,
    active_claim,
    attempt_events,
    attempts_for,
    claim_for_application,
    handoff_attempt,
    record_attempt_outcome,
    recover_stale_attempts,
    release_attempt,
    reserve_attempt,
    resolve_attempt,
)
from job_hunter.config import Settings
from job_hunter.email_dispatch import set_emergency_stop, withdraw_application
from job_hunter.models import Application, ApplicationAttempt, AuditEvent, Job
from job_hunter.permissions import OutboundAction, PermissionGuard
from job_hunter.postings import canonical_posting_key
from job_hunter.schemas import ApprovalRequest, JobInput, ScanRequest
from job_hunter.sources.base import SourceFetchResult
from tests.test_orchestrator_pipeline import FakeSource, env  # noqa: F401 - pytest fixture

# These tests exercise the send and hand-off machinery; the verifier gate is tested in test_verifier.py.
pytestmark = pytest.mark.usefixtures("verifier_passes")

POSTING = "https://boards.greenhouse.io/exampleai/jobs/4012345"
POSTING_KEY = "ats:greenhouse:exampleai:4012345"


def _settings(**overrides) -> Settings:
    values = dict(_env_file=None, dry_run=False, assisted_submit_enabled=True, applications_per_day=5,
                  outbound_approval_required=True)
    values.update(overrides)
    return Settings(**values)


def _vacancy(status: str = "open", *, age: timedelta = timedelta(0)) -> dict[str, str]:
    checked = (datetime.now(UTC) - age).isoformat(timespec="seconds")
    return {"status": status, "checked_url": POSTING, "evidence": "Greenhouse API", "checked_at": checked}


async def _approved(session) -> tuple[Job, Application, str]:
    await orchestrator.run_scan(session, ScanRequest(sources=["jobicy"]))
    job = session.query(Job).filter_by(title="LLM Engineer").one()
    packet = session.query(Application).filter_by(job_id=job.id, channel="official_application_url").one()
    api.approve_application(packet.id, ApprovalRequest(action="application_submit"), session)
    session.refresh(packet)
    assert packet.status == "APPROVED"
    return job, packet, api._application_content_hash(packet, session)


def _reserve(session, packet, digest, *, vacancy=None, settings=None):
    return reserve_attempt(session, packet.id, content_sha256=digest, vacancy=vacancy or _vacancy(),
                           content_fn=api._application_content_hash, settings=settings or _settings())


def _handoff(session, packet, token, digest, *, vacancy=None, settings=None):
    return handoff_attempt(session, packet.id, token, content_sha256=digest, vacancy=vacancy or _vacancy(),
                           content_fn=api._application_content_hash, settings=settings or _settings())


def _kinds(session, attempt_id: int) -> list[str]:
    return [event.kind for event in attempt_events(session, attempt_id)]


# --------------------------------------------------------------------------- happy path
@pytest.mark.asyncio
async def test_owner_confirmation_is_the_only_way_a_packet_becomes_submitted(env):  # noqa: F811
    session = env
    job, packet, digest = await _approved(session)
    reservation = _reserve(session, packet, digest)
    assert reservation["state"] == "reserved" and reservation["reservation_token"]
    assert claim_for_application(session, packet.id).posting_key == POSTING_KEY

    handed = _handoff(session, packet, reservation["reservation_token"], digest)
    assert handed["state"] == "handed_off" and "reservation_token" not in handed
    observed = record_attempt_outcome(session, packet.id, reservation["reservation_token"],
                                      confirmation_detected=True,
                                      evidence={"final_url": f"{POSTING}/thanks", "post_submit_screenshot_path": "x.png"})
    assert observed["state"] == "awaiting_owner_confirmation"
    session.refresh(packet)
    assert packet.status == "APPROVED" and packet.submitted_at is None  # observation is not a submission

    resolved = resolve_attempt(session, packet.id, outcome="submitted", note="Saw the thank-you page.",
                               actor="owner_session")
    session.refresh(packet)
    session.refresh(job)
    assert resolved["status"] == "SUBMITTED" and packet.submitted_at is not None
    record = packet.result["submission"]
    assert record["confirmed_by"] == "owner_session" and record["content_sha256"] == digest
    assert record["final_url"] == f"{POSTING}/thanks" and record["approval_id"]
    assert job.pipeline_status == "SUBMITTED"
    attempt = session.get(ApplicationAttempt, handed["id"])
    assert _kinds(session, attempt.id) == ["reservation", "handoff", "outcome", "resolution"]
    assert session.query(AuditEvent).filter_by(event_type="application_submission_confirmed").count() == 1

    with pytest.raises(AttemptRefused) as again:
        _reserve(session, packet, digest)
    assert again.value.code == "already_submitted"


@pytest.mark.asyncio
async def test_default_switches_refuse_every_reservation(env):  # noqa: F811
    session = env
    _job, packet, digest = await _approved(session)
    for settings, marker in ((Settings(_env_file=None), "DRY_RUN"),
                             (_settings(assisted_submit_enabled=False), "ASSISTED_SUBMIT_ENABLED")):
        with pytest.raises(AttemptRefused) as refused:
            _reserve(session, packet, digest, settings=settings)
        assert any(marker in reason for reason in refused.value.reasons), refused.value.reasons
    assert attempts_for(session, packet.id) == []
    assert session.query(AuditEvent).filter_by(event_type="application_attempt_refused").count() == 2


@pytest.mark.asyncio
async def test_an_unapproved_or_changed_packet_is_refused(env):  # noqa: F811
    session = env
    _job, packet, digest = await _approved(session)
    with pytest.raises(AttemptRefused):
        _reserve(session, packet, "0" * 64)  # not the approved content
    reservation = _reserve(session, packet, digest)
    packet.cover_letter = packet.cover_letter + "\nP.S. edited after approval."
    session.commit()
    with pytest.raises(AttemptRefused):
        _handoff(session, packet, reservation["reservation_token"], digest)
    attempt = session.get(ApplicationAttempt, reservation["id"])
    assert attempt.state == "cancelled" and attempt.handed_off_at is None
    assert _kinds(session, attempt.id) == ["reservation", "release"]


# --------------------------------------------------------------------------- vacancy
@pytest.mark.asyncio
async def test_a_closed_or_stale_vacancy_check_refuses_the_reservation(env):  # noqa: F811
    session = env
    _job, packet, digest = await _approved(session)
    for vacancy in (_vacancy("closed"), _vacancy("unknown"), _vacancy(age=timedelta(minutes=20)),
                    {"status": "open", "checked_at": ""}):
        with pytest.raises(AttemptRefused) as refused:
            _reserve(session, packet, digest, vacancy=vacancy)
        assert refused.value.code == "vacancy_not_open"
    assert attempts_for(session, packet.id) == []


@pytest.mark.asyncio
async def test_the_vacancy_is_checked_again_at_the_hand_off(env):  # noqa: F811
    session = env
    _job, packet, digest = await _approved(session)
    reservation = _reserve(session, packet, digest)
    with pytest.raises(AttemptRefused) as refused:
        _handoff(session, packet, reservation["reservation_token"], digest, vacancy=_vacancy("closed"))
    assert refused.value.code == "vacancy_not_open"
    attempt = session.get(ApplicationAttempt, reservation["id"])
    assert attempt.state == "cancelled" and attempt.handed_off_at is None
    # A fresh reservation with an open posting goes through, and records the hand-off check.
    second = _reserve(session, packet, digest)
    _handoff(session, packet, second["reservation_token"], digest)
    handoff_event = [e for e in attempt_events(session, second["id"]) if e.kind == "handoff"][0]
    assert handoff_event.details["vacancy"]["status"] == "open"


# --------------------------------------------------------------------------- crash and uncertainty
@pytest.mark.asyncio
async def test_a_crash_after_the_hand_off_becomes_uncertain_and_blocks_until_resolved(env):  # noqa: F811
    session = env
    _job, packet, digest = await _approved(session)
    reservation = _reserve(session, packet, digest)
    _handoff(session, packet, reservation["reservation_token"], digest)
    # The assistant dies with the form open: nothing reports an outcome before the lease ends.
    assert recover_stale_attempts(session, now=datetime.now(UTC) + OWNER_LEASE + timedelta(minutes=1)) == {
        "expired": 0, "uncertain": 1}
    attempt = session.get(ApplicationAttempt, reservation["id"])
    assert attempt.state == "uncertain"
    assert session.query(AuditEvent).filter_by(event_type="application_attempt_uncertain").count() == 1

    with pytest.raises(AttemptRefused) as blocked:
        _reserve(session, packet, digest)
    assert blocked.value.code == "uncertain"
    with pytest.raises(AttemptRefused):  # it may have been submitted: never released silently
        release_attempt(session, packet.id, reservation["reservation_token"], reason="retry")
    with pytest.raises(HTTPException) as approve:
        api.approve_application(packet.id, ApprovalRequest(action="application_submit"), session)
    assert approve.value.status_code == 409

    resolve_attempt(session, packet.id, outcome="not_submitted", note="I closed the window.", actor="owner")
    session.refresh(packet)
    assert packet.status == "AWAITING_APPROVAL" and packet.authorized_at is None
    assert not PermissionGuard(_settings(), session).has_valid_approval(
        OutboundAction.APPLICATION_SUBMIT, "application", str(packet.id), digest)
    with pytest.raises(AttemptRefused) as unapproved:
        _reserve(session, packet, digest)
    assert unapproved.value.code == "not_approved"

    api.approve_application(packet.id, ApprovalRequest(action="application_submit"), session)
    second = _reserve(session, packet, api._application_content_hash(packet, session))
    assert second["attempt"] == 2


@pytest.mark.asyncio
async def test_a_stale_reservation_expires_without_a_hand_off(env):  # noqa: F811
    session = env
    _job, packet, digest = await _approved(session)
    reservation = _reserve(session, packet, digest)
    assert recover_stale_attempts(session, now=datetime.now(UTC) + RESERVATION_LEASE + timedelta(seconds=5)) == {
        "expired": 1, "uncertain": 0}
    with pytest.raises(AttemptRefused) as late:
        _handoff(session, packet, reservation["reservation_token"], digest)
    assert late.value.code == "not_reserved"
    assert _reserve(session, packet, digest)["attempt"] == 2  # nothing was handed off: a new attempt is safe


@pytest.mark.asyncio
async def test_only_one_active_attempt_per_packet(env):  # noqa: F811
    session = env
    _job, packet, digest = await _approved(session)
    first = _reserve(session, packet, digest)
    with pytest.raises(AttemptRefused) as busy:
        _reserve(session, packet, digest)
    assert busy.value.code == "in_progress"
    release_attempt(session, packet.id, first["reservation_token"], reason="CAPTCHA")
    assert _reserve(session, packet, digest)["attempt"] == 2


@pytest.mark.asyncio
async def test_a_no_confirmation_outcome_is_uncertain_not_failed(env):  # noqa: F811
    session = env
    _job, packet, digest = await _approved(session)
    reservation = _reserve(session, packet, digest)
    _handoff(session, packet, reservation["reservation_token"], digest)
    observed = record_attempt_outcome(session, packet.id, reservation["reservation_token"],
                                      confirmation_detected=False, evidence={"final_url": POSTING})
    assert observed["state"] == "uncertain" and observed["may_have_been_submitted"] is True
    with pytest.raises(AttemptRefused):
        _reserve(session, packet, digest)


# --------------------------------------------------------------------------- withdrawal and stop
@pytest.mark.asyncio
async def test_withdrawal_cancels_a_reservation_but_not_a_hand_off(env):  # noqa: F811
    session = env
    _job, packet, digest = await _approved(session)
    reservation = _reserve(session, packet, digest)
    result = withdraw_application(session, packet.id, reason="Owner withdrew.", actor="owner")
    assert result["prevented"] is True
    assert session.get(ApplicationAttempt, reservation["id"]).state == "cancelled"


@pytest.mark.asyncio
async def test_withdrawal_after_the_hand_off_is_reported_and_resolved_by_the_owner(env):  # noqa: F811
    session = env
    _job, packet, digest = await _approved(session)
    reservation = _reserve(session, packet, digest)
    _handoff(session, packet, reservation["reservation_token"], digest)
    result = withdraw_application(session, packet.id, reason="Owner withdrew.", actor="owner")
    assert result["prevented"] is False and "may already have been submitted" in result["detail"]
    attempt = session.get(ApplicationAttempt, reservation["id"])
    assert attempt.state == "handed_off" and attempt.withdrawal_requested_at is not None
    assert not PermissionGuard(_settings(), session).has_valid_approval(
        OutboundAction.APPLICATION_SUBMIT, "application", str(packet.id), digest)
    resolve_attempt(session, packet.id, outcome="not_submitted", actor="owner")
    session.refresh(packet)
    assert packet.status == "DISMISSED"


@pytest.mark.asyncio
async def test_emergency_stop_cancels_reservations_and_reports_hand_offs(env):  # noqa: F811
    session = env
    _job, packet, digest = await _approved(session)
    reservation = _reserve(session, packet, digest)
    report = set_emergency_stop(session, True, actor="owner")
    assert packet.id in report["prevented"]
    assert session.get(ApplicationAttempt, reservation["id"]).state == "cancelled"
    with pytest.raises(AttemptRefused):  # the stop blocks every new attempt
        _reserve(session, packet, digest)

    set_emergency_stop(session, False, actor="owner")
    second = _reserve(session, packet, digest)
    _handoff(session, packet, second["reservation_token"], digest)
    report = set_emergency_stop(session, True, actor="owner")
    assert packet.id in report["not_prevented"] and packet.id not in report["prevented"]
    assert session.get(ApplicationAttempt, second["id"]).state == "handed_off"


# --------------------------------------------------------------------------- canonical posting dedup
class TwoListingsSource(FakeSource):
    """The same employer posting reaches the pipeline twice, as two different listings."""

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        result = await super().fetch(limit)
        original = result.jobs[0]
        copy = JobInput(**{
            **original.model_dump(),
            "source_job_id": "9",
            "title": "LLM Engineer (Remote, India)",
            "source_url": "https://jobicy.com/jobs/9",
            "application_url": "https://job-boards.greenhouse.io/exampleai/jobs/4012345?utm_source=jobicy",
        })
        return SourceFetchResult("jobicy", [original, copy], fetched_at=result.fetched_at, method=result.method,
                                 raw_count=2)


@pytest.mark.asyncio
async def test_two_listings_of_one_posting_get_one_packet(env, monkeypatch):  # noqa: F811
    session = env
    monkeypatch.setattr(global_research, "configured_sources", lambda _names, **_kw: [TwoListingsSource()])
    await orchestrator.run_scan(session, ScanRequest(sources=["jobicy"]))
    jobs = session.query(Job).order_by(Job.id).all()
    assert len(jobs) == 2
    assert {canonical_posting_key(job.application_url) for job in jobs} == {POSTING_KEY}
    packets = session.query(Application).filter_by(channel="official_application_url").all()
    assert len(packets) == 1
    holder = active_claim(session, POSTING_KEY)
    assert holder is not None and holder.application_id == packets[0].id
    duplicate = next(job for job in jobs if job.id != packets[0].job_id)
    assert duplicate.status == "duplicate"
    assert duplicate.metadata_json["duplicate_posting"] == {
        "posting_key": POSTING_KEY, "application_id": packets[0].id, "job_id": packets[0].job_id}
    assert session.query(Application).filter_by(job_id=duplicate.id).count() == 0  # no outreach either

    await orchestrator.run_scan(session, ScanRequest(sources=["jobicy"]))  # idempotent
    assert session.query(Application).filter_by(channel="official_application_url").count() == 1
