from __future__ import annotations

import re

from job_hunter.agents.base import AgentService
from job_hunter.config import get_settings
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus
from job_hunter.taxonomy import non_english_language_requirement

ENGLISH_MARKERS = {
    "the",
    "and",
    "for",
    "with",
    "you",
    "your",
    "will",
    "our",
    "we",
    "are",
    "is",
    "to",
    "of",
    "in",
    "on",
    "a",
    "an",
    "as",
    "work",
    "team",
    "experience",
    "skills",
    "role",
    "remote",
    "responsibilities",
    "requirements",
    "looking",
    "years",
    "must",
    "can",
    "have",
    "be",
    "this",
    "that",
    "from",
    "build",
    "develop",
    "software",
    "engineer",
    "company",
    "job",
    "apply",
    "about",
    "technology",
    "system",
    "candidate",
    "please",
    "what",
    "who",
    "their",
    "they",
    "has",
    "include",
    "including",
    "preferred",
    "strong",
    "knowledge",
    "working",
    "based",
    "support",
    "across",
    "using",
    "such",
    "ability",
    "design",
    "data",
    "model",
    "customer",
    "product",
    "business",
    "development",
    "required",
    "salary",
    "benefits",
    "location",
    "full",
    "time",
    "contract",
    "india",
    "worldwide",
}


def language_status(language: str, text: str) -> tuple[str, str]:
    explicit = (language or "").strip().casefold()
    if explicit in {"en", "english", "en-us", "en-gb", "english (us)", "english (uk)"}:
        return "pass", "Source explicitly labels the vacancy as English."
    if explicit and explicit not in {"unknown", "n/a", "not specified"}:
        return "reject", f"Source labels the vacancy language as {language}."
    words = re.findall(r"[a-zA-Z]{2,}", text.casefold())
    if len(words) < 12:
        return "unknown", "Not enough job-description text to confirm English."
    hits = sum(1 for word in words if word in ENGLISH_MARKERS)
    ratio = hits / len(words)
    ascii_ratio = sum(ord(ch) < 128 for ch in text) / max(len(text), 1)
    if hits >= 8 and ratio >= 0.10 and ascii_ratio >= 0.85:
        return "pass", f"English-language heuristic passed ({hits} common English markers)."
    if ascii_ratio < 0.70:
        return (
            "reject",
            "Description contains substantial non-English text and no English-language evidence.",
        )
    return "unknown", "Language could not be confidently confirmed as English."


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
