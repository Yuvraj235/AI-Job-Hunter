"""Phase B through the authenticated API: decision queue, funnel, owner controls and the ledger.

The acceptance scenario runs the way the owner will: the scheduler's token runs discovery, the
owner signs in and works only through dashboard routes (confirm the employer, re-check, answer the
employer's questions, approve), and nothing is submitted, sent or reserved under the default
switches. No curl, no direct database edits (the test only reads the database to assert), no CLI.
Fake sources and research only; no network.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from job_hunter import api, orchestrator
from job_hunter.agents import AGENT_SERVICES, global_research
from job_hunter.ats_adapters import QuestionFetch
from job_hunter.auth import (
    OWNER_ONLY_SCOPES,
    ROUTE_POLICY,
    SERVICE_SCOPES,
    create_service_token,
    set_owner_password,
)
from job_hunter.config import Settings, get_settings
from job_hunter.database import Base, build_engine, get_session
from job_hunter.models import Application, ApplicationAttempt, AuditEvent, CandidateProfile, Job
from job_hunter.permissions import active_approval_count
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus
from tests.test_greenhouse_adapter import FORM_A
from tests.test_orchestrator_pipeline import FakeSource
from tests.test_tailoring_and_writing import PROFILE

PASSWORD = "correct horse battery staple"
POSTING = "https://boards.greenhouse.io/exampleai/jobs/4012345"

OWNER_ROUTES = [
    ("POST", "/api/v1/jobs/{job_id}/decision", {"decision": "dismiss"}),
    ("POST", "/api/v1/applications/{application_id}/answers", {"answers": {}}),
    ("POST", "/api/v1/applications/{application_id}/attempts/resolve", {"outcome": "submitted"}),
    ("POST", "/api/v1/applications/{application_id}/approve", {"action": "application_submit"}),
    ("POST", "/api/v1/employers/identity/confirm", {"company": "Example AI", "url": "https://example.ai",
                                                     "confirmed": True}),
    ("POST", "/api/v1/employers/identity/revoke", {"company": "Example AI", "kind": "domain",
                                                    "value": "example.ai", "reason": "test"}),
]


async def _fake_research(message: AgentTaskMessage) -> AgentOutcome:
    return AgentOutcome(
        status=TaskStatus.COMPLETED,
        data={
            "status": "researched", "research_version": orchestrator.COMPANY_RESEARCH_VERSION,
            "domain": "example.ai", "official_url": "https://example.ai/",
            "researched_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "careers_url": "https://example.ai/careers", "contacts": [], "contact_forms": [],
            "ats_boards": [{"provider": "greenhouse", "slug": "exampleai", "url": "https://boards.greenhouse.io/exampleai",
                            "evidence_url": "https://example.ai/careers"}],
            "speculative_status": "unknown", "is_startup": True, "company_size": 30, "company_stage": "seed",
        },
        evidence=[{"url": "https://example.ai/product",
                   "claim": "Example AI builds LLM agents that summarise clinical notes for hospitals.",
                   "source": "company_website_ai_ml"}],
    )


@pytest.fixture()
def world(tmp_path: Path, monkeypatch):
    """The API on a temporary database with the default (safe) switches and no ``.env``."""
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    for key, value in {
        "PRIVATE_DATA_DIR": str(tmp_path), "DATABASE_URL": f"sqlite:///{tmp_path / 'world.db'}",
        "DISCOVERY_DEFAULT_SOURCES": "jobicy", "LLM_PROVIDER": "none", "DRY_RUN": "true",
        "AUTO_SUBMIT_ENABLED": "false", "ASSISTED_SUBMIT_ENABLED": "false", "EMAIL_SEND_ENABLED": "false",
        "CONTACT_FORM_SUBMIT_ENABLED": "false", "FOLLOW_UP_SEND_ENABLED": "false", "EMERGENCY_STOP": "false",
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    engine = build_engine(f"sqlite:///{tmp_path / 'world.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
    monkeypatch.setattr(global_research, "configured_sources", lambda _names, **_kw: [FakeSource()])
    monkeypatch.setattr(AGENT_SERVICES["CompanyWebsiteIntelligenceAgent"], "execute", _fake_research)

    async def open_vacancy(provider, slug, url="", posting_id=""):
        return {"status": "open", "checked_url": url, "evidence": "listed", "checked_at": "now"}

    async def questions(url: str) -> QuestionFetch:  # the employer's own form, from a local fixture
        return QuestionFetch(status="fetched", questions=FORM_A,
                             posting={"board": "exampleai", "posting_id": "4012345"})

    monkeypatch.setattr(orchestrator, "verify_vacancy", open_vacancy)
    monkeypatch.setattr(orchestrator, "fetch_application_questions", questions)
    monkeypatch.setattr(api, "verify_vacancy", open_vacancy)
    with factory() as session:
        session.add(CandidateProfile(id=1, full_name=PROFILE["full_name"], resume_hash="h",
                                     resume_path="resumes/x.pdf", payload=PROFILE))
        set_owner_password(session, PASSWORD)
        session.commit()

    def session_override():
        with factory() as session:
            yield session

    api.app.dependency_overrides[get_session] = session_override
    client = TestClient(api.app, base_url="http://localhost")  # no lifespan: the live DB is never opened
    env = type("World", (), {})()
    env.client, env.factory = client, factory
    yield env
    api.app.dependency_overrides.pop(get_session, None)
    engine.dispose()
    get_settings.cache_clear()


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _owner(world) -> dict[str, str]:
    response = world.client.post("/api/v1/auth/login", json={"password": PASSWORD})
    assert response.status_code == 200, response.text
    return _bearer(response.json()["token"])


def _service(world, scopes: list[str], name: str) -> dict[str, str]:
    with world.factory() as session:
        token, _row = create_service_token(session, name, scopes)
    return _bearer(token)


def _path(path: str, job_id: int = 1, application_id: int = 1) -> str:
    return path.replace("{job_id}", str(job_id)).replace("{application_id}", str(application_id))


# --------------------------------------------------------------------------- policy
def test_phase_b_routes_have_the_expected_scopes():
    expected = {
        ("GET", "/api/v1/decisions"): "read_private",
        ("GET", "/api/v1/funnel"): "read",
        ("POST", "/api/v1/jobs/{job_id}/decision"): "review",
        ("POST", "/api/v1/applications/{application_id}/answers"): "review",
        ("POST", "/api/v1/applications/{application_id}/attempts/resolve"): "review",
        ("POST", "/api/v1/applications/{application_id}/attempts"): "form_assist",
        ("POST", "/api/v1/applications/{application_id}/attempts/handoff"): "form_assist",
        ("POST", "/api/v1/applications/{application_id}/attempts/release"): "form_assist",
        ("POST", "/api/v1/applications/{application_id}/attempts/outcome"): "form_assist",
        ("POST", "/api/v1/application-attempts/recover"): "pipeline",
    }
    for key, scope in expected.items():
        assert ROUTE_POLICY[key] == scope, key
    for method, path, _body in OWNER_ROUTES:
        assert ROUTE_POLICY[(method, path)] in OWNER_ONLY_SCOPES


def test_service_tokens_never_reach_owner_controls(world):
    automation = _service(world, sorted(SERVICE_SCOPES), "everything-a-token-may-hold")
    for method, path, body in OWNER_ROUTES:
        response = world.client.request(method, _path(path), json=body, headers=automation)
        assert response.status_code == 403, (path, response.status_code, response.text)
    # The form assistant's token reaches the ledger routes (refused on their merits, not on scope)…
    form = _service(world, ["form_assist"], "form-assistant")
    response = world.client.post(_path("/api/v1/applications/{application_id}/attempts"),
                                  json={"content_sha256": "a" * 64}, headers=form)
    assert response.status_code == 404
    # …but only the owner resolves an attempt.
    response = world.client.post(_path("/api/v1/applications/{application_id}/attempts/resolve"),
                                 json={"outcome": "submitted"}, headers=form)
    assert response.status_code == 403
    # The scheduler's token reads counts but not the private decision queue.
    n8n = _service(world, ["read", "pipeline"], "n8n")
    assert world.client.get("/api/v1/funnel", headers=n8n).status_code == 200
    assert world.client.get("/api/v1/decisions", headers=n8n).status_code == 403


# --------------------------------------------------------------------------- acceptance
def test_a_scheduled_run_reaches_a_reviewable_packet_through_dashboard_controls_only(world):
    client = world.client
    n8n = _service(world, ["read", "pipeline"], "n8n")

    # 1. The scheduler runs discovery with its own token (exactly what the n8n workflow calls).
    scan = client.post("/api/v1/scan", json={"sources": ["jobicy"], "limit_per_source": 100,
                                             "include_default_sources": True}, headers=n8n)
    assert scan.status_code == 200, scan.text
    funnel = client.get("/api/v1/funnel", params={"days": 1}, headers=n8n).json()
    assert funnel["counts"]["discovered"] == 2 and funnel["counts"]["unverified_employer"] >= 1
    assert funnel["counts"]["packets_prepared"] == 0
    assert funnel["decisions"]["identity"] == 1

    # 2. The owner opens the decision queue: the strong match waits on employer identity.
    owner = _owner(world)
    queue = client.get("/api/v1/decisions", headers=owner).json()
    item = queue["sections"]["identity"][0]
    assert item["company"] == "Example AI" and "example.ai" in item["claimed_domains"]
    assert queue["sections"]["packets"] == []
    job_id = item["jobs"][0]["job_id"]

    # 3. Confirm the employer and re-check (the two calls behind the dashboard button).
    confirmed = client.post("/api/v1/employers/identity/confirm", headers=owner, json={
        "company": "Example AI", "url": "https://example.ai", "confirmed": True,
        "note": "Confirmed in the decision queue."})
    assert confirmed.status_code == 200, confirmed.text
    recheck = client.post(f"/api/v1/jobs/{job_id}/recheck", headers=owner)
    assert recheck.status_code == 200, recheck.text
    assert any(a["channel"] == "official_application_url" for a in recheck.json()["applications"])

    # 4. The packet is reviewable, and the employer's own questions block approval until answered.
    queue = client.get("/api/v1/decisions", headers=owner).json()
    assert queue["sections"]["identity"] == []
    packet = next(p for p in queue["sections"]["packets"] if p["channel"] == "official_application_url")
    assert packet["ats_provider"] == "greenhouse" and packet["ats_fetch_status"] == "fetched"
    blocking = {item["field"] for item in packet["blocking_questions"]}
    assert {"question_111", "question_222"} <= blocking
    assert any(entry["application_id"] == packet["application_id"] for entry in queue["sections"]["missing_answers"])
    application_id = packet["application_id"]
    answers_url = f"/api/v1/applications/{application_id}/answers"

    early = client.post(f"/api/v1/applications/{application_id}/approve", headers=owner,
                        json={"action": "application_submit"})
    assert early.status_code == 409 and "required questions" in early.text
    assert client.post(answers_url, headers=owner, json={"answers": {"question_222": "Perhaps"}}).status_code == 422
    assert client.post(answers_url, headers=owner, json={"answers": {"gender": "Male"}}).status_code == 422
    assert client.post(answers_url, headers=owner, json={"answers": {"question_999": "x"}}).status_code == 422
    answers = {"question_111": "30 days", "question_222": "no"}
    answers.update({field: value for field, value in (("first_name", "Test"), ("last_name", "Candidate"))
                    if field in blocking})
    answered = client.post(answers_url, headers=owner, json={"answers": answers, "remember": ["question_111"]})
    assert answered.status_code == 200, answered.text
    queue = client.get("/api/v1/decisions", headers=owner).json()
    packet = next(p for p in queue["sections"]["packets"] if p["application_id"] == application_id)
    assert packet["blocking_questions"] == []
    with world.factory() as session:
        stored = session.get(Application, application_id)
        fields = {q["field"]: q for q in stored.answers["_ats_form"]["questions"]}
        assert fields["question_222"]["value"] == "No" and fields["question_222"]["source"] == "owner_answer"
        profile = session.get(CandidateProfile, 1).payload
        assert profile["candidate_confirmed"]["answers"]["notice_period"] == "30 days"

    # 5. Approve the exact packet: it waits for an owner-assisted attempt.
    approved = client.post(f"/api/v1/applications/{application_id}/approve", headers=owner,
                           json={"action": "application_submit"})
    assert approved.status_code == 200, approved.text
    queue = client.get("/api/v1/decisions", headers=owner).json()
    assert [entry["application_id"] for entry in queue["sections"]["awaiting_submission"]] == [application_id]

    # 6. The first demonstration stays prefill-only: with the default switches the ledger refuses.
    detail = client.get(f"/api/v1/applications/{application_id}", headers=owner).json()
    form = _service(world, ["form_assist"], "form-assistant")
    with world.factory() as session:
        digest = api._application_content_hash(session.get(Application, application_id), session)
    refused = client.post(f"/api/v1/applications/{application_id}/attempts", headers=form,
                          json={"content_sha256": digest})
    assert refused.status_code == 409, refused.text
    assert detail["attempts"] == []
    with world.factory() as session:
        assert session.query(ApplicationAttempt).count() == 0
        assert session.query(Application).filter(Application.submitted_at.is_not(None)).count() == 0
        assert session.query(Application).filter(Application.sent_at.is_not(None)).count() == 0
        assert session.query(Job).filter_by(pipeline_status="SUBMITTED").count() == 0
        assert session.query(AuditEvent).filter_by(event_type="application_attempt_refused").count() == 1
    funnel = client.get("/api/v1/funnel", headers=n8n).json()
    assert funnel["counts"]["packets_prepared"] == 1 and funnel["decisions"]["awaiting_submission"] == 1


def test_job_decisions_hide_a_job_without_touching_its_gates(world):
    client = world.client
    n8n = _service(world, ["read", "pipeline"], "n8n")
    assert client.post("/api/v1/scan", json={"sources": ["jobicy"]}, headers=n8n).status_code == 200
    owner = _owner(world)
    job_id = client.get("/api/v1/decisions", headers=owner).json()["sections"]["identity"][0]["jobs"][0]["job_id"]
    with world.factory() as session:
        before = session.get(Job, job_id)
        gates, eligibility = before.metadata_json["application_gates"], before.eligibility_status
    snoozed = client.post(f"/api/v1/jobs/{job_id}/decision", headers=owner,
                          json={"decision": "snooze", "days": 7, "note": "later"})
    assert snoozed.status_code == 200 and snoozed.json()["owner_decision"]["decision"] == "snooze"
    assert client.get("/api/v1/decisions", headers=owner).json()["sections"]["identity"] == []
    with world.factory() as session:
        after = session.get(Job, job_id)
        assert after.metadata_json["application_gates"] == gates and after.eligibility_status == eligibility
    assert client.post(f"/api/v1/jobs/{job_id}/decision", headers=owner, json={"decision": "clear"}).status_code == 200
    assert len(client.get("/api/v1/decisions", headers=owner).json()["sections"]["identity"]) == 1
    assert client.post(f"/api/v1/jobs/{job_id}/decision", headers=owner,
                       json={"decision": "snooze", "days": 400}).status_code == 422


def test_revoking_an_employer_returns_its_packets_to_review(world):
    client = world.client
    n8n = _service(world, ["read", "pipeline"], "n8n")
    client.post("/api/v1/scan", json={"sources": ["jobicy"]}, headers=n8n)
    owner = _owner(world)
    job_id = client.get("/api/v1/decisions", headers=owner).json()["sections"]["identity"][0]["jobs"][0]["job_id"]
    client.post("/api/v1/employers/identity/confirm", headers=owner,
                json={"company": "Example AI", "url": "https://example.ai", "confirmed": True})
    client.post(f"/api/v1/jobs/{job_id}/recheck", headers=owner)
    queue = client.get("/api/v1/decisions", headers=owner).json()
    assert [e["company"] for e in queue["verified_employers"]] == ["Example AI"]
    application_id = queue["sections"]["missing_answers"][0]["application_id"]
    blocking = {item["field"] for item in queue["sections"]["missing_answers"][0]["blocking_questions"]}
    answers = {"question_111": "30 days", "question_222": "No"}
    answers.update({f: v for f, v in (("first_name", "Test"), ("last_name", "Candidate")) if f in blocking})
    assert client.post(f"/api/v1/applications/{application_id}/answers", headers=owner,
                       json={"answers": answers}).status_code == 200
    assert client.post(f"/api/v1/applications/{application_id}/approve", headers=owner,
                       json={"action": "application_submit"}).status_code == 200
    revoked = client.post("/api/v1/employers/identity/revoke", headers=owner, json={
        "company": "Example AI", "kind": "domain", "value": "example.ai", "reason": "Wrong company."})
    assert revoked.status_code == 200 and revoked.json()["revoked"]
    with world.factory() as session:
        packet = session.get(Application, application_id)
        assert packet.status == "DISMISSED" and packet.authorized_at is None
        assert active_approval_count(session, "application", application_id) == 0
    queue = client.get("/api/v1/decisions", headers=owner).json()
    assert queue["verified_employers"] == []
