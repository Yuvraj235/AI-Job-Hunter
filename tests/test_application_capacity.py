import pytest

from job_hunter.agents.application import ApplicationAgent
from job_hunter.schemas import AgentTaskMessage


@pytest.mark.asyncio
async def test_application_agent_blocks_preparation_after_daily_capacity():
    message = AgentTaskMessage(
        target_agent="ApplicationAgent",
        task_type="prepare_application_packet",
        payload={"job": {}, "controls": {"application_capacity_remaining": False}},
    )

    result = await ApplicationAgent().execute(message)

    assert result.data["application_status"] == "daily_limit_reached"
    assert result.data["submission_attempted"] is False
