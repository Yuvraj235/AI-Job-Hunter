"""Independent verifier: the six checks, append-only records and the mandatory gate.

No network: the employer's ATS is a local ``httpx.MockTransport``. The packet comes from the
fake-source pipeline (tests/test_orchestrator_pipeline.py). Never uses ``verifier_passes``.
"""

from __future__ import annotations

import ast
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text

from job_hunter import api, orchestrator
from job_hunter.config import Settings
from job_hunter.models import Application, ApplicationAttempt, InboxMessage, Job, VerificationRecord
from job_hunter.permissions import EXTERNAL_ACTIONS, OutboundAction, PermissionGuard
from job_hunter.schemas import ApprovalRequest, ScanRequest
from job_hunter.verification import eligibility_rules as rules
from job_hunter.verification.checks import exact_answer_problems
from job_hunter.verification.fetch import VerifierFetcher
from job_hunter.verification.postings import fetch_raw_posting
from job_hunter.verification.records import (
    FRESH_FOR,
    record_verification,
    require_fresh_verification,
)
from job_hunter.verification.verifier import verify_application
from tests.test_orchestrator_pipeline import env  # noqa: F401 - pytest fixture

POSTING = "https://boards.greenhouse.io/exampleai/jobs/4012345"
GH_API = "https://boards-api.greenhouse.io/v1/boards/exampleai/jobs/4012345"
OPEN_POSTING = {
    "id": 4012345, "title": "LLM Engineer", "location": {"name": "Remote, India"},
    "content": "&lt;p&gt;We are hiring an LLM Engineer. You will build RAG systems with LangChain and FAISS and "
               "Python for our clinical agents. This is a remote role open to candidates in India.&lt;/p&gt;",
}


def _fetcher(routes: dict[str, tuple[int, object]]) -> tuple[VerifierFetcher, list[str]]:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        assert request.method == "GET"  # the verifier only ever reads
        status, body = routes.get(url, (404, {}))
        return httpx.Response(status, content=body.encode() if isinstance(body, str) else json.dumps(body).encode())

    return VerifierFetcher(transport=httpx.MockTransport(handler)), seen


async def _packet(session) -> Application:
    await orchestrator.run_scan(session, ScanRequest(sources=["jobicy"]))
    job = session.query(Job).filter_by(title="LLM Engineer").one()
    return session.query(Application).filter_by(job_id=job.id, channel="official_application_url").one()


def _checks(record: VerificationRecord) -> dict[str, str]:
    return {name: check["status"] for name, check in record.checks.items()}


# ------------------------------------------------------------------------------ checks
@pytest.mark.asyncio
async def test_a_clean_packet_passes_in_shadow_mode_and_only_reads(env):  # noqa: F811
    session = env
    packet = await _packet(session)
    digest = api._application_content_hash(packet, session)
    hook = dict((packet.result or {}).get("packet", {}).get("cover_letter_hook") or {})
    routes: dict[str, tuple[int, object]] = {GH_API: (200, OPEN_POSTING)}
    if hook.get("url"):  # the company quote in the letter is re-found on a page fetched now
        routes[hook["url"]] = (200, f"<html><body><p>{hook['quote']}</p></body></html>")
    fetcher, seen = _fetcher(routes)
    record = await verify_application(session, packet.id, action="assisted_submit", content_sha256=digest,
                                      fetcher=fetcher)
    assert seen[0] == GH_API and set(seen) <= set(routes)
    statuses = _checks(record)
    assert statuses["official_vacancy"] == statuses["vacancy_status"] == "established"
    assert statuses["india_eligibility"] == "established", record.checks["india_eligibility"]
    assert statuses["duplicates"] == "established"
    assert statuses["gmail_history"] == "not_established"  # live-only: allowed in shadow mode
    assert record.mode == "shadow" and record.content_sha256 == digest
    assert statuses["destination"] == "established", record.checks["destination"]
    assert statuses["candidate_facts"] == "established", record.checks["candidate_facts"]
    assert record.verdict == "pass"


@pytest.mark.asyncio
@pytest.mark.parametrize(("routes", "check", "status"), [
    ({GH_API: (404, {})}, "vacancy_status", "contradicted"),
    ({GH_API: (200, {**OPEN_POSTING, "id": 999})}, "official_vacancy", "contradicted"),  # P1-5: exact id
    ({GH_API: (200, {**OPEN_POSTING, "title": "Account Executive"})}, "official_vacancy", "contradicted"),
    ({GH_API: (503, {})}, "vacancy_status", "not_established"),
    ({GH_API: (200, {**OPEN_POSTING, "content": OPEN_POSTING["content"] + " You must be based in the US."})},
     "india_eligibility", "contradicted"),  # P0-2: negative evidence on the posting wins
    ({GH_API: (200, {**OPEN_POSTING, "location": {"name": "Remote - US"}})}, "india_eligibility", "contradicted"),
    ({GH_API: (200, {**OPEN_POSTING, "content": "We are hiring an LLM Engineer. Remote."})},
     "india_eligibility", "not_established"),  # the quote is gone from the posting
])
async def test_each_failure_holds_or_rejects(env, routes, check, status):  # noqa: F811
    session = env
    packet = await _packet(session)
    fetcher, _seen = _fetcher(routes)
    record = await verify_application(session, packet.id, action="assisted_submit", content_sha256="d" * 64,
                                      fetcher=fetcher)
    assert record.checks[check]["status"] == status, record.checks[check]
    assert record.verdict == ("reject" if status == "contradicted" else "hold")


@pytest.mark.asyncio
async def test_an_uncertain_attempt_blocks_as_a_duplicate(env):  # noqa: F811
    session = env
    packet = await _packet(session)
    session.add(ApplicationAttempt(application_id=packet.id, job_id=packet.job_id, state="uncertain",
                                   reservation_token="t-1", posting_key="ats:greenhouse:exampleai:4012345",
                                   reserved_at=datetime.now(UTC), lease_expires_at=datetime.now(UTC)))
    session.commit()
    fetcher, _seen = _fetcher({GH_API: (200, OPEN_POSTING)})
    record = await verify_application(session, packet.id, action="assisted_submit", content_sha256="d" * 64,
                                      fetcher=fetcher)
    assert record.checks["duplicates"]["status"] == "contradicted" and record.verdict == "reject"


@pytest.mark.asyncio
async def test_an_inbox_reply_from_the_employer_blocks(env):  # noqa: F811
    session = env
    packet = await _packet(session)
    session.add(InboxMessage(gmail_message_id="m1", kind="employer_reply", company="Example AI",
                             company_key="example ai", received_at=datetime.now(UTC)))
    session.commit()
    fetcher, _seen = _fetcher({GH_API: (200, OPEN_POSTING)})
    record = await verify_application(session, packet.id, action="assisted_submit", content_sha256="d" * 64,
                                      fetcher=fetcher)
    assert "reply" in record.checks["duplicates"]["reason"]


def test_answers_must_equal_verified_values_exactly():
    profile = {"phone": "+91 98765 43210", "email": "a@example.com", "location": "Pune",
               "field_provenance": {"phone": "cv", "email": "cv"}}  # location: not from the CV
    assert exact_answer_problems({"phone": {"value": "+91-98765-43210", "source": "cv"},
                                  "email": {"value": "a@example.com", "source": "cv"},
                                  "location": {"value": "India", "source": "candidate_policy"}}, profile) == []
    # Codex P1-4: digits that are only a substring of the CV phone are refused.
    assert exact_answer_problems({"phone": {"value": "98765 43210", "source": "cv"}}, profile)
    assert exact_answer_problems({"email": {"value": "a@example.co", "source": "cv"}}, profile)
    # An unverified profile value claimed as CV, or a policy answer that is not the policy.
    assert exact_answer_problems({"location": {"value": "Pune", "source": "cv"}}, profile)
    assert exact_answer_problems({"location": {"value": "Remote, US", "source": "candidate_policy"}}, profile)


# ------------------------------------------------------------------------------ rules
@pytest.mark.parametrize(("sentence", "excluded"), [
    ("You must be based in the US.", True), ("US-only role.", True), ("Join us! Remote.", False),
    ("Candidates must be authorized to work in the United States.", True),
    ("Willingness to relocate to Berlin.", True), ("We don't hire from India currently.", True),
    ("Remote across Europe and India.", False),
])
def test_exclusion_rules(sentence, excluded):
    assert bool(rules.exclusions(sentence)) is excluded


def test_positive_rule_and_location():
    assert rules.supports_india("This remote role is open to candidates in India.")
    assert not rules.supports_india("We love India.")
    assert rules.location_excludes_india("Berlin, Germany") and not rules.location_excludes_india("Remote, India")


@pytest.mark.asyncio
async def test_raw_posting_for_lever_and_ashby():
    lever_url = "https://jobs.lever.co/acme/1b2c3d4e-0000-4000-8000-000000000001"
    lever_api = "https://api.lever.co/v0/postings/acme/1b2c3d4e-0000-4000-8000-000000000001"
    fetcher, _ = _fetcher({lever_api: (200, {"id": "1b2c3d4e-0000-4000-8000-000000000001", "text": "AI Engineer",
                                              "categories": {"location": "India"}, "descriptionPlain": "Remote."})})
    raw = await fetch_raw_posting(lever_url, fetcher)
    assert raw.status == "open" and raw.title == "AI Engineer" and "India" in raw.location
    ashby_url = "https://jobs.ashbyhq.com/acme/2b2c3d4e-0000-4000-8000-000000000002"
    fetcher, _ = _fetcher({"https://api.ashbyhq.com/posting-api/job-board/acme": (200, {"jobs": []})})
    assert (await fetch_raw_posting(ashby_url, fetcher)).status == "closed"
    assert (await fetch_raw_posting("https://careers.example.com/job/1", fetcher)).status == "unsupported"


@pytest.mark.asyncio
async def test_the_real_fetcher_refuses_private_addresses():
    for url in ("https://127.0.0.1/x", "http://example.com/", "https://localhost/", "https://10.0.0.1/"):
        fetched = await VerifierFetcher().get(url)
        assert fetched.status == 0 and fetched.error.startswith("Refused")


# ------------------------------------------------------------------------- gate + records
def _record(session, *, mode="live", verdict_checks=None, digest="c" * 64, now=None, action="assisted_submit"):
    checks = verdict_checks or {"all": {"status": "established", "reason": "ok", "evidence": {}, "live_only": False}}
    when = now or datetime.now(UTC)
    return record_verification(session, entity_type="application", entity_id=1, action=action, content_sha256=digest,
                               mode=mode, checks=checks, started_at=when, now=when)


def test_gate_requires_a_fresh_live_pass_for_exactly_this_content(env):  # noqa: F811
    session = env
    gate = {"action": "assisted_submit", "entity_type": "application", "entity_id": 1, "content_sha256": "c" * 64}
    assert require_fresh_verification(session, **gate)  # nothing recorded
    _record(session, mode="shadow")
    assert "shadow" in " ".join(require_fresh_verification(session, **gate))
    _record(session)
    assert require_fresh_verification(session, **gate) == []
    assert require_fresh_verification(session, **{**gate, "content_sha256": "e" * 64})  # other content
    assert require_fresh_verification(session, **{**gate, "action": "email_send"})  # other action
    later = datetime.now(UTC) + FRESH_FOR + timedelta(seconds=5)
    assert "older than 10 minutes" in " ".join(require_fresh_verification(session, **gate, now=later))
    assert "clock" in " ".join(require_fresh_verification(session, **gate, now=datetime.now(UTC) - timedelta(hours=1)))
    _record(session, verdict_checks={"x": {"status": "not_established", "reason": "quote gone", "evidence": {},
                                            "live_only": False}})
    assert "hold" in " ".join(require_fresh_verification(session, **gate))  # a later hold wins
    assert require_fresh_verification(None, **gate) and require_fresh_verification(session, **{**gate,
                                                                                                "content_sha256": ""})


def test_records_are_append_only(env):  # noqa: F811
    session = env
    _record(session)
    session.commit()
    with pytest.raises(Exception, match="append-only"):
        session.execute(text("UPDATE verification_records SET verdict = 'pass'"))
    session.rollback()
    with pytest.raises(Exception, match="append-only"):
        session.execute(text("DELETE FROM verification_records"))


@pytest.mark.parametrize("action", sorted(EXTERNAL_ACTIONS, key=lambda item: item.value))
def test_permission_guard_refuses_every_external_action_without_verification(env, action):  # noqa: F811
    settings = Settings(_env_file=None, dry_run=False, auto_submit_enabled=True, assisted_submit_enabled=True,
                        email_send_enabled=True, contact_form_submit_enabled=True, follow_up_send_enabled=True,
                        outbound_approval_required=False)
    session = env
    decision = PermissionGuard(settings, session).check(action, entity_type="application", entity_id=1,
                                                        content_hash="c" * 64)
    assert not decision.allowed
    assert any("independent verification" in reason for reason in decision.reasons)


@pytest.mark.asyncio
async def test_a_live_pass_satisfies_the_guard_for_that_content_only(env):  # noqa: F811
    settings = Settings(_env_file=None, dry_run=False, assisted_submit_enabled=True, outbound_approval_required=True)
    session = env
    packet = await _packet(session)
    api.approve_application(packet.id, ApprovalRequest(action="application_submit"), session)
    session.refresh(packet)
    digest = api._application_content_hash(packet, session)
    guard = PermissionGuard(settings, session)
    kwargs = {"entity_type": "application", "entity_id": packet.id, "content_hash": digest}
    assert not guard.check(OutboundAction.ASSISTED_SUBMIT, **kwargs).allowed
    record_verification(session, entity_type="application", entity_id=packet.id, action="assisted_submit",
                        content_sha256=digest, mode="live", started_at=datetime.now(UTC),
                        checks={"all": {"status": "established", "reason": "ok", "evidence": {}, "live_only": False}})
    assert guard.check(OutboundAction.ASSISTED_SUBMIT, **kwargs).allowed
    assert not guard.check(OutboundAction.ASSISTED_SUBMIT, **{**kwargs, "content_hash": "f" * 64}).allowed


def test_the_verifier_does_not_import_the_agents_it_checks():
    root = Path(__file__).resolve().parents[1] / "job_hunter" / "verification"
    for path in root.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                     else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            for name in names:
                assert not name.startswith(("job_hunter.agents", "job_hunter.orchestrator", "job_hunter.policy",
                                            "job_hunter.api")), f"{path.name} imports {name}"


# ------------------------------------------------------------------------- shadow mode
@pytest.mark.asyncio
async def test_shadow_run_verifies_prepared_packets_once_and_sends_nothing(env):  # noqa: F811
    from job_hunter.models import AuditEvent
    from job_hunter.verification.service import shadow_report, shadow_run

    session = env
    packet = await _packet(session)
    fetcher, seen = _fetcher({GH_API: (200, OPEN_POSTING)})
    first = await shadow_run(session, api._application_content_hash, fetcher=fetcher)
    assert first["verified"] >= 1 and any(item["application_id"] == packet.id for item in first["results"])
    again = await shadow_run(session, api._application_content_hash, fetcher=fetcher)
    assert again["verified"] == 0  # not re-verified within 24 hours
    assert all(url.startswith("https://") for url in seen)
    report = shadow_report(session)
    assert report["evaluated"] == first["verified"] and report["shadow_exit_ready"] is False
    assert report["criteria"]["evaluated_at_least_50"]["met"] is False
    assert report["criteria"]["every_proposal_reviewed"]["met"] is False
    record = session.query(VerificationRecord).filter_by(entity_id=str(packet.id)).first()
    session.add(AuditEvent(event_type="shadow_decision_reviewed", entity_type="application",
                           entity_id=str(packet.id),
                           details={"actor": "local_user", "verification_id": record.id, "agrees_with_verdict": True,
                                    "india_false_positive": True}))
    session.commit()
    report = shadow_report(session)
    assert report["criteria"]["zero_india_false_positives"] == {
        "met": False, "value": 1, "note": "From recorded owner reviews; unreviewed decisions do not count."}


def test_verification_routes_have_the_right_scopes():
    from job_hunter.auth import OWNER_ONLY_SCOPES, ROUTE_POLICY

    # A live verification and a shadow review are the owner's; n8n may only run shadow mode.
    assert ROUTE_POLICY[("POST", "/api/v1/applications/{application_id}/verify")] in OWNER_ONLY_SCOPES
    assert ROUTE_POLICY[("POST", "/api/v1/verification/shadow-review")] in OWNER_ONLY_SCOPES
    assert ROUTE_POLICY[("POST", "/api/v1/verification/shadow-run")] == "pipeline"
