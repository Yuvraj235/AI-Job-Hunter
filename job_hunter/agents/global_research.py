from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import Any

from job_hunter.agents.base import AgentService
from job_hunter.config import get_settings
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, JobInput, ScanRequest, TaskStatus
from job_hunter.sources import configured_sources
from job_hunter.sources.base import SourceFetchResult


def _job_identity(job: JobInput) -> str:
    return "|".join(
        (
            re.sub(r"\W+", "", job.company.casefold()),
            re.sub(r"\W+", "", job.title.casefold()),
            re.sub(r"\W+", "", (job.country or job.location).casefold()),
            re.sub(r"\W+", "", job.job_type.casefold()),
        )
    )


def _select_diverse_jobs(results: list[SourceFetchResult], target: int) -> list[dict[str, Any]]:
    """Round-robin feeds so early sources cannot consume the complete scan cap."""
    cursors = [0] * len(results)
    seen: set[str] = set()
    jobs: list[dict[str, Any]] = []
    while len(jobs) < target:
        added_this_round = False
        for source_index, result in enumerate(results):
            source_jobs = result.jobs
            while cursors[source_index] < len(source_jobs):
                job = source_jobs[cursors[source_index]]
                cursors[source_index] += 1
                identity = _job_identity(job)
                if identity in seen:
                    continue
                seen.add(identity)
                jobs.append(job.model_dump(mode="json"))
                added_this_round = True
                break
            if len(jobs) >= target:
                break
        if not added_this_round:
            break
    return jobs


class GlobalJobResearcher(AgentService):
    agent_name = "GlobalJobResearcher"
    description = (
        "Fetches permitted public feeds and configured public ATS boards with source provenance."
    )

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        request = ScanRequest.model_validate(message.payload)
        sources = configured_sources(request.sources)
        if not sources:
            return AgentOutcome(
                status=TaskStatus.FAILED, reason="No requested source is configured."
            )
        settings = get_settings()
        semaphore = asyncio.Semaphore(max(1, settings.source_max_concurrency))

        async def bounded_fetch(source):
            async with semaphore:
                return await source.fetch(request.limit_per_source)

        results = await asyncio.gather(*(bounded_fetch(source) for source in sources))
        max_jobs = max(1, settings.daily_job_target)
        health = {}
        for result in results:
            health[result.source] = {
                "count": len(result.jobs),
                "error": result.error,
                "attribution": result.attribution,
                "pages": result.page_count,
                "fetched_at": (result.fetched_at or datetime.now(UTC)).isoformat(),
            }
        jobs = _select_diverse_jobs(results, max_jobs)
        status = (
            TaskStatus.COMPLETED
            if jobs or any(not row["error"] for row in health.values())
            else TaskStatus.FAILED
        )
        return AgentOutcome(
            status=status,
            data={"jobs": jobs, "source_health": health},
            reason=f"Retrieved {len(jobs)} listings from {len(sources)} configured sources.",
        )
