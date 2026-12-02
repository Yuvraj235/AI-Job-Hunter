from job_hunter.agents.base import AgentService
from job_hunter.config import get_settings
from job_hunter.policy import classify_india_eligibility
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus


class IndiaEligibilityAgent(AgentService):
    agent_name = "IndiaEligibilityAgent"
    description = (
        "Classifies India eligibility (confirmed / contractor / EOR / ineligible / unknown) from "
        "quoted posting and official company evidence; unknown never auto-approves."
    )

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        job = self.job(message)
        research = dict(message.payload.get("company_research") or {})
        evidence = list(research.get("evidence") or [])
        result = classify_india_eligibility(
            job,
            evidence,
            relocation_enabled=get_settings().relocation_enabled,
            candidate_location=str(self.profile(message).get("location") or ""),
        )
        status = (
            TaskStatus.COMPLETED
            if not result["status"].startswith("UNKNOWN")
            else TaskStatus.NEEDS_RESEARCH
        )
        return AgentOutcome(
            status=status, data=result, evidence=result["evidence"], reason=result["reason"]
        )
