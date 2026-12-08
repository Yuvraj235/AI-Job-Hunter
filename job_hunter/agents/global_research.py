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
from job_hunter.taxonomy import role_relevance

INDIA_HINT_RE = re.compile(r"\bindia\b|\bremote,? india\b", re.I)
MAX_PER_COMPANY = 3  # keep one employer from crowding out the daily discovery target


def _job_identity(job: JobInput) -> str:
    return "|".join(
        (
            re.sub(r"\W+", "", job.company.casefold()),
            re.sub(r"\W+", "", job.title.casefold()),
            re.sub(r"\W+", "", (job.country or job.location).casefold()),
            re.sub(r"\W+", "", job.job_type.casefold()),
        )
    )


def _priority(job: JobInput) -> tuple[int, int, float]:
    """Prefer India-listed and target-title roles, then the most recent."""
    metadata = job.metadata or {}
    india = 0 if (
        metadata.get("eligibility_hint") == "india_listed"
        or INDIA_HINT_RE.search(f"{job.location} {job.country}")
    ) else 1
    tier = 0 if role_relevance(job.title, job.description)["tier"] == "target" else 1
    posted = -(job.posted_at.timestamp() if job.posted_at else 0.0)
    return india, tier, posted


def _select_diverse_jobs(
    results: list[SourceFetchResult], target: int, stats: dict[str, dict[str, int]] | None = None
) -> list[dict[str, Any]]:
    """Round-robin feeds so early sources cannot consume the complete scan cap.

    Each source's listings are filtered to AI/ML target roles and ordered by priority first.
    """
    stats = stats if stats is not None else {}
    filtered: list[list[JobInput]] = []
    for result in results:
        row = stats.setdefault(
            result.source,
            {"valid": 0, "filtered_irrelevant": 0, "duplicates": 0, "selected": 0},
        )
        relevant: list[JobInput] = []
        for job in result.jobs:
            row["valid"] += 1
            if role_relevance(job.title, job.description)["relevant"]:
                relevant.append(job)
            else:
                row["filtered_irrelevant"] += 1
        relevant.sort(key=_priority)
        filtered.append(relevant)
    cursors = [0] * len(filtered)
    seen: set[str] = set()
    per_company: dict[str, int] = {}
    jobs: list[dict[str, Any]] = []
    while len(jobs) < target:
        added_this_round = False
        for source_index, source_jobs in enumerate(filtered):
            while cursors[source_index] < len(source_jobs):
                job = source_jobs[cursors[source_index]]
                cursors[source_index] += 1
                identity = _job_identity(job)
                if identity in seen:
                    stats[results[source_index].source]["duplicates"] += 1
                    continue
                company = re.sub(r"\W+", "", job.company.casefold())
                if per_company.get(company, 0) >= MAX_PER_COMPANY:
                    stats[results[source_index].source].setdefault("company_capped", 0)
                    stats[results[source_index].source]["company_capped"] += 1
                    continue
                per_company[company] = per_company.get(company, 0) + 1
                seen.add(identity)
                jobs.append(job.model_dump(mode="json"))
                stats[results[source_index].source]["selected"] += 1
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
        "Fetches permitted public feeds, documented APIs and employer ATS boards (configured or "
        "discovered), filters to AI/ML target roles, and records per-source health."
    )
    max_attempts = 2
    uses_network = True

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        request = ScanRequest.model_validate(
            {key: value for key, value in message.payload.items() if key != "discovered_boards"}
        )
        discovered_boards = dict(message.payload.get("discovered_boards") or {})
        sources = configured_sources(request.sources, discovered_boards=discovered_boards)
        if not sources:
            return AgentOutcome(
                status=TaskStatus.FAILED, reason="No requested source is configured."
            )
        settings = get_settings()
        semaphore = asyncio.Semaphore(max(1, settings.source_max_concurrency))

        async def bounded_fetch(source):
            async with semaphore:
                started = datetime.now(UTC)
                result = await source.fetch(request.limit_per_source)
                result.fetched_at = result.fetched_at or datetime.now(UTC)
                return started, source, result

        fetched = await asyncio.gather(*(bounded_fetch(source) for source in sources))
        results = [result for _, _, result in fetched]
        max_jobs = max(1, settings.daily_job_target)
        stats: dict[str, dict[str, int]] = {}
        jobs = _select_diverse_jobs(results, max_jobs, stats)
        health: dict[str, dict[str, Any]] = {}
        for started, source, result in fetched:
            key = result.source
            board = getattr(source, "board_token", None) or getattr(source, "site", None) or getattr(
                source, "board_name", None
            ) or getattr(source, "company_identifier", None) or getattr(source, "subdomain", None)
            if board and result.source in {
                "greenhouse", "lever", "ashby", "smartrecruiters", "workable", "personio"
            }:
                key = f"{result.source}:{board}"
            previous = health.get(key, {})
            counts = stats.get(result.source, {})
            health[key] = {
                "source": result.source,
                "status": result.skip_reason or ("error" if result.error else "ok"),
                "skip_reason": result.skip_reason,
                "count": previous.get("count", 0) + len(result.jobs),
                "raw_count": result.raw_count or len(result.jobs),
                "error": result.error,
                "rate_limited": bool(result.rate_limited),
                "method": result.method,
                "attribution": result.attribution,
                "pages": result.page_count,
                "started_at": started.isoformat(),
                "fetched_at": (result.fetched_at or datetime.now(UTC)).isoformat(),
                # Relevance/duplicate counts are per source family for the run.
                "valid": counts.get("valid", 0),
                "filtered_irrelevant": counts.get("filtered_irrelevant", 0),
                "duplicates": counts.get("duplicates", 0),
                "selected": counts.get("selected", 0),
            }
        status = (
            TaskStatus.COMPLETED
            if jobs or any(not row["error"] for row in health.values())
            else TaskStatus.FAILED
        )
        return AgentOutcome(
            status=status,
            data={"jobs": jobs, "source_health": health},
            reason=f"Selected {len(jobs)} AI/ML listings from {len(sources)} configured sources.",
        )
