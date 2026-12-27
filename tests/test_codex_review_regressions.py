"""Regression tests for the Codex review of b28c927 (P0 security and correctness remediation).

Each section reproduces one failure Codex reported against the first P0 hardening commit,
then proves the legitimate case still works. Local fixtures and mocked services only:
no network, no Gmail, nothing is sent or submitted.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException

from job_hunter import api, orchestrator
from job_hunter.agents import AGENT_SERVICES
from job_hunter.agents import application as application_module
from job_hunter.agents.application import standard_answers
from job_hunter.agents.outreach import RecruiterOutreachAgent
from job_hunter.browser.form_assistant import FormInspection, InspectedField, plan_fill
from job_hunter.candidate_facts import verified_candidate_snapshot, verified_links
from job_hunter.candidate_policy import direct_employee_evidence, evaluate_candidate_policy
from job_hunter.config import Settings
from job_hunter.cv_tailor import tailor_cv, verify_tailored_cv
from job_hunter.employer_identity import identity_snapshot
from job_hunter.models import Application, Approval, AuditEvent, CandidateProfile, Job
from job_hunter.outreach_policy import outreach_block_reasons
from job_hunter.permissions import (
    OutboundAction,
    PermissionGuard,
    active_approval_count,
    content_sha256,
    revoke_approvals,
)
from job_hunter.policy import application_gate_report, classify_india_eligibility
from job_hunter.provenance import now_iso
from job_hunter.resume_import import extract_profile
from job_hunter.schemas import (
    AgentOutcome,
    AgentTaskMessage,
    ApprovalRequest,
    EligibilityStatus,
    TaskStatus,
)
from job_hunter.truth import validate_answers, validate_cover_letter, validate_outreach
from job_hunter.vacancy import (
    ats_board_identity,
    claimed_employer_domains,
    employer_domains,
    evaluate_vacancy,
    freshness_problem,
    parse_timestamp,
    same_company_name,
    slug_matches_company,
    url_origin,
)
from job_hunter.writing import compose_cover_letter, compose_outreach
from tests.p0_fixtures import (
    POSTING_URL,
    READY_DESCRIPTION,
    ready_job,
    verified_identity,
    verified_profile,
)
from tests.test_orchestrator_pipeline import env  # noqa: F401 - pytest fixture
from tests.test_tailoring_and_writing import PROFILE

# These tests exercise the send and hand-off machinery; the verifier gate is tested in test_verifier.py.
pytestmark = pytest.mark.usefixtures("verifier_passes")

E = EligibilityStatus
NO_STOP = {"emergency_stop": False}
UNRELATED_BOARD = "https://boards.greenhouse.io/unrelatedco/jobs/4012345"
DEFAULT_GITHUB = "https://github.com/Yuvraj235"
RESEARCH = {
    "evidence": [
        {
            "url": "https://example.ai/product",
            "claim": "Example AI builds LLM agents that summarise clinical notes for hospitals.",
            "source": "company_website_ai_ml",
        }
    ]
}


def _gate(job, **options):
    return application_gate_report(job, NO_STOP, 70, **options)


def _open_settings(**overrides) -> Settings:
    values = dict(
        _env_file=None, dry_run=False, auto_submit_enabled=True, email_send_enabled=True,
        contact_form_submit_enabled=True, follow_up_send_enabled=True, applications_per_day=5,
        outbound_approval_required=True,
    )
    values.update(overrides)
    return Settings(**values)


def _unverified_profile() -> dict:
    """A profile whose city and links are configured fallbacks, not CV facts."""
    profile = copy.deepcopy(PROFILE)
    profile["location"] = "Noida, India"
    profile["links"] = {
        "linkedin": "https://www.linkedin.com/in/yuvrajpratapsingh23",
        "github": DEFAULT_GITHUB,
        "website": "https://yuvraj235.github.io",
    }
    profile["field_provenance"] = {
        "full_name": "cv", "headline": "cv", "email": "cv", "phone": "cv",
        "location": "default_assumption",
        "links": {"linkedin": "configured_default", "github": "configured_default", "website": "configured_default"},
    }
    profile["candidate_policy"] = {"physical_base_country": "India", "relocation_enabled": False}
    return profile


# ======================================================================================
# 1. Full-time without employee evidence
# ======================================================================================
NO_EMPLOYEE_WORDING = READY_DESCRIPTION.replace(" This is a full-time employee position.", "")


@pytest.mark.parametrize("job_type", ["Full-time", "Full Time", "Permanent", "Contract", "Part-time"])
def test_structured_job_type_alone_never_establishes_the_engagement(job_type):
    job = ready_job(job_type=job_type, description=NO_EMPLOYEE_WORDING)
    check = evaluate_candidate_policy(job).checks["employment_model"]
    assert check.decision == "review", check
    assert "not evidenced" in check.reason and job_type in check.reason
    report = _gate(job)
    assert report["ready"] is False and report["decision"] == "review"
    assert job["eligibility_details"]["employment_model"] == "unspecified"


@pytest.mark.parametrize(
    "sentence",
    [
        "This is a full-time position.",
        "This is a full-time role based anywhere in India.",
        "Full-time job, Monday to Friday.",
        "This is a contract role, not an employee position.",
        "We do not hire employees in India; you would be engaged differently.",
        "We hire employees through Deel in India.",
    ],
)
def test_schedule_negated_or_eor_wording_is_not_direct_employment(sentence):
    assert direct_employee_evidence(sentence) == ""


@pytest.mark.parametrize(
    "sentence",
    [
        "You will join Example AI as a full-time employee.",
        "This is a full-time employee position.",
        "This is a direct hire with a permanent employment contract.",
        "You will be employed directly by Example AI.",
    ],
)
def test_explicit_direct_employment_wording_still_passes(sentence):
    assert direct_employee_evidence(sentence)
    job = ready_job(description=NO_EMPLOYEE_WORDING + " " + sentence)
    check = evaluate_candidate_policy(job).checks["employment_model"]
    assert check.decision == "pass" and check.evidence["model"] == "employee"
    assert _gate(job)["ready"] is True


def test_contractor_and_eor_need_their_own_posting_wording():
    contractor = ready_job(description=NO_EMPLOYEE_WORDING + " This is an independent contractor role.")
    assert contractor["eligibility_status"] == E.ELIGIBLE_CONTRACTOR.value
    assert evaluate_candidate_policy(contractor).checks["employment_model"].decision == "pass"
    contract_type_only = ready_job(job_type="Contract", description=NO_EMPLOYEE_WORDING,
                                   eligibility_status=E.ELIGIBLE_CONTRACTOR.value, eligibility_confidence=0.9,
                                   eligibility_details={"evidence_quote": "open to candidates in India",
                                                        "evidence_url": POSTING_URL})
    assert evaluate_candidate_policy(contract_type_only).checks["employment_model"].decision == "review"
    eor = ready_job(description=NO_EMPLOYEE_WORDING + " We hire people in India through our employer of record.")
    assert eor["eligibility_status"] == E.ELIGIBLE_EOR.value
    assert evaluate_candidate_policy(eor).checks["employment_model"].decision == "pass"


# ======================================================================================
# 2. Unrelated domain attempting to override an India exclusion
# ======================================================================================
def _excluded_job(**overrides):
    base = {
        "title": "Junior AI Engineer",
        "company": "Example AI",
        "company_url": "https://example.ai",
        # example.ai is the independently verified employer domain (user confirmed).
        "employer_identity": verified_identity(),
        "description": "Remote worldwide except India.",
        "location": "Worldwide",
        "remote_type": "remote",
        "source_url": "https://jobicy.com/jobs/1",
    }
    return {**base, **overrides}


def _override_item(**overrides):
    item = {
        "url": "https://example.ai/careers/junior-ai-engineer",
        "quote": "This remote role is open to candidates in India.",
        "claim": "This remote role is open to candidates in India.",
        "source": "employer_careers_page",
        "page_type": "job_posting",
        "role_level": True,
        "page_title": "Junior AI Engineer",
        "retrieved_at": now_iso(),
        "confidence": 0.9,
    }
    item.update(overrides)
    return item


@pytest.mark.parametrize(
    ("url", "problem"),
    [
        ("https://jobs-mirror.unrelated-board.net/example-ai/junior-ai-engineer", "not controlled by the employer"),
        (UNRELATED_BOARD, "unverified_ats"),
        ("https://remotive.com/remote-jobs/ai/junior-ai-engineer-1", "aggregator"),
        ("https://example-ai.github.io/careers/junior-ai-engineer", "not controlled by the employer"),
    ],
)
def test_unrelated_site_cannot_override_an_india_exclusion(url, problem):
    result = classify_india_eligibility(_excluded_job(), [_override_item(url=url)])
    assert result["status"] == E.INELIGIBLE.value
    rejected = result["details"]["rejected_positive_overrides"]
    assert rejected and any(problem in " ".join(item["problems"]) for item in rejected), rejected


@pytest.mark.parametrize(
    ("overrides", "problem"),
    [
        ({"retrieved_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat()}, "in the future"),
        ({"retrieved_at": "yesterday"}, "invalid verification timestamp"),
        ({"retrieved_at": ""}, "no verification timestamp"),
        ({"quote": ""}, "no exact quotation"),
        ({"quote": "We hire great engineers.", "claim": "Open to candidates in India."}, "does not itself name India"),
        ({"page_title": "Senior Data Engineer", "url": "https://example.ai/careers/senior-data-engineer"},
         "not this role's own posting"),
    ],
)
def test_override_needs_timestamp_quote_and_role_relevance(overrides, problem):
    result = classify_india_eligibility(_excluded_job(), [_override_item(**overrides)])
    assert result["status"] == E.INELIGIBLE.value
    problems = " ".join(" ".join(item["problems"]) for item in result["details"]["rejected_positive_overrides"])
    assert problem in problems, problems


@pytest.mark.parametrize(
    "url",
    [
        "https://example.ai/careers/junior-ai-engineer",  # the employer's own domain
        "https://careers.example.ai/jobs/junior-ai-engineer",  # an employer subdomain
        "https://boards.greenhouse.io/exampleai/jobs/4012345",  # the employer's verified board
    ],
)
def test_employer_controlled_role_posting_still_resolves_the_conflict(url):
    result = classify_india_eligibility(_excluded_job(), [_override_item(url=url)])
    assert result["status"] == E.ELIGIBLE_CONFIRMED.value
    assert result["details"]["conflict_resolution"]
    assert result["details"]["evidence_url"] == url


def test_unrelated_site_positive_evidence_never_makes_a_silent_role_eligible():
    silent = _excluded_job(description="Remote role building AI agents.")
    careers_item = {"url": "https://jobs-mirror.unrelated-board.net/careers", "claim": "Open to candidates in India.",
                    "source": "employer_careers_page", "page_type": "careers"}
    assert classify_india_eligibility(silent, [careers_item])["status"] == E.UNKNOWN_REQUIRES_REVIEW.value
    own = {**careers_item, "url": "https://example.ai/careers"}
    assert classify_india_eligibility(silent, [own])["status"] == E.ELIGIBLE_CONFIRMED.value


def test_unrelated_negative_evidence_blocks_without_being_called_the_employers():
    job = _excluded_job(description="Fully remote role. Work from anywhere in the world.")
    item = {"url": "https://jobs-mirror.unrelated-board.net/careers", "claim": "We are unable to hire in India.",
            "source": "employer_careers_page", "page_type": "careers"}
    result = classify_india_eligibility(job, [item])
    assert result["status"] == E.UNKNOWN_REQUIRES_REVIEW.value
    assert "not verified as the employer's own" in result["reason"]
    assert result["details"]["negative_evidence_owner"] == "unverified"
    own = classify_india_eligibility(job, [{**item, "url": "https://example.ai/careers"}])
    assert own["status"] == E.INELIGIBLE.value and "employer's own site" in own["reason"]


# ======================================================================================
# 3. ATS board with an unrelated employer slug
# ======================================================================================
def test_unrelated_ats_board_is_not_employer_origin():
    job = ready_job(application_url=UNRELATED_BOARD, official_vacancy_url=UNRELATED_BOARD, source_url=UNRELATED_BOARD)
    assert url_origin(UNRELATED_BOARD, job) == "unverified_ats"
    assert ats_board_identity(UNRELATED_BOARD, job)["verified"] is False
    vacancy = evaluate_vacancy(job)
    assert vacancy["decision"] == "review"
    assert any("not verified as the employer's own" in reason for reason in vacancy["reasons"])
    report = _gate(job)
    assert report["ready"] is False
    # Postings on an unverified board are not labelled as the employer's own job posting.
    assert job["eligibility_details"]["evidence_page_type"] == "unverified_ats_job_posting"


def test_application_link_on_another_board_or_posting_is_rejected():
    other_board = ready_job(application_url="https://boards.greenhouse.io/otherco/jobs/4012345")
    reasons = evaluate_vacancy(other_board)["reasons"]
    assert any("different ATS board" in reason for reason in reasons), reasons
    other_posting = ready_job(application_url="https://boards.greenhouse.io/exampleai/jobs/9999999")
    reasons = evaluate_vacancy(other_posting)["reasons"]
    assert any("different posting" in reason for reason in reasons), reasons
    assert _gate(other_posting)["ready"] is False


def test_aggregator_link_presented_as_the_employer_posting_is_rejected():
    copy_url = "https://remotive.com/remote-jobs/ai/junior-ai-engineer-4012345"
    job = ready_job(official_vacancy_url=copy_url, application_url=copy_url)
    vacancy = evaluate_vacancy(job)
    assert vacancy["decision"] == "review"
    assert vacancy["evidence"]["official_vacancy_origin"] == "aggregator"
    assert _gate(job)["ready"] is False


@pytest.mark.parametrize(
    "metadata",
    [
        # Claims only (since the second Codex review): research of the claimed domain, the board's
        # own reported name, or trust keys written into metadata never establish identity.
        {"company_research": {"domain": "example.ai", "ats_boards": [
            {"provider": "greenhouse", "slug": "exa-careers", "evidence_url": "https://example.ai/careers"}]}},
        {"official_posting_lookup": {"provider": "greenhouse", "slug": "exa-careers", "board_name": "Example AI Inc."}},
        {"verified_ats_boards": [{"provider": "greenhouse", "slug": "exa-careers", "basis": "user_confirmed",
                                  "confirmed_by": "local_user"}]},
    ],
)
def test_board_with_other_slug_needs_independently_verified_identity(metadata):
    url = "https://boards.greenhouse.io/exa-careers/jobs/4012345"
    job = ready_job(application_url=url, official_vacancy_url=url, source_url=url, metadata=metadata)
    assert ats_board_identity(url, job)["verified"] is False
    assert evaluate_vacancy(job)["decision"] == "review"
    # The same board passes once it is part of the verified identity (linked from the
    # user-confirmed employer domain).
    verified = ready_job(application_url=url, official_vacancy_url=url, source_url=url, metadata=metadata,
                         employer_identity=verified_identity(boards=(("greenhouse", "exa-careers"),)))
    assert ats_board_identity(url, verified)["verified"] is True
    assert evaluate_vacancy(verified)["decision"] == "pass"


@pytest.mark.parametrize(
    "metadata",
    [
        # A forged basis: the "website" link was found on an unrelated domain.
        {"verified_ats_boards": [{"provider": "greenhouse", "slug": "exa-careers", "basis": "employer_website_link",
                                  "evidence_url": "https://jobs-mirror.unrelated-board.net/careers"}]},
        # The board's API names a different employer, or a prefix-only match.
        {"official_posting_lookup": {"provider": "greenhouse", "slug": "exa-careers", "board_name": "Example AIR Labs"}},
        {"official_posting_lookup": {"provider": "greenhouse", "slug": "exa-careers", "board_name": ""}},
        {"verified_ats_boards": [{"provider": "greenhouse", "slug": "exa-careers", "basis": "user_confirmed"}]},
    ],
)
def test_forged_or_weak_board_claims_do_not_verify(metadata):
    url = "https://boards.greenhouse.io/exa-careers/jobs/4012345"
    job = ready_job(application_url=url, official_vacancy_url=url, source_url=url, metadata=metadata)
    assert ats_board_identity(url, job)["verified"] is False
    assert evaluate_vacancy(job)["decision"] == "review"


@pytest.mark.asyncio
async def test_user_confirmation_through_the_api_verifies_only_that_board(env, monkeypatch):  # noqa: F811
    session = env

    class FakeOrchestrator:
        def __init__(self, _session):
            pass

        async def process_job(self, job, _run):
            return None

    monkeypatch.setattr(api, "PersistentOrchestrator", FakeOrchestrator)
    job = Job(fingerprint="board-confirm", source="remotive", title="Junior AI Engineer", company="Example AI",
              company_url="https://example.ai", metadata_json={})
    session.add(job)
    session.commit()
    url = "https://boards.greenhouse.io/exa-careers/jobs/4012345"

    def as_job(target):
        return ready_job(employer_identity=identity_snapshot(session, "Example AI"), application_url=target,
                         official_vacancy_url=target)

    # Pasting the URL is not a confirmation: the board stays unverified.
    await api.set_official_application_url(job.id, session, {"url": url})
    assert url_origin(url, as_job(url)) == "unverified_ats"
    # Confirming it OPEN is a vacancy statement, not an identity statement: still unverified.
    await api.set_official_application_url(job.id, session, {"url": url, "confirmed_open": True})
    assert "verified_ats_boards" not in (job.metadata_json or {})
    assert url_origin(url, as_job(url)) == "unverified_ats"
    # An explicit identity confirmation records the board as the employer's, by the local user.
    result = await api.set_official_application_url(
        job.id, session, {"url": url, "confirmed_open": True, "confirmed_employer_identity": True}
    )
    assert result["identity_recorded"] == "ats_board:greenhouse:exa-careers"  # board keys keep punctuation now
    boards = identity_snapshot(session, "Example AI")["boards"]
    assert [(b["provider"], b["slug"], b["basis"], b["verified_by"]) for b in boards] == [
        ("greenhouse", "exa-careers", "user_confirmed", "local_user")
    ]
    assert url_origin(url, as_job(url)) == "ats"
    # ...and only that board: another slug on the same provider is still unverified.
    assert url_origin(UNRELATED_BOARD, as_job(UNRELATED_BOARD)) == "unverified_ats"
    # A confirmed non-ATS page records its domain as the employer's.
    page = "https://jobs.example-ai-careers.com/junior-ai-engineer"
    await api.set_official_application_url(job.id, session, {"url": page, "confirmed_employer_identity": True})
    assert url_origin(page, as_job(page)) == "employer_domain"


def test_identity_helpers_are_strict():
    assert slug_matches_company("exampleai", "Example AI Inc.")
    assert slug_matches_company("example-ai", "Example AI")
    assert not slug_matches_company("metabase", "Meta")
    assert not slug_matches_company("unrelatedco", "Example AI")
    assert same_company_name("Example AI", "Example AI, Inc.")
    assert not same_company_name("Meta", "Metabase")
    # A job source's company_url is only ever a claim, never a verified employer domain.
    assert employer_domains({"company_url": "https://www.example.ai/about"}) == set()
    assert claimed_employer_domains({"company_url": "https://www.example.ai/about"}) == {"example.ai"}
    # Shared ATS or hosting domains are not even a claimable employer domain.
    assert claimed_employer_domains({"company_url": "https://boards.greenhouse.io/exampleai"}) == set()
    assert claimed_employer_domains({"company_url": "https://example-ai.github.io"}) == set()
    assert employer_domains({"employer_identity": verified_identity("example.ai")}) == {"example.ai"}


# ======================================================================================
# 4. Future verification timestamp (and every other invalid timestamp)
# ======================================================================================
NOW = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
LIMIT = timedelta(hours=72)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (NOW.isoformat(), ""),  # exactly now
        ((NOW - LIMIT).isoformat(), ""),  # exactly 72 hours old
        ((NOW - LIMIT - timedelta(seconds=1)).isoformat(), "stale"),
        ((NOW + timedelta(seconds=1)).isoformat(), "in the future"),
        ((NOW + timedelta(days=365)).isoformat(), "in the future"),
        ("2026-12-04T17:30:00+05:30", ""),  # the same instant in IST
        ("2026-12-04T17:30:01+05:30", "in the future"),
        ("2026-12-04T12:00:00", ""),  # naive values are UTC
        ("2026-12-04T12:00:00Z", ""),
        (None, "no verification timestamp"),
        ("", "no verification timestamp"),
        ("   ", "no verification timestamp"),
        ("2026-12-04", "invalid"),  # a date without a time is not a verification time
        ("04/12/2026 12:00", "invalid"),
        ("not a date", "invalid"),
        ("2026-13-45T99:00:00", "invalid"),
        (1733313600, "invalid"),  # epoch numbers are not accepted
        (True, "invalid"),
    ],
)
def test_verification_timestamp_boundaries(value, expected):
    problem = freshness_problem(value, max_age=LIMIT, now=NOW, label="open status")
    if expected:
        assert expected in problem, problem
    else:
        assert problem == ""


def test_future_open_verification_never_passes_the_vacancy_gate():
    future = ready_job(official_verified_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat())
    vacancy = evaluate_vacancy(future)
    assert vacancy["decision"] == "review"
    assert any("in the future" in reason for reason in vacancy["reasons"])
    assert _gate(future)["ready"] is False
    # The comparison clock is the system's UTC time, never a value taken from the job.
    assert parse_timestamp(future["official_verified_at"])[0] > datetime.now(UTC)


@pytest.mark.parametrize("value", ["", None, "garbage", "2026-12-04", 0])
def test_missing_or_invalid_open_verification_never_passes(value):
    job = ready_job(official_verified_at=value)
    assert evaluate_vacancy(job)["decision"] == "review"
    assert _gate(job)["ready"] is False


def test_fresh_verification_passes_with_an_explicit_clock():
    job = ready_job(official_verified_at=(NOW - timedelta(hours=71, minutes=59)).isoformat())
    assert evaluate_vacancy(job, now=NOW)["decision"] == "pass"
    stale = ready_job(official_verified_at=(NOW - timedelta(hours=72, seconds=1)).isoformat())
    assert evaluate_vacancy(stale, now=NOW)["decision"] == "review"


# ======================================================================================
# 5. Third-person (and other unsupported) candidate claims
# ======================================================================================
THIRD_PERSON = [
    "Test Candidate has five years of production ML leadership.",
    "The candidate led a team of twelve engineers at Google.",
    "He is a published expert in reinforcement learning.",
    "Yuvraj holds a PhD from Stanford.",
]


@pytest.mark.parametrize("claim", THIRD_PERSON)
def test_third_person_claims_in_a_cover_letter_are_blocked(claim):
    profile, job = verified_profile(), ready_job()
    letter = compose_cover_letter(profile, job, RESEARCH)["text"]
    assert validate_cover_letter(letter, profile=profile, job=job, research=RESEARCH) == []
    violations = validate_cover_letter(letter + "\n\n" + claim, profile=profile, job=job, research=RESEARCH)
    assert any("Unverified statement" in item for item in violations), violations


@pytest.mark.parametrize("claim", THIRD_PERSON)
def test_third_person_claims_in_an_outreach_email_are_blocked(claim):
    profile, job = verified_profile(), ready_job()
    draft = compose_outreach(profile, "Example AI", RESEARCH, {"email": "careers@example.ai"}, job=job)
    clean = validate_outreach(draft["body"], profile=profile, company="Example AI", research=RESEARCH, job=job)
    assert clean == []
    body = draft["body"].replace("Kind regards,", claim + "\n\nKind regards,")
    violations = validate_outreach(body, profile=profile, company="Example AI", research=RESEARCH, job=job)
    assert any("Unverified statement" in item for item in violations), violations


def test_unsupported_claims_in_a_tailored_cv_are_blocked():
    profile, job = verified_profile(), ready_job()
    cv = tailor_cv(profile, job)
    assert verify_tailored_cv(cv, profile)["passed"] is True
    for mutate, phrase in (
        (lambda c: setattr(c, "summary", "Test Candidate is a senior ML lead with ten years of experience."),
         "Summary differs"),
        (lambda c: c.header.__setitem__("headline", "Principal AI Scientist"), "Header headline"),
        (lambda c: c.education.append("PhD, Stanford University"), "Education not in CV"),
        (lambda c: c.achievements.append("Kaggle Grandmaster"), "Achievement not in CV"),
        (lambda c: c.publications.append("NeurIPS 2025 best paper"), "Publication not in CV"),
        (lambda c: c.experience[0].__setitem__("context", "Led a team of 12"), "Role context"),
        (lambda c: c.skill_groups.append(("Leadership", ["Python"])), "Skill group not in CV"),
    ):
        mutated = tailor_cv(profile, job)
        mutate(mutated)
        result = verify_tailored_cv(mutated, profile)
        assert result["passed"] is False and any(phrase in item for item in result["violations"]), (phrase, result)


def test_answers_with_third_person_or_unconfirmed_text_are_blocked():
    profile = verified_profile()
    answers = standard_answers(profile, ready_job())
    assert validate_answers(answers, profile=profile) == []
    bad = {**answers, "summary": {"value": "Test Candidate is an expert in Kubernetes.", "source": "cv"}}
    assert any("not in the imported CV" in item for item in validate_answers(bad, profile=profile))
    invented = {**answers, "notice_period": {"value": "Immediately", "source": "candidate_confirmed"}}
    assert any("not confirmed" in item for item in validate_answers(invented, profile=profile))
    confirmed = verified_profile(candidate_confirmed={"answers": {"notice_period": "Immediately"}})
    assert validate_answers(invented, profile=confirmed) == []


@pytest.mark.asyncio
async def test_third_person_claim_blocks_the_packet_in_the_pipeline(env, monkeypatch):  # noqa: F811
    def invented(profile_arg, job_arg, research=None, highlights=None):
        letter = compose_cover_letter(profile_arg, job_arg, research)
        letter["text"] += "\n\nTest Candidate has led ML teams at three unicorns."
        return letter

    monkeypatch.setattr(application_module, "compose_cover_letter", invented)
    await orchestrator.run_scan(env, __import__("job_hunter.schemas", fromlist=["ScanRequest"]).ScanRequest(
        sources=["jobicy"]))
    job = env.query(Job).filter_by(title="LLM Engineer").one()
    assert env.query(Application).filter_by(job_id=job.id, channel="official_application_url").count() == 0
    assert "Unverified statement" in job.rejection_reason
    # No outreach either: a packet that fails its truth check authorises nothing.
    assert env.query(Application).filter_by(job_id=job.id, channel="local_email_draft").count() == 0


# ======================================================================================
# 6. Default Noida and configured links in a tailored CV (and other candidate materials)
# ======================================================================================
def test_configured_city_and_links_never_enter_a_tailored_cv():
    profile = _unverified_profile()
    cv = tailor_cv(profile, ready_job())
    assert cv.header["location"] == "" and cv.header["links"] == {}
    markdown = cv.to_markdown()
    assert "Noida" not in markdown and DEFAULT_GITHUB.casefold() not in markdown.casefold()
    assert verify_tailored_cv(cv, profile)["passed"] is True
    cv.header["location"] = "Noida, India"
    cv.header["links"] = {"github": DEFAULT_GITHUB}
    result = verify_tailored_cv(cv, profile)
    assert result["passed"] is False
    assert any("Header location" in item for item in result["violations"])
    assert any("Header link github" in item for item in result["violations"])


def test_legacy_profile_without_provenance_drops_city_and_links():
    legacy = copy.deepcopy(PROFILE)
    legacy["location"] = "Noida, India"
    legacy["links"] = {"github": DEFAULT_GITHUB}
    legacy.pop("field_provenance", None)
    cv = tailor_cv(legacy, ready_job())
    assert cv.header["location"] == "" and cv.header["links"] == {}
    assert cv.header["full_name"] == legacy["full_name"]  # identity fields were always read from the CV


def test_candidate_confirmed_city_and_link_are_allowed_with_provenance():
    profile = _unverified_profile()
    profile["candidate_confirmed"] = {"location": "Noida, India", "links": {"github": DEFAULT_GITHUB}}
    cv = tailor_cv(profile, ready_job())
    assert cv.header["location"] == "Noida, India" and cv.header["links"] == {"github": DEFAULT_GITHUB}
    assert verify_tailored_cv(cv, profile)["passed"] is True
    snapshot = verified_candidate_snapshot(profile)
    assert snapshot["provenance"]["location"] == "candidate_confirmed"
    assert snapshot["provenance"]["links"] == {"github": "candidate_confirmed"}
    answers = standard_answers(profile, ready_job())
    assert answers["github"] == {"value": DEFAULT_GITHUB, "source": "candidate_confirmed"}
    assert answers["location"] == {"value": "Noida, India", "source": "candidate_confirmed"}
    assert validate_answers(answers, profile=profile) == []


def test_confirmed_facts_endpoint_records_provenance_and_validates_input(env):  # noqa: F811
    session = env
    record = session.get(CandidateProfile, 1)  # seeded by the env fixture
    record.payload = _unverified_profile()
    session.commit()
    for bad in ({"links": {"twitter": "https://x.com/someone"}},
                {"links": {"github": "http://github.com/someone"}},
                {"links": {"github": "https://user:secret@github.com/someone"}},
                {"location": "x" * 121}):
        with pytest.raises(HTTPException) as error:
            api.confirm_candidate_facts(session, bad)
        assert error.value.status_code == 422, bad
    assert "candidate_confirmed" not in session.get(CandidateProfile, 1).payload
    result = api.confirm_candidate_facts(session, {"location": "Noida, India", "links": {"github": DEFAULT_GITHUB}})
    confirmed = result["candidate_confirmed"]
    assert confirmed["confirmed_by"] == "local_user" and confirmed["confirmed_at"]
    profile = session.get(CandidateProfile, 1).payload
    snapshot = verified_candidate_snapshot(profile)
    assert snapshot["location"] == "Noida, India" and snapshot["provenance"]["location"] == "candidate_confirmed"
    assert snapshot["links"] == {"github": DEFAULT_GITHUB}
    assert tailor_cv(profile, ready_job()).header["links"] == {"github": DEFAULT_GITHUB}
    event = session.query(AuditEvent).filter_by(event_type="candidate_facts_confirmed").one()
    assert event.details["transmitted"] is False
    # Withdrawing a confirmation removes the fact from candidate materials again.
    api.confirm_candidate_facts(session, {"location": "", "links": {"github": ""}})
    profile = session.get(CandidateProfile, 1).payload
    assert verified_candidate_snapshot(profile)["location"] == "" and verified_links(profile) == {}
    assert "Noida" not in tailor_cv(profile, ready_job()).to_markdown()


def test_import_inserts_no_fallbacks_and_labels_reference_notes_unverified():
    text = "Test Candidate\nAI Engineer\ncandidate@example.com\nPROFESSIONAL SUMMARY\nAI engineer."
    profile = extract_profile(text, "resumes/x.pdf", "a" * 64)
    assert profile["location"] == "" and profile["links"] == {}
    assert profile["linkedin_snapshot"]["verified"] is False
    assert profile["linkedin_snapshot"]["read_only_checked"] is False
    assert profile["linkedin_snapshot"]["use_in_candidate_materials"] is False
    assert all(item["verified"] is False for item in profile["github_portfolio"])
    assert all(not source.get("verified_fields") for source in profile["profile_sources"][1:])
    materials = "\n".join([
        tailor_cv(profile, ready_job()).to_markdown(),
        compose_cover_letter(profile, ready_job(), RESEARCH)["text"],
        compose_outreach(profile, "Example AI", RESEARCH, {"email": "careers@example.ai"}, job=ready_job())["body"],
    ])
    for unverified in ("Noida", "REDACTED-EMPLOYER", "Lex-Indic", "github.com/Yuvraj235", "linkedin.com/in"):
        assert unverified not in materials, unverified


def test_packet_snapshot_and_forms_use_only_verified_facts():
    profile = _unverified_profile()
    snapshot = verified_candidate_snapshot(profile)
    assert snapshot["location"] == "" and snapshot["links"] == {} and snapshot["country"] == "India"
    inspection = FormInspection(url="https://example.ai/apply", final_url="https://example.ai/apply", fields=[
        InspectedField("city", "City", "text", False, "#city"),
        InspectedField("country", "Country", "select", True, "#country", ["Germany", "India"]),
        InspectedField("github", "GitHub", "url", False, "#github"),
    ])
    plan = plan_fill(inspection, profile, {})
    values = {entry["field_label"]: entry["value"] for entry in plan.entries}
    assert values.get("Country") == "India"
    assert "City" not in values and "GitHub" not in values
    assert "Noida" not in str(values) and DEFAULT_GITHUB not in str(values)


# ======================================================================================
# 7. Default links in recruiter outreach
# ======================================================================================
def test_configured_links_never_enter_recruiter_outreach():
    profile = _unverified_profile()
    draft = compose_outreach(profile, "Example AI", RESEARCH, {"email": "careers@example.ai"}, job=ready_job())
    assert DEFAULT_GITHUB not in draft["body"] and "github.io" not in draft["body"]
    assert "Noida" not in draft["body"] and "based in India" in draft["body"]
    assert validate_outreach(draft["body"], profile=profile, company="Example AI", research=RESEARCH,
                             job=ready_job()) == []
    injected = draft["body"].rstrip() + "\n" + DEFAULT_GITHUB + "\n"
    violations = validate_outreach(injected, profile=profile, company="Example AI", research=RESEARCH, job=ready_job())
    assert any("Link or address" in item for item in violations), violations


def test_cv_and_confirmed_links_still_appear_in_outreach():
    profile = verified_profile()  # github link read from the CV text
    draft = compose_outreach(profile, "Example AI", RESEARCH, {"email": "careers@example.ai"}, job=ready_job())
    assert verified_links(profile)["github"] in draft["body"]
    confirmed = _unverified_profile()
    confirmed["candidate_confirmed"] = {"links": {"website": "https://yuvraj235.github.io"}}
    body = compose_outreach(confirmed, "Example AI", RESEARCH, {"email": "careers@example.ai"}, job=ready_job())["body"]
    assert "https://yuvraj235.github.io" in body and DEFAULT_GITHUB not in body
    assert validate_outreach(body, profile=confirmed, company="Example AI", research=RESEARCH, job=ready_job()) == []


def test_outreach_without_a_cv_title_uses_no_generic_label():
    profile = verified_profile(headline="", experience=[])
    draft = compose_outreach(profile, "Example AI", RESEARCH, {"email": "careers@example.ai"}, job=ready_job())
    assert ", an engineer" not in draft["body"] and ", based in" in draft["body"]


# ======================================================================================
# 8. Outreach after relevance, quality or candidate-policy rejection
# ======================================================================================
GATED = {"is_relevant": True, "quality_status": "pass", "status": "application_ready"}


@pytest.mark.parametrize(
    ("overrides", "phrase"),
    [
        ({"is_relevant": False}, "not confirmed as a relevant"),
        ({"quality_status": "reject"}, "did not pass quality"),
        ({"quality_status": "manual_review"}, "did not pass quality"),
        ({"status": "rejected"}, "the job is rejected"),
        ({"status": "not_relevant"}, "the job is not relevant"),
        ({"title": "Senior AI Engineer"}, "hard gate"),
        ({"remote_type": "hybrid"}, "hard gate"),
        ({"official_vacancy_status": "unknown"}, "not explicitly verified as open"),
        ({"description": NO_EMPLOYEE_WORDING}, "review decision does not authorise outreach"),
    ],
)
def test_vacancy_outreach_blocked_for_rejected_irrelevant_or_review_jobs(overrides, phrase):
    job = ready_job(**{**GATED, **overrides})
    reasons = outreach_block_reasons(job, mode="vacancy")
    assert any(phrase in item for item in reasons), reasons


def test_vacancy_outreach_allowed_only_when_every_gate_passes():
    assert outreach_block_reasons(ready_job(**GATED), mode="vacancy") == []
    assert outreach_block_reasons(ready_job(**GATED, metadata={"application_gates": {"decision": "review"}}),
                                  mode="vacancy")


def test_speculative_outreach_tolerates_only_role_eligibility_review():
    unknown_india = ready_job(**GATED, location="Remote", description=READY_DESCRIPTION.replace(
        " This is a remote role open to candidates in India.", " This is a remote role."))
    assert unknown_india["eligibility_status"] == E.UNKNOWN_REQUIRES_REVIEW.value
    assert outreach_block_reasons(unknown_india, mode="speculative") == []
    assert outreach_block_reasons(unknown_india, mode="vacancy")
    for overrides in ({"is_relevant": False}, {"quality_status": "reject"}, {"title": "Staff ML Engineer"}):
        assert outreach_block_reasons({**unknown_india, **overrides}, mode="speculative"), overrides


@pytest.mark.asyncio
async def test_outreach_agent_refuses_irrelevant_or_quality_rejected_jobs():
    for overrides in ({"is_relevant": False}, {"quality_status": "reject"}):
        job = ready_job(**{**GATED, **overrides}, metadata={
            "recruiting_email": "careers@example.ai", "recruiting_email_evidence_url": POSTING_URL})
        outcome = await RecruiterOutreachAgent().execute(AgentTaskMessage(
            target_agent="RecruiterOutreachAgent", task_type="t",
            payload={"job": job, "profile": verified_profile(), "company_research": RESEARCH},
        ))
        assert outcome.data["draft_created"] is False
        assert outcome.data["status"] == "outreach_gate_blocked"


@pytest.mark.asyncio
async def test_pipeline_drafts_no_outreach_after_relevance_rejection(env, monkeypatch):  # noqa: F811
    from job_hunter.schemas import ScanRequest

    monkeypatch.setattr(orchestrator, "role_relevance",
                        lambda title, description: {"relevant": False, "reason": "test: not a target role",
                                                    "tier": "other"})
    await orchestrator.run_scan(env, ScanRequest(sources=["jobicy"]))
    job = env.query(Job).filter_by(title="LLM Engineer").one()
    assert job.is_relevant is False
    assert env.query(Application).filter_by(job_id=job.id).count() == 0


@pytest.mark.asyncio
async def test_pipeline_drafts_no_outreach_after_quality_rejection(env, monkeypatch):  # noqa: F811
    from job_hunter.schemas import ScanRequest

    async def reject_quality(message):
        return AgentOutcome(status=TaskStatus.COMPLETED, data={"quality_status": "reject", "issues": ["spam"]})

    monkeypatch.setattr(AGENT_SERVICES["QualityAssuranceAgent"], "execute", reject_quality)
    await orchestrator.run_scan(env, ScanRequest(sources=["jobicy"]))
    job = env.query(Job).filter_by(title="LLM Engineer").one()
    assert job.quality_status == "reject"
    assert env.query(Application).filter_by(job_id=job.id).count() == 0


@pytest.mark.asyncio
async def test_pipeline_drafts_no_outreach_for_a_review_only_vacancy(env, monkeypatch):  # noqa: F811
    from job_hunter.schemas import ScanRequest

    async def unknown(provider, slug, url="", posting_id=""):
        return {"status": "unknown", "checked_url": url, "evidence": "timeout", "checked_at": "now"}

    monkeypatch.setattr(orchestrator, "verify_vacancy", unknown)
    await orchestrator.run_scan(env, ScanRequest(sources=["jobicy"]))
    job = env.query(Job).filter_by(title="LLM Engineer").one()
    assert job.status == "needs_review"
    assert env.query(Application).filter_by(job_id=job.id, channel="local_email_draft").count() == 0


@pytest.mark.asyncio
async def test_pipeline_still_drafts_outreach_when_every_gate_passes(env):  # noqa: F811
    from job_hunter.schemas import ScanRequest

    await orchestrator.run_scan(env, ScanRequest(sources=["jobicy"]))
    job = env.query(Job).filter_by(title="LLM Engineer").one()
    email = env.query(Application).filter_by(job_id=job.id, channel="local_email_draft").one()
    assert email.status == "AWAITING_APPROVAL" and email.sent_at is None


# ======================================================================================
# 9. A previously approved email after its packet is withdrawn
# ======================================================================================
def _approved_email(session) -> tuple[Job, Application, str]:
    job = Job(fingerprint="revocation", source="greenhouse", title="Junior AI Engineer", company="Example AI",
              metadata_json={"application_gates": {"decision": "pass"}})
    session.add(job)
    session.flush()
    email = Application(job_id=job.id, channel="local_email_draft", status="APPROVED", subject="Hello",
                        body="Body", recipient="careers@example.ai", gmail_draft_id="draft-1",
                        result={"recipient": "careers@example.ai", "evidence_url": "https://example.ai/careers"})
    session.add(email)
    session.flush()
    digest = content_sha256("subject", "body")
    session.add(Approval(entity_type="application", entity_id=str(email.id), action="email_send",
                         content_sha256=digest))
    session.commit()
    return job, email, digest


def test_withdrawal_revokes_an_approved_email_in_permission_guard(env):  # noqa: F811
    session = env
    job, email, digest = _approved_email(session)
    guard = PermissionGuard(_open_settings(), session)
    check = lambda: guard.check(  # noqa: E731
        OutboundAction.EMAIL_SEND, entity_type="application", entity_id=email.id, content_hash=digest)
    assert check().allowed is True  # the approval works before withdrawal (reproduces the risk)

    orchestrator.PersistentOrchestrator(session)._withdraw_stale_packets(job, ["Vacancy closed."])
    session.commit()
    decision = check()
    assert decision.allowed is False
    assert any("withdrawn" in reason for reason in decision.reasons)
    assert any("No current human approval" in reason for reason in decision.reasons)
    assert email.status == "DISMISSED" and email.authorized_at is None
    assert email.result["withdrawn_by_system"] and email.result["send_blocked"]
    revocations = session.query(Approval).filter_by(entity_id=str(email.id), decision="revoked").all()
    assert {row.action for row in revocations} == {a.value for a in OutboundAction if a.value in {
        "application_submit", "email_send", "follow_up_send", "contact_form_submit"}}
    # The original approval row is kept for the audit trail (append-only).
    assert session.query(Approval).filter_by(entity_id=str(email.id), decision="approved").count() == 1
    assert active_approval_count(session, "application", email.id) == 0


def test_old_approval_never_becomes_usable_again_after_revocation(env):  # noqa: F811
    session = env
    job, email, digest = _approved_email(session)
    guard = PermissionGuard(_open_settings(), session)
    revoke_approvals(session, entity_type="application", entity_id=email.id, reason="test withdrawal")
    session.commit()
    # Even if the same content is re-prepared and the packet somehow returns to APPROVED...
    email.status = "APPROVED"
    email.result = {**(email.result or {}), "withdrawn_by_system": False}
    session.commit()
    assert guard.has_valid_approval(OutboundAction.EMAIL_SEND, "application", str(email.id), digest) is False
    assert guard.check(OutboundAction.EMAIL_SEND, entity_type="application", entity_id=email.id,
                       content_hash=digest).allowed is False
    # ...only a fresh human approval given after the revocation authorises it.
    session.add(Approval(entity_type="application", entity_id=str(email.id), action="email_send",
                         content_sha256=digest))
    session.commit()
    assert guard.check(OutboundAction.EMAIL_SEND, entity_type="application", entity_id=email.id,
                       content_hash=digest).allowed is True


def test_api_refuses_to_send_or_reapprove_a_withdrawn_email(env, monkeypatch):  # noqa: F811
    session = env
    job, email, _digest = _approved_email(session)
    monkeypatch.setattr(api, "get_settings", lambda: _open_settings())
    orchestrator.PersistentOrchestrator(session)._withdraw_stale_packets(job, ["Gate failed."])
    session.commit()
    with pytest.raises(HTTPException) as sent:
        api.send_application_email(email.id, session)
    assert sent.value.status_code == 409 and "DISMISSED" in str(sent.value.detail)
    for decision in ("approved", "revoked"):
        with pytest.raises(HTTPException) as approved:
            api.approve_application(email.id, ApprovalRequest(action="email_send", decision=decision), session)
        assert approved.value.status_code == 409
    check = api.permission_check(session, {"action": "email_send", "application_id": email.id})
    assert check["allowed"] is False
    assert email.sent_at is None


def test_dismissal_in_review_revokes_approvals(env):  # noqa: F811
    session = env
    _job, email, digest = _approved_email(session)
    email.status = "AWAITING_APPROVAL"
    session.commit()
    api.review_application(email.id, api.ApplicationReviewRequest(decision="dismissed"), session)
    assert email.status == "DISMISSED"
    assert active_approval_count(session, "application", email.id) == 0
    assert PermissionGuard(_open_settings(), session).check(
        OutboundAction.EMAIL_SEND, entity_type="application", entity_id=email.id, content_hash=digest
    ).allowed is False


def test_hard_gate_failure_on_the_job_blocks_an_approved_email(env):  # noqa: F811
    session = env
    job, email, digest = _approved_email(session)
    job.metadata_json = {"application_gates": {"decision": "reject"}}
    session.commit()
    decision = PermissionGuard(_open_settings(), session).check(
        OutboundAction.EMAIL_SEND, entity_type="application", entity_id=email.id, content_hash=digest)
    assert decision.allowed is False and any("hard application gate" in r for r in decision.reasons)


@pytest.mark.asyncio
async def test_pipeline_withdrawal_revokes_approved_email_and_packet(env, monkeypatch):  # noqa: F811
    from job_hunter.schemas import ScanRequest

    session = env
    await orchestrator.run_scan(session, ScanRequest(sources=["jobicy"]))
    job = session.query(Job).filter_by(title="LLM Engineer").one()
    packet = session.query(Application).filter_by(job_id=job.id, channel="official_application_url").one()
    email = session.query(Application).filter_by(job_id=job.id, channel="local_email_draft").one()
    api.approve_application(email.id, ApprovalRequest(action="email_send"), session)
    api.approve_application(packet.id, ApprovalRequest(action="application_submit"), session)
    email_hash = api._application_content_hash(email, session)
    packet_hash = api._application_content_hash(packet, session)
    guard = PermissionGuard(_open_settings(), session)
    assert guard.has_valid_approval(OutboundAction.EMAIL_SEND, "application", str(email.id), email_hash)

    async def closed(provider, slug, url="", posting_id=""):
        return {"status": "closed", "checked_url": url, "evidence": "gone", "checked_at": "now"}

    monkeypatch.setattr(orchestrator, "verify_vacancy", closed)
    await orchestrator.PersistentOrchestrator(session).process_job(job, __import__("uuid").uuid4())
    session.refresh(email)
    session.refresh(packet)
    assert email.status == "DISMISSED" and packet.status == "DISMISSED"
    for application, action, digest in (
        (email, OutboundAction.EMAIL_SEND, email_hash),
        (packet, OutboundAction.APPLICATION_SUBMIT, packet_hash),
    ):
        assert guard.check(action, entity_type="application", entity_id=application.id,
                           content_hash=digest).allowed is False

    # The vacancy reopens and an identical packet is re-prepared: the old approval stays dead.
    async def reopened(provider, slug, url="", posting_id=""):
        return {"status": "open", "checked_url": url, "evidence": "listed", "checked_at": "now"}

    monkeypatch.setattr(orchestrator, "verify_vacancy", reopened)
    await orchestrator.PersistentOrchestrator(session).process_job(job, __import__("uuid").uuid4())
    session.refresh(packet)
    session.refresh(email)
    assert packet.status == "AWAITING_APPROVAL"
    assert "human_review" not in (packet.result or {})
    assert active_approval_count(session, "application", packet.id) == 0
    assert guard.has_valid_approval(OutboundAction.APPLICATION_SUBMIT, "application", str(packet.id),
                                    api._application_content_hash(packet, session)) is False
    assert email.status == "DISMISSED"  # a withdrawn email is never resurrected automatically
