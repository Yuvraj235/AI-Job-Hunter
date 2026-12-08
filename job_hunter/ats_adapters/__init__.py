"""Provider-specific ATS application adapters (see ``base.py``)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from job_hunter.ats_adapters.ashby import ADAPTER as ASHBY
from job_hunter.ats_adapters.ashby import AshbyAdapter
from job_hunter.ats_adapters.base import (
    BLOCKING_STATUSES,
    OWNER_ON_FORM_STATUSES,
    AtsAdapter,
    ProposedAnswer,
    QuestionFetch,
    QuestionInput,
    blocking_items,
    concept_for,
    match_option,
    normalize_label,
    saved_answer_key,
)
from job_hunter.ats_adapters.greenhouse import ADAPTER as GREENHOUSE
from job_hunter.ats_adapters.greenhouse import GreenhouseAdapter
from job_hunter.ats_adapters.lever import ADAPTER as LEVER
from job_hunter.ats_adapters.lever import LeverAdapter

ADAPTERS: dict[str, AtsAdapter] = {
    "greenhouse": GREENHOUSE,
    "lever": LEVER,
    "ashby": ASHBY,
}


def adapter_for(url: str) -> AtsAdapter | None:
    for adapter in ADAPTERS.values():
        if adapter.detects(url):
            return adapter
    return None


async def fetch_application_questions(url: str) -> QuestionFetch:
    """The posting's application questions from the provider's public API (network)."""
    adapter = adapter_for(url)
    if adapter is None:
        return QuestionFetch(status="unsupported", detail="No ATS adapter for this application URL.")
    return await adapter.fetch_questions(url)


def build_ats_form(
    url: str,
    questions: list[dict[str, Any]],
    profile: dict[str, Any],
    *,
    fetch_status: str,
    fetched_at: str = "",
    owner_answers: dict[str, str] | None = None,
    cover_letter: str = "",
    has_approved_cv: bool = False,
) -> dict[str, Any]:
    """The packet's ``answers["_ats_form"]``: every question with a proposed answer, its
    provenance and status, plus the blocking items. Part of the approved content hash."""
    adapter = adapter_for(url)
    if adapter is None:
        return {}
    proposals = [
        item.as_dict()
        for item in adapter.propose_answers(questions, profile, owner_answers=owner_answers or {},
                                            cover_letter=cover_letter, has_approved_cv=has_approved_cv)
    ]
    blocking = blocking_items(proposals)
    counts: dict[str, int] = {}
    for item in proposals:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {
        "provider": adapter.provider,
        "posting": adapter.posting_reference(url) or {},
        "fetch_status": fetch_status,
        "fetched_at": fetched_at or datetime.now(UTC).isoformat(timespec="seconds"),
        "questions": proposals,
        "blocking": [{"field": item["field"], "label": item["label"], "status": item["status"]} for item in blocking],
        # Consent and demographic questions: the owner answers them on the form after the hand-off.
        "owner_on_form": [{"field": item["field"], "label": item["label"], "required": item["required"]}
                          for item in proposals if item["status"] in OWNER_ON_FORM_STATUSES],
        "counts": counts,
        "complete": fetch_status == "fetched" and not blocking,
    }


def questions_from_form(form: dict[str, Any]) -> list[dict[str, Any]]:
    """The provider questions stored in a packet's ``_ats_form`` (to re-map answers without a fetch)."""
    return [
        {key: item.get(key) for key in ("name", "label", "type", "required", "group", "options")}
        | {"name": item.get("field")}
        for item in form.get("questions") or []
        if isinstance(item, dict) and item.get("field")
    ]


def refresh_ats_form(form: dict[str, Any], profile: dict[str, Any], *, url: str, owner_answers: dict[str, str],
                     cover_letter: str, has_approved_cv: bool) -> dict[str, Any]:
    """Re-map a stored form's questions (after the owner answers one) without fetching again."""
    return build_ats_form(url, questions_from_form(form), profile, fetch_status=str(form.get("fetch_status") or ""),
                          fetched_at=str(form.get("fetched_at") or ""), owner_answers=owner_answers,
                          cover_letter=cover_letter, has_approved_cv=has_approved_cv)


__all__ = [
    "ADAPTERS",
    "BLOCKING_STATUSES",
    "OWNER_ON_FORM_STATUSES",
    "AtsAdapter",
    "AshbyAdapter",
    "GreenhouseAdapter",
    "LeverAdapter",
    "ProposedAnswer",
    "QuestionFetch",
    "QuestionInput",
    "adapter_for",
    "blocking_items",
    "build_ats_form",
    "concept_for",
    "fetch_application_questions",
    "match_option",
    "normalize_label",
    "questions_from_form",
    "refresh_ats_form",
    "saved_answer_key",
]
