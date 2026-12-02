from job_hunter.agents.base import AgentService
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus
from job_hunter.scoring import calculate_score


class CVMatchingAgent(AgentService):
    agent_name = "CVMatchingAgent"
    description = "Scores technical fit, experience, eligibility, remote compatibility, role relevance, and startup preference."

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        job = self.job(message)
        profile = self.profile(message)
        score, breakdown, details = calculate_score(job, profile)
        return AgentOutcome(
            status=TaskStatus.COMPLETED,
            data={"score": score, "score_breakdown": breakdown, "match_details": details},
            reason="Score uses the exact 35/15/25/10/10/5 weighted rubric.",
        )
