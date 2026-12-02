from __future__ import annotations

from datetime import UTC, datetime, timedelta

from job_hunter.agents.base import AgentService
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus


class FollowUpAgent(AgentService):
    agent_name = "FollowUpAgent"
    description = (
        "Creates a human-reviewed follow-up draft only after a recorded application submission."
    )

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        application = dict(message.payload.get("application") or {})
        job = self.job(message)
        if application.get("status") != "submitted" or not application.get("submitted_at"):
            return AgentOutcome(
                status=TaskStatus.COMPLETED,
                data={"follow_up_created": False, "status": "not_submitted"},
                reason="No follow-up is scheduled for a draft or prepared application.",
            )
        due_at = datetime.now(UTC) + timedelta(days=7)
        body = (
            f"Hello {job.get('company', '')} team,\n\n"
            f"I am following up on my application for {job.get('title', 'the role')}. "
            "I remain interested and would be happy to provide any additional information.\n\nRegards,\nYuvraj Pratap Singh"
        )
        return AgentOutcome(
            status=TaskStatus.COMPLETED,
            data={
                "follow_up_created": True,
                "status": "draft_only",
                "due_at": due_at.isoformat(),
                "body": body,
                "sent": False,
            },
            reason="Prepared a local follow-up draft; sending remains disabled.",
        )
