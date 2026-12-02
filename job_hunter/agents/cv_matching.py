from job_hunter.agents.base import AgentService
from job_hunter.config import get_settings
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus
from job_hunter.scoring import WEIGHTS, calculate_score


class CVMatchingAgent(AgentService):
    agent_name = "CVMatchingAgent"
    description = (
        "Transparent fit score (role, required/preferred skills, experience and seniority, domain, "
        "education, arrangement, startup preference) with missing requirements and disqualifiers."
    )

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        job = self.job(message)
        profile = self.profile(message)
        score, breakdown, details = calculate_score(
            job, profile, english_only=get_settings().english_only
        )
        weights = "/".join(str(value) for value in WEIGHTS.values())
        return AgentOutcome(
            status=TaskStatus.COMPLETED,
            data={"score": score, "score_breakdown": breakdown, "match_details": details},
            reason=f"Scoring v2 ({weights} rubric): {details['explanation']}"[:2000],
        )
