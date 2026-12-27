import pytest

from job_hunter.policy import (
    classify_india_eligibility,
    evaluate_application_gates,
    is_confirmed_eligible,
    is_forbidden_application_url,
)
from job_hunter.schemas import EligibilityStatus, normalize_eligibility
from tests.p0_fixtures import verified_identity

E = EligibilityStatus


def _job(**overrides):
    base = {
        "title": "AI Engineer",
        "description": "",
        "location": "Remote",
        "remote_type": "remote",
        "source_url": "https://jobs.example/1",
    }
    return {**base, **overrides}


def test_explicit_remote_india_eligibility_is_confirmed_with_quote_and_confidence():
    result = classify_india_eligibility(
        _job(description="This remote role is open to candidates in India. Apply now.")
    )
    assert result["status"] == E.ELIGIBLE_CONFIRMED.value
    assert result["evidence"]
    assert "candidates in India" in result["details"]["evidence_quote"]
    assert result["confidence"] >= 0.9
    assert result["details"]["verified_at"]
    assert result["details"]["source_url"] == "https://jobs.example/1"


def test_india_in_location_field_confirms_remote_role():
    result = classify_india_eligibility(_job(location="Remote, India"))
    assert result["status"] == E.ELIGIBLE_CONFIRMED.value
    assert result["confidence"] == 0.95


def test_generic_india_mention_does_not_confirm_eligibility():
    result = classify_india_eligibility(
        _job(description="We serve customers in India and the United States.")
    )
    assert result["status"] == E.UNKNOWN_REQUIRES_REVIEW.value


def test_existing_employee_presence_does_not_confirm_a_specific_roles_eligibility():
    for description in (
        "Our remote employees are based in India.",
        "Our remote employees are based in India and we are hiring engineers.",
        "Our team members are based in India.",
    ):
        result = classify_india_eligibility(_job(description=description))
        assert result["status"] == E.UNKNOWN_REQUIRES_REVIEW.value


def test_explicit_eor_hiring_of_india_based_employees_confirms_eligibility():
    result = classify_india_eligibility(
        _job(description="We hire employees based in India through our employer of record.")
    )
    assert result["status"] == E.ELIGIBLE_EOR.value


def test_word_remote_alone_never_confirms():
    result = classify_india_eligibility(_job(description="Fully remote team. Great benefits."))
    assert result["status"] == E.UNKNOWN_REQUIRES_REVIEW.value
    assert result["confidence"] == 0.0


def test_worldwide_remote_role_is_confirmed():
    result = classify_india_eligibility(_job(description="Remote worldwide role. Work from anywhere."))
    assert result["status"] == E.ELIGIBLE_CONFIRMED.value
    assert result["details"]["eligible_countries"] == ["Worldwide"]


def test_work_from_anywhere_perk_on_hybrid_berlin_role_is_not_eligibility():
    # Regression: GetYourGuide "Senior Executive Recruiter" (hybrid, Berlin) was a false positive.
    result = classify_india_eligibility(
        _job(
            title="Senior Executive Recruiter",
            description="Enjoy 3 weeks of work from anywhere each year. Hybrid office in Berlin.",
            location="Berlin",
            remote_type="hybrid",
        )
    )
    assert result["status"] == E.INELIGIBLE.value
    assert "relocation" in result["reason"]


def test_spelled_out_work_from_anywhere_perk_does_not_confirm_global_eligibility():
    result = classify_india_eligibility(
        _job(description="Remote employees may work from anywhere for a month each year.")
    )
    assert result["status"] == E.UNKNOWN_REQUIRES_REVIEW.value


def test_foreign_location_with_global_hiring_statement_stays_unknown():
    result = classify_india_eligibility(
        _job(location="South Korea", description="We hire anywhere in the world for some roles.")
    )
    assert result["status"] == E.UNKNOWN_REQUIRES_REVIEW.value


def test_country_restriction_and_relocation_are_ineligible():
    country = classify_india_eligibility(_job(description="US only"))
    relocation = classify_india_eligibility(_job(description="Must relocate to Berlin"))
    authorization = classify_india_eligibility(
        _job(description="You must be authorized to work in the United States.")
    )
    uk = classify_india_eligibility(_job(description="Candidates must be based in the UK."))
    for result in (country, relocation, authorization, uk):
        assert result["status"] == E.INELIGIBLE.value
        assert result["evidence"][-1]["quote"]


def test_relocation_enabled_moves_relocation_to_manual_review_not_eligible():
    result = classify_india_eligibility(
        _job(description="Must relocate to Berlin"), relocation_enabled=True
    )
    assert result["status"] == E.UNKNOWN_REQUIRES_REVIEW.value


def test_contractor_and_eor_classes():
    contractor = classify_india_eligibility(
        _job(description="Independent contractor role, open to candidates in India.")
    )
    eor = classify_india_eligibility(
        _job(description="We hire employees based in India through our employer of record.")
    )
    assert contractor["status"] == E.ELIGIBLE_CONTRACTOR.value
    assert contractor["details"]["contractor_available"] is True
    assert eor["status"] == E.ELIGIBLE_EOR.value
    assert eor["details"]["eor_available"] is True


def test_structured_location_restrictions():
    excludes = classify_india_eligibility(
        _job(metadata={"location_restrictions": ["Germany", "France"]})
    )
    includes = classify_india_eligibility(
        _job(metadata={"location_restrictions": ["India", "Singapore"]})
    )
    worldwide = classify_india_eligibility(
        _job(metadata={"location_restrictions": [], "eligibility_hint": "worldwide_no_restriction"})
    )
    assert excludes["status"] == E.INELIGIBLE.value
    assert includes["status"] == E.ELIGIBLE_CONFIRMED.value
    # Source-metadata-only worldwide claims stay below the 0.8 preparation threshold.
    assert worldwide["status"] == E.ELIGIBLE_CONFIRMED.value
    assert worldwide["confidence"] < 0.8


def test_india_onsite_role_is_not_auto_eligible():
    # The owner's rule: roles in India are taken only when fully remote (no longer a review item).
    result = classify_india_eligibility(_job(location="Bengaluru, India", remote_type="onsite"))
    assert result["status"] == E.INELIGIBLE.value


def test_company_research_requires_job_eligibility_evidence_tag():
    # Employer evidence counts only from the employer's independently verified domain.
    job = _job(title="Engineer", company="Example AI", company_url="https://example.ai",
               employer_identity=verified_identity())
    generic = classify_india_eligibility(
        job, [{"claim": "Our office is based in India.", "source": "company_website"}]
    )
    explicit = classify_india_eligibility(
        job,
        [
            {
                "url": "https://example.ai/careers",
                "claim": "Remote role open to candidates in India.",
                "source": "employer_careers_page",
            }
        ],
    )
    # A legacy item labelled "careers" although it came from the homepage is not trusted.
    mislabelled_homepage = classify_india_eligibility(
        job,
        [
            {
                "url": "https://example.ai/",
                "claim": "Remote role open to candidates in India.",
                "source": "employer_careers_page",
            }
        ],
    )
    assert mislabelled_homepage["status"] == E.UNKNOWN_REQUIRES_REVIEW.value
    employee_presence = classify_india_eligibility(
        job,
        [
            {
                "claim": "Our remote employees are based in India.",
                "source": "company_website_job_eligibility",
            }
        ],
    )
    careers_employee_presence = classify_india_eligibility(
        job,
        [
            {
                "claim": "Our remote employees are based in India.",
                "source": "employer_careers_page",
            }
        ],
    )
    assert generic["status"] == E.UNKNOWN_REQUIRES_REVIEW.value
    assert employee_presence["status"] == E.UNKNOWN_REQUIRES_REVIEW.value
    assert careers_employee_presence["status"] == E.UNKNOWN_REQUIRES_REVIEW.value
    assert explicit["status"] == E.ELIGIBLE_CONFIRMED.value


def test_legacy_values_are_normalized():
    assert normalize_eligibility("CONFIRMED_REMOTE_INDIA") == E.ELIGIBLE_CONFIRMED.value
    assert normalize_eligibility("REJECTED_RELOCATION") == E.INELIGIBLE.value
    assert normalize_eligibility("garbage") == E.UNKNOWN_REQUIRES_REVIEW.value
    assert is_confirmed_eligible("CONFIRMED_INDIA_EOR")
    assert not is_confirmed_eligible("UNKNOWN_REQUIRES_INVESTIGATION")


def test_linkedin_and_indeed_urls_are_forbidden_even_with_credentials():
    assert is_forbidden_application_url("https://www.linkedin.com/jobs/view/123")
    assert is_forbidden_application_url("https://user:pass@in.indeed.com/viewjob?jk=123")
    assert is_forbidden_application_url("https://evil.com/linkedin.com/jobs") is False


def test_application_gate_requires_explicit_eligibility_quality_and_official_url():
    from tests.p0_fixtures import ready_job

    job = ready_job()
    ready, reasons = evaluate_application_gates(job, {"emergency_stop": False}, 70)
    assert ready and reasons == []
    job["application_url"] = "https://linkedin.com/jobs/view/1"
    ready, reasons = evaluate_application_gates(job, {"emergency_stop": False}, 70)
    assert not ready
    assert any("permanently blocked" in reason for reason in reasons)


def test_high_score_never_overrides_eligibility_or_confidence():
    base = {
        "quality_status": "pass",
        "score": 99,
        "application_url": "https://careers.example/jobs/1",
    }
    unknown = {**base, "eligibility_status": E.UNKNOWN_REQUIRES_REVIEW.value}
    low_confidence = {**base, "eligibility_status": E.ELIGIBLE_CONFIRMED.value, "eligibility_confidence": 0.7}
    closed = {**base, "eligibility_status": E.ELIGIBLE_CONFIRMED.value, "eligibility_confidence": 0.9,
              "official_vacancy_status": "closed"}
    for job in (unknown, low_confidence, closed):
        ready, reasons = evaluate_application_gates(job, {"emergency_stop": False}, 70)
        assert not ready and reasons
    ready, reasons = evaluate_application_gates(
        {**base, "eligibility_status": E.ELIGIBLE_CONFIRMED.value, "eligibility_confidence": 0.9},
        {"emergency_stop": True},
        70,
    )
    assert not ready and "Emergency stop is active." in reasons


def test_india_state_restriction_excluding_candidate_drops_below_threshold():
    twilio = _job(
        location="Remote - India",
        description="This role will be remote, and based in India - Karnataka, Tamil Nadu, Telangana State, "
        "Maharashtra and New Delhi.",
    )
    limited = classify_india_eligibility(twilio, candidate_location="Noida, India")
    assert limited["status"] == E.ELIGIBLE_CONFIRMED.value
    assert limited["confidence"] < 0.8
    assert "Noida" in limited["details"]["india_region_restriction"]
    fine = classify_india_eligibility(twilio, candidate_location="Bengaluru, Karnataka, India")
    assert fine["confidence"] >= 0.9
    anywhere = classify_india_eligibility(
        _job(location="Remote - India", description="Open to candidates anywhere in India."),
        candidate_location="Noida, India",
    )
    assert anywhere["confidence"] >= 0.9


@pytest.mark.parametrize(
    ("job", "expected", "arrangement"),
    [
        ({"location": "Bengaluru, India", "remote_type": "onsite", "description": "Build models."},
         "INELIGIBLE", "onsite"),
        ({"location": "Pune, India", "remote_type": "hybrid", "description": "Remote Fridays."}, "INELIGIBLE", "hybrid"),
        ({"location": "Pune, India", "description": "Hybrid, 3 days a week in our office."}, "INELIGIBLE", "hybrid"),
        ({"location": "Noida, India", "description": "Work from office in Noida."}, "INELIGIBLE", "onsite"),
        # Remote wording, or no wording either way, is left to the normal rules.
        ({"location": "India", "remote_type": "remote", "description": "Remote role open to candidates in India."},
         "ELIGIBLE_CONFIRMED", None),
        ({"location": "Hyderabad, India", "description": "Great team."}, "UNKNOWN_REQUIRES_REVIEW", None),
        ({"location": "Bengaluru, India", "description": "Remote-first team with an occasional on-site offsite."},
         "ELIGIBLE_CONFIRMED", None),
        # Live false positives: a source labelled these "hybrid" for "hybrid search" / "a hybrid chatbot",
        # but the location says remote. The remote-only rule must not drop them; the conflicting
        # label keeps them for review (never auto-confirmed).
        ({"location": "REMOTE (India)", "remote_type": "hybrid",
          "description": "Grow our knowledge base: embeddings, hybrid search, PostgreSQL + pgvector."},
         "UNKNOWN_REQUIRES_REVIEW", None),
        ({"location": "Remote - India", "remote_type": "hybrid",
          "description": "Build a seamless hybrid vendor-internal chatbot experience."},
         "UNKNOWN_REQUIRES_REVIEW", None),
        ({"location": "Chennai, India", "description": "Improve hybrid search for our retrieval stack."},
         "UNKNOWN_REQUIRES_REVIEW", None),
    ],
)
def test_roles_in_india_are_taken_only_when_fully_remote(job, expected, arrangement):
    result = classify_india_eligibility({"title": "Machine Learning Engineer", **job})
    assert result["status"] == expected, result["reason"]
    if arrangement:
        assert result["details"]["india_remote_only_rule"] is True
        assert result["details"]["work_arrangement"] == arrangement
