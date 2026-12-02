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
