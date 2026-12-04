"""Shared fixtures for the P0 autonomy-hardening tests (local data only, no network)."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import Any

from job_hunter.policy import classify_india_eligibility
from tests.test_tailoring_and_writing import PROFILE

POSTING_URL = "https://boards.greenhouse.io/exampleai/jobs/4012345"
READY_DESCRIPTION = (
    "We are hiring a Junior AI Engineer to build RAG systems with Python, LangChain and FAISS for "
    "our clinical agents. This is a full-time employee position. This is a remote role open to "
    "candidates in India. Requirements: 0-1 years of experience with Python, LangChain and RAG. "
    "You will work with the team on evaluation and deployment of the product."
)


#: Identity entries are only trusted until they expire (see ``vacancy.verified_identity``).
IDENTITY_EXPIRES_AT = "2099-01-01T00:00:00+00:00"


def verified_identity(
    domain: str = "example.ai",
    boards: tuple[tuple[str, str], ...] = (("greenhouse", "exampleai"),),
    *,
    domain_basis: str = "user_confirmed",
) -> dict[str, Any]:
    """An ``employer_identity`` snapshot as the orchestrator attaches it after independent
    verification: the domain confirmed by the user, the board linked from that domain."""
    return {
        "company_key": "exampleai",
        "status": "verified",
        "domains": [{"domain": domain, "basis": domain_basis, "evidence_url": f"https://{domain}/",
                     "verified_by": "local_user", "expires_at": IDENTITY_EXPIRES_AT}] if domain else [],
        "boards": [
            {"provider": provider, "slug": slug, "basis": "linked_from_verified_domain",
             "evidence_url": f"https://{domain}/careers", "verified_by": "company_research",
             "expires_at": IDENTITY_EXPIRES_AT}
            for provider, slug in boards
        ],
        "trust_model": "independent_identity_v2",
    }


UNVERIFIED_IDENTITY: dict[str, Any] = {
    "company_key": "exampleai", "status": "unverified", "domains": [], "boards": [],
    "trust_model": "independent_identity_v2",
}


def verified_profile(**overrides: Any) -> dict[str, Any]:
    """The test CV profile with import provenance (every value read from the CV text)."""
    profile = copy.deepcopy(PROFILE)
    profile["field_provenance"] = {
        "full_name": "cv",
        "headline": "cv",
        "email": "cv",
        "phone": "cv",
        "location": "cv",
        "links": {"github": "cv"},
    }
    profile["candidate_policy"] = {"physical_base_country": "India", "relocation_enabled": False}
    profile.update(overrides)
    return profile


def ready_job(**overrides: Any) -> dict[str, Any]:
    """A job that passes every gate: remote, India evidenced, junior, 0-1 years, English, open."""
    job: dict[str, Any] = {
        "title": "Junior AI Engineer",
        "company": "Example AI",
        "description": READY_DESCRIPTION,
        "location": "Remote, India",
        "remote_type": "remote",
        "language": "en",
        "job_type": "Full-time",
        "source": "greenhouse",
        "source_url": POSTING_URL,
        "application_url": POSTING_URL,
        "company_url": "https://example.ai",
        # Independently verified (user-confirmed domain, board linked from it); see employer_identity.
        "employer_identity": verified_identity(),
        "official_vacancy_url": POSTING_URL,
        "official_vacancy_status": "open",
        "official_verified_at": datetime.now(UTC).isoformat(),
        "quality_status": "pass",
        "score": 85,
        "is_relevant": True,
        "match_details": {"disqualifiers": []},
        "metadata": {},
    }
    job.update(overrides)
    if "eligibility_status" not in overrides:
        result = classify_india_eligibility(job)
        job["eligibility_status"] = result["status"]
        job["eligibility_reason"] = result["reason"]
        job["eligibility_details"] = result["details"]
        job["eligibility_evidence"] = result["evidence"]
        job["eligibility_confidence"] = result["confidence"]
    return job
