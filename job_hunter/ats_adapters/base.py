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
from collections.abc import Mapping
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

#: Greenhouse standard field names and the concepts used by the shared mapper.
STANDARD_FIELDS = {
    "first_name": "first_name",
    "last_name": "last_name",
    "preferred_name": "preferred_name",
    "email": "email",
    "phone": "phone",
    "resume": "resume_file",
    "resume_text": "resume_text",
    "cover_letter": "cover_letter_file",
    "cover_letter_text": "cover_letter_text",
    "location": "location",
}
COMPLIANCE_FIELDS = {"gender", "race", "hispanic_ethnicity", "veteran_status", "disability_status"}

#: Shared label concepts for normalized questions from ATS APIs or offline form inspection.
CONCEPT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("consent", re.compile(
        r"\b(?:consent|privacy|gdpr|data processing|i agree|i acknowledge|terms|certify|attest)\b")),
    ("demographic", re.compile(
        r"\b(?:gender|pronouns?|race|ethnicity|veteran|disability|sexual orientation|age|date of birth)\b")),
    ("linkedin", re.compile(r"\blinked ?in\b")),
    ("github", re.compile(r"\bgit ?hub\b")),
    ("website", re.compile(r"\b(?:website|portfolio|personal site|homepage|blog)\b")),
    ("visa_sponsorship", re.compile(r"\b(?:sponsor|sponsorship|visa)\b")),
    ("work_authorization", re.compile(
        r"\b(?:authori[sz]ed to work|work authori[sz]ation|right to work|legally (?:eligible|authori[sz]ed)|"
        r"eligible to work)\b")),
    ("willing_to_relocate", re.compile(r"\breloca")),
    ("notice_period", re.compile(r"\bnotice period\b")),
    ("salary_expectation", re.compile(
        r"\b(?:salary|compensation|pay|ctc)\b.*\b(?:expect|expectation|requirement|desired|range)|"
        r"\b(?:expected|desired)\b.*\b(?:salary|compensation|pay|ctc)\b")),
    ("start_date", re.compile(r"\b(?:start date|when can you start|earliest (?:start|availability)|available to start)\b")),
    ("years_of_experience", re.compile(r"\byears? of (?:professional |relevant |industry )?experience\b")),
    ("how_did_you_hear", re.compile(r"\bhow did you (?:hear|find|learn|come across)\b|\breferr")),
    ("current_country", re.compile(r"\b(?:which country|country of residence|current country|country)\b")),
    ("city", re.compile(r"\bcity\b")),
    ("location", re.compile(r"\b(?:location|where are you (?:located|based)|current(?:ly)? (?:located|based))\b")),
)
FACT_CONCEPTS = {"linkedin", "github", "website", "current_country", "willing_to_relocate", "location"}
OWNER_ONLY_CONCEPTS = {"consent", "demographic"}


def normalize_label(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", " ", str(text or "").casefold())
    cleaned = re.sub(r"\b(?:required|optional)\b", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def concept_for(label: str) -> str:
    text = normalize_label(label)
    for concept, pattern in CONCEPT_PATTERNS:
        if pattern.search(text):
            return concept
    return ""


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


class InspectedQuestion(Protocol):
    """The common fields supplied by the local browser's read-only form inspector."""

    name: str
    label: str
    type: str
    required: bool
    options: list[str]


QuestionInput = Mapping[str, Any] | InspectedQuestion


class AtsAdapter(Protocol):
    provider: str

    def detects(self, url: str) -> bool: ...

    def posting_reference(self, url: str) -> dict[str, str] | None: ...

    async def fetch_questions(self, url: str) -> QuestionFetch: ...

    def propose_answers(
        self, questions: list[QuestionInput], profile: dict[str, Any], *, owner_answers: dict[str, str],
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


def propose_answers(
    questions: list[QuestionInput],
    profile: dict[str, Any],
    *,
    owner_answers: dict[str, str] | None = None,
    cover_letter: str = "",
    has_approved_cv: bool = False,
) -> list[ProposedAnswer]:
    """Map normalized provider questions using the shared Greenhouse-equivalent rules.

    Adapters may pass questions obtained from their documented API or from offline form
    inspection. This function never discovers or guesses questions itself.
    """
    owner_answers = {str(k): str(v) for k, v in (owner_answers or {}).items() if str(v).strip()}
    proposals: list[ProposedAnswer] = []
    seen: set[str] = set()
    for question in questions:
        name = str(_question_value(question, "name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        kind = str(_question_value(question, "type") or "")
        if kind == "input_hidden":
            continue
        proposal = ProposedAnswer(
            field=name,
            label=str(_question_value(question, "label") or name)[:500],
            type=kind,
            required=bool(_question_value(question, "required")),
            group=str(_question_value(question, "group") or "questions"),
            options=[str(option) for option in _question_value(question, "options", []) or [] if str(option).strip()],
        )
        _propose_one(proposal, profile, owner_answers.get(name, ""), cover_letter, has_approved_cv)
        if not proposal.required and proposal.status in {"missing", "ambiguous", "owner_only"} and not proposal.value:
            proposal.status, proposal.note = "skipped", proposal.note or "Optional; left blank."
        proposals.append(proposal)
    return proposals


def _question_value(question: Any, key: str, default: Any = None) -> Any:
    """Read either normalized API dictionaries or offline ``InspectedField`` objects."""
    if isinstance(question, Mapping):
        return question.get(key, default)
    return getattr(question, key, default)


def _split_name(full_name: str) -> tuple[str, str, bool]:
    parts = full_name.split()
    if len(parts) < 2:
        return (parts[0] if parts else ""), "", True
    return parts[0], " ".join(parts[1:]), len(parts) > 2


def _propose_one(
    item: ProposedAnswer, profile: dict[str, Any], owner_value: str, cover_letter: str, has_approved_cv: bool
) -> None:
    name = item.field
    if item.group == "compliance" or name in COMPLIANCE_FIELDS:
        item.concept = "demographic"
    else:
        item.concept = STANDARD_FIELDS.get(name) or concept_for(item.label)

    if item.concept in OWNER_ONLY_CONCEPTS:
        item.status = "owner_only"
        item.note = ("Voluntary self-identification is personal; answer it yourself on the form."
                     if item.concept == "demographic"
                     else "Consent and attestations are never given automatically; answer it yourself on the form.")
        return
    if owner_value:
        _accept(item, owner_value, "owner_answer")
        return
    if item.concept == "resume_file":
        if has_approved_cv:
            item.value, item.source, item.status = "approved tailored CV", "approved_cv", "answered"
            item.note = "Uploaded only after the owner authorizes this exact packet."
        else:
            item.status, item.note = "missing", "The packet has no approved tailored CV file."
        return
    if item.concept == "cover_letter_text":
        if cover_letter:
            _accept(item, cover_letter, "packet_cover_letter")
        else:
            item.status = "missing"
        return
    if item.concept in {"resume_text", "cover_letter_file"}:
        item.status, item.note = "missing", "Use the CV upload / cover letter text instead; attach this yourself if required."
        return
    if item.concept in {"first_name", "last_name", "preferred_name"}:
        saved = saved_answer(profile, item.concept, item.label)
        if saved:
            _accept(item, saved, "owner_saved_answer")
            return
        full_name, source = verified_fact(profile, "full_name")
        if not full_name or item.concept == "preferred_name":
            item.status = "missing"
            return
        first, last, ambiguous = _split_name(full_name)
        value = first if item.concept == "first_name" else last
        if ambiguous or not value:
            item.value, item.source, item.status = value, source, "ambiguous"
            item.note = ("The CV name has more than two words; confirm how to split first and last name "
                         "(answer it once and save it for reuse).")
            return
        _accept(item, value, source)
        return
    if item.concept in {"email", "phone"}:
        value, source = verified_fact(profile, item.concept)
        if value:
            _accept(item, value, source)
        else:
            item.status, item.note = "missing", f"No verified {item.concept} (CV or your confirmation)."
        return
    if item.concept in FACT_CONCEPTS | {"city"}:
        value, source = _fact(profile, item.concept)
        if value:
            _accept(item, value, source)
            return
    saved = saved_answer(profile, item.concept, item.label)
    if saved:
        _accept(item, saved, "owner_saved_answer")
        return
    item.status = "missing"
    item.note = item.note or "No verified answer; answer it yourself in the dashboard."


def _fact(profile: dict[str, Any], concept: str) -> tuple[str, str]:
    if concept == "city":
        location, source = verified_fact(profile, "location")
        city = location.split(",", 1)[0].strip() if location else ""
        return (city, source) if city else ("", "missing")
    return verified_fact(profile, concept)


def _accept(item: ProposedAnswer, value: str, source: str) -> None:
    value = str(value).strip()[:MAX_ANSWER_LENGTH]
    if item.options:
        option = match_option(value, item.options)
        if option is None:
            item.value, item.source, item.status = value, source, "ambiguous"
            item.note = "The answer is not one of the options this form offers; choose one yourself."
            return
        value = option
    item.value, item.source, item.status, item.note = value, source, "answered", ""
