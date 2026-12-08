"""Ashby application-form adapter.

Ashby's documented public Job Postings API returns published-job data, not application
form definitions. Offline-inspected questions can still be mapped with shared rules; this
adapter does not call other ATS endpoints or infer questions.
"""

from __future__ import annotations

from typing import Any

from job_hunter.ats_adapters.base import (
    ProposedAnswer,
    QuestionFetch,
    QuestionInput,
    propose_answers,
)
from job_hunter.sources.ats import detect_ats_details, extract_posting_id

ASHBY_PUBLIC_POSTINGS_DOCS = "https://developers.ashbyhq.com/docs/public-job-posting-api"


class AshbyAdapter:
    provider = "ashby"

    def detects(self, url: str) -> bool:
        return self.posting_reference(url) is not None

    def posting_reference(self, url: str) -> dict[str, str] | None:
        details = detect_ats_details(url)
        if not details or details["provider"] != self.provider:
            return None
        posting_id = extract_posting_id(self.provider, url)
        if not posting_id:
            return None
        return {"board": details["slug"], "posting_id": posting_id}

    async def fetch_questions(self, url: str) -> QuestionFetch:
        reference = self.posting_reference(url)
        if reference is None:
            return QuestionFetch(status="unsupported", detail="Not an Ashby posting URL with a posting id.")
        return QuestionFetch(
            status="unavailable",
            posting=reference,
            detail=("Ashby's documented public Job Postings API exposes published-job details but does not "
                    f"document application-question fields; no questions were guessed. See {ASHBY_PUBLIC_POSTINGS_DOCS}"),
        )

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


ADAPTER = AshbyAdapter()
