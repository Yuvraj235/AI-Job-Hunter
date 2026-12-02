from __future__ import annotations

from job_hunter.agents.base import AgentService
from job_hunter.policy import is_confirmed_eligible
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus


class RecruiterOutreachAgent(AgentService):
    agent_name = "RecruiterOutreachAgent"
    description = "Creates an evidence-based draft for a verified generic recruitment contact; never sends it."

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        job = self.job(message)
        profile = self.profile(message)
        research = dict(message.payload.get("company_research") or {})
        contacts = list(research.get("contacts") or [])
        metadata = dict(job.get("metadata") or {})
        eligible = is_confirmed_eligible(str(job.get("eligibility_status") or ""))
        if not eligible:
            return AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data={"draft_created": False, "status": "eligibility_unconfirmed"},
                reason="Outreach is blocked until India work eligibility is explicitly confirmed.",
            )
        contact = next(
            (
                item
                for item in contacts
                if item.get("email") and item.get("source_type") == "generic_company_contact"
            ),
            None,
        )
        if not contact and metadata.get("recruiting_email"):
            contact = {
                "email": metadata["recruiting_email"],
                "evidence_url": metadata.get("recruiting_email_evidence_url")
                or job.get("source_url", ""),
                "source_type": "job_posting_contact",
            }
        if not contact:
            return AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data={"draft_created": False, "status": "no_verified_recruiting_contact"},
                reason="No recruiting email was explicitly listed on an employer page or job posting; no address was guessed.",
            )
        matched = (job.get("match_details") or {}).get("matched_skills", [])
        first_name = str(profile.get("full_name") or "Yuvraj Pratap Singh")
        skill_text = (
            ", ".join(matched[:4]) if matched else "AI engineering and applied machine learning"
        )
        subject = (
            f"Interest in {job.get('title', 'AI/ML opportunities')} at {job.get('company', '')}"
        )
        body = (
            f"Hello {job.get('company', '')} recruiting team,\n\n"
            f"I am reaching out about the {job.get('title', 'AI/ML')} opportunity. My recent work focuses on {skill_text}; "
            "the details in this note are based on the published role and my experience.\n\n"
            f"I am based in {profile.get('location', 'Noida, India')} and the posting evidence indicates this role supports India. "
            "I would be glad to discuss how my experience could support the team.\n\n"
            f"Regards,\n{first_name}\n{profile.get('email', '')}"
        )
        return AgentOutcome(
            status=TaskStatus.COMPLETED,
            data={
                "draft_created": True,
                "status": "local_draft_ready",
                "to": contact["email"],
                "subject": subject,
                "body": body,
                "evidence_url": contact.get("evidence_url", ""),
                "gmail_sent": False,
            },
            evidence=[
                {
                    "url": contact.get("evidence_url", ""),
                    "claim": (
                        "Recruiting contact was explicitly listed in the job posting."
                        if contact.get("source_type") == "job_posting_contact"
                        else "Generic recruitment contact was listed on official company website."
                    ),
                    "source": (
                        "job_posting"
                        if contact.get("source_type") == "job_posting_contact"
                        else "company_website"
                    ),
                }
            ],
            reason="Created a local draft only. Gmail OAuth and explicit send authorization are not enabled.",
        )
