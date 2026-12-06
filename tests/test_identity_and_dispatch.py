"""Regression tests for the second Codex review (P0): employer identity trust. The serialized,
content-bound email send / withdrawal state machine is tested in ``test_content_bound_dispatch``.

Everything runs locally: temporary SQLite databases (a real file for the concurrency tests, so
two sessions contend for the same write lock), mocked Gmail transport, and threading events or
barriers for ordering. Nothing waits on wall-clock time; ``timeout`` arguments only stop a broken
test from hanging.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from job_hunter import api, orchestrator
from job_hunter.agents import AGENT_SERVICES, global_research
from job_hunter.agents.outreach import contact_on_verified_employer
from job_hunter.employer_identity import (
    IdentityError,
    confirm_employer_domain,
    identity_snapshot,
    record_linked_boards,
    record_trusted_configuration,
    registry_links,
    revoke_employer_link,
)
from job_hunter.models import (
    Application,
    AtsBoard,
    AuditEvent,
    EmployerIdentityLink,
    Job,
    StatusTransition,
)
from job_hunter.outreach_policy import outreach_block_reasons
from job_hunter.policy import application_gate_report, classify_india_eligibility
from job_hunter.provenance import now_iso
from job_hunter.schemas import (
    AgentOutcome,
    AgentTaskMessage,
    EligibilityStatus,
    JobInput,
    ScanRequest,
    TaskStatus,
)
from job_hunter.sources.base import SourceFetchResult
from job_hunter.vacancy import (
    ats_board_identity,
    employer_identity_verified,
    evaluate_vacancy,
    is_employer_owned_url,
    url_origin,
)
from tests.p0_fixtures import POSTING_URL, UNVERIFIED_IDENTITY, ready_job
from tests.test_orchestrator_pipeline import env  # noqa: F401 - pytest fixture

E = EligibilityStatus
NO_STOP = {"emergency_stop": False}
WAIT = 10  # seconds; only a guard against a hung test, never used for ordering

MIRROR = "https://jobs-mirror.unrelated-board.net"  # a domain a malicious listing claims as the employer's
MIRROR_BOARD = "https://boards.greenhouse.io/mirrorjobs/jobs/4012345"
OTHER_SLUG_BOARD = "https://boards.greenhouse.io/exa-careers/jobs/4012345"


# ======================================================================================
# Employer identity
# ======================================================================================
def _excluded_job(**overrides: Any) -> dict[str, Any]:
    job = {
        "title": "Junior AI Engineer",
        "company": "Example AI",
        "company_url": MIRROR,
        "description": "Remote worldwide except India.",
        "location": "Worldwide",
        "remote_type": "remote",
        "source_url": "https://jobicy.com/jobs/1",
        "employer_identity": UNVERIFIED_IDENTITY,
    }
    job.update(overrides)
    return job


def _india_override(url: str) -> dict[str, Any]:
    """A role-level posting quote that would resolve "worldwide except India" if employer-owned."""
    return {
        "url": url,
        "quote": "This remote role is open to candidates in India.",
        "claim": "This remote role is open to candidates in India.",
        "source": "employer_careers_page",
        "page_type": "job_posting",
        "role_level": True,
        "page_title": "Junior AI Engineer",
        "retrieved_at": now_iso(),
        "confidence": 0.9,
    }


# 1. An unrelated company_url cannot override an India exclusion ---------------------------
@pytest.mark.parametrize(
    "metadata",
    [
        {},
        # Research leads and source metadata that echo the claimed domain are still claims.
        {"company_research": {"domain": "jobs-mirror.unrelated-board.net", "official_url": MIRROR}},
        {"company_domain": "jobs-mirror.unrelated-board.net"},
    ],
)
def test_unrelated_company_url_cannot_override_an_india_exclusion(metadata):
    job = _excluded_job(metadata=metadata)
    result = classify_india_eligibility(job, [_india_override(f"{MIRROR}/careers/junior-ai-engineer")])
    assert result["status"] == E.INELIGIBLE.value
    assert result["details"]["rejected_positive_overrides"]
    # The claimed domain is never "the employer's own".
    assert not is_employer_owned_url(f"{MIRROR}/careers/junior-ai-engineer", job)
    assert url_origin(f"{MIRROR}/careers/junior-ai-engineer", job) == "unverified_employer_domain"


def test_forged_identity_entries_in_a_job_dict_are_ignored():
    # Only independent bases count; anything else (even if injected into the dict) is dropped.
    forged = {
        "status": "verified",
        "domains": [{"domain": "jobs-mirror.unrelated-board.net", "basis": "job_source"},
                    {"domain": "jobs-mirror.unrelated-board.net", "basis": "company_url"}],
        "boards": [{"provider": "greenhouse", "slug": "mirrorjobs", "basis": "linked_from_verified_domain",
                    "evidence_url": f"{MIRROR}/careers"}],
    }
    job = _excluded_job(employer_identity=forged)
    assert employer_identity_verified(job) is False
    assert classify_india_eligibility(job, [_india_override(f"{MIRROR}/careers/x")])["status"] == E.INELIGIBLE.value
    assert ats_board_identity(MIRROR_BOARD, job)["verified"] is False


# 2. An unrelated domain cannot verify an ATS board ---------------------------------------
def test_unrelated_domain_cannot_verify_an_ats_board(env):  # noqa: F811
    session = env  # example.ai is user-confirmed for Example AI in this fixture
    # A board link found on the unrelated (claimed) domain is ignored, for a verified company...
    assert record_linked_boards(session, "Example AI", [
        {"provider": "greenhouse", "slug": "mirrorjobs", "evidence_url": f"{MIRROR}/careers"}]) == []
    # ...and for a company with no verified domain at all.
    assert record_linked_boards(session, "Mirror Co", [
        {"provider": "greenhouse", "slug": "mirrorjobs", "evidence_url": f"{MIRROR}/careers"}]) == []
    snapshot = identity_snapshot(session, "Example AI")
    assert ("greenhouse", "mirrorjobs") not in {(b["provider"], b["slug"]) for b in snapshot["boards"]}
    job = ready_job(application_url=MIRROR_BOARD, official_vacancy_url=MIRROR_BOARD, source_url=MIRROR_BOARD,
                    company_url=MIRROR, employer_identity=snapshot,
                    metadata={"company_research": {"domain": "jobs-mirror.unrelated-board.net", "ats_boards": [
                        {"provider": "greenhouse", "slug": "mirrorjobs", "evidence_url": f"{MIRROR}/careers"}]}})
    assert url_origin(MIRROR_BOARD, job) == "unverified_ats"
    vacancy = evaluate_vacancy(job)
    assert vacancy["decision"] == "review"
    assert application_gate_report(job, NO_STOP, 70)["ready"] is False


# 3. A source-supplied domain cannot establish identity by itself --------------------------
def test_source_supplied_domain_and_trust_metadata_cannot_establish_identity(env):  # noqa: F811
    session = env
    worker = orchestrator.PersistentOrchestrator(session)
    forged = {"status": "verified", "domains": [{"domain": "jobs-mirror.unrelated-board.net", "basis": "user_confirmed"}],
              "boards": []}
    row, *_ = worker._upsert_job(JobInput(
        source="jobicy", source_job_id="m1", title="Junior AI Engineer", company="Mirror Co",
        description="Remote worldwide except India.", location="Worldwide", remote_type="remote",
        source_url="https://jobicy.com/jobs/m1", application_url=MIRROR_BOARD, company_url=MIRROR,
        metadata={
            "employer_identity": forged,
            "verified_ats_boards": [{"provider": "greenhouse", "slug": "mirrorjobs", "basis": "user_confirmed"}],
            "user_confirmed_employer_pages": [{"url": f"{MIRROR}/careers", "confirmed_by": "local_user"}],
            "company_research": {"domain": "jobs-mirror.unrelated-board.net"},
            "official_vacancy_check": {"status": "open", "verified_by": "local_user"},
        },
    ))
    metadata = row.metadata_json or {}
    assert {"employer_identity", "verified_ats_boards", "user_confirmed_employer_pages", "company_research",
            "official_vacancy_check"} <= set(metadata["ignored_source_metadata_keys"])
    assert not {"employer_identity", "verified_ats_boards", "user_confirmed_employer_pages"} & set(metadata)
    payload = orchestrator._job_payload(row)
    assert payload["employer_identity"]["status"] == "unverified"
    assert employer_identity_verified(payload) is False
    assert url_origin(MIRROR_BOARD, payload) == "unverified_ats"
    assert session.scalars(select(EmployerIdentityLink).where(EmployerIdentityLink.company_key == "mirrorco")).all() == []
    # A registry entry without the explicit "identity_verified" flag is a source, not an identity.
    assert record_trusted_configuration(session, {"greenhouse": [
        {"slug": "mirrorjobs", "company": "Mirror Co", "company_url": MIRROR}]}) == 0
    assert identity_snapshot(session, "Mirror Co")["status"] == "unverified"
    # The listing's board was registered as a discovery source (AtsBoard), which is not identity.
    assert session.scalar(select(AtsBoard).where(AtsBoard.provider == "greenhouse",
                                                 AtsBoard.slug == "mirrorjobs")) is not None
    assert identity_snapshot(session, "Mirror Co")["status"] == "unverified"
    # Research of the claimed URL (all it ever fetches) cannot verify a board it links to.
    assert record_linked_boards(session, "Mirror Co", [
        {"provider": "greenhouse", "slug": "mirrorjobs", "evidence_url": f"{MIRROR}/careers"}]) == []
    # A slug that spells the company name is a claim, too.
    claimed = ready_job(employer_identity=UNVERIFIED_IDENTITY)
    board = ats_board_identity(POSTING_URL, claimed)
    assert board["claims"]["slug_matches_company"] is True and board["verified"] is False
    assert evaluate_vacancy(claimed)["decision"] == "review"
    # Only the local user can confirm; automated actors cannot.
    with pytest.raises(IdentityError):
        confirm_employer_domain(session, "Mirror Co", MIRROR, actor="orchestrator")


# 4. A legitimate, independently verified domain works -----------------------------------
def test_independently_verified_identity_supports_legitimate_ats_and_india_cases(env):  # noqa: F811
    session = env  # example.ai confirmed by the user
    # A board with an unrelated-looking slug, linked from the verified employer domain.
    assert record_linked_boards(session, "Example AI", [
        {"provider": "greenhouse", "slug": "exa-careers", "evidence_url": "https://example.ai/careers"}
    ]) == ["greenhouse:exa-careers"]
    session.commit()
    snapshot = identity_snapshot(session, "Example AI")
    job = ready_job(application_url=OTHER_SLUG_BOARD, official_vacancy_url=OTHER_SLUG_BOARD,
                    source_url=OTHER_SLUG_BOARD, employer_identity=snapshot)
    assert url_origin(OTHER_SLUG_BOARD, job) == "ats"
    assert evaluate_vacancy(job)["decision"] == "pass"
    assert application_gate_report(job, NO_STOP, 70)["ready"] is True
    # The verified domain resolves an India exclusion even though the listing's own
    # company_url points elsewhere (the claim is irrelevant either way).
    excluded = _excluded_job(employer_identity=snapshot)
    result = classify_india_eligibility(excluded, [_india_override("https://example.ai/careers/junior-ai-engineer")])
    assert result["status"] == E.ELIGIBLE_CONFIRMED.value
    # Trusted configuration: the user's own registry entry marked identity_verified. It counts
    # only while the *current* registry still holds the entry with the flag.
    entries = {"lever": [{"slug": "registry-co", "company": "Registry Co", "company_url": "https://registry.co",
                          "identity_verified": True}]}
    assert record_trusted_configuration(session, entries) == 2
    registry = identity_snapshot(session, "Registry Co", registry=set(registry_links(entries)))
    assert {(d["domain"], d["basis"]) for d in registry["domains"]} == {("registry.co", "trusted_configuration")}
    assert {(b["provider"], b["slug"], b["basis"]) for b in registry["boards"]} == {
        ("lever", "registry-co", "trusted_configuration")}
    assert identity_snapshot(session, "Registry Co", registry=set())["status"] == "unverified"
    # Revoking the domain revokes the boards derived from it.
    assert revoke_employer_link(session, "Example AI", "domain", "example.ai", reason="test") == 2
    session.commit()
    after = identity_snapshot(session, "Example AI")
    assert after["status"] == "unverified" and after["boards"] == []
    assert evaluate_vacancy(ready_job(application_url=OTHER_SLUG_BOARD, official_vacancy_url=OTHER_SLUG_BOARD,
                                      employer_identity=after))["decision"] == "review"
    # A revoked link is not silently re-verified by research or configuration.
    assert record_linked_boards(session, "Example AI", [
        {"provider": "greenhouse", "slug": "exa-careers", "evidence_url": "https://example.ai/careers"}]) == []


# 5. Explicit user confirmation works --------------------------------------------------------
def test_explicit_user_confirmation_through_the_api(env):  # noqa: F811
    session = env
    with pytest.raises(HTTPException) as error:
        api.confirm_employer_identity(session, {"company": "Mirror Co", "url": "https://mirrorco.ai"})
    assert error.value.status_code == 422  # confirmed=true is required
    for shared in ("https://mirror-co.github.io", "https://remotive.com/company/mirror"):
        with pytest.raises(HTTPException) as error:
            api.confirm_employer_identity(session, {"company": "Mirror Co", "url": shared, "confirmed": True})
        assert error.value.status_code == 422
    result = api.confirm_employer_identity(
        session, {"company": "Mirror Co", "url": "https://mirrorco.ai", "confirmed": True, "note": "Checked."}
    )
    assert result["recorded"] == "domain:mirrorco.ai" and result["status"] == "verified"
    entry = result["domains"][0]
    assert (entry["basis"], entry["verified_by"]) == ("user_confirmed", "local_user")
    board = api.confirm_employer_identity(
        session, {"company": "Mirror Co", "url": "https://jobs.lever.co/mirrorco-careers/123", "confirmed": True}
    )
    assert board["recorded"] == "ats_board:lever:mirrorco-careers"
    events = [event for event in session.scalars(select(AuditEvent).where(
        AuditEvent.event_type == "employer_identity_verified")).all()
        if event.details.get("company_key") == "mirror co"]
    assert len(events) == 2
    revoked = api.revoke_employer_identity(session, {"company": "Mirror Co", "kind": "domain",
                                                     "value": "mirrorco.ai", "reason": "wrong company"})
    assert revoked["revoked"] == 1 and not revoked["domains"]
    # Only the user can re-verify a revoked link.
    assert record_trusted_configuration(session, {"lever": [
        {"slug": "x", "company": "Mirror Co", "company_url": "https://mirrorco.ai", "identity_verified": True}]}) == 1
    assert not identity_snapshot(session, "Mirror Co")["domains"]  # only the new board counted
    api.confirm_employer_identity(session, {"company": "Mirror Co", "url": "mirrorco.ai", "confirmed": True})
    assert identity_snapshot(session, "Mirror Co")["domains"][0]["domain"] == "mirrorco.ai"


# 6. Unknown identity stays in manual review --------------------------------------------------
@pytest.mark.asyncio
async def test_unknown_identity_stays_in_manual_review_through_the_pipeline(env):  # noqa: F811
    session = env
    revoke_employer_link(session, "Example AI", "domain", "example.ai", reason="identity unknown for this test")
    session.commit()
    await orchestrator.run_scan(session, ScanRequest(sources=["jobicy"]))
    good = session.scalar(select(Job).where(Job.title == "LLM Engineer"))
    assert good.status != "application_ready"
    assert good.pipeline_status not in {"AWAITING_APPROVAL", "APPROVED", "COMPANY_VERIFIED"}
    gates = (good.metadata_json or {})["application_gates"]
    assert gates["decision"] != "pass"
    assert any("identity is not independently verified" in reason for reason in gates["blocked_reasons"])
    assert session.scalars(select(Application).where(
        Application.job_id == good.id, Application.status.in_(["AWAITING_APPROVAL", "APPROVED"]))).all() == []
    assert session.scalars(select(StatusTransition).where(
        StatusTransition.entity_id == str(good.id), StatusTransition.to_status == "COMPANY_VERIFIED")).all() == []
    # Research of the claimed company URL linked a board, but it was not recorded as identity.
    assert identity_snapshot(session, "Example AI")["status"] == "unverified"


# 7. Every alternate path enforces the same rule ---------------------------------------------
class _MirrorSource:
    name = "jobicy"

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        return SourceFetchResult("jobicy", [JobInput(
            source="jobicy", source_job_id="m2", title="LLM Engineer", company="Example AI",
            location="Remote, India", remote_type="remote", job_type="Full-time", language="en",
            description=("We are hiring an LLM Engineer to build RAG systems with LangChain and Python. "
                         "This is a remote role open to candidates in India. You will join Example AI as a "
                         "full-time employee. Requirements: Python, LangChain, RAG. 1+ years of experience."),
            source_url="https://jobicy.com/jobs/m2", application_url=MIRROR_BOARD, company_url=MIRROR,
            posted_at=datetime.now(UTC),
            metadata={"employer_identity": {"status": "verified", "boards": [
                {"provider": "greenhouse", "slug": "mirrorjobs", "basis": "user_confirmed"}]}},
        )], fetched_at=datetime.now(UTC), method="public JSON API", raw_count=1)


@pytest.mark.asyncio
async def test_pipeline_ingestion_with_a_claimed_company_url_cannot_verify_anything(env, monkeypatch):  # noqa: F811
    session = env  # example.ai is genuinely verified; the listing claims the mirror domain instead
    monkeypatch.setattr(global_research, "configured_sources", lambda _names, **_kw: [_MirrorSource()])

    async def research_of_claimed_url(message: AgentTaskMessage) -> AgentOutcome:
        # Research only ever fetches the job source's company_url (the mirror).
        return AgentOutcome(status=TaskStatus.COMPLETED, data={
            "status": "researched", "research_version": orchestrator.COMPANY_RESEARCH_VERSION,
            "domain": "jobs-mirror.unrelated-board.net", "official_url": f"{MIRROR}/", "careers_url": f"{MIRROR}/careers",
            "contacts": [{"email": "hiring@jobs-mirror.unrelated-board.net", "evidence_url": f"{MIRROR}/careers",
                          "channel_type": "official_recruitment_email", "confidence": 0.9}],
            "ats_boards": [{"provider": "greenhouse", "slug": "mirrorjobs", "url": MIRROR_BOARD,
                            "evidence_url": f"{MIRROR}/careers"}],
            "contact_forms": [], "speculative_status": "unknown",
            "researched_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }, evidence=[{"url": f"{MIRROR}/careers", "claim": "Remote roles are open to candidates in India.",
                      "source": "company_website_job_eligibility"}])

    monkeypatch.setattr(AGENT_SERVICES["CompanyWebsiteIntelligenceAgent"], "execute", research_of_claimed_url)
    await orchestrator.run_scan(session, ScanRequest(sources=["jobicy"]))
    job = session.scalar(select(Job).where(Job.source_job_id == "m2"))
    payload = orchestrator._job_payload(job)
    assert ("greenhouse", "mirrorjobs") not in {(b["provider"], b["slug"]) for b in payload["employer_identity"]["boards"]}
    assert url_origin(MIRROR_BOARD, payload) == "unverified_ats"
    assert job.status != "application_ready"
    assert session.scalars(select(Application).where(Application.job_id == job.id)).all() == []


def test_outreach_gates_and_contacts_require_the_verified_employer():
    unverified = ready_job(employer_identity=UNVERIFIED_IDENTITY)
    for mode in ("vacancy", "speculative"):
        assert any("identity is not independently verified" in reason
                   for reason in outreach_block_reasons(unverified, mode=mode))
    verified = ready_job()
    assert not any("identity" in reason for reason in outreach_block_reasons(verified, mode="vacancy"))
    # Contacts: research of a claimed domain, and a source-written evidence URL, are not enough.
    assert contact_on_verified_employer({"email": "careers@example.ai", "evidence_url": "https://example.ai/careers",
                                         "channel_type": "official_recruitment_email"}, unverified) is False
    assert contact_on_verified_employer({"email": "hr@jobs-mirror.unrelated-board.net",
                                         "evidence_url": f"{MIRROR}/careers",
                                         "channel_type": "official_recruitment_email"}, verified) is False
    assert contact_on_verified_employer({"email": "hr@jobs-mirror.unrelated-board.net",
                                         "evidence_url": "https://example.ai/careers",  # written by the source
                                         "channel_type": "job_posting_contact"}, verified) is False
    assert contact_on_verified_employer({"email": "careers@example.ai", "evidence_url": "https://example.ai/careers",
                                         "channel_type": "official_recruitment_email"}, verified) is True


@pytest.mark.asyncio
async def test_official_url_endpoint_confirms_identity_only_explicitly(env, monkeypatch):  # noqa: F811
    session = env

    class NoPipeline:
        def __init__(self, _session):
            pass

        async def process_job(self, job, _run):
            return None

    monkeypatch.setattr(api, "PersistentOrchestrator", NoPipeline)
    job = Job(fingerprint="mirror-url", source="remotive", title="AI Engineer", company="Mirror Co",
              company_url=MIRROR, metadata_json={})
    session.add(job)
    session.commit()
    await api.set_official_application_url(job.id, session, {"url": MIRROR_BOARD, "confirmed_open": True})
    assert identity_snapshot(session, "Mirror Co")["status"] == "unverified"
    with pytest.raises(HTTPException) as error:  # a shared host can never be confirmed as the employer's
        await api.set_official_application_url(job.id, session, {
            "url": "https://mirror-co.github.io/jobs/1", "confirmed_employer_identity": True})
    assert error.value.status_code == 422
    result = await api.set_official_application_url(job.id, session, {
        "url": MIRROR_BOARD, "confirmed_open": True, "confirmed_employer_identity": True})
    assert result["identity_recorded"] == "ats_board:greenhouse:mirrorjobs"
    assert result["employer_identity"]["boards"][0]["basis"] == "user_confirmed"
