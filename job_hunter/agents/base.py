from __future__ import annotations

import logging
from abc import ABC, abstractmethod

from job_hunter.schemas import AgentOutcome, AgentTaskMessage

logger = logging.getLogger("job_hunter.agents")


class AgentService(ABC):
    """A bounded runtime agent.

    ``max_attempts`` is the retry budget the orchestrator applies. Deterministic agents
    use one attempt (a retry cannot change a pure function's result); agents that touch
    the network retry transient failures with backoff.
    """

    agent_name: str
    description: str
    max_attempts: int = 1
    uses_network: bool = False

    @abstractmethod
    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        """Run one bounded task and return a typed outcome."""

    def job(self, message: AgentTaskMessage) -> dict:
        return dict(message.payload.get("job") or {})

    def profile(self, message: AgentTaskMessage) -> dict:
        return dict(message.payload.get("profile") or {})
