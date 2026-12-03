"""Application truth validation (P0 audit item 6).

Every factual statement about the candidate in a cover letter or a pre-filled application
answer must trace to the imported CV (values whose provenance is ``cv``) or to information
the candidate explicitly confirmed (their stated policy: based in India, remote only, no
relocation). Any unsupported statement blocks packet readiness.

The cover-letter check is line based and strict: each line must be one of the composer's
verified templates (with every slot re-checked against the CV), a verbatim CV highlight, a
verbatim company quotation, or a line with no first-person claim at all.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from job_hunter.writing import (
    _degree_line,
    _strip_leading_heading,
    check_claims,
    cv_role_labels,
    highlight_pool,
    verified_location,
)

APPLY_LINE_RE = re.compile(
    r"^I am applying for the (?P<title>.+?) role\. I am (?:(?:an?) (?P<label>.+?) )?based in (?P<location>.+?)"
    r"(?: and hold an? (?P<degree>.+?))?\.$"
)
HOOK_LINE_RE = re.compile(
    r'^Your (?:site|posting) describes: "(?P<quote>.+)" \((?P<host>[^)]*)\)\. '
    r"That is the kind of work I want to contribute to\.$"
)
FIXED_LINES = {
    "Relevant work from my CV:",
    "I am looking for remote work from India and my CV is attached. I would welcome the chance to discuss the role.",
    "Kind regards,",
}
FIRST_PERSON_RE = re.compile(r"\b(?:I|I'm|I've|I'd|I'll|my|me|mine|myself)\b")


def _norm(value: str) -> str:
    return " ".join(str(value or "").split()).casefold()


def _digits(value: str) -> str:
    return re.sub(r"\D", "", value or "")


def _bare_url(value: str) -> str:
    return re.sub(r"^https?://(?:www\.)?", "", _norm(value)).rstrip("/")


def cv_corpus(profile: dict[str, Any]) -> str:
    """Normalised text of profile fields that were read from the CV."""
    provenance = dict(profile.get("field_provenance") or {})
    link_provenance = dict(provenance.get("links") or {})
    parts: list[str] = [
        str(profile.get(key) or "") for key in ("full_name", "headline", "summary", "email", "phone")
    ]
    if provenance.get("location") == "cv":
        parts.append(str(profile.get("location") or ""))
    parts.extend(str(item) for item in profile.get("skills") or [])
    for group in (profile.get("skill_groups") or {}).values():
        parts.extend(str(item) for item in group)
    for role in profile.get("experience") or []:
        parts.extend(str(role.get(key) or "") for key in ("title", "company", "context", "dates"))
        parts.extend(str(item) for item in role.get("bullets") or [])
    for key in ("projects", "education", "publications", "achievements"):
        parts.extend(str(item) for item in profile.get(key) or [])
    for key, link in (profile.get("links") or {}).items():
        if link_provenance.get(key) == "cv":
            parts.append(_bare_url(str(link)))
    return _norm(" \n ".join(parts))


def candidate_confirmed_answers(profile: dict[str, Any]) -> dict[str, str]:
    """Answers backed by the candidate's own stated policy (never by inference)."""
    policy = dict(profile.get("candidate_policy") or {})
    country = str(policy.get("physical_base_country") or "India")
    answers = {
        "current_country": country,
        "work_arrangement": f"Remote from {country}",
        "location": country,
    }
    if policy.get("relocation_enabled") is not True:
        answers["willing_to_relocate"] = "No"
    for key, value in dict(profile.get("candidate_confirmed") or {}).items():
        answers[str(key)] = str(value)
    return answers


def _label_supported(label: str, profile: dict[str, Any]) -> bool:
    wanted = _norm(label)
    return bool(wanted) and any(wanted in _norm(item) for item in cv_role_labels(profile))


def validate_cover_letter(
    text: str,
    *,
    profile: dict[str, Any],
    job: dict[str, Any],
    research: dict[str, Any] | None = None,
) -> list[str]:
    violations: list[str] = []
    research = research or {}
    full_name = str(profile.get("full_name") or "").strip()
    highlights = {_norm(item) for item, _ in highlight_pool(profile)}
    company_quotes: list[tuple[str, str]] = []
    for item in research.get("evidence") or []:
        claim = " ".join(str(item.get("claim") or item.get("quote") or "").split())
        company_quotes.append((_norm(_strip_leading_heading(claim)), urlparse(str(item.get("url") or "")).hostname or ""))
        company_quotes.append((_norm(claim), urlparse(str(item.get("url") or "")).hostname or ""))
    posting_text = _norm(str(job.get("description") or ""))
    posting_hosts = {
        urlparse(str(job.get(key) or "")).hostname or ""
        for key in ("official_vacancy_url", "application_url", "source_url")
    }
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line in FIXED_LINES or (full_name and line == full_name):
            continue
        if line.startswith("Dear ") and line.endswith(","):
            continue
        if line.startswith("- "):
            if _norm(line[2:]) not in highlights:
                violations.append(f"Highlight is not a verbatim CV statement: {line[2:][:160]}")
            continue
        apply_match = APPLY_LINE_RE.match(line)
        if apply_match:
            if _norm(apply_match.group("title")) != _norm(str(job.get("title") or "")):
                violations.append("The letter names a different role title than the vacancy.")
            label = apply_match.group("label")
            if label and not _label_supported(label, profile):
                violations.append(f"Role description '{label}' is not a title stated in the CV.")
            location = _norm(apply_match.group("location"))
            allowed_locations = {_norm(verified_location(profile)), _norm(candidate_confirmed_answers(profile)["location"])}
            if location not in allowed_locations:
                violations.append(f"Location '{apply_match.group('location')}' is not verified from the CV or candidate.")
            degree = apply_match.group("degree")
            if degree and _norm(degree) != _norm(_degree_line(profile)) and _norm(degree) not in cv_corpus(profile):
                violations.append(f"Degree '{degree}' is not stated in the CV.")
            continue
        hook_match = HOOK_LINE_RE.match(line)
        if hook_match:
            quote, host = _norm(hook_match.group("quote")), hook_match.group("host")
            from_research = any(quote and quote in claim and (not host or host == claim_host)
                                for claim, claim_host in company_quotes)
            from_posting = bool(quote) and quote in posting_text and (not host or host in posting_hosts)
            if not (from_research or from_posting):
                violations.append("Company quotation is not found in the verified company or posting sources.")
            continue
        if FIRST_PERSON_RE.search(line):
            violations.append(f"Unverified candidate statement: {line[:160]}")
    sources = [str(job.get("description") or "")]
    sources.extend(str(item.get("claim") or "") for item in research.get("evidence") or [])
    violations.extend(check_claims(text or "", profile=profile, sources=sources))
    return violations


def validate_answers(answers: dict[str, dict[str, Any]], *, profile: dict[str, Any]) -> list[str]:
    violations: list[str] = []
    corpus = cv_corpus(profile)
    corpus_digits = _digits(corpus)
    confirmed = candidate_confirmed_answers(profile)
    for key, entry in (answers or {}).items():
        source = str(entry.get("source") or "")
        value = str(entry.get("value") or "").strip()
        if source == "manual_required":
            if value:
                violations.append(f"Answer '{key}' was pre-filled although it needs the candidate's own answer.")
            continue
        if source == "cv":
            if not value:
                continue
            if key == "phone":
                supported = bool(_digits(value)) and _digits(value) in corpus_digits
            elif key in {"linkedin", "github", "website"}:
                supported = _bare_url(value) in corpus
            else:
                supported = _norm(value) in corpus
            if not supported:
                violations.append(f"Answer '{key}' is labelled as from the CV but is not in the imported CV.")
            continue
        if source in {"candidate_policy", "candidate_confirmed"}:
            if confirmed.get(key) != value:
                violations.append(f"Answer '{key}' is not confirmed by the candidate's stated information.")
            continue
        violations.append(f"Answer '{key}' has no verifiable source ({source or 'none'}).")
    return violations


def validate_application_truth(
    *,
    cover_letter: str,
    answers: dict[str, dict[str, Any]],
    profile: dict[str, Any],
    job: dict[str, Any],
    research: dict[str, Any] | None = None,
) -> list[str]:
    """All unsupported candidate claims in a packet; empty means the packet is truthful."""
    return [
        *validate_cover_letter(cover_letter, profile=profile, job=job, research=research),
        *validate_answers(answers, profile=profile),
    ]
