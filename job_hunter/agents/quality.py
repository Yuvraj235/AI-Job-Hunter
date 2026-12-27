from __future__ import annotations

from job_hunter.agents.base import AgentService
from job_hunter.config import get_settings
from job_hunter.language import ENGLISH_MARKERS, language_status  # noqa: F401 - re-exported
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus
from job_hunter.taxonomy import non_english_language_requirement


class QualityAssuranceAgent(AgentService):
    agent_name = "QualityAssuranceAgent"
    description = "Checks listing completeness, URL integrity, English language, source attribution, and stale records."

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        job = self.job(message)
        errors: list[str] = []
        status, language_reason = language_status(
            str(job.get("language") or ""), str(job.get("description") or "")
        )
        if not job.get("title") or not job.get("company"):
            errors.append("Job title or company is missing.")
        if not str(job.get("source_url") or "").startswith(("http://", "https://")):
            errors.append("A valid source URL is missing.")
        if not job.get("source"):
            errors.append("Source attribution is missing.")
        english_only = get_settings().english_only
        if english_only and status == "reject":
            errors.append(language_reason)
        elif english_only and status == "unknown":
            errors.append(language_reason)
        required_language = non_english_language_requirement(
            f"{job.get('title', '')} {job.get('description', '')}"
        )
        if english_only and required_language:
            errors.append(f"The posting requires {required_language}; ENGLISH_ONLY is on.")
        integrity = dict((job.get("metadata") or {}).get("posting_integrity") or {})
        if integrity.get("alarm"):
            signals = "; ".join(str(item) for item in integrity.get("signals") or []) or "suspicious content"
            errors.append(
                f"The posting contains hidden or instruction-shaped text ({signals}); "
                "the owner must review it before it is used."
            )
        result_status = (
            "pass"
            if not errors
            else (
                "reject"
                if (english_only and status == "reject")
                or any("missing" in item.casefold() for item in errors)
                else "manual_review"
            )
        )
        return AgentOutcome(
            status=TaskStatus.COMPLETED
            if result_status != "manual_review"
            else TaskStatus.NEEDS_RESEARCH,
            data={
                "quality_status": result_status,
                "language_status": status,
                "language_reason": language_reason,
                "issues": errors,
            },
            evidence=[
                {
                    "url": str(job.get("source_url") or ""),
                    "claim": language_reason,
                    "source": "quality_check",
                }
            ],
            reason="Quality checks "
            + ("passed." if result_status == "pass" else f"require review: {', '.join(errors)}"),
        )
