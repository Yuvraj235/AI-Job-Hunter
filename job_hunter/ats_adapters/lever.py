"""Lever application-form adapter.

Lever's documented public v0 Postings API does not expose posting-specific custom
application questions. Questions may be supplied by offline form inspection and mapped
with the shared rules, but this adapter never guesses a form or calls a private endpoint.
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

LEVER_POSTINGS_API_DOCS = "https://github.com/lever/postings-api/blob/master/README.md"


class LeverAdapter:
    provider = "lever"

    def detects(self, url: str) -> bool:
        return self.posting_reference(url) is not None

    def posting_reference(self, url: str) -> dict[str, str] | None:
        details = detect_ats_details(url)
        if not details or details["provider"] != self.provider:
            return None
        posting_id = extract_posting_id(self.provider, url)
        if not posting_id:
            return None
        return {"board": details["slug"], "posting_id": posting_id, "region": details["region"]}

    async def fetch_questions(self, url: str) -> QuestionFetch:
        reference = self.posting_reference(url)
        if reference is None:
            return QuestionFetch(status="unsupported", detail="Not a Lever posting URL with a posting id.")
        return QuestionFetch(
            status="unavailable",
            posting=reference,
            detail=("Lever's documented public Postings API explicitly does not expose custom application "
                    f"questions; no questions were guessed. See {LEVER_POSTINGS_API_DOCS}"),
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


ADAPTER = LeverAdapter()
