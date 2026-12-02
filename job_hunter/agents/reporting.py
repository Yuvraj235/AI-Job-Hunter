from __future__ import annotations

from job_hunter.agents.base import AgentService
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus


class ReportingAgent(AgentService):
    agent_name = "ReportingAgent"
    description = "Builds dashboard and workbook metrics from persisted records without sending data externally."

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        stats = dict(message.payload.get("stats") or {})
        return AgentOutcome(
            status=TaskStatus.COMPLETED,
            data={"metrics": stats, "generated_at": message.created_at.isoformat()},
            reason="Report generated from local database state.",
        )
