from types import SimpleNamespace

import pytest

from job_hunter.agents import global_research
from job_hunter.schemas import AgentTaskMessage, JobInput
from job_hunter.sources.base import SourceFetchResult


class FakeSource:
    def __init__(self, name: str, count: int):
        self.name = name
        self.jobs = [
            JobInput(
                source=name,
                source_job_id=f"{name}-{index}",
                title=f"ML Engineer {index}",
                company=f"Company {name} {index}",
                source_url=f"https://example.com/{name}/{index}",
            )
            for index in range(count)
        ]

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        return SourceFetchResult(source=self.name, jobs=self.jobs[:limit])


@pytest.mark.asyncio
async def test_scan_cap_is_shared_across_sources(monkeypatch):
    sources = [FakeSource("startupjobs", 5), FakeSource("remotive", 5), FakeSource("arbeitnow", 5)]
    monkeypatch.setattr(global_research, "configured_sources", lambda _names, **_kwargs: sources)
    monkeypatch.setattr(
        global_research,
        "get_settings",
        lambda: SimpleNamespace(daily_job_target=5, source_max_concurrency=3),
    )

    outcome = await global_research.GlobalJobResearcher().execute(
        AgentTaskMessage(
            target_agent="GlobalJobResearcher",
            task_type="test_source_fairness",
            payload={"sources": ["startupjobs", "remotive", "arbeitnow"]},
        )
    )

    assert [job["source"] for job in outcome.data["jobs"]] == [
        "startupjobs",
        "remotive",
        "arbeitnow",
        "startupjobs",
        "remotive",
    ]
