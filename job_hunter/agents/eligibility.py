from job_hunter.agents.base import AgentService
from job_hunter.policy import classify_india_eligibility
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus


class IndiaEligibilityAgent(AgentService):
    agent_name = "IndiaEligibilityAgent"
    description = (
        "Applies explicit India remote/contractor/EOR evidence rules; unknown never auto-approves."
    )

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        job = self.job(message)
        research = dict(message.payload.get("company_research") or {})
        evidence = list(research.get("evidence") or [])
        result = classify_india_eligibility(job, evidence)
        status = (
            TaskStatus.COMPLETED
            if not result["status"].startswith("UNKNOWN")
            else TaskStatus.NEEDS_RESEARCH
        )
        return AgentOutcome(
            status=status, data=result, evidence=result["evidence"], reason=result["reason"]
        )
