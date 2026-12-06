"""Shared interface for provider-specific ATS application adapters (Phase B).

An adapter knows one ATS's *application form*: how to recognise it, which questions it asks
(from the provider's documented public API, never by guessing), how each question maps to a
verified candidate fact or an owner-approved answer, and how the questions appear on the hosted
form in a browser. It never submits anything: browser use is prefill-only, and the final submit
is the owner's.

Answer provenance (``source``):

* ``cv`` / ``candidate_confirmed`` — a verified fact (``job_hunter.candidate_facts``);
* ``candidate_policy`` — the candidate's own stated policy (based in India, remote, no relocation);
* ``owner_answer`` — typed by the owner for this packet in the dashboard;
* ``owner_saved_answer`` — an answer the owner saved for reuse (``candidate_confirmed.answers``);
* ``packet_cover_letter`` / ``approved_cv`` — the packet's own truth-checked cover letter or CV.

Answer ``status``: ``answered``; ``missing`` (no verified answer); ``ambiguous`` (a value exists
but does not fit the question, e.g. a split name or an option that is not offered);
``owner_only`` (demographic, consent or legal attestations: never answered by the system, not
even from a dashboard answer; the owner completes them on the form after the hand-off);
``skipped`` (optional and unanswered). A *required* question that is ``missing``, ``ambiguous``
or ``unsupported`` blocks owner-assisted filling until the owner answers it in the dashboard.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from job_hunter.candidate_facts import (
    candidate_confirmed,
    candidate_country,
    link_source,
    verified_links,
    verified_value,
)

BLOCKING_STATUSES = frozenset({"missing", "ambiguous", "unsupported"})
#: Left for the owner to complete on the form after the hand-off (never filled by the system).
OWNER_ON_FORM_STATUSES = frozenset({"owner_only"})
ANSWER_SOURCES = frozenset({
    "cv", "candidate_confirmed", "candidate_policy", "owner_answer", "owner_saved_answer",
    "packet_cover_letter", "approved_cv",
})
MAX_ANSWER_LENGTH = 4000


def normalize_label(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", " ", str(text or "").casefold())
    cleaned = re.sub(r"\b(?:required|optional)\b", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def saved_answer_key(concept: str, label: str) -> str:
    """Key under ``candidate_confirmed.answers`` for a reusable owner answer."""
    return concept if concept else f"question:{normalize_label(label)[:200]}"


@dataclass
class ProposedAnswer:
    field: str
    label: str
    type: str
    required: bool
    group: str = "questions"
    options: list[str] = field(default_factory=list)
    value: str = ""
    source: str = ""
    status: str = "missing"
    concept: str = ""
    note: str = ""

    @property
    def blocking(self) -> bool:
        return self.required and self.status in BLOCKING_STATUSES

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "blocking": self.blocking}


@dataclass
class QuestionFetch:
    status: str  # "fetched" | "unavailable" | "unsupported"
    questions: list[dict[str, Any]] = field(default_factory=list)
    detail: str = ""
    posting: dict[str, str] = field(default_factory=dict)


class AtsAdapter(Protocol):
    provider: str

    def detects(self, url: str) -> bool: ...

    def posting_reference(self, url: str) -> dict[str, str] | None: ...

    async def fetch_questions(self, url: str) -> QuestionFetch: ...

    def propose_answers(
        self, questions: list[dict[str, Any]], profile: dict[str, Any], *, owner_answers: dict[str, str],
        cover_letter: str, has_approved_cv: bool,
    ) -> list[ProposedAnswer]: ...


# ----------------------------------------------------------------------- shared fact lookup
def verified_fact(profile: dict[str, Any], concept: str) -> tuple[str, str]:
    """(value, source) for a concept from verified facts or the candidate's stated policy only."""
    if concept in {"full_name", "email", "phone"}:
        return verified_value(profile, concept)
    if concept in {"linkedin", "github", "website", "portfolio"}:
        links = verified_links(profile)
        key = concept if concept in links else ("portfolio" if concept == "website" and "portfolio" in links else "")
        if key and link_source(profile, key) in {"cv", "candidate_confirmed"}:
            return links[key], link_source(profile, key)
        return "", "missing"
    if concept == "location":
        return verified_value(profile, "location")
    if concept == "current_country":
        return candidate_country(profile), "candidate_policy"
    if concept == "willing_to_relocate":
        policy = dict(profile.get("candidate_policy") or {})
        return ("No", "candidate_policy") if policy.get("relocation_enabled") is not True else ("", "missing")
    return "", "missing"


def saved_answer(profile: dict[str, Any], concept: str, label: str) -> str:
    answers = dict(candidate_confirmed(profile).get("answers") or {})
    for key in (saved_answer_key(concept, ""), saved_answer_key("", label)):
        if key and str(answers.get(key) or "").strip():
            return str(answers[key]).strip()
    return ""


def match_option(value: str, options: list[str]) -> str | None:
    """The offered option equal to ``value`` (case and punctuation ignored), else None."""
    wanted = normalize_label(value)
    matches = [option for option in options if normalize_label(option) == wanted]
    return matches[0] if len(matches) == 1 else None


def blocking_items(proposals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [item for item in proposals if item.get("required") and item.get("status") in BLOCKING_STATUSES]
