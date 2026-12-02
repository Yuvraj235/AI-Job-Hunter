from __future__ import annotations

import re
from typing import Any

from job_hunter.agents.base import AgentService
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus


class StartupHunterAgent(AgentService):
    agent_name = "StartupHunterAgent"
    description = (
        "Classifies startup size/stage only from explicit, source-backed company evidence."
    )

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        job = self.job(message)
        metadata = dict(job.get("metadata") or {})
        company_size: int | None = None
        raw_size: Any = (
            metadata.get("company_size")
            or metadata.get("employee_count")
            or metadata.get("employees")
        )
        if isinstance(raw_size, int):
            company_size = raw_size
        elif isinstance(raw_size, str):
            match = re.search(r"\b(\d{1,6})\b", raw_size.replace(",", ""))
            if match:
                company_size = int(match.group(1))
        stage = str(metadata.get("company_stage") or metadata.get("funding_stage") or "unknown")
        if company_size is None and stage.casefold() in {
            "pre-seed",
            "preseed",
            "seed",
            "series a",
            "series b",
        }:
            # Stage evidence is useful, but headcount remains unknown without an explicit count.
            is_startup: bool | None = True
        elif company_size is not None:
            is_startup = 1 <= company_size <= 200
        else:
            is_startup = None
        evidence = []
        if company_size is not None:
            evidence.append(
                {
                    "url": str(job.get("source_url") or ""),
                    "claim": f"Company size is listed as {company_size} employees.",
                    "source": str(job.get("source") or "source_metadata"),
                }
            )
        if stage != "unknown":
            evidence.append(
                {
                    "url": str(job.get("source_url") or ""),
                    "claim": f"Funding stage is listed as {stage}.",
                    "source": str(job.get("source") or "source_metadata"),
                }
            )
        return AgentOutcome(
            status=TaskStatus.COMPLETED,
            data={"company_size": company_size, "company_stage": stage, "is_startup": is_startup},
            evidence=evidence,
            reason="Startup classification uses only explicit headcount/stage metadata; unknowns stay unknown.",
        )
