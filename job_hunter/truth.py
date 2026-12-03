"""Application truth validation (P0 audit item 6, hardened after the Codex review).

Every factual statement about the candidate in a cover letter, recruiter email, tailored CV
or pre-filled application answer must trace to the imported CV (values whose provenance is
``cv``) or to information the candidate explicitly confirmed (their stated policy: based in
India, remote only, no relocation; or ``candidate_confirmed`` facts). Any unsupported
statement blocks packet readiness and outreach drafts.

The letter and email checks are line based and strict: each line must be one of the
composer's verified templates (with every slot re-checked against the CV), a verbatim CV
highlight or a verbatim company quotation. Any other line fails — whether it is written in
the first person ("I led ...") or the third person ("Yuvraj has five years ...").
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from job_hunter.candidate_facts import (
    candidate_confirmed,
    candidate_country,
    verified_links,
    verified_value,
)
from job_hunter.candidate_facts import (
    verified_location as verified_city,
)
from job_hunter.writing import (
    SPECULATIVE_ASK,
    SPECULATIVE_CLOSE,
    VACANCY_ASK,
    VACANCY_CLOSE,
    _degree_line,
    _strip_leading_heading,
    check_claims,
    cv_role_labels,
    highlight_pool,
    outreach_links,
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
OUTREACH_INTRO_RE = re.compile(
    r"^I am (?P<name>[^,]+), (?:(?:an?) (?P<label>.+?) )?based in (?P<location>.+?)"
    r"(?: \((?P<degree>[^)]+)\))?\. (?P<ask>I am writing .+)$"
)
OUTREACH_HOOK_RE = re.compile(
    r'^What drew me to (?P<company>.+?): your (?:site|posting) describes "(?P<quote>.+)" \((?P<host>[^)]*)\)\.$'
)
OUTREACH_FIXED_LINES = {"Relevant work from my CV:", "Kind regards,"}


def _norm(value: str) -> str:
    return " ".join(str(value or "").split()).casefold()


def _digits(value: str) -> str:
    return re.sub(r"\D", "", value or "")


def _bare_url(value: str) -> str:
    return re.sub(r"^https?://(?:www\.)?", "", _norm(value)).rstrip("/")


def cv_corpus(profile: dict[str, Any]) -> str:
    """Normalised text of profile fields that were read from the CV (or confirmed)."""
    parts: list[str] = [verified_value(profile, key)[0] for key in ("full_name", "headline", "email", "phone")]
    parts += [str(profile.get("summary") or ""), verified_city(profile)]
    parts.extend(str(item) for item in profile.get("skills") or [])
    for group in (profile.get("skill_groups") or {}).values():
        parts.extend(str(item) for item in group)
    for role in profile.get("experience") or []:
        parts.extend(str(role.get(key) or "") for key in ("title", "company", "context", "dates"))
        parts.extend(str(item) for item in role.get("bullets") or [])
    for key in ("projects", "education", "publications", "achievements"):
        parts.extend(str(item) for item in profile.get(key) or [])
    parts.extend(_bare_url(link) for link in verified_links(profile).values())
    return _norm(" \n ".join(parts))


def candidate_confirmed_answers(profile: dict[str, Any]) -> dict[str, str]:
    """Answers backed by the candidate's own stated policy or confirmed facts (never inference)."""
    policy = dict(profile.get("candidate_policy") or {})
    country = candidate_country(profile)
    confirmed = candidate_confirmed(profile)
    answers = {
        "current_country": country,
        "work_arrangement": f"Remote from {country}",
        "location": str(confirmed.get("location") or "").strip() or country,
    }
    if policy.get("relocation_enabled") is not True:
        answers["willing_to_relocate"] = "No"
    for key, value in confirmed.items():
        if key in {"links", "answers", "confirmed_at", "confirmed_by", "location"} or isinstance(value, dict | list):
            continue
        answers[str(key)] = str(value)
    for key, value in dict(confirmed.get("answers") or {}).items():
        answers[str(key)] = str(value)
    for key, value in dict(confirmed.get("links") or {}).items():
        if value:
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
    full_name = verified_value(profile, "full_name")[0]
    highlights = _highlights(profile)
    company = str(job.get("company") or "").strip()
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line in FIXED_LINES or (full_name and line == full_name):
            continue
        if line.startswith("Dear ") and line.endswith(","):
            if line != f"Dear {company} hiring team,":
                violations.append(f"Unexpected greeting: {line[:160]}")
            continue
        if line.startswith("- "):
            if _norm(line[2:]) not in highlights:
                violations.append(f"Highlight is not a verbatim CV statement: {line[2:][:160]}")
            continue
        apply_match = APPLY_LINE_RE.match(line)
        if apply_match:
            if _norm(apply_match.group("title")) != _norm(str(job.get("title") or "")):
                violations.append("The letter names a different role title than the vacancy.")
            violations.extend(_identity_violations(apply_match, profile))
            continue
        hook_match = HOOK_LINE_RE.match(line)
        if hook_match:
            if not _quote_verified(hook_match.group("quote"), hook_match.group("host"), job=job, research=research):
                violations.append("Company quotation is not found in the verified company or posting sources.")
            continue
        violations.append(_unverified_line(line))
    violations.extend(check_claims(text or "", profile=profile, sources=_claim_sources(job, research)))
    return violations


def _highlights(profile: dict[str, Any]) -> set[str]:
    return {_norm(item) for item, _ in highlight_pool(profile)}


def _unverified_line(line: str) -> str:
    """Any line outside the verified templates is unsupported, first or third person."""
    if FIRST_PERSON_RE.search(line):
        return f"Unverified candidate statement: {line[:160]}"
    return f"Unverified statement (not a CV fact, confirmed fact or verified quotation): {line[:160]}"


def _identity_violations(match: re.Match[str], profile: dict[str, Any]) -> list[str]:
    violations: list[str] = []
    label = match.group("label")
    if label and not _label_supported(label, profile):
        violations.append(f"Role description '{label}' is not a title stated in the CV.")
    location = _norm(match.group("location"))
    allowed_locations = {_norm(verified_location(profile)), _norm(candidate_confirmed_answers(profile)["location"])}
    if location not in allowed_locations:
        violations.append(f"Location '{match.group('location')}' is not verified from the CV or candidate.")
    degree = match.group("degree")
    if degree and _norm(degree) != _norm(_degree_line(profile)) and _norm(degree) not in cv_corpus(profile):
        violations.append(f"Degree '{degree}' is not stated in the CV.")
    return violations


def _claim_sources(job: dict[str, Any], research: dict[str, Any]) -> list[str]:
    sources = [str(job.get("description") or "")]
    sources.extend(str(item.get("claim") or "") for item in research.get("evidence") or [])
    return sources


def _quote_verified(quote: str, host: str, *, job: dict[str, Any], research: dict[str, Any]) -> bool:
    """The quotation appears verbatim in the employer evidence or the posting, on that host."""
    wanted = _norm(quote)
    if not wanted:
        return False
    for item in research.get("evidence") or []:
        claim = " ".join(str(item.get("claim") or item.get("quote") or "").split())
        claim_host = urlparse(str(item.get("url") or "")).hostname or ""
        if (wanted in _norm(claim) or wanted in _norm(_strip_leading_heading(claim))) and (
            not host or host == claim_host
        ):
            return True
    posting_hosts = {
        urlparse(str(job.get(key) or "")).hostname or ""
        for key in ("official_vacancy_url", "application_url", "source_url")
    }
    return wanted in _norm(str(job.get("description") or "")) and (not host or host in posting_hosts)


def validate_outreach(
    body: str,
    *,
    profile: dict[str, Any],
    company: str,
    research: dict[str, Any] | None = None,
    job: dict[str, Any] | None = None,
    mode: str = "vacancy",
    contact_name: str = "",
) -> list[str]:
    """Unsupported statements in a recruiter email ([] when every line is verified)."""
    violations: list[str] = []
    research = research or {}
    job = job or {}
    full_name = verified_value(profile, "full_name")[0]
    email = verified_value(profile, "email")[0]
    highlights = _highlights(profile)
    title = str(job.get("title") or "")
    vacancy = mode == "vacancy" and bool(job)
    asks = {VACANCY_ASK.format(title=title)} if vacancy else {SPECULATIVE_ASK.format(company=company)}
    closes = {VACANCY_CLOSE.format(title=title)} if vacancy else {SPECULATIVE_CLOSE}
    greetings = {f"Dear {company} team,"} | ({f"Dear {contact_name.strip()},"} if contact_name.strip() else set())
    link_line = " · ".join(outreach_links(profile))
    for raw in (body or "").splitlines():
        line = raw.strip()
        if not line or line in OUTREACH_FIXED_LINES or line in closes:
            continue
        if full_name and line == full_name:
            continue
        if email and line == email:
            continue
        if link_line and line == link_line:
            continue
        if line.startswith("Dear ") and line.endswith(","):
            if line not in greetings:
                violations.append(f"Unexpected greeting: {line[:160]}")
            continue
        if line.startswith("- "):
            if _norm(line[2:]) not in highlights:
                violations.append(f"Highlight is not a verbatim CV statement: {line[2:][:160]}")
            continue
        intro = OUTREACH_INTRO_RE.match(line)
        if intro:
            if _norm(intro.group("name")) != _norm(full_name):
                violations.append(f"Name '{intro.group('name')}' is not the CV name.")
            if intro.group("ask") not in asks:
                violations.append(f"Unexpected request sentence: {intro.group('ask')[:160]}")
            violations.extend(_identity_violations(intro, profile))
            continue
        hook = OUTREACH_HOOK_RE.match(line)
        if hook:
            if hook.group("company") != company:
                violations.append("The email names a different company than the employer.")
            if not _quote_verified(hook.group("quote"), hook.group("host"), job=job, research=research):
                violations.append("Company quotation is not found in the verified company or posting sources.")
            continue
        if "://" in line or re.search(r"\b[\w.-]+\.(?:com|io|ai|dev|in|org|net)\b", line):
            violations.append(f"Link or address not read from the CV or confirmed by the candidate: {line[:160]}")
            continue
        violations.append(_unverified_line(line))
    violations.extend(check_claims(body or "", profile=profile, sources=_claim_sources(job, research)))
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
