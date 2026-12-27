"""P1: the employer's identity is re-validated live at approval, reservation and hand-off.

A saved eligibility gate, a stored identity snapshot or an earlier approval is never proof that
the employer's identity holds *now*. Each scenario below leaves the saved state looking healthy
(the packet APPROVED, the job's gates ``pass``) and changes only the identity registry — exactly
what happens when a link expires before any sweep runs — and the ledger must still refuse.
Local in-memory database only; nothing is sent.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from job_hunter import api, orchestrator
from job_hunter.application_attempts import AttemptRefused, current_identity_problems
from job_hunter.decisions import build_decision_queue
from job_hunter.employer_identity import (
    company_key,
    confirm_employer_domain,
    revoke_employer_link,
)
from job_hunter.models import Application, ApplicationAttempt, AuditEvent, EmployerIdentityLink, Job
from job_hunter.schemas import ApprovalRequest, ScanRequest
from tests.test_application_attempts import _approved, _handoff, _reserve
from tests.test_orchestrator_pipeline import env  # noqa: F401 - pytest fixture

# These tests exercise the send and hand-off machinery; the verifier gate is tested in test_verifier.py.
pytestmark = pytest.mark.usefixtures("verifier_passes")

COMPANY = "Example AI"


def _links(session, kind: str | None = None) -> list[EmployerIdentityLink]:
    query = select(EmployerIdentityLink).where(EmployerIdentityLink.company_key == company_key(COMPANY))
    if kind:
        query = query.where(EmployerIdentityLink.kind == kind)
    return list(session.scalars(query).all())


def _expire_domain(session) -> None:
    """Time passes: the domain confirmation runs out. No sweep and no propagation has run yet."""
    for row in _links(session, "domain"):
        row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    session.commit()


def _saved_state_still_looks_ready(session, packet: Application) -> None:
    session.refresh(packet)
    assert packet.status == "APPROVED"
    assert (packet.job.metadata_json or {}).get("application_gates", {}).get("decision") == "pass"


def _refused_for_identity(callable_) -> AttemptRefused:
    with pytest.raises(AttemptRefused) as refused:
        callable_()
    assert refused.value.code == "identity_not_verified", refused.value.reasons
    return refused.value


@pytest.mark.asyncio
async def test_expired_identity_blocks_reservation_despite_the_saved_approval(env):  # noqa: F811
    session = env
    _job, packet, digest = await _approved(session)
    assert current_identity_problems(session, packet) == []
    _expire_domain(session)
    _saved_state_still_looks_ready(session, packet)

    refusal = _refused_for_identity(lambda: _reserve(session, packet, digest))
    # The board was trusted only through the expired domain, so it lapses with it.
    assert "expired" in refusal.reasons[0] and "parent domain is no longer verified" in refusal.reasons[0]
    assert session.query(ApplicationAttempt).count() == 0
    assert session.query(AuditEvent).filter_by(event_type="application_attempt_refused").count() == 1

    # Re-confirming the identity (a deliberate owner action) is what restores it.
    confirm_employer_domain(session, COMPANY, "https://example.ai")
    session.commit()
    assert current_identity_problems(session, packet) == []
    assert _reserve(session, packet, digest)["state"] == "reserved"


@pytest.mark.asyncio
async def test_revoked_identity_blocks_reservation(env):  # noqa: F811
    session = env
    _job, packet, digest = await _approved(session)
    # Recorded as revoked without the propagation step (e.g. a revocation whose follow-up failed):
    # the packet is still APPROVED, so only the live identity check stands in the way.
    for row in _links(session, "domain"):
        row.status = "revoked"
    session.commit()
    _saved_state_still_looks_ready(session, packet)
    _refused_for_identity(lambda: _reserve(session, packet, digest))


@pytest.mark.asyncio
async def test_a_full_revocation_also_withdraws_the_packet(env):  # noqa: F811
    session = env
    _job, packet, digest = await _approved(session)
    assert revoke_employer_link(session, COMPANY, "domain", "example.ai", reason="Not the employer.") >= 1
    session.commit()
    with pytest.raises(AttemptRefused):
        _reserve(session, packet, digest)
    assert current_identity_problems(session, packet)


@pytest.mark.asyncio
async def test_missing_identity_evidence_blocks_reservation(env):  # noqa: F811
    session = env
    _job, packet, digest = await _approved(session)
    board = _links(session, "ats_board")
    assert board and board[0].basis == "linked_from_verified_domain"
    # A board derived from the domain must carry the employer page that links it.
    board[0].evidence_url = ""
    session.commit()
    refusal = _refused_for_identity(lambda: _reserve(session, packet, digest))
    assert "(unverified_ats)" in refusal.reasons[0]

    # No identity rows at all, although the job's saved gate evidence still says "verified".
    for kind in ("ats_board", "domain"):  # children first
        for row in _links(session, kind):
            session.delete(row)
        session.flush()
    session.commit()
    _saved_state_still_looks_ready(session, packet)
    refusal = _refused_for_identity(lambda: _reserve(session, packet, digest))
    assert "no verified domain or ATS board" in refusal.reasons[0]


@pytest.mark.asyncio
async def test_a_changed_employer_domain_blocks_the_old_packet(env):  # noqa: F811
    session = env
    _job, packet, digest = await _approved(session)
    # The employer's verified domain changes; the board was only ever linked from the old one.
    old = _links(session, "domain")[0]
    old.status = "revoked"
    session.add(EmployerIdentityLink(
        company_key=old.company_key, company=COMPANY, kind="domain", value="example-new.ai", status="verified",
        basis="user_confirmed", evidence_url="https://example-new.ai/", verified_by="local_user",
        verified_at=datetime.now(UTC), expires_at=datetime.now(UTC) + timedelta(days=30),
    ))
    session.commit()
    _saved_state_still_looks_ready(session, packet)
    refusal = _refused_for_identity(lambda: _reserve(session, packet, digest))
    assert "(unverified_ats)" in refusal.reasons[0]

    # The supported path (replace=True) revokes the old domain, its boards and the packet too.
    confirm_employer_domain(session, COMPANY, "https://example-third.ai", replace=True)
    session.commit()
    with pytest.raises(AttemptRefused):
        _reserve(session, packet, digest)


@pytest.mark.asyncio
async def test_an_application_url_off_the_verified_identity_is_refused(env):  # noqa: F811
    session = env
    _job, packet, _digest = await _approved(session)
    assert current_identity_problems(session, packet) == []
    packet.application_url = "https://boards.greenhouse.io/someoneelse/jobs/1"
    assert "(unverified_ats)" in current_identity_problems(session, packet)[0]
    packet.application_url = "https://careers.not-example.ai/apply"
    assert "(other)" in current_identity_problems(session, packet)[0]
    session.rollback()


@pytest.mark.asyncio
async def test_identity_lost_between_reservation_and_handoff_cancels_the_attempt(env):  # noqa: F811
    session = env
    _job, packet, digest = await _approved(session)
    reservation = _reserve(session, packet, digest)
    _expire_domain(session)
    _refused_for_identity(lambda: _handoff(session, packet, reservation["reservation_token"], digest))
    attempt = session.get(ApplicationAttempt, reservation["id"])
    assert attempt.state == "cancelled" and attempt.handed_off_at is None
    assert "identity_not_verified" in attempt.error


@pytest.mark.asyncio
async def test_identity_changed_between_reservation_and_handoff_is_refused(env):  # noqa: F811
    session = env
    _job, packet, digest = await _approved(session)
    reservation = _reserve(session, packet, digest)
    for row in _links(session, "ats_board"):
        row.status = "revoked"  # the board is no longer the employer's
    session.commit()
    _refused_for_identity(lambda: _handoff(session, packet, reservation["reservation_token"], digest))
    assert session.get(ApplicationAttempt, reservation["id"]).state == "cancelled"


@pytest.mark.asyncio
async def test_approval_is_refused_while_the_identity_does_not_hold(env):  # noqa: F811
    session = env
    await orchestrator.run_scan(session, ScanRequest(sources=["jobicy"]))
    job = session.query(Job).filter_by(title="LLM Engineer").one()
    packet = session.query(Application).filter_by(job_id=job.id, channel="official_application_url").one()
    assert packet.status == "AWAITING_APPROVAL"
    _expire_domain(session)
    with pytest.raises(HTTPException) as refused:
        api.approve_application(packet.id, ApprovalRequest(action="application_submit"), session)
    assert refused.value.status_code == 409 and "identity is not verified now" in refused.value.detail
    session.refresh(packet)
    assert packet.status == "AWAITING_APPROVAL"
    assert api.get_application(packet.id, session)["identity_problems"]


@pytest.mark.asyncio
async def test_the_dashboard_never_shows_a_stale_packet_as_ready(env):  # noqa: F811
    session = env
    _job, packet, _digest = await _approved(session)
    ready = build_decision_queue(session)["sections"]["awaiting_submission"]
    assert [item["application_id"] for item in ready] == [packet.id]

    _expire_domain(session)
    sections = build_decision_queue(session)["sections"]
    assert sections["awaiting_submission"] == []
    stale = [item for item in sections["identity"] if item["company"] == COMPANY]
    assert stale and [ref["application_id"] for ref in stale[0]["stale_packets"]] == [packet.id]
    assert stale[0]["stale_packets"][0]["identity_problems"]
