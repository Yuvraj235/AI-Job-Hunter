"""End-to-end pipeline test with fake sources and fake company research (no network)."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from job_hunter import orchestrator
from job_hunter.agents import AGENT_SERVICES, global_research
from job_hunter.config import get_settings
from job_hunter.database import Base, build_engine
from job_hunter.employer_identity import confirm_employer_domain
from job_hunter.models import (
    AgentTask,
    Application,
    AtsBoard,
    CandidateProfile,
    Contact,
    Job,
    SourceRun,
    StatusTransition,
    TailoredCV,
)
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, JobInput, ScanRequest, TaskStatus
from job_hunter.sources.base import SourceFetchResult
from tests.test_tailoring_and_writing import PROFILE


class FakeSource:
    name = "jobicy"

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        jobs = [
            JobInput(
                source="jobicy",
                source_job_id="1",
                title="LLM Engineer",
                company="Example AI",
                location="Remote, India",
                remote_type="remote",
                job_type="Full-time",
                language="en",
                description=(
                    "We are hiring an LLM Engineer. You will build RAG systems with LangChain and FAISS "
                    "and Python for our clinical agents. This is a remote role open to candidates in India. "
                    # Direct employment must be stated in the posting; "Full-time" alone is not evidence.
                    "You will join Example AI as a full-time employee. "
                    "Requirements: Python, LangChain, RAG. 1+ years of experience."
                ),
                source_url="https://jobicy.com/jobs/1",
                application_url="https://boards.greenhouse.io/exampleai/jobs/4012345",
                company_url="https://example.ai",
                posted_at=datetime.now(UTC),
            ),
            JobInput(
                source="jobicy",
                source_job_id="2",
                title="Machine Learning Engineer",
                company="US Only Co",
                location="Remote (US)",
                remote_type="remote",
                language="en",
                description="Build ML models with Python. You must be authorized to work in the United States.",
                source_url="https://jobicy.com/jobs/2",
            ),
            JobInput(
                source="jobicy",
                source_job_id="3",
                title="Account Executive",
                company="Sales Co",
                description="Sell our AI platform to enterprises.",
                source_url="https://jobicy.com/jobs/3",
            ),
        ]
        return SourceFetchResult("jobicy", jobs, fetched_at=datetime.now(UTC), method="public JSON API", raw_count=3)


@pytest.fixture()
def env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("PRIVATE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DISCOVERY_DEFAULT_SOURCES", "jobicy")
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("AUTO_SUBMIT_ENABLED", "false")
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    get_settings.cache_clear()
    engine = build_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
    monkeypatch.setattr(global_research, "configured_sources", lambda _names, **_kw: [FakeSource()])

    async def fake_research(message: AgentTaskMessage) -> AgentOutcome:
        return AgentOutcome(
            status=TaskStatus.COMPLETED,
            data={
                "status": "researched",
                "research_version": orchestrator.COMPANY_RESEARCH_VERSION,
                "domain": "example.ai",
                "official_url": "https://example.ai/",
                "researched_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "careers_url": "https://example.ai/careers",
                "contacts": [
                    {
                        "email": "careers@example.ai",
                        "evidence_url": "https://example.ai/careers",
                        "source_type": "generic_company_contact",
                        "channel_type": "official_recruitment_email",
                        "rank": 1,
                        "confidence": 0.9,
                    }
                ],
                "contact_forms": [],
                # The greenhouse board is linked from the (user-confirmed) employer domain.
                "ats_boards": [
                    {"provider": "greenhouse", "slug": "exampleai",
                     "url": "https://boards.greenhouse.io/exampleai", "evidence_url": "https://example.ai/careers"}
                ],
                "speculative_status": "unknown",
                "is_startup": True,
                "company_size": 30,
                "company_stage": "seed",
            },
            evidence=[
                {
                    "url": "https://example.ai/product",
                    "claim": "Example AI builds LLM agents that summarise clinical notes for hospitals.",
                    "source": "company_website_ai_ml",
                }
            ],
        )

    monkeypatch.setattr(AGENT_SERVICES["CompanyWebsiteIntelligenceAgent"], "execute", fake_research)

    async def fake_verify(provider, slug, url="", posting_id=""):
        return {"status": "open", "checked_url": url, "evidence": "listed", "checked_at": "now"}

    monkeypatch.setattr(orchestrator, "verify_vacancy", fake_verify)
    with factory() as session:
        session.add(CandidateProfile(id=1, full_name=PROFILE["full_name"], resume_hash="h",
                                     resume_path="resumes/x.pdf", payload=PROFILE))
        # The user independently confirmed Example AI's domain (the job source's company_url
        # alone would only be a claim).
        confirm_employer_domain(session, "Example AI", "https://example.ai")
        session.commit()
        yield session
    engine.dispose()
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_scan_prepares_packet_for_eligible_job_and_never_submits(env, tmp_path):
    session = env
    response = await orchestrator.run_scan(session, ScanRequest(sources=["jobicy"]))

    titles = {job.title: job for job in session.query(Job).all()}
    assert "Account Executive" not in titles  # filtered before the cap
    assert response.discovered == 2 and response.eligible == 1 and response.rejected == 1

    good = titles["LLM Engineer"]
    assert good.eligibility_status == "ELIGIBLE_CONFIRMED"
    assert good.eligibility_confidence >= 0.9
    assert good.official_vacancy_status == "open"
    assert good.score >= 70, good.match_details
    assert good.pipeline_status == "AWAITING_APPROVAL"
    assert good.status == "application_ready"

    bad = titles["Machine Learning Engineer"]
    assert bad.eligibility_status == "INELIGIBLE"
    assert bad.pipeline_status == "REJECTED"

    packet = session.query(Application).filter_by(job_id=good.id, channel="official_application_url").one()
    assert packet.status == "AWAITING_APPROVAL"
    assert packet.submitted_at is None and packet.authorized_at is None
    assert "summarise clinical notes" in packet.cover_letter
    tailored = session.get(TailoredCV, packet.tailored_cv_id)
    assert tailored.truth_check["passed"] is True
    assert (tmp_path / tailored.pdf_path).is_file()

    email = session.query(Application).filter_by(job_id=good.id, channel="local_email_draft").one()
    assert email.recipient == "careers@example.ai"
    assert email.sent_at is None

    assert session.query(AtsBoard).filter_by(provider="greenhouse", slug="exampleai").count() == 1
    assert session.query(Contact).filter_by(email="careers@example.ai").one().rank == 1
    run = session.query(SourceRun).one()
    assert run.ok and run.filtered_irrelevant == 1 and run.selected == 2
    transitions = [row.to_status for row in session.query(StatusTransition).filter_by(entity_type="job", entity_id=str(good.id))]
    assert transitions[:2] == ["COMPANY_VERIFIED", "ELIGIBLE"]
    assert "AWAITING_APPROVAL" in transitions
    # Task logs do not store a copy of the CV.
    task = session.query(AgentTask).filter_by(agent_name="CVMatchingAgent").first()
    assert task.input_payload["payload"]["profile"]["omitted"] is True

    # A second scan never duplicates packets or overwrites one awaiting approval.
    await orchestrator.run_scan(session, ScanRequest(sources=["jobicy"]))
    assert session.query(Application).filter_by(job_id=good.id).count() == 2
    assert session.query(Job).count() == 2


@pytest.mark.asyncio
async def test_emergency_stop_halts_processing(env):
    from job_hunter.models import AppSetting

    session = env
    session.add(AppSetting(key="emergency_stop", value={"enabled": True}))
    session.commit()
    await orchestrator.run_scan(session, ScanRequest(sources=["jobicy"]))
    assert session.query(Job).count() == 0
    assert session.query(Application).count() == 0


@pytest.mark.asyncio
async def test_agent_retry_and_contract_failures_are_recorded(env, monkeypatch):
    session = env
    calls = {"n": 0}

    async def flaky(message):
        calls["n"] += 1
        raise RuntimeError("temporary outage")

    agent = AGENT_SERVICES["GlobalJobResearcher"]
    monkeypatch.setattr(agent, "execute", flaky)
    monkeypatch.setattr(orchestrator.asyncio, "sleep", lambda *_a, **_k: _noop())
    run = orchestrator.PersistentOrchestrator(session)
    from uuid import uuid4

    outcome = await run.run_agent("GlobalJobResearcher", {"sources": ["jobicy"]}, job_id=None,
                                  correlation_id=uuid4(), task_type="t")
    assert outcome.status == TaskStatus.FAILED
    assert calls["n"] == agent.max_attempts == 2
    row = session.query(AgentTask).filter_by(task_type="t").one()
    assert row.status == "failed" and "temporary outage" in row.error and row.attempt == 2

    async def bad_output(message):
        return AgentOutcome(status=TaskStatus.COMPLETED, data={"score": 500})

    monkeypatch.setattr(AGENT_SERVICES["CVMatchingAgent"], "execute", bad_output)
    outcome = await run.run_agent("CVMatchingAgent", {"job": {}, "profile": {}}, job_id=None,
                                  correlation_id=uuid4(), task_type="contract")
    assert outcome.status == TaskStatus.FAILED
    assert "contract" in outcome.reason
    invalid_input = await run.run_agent("CVMatchingAgent", {"profile": {}}, job_id=None,
                                        correlation_id=uuid4(), task_type="bad_input")
    assert invalid_input.status == TaskStatus.FAILED and "Input contract" in invalid_input.reason


async def _noop():
    return None


def test_fingerprint_deduplicates_case_and_spacing():
    a = JobInput(source="a", title="ML  Engineer", company="Example AI", location="Remote", source_url="https://a/1")
    b = JobInput(source="b", title="ml engineer", company="example ai", location="remote", source_url="https://b/2")
    assert orchestrator.fingerprint_job(a) == orchestrator.fingerprint_job(b)


@pytest.mark.asyncio
async def test_packet_is_withdrawn_when_gates_later_fail(env):
    session = env
    await orchestrator.run_scan(session, ScanRequest(sources=["jobicy"]))
    good = session.query(Job).filter_by(title="LLM Engineer").one()
    packet = session.query(Application).filter_by(job_id=good.id, channel="official_application_url").one()
    assert packet.status == "AWAITING_APPROVAL"
    # The employer's own posting turns out to be US-only.
    good.description = "Build RAG systems with LangChain. You must be authorized to work in the United States."
    good.location = "Remote - US"
    session.commit()
    await orchestrator.PersistentOrchestrator(session).process_job(good, orchestrator.uuid4())
    session.refresh(packet)
    assert good.eligibility_status == "INELIGIBLE"
    assert packet.status == "DISMISSED"
    assert "Withdrawn automatically" in packet.next_action


@pytest.mark.asyncio
async def test_rescan_never_overwrites_official_posting_data_or_revives_user_dismissals(env):
    session = env
    await orchestrator.run_scan(session, ScanRequest(sources=["jobicy"]))
    good = session.query(Job).filter_by(title="LLM Engineer").one()
    # Simulate an official posting that is US-only, linked by the company-first lookup.
    good.metadata_json = {**good.metadata_json, "aggregator_listing": {"location": "Remote, India"}}
    good.location = "Remote - US"
    good.description = "Build RAG systems with LangChain. You must be authorized to work in the United States."
    session.commit()
    await orchestrator.run_scan(session, ScanRequest(sources=["jobicy"]))
    session.refresh(good)
    assert good.location == "Remote - US"  # the aggregator copy did not overwrite it
    assert good.eligibility_status == "INELIGIBLE"
    assert good.metadata_json["aggregator_listing"]["location"] == "Remote, India"
    packet = session.query(Application).filter_by(job_id=good.id, channel="official_application_url").one()
    assert packet.status == "DISMISSED"

    # A packet the user dismissed is never revived automatically.
    good.location, good.description = "Remote, India", (
        "Remote role open to candidates in India. Full-time employee position. "
        "Requirements: 0-1 years of experience with Python, LangChain, RAG."
    )
    packet.result = {**packet.result, "withdrawn_by_system": False}
    session.commit()
    await orchestrator.PersistentOrchestrator(session).process_job(good, orchestrator.uuid4())
    session.refresh(packet)
    assert packet.status == "DISMISSED"
    assert good.status == "dismissed_by_user"
