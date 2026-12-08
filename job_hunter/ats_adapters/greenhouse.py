"""Greenhouse application-form adapter (Phase B).

Questions come from Greenhouse's documented public Job Board API. Form answer mapping is
shared in :mod:`job_hunter.ats_adapters.base` so all providers apply the same truth and
owner-only rules.
"""

from __future__ import annotations

from typing import Any

from job_hunter.ats_adapters.base import (
    ProposedAnswer,
    QuestionFetch,
    QuestionInput,
    propose_answers,
)
from job_hunter.sources.ats import (
    GREENHOUSE_HOSTS,
    detect_ats_details,
    extract_posting_id,
    fetch_greenhouse_questions,
)


class GreenhouseAdapter:
    provider = "greenhouse"

    def detects(self, url: str) -> bool:
        return self.posting_reference(url) is not None

    def posting_reference(self, url: str) -> dict[str, str] | None:
        """``{"board", "posting_id"}`` for a Greenhouse posting URL with an id."""
        details = detect_ats_details(url)
        if not details or details["provider"] != "greenhouse":
            return None
        posting_id = extract_posting_id("greenhouse", url)
        if not posting_id:
            return None
        return {"board": details["slug"], "posting_id": posting_id}

    @staticmethod
    def is_hosted_form_host(host: str) -> bool:
        return host.casefold().rstrip(".") in GREENHOUSE_HOSTS

    async def fetch_questions(self, url: str) -> QuestionFetch:
        reference = self.posting_reference(url)
        if reference is None:
            return QuestionFetch(status="unsupported", detail="Not a Greenhouse posting URL with a job id.")
        questions = await fetch_greenhouse_questions(reference["board"], reference["posting_id"])
        if not questions:
            return QuestionFetch(status="unavailable", posting=reference,
                                 detail="The Greenhouse Job Board API returned no questions for this posting.")
        return QuestionFetch(status="fetched", questions=questions, posting=reference)

    def propose_answers(
        self,
        questions: list[QuestionInput],
        profile: dict[str, Any],
        *,
        owner_answers: dict[str, str] | None = None,
        cover_letter: str = "",
        has_approved_cv: bool = False,
    ) -> list[ProposedAnswer]:
        return propose_answers(questions, profile, owner_answers=owner_answers, cover_letter=cover_letter,
                              has_approved_cv=has_approved_cv)


ADAPTER = GreenhouseAdapter()
