"""Deterministic composition of cover letters and recruiter emails from verified facts.

Every company reference is an exact quotation from the employer's own site or job
posting, with its URL. Every candidate statement is copied from the imported CV.
``check_claims`` rejects drafts containing numbers or technologies that do not appear
in those sources.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from job_hunter.candidate_facts import (
    location_for_letters,
    verified_links,
    verified_value,
)
from job_hunter.candidate_facts import (
    verified_location as verified_city,
)
from job_hunter.cv_tailor import group_projects, merge_wrapped_lines
from job_hunter.taxonomy import TECH_ALIASES, detect_tech

# Fixed outreach sentences. ``truth.validate_outreach`` accepts only these templates.
VACANCY_ASK = "I am writing about the {title} opening."
SPECULATIVE_ASK = "I am writing to ask whether {company} is considering AI/ML engineers for current or future roles."
VACANCY_CLOSE = "Would you consider me for the {title} role? My CV is attached."
SPECULATIVE_CLOSE = (
    "If there is a relevant current or future opening, I would be grateful to be considered. My CV is attached."
)
OUTREACH_LINK_KEYS = ("github", "website", "portfolio")

AI_HOOK_RE = re.compile(
    r"\b(?:ai|artificial intelligence|machine learning|ml|llms?|language models?|agents?|agentic|"
    r"rag|nlp|computer vision|models?|automation|platform|product)\b",
    re.I,
)
BOILERPLATE_RE = re.compile(
    r"\b(?:cookie|privacy policy|terms of (?:use|service)|all rights reserved|subscribe|sign up|"
    r"log ?in|javascript|copyright|©)\b",
    re.I,
)

# Sentences about the hiring process, pay or benefits are not "what the company builds".
HIRING_PROCESS_RE = re.compile(
    r"\b(?:interviews?|assessments?|candidates?|applicants?|apply|applying|application process|"
    r"hiring process|recruiters?|recruitment process|screening|shortlist\w*|background checks?|"
    r"offer letters?|equal opportunity|benefits|salary|compensation|pto|paid time off)\b",
    re.I,
)
HEADING_WORDS_RE = re.compile(
    r"\b(?:about|role|overview|description|summary|hours|position|company|responsibilities|"
    r"requirements|benefits|who|what|job|opportunity)\b",
    re.I,
)
# Section headings that HTML flattening glued to the start of a sentence, e.g.
# "Business Hours About the Role At Pavago, ..." or "Company Description: Acme builds ...".
LEADING_HEADING_RE = re.compile(
    r"^((?:(?:[A-Z][\w&/'’-]*|the|of|and|to|a|an|for|in|on|with|us)\s+){2,8}?)"
    r"(?=(?:At|We|Our|The|As|Join|You|This|In|Founded)\b)"
)
LEADING_LABEL_RE = re.compile(r"^([A-Z][\w '’&/-]{2,40}):\s+")


def _strip_leading_heading(sentence: str) -> str:
    """Drop a heading glued to the front of a sentence; the rest stays a verbatim quote."""
    for pattern in (LEADING_LABEL_RE, LEADING_HEADING_RE):
        match = pattern.match(sentence)
        if match and HEADING_WORDS_RE.search(match.group(1)):
            sentence = sentence[match.end():]
    return sentence


def _first_name(profile: dict[str, Any]) -> str:
    """The candidate's name as read from the CV (or confirmed by them)."""
    return verified_value(profile, "full_name")[0]


def _degree_line(profile: dict[str, Any]) -> str:
    education = [str(item) for item in profile.get("education") or []]
    if not education:
        return ""
    return education[0].split("|", 1)[0].strip()


ROLE_LABEL_RE = re.compile(
    r"\b(?:ai|artificial intelligence|machine learning|ml|llm|data|software|research|nlp)\b[^|•·,]{0,30}?"
    r"\b(?:engineer|scientist|developer|researcher)\b",
    re.I,
)


def cv_role_labels(profile: dict[str, Any]) -> list[str]:
    """Professional titles stated in the CV (headline segments and experience titles)."""
    labels: list[str] = []
    headline = str(profile.get("headline") or "")
    labels.extend(part.strip() for part in re.split(r"[|•·]", headline) if part.strip())
    labels.extend(str(role.get("title") or "").strip() for role in profile.get("experience") or [])
    return [label for label in labels if label]


def cv_role_label(profile: dict[str, Any]) -> str:
    """The role label a letter may use: the CV headline's first title, else the latest job title."""
    for label in cv_role_labels(profile):
        match = ROLE_LABEL_RE.search(label)
        if match:
            return " ".join(match.group(0).split())
    return ""


def verified_location(profile: dict[str, Any]) -> str:
    """The CV's (or candidate-confirmed) location; otherwise the candidate's stated country.

    A configured fallback city (e.g. "Noida") is never used.
    """
    return location_for_letters(profile)


def outreach_links(profile: dict[str, Any]) -> list[str]:
    """Portfolio links an email may list: read from the CV text or confirmed by the candidate."""
    links = verified_links(profile)
    return [links[key] for key in OUTREACH_LINK_KEYS if links.get(key)]


def _article(label: str) -> str:
    first = label.split(" ", 1)[0]
    if first[:1].isupper() and (len(first) == 1 or not first[1].islower()):  # "an MTech", "an M.Sc."
        return "an" if first[0] in "AEFHILMNORSX" else "a"
    return "an" if label[:1].casefold() in "aeiou" else "a"


def pick_company_hook(
    research: dict[str, Any], job: dict[str, Any] | None, profile: dict[str, Any]
) -> dict[str, str] | None:
    """Choose one verified sentence about what the company builds (exact quote + URL)."""
    ranked = company_hook_candidates(research, job, profile)
    return ranked[0] if ranked else None


def company_hook_candidates(
    research: dict[str, Any], job: dict[str, Any] | None, profile: dict[str, Any], limit: int = 5
) -> list[dict[str, str]]:
    """Verified company sentences ranked by AI/role relevance (best first)."""
    candidates: list[tuple[int, str, str, str]] = []
    cv_tech = detect_tech(" ".join(str(s) for s in profile.get("skills") or []))
    for item in research.get("evidence") or []:
        source = str(item.get("source", ""))
        if source not in {
            "company_website_ai_ml",
            "company_website_meta_description",
            "company_website_products",
        }:
            continue
        sentence = _strip_leading_heading(" ".join(str(item.get("claim", "")).split()))
        url = str(item.get("url", ""))
        if (
            not (40 <= len(sentence) <= 280)
            or BOILERPLATE_RE.search(sentence)
            or HIRING_PROCESS_RE.search(sentence)
            or not url
        ):
            continue
        score = len(AI_HOOK_RE.findall(sentence)) + 2 * len(detect_tech(sentence) & cv_tech)
        if source == "company_website_ai_ml":
            score += 2
        candidates.append((score, sentence, url, source))
    if job and job.get("description"):
        for sentence in re.split(r"(?<=[.!?])\s+", str(job["description"])):
            sentence = _strip_leading_heading(" ".join(sentence.split()))
            if 40 <= len(sentence) <= 260 and AI_HOOK_RE.search(sentence) and re.search(
                r"\b(?:we|our|company|team)\b", sentence, re.I
            ) and not BOILERPLATE_RE.search(sentence) and not HIRING_PROCESS_RE.search(sentence):
                posting_url = str(
                    job.get("official_vacancy_url") or job.get("application_url") or job.get("source_url") or ""
                )
                candidates.append((len(AI_HOOK_RE.findall(sentence)), sentence, posting_url, "job_posting"))
                break
    candidates.sort(key=lambda item: (-item[0], len(item[1])))
    return [
        {"quote": sentence, "url": url, "source": source}
        for score, sentence, url, source in candidates[:limit]
        if score > 0
    ]


def highlight_pool(profile: dict[str, Any]) -> list[tuple[str, bool]]:
    """Every verbatim CV statement a letter may quote: ``(text, is_experience_bullet)``."""
    pool: list[tuple[str, bool]] = []
    for role in profile.get("experience") or []:
        for bullet in merge_wrapped_lines(role.get("bullets", [])):
            pool.append((f"{bullet} ({role.get('title', '')}, {role.get('company', '')})", True))
    for project in group_projects(profile.get("projects") or []):
        name = project["header"].split("|", 1)[0].strip()
        pool.append((f"{name}: {project['description']}" if project["description"] else name, False))
    return pool


def pick_highlights(profile: dict[str, Any], job: dict[str, Any], limit: int = 2) -> list[str]:
    """One or two verified CV statements most relevant to the job (verbatim)."""
    job_terms = detect_tech(f"{job.get('title', '')} {job.get('description', '')}")
    ranked = [
        (len(detect_tech(text) & job_terms) * 2 + (1 if is_bullet else 0), text)
        for text, is_bullet in highlight_pool(profile)
    ]
    ranked.sort(key=lambda item: -item[0])
    return [text for _, text in ranked[:limit]]


def compose_cover_letter(
    profile: dict[str, Any],
    job: dict[str, Any],
    research: dict[str, Any] | None = None,
    highlights: list[str] | None = None,
) -> dict[str, Any]:
    name = _first_name(profile)
    hook = pick_company_hook(research or {}, job, profile)
    highlights = highlights or pick_highlights(profile, job)
    degree = _degree_line(profile)
    location = verified_location(profile)
    label = cv_role_label(profile)
    identity = f"I am {_article(label)} {label} based in {location}" if label else f"I am based in {location}"
    parts = [
        f"Dear {job.get('company', '')} hiring team,",
        "",
        f"I am applying for the {job.get('title', '')} role. {identity}"
        + (f" and hold {_article(degree)} {degree}." if degree else "."),
    ]
    if hook:
        host = urlparse(hook["url"]).hostname or ""
        parts += ["", f'Your {"site" if hook["source"] != "job_posting" else "posting"} describes: "{hook["quote"]}" ({host}). That is the kind of work I want to contribute to.']
    if highlights:
        parts += ["", "Relevant work from my CV:"] + [f"- {item}" for item in highlights]
    parts += [
        "",
        "I am looking for remote work from India and my CV is attached. I would welcome the chance to discuss the role.",
        "",
        "Kind regards,",
        name,
    ]
    return {"text": "\n".join(parts), "hook": hook, "highlights": highlights}


def compose_outreach(
    profile: dict[str, Any],
    company: str,
    research: dict[str, Any],
    contact: dict[str, Any],
    *,
    job: dict[str, Any] | None = None,
    mode: str = "vacancy",
    hook: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Company-specific recruiter email. Returns None when no verified hook exists."""
    hook = hook or pick_company_hook(research, job, profile)
    if hook is None:
        return None
    name = _first_name(profile)
    highlights = pick_highlights(profile, job or {"title": "AI engineer", "description": hook["quote"]})
    degree = _degree_line(profile)
    label = cv_role_label(profile)  # Only a title stated in the CV; no generic fallback label.
    greeting_name = str(contact.get("name") or "").strip()
    greeting = f"Dear {greeting_name}," if greeting_name else f"Dear {company} team,"
    host = urlparse(hook["url"]).hostname or ""
    if mode == "vacancy" and job:
        subject = f"Application: {job.get('title', '')} — {name}"
        ask = VACANCY_ASK.format(title=job.get("title", ""))
        close = VACANCY_CLOSE.format(title=job.get("title", ""))
    else:
        subject = f"AI/ML engineer interested in {company} — {name}"
        ask = SPECULATIVE_ASK.format(company=company)
        close = SPECULATIVE_CLOSE
    links = " · ".join(outreach_links(profile))
    identity = f"{_article(label)} {label} based in" if label else "based in"
    lines = [
        greeting,
        "",
        f"I am {name}, {identity} {verified_location(profile)}"
        + (f" ({degree})." if degree else ".")
        + f" {ask}",
        "",
        f'What drew me to {company}: your {"site" if hook["source"] != "job_posting" else "posting"} describes "{hook["quote"]}" ({host}).',
    ]
    if highlights:
        lines += ["", "Relevant work from my CV:"] + [f"- {item}" for item in highlights]
    lines += ["", close, "", "Kind regards,", name, verified_value(profile, "email")[0]]
    if links:
        lines.append(links)
    body = "\n".join(line for line in lines if line is not None)
    return {
        "subject": subject,
        "body": body.strip() + "\n",
        "hook": hook,
        "highlights": highlights,
        "evidence_used": [hook, *[{"quote": item, "source": "candidate_cv"} for item in highlights]],
    }


def check_claims(text: str, *, profile: dict[str, Any], sources: list[str]) -> list[str]:
    """Return violations: numbers or technologies not present in the CV or quoted sources."""
    cv_text = " ".join(
        [verified_value(profile, key)[0] for key in ("full_name", "email", "phone", "headline")]
        + [str(profile.get("summary") or ""), verified_city(profile)]
        + [str(item) for item in profile.get("skills") or []]
        + [str(item) for item in profile.get("projects") or []]
        + [str(item) for item in profile.get("education") or []]
        + list(verified_links(profile).values())
        + [f"{r.get('title', '')} {r.get('company', '')} {r.get('dates', '')} {' '.join(r.get('bullets', []))}" for r in profile.get("experience") or []]
    )
    allowed = " ".join([cv_text, *sources])
    allowed_compact = " ".join(allowed.split())
    violations: list[str] = []
    for number in set(re.findall(r"\b\d+(?:[.,]\d+)?%?", text)):
        if number not in allowed_compact:
            violations.append(f"Number not found in CV or cited sources: {number}")
    allowed_tech = detect_tech(allowed_compact)
    for tech in detect_tech(text) - allowed_tech:
        if tech in TECH_ALIASES:
            violations.append(f"Technology not found in CV or cited sources: {tech}")
    return violations
