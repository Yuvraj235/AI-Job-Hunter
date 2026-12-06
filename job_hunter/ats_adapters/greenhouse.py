"""Greenhouse application-form adapter (Phase B).

Questions come from Greenhouse's documented public Job Board API
(``GET boards-api.greenhouse.io/v1/boards/<board>/jobs/<id>?questions=true``, via
``job_hunter.sources.ats.fetch_greenhouse_questions``). Every posting has its own question set:
standard fields (name, email, phone, resume, cover letter), employer-specific questions
(``question_<id>``), location questions and voluntary compliance (EEOC) questions. Nothing here
assumes a fixed form: each question is mapped by its API field name, then by its label.

Mapping rules (deterministic; anything not covered stays for the owner):

* Name, email, phone, links and location come only from verified facts (CV text or the
  candidate's own confirmation). A full name with more than two words is *ambiguous* for
  first/last name fields until the owner confirms the split.
* Country, remote arrangement and relocation come from the candidate's stated policy.
* Notice period, salary, start date, sponsorship, work authorisation, years of experience,
  "how did you hear" and every other employer question need an owner answer (for this packet,
  or saved for reuse).
* Compliance (gender, race, veteran, disability) and consent/privacy questions are never
  answered by the system; the owner answers them on the form after the hand-off.
* A question with options accepts only a value equal to one offered option.
"""

from __future__ import annotations

import re
from typing import Any

from job_hunter.ats_adapters.base import (
    MAX_ANSWER_LENGTH,
    ProposedAnswer,
    QuestionFetch,
    match_option,
    normalize_label,
    saved_answer,
    verified_fact,
)
from job_hunter.sources.ats import (
    GREENHOUSE_HOSTS,
    detect_ats_details,
    extract_posting_id,
    fetch_greenhouse_questions,
)

#: Standard Greenhouse field names (Job Board API) and the concept each one asks for.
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

#: (concept, label pattern) for employer-specific questions, checked in order.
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
#: Concepts answered from verified facts or the candidate's policy (never typed by a model).
FACT_CONCEPTS = {"linkedin", "github", "website", "current_country", "willing_to_relocate", "location"}
#: Concepts that only the owner may answer, however they are asked.
OWNER_ONLY_CONCEPTS = {"consent", "demographic"}


def concept_for(label: str) -> str:
    text = normalize_label(label)
    for concept, pattern in CONCEPT_PATTERNS:
        if pattern.search(text):
            return concept
    return ""


def _split_name(full_name: str) -> tuple[str, str, bool]:
    parts = full_name.split()
    if len(parts) < 2:
        return (parts[0] if parts else ""), "", True
    return parts[0], " ".join(parts[1:]), len(parts) > 2


class GreenhouseAdapter:
    provider = "greenhouse"

    # ------------------------------------------------------------------ detection
    def detects(self, url: str) -> bool:
        return self.posting_reference(url) is not None

    def posting_reference(self, url: str) -> dict[str, str] | None:
        """``{"board", "posting_id", "hosted"}`` for a Greenhouse posting URL with an id."""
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

    # ------------------------------------------------------------------ questions
    async def fetch_questions(self, url: str) -> QuestionFetch:
        reference = self.posting_reference(url)
        if reference is None:
            return QuestionFetch(status="unsupported", detail="Not a Greenhouse posting URL with a job id.")
        questions = await fetch_greenhouse_questions(reference["board"], reference["posting_id"])
        if not questions:
            return QuestionFetch(status="unavailable", posting=reference,
                                 detail="The Greenhouse Job Board API returned no questions for this posting.")
        return QuestionFetch(status="fetched", questions=questions, posting=reference)

    # ------------------------------------------------------------------ mapping
    def propose_answers(
        self,
        questions: list[dict[str, Any]],
        profile: dict[str, Any],
        *,
        owner_answers: dict[str, str] | None = None,
        cover_letter: str = "",
        has_approved_cv: bool = False,
    ) -> list[ProposedAnswer]:
        owner_answers = {str(k): str(v) for k, v in (owner_answers or {}).items() if str(v).strip()}
        proposals: list[ProposedAnswer] = []
        seen: set[str] = set()
        for question in questions:
            name = str(question.get("name") or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            kind = str(question.get("type") or "")
            if kind == "input_hidden":
                continue
            proposal = ProposedAnswer(
                field=name,
                label=str(question.get("label") or name)[:500],
                type=kind,
                required=bool(question.get("required")),
                group=str(question.get("group") or "questions"),
                options=[str(option) for option in question.get("options") or [] if str(option).strip()],
            )
            self._propose(proposal, profile, owner_answers.get(name, ""), cover_letter, has_approved_cv)
            if not proposal.required and proposal.status in {"missing", "ambiguous", "owner_only"} and not proposal.value:
                proposal.status, proposal.note = "skipped", proposal.note or "Optional; left blank."
            proposals.append(proposal)
        return proposals

    def _propose(self, item: ProposedAnswer, profile: dict[str, Any], owner_value: str, cover_letter: str,
                 has_approved_cv: bool) -> None:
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
        if owner_value:  # an answer the owner typed for this exact packet wins over everything else
            self._accept(item, owner_value, "owner_answer")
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
                self._accept(item, cover_letter, "packet_cover_letter")
            else:
                item.status = "missing"
            return
        if item.concept in {"resume_text", "cover_letter_file"}:
            item.status, item.note = "missing", "Use the CV upload / cover letter text instead; attach this yourself if required."
            return
        if item.concept in {"first_name", "last_name", "preferred_name"}:
            saved = saved_answer(profile, item.concept, item.label)
            if saved:
                self._accept(item, saved, "owner_saved_answer")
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
            self._accept(item, value, source)
            return
        if item.concept in {"email", "phone"}:
            value, source = verified_fact(profile, item.concept)
            if value:
                self._accept(item, value, source)
            else:
                item.status, item.note = "missing", f"No verified {item.concept} (CV or your confirmation)."
            return
        if item.concept in FACT_CONCEPTS | {"city"}:
            value, source = self._fact(profile, item.concept)
            if value:
                self._accept(item, value, source)
                return
        saved = saved_answer(profile, item.concept, item.label)
        if saved:
            self._accept(item, saved, "owner_saved_answer")
            return
        item.status = "missing"
        item.note = item.note or "No verified answer; answer it yourself in the dashboard."

    @staticmethod
    def _fact(profile: dict[str, Any], concept: str) -> tuple[str, str]:
        if concept == "city":
            location, source = verified_fact(profile, "location")
            city = location.split(",", 1)[0].strip() if location else ""
            return (city, source) if city else ("", "missing")
        return verified_fact(profile, concept)

    @staticmethod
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


ADAPTER = GreenhouseAdapter()
