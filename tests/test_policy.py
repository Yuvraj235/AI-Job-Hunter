from job_hunter.policy import (
    classify_india_eligibility,
    evaluate_application_gates,
    is_forbidden_application_url,
)
from job_hunter.schemas import EligibilityStatus


def test_explicit_remote_india_eligibility_is_confirmed():
    result = classify_india_eligibility(
        {
            "title": "AI Engineer",
            "description": "This remote role is open to candidates in India.",
            "location": "Remote",
            "remote_type": "remote",
            "source_url": "https://jobs.example/1",
        }
    )
    assert result["status"] == EligibilityStatus.CONFIRMED_REMOTE_INDIA.value
    assert result["evidence"]


def test_generic_india_mention_does_not_confirm_eligibility():
    result = classify_india_eligibility(
        {
            "title": "AI Engineer",
            "description": "We serve customers in India and the United States.",
            "location": "Remote",
            "remote_type": "remote",
            "source_url": "https://jobs.example/1",
        }
    )
    assert result["status"] == EligibilityStatus.UNKNOWN_REQUIRES_INVESTIGATION.value


def test_worldwide_remote_role_is_confirmed():
    result = classify_india_eligibility(
        {
            "title": "AI Engineer",
            "description": "Remote worldwide role. Work from anywhere.",
            "location": "Remote",
            "remote_type": "remote",
            "source_url": "https://jobs.example/1",
        }
    )
    assert result["status"] == EligibilityStatus.CONFIRMED_REMOTE_INDIA.value


def test_country_restriction_and_relocation_are_rejected():
    base = {"title": "Engineer", "location": "Remote", "remote_type": "remote"}
    country = classify_india_eligibility(
        {**base, "description": "US only", "source_url": "https://jobs.example/1"}
    )
    relocation = classify_india_eligibility(
        {**base, "description": "Must relocate to Berlin", "source_url": "https://jobs.example/2"}
    )
    assert country["status"] == EligibilityStatus.REJECTED_COUNTRY_RESTRICTION.value
    assert relocation["status"] == EligibilityStatus.REJECTED_RELOCATION.value


def test_company_research_requires_job_eligibility_evidence_tag():
    job = {
        "title": "Engineer",
        "description": "",
        "location": "Remote",
        "remote_type": "remote",
        "source_url": "https://jobs.example/1",
    }
    generic = classify_india_eligibility(
        job, [{"claim": "Our office is based in India.", "source": "company_website"}]
    )
    explicit = classify_india_eligibility(
        job,
        [
            {
                "claim": "Remote role open to candidates in India.",
                "source": "company_website_job_eligibility",
            }
        ],
    )
    assert generic["status"] == EligibilityStatus.UNKNOWN_REQUIRES_INVESTIGATION.value
    assert explicit["status"] == EligibilityStatus.CONFIRMED_REMOTE_INDIA.value


def test_linkedin_and_indeed_urls_are_forbidden_even_with_credentials():
    assert is_forbidden_application_url("https://www.linkedin.com/jobs/view/123")
    assert is_forbidden_application_url("https://user:pass@in.indeed.com/viewjob?jk=123")
    assert is_forbidden_application_url("https://evil.com/linkedin.com/jobs") is False


def test_application_gate_requires_explicit_eligibility_quality_and_official_url():
    job = {
        "eligibility_status": EligibilityStatus.CONFIRMED_REMOTE_INDIA.value,
        "quality_status": "pass",
        "score": 80,
        "application_url": "https://careers.example/jobs/1",
    }
    ready, reasons = evaluate_application_gates(job, {"emergency_stop": False}, 70)
    assert ready and reasons == []
    job["application_url"] = "https://linkedin.com/jobs/view/1"
    ready, reasons = evaluate_application_gates(job, {"emergency_stop": False}, 70)
    assert not ready
    assert any("permanently blocked" in reason for reason in reasons)
