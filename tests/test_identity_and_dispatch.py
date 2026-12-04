"""Regression tests for the second Codex review (P0): employer identity trust and the
serialized email send / withdrawal state machine.

Everything runs locally: temporary SQLite databases (a real file for the concurrency tests, so
two sessions contend for the same write lock), mocked Gmail transport, and threading events or
barriers for ordering. Nothing waits on wall-clock time; ``timeout`` arguments only stop a broken
test from hanging.
"""

from __future__ import annotations

import dataclasses
import json
import queue
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from alembic import command
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from job_hunter import api, orchestrator
from job_hunter.agents import AGENT_SERVICES, global_research
from job_hunter.agents.outreach import contact_on_verified_employer
from job_hunter.config import Settings
from job_hunter.database import Base, build_engine
from job_hunter.email_dispatch import (
    DispatchAuthorization,
    DispatchRefused,
    recover_stale_dispatches,
    reserve_email_dispatch,
    withdraw_application,
)
from job_hunter.employer_identity import (
    IdentityError,
    confirm_employer_domain,
    identity_snapshot,
    record_linked_boards,
    record_trusted_configuration,
    revoke_employer_link,
)
from job_hunter.gmail import GMAIL_COMPOSE_SCOPE, GmailDraftClient, GmailIntegrationError
from job_hunter.models import (
    Application,
    AtsBoard,
    AuditEvent,
    EmailDispatch,
    EmployerIdentityLink,
    Job,
    StatusTransition,
)
from job_hunter.outreach_policy import outreach_block_reasons
from job_hunter.permissions import OutboundAction, PermissionGuard, revoke_approvals
from job_hunter.policy import application_gate_report, classify_india_eligibility
from job_hunter.provenance import now_iso
from job_hunter.schemas import (
    AgentOutcome,
    AgentTaskMessage,
    ApprovalRequest,
    EligibilityStatus,
    JobInput,
    PipelineStatusUpdate,
    ScanRequest,
    TaskStatus,
)
from job_hunter.sources.base import SourceFetchResult
from job_hunter.statuses import ApplicationStatus, InvalidTransition, transition_application
from job_hunter.vacancy import (
    ats_board_identity,
    employer_identity_verified,
    evaluate_vacancy,
    is_employer_owned_url,
    url_origin,
)
from tests.p0_fixtures import POSTING_URL, UNVERIFIED_IDENTITY, ready_job
from tests.test_migrations_and_research import _alembic
from tests.test_orchestrator_pipeline import env  # noqa: F401 - pytest fixture

E = EligibilityStatus
NO_STOP = {"emergency_stop": False}
WAIT = 10  # seconds; only a guard against a hung test, never used for ordering

MIRROR = "https://jobs-mirror.example.net"  # a domain a malicious listing claims as the employer's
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
        {"company_research": {"domain": "jobs-mirror.example.net", "official_url": MIRROR}},
        {"company_domain": "jobs-mirror.example.net"},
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
        "domains": [{"domain": "jobs-mirror.example.net", "basis": "job_source"},
                    {"domain": "jobs-mirror.example.net", "basis": "company_url"}],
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
                    metadata={"company_research": {"domain": "jobs-mirror.example.net", "ats_boards": [
                        {"provider": "greenhouse", "slug": "mirrorjobs", "evidence_url": f"{MIRROR}/careers"}]}})
    assert url_origin(MIRROR_BOARD, job) == "unverified_ats"
    vacancy = evaluate_vacancy(job)
    assert vacancy["decision"] == "review"
    assert application_gate_report(job, NO_STOP, 70)["ready"] is False


# 3. A source-supplied domain cannot establish identity by itself --------------------------
def test_source_supplied_domain_and_trust_metadata_cannot_establish_identity(env):  # noqa: F811
    session = env
    worker = orchestrator.PersistentOrchestrator(session)
    forged = {"status": "verified", "domains": [{"domain": "jobs-mirror.example.net", "basis": "user_confirmed"}],
              "boards": []}
    row, *_ = worker._upsert_job(JobInput(
        source="jobicy", source_job_id="m1", title="Junior AI Engineer", company="Mirror Co",
        description="Remote worldwide except India.", location="Worldwide", remote_type="remote",
        source_url="https://jobicy.com/jobs/m1", application_url=MIRROR_BOARD, company_url=MIRROR,
        metadata={
            "employer_identity": forged,
            "verified_ats_boards": [{"provider": "greenhouse", "slug": "mirrorjobs", "basis": "user_confirmed"}],
            "user_confirmed_employer_pages": [{"url": f"{MIRROR}/careers", "confirmed_by": "local_user"}],
            "company_research": {"domain": "jobs-mirror.example.net"},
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
    ]) == ["greenhouse:exacareers"]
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
    # Trusted configuration: the user's own registry entry marked identity_verified.
    assert record_trusted_configuration(session, {"lever": [
        {"slug": "registry-co", "company": "Registry Co", "company_url": "https://registry.co",
         "identity_verified": True}]}) == 2
    registry = identity_snapshot(session, "Registry Co")
    assert {(d["domain"], d["basis"]) for d in registry["domains"]} == {("registry.co", "trusted_configuration")}
    assert {(b["provider"], b["slug"], b["basis"]) for b in registry["boards"]} == {
        ("lever", "registryco", "trusted_configuration")}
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
    assert board["recorded"] == "ats_board:lever:mirrorcocareers"
    events = session.scalars(select(AuditEvent).where(AuditEvent.event_type == "employer_identity_verified",
                                                      AuditEvent.entity_id == "mirrorco")).all()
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
            "domain": "jobs-mirror.example.net", "official_url": f"{MIRROR}/", "careers_url": f"{MIRROR}/careers",
            "contacts": [{"email": "hiring@jobs-mirror.example.net", "evidence_url": f"{MIRROR}/careers",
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
    assert contact_on_verified_employer({"email": "hr@jobs-mirror.example.net",
                                         "evidence_url": f"{MIRROR}/careers",
                                         "channel_type": "official_recruitment_email"}, verified) is False
    assert contact_on_verified_employer({"email": "hr@jobs-mirror.example.net",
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


# ======================================================================================
# Serialized email send / withdrawal
# ======================================================================================
MATCHING_DRAFT = {
    "message_id": "message-1", "recipients": ["careers@example.ai"], "cc": [], "bcc": [],
    "to_header": ["careers@example.ai"], "cc_headers": [], "bcc_headers": [], "subject": "Hello",
    "body": "Body\n", "attachments": [], "unexpected_mime_parts": [],
}


class FakeGmail:
    """The mocked Gmail API behind the real ``GmailDraftClient.send_draft``."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.sends: list[str] = []
        self.entered = threading.Event()  # set when a send request reaches the provider
        self.release = threading.Event()  # the provider answers only once this is set
        self.release.set()
        self.respond = lambda request: httpx.Response(
            200, json={"id": "m-1", "threadId": "t-1", "labelIds": ["SENT"]})
        self.draft_still_exists = False
        self.labels: list[str] | None = None
        self.before_send = None  # optional hook in get_draft_message
        self._lock = threading.Lock()

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/drafts/send"):
            with self._lock:
                self.sends.append(json.loads(request.content)["id"])
            self.entered.set()
            assert self.release.wait(WAIT), "provider was never released"
            return self.respond(request)
        return httpx.Response(200, json={"access_token": "a", "expires_in": 3600})

    def client(self) -> GmailDraftClient:
        gmail = self

        class Client(GmailDraftClient):
            def get_draft_message(self, draft_id: str) -> dict:
                if gmail.before_send is not None:
                    gmail.before_send()
                return dict(MATCHING_DRAFT)

            def draft_exists(self, draft_id: str) -> bool:
                return gmail.draft_still_exists

            def message_labels(self, message_id: str):
                return gmail.labels

        return Client(self.settings, client=httpx.Client(transport=httpx.MockTransport(self.handler)))


@pytest.fixture()
def mail(tmp_path: Path, monkeypatch):
    """A file-backed SQLite database (so separate sessions really contend for the write lock)
    with one approved outreach email. Outbound switches are opened only inside this test
    process, against the mocked Gmail transport."""
    engine = build_engine(f"sqlite:///{tmp_path / 'dispatch.sqlite3'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
    settings = Settings(_env_file=None, private_data_dir=tmp_path, dry_run=False, email_send_enabled=True,
                        google_oauth_client_id="c", google_oauth_client_secret="s")
    monkeypatch.setattr(api, "get_settings", lambda: settings)
    GmailDraftClient(settings)._save_token({"refresh_token": "r", "scope": GMAIL_COMPOSE_SCOPE, "access_token": "a",
                                            "expires_at": 9999999999})
    with factory() as session:
        job = Job(fingerprint="dispatch", source="greenhouse", title="AI Engineer", company="Example AI",
                  eligibility_status="ELIGIBLE_CONFIRMED", score=88, pipeline_status="AWAITING_APPROVAL",
                  application_url=POSTING_URL)
        session.add(job)
        session.flush()
        email = Application(job_id=job.id, channel="local_email_draft", status="AWAITING_APPROVAL",
                            subject="Hello", body="Body", recipient="careers@example.ai", gmail_draft_id="draft-1",
                            result={"recipient": "careers@example.ai", "evidence_url": "https://example.ai/careers",
                                    "gmail_draft_id": "draft-1"})
        session.add(email)
        confirm_employer_domain(session, "Example AI", "https://example.ai")  # the user's confirmation
        session.commit()
        api.approve_application(email.id, ApprovalRequest(action="email_send"), session)
        app_id, job_id = email.id, job.id
    gmail = FakeGmail(settings)
    monkeypatch.setattr(api, "GmailDraftClient", lambda _settings: gmail.client())
    yield SimpleNamespace(factory=factory, settings=settings, app_id=app_id, job_id=job_id, gmail=gmail)
    engine.dispose()


def _send(mail) -> dict:
    with mail.factory() as session:
        return api.send_application_email(mail.app_id, session)


def _in_thread(fn, *args, done: queue.Queue | None = None):
    outcome: dict[str, Any] = {}

    def run():
        try:
            outcome["value"] = fn(*args)
        except BaseException as exc:  # noqa: BLE001 - surfaced to the test
            outcome["error"] = exc
        if done is not None:
            done.put(outcome)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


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


def _reserve(mail, session) -> DispatchAuthorization:
    return reserve_email_dispatch(session, mail.app_id, content_hash_fn=api._application_content_hash,
                                  settings=mail.settings)


def test_happy_path_records_a_full_audit_trail(mail):
    assert _send(mail) == {"id": mail.app_id, "sent": True, "gmail_message_id": "m-1"}
    state = _state(mail)
    assert state.status == "SENT" and state.sent_at is not None
    assert state.dispatches == [(1, "dispatched")]
    kinds = [kind for kind, _ in state.events]
    for expected in ("approval_recorded", "email_dispatch_reserved", "email_dispatch_started", "email_sent"):
        assert expected in kinds
    assert kinds.index("email_dispatch_reserved") < kinds.index("email_dispatch_started") < kinds.index("email_sent")
    assert mail.gmail.sends == ["draft-1"]


# 1. Withdrawal wins before reservation: no provider call ----------------------------------
def test_withdrawal_before_reservation_prevents_any_provider_call(mail, monkeypatch):
    at_reserve, go = threading.Event(), threading.Event()
    real_reserve = api.reserve_email_dispatch

    def reserve_after_withdrawal(*args, **kwargs):
        at_reserve.set()  # the send request has already read the packet as APPROVED (stale)
        assert go.wait(WAIT)
        return real_reserve(*args, **kwargs)

    monkeypatch.setattr(api, "reserve_email_dispatch", reserve_after_withdrawal)
    thread, outcome = _in_thread(_send, mail)
    assert at_reserve.wait(WAIT)
    with mail.factory() as session:
        withdrawal = api.withdraw_application_packet(mail.app_id, session, {"reason": "Changed my mind."})
    assert withdrawal["prevented"] is True and withdrawal["state"] == "DISMISSED"
    go.set()
    thread.join(WAIT)
    assert isinstance(outcome.get("error"), HTTPException) and outcome["error"].status_code == 409
    assert mail.gmail.sends == []
    state = _state(mail)
    assert state.status == "DISMISSED" and state.sent_at is None and state.dispatches == []
    assert state.approved is False
    assert any(kind == "application_withdrawn" and details["prevented"] is True for kind, details in state.events)
    assert any(kind == "email_dispatch_refused" and details["stage"] == "reserve" for kind, details in state.events)


# 2. Reservation wins first: withdrawal never falsely claims prevention ---------------------
def test_withdrawal_after_reservation_but_before_handoff_cancels_truthfully(mail, monkeypatch):
    reserved, go = threading.Event(), threading.Event()
    real_reserve = api.reserve_email_dispatch

    def reserve_then_pause(*args, **kwargs):
        authorization = real_reserve(*args, **kwargs)
        reserved.set()
        assert go.wait(WAIT)
        return authorization

    monkeypatch.setattr(api, "reserve_email_dispatch", reserve_then_pause)
    thread, outcome = _in_thread(_send, mail)
    assert reserved.wait(WAIT)
    with mail.factory() as session:
        withdrawal = api.withdraw_application_packet(mail.app_id, session, {"reason": "Wrong recipient."})
    # Nothing has reached Gmail yet, so prevention is true and must hold.
    assert withdrawal["prevented"] is True and "before the provider was called" in withdrawal["detail"]
    go.set()
    thread.join(WAIT)
    assert isinstance(outcome.get("error"), HTTPException) and outcome["error"].status_code == 409
    assert mail.gmail.sends == []
    state = _state(mail)
    assert state.status == "DISMISSED" and state.dispatches == [(1, "cancelled")]
    assert any(kind == "email_dispatch_cancelled" and details["provider_called"] is False
               for kind, details in state.events)


def test_withdrawal_after_handoff_reports_it_cannot_be_recalled(mail):
    mail.gmail.release.clear()
    thread, outcome = _in_thread(_send, mail)
    assert mail.gmail.entered.wait(WAIT)  # the request is now with the provider
    with mail.factory() as session:
        withdrawal = api.withdraw_application_packet(mail.app_id, session, {"reason": "Too late?"})
    assert withdrawal["prevented"] is False and withdrawal["state"] == "SENDING"
    assert "cannot be recalled" in withdrawal["detail"]
    mail.gmail.release.set()
    thread.join(WAIT)
    assert outcome["value"]["sent"] is True
    state = _state(mail)
    assert state.status == "SENT" and state.dispatches == [(1, "dispatched")]
    assert state.rows[0].withdrawal_requested_at is not None
    assert "could not be prevented" in state.rows[0].outcome_note
    assert any(kind == "withdrawal_after_dispatch" and details["prevented"] is False for kind, details in state.events)
    assert not any(kind == "application_withdrawn" and details.get("prevented") for kind, details in state.events)
    assert state.approved is False  # approvals revoked so nothing further is sent


def test_withdrawal_during_handoff_then_provider_refusal_dismisses(mail):
    mail.gmail.release.clear()
    mail.gmail.respond = lambda request: httpx.Response(429, json={})
    thread, outcome = _in_thread(_send, mail)
    assert mail.gmail.entered.wait(WAIT)
    with mail.factory() as session:
        assert api.withdraw_application_packet(mail.app_id, session, {})["prevented"] is False
    mail.gmail.release.set()
    thread.join(WAIT)
    assert outcome["error"].status_code == 502 and outcome["error"].detail["sent"] is False
    state = _state(mail)
    assert state.status == "DISMISSED" and state.dispatches == [(1, "failed")]


# 3. Concurrent sends cannot dispatch twice ------------------------------------------------
def test_concurrent_sends_dispatch_exactly_once(mail, monkeypatch):
    barrier = threading.Barrier(2)
    real_reserve = api.reserve_email_dispatch

    def reserve_together(*args, **kwargs):
        barrier.wait(WAIT)  # both requests have read APPROVED before either reserves
        return real_reserve(*args, **kwargs)

    monkeypatch.setattr(api, "reserve_email_dispatch", reserve_together)
    mail.gmail.release.clear()  # the winner stays inside the provider until the loser is done
    done: queue.Queue = queue.Queue()
    threads = [_in_thread(_send, mail, done=done)[0] for _ in range(2)]
    loser = done.get(timeout=WAIT)
    assert isinstance(loser.get("error"), HTTPException) and loser["error"].status_code == 409
    mail.gmail.release.set()
    winner = done.get(timeout=WAIT)
    for thread in threads:
        thread.join(WAIT)
    assert winner["value"]["sent"] is True
    assert mail.gmail.sends == ["draft-1"]
    state = _state(mail)
    assert state.status == "SENT" and state.dispatches == [(1, "dispatched")]
    assert sum(kind == "email_dispatch_refused" and details["code"] == "in_progress"
               for kind, details in state.events) == 1


def test_database_allows_only_one_active_dispatch_per_email(mail):
    with mail.factory() as session:
        _reserve(mail, session)
        now = datetime.now(UTC)
        session.add(EmailDispatch(application_id=mail.app_id, attempt=2, state="reserved", reservation_token="x" * 32,
                                  reserved_at=now, lease_expires_at=now + timedelta(minutes=5)))
        with pytest.raises(IntegrityError):
            session.commit()


# 4. Exceptions leave a recoverable, auditable state ---------------------------------------
def test_unknown_provider_outcome_becomes_uncertain_and_is_reconciled_not_retried(mail):
    def timeout(request):
        raise httpx.ReadTimeout("timed out", request=request)

    mail.gmail.respond = timeout
    with pytest.raises(HTTPException) as error:
        _send(mail)
    assert error.value.status_code == 502 and error.value.detail["sent"] == "unknown"
    state = _state(mail)
    assert state.status == "SEND_UNCERTAIN" and state.dispatches == [(1, "uncertain")]
    assert any(kind == "email_dispatch_outcome_uncertain" for kind, _ in state.events)
    # Never retried blindly, even after a restart.
    with pytest.raises(HTTPException) as error:
        _send(mail)
    assert error.value.status_code == 409 and mail.gmail.sends == ["draft-1"]
    # Gmail shows the message as sent: reconcile records it (read-only lookups).
    mail.gmail.labels = ["SENT"]
    with mail.factory() as session:
        result = api.reconcile_application_send(mail.app_id, session)
    assert result["resolved"] is True and result["outcome"] == "sent"
    state = _state(mail)
    assert state.status == "SENT" and state.dispatches == [(1, "dispatched")] and mail.gmail.sends == ["draft-1"]


def test_definitive_provider_refusal_returns_to_approved_and_retries_once(mail):
    mail.gmail.respond = lambda request: httpx.Response(403, json={})
    with pytest.raises(HTTPException) as error:
        _send(mail)
    assert error.value.detail["sent"] is False
    state = _state(mail)
    assert state.status == "APPROVED" and state.dispatches == [(1, "failed")]
    assert any(kind == "email_dispatch_failed_not_sent" for kind, _ in state.events)
    mail.gmail.respond = lambda request: httpx.Response(200, json={"id": "m-2", "threadId": "t", "labelIds": ["SENT"]})
    assert _send(mail)["sent"] is True
    assert _state(mail).dispatches == [(1, "failed"), (2, "dispatched")]


def test_exception_before_handoff_releases_the_reservation(mail):
    def crash():
        raise RuntimeError("worker crashed before dispatch")

    mail.gmail.before_send = crash
    with pytest.raises(RuntimeError):
        _send(mail)
    state = _state(mail)
    assert state.status == "APPROVED" and state.dispatches == [(1, "aborted")] and mail.gmail.sends == []
    assert any(kind == "email_dispatch_aborted" and details["provider_called"] is False
               for kind, details in state.events)
    mail.gmail.before_send = None
    assert _send(mail)["sent"] is True


def test_process_crash_after_reservation_is_recovered_as_not_sent(mail):
    with mail.factory() as session:
        stale = _reserve(mail, session)  # ...and the process dies here
    with pytest.raises(HTTPException) as error:
        _send(mail)  # the lease is still live: no second reservation
    assert error.value.status_code == 409
    with mail.factory() as session:
        counts = recover_stale_dispatches(session, now=datetime.now(UTC) + timedelta(minutes=6))
    assert counts == {"expired_not_sent": 1, "uncertain": 0}
    assert _state(mail).status == "APPROVED"
    with mail.factory() as session:  # the dead worker's reservation can never begin now
        with pytest.raises(DispatchRefused):
            dataclasses.replace(stale, session=session).begin()
    assert _send(mail)["sent"] is True
    assert _state(mail).dispatches == [(1, "expired"), (2, "dispatched")] and mail.gmail.sends == ["draft-1"]


def test_process_crash_after_handoff_becomes_uncertain_and_needs_a_human(mail):
    with mail.factory() as session:
        authorization = _reserve(mail, session)
        authorization.begin()  # dispatching; the process dies before recording the outcome
    with mail.factory() as session:
        counts = recover_stale_dispatches(session, now=datetime.now(UTC) + timedelta(minutes=11))
    assert counts == {"expired_not_sent": 0, "uncertain": 1}
    assert _state(mail).status == "SEND_UNCERTAIN"
    with pytest.raises(HTTPException):
        _send(mail)
    assert mail.gmail.sends == []
    with mail.factory() as session:
        resolved = api.resolve_application_send(mail.app_id, session, {"outcome": "not_sent", "note": "Not in Sent."})
    assert resolved["state"] == "AWAITING_APPROVAL"
    state = _state(mail)
    assert state.approved is False  # a fresh approval is required before any retry
    with pytest.raises(HTTPException) as error:
        _send(mail)
    assert error.value.status_code == 409
    with mail.factory() as session:
        api.approve_application(mail.app_id, ApprovalRequest(action="email_send"), session)
    assert _send(mail)["sent"] is True


# 5. Restart / retry does not duplicate ----------------------------------------------------
def test_retries_after_success_never_dispatch_again(mail):
    assert _send(mail)["sent"] is True
    for _ in range(2):  # each call uses a new session, as after a restart
        assert _send(mail) == {"id": mail.app_id, "sent": True, "already_sent": True}
    with mail.factory() as session:
        with pytest.raises(DispatchRefused) as refused:
            _reserve(mail, session)
        assert refused.value.code == "already_sent"
        # Even if something forced the status back, the dispatched row blocks a new reservation.
        application = session.get(Application, mail.app_id)
        application.status, application.sent_at = "APPROVED", None
        session.commit()
        with pytest.raises(DispatchRefused) as refused:
            _reserve(mail, session)
        assert refused.value.code in {"in_progress", "denied"}
    assert mail.gmail.sends == ["draft-1"]


def test_a_reservation_cannot_be_used_twice(mail):
    with mail.factory() as session:
        authorization = _reserve(mail, session)
        client = mail.gmail.client()
        client.send_draft("draft-1", authorization=authorization)
        with pytest.raises(GmailIntegrationError):
            client.send_draft("draft-1", authorization=authorization)
        with pytest.raises(DispatchRefused):
            dataclasses.replace(authorization, begun=False).begin()
    assert mail.gmail.sends == ["draft-1"]


# 6. Stale approval or permission snapshots cannot authorize --------------------------------
def test_stale_permission_snapshot_cannot_authorize_a_send(mail):
    with mail.factory() as session:
        application = session.get(Application, mail.app_id)
        snapshot = PermissionGuard(mail.settings, session).check(
            OutboundAction.EMAIL_SEND, entity_type="application", entity_id=mail.app_id,
            content_hash=api._application_content_hash(application, session))
        assert snapshot.allowed is True  # allowed *at that moment*
        withdraw_application(session, mail.app_id, reason="withdrawn", actor="local_user")
        client = mail.gmail.client()
        with pytest.raises(GmailIntegrationError):
            client.send_draft("draft-1", authorization=snapshot)
        with pytest.raises(DispatchRefused):
            _reserve(mail, session)
    assert mail.gmail.sends == []


@pytest.mark.parametrize("change", ["revoke", "edit", "emergency_stop", "expire", "new_draft"])
def test_authorization_is_rechecked_at_the_dispatch_boundary(mail, change):
    with mail.factory() as session:
        authorization = _reserve(mail, session)
    with mail.factory() as other:  # a different session changes durable state after the reservation
        application = other.get(Application, mail.app_id)
        if change == "revoke":
            revoke_approvals(other, entity_type="application", entity_id=mail.app_id, reason="revoked", actor="user")
        elif change == "edit":
            application.body = "Edited after approval"
        elif change == "emergency_stop":
            api.set_emergency_stop(True, other)
        elif change == "expire":
            row = other.scalar(select(EmailDispatch).where(EmailDispatch.application_id == mail.app_id))
            row.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        elif change == "new_draft":
            application.gmail_draft_id = "draft-2"
        other.commit()
    with mail.factory() as session:
        client = mail.gmail.client()
        with pytest.raises(DispatchRefused) as refused:
            client.send_draft("draft-1", authorization=dataclasses.replace(authorization, session=session))
    assert refused.value.code == "denied"
    assert mail.gmail.sends == []
    state = _state(mail)
    assert state.dispatches == [(1, "aborted")] and state.status in {"APPROVED", "AWAITING_APPROVAL"}
    assert any(kind == "email_dispatch_aborted" for kind, _ in state.events)


def test_email_to_an_unverified_employer_is_never_sent(mail):
    """An email approved under the old rule (recipient from research of a claimed company URL)
    is refused at reservation once identity is required: nothing reaches Gmail."""
    with mail.factory() as session:
        revoke_employer_link(session, "Example AI", "domain", "example.ai", reason="not the employer")
        session.commit()
    with pytest.raises(HTTPException) as error:
        _send(mail)
    assert error.value.status_code == 403
    assert any("identity is not independently verified" in reason for reason in error.value.detail["blocked"])
    assert mail.gmail.sends == [] and _state(mail).dispatches == []


def test_recipient_must_be_published_by_the_verified_employer(mail):
    with mail.factory() as session:
        application = session.get(Application, mail.app_id)
        # A source-written contact: the evidence URL claims the employer's site, the address does not.
        application.recipient = "hr@jobs-mirror.example.net"
        application.result = {**application.result, "recipient": "hr@jobs-mirror.example.net",
                              "channel_type": "job_posting_contact"}
        session.commit()
        api.approve_application(mail.app_id, ApprovalRequest(action="email_send"), session)
        with pytest.raises(DispatchRefused) as refused:
            _reserve(mail, session)
    assert "not published by the independently verified employer" in " ".join(refused.value.reasons)
    assert mail.gmail.sends == []


def test_identity_revoked_after_reservation_aborts_at_the_boundary(mail):
    with mail.factory() as session:
        authorization = _reserve(mail, session)
    with mail.factory() as other:
        revoke_employer_link(other, "Example AI", "domain", "example.ai", reason="revoked")
        other.commit()
    with mail.factory() as session:
        with pytest.raises(DispatchRefused):
            mail.gmail.client().send_draft("draft-1", authorization=dataclasses.replace(authorization, session=session))
    assert mail.gmail.sends == [] and _state(mail).dispatches == [(1, "aborted")]


# 7. The API, the Gmail client and the other writers enforce the same rules ----------------
def test_gmail_client_refuses_forged_or_mismatched_authorizations(mail):
    with mail.factory() as session:
        real = _reserve(mail, session)
        client = mail.gmail.client()
        forged = dataclasses.replace(real, token="f" * 32)
        with pytest.raises(DispatchRefused) as refused:
            client.send_draft("draft-1", authorization=forged)
        assert refused.value.code == "unknown_reservation"
        with pytest.raises(DispatchRefused):
            client.send_draft("draft-1", authorization=dataclasses.replace(real, dispatch_id=real.dispatch_id + 99))
        with pytest.raises(GmailIntegrationError):
            client.send_draft("draft-2", authorization=real)
        assert mail.gmail.sends == []
        assert client.send_draft("draft-1", authorization=real)["message_id"] == "m-1"


def test_other_writers_cannot_bypass_the_state_machine(mail):
    with mail.factory() as session:
        _reserve(mail, session)
        application = session.get(Application, mail.app_id)
        # The generic transition table cannot move an email out of (or into) SENDING/SENT.
        for target in (ApplicationStatus.SENT, ApplicationStatus.APPROVED, ApplicationStatus.CLOSED):
            with pytest.raises(InvalidTransition):
                transition_application(session, application, target)
        session.rollback()
        # Approve / review / form-result cannot touch an email that is being dispatched.
        with pytest.raises(HTTPException) as error:
            api.approve_application(mail.app_id, ApprovalRequest(action="email_send"), session)
        assert error.value.status_code == 409
        with pytest.raises(HTTPException) as error:
            api.record_form_result(mail.app_id, session, {"status": "submitted_confirmed", "submitted": True})
        assert error.value.status_code == 409
        # Closing the job goes through withdrawal: the reservation is cancelled, nothing is sent.
        api.update_job_outcome(mail.job_id, PipelineStatusUpdate(status="CLOSED"), session)
    state = _state(mail)
    assert state.status == "DISMISSED" and state.dispatches == [(1, "cancelled")]
    with pytest.raises(HTTPException):
        _send(mail)
    with mail.factory() as session:  # and the withdrawn packet cannot be approved back to life
        with pytest.raises(HTTPException) as error:
            api.approve_application(mail.app_id, ApprovalRequest(action="email_send"), session)
        assert error.value.status_code == 409
    assert mail.gmail.sends == []


def test_revoking_approval_after_reservation_withdraws_instead_of_failing(mail):
    with mail.factory() as session:
        authorization = _reserve(mail, session)
    with mail.factory() as session:
        result = api.approve_application(
            mail.app_id, ApprovalRequest(action="email_send", decision="revoked"), session)
    assert result["withdrawal"]["prevented"] is True and result["status"] == "DISMISSED"
    with mail.factory() as session:
        with pytest.raises(DispatchRefused):
            mail.gmail.client().send_draft("draft-1", authorization=dataclasses.replace(authorization, session=session))
    assert mail.gmail.sends == [] and _state(mail).dispatches == [(1, "cancelled")]


def test_orchestrator_withdrawal_uses_the_same_serialized_transition(mail):
    with mail.factory() as session:
        _reserve(mail, session)
        job = session.get(Job, mail.job_id)
        orchestrator.PersistentOrchestrator(session)._withdraw_stale_packets(job, ["India eligibility lost."])
    state = _state(mail)
    assert state.status == "DISMISSED" and state.dispatches == [(1, "cancelled")]
    assert state.approved is False


# ======================================================================================
# Migration
# ======================================================================================
def test_identity_and_dispatch_migration_is_additive_and_reversible(tmp_path, monkeypatch):
    config, db = _alembic(tmp_path, monkeypatch)
    try:
        command.upgrade(config, "20261202_03")
        with sqlite3.connect(db) as con:
            before = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        command.upgrade(config, "20261204_04")
        with sqlite3.connect(db) as con:
            tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            indexes = {row[0]: row[1] for row in con.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL")}
        assert tables - before == {"employer_identity_links", "email_dispatches"}
        assert "WHERE" in indexes["uq_email_dispatch_active"]
        command.downgrade(config, "20261202_03")
        with sqlite3.connect(db) as con:
            after = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert after == before
        command.upgrade(config, "head")
    finally:
        from job_hunter.config import get_settings

        get_settings.cache_clear()
