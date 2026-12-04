"""Regression tests for the P0 findings of the Codex full-autonomy audit (3 December 2026).

Every test uses local fixtures and mocked services only: no network, no Gmail, no submission.
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import pytest

from job_hunter import orchestrator
from job_hunter.agents import application as application_module
from job_hunter.agents import company_research, global_research
from job_hunter.agents.application import ApplicationAgent, standard_answers
from job_hunter.candidate_policy import MAX_REQUIRED_EXPERIENCE_YEARS, evaluate_candidate_policy
from job_hunter.models import Application, Job
from job_hunter.policy import application_gate_report, classify_india_eligibility
from job_hunter.provenance import classify_page_type, now_iso
from job_hunter.resume_import import extract_profile
from job_hunter.schemas import AgentTaskMessage, EligibilityStatus, JobInput, ScanRequest
from job_hunter.sources.base import SourceFetchResult
from job_hunter.taxonomy import required_experience, required_years, seniority_assessment
from job_hunter.truth import validate_answers, validate_application_truth, validate_cover_letter
from job_hunter.vacancy import evaluate_vacancy
from job_hunter.writing import compose_cover_letter
from tests.p0_fixtures import POSTING_URL, ready_job, verified_identity, verified_profile
from tests.test_company_research import FakeClient
from tests.test_orchestrator_pipeline import env  # noqa: F401 - pytest fixture

E = EligibilityStatus
NO_STOP = {"emergency_stop": False}


def _job(**overrides):
    base = {
        "title": "AI Engineer",
        "company": "Example AI",
        # The employer's own domain: evidence is trusted only from here or a verified board,
        # and only because the identity below was independently verified (not the company_url).
        "company_url": "https://example.ai",
        "employer_identity": verified_identity(),
        "description": "",
        "location": "Remote",
        "remote_type": "remote",
        "source_url": "https://jobicy.com/jobs/1",
    }
    return {**base, **overrides}


def _gate(job):
    return application_gate_report(job, NO_STOP, 70)


# --------------------------------------------------------------------------------------
# 1. Strict candidate policy gate
# --------------------------------------------------------------------------------------
def test_fully_evidenced_junior_remote_india_role_passes_every_gate():
    report = _gate(ready_job())
    assert report["ready"] is True and report["decision"] == "pass"
    checks = report["candidate_policy"]["checks"]
    assert {name: check["decision"] for name, check in checks.items()} == {
        "remote": "pass",
        "india": "pass",
        "employment_model": "pass",
        "seniority": "pass",
        "experience": "pass",
        "english": "pass",
    }


@pytest.mark.parametrize(
    ("overrides", "failed_check"),
    [
        ({"title": "Senior AI Engineer"}, "seniority"),
        ({"title": "Staff ML Engineer"}, "seniority"),
        ({"description": "Remote role open to candidates in India. Full-time employee position. 3+ years of experience."}, "experience"),
        ({"remote_type": "hybrid"}, "remote"),
        ({"remote_type": "onsite", "location": "Bengaluru, India"}, "remote"),
        ({"description": "Remote role open to candidates in India. Full-time employee position. 0-1 years of experience. Fluent German is required."}, "english"),
    ],
)
def test_score_of_100_never_overrides_a_failed_hard_gate(overrides, failed_check):
    job = ready_job(score=100, **overrides)
    report = _gate(job)
    assert report["ready"] is False
    assert report["decision"] == "reject"
    assert report["candidate_policy"]["checks"][failed_check]["decision"] == "reject"
    agent = asyncio.run(ApplicationAgent().execute(AgentTaskMessage(
        target_agent="ApplicationAgent", task_type="prepare_application_packet",
        payload={"job": job, "profile": verified_profile(), "controls": {}},
    )))
    assert agent.data["ready"] is False and agent.data["gate_decision"] == "reject"
    assert agent.data["submission_attempted"] is False


def test_ineligible_india_status_is_a_hard_rejection_even_at_score_100():
    job = ready_job(score=100, location="Worldwide",
                    description="Remote worldwide except India. Full-time employee position. 0-1 years of experience.")
    assert job["eligibility_status"] == E.INELIGIBLE.value
    report = _gate(job)
    assert report["decision"] == "reject"
    assert report["candidate_policy"]["checks"]["india"]["decision"] == "reject"


@pytest.mark.parametrize(
    ("overrides", "review_check"),
    [
        ({"remote_type": "unknown", "location": "",
          "description": "Open to candidates in India. Full-time employee position. 0-1 years of experience."}, "remote"),
        ({"job_type": "", "description": "Remote role open to candidates in India. 0-1 years of experience with Python. We build agents for clinics."}, "employment_model"),
        ({"title": "AI Engineer", "description": "Remote role open to candidates in India. Full-time employee position. Python and RAG."}, "seniority"),
        ({"title": "Junior AI Engineer", "description": "Remote role open to candidates in India. Full-time employee position. Several years of experience building ML systems."}, "experience"),
        ({"language": "", "description": "Remote role open to candidates in India. Full-time employee position."}, "english"),
        ({"title": "AI Intern"}, "seniority"),
    ],
)
def test_unknown_or_ambiguous_conditions_go_to_manual_review(overrides, review_check):
    report = _gate(ready_job(score=100, **overrides))
    assert report["ready"] is False
    assert report["decision"] == "review"
    assert report["candidate_policy"]["checks"][review_check]["decision"] == "review"


def test_unknown_india_eligibility_goes_to_review_not_a_packet():
    job = ready_job(description="Fully remote role. Full-time employee position. 0-1 years of experience with Python.",
                    location="Remote")
    assert job["eligibility_status"] == E.UNKNOWN_REQUIRES_REVIEW.value
    report = _gate(job)
    assert report["decision"] == "review"
    assert report["candidate_policy"]["checks"]["india"]["decision"] == "review"


def test_listed_remote_but_description_requires_office_presence_needs_review():
    job = ready_job(description=ready_job()["description"] + " This is a hybrid role with three days a week in the office.")
    check = evaluate_candidate_policy(job).checks["remote"]
    assert check.decision == "review"


# --------------------------------------------------------------------------------------
# 2. Experience and seniority parsing
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "lower", "upper", "decision"),
    [
        ("0-1 years of experience", 0, 1, "pass"),
        ("0–1 years of professional experience", 0, 1, "pass"),
        ("1-2 years of experience", 1, 2, "reject"),
        ("1 to 2 years of experience in ML", 1, 2, "reject"),
        ("2+ years of experience", 2, None, "reject"),
        ("Minimum 2 years of experience", 2, None, "reject"),
        ("Minimum of 2 years experience with Python", 2, None, "reject"),
        ("Up to 1 year of experience", 0, 1, "pass"),
        ("1+ years of experience", 1, None, "pass"),
        ("More than 1 year of experience", 1.5, None, "reject"),
        ("6+ months of experience with Python", 0.5, None, "pass"),
        ("Between 1 and 2 years experience", 1, 2, "reject"),
    ],
)
def test_experience_ranges_keep_both_bounds(text, lower, upper, decision):
    parsed = required_experience(text)
    assert parsed["lower"] == lower
    assert parsed["upper"] == upper
    job = ready_job(description=f"Remote role open to candidates in India. Full-time employee position. {text}.")
    assert evaluate_candidate_policy(job).checks["experience"].decision == decision


def test_zero_lower_bound_is_no_longer_discarded():
    assert required_years("0-1 years of experience") == 0
    assert required_experience("0-1 years of experience")["required"] == 1


def test_strictest_of_conflicting_experience_mentions_wins():
    parsed = required_experience("Requirements: 0-1 years of experience. Nice to have: 3+ years with PyTorch.")
    assert parsed["required"] == 3
    job = ready_job(description="Remote role open to candidates in India. Full-time employee position. "
                    "Requirements: 0-1 years of experience. Nice to have: 3+ years with PyTorch.")
    assert evaluate_candidate_policy(job).checks["experience"].decision == "reject"
    assert MAX_REQUIRED_EXPERIENCE_YEARS == 1.0


@pytest.mark.parametrize(
    "text",
    [
        "Several years of experience building ML systems.",
        "Extensive experience with production LLMs.",
        "Years of experience shipping models.",
    ],
)
def test_ambiguous_experience_wording_is_flagged(text):
    parsed = required_experience(text)
    assert parsed["ambiguous"] is True and parsed["required"] is None


def test_company_age_and_contract_length_are_not_experience():
    assert required_experience("Founded 10 years ago, we now have 3 offices.")["mentions"] == []
    assert required_experience("We offer a 12-month contract.")["mentions"] == []


@pytest.mark.parametrize(
    ("title", "description"),
    [
        ("Mid-level AI Engineer", ""),
        ("Senior ML Engineer", ""),
        ("Sr. AI Engineer", ""),
        ("Lead AI Engineer", ""),
        ("Principal AI Scientist", ""),
        ("Staff Machine Learning Engineer", ""),
        ("AI Engineer II", ""),
        ("Machine Learning Engineer 3", ""),
        ("Junior/Senior AI Engineer", ""),  # misleading mixed title
        ("Associate Director, AI", ""),
        ("AI Engineer", "This is a senior role building agents for hospitals."),
    ],
)
def test_non_entry_seniority_is_rejected_including_misleading_titles(title, description):
    assessment = seniority_assessment(title, description)
    assert assessment["level"] not in {"junior", "intern", "unknown"}
    job = ready_job(title=title, description=(description + " " if description else "")
                    + "Remote role open to candidates in India. Full-time employee position. 0-1 years of experience.")
    assert evaluate_candidate_policy(job).checks["seniority"].decision == "reject"


@pytest.mark.parametrize("title", ["Junior AI Engineer", "Graduate ML Engineer", "Entry-level AI Engineer", "Associate AI Engineer"])
def test_junior_titles_pass_seniority(title):
    assert seniority_assessment(title)["level"] == "junior"
    assert evaluate_candidate_policy(ready_job(title=title)).checks["seniority"].decision == "pass"


# --------------------------------------------------------------------------------------
# 3. India eligibility: negative evidence precedence
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "description",
    [
        "This is a remote role open worldwide except India.",
        "Work from anywhere in the world. We hire in all countries excluding India.",
        "Remote worldwide. We are not hiring in India at this time.",
        "Fully remote, worldwide. Unfortunately we cannot hire candidates located in India.",
        "This position is remote only within the US.",
        "Remote worldwide. You must be legally authorized to work in Canada.",
        "Work from anywhere in the US.",
    ],
)
def test_negative_india_evidence_defeats_worldwide_wording(description):
    result = classify_india_eligibility(_job(description=description))
    assert result["status"] == E.INELIGIBLE.value
    assert result["details"]["evidence_quote"]


def test_exclusion_in_the_location_field_is_not_positive_india_evidence():
    result = classify_india_eligibility(_job(location="Worldwide (except India)"))
    assert result["status"] == E.INELIGIBLE.value


def test_not_hiring_in_india_no_longer_matches_the_positive_phrase():
    # "not hiring in India" contains the positive phrase "hiring in india".
    result = classify_india_eligibility(_job(description="Remote role. We are not hiring in India."))
    assert result["status"] == E.INELIGIBLE.value


def test_posting_that_both_includes_and_excludes_india_needs_review():
    result = classify_india_eligibility(
        _job(description="Open to candidates in India. Not available in India for contractors.")
    )
    assert result["status"] == E.UNKNOWN_REQUIRES_REVIEW.value
    assert result["details"]["india_negative_evidence"]


def test_employer_presence_in_india_never_implies_role_eligibility():
    for text in (
        "Our employees are based in India and Germany. Fully remote role.",
        "We have a large engineering office in Bengaluru.",
        "Our team members are based in India.",
    ):
        result = classify_india_eligibility(_job(description=text))
        assert result["status"] == E.UNKNOWN_REQUIRES_REVIEW.value, text


def _role_level_item(**overrides):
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


def test_current_official_role_level_posting_resolves_the_conflict():
    job = _job(description="Remote worldwide except India.")
    resolved = classify_india_eligibility(job, [_role_level_item()])
    assert resolved["status"] == E.ELIGIBLE_CONFIRMED.value
    assert resolved["details"]["conflict_resolution"]
    assert resolved["details"]["india_negative_evidence"]
    assert resolved["details"]["evidence_page_type"] == "job_posting"
    assert resolved["details"]["evidence_role_level"] is True


@pytest.mark.parametrize(
    "overrides",
    [
        {"retrieved_at": (datetime.now(UTC) - timedelta(days=90)).isoformat()},  # not current
        {"page_type": "careers", "role_level": False},  # company-level, not role-level
        {"url": "https://example.ai/", "page_type": "homepage", "role_level": False},  # not official careers
    ],
)
def test_stale_generic_or_non_role_sources_do_not_resolve_the_conflict(overrides):
    job = _job(description="Remote worldwide except India.")
    result = classify_india_eligibility(job, [_role_level_item(**overrides)])
    assert result["status"] == E.INELIGIBLE.value


def test_employer_site_exclusion_beats_worldwide_posting_wording():
    job = _job(description="This is a fully remote role. Work from anywhere in the world.")
    company = [{
        "url": "https://example.ai/careers",
        "claim": "We are currently unable to hire in India.",
        "source": "employer_careers_page",
        "page_type": "careers",
    }]
    result = classify_india_eligibility(job, company)
    assert result["status"] == E.INELIGIBLE.value
    assert result["details"]["evidence_url"] == "https://example.ai/careers"
    assert result["details"]["evidence_page_type"] == "careers"


def test_aggregator_exclusion_needs_explicit_india_on_the_official_posting():
    metadata = {
        "official_posting_lookup": {"provider": "greenhouse"},
        "aggregator_listing": {"description": "Remote worldwide except India.", "location": "Worldwide",
                               "source_url": "https://jobicy.com/jobs/9"},
    }
    silent = _job(source_url="https://jobicy.com/jobs/9", official_vacancy_url=POSTING_URL,
                  description="Remote role building agents.", metadata=metadata)
    assert classify_india_eligibility(silent)["status"] == E.INELIGIBLE.value
    explicit = {**silent, "description": "This remote role is open to candidates in India."}
    result = classify_india_eligibility(explicit)
    assert result["status"] == E.ELIGIBLE_CONFIRMED.value
    assert result["details"]["conflict_resolution"]
    assert result["details"]["evidence_url"] == POSTING_URL


def test_employee_contractor_and_eor_get_distinct_evidenced_labels():
    vendor_only = classify_india_eligibility(
        _job(description="Remote role open to candidates in India. We use Deel for payroll.")
    )
    eor = classify_india_eligibility(
        _job(description="We hire employees based in India through our employer of record.")
    )
    contractor = classify_india_eligibility(
        _job(description="Independent contractor role, open to candidates in India.")
    )
    employee = classify_india_eligibility(
        _job(description="Full-time employee position. Remote role open to candidates in India.")
    )
    assert vendor_only["status"] == E.ELIGIBLE_CONFIRMED.value
    assert vendor_only["details"]["eor_available"] is None
    assert vendor_only["details"]["employment_model"] == "unspecified"
    assert eor["status"] == E.ELIGIBLE_EOR.value and eor["details"]["employment_model"] == "eor"
    assert contractor["status"] == E.ELIGIBLE_CONTRACTOR.value
    assert contractor["details"]["employment_model"] == "contractor"
    assert employee["status"] == E.ELIGIBLE_CONFIRMED.value
    assert employee["details"]["employment_model"] == "employee"
    assert employee["details"]["employment_model_evidence"]


# --------------------------------------------------------------------------------------
# 4. Evidence provenance
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("url", "title", "expected"),
    [
        ("https://example.ai/", "Example AI — we're hiring!", "homepage"),
        ("https://example.ai/about", "About us", "about"),
        ("https://example.ai/products/agents", "Products", "products"),
        ("https://example.ai/careers", "Careers", "careers"),
        ("https://example.ai/company/jobs", "", "careers"),
        ("https://example.ai/join", "Careers at Example AI", "careers"),
        ("https://example.ai/blog/hiring", "", "blog"),
    ],
)
def test_page_type_comes_from_the_page_actually_fetched(url, title, expected):
    assert classify_page_type(url, title) == expected


def test_eligibility_decision_retains_full_provenance():
    result = classify_india_eligibility(ready_job())
    details = result["details"]
    assert details["evidence_url"] == POSTING_URL
    assert details["evidence_domain"] == "boards.greenhouse.io"
    assert details["evidence_page_type"] == "job_posting"
    assert "candidates in India" in details["evidence_quote"]
    assert details["evidence_retrieved_at"] and details["verified_at"]
    assert details["evidence_role_level"] is True
    assert details["evidence_confidence"] == result["confidence"]
    item = result["evidence"][0]
    assert {"url", "domain", "page_type", "quote", "retrieved_at", "role_level", "confidence"} <= set(item)


def test_aggregator_posting_is_labelled_as_an_aggregator_page():
    result = classify_india_eligibility(_job(description="This remote role is open to candidates in India."))
    assert result["details"]["evidence_page_type"] == "aggregator_job_posting"
    assert result["details"]["evidence_domain"] == "jobicy.com"


@pytest.mark.parametrize("url", ["https://example.ai/", "https://example.ai/about", "https://example.ai/products"])
def test_legacy_careers_label_on_generic_pages_is_not_trusted(url):
    job = _job(title="Engineer")
    item = {"url": url, "claim": "Remote role open to candidates in India.", "source": "employer_careers_page"}
    assert classify_india_eligibility(job, [item])["status"] == E.UNKNOWN_REQUIRES_REVIEW.value


@pytest.mark.asyncio
async def test_followup_research_on_a_homepage_is_not_labelled_as_careers(monkeypatch):
    homepage = """<html><head><title>Example AI</title></head><body>
      <p>Candidates in India may work remotely with our team.</p>
      <a href="/careers">Careers</a></body></html>"""
    careers = """<html><head><title>Careers | Example AI</title></head><body>
      <p>Candidates in India may work remotely with us on any open role.</p></body></html>"""
    FakeClient.pages = {
        "https://example.com/robots.txt": ("User-agent: *\nAllow: /", "text/plain"),
        "https://example.com/": (homepage, "text/html"),
        "https://example.com/careers": (careers, "text/html"),
    }
    FakeClient.request_log = []
    monkeypatch.setattr(company_research.httpx, "AsyncClient", FakeClient)

    def safe_url(value: str):
        parsed = urlparse(value)
        if parsed.hostname != "example.com":
            return None
        target = urlunparse((parsed.scheme, parsed.netloc, parsed.path or "/", "", parsed.query, ""))
        return target, f"{parsed.scheme}://{parsed.hostname}/", parsed.hostname

    monkeypatch.setattr(company_research, "_safe_official_url", safe_url)
    outcome = await company_research.CompanyWebsiteIntelligenceAgent().execute(AgentTaskMessage(
        target_agent="CompanyWebsiteIntelligenceAgent",
        task_type="eligibility_followup_research",
        payload={"job": {"company": "Example AI", "company_url": "https://example.com", "title": "AI Engineer"}},
    ))
    # India-eligibility evidence items (other evidence kinds describe the company, not eligibility).
    india = [item for item in outcome.evidence if "India" in str(item.get("claim")) and "role_level" in item]
    homepage_items = [item for item in india if item["url"] == "https://example.com/"]
    careers_items = [item for item in india if item["url"] == "https://example.com/careers"]
    assert homepage_items and careers_items
    assert all(item["source"] == "company_website" and item["page_type"] == "homepage" for item in homepage_items)
    assert all(item["source"] == "employer_careers_page" and item["page_type"] == "careers" for item in careers_items)
    for item in india:
        assert item["domain"] == "example.com" and item["quote"] and item["retrieved_at"]
        assert item["role_level"] is False and 0 < item["confidence"] <= 1


# --------------------------------------------------------------------------------------
# 5. Active vacancy verification
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("overrides", "decision", "phrase"),
    [
        ({"official_vacancy_status": "unknown"}, "review", "not explicitly verified as open"),
        ({"official_vacancy_status": "closed"}, "reject", "closed"),
        ({"official_verified_at": (datetime.now(UTC) - timedelta(hours=100)).isoformat()}, "review", "stale"),
        ({"official_verified_at": None}, "review", "no verification timestamp"),
        ({"application_url": "https://jobicy.com/apply/1"}, "review", "aggregator"),
        ({"official_vacancy_url": "https://remotive.com/jobs/1"}, "review", "employer-origin"),
        ({"official_vacancy_url": "", "application_url": "https://unrelated.example/apply"}, "review", "employer"),
    ],
)
def test_vacancy_must_be_employer_origin_open_and_fresh(overrides, decision, phrase):
    job = ready_job(score=100, **overrides)
    vacancy = evaluate_vacancy(job)
    assert vacancy["decision"] == decision
    assert any(phrase in reason for reason in vacancy["reasons"]), vacancy["reasons"]
    report = _gate(job)
    assert report["ready"] is False and report["decision"] == decision


def test_employer_domain_posting_with_verified_open_status_passes():
    url = "https://careers.example.ai/jobs/junior-ai-engineer"
    job = ready_job(source="jobicy", source_url="https://jobicy.com/jobs/1", application_url=url,
                    official_vacancy_url=url)
    assert evaluate_vacancy(job)["decision"] == "pass"
    assert _gate(job)["ready"] is True


async def _scan(session):
    await orchestrator.run_scan(session, ScanRequest(sources=["jobicy"]))
    job = session.query(Job).filter_by(title="LLM Engineer").one()
    packets = session.query(Application).filter_by(job_id=job.id, channel="official_application_url").all()
    return job, packets


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "job_status"), [("unknown", "needs_review"), ("closed", "rejected")])
async def test_no_packet_for_unknown_or_closed_vacancy(env, monkeypatch, status, job_status):  # noqa: F811
    async def verify(provider, slug, url="", posting_id=""):
        return {"status": status, "checked_url": url, "evidence": "mocked", "checked_at": "now"}

    monkeypatch.setattr(orchestrator, "verify_vacancy", verify)
    job, packets = await _scan(env)
    assert packets == []
    assert job.status == job_status
    assert job.metadata_json["application_gates"]["vacancy"]["decision"] in {"review", "reject"}


@pytest.mark.asyncio
async def test_inconclusive_recheck_keeps_open_status_with_its_original_timestamp(env, monkeypatch):  # noqa: F811
    job, packets = await _scan(env)
    assert job.official_vacancy_status == "open" and len(packets) == 1
    first_verified = job.official_verified_at

    async def flaky(provider, slug, url="", posting_id=""):
        raise TimeoutError("mocked timeout")

    monkeypatch.setattr(orchestrator, "verify_vacancy", flaky)
    job, packets = await _scan(env)
    assert job.official_vacancy_status == "open"
    assert job.official_verified_at == first_verified
    assert job.metadata_json["official_vacancy_last_inconclusive"]["status"] == "unknown"


class AggregatorLinkSource:
    name = "jobicy"

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        job = JobInput(
            source="jobicy",
            source_job_id="agg-1",
            title="LLM Engineer",
            company="Example AI",
            location="Remote, India",
            remote_type="remote",
            job_type="Full-time",
            language="en",
            description=(
                "We are hiring an LLM Engineer. You will build RAG systems with LangChain and FAISS and "
                "Python for our clinical agents. This is a remote role open to candidates in India. "
                "Requirements: Python, LangChain, RAG. 0-1 years of experience."
            ),
            source_url="https://jobicy.com/jobs/agg-1",
            application_url="https://jobicy.com/apply/agg-1",
            company_url="https://example.ai",
            posted_at=datetime.now(UTC),
        )
        return SourceFetchResult("jobicy", [job], fetched_at=datetime.now(UTC), method="mock", raw_count=1)


@pytest.mark.asyncio
async def test_aggregator_application_link_cannot_bypass_employer_verification(env, monkeypatch):  # noqa: F811
    lookups: list[tuple[str, str]] = []

    async def lookup(company, title, **_kwargs):
        lookups.append((company, title))
        return None

    monkeypatch.setattr(global_research, "configured_sources", lambda _names, **_kw: [AggregatorLinkSource()])
    monkeypatch.setattr(orchestrator, "find_official_posting", lookup)
    job, packets = await _scan(env)
    assert lookups == [("Example AI", "LLM Engineer")]  # the employer lookup ran despite a link
    assert packets == []
    assert job.status == "needs_review"
    assert any("aggregator" in reason for reason in job.metadata_json["application_gates"]["blocked_reasons"])


# --------------------------------------------------------------------------------------
# 6. Application truth validation
# --------------------------------------------------------------------------------------
def test_composed_packet_for_verified_profile_has_no_unsupported_claims():
    profile, job = verified_profile(), ready_job()
    letter = compose_cover_letter(profile, job, {})
    answers = standard_answers(profile, job)
    assert validate_application_truth(
        cover_letter=letter["text"], answers=answers, profile=profile, job=job, research={}
    ) == []


@pytest.mark.parametrize(
    ("line", "phrase"),
    [
        ("I have 5 years of experience leading ML teams at Google.", "Unverified candidate statement"),
        ("I am applying for the Junior AI Engineer role. I am a Principal Research Scientist based in Noida, India.",
         "not a title stated in the CV"),
        ("I am applying for the Junior AI Engineer role. I am an AI Engineer based in Bengaluru, India.",
         "not verified"),
        ("I am applying for the Junior AI Engineer role. I am an AI Engineer based in Noida, India and hold a PhD in Robotics.",
         "Degree"),
        ("- Led a team of 12 engineers shipping a recommender system.", "not a verbatim CV statement"),
        ('Your site describes: "Example AI builds rockets for Mars." (example.ai). That is the kind of work I want to contribute to.',
         "Company quotation"),
    ],
)
def test_any_unsupported_cover_letter_claim_is_reported(line, phrase):
    profile, job = verified_profile(), ready_job()
    letter = compose_cover_letter(profile, job, {})["text"] + "\n\n" + line
    violations = validate_cover_letter(letter, profile=profile, job=job, research={})
    assert any(phrase in item for item in violations), violations


def test_unsupported_claim_blocks_packet_readiness(monkeypatch):
    profile, job = verified_profile(), ready_job()

    def invented(profile_arg, job_arg, research=None, highlights=None):
        letter = compose_cover_letter(profile_arg, job_arg, research)
        letter["text"] += "\n\nI have shipped production systems used by 10 million patients."
        return letter

    monkeypatch.setattr(application_module, "compose_cover_letter", invented)
    outcome = asyncio.run(ApplicationAgent().execute(AgentTaskMessage(
        target_agent="ApplicationAgent", task_type="prepare_application_packet",
        payload={"job": job, "profile": profile, "controls": {}},
    )))
    assert outcome.data["ready"] is False
    assert outcome.data["application_status"] == "blocked_truth_check"
    assert any("Unsupported claim" in reason for reason in outcome.data["blocked_reasons"])
    assert "cover_letter" not in outcome.data


@pytest.mark.parametrize(
    ("answers", "phrase"),
    [
        ({"location": {"value": "Bengaluru, India", "source": "cv"}}, "not in the imported CV"),
        ({"github": {"value": "https://github.com/someone-else", "source": "cv"}}, "not in the imported CV"),
        ({"years_of_experience": {"value": "3", "source": "manual_required"}}, "pre-filled"),
        ({"willing_to_relocate": {"value": "Yes", "source": "candidate_policy"}}, "not confirmed"),
        ({"salary_expectation": {"value": "20 LPA", "source": "llm_guess"}}, "no verifiable source"),
    ],
)
def test_unsupported_application_answers_are_reported(answers, phrase):
    violations = validate_answers(answers, profile=verified_profile())
    assert any(phrase in item for item in violations), violations


def test_configured_fallbacks_never_pose_as_cv_facts():
    text = "Test Candidate\nAI Engineer\ncandidate@example.com\nPROFESSIONAL SUMMARY\nAI engineer."
    profile = extract_profile(text, "resumes/x.pdf", "a" * 64)
    # Codex review item 6: configured fallbacks are not inserted at all (not even labelled).
    assert profile["field_provenance"]["location"] == "missing" and profile["location"] == ""
    assert set(profile["field_provenance"]["links"].values()) == {"missing"} and profile["links"] == {}
    answers = standard_answers(profile, {})
    assert answers["location"] == {"value": "India", "source": "candidate_policy"}
    assert not any(key in answers for key in ("linkedin", "github", "website"))
    letter = compose_cover_letter(profile, {"title": "Junior AI Engineer", "company": "X"}, {})["text"]
    assert "Noida" not in letter and "based in India" in letter


def test_links_and_location_read_from_the_cv_are_marked_as_cv():
    text = ("Test Candidate\nAI Engineer\ncandidate@example.com | linkedin.com/in/test-candidate | "
            "github.com/testcand | Noida, India\nPROFESSIONAL SUMMARY\nAI engineer.")
    profile = extract_profile(text, "resumes/x.pdf", "a" * 64)
    assert profile["field_provenance"]["location"] == "cv"
    assert profile["field_provenance"]["links"]["linkedin"] == "cv"
    assert profile["links"]["github"] == "https://github.com/testcand"
    assert standard_answers(profile, {})["github"] == {"value": "https://github.com/testcand", "source": "cv"}


@pytest.mark.asyncio
async def test_truth_failure_in_pipeline_prepares_no_packet(env, monkeypatch):  # noqa: F811
    def invented(profile_arg, job_arg, research=None, highlights=None):
        letter = compose_cover_letter(profile_arg, job_arg, research)
        letter["text"] += "\n\nI hold a PhD from Stanford."
        return letter

    monkeypatch.setattr(application_module, "compose_cover_letter", invented)
    job, packets = await _scan(env)
    assert packets == []
    assert job.status == "needs_review"
    assert "Unsupported claim" in job.rejection_reason


# --------------------------------------------------------------------------------------
# The original CV is never modified
# --------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_original_cv_is_unchanged_after_tailoring_and_packet_preparation(env, tmp_path: Path):  # noqa: F811
    original = tmp_path / "resumes" / "x.pdf"
    original.parent.mkdir(parents=True, exist_ok=True)
    original.write_bytes(b"%PDF-1.4 original candidate CV bytes")
    before = hashlib.sha256(original.read_bytes()).hexdigest()
    job, packets = await _scan(env)
    assert len(packets) == 1 and packets[0].status == "AWAITING_APPROVAL"
    assert hashlib.sha256(original.read_bytes()).hexdigest() == before
    assert packets[0].resume_variant and "resumes/x.pdf" not in packets[0].resume_variant


class SeniorRoleSource(AggregatorLinkSource):
    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        result = await super().fetch(limit)
        job = result.jobs[0].model_copy(update={
            "title": "Senior LLM Engineer",
            "application_url": POSTING_URL,
            "description": result.jobs[0].description.replace("0-1 years", "5+ years"),
        })
        return SourceFetchResult("jobicy", [job], fetched_at=datetime.now(UTC), method="mock", raw_count=1)


@pytest.mark.asyncio
async def test_hard_rejected_role_gets_no_packet_and_no_outreach_draft(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(global_research, "configured_sources", lambda _names, **_kw: [SeniorRoleSource()])
    await orchestrator.run_scan(env, ScanRequest(sources=["jobicy"]))
    job = env.query(Job).filter_by(title="Senior LLM Engineer").one()
    assert job.eligibility_status == E.ELIGIBLE_CONFIRMED.value  # India is fine; seniority is not
    assert job.status == "rejected" and job.pipeline_status == "REJECTED"
    assert "seniority" in job.rejection_reason and "experience" in job.rejection_reason
    assert env.query(Application).filter_by(job_id=job.id).count() == 0
