import pytest

from job_hunter.agents.outreach import RecruiterOutreachAgent
from job_hunter.schemas import AgentTaskMessage


@pytest.mark.asyncio
async def test_outreach_draft_uses_only_explicit_job_posting_contact():
    message = AgentTaskMessage(
        target_agent="RecruiterOutreachAgent",
        task_type="prepare_company_recruiting_draft",
        payload={
            "job": {
                "title": "ML Engineer",
                "company": "Example AI",
                "description": "Our team builds LLM agents that automate clinical documentation for hospitals.",
                "source_url": "https://news.ycombinator.com/item?id=123",
                "eligibility_status": "CONFIRMED_REMOTE_INDIA",
                "match_details": {"matched_skills": ["Python", "RAG"]},
                "metadata": {
                    "recruiting_email": "careers@example.ai",
                    "recruiting_email_evidence_url": "https://news.ycombinator.com/item?id=123",
                },
            },
            "profile": {
                "full_name": "Yuvraj Singh",
                "location": "Noida, India",
                "email": "candidate@example.com",
            },
            "company_research": {},
        },
    )

    result = await RecruiterOutreachAgent().execute(message)

    assert result.data["draft_created"] is True
    assert result.data["to"] == "careers@example.ai"
    assert result.data["gmail_sent"] is False
    assert result.evidence[0]["source"] == "job_posting"
    assert "attached resume" not in result.data["body"]
    # Company-specific: the draft quotes the employer's own words with the source.
    assert "LLM agents that automate clinical documentation" in result.data["body"]
    assert result.data["company_hook"]["source"] == "job_posting"


@pytest.mark.asyncio
async def test_outreach_never_guesses_addresses_and_needs_verified_company_research():
    base_job = {
        "title": "ML Engineer",
        "company": "Example AI",
        "eligibility_status": "ELIGIBLE_CONFIRMED",
        "source_url": "https://example.ai/jobs/1",
    }
    no_contact = await RecruiterOutreachAgent().execute(
        AgentTaskMessage(
            target_agent="RecruiterOutreachAgent",
            task_type="t",
            payload={"job": base_job, "profile": {"full_name": "C"}, "company_research": {}},
        )
    )
    assert no_contact.data["draft_created"] is False
    assert no_contact.data["status"] == "no_verified_recruiting_contact"

    no_hook = await RecruiterOutreachAgent().execute(
        AgentTaskMessage(
            target_agent="RecruiterOutreachAgent",
            task_type="t",
            payload={
                "job": base_job,
                "profile": {"full_name": "C"},
                "company_research": {},
                "contacts": [
                    {"email": "careers@example.ai", "channel_type": "official_recruitment_email",
                     "evidence_url": "https://example.ai/careers"}
                ],
            },
        )
    )
    assert no_hook.data["draft_created"] is False
    assert no_hook.data["status"] == "no_verified_company_research"


@pytest.mark.asyncio
async def test_contact_hierarchy_prefers_recruitment_email_over_founder():
    from job_hunter.agents.outreach import rank_contacts

    ranked = rank_contacts(
        [
            {"email": "ceo@example.ai", "channel_type": "founder_cto"},
            {"email": "jobs@example.ai", "channel_type": "official_recruitment_email"},
            {"email": "pat@example.ai", "channel_type": "recruiter"},
            {"email": "random@example.ai", "channel_type": "guessed"},
        ]
    )
    assert [item["email"] for item in ranked] == ["jobs@example.ai", "pat@example.ai", "ceo@example.ai"]


@pytest.mark.asyncio
async def test_speculative_outreach_requires_published_invitation():
    research = {
        "speculative_status": "unknown",
        "evidence": [],
    }
    result = await RecruiterOutreachAgent().execute(
        AgentTaskMessage(
            target_agent="RecruiterOutreachAgent",
            task_type="t",
            payload={"job": {"company": "X"}, "profile": {}, "company_research": research, "mode": "speculative"},
        )
    )
    assert result.data["status"] == "speculative_not_invited"
