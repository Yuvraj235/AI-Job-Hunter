from __future__ import annotations

from job_hunter.agents.base import AgentService
from job_hunter.application_review import build_tailored_cv, review_application
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus


class ApplicationReviewAgent(AgentService):
    agent_name = "ApplicationReviewAgent"
    description = (
        "Second reviewer: reads the tailored CV and cover letter as a hiring manager would. It "
        "rebuilds the CV independently and confirms it matches the written files, checks that the "
        "posting's technologies are visible near the top, lists honest gaps, reviews the letter "
        "(company, role, verified quote, evidence, length, boilerplate, unsupported claims) and the "
        "ATS readability result. Verdict: pass, pass_with_notes or hold. It never edits or sends."
    )

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        job = self.job(message)
        profile = self.profile(message)
        tailoring = dict(message.payload.get("tailoring") or {})
        packet = dict(message.payload.get("packet") or {})
        research = dict(message.payload.get("company_research") or {})
        cv, revisions = build_tailored_cv(profile, job, dict(job.get("match_details") or {}))
        review = review_application(
            cv=cv,
            profile=profile,
            job=job,
            cover_letter=str(packet.get("cover_letter") or ""),
            research=research,
            hook=packet.get("cover_letter_hook"),
            ats_readability=tailoring.get("ats_readability"),
            revision_notes=revisions,
        )
        written = str(tailoring.get("content_sha256") or "")
        if tailoring.get("files") and written and written != review["cv_sha256"]:
            # The files on disk are not the CV this reviewer read: never pass them.
            review["issues"].append("CV: the written CV differs from the one the reviewer rebuilt.")
            review["verdict"] = "hold"
        held = review["verdict"] == "hold"
        return AgentOutcome(
            status=TaskStatus.NEEDS_RESEARCH if held else TaskStatus.COMPLETED,
            data=review,
            reason=(
                "Review held the application: " + "; ".join(review["issues"][:3])
                if held
                else f"Review verdict: {review['verdict']}."
            ),
        )
