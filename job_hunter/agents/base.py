from __future__ import annotations

from abc import ABC, abstractmethod

from job_hunter.schemas import AgentOutcome, AgentTaskMessage


class AgentService(ABC):
    agent_name: str
    description: str

    @abstractmethod
    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        """Run one bounded task and return a typed outcome."""

    def job(self, message: AgentTaskMessage) -> dict:
        return dict(message.payload.get("job") or {})

    def profile(self, message: AgentTaskMessage) -> dict:
        return dict(message.payload.get("profile") or {})
