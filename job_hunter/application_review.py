"""Second reviewer for an application: reads the tailored CV and cover letter as a hiring manager
would, then improves the CV within the same rules as the tailor (reorder and select only).

The tailor ranks CV content by relevance; the reviewer asks a different question: for each
technology the posting asks for, can a reader who looks only at the top of the CV (the key
skills line, the summary and the first bullets of the latest roles) see that the candidate has
it? A technology the CV demonstrates only further down is *buried*; one the CV never mentions
is an honest *gap* (never added: it becomes an interview-prep topic instead).

Revision moves existing evidence up (bullets within a role, existing CV skills into the key
skills line). The result must still pass :func:`job_hunter.cv_tailor.verify_tailored_cv`;
otherwise the tailor's version is kept.

The cover letter is checked for the company and role, a verified company quote, CV evidence
for the posting's technologies, length, boilerplate and unsupported claims.

Deterministic, no language model. The idea follows the hiring-manager reviewer of the
open-source ai-job-search project (MIT); this is an independent implementation.
"""

from __future__ import annotations

import copy
import hashlib
import re
from typing import Any

from job_hunter.cv_tailor import TailoredCV, tailor_cv, verify_tailored_cv
from job_hunter.taxonomy import detect_tech
from job_hunter.truth import validate_cover_letter

TOP_ROLES = 2
TOP_BULLETS = 2
MAX_KEY_SKILLS = 12
LETTER_WORDS = (90, 380)
BOILERPLATE = (
    "i am writing to express", "to whom it may concern", "dear sir or madam", "team player",
    "hard-working", "hardworking", "go-getter", "think outside the box", "synergy", "self-starter",
    "passionate about", "perfect fit", "dream job", "detail-oriented", "results-driven",
    "fast-paced environment", "i believe i would be a great",
)
REVIEWER_VERSION = "review:v1"


def job_requirements(job: dict[str, Any]) -> list[str]:
    """Technologies the posting names (title, description and requirement lines)."""
    requirements = job.get("requirements") or []
    text = " ".join(
        [str(job.get("title") or ""), str(job.get("description") or "")]
        + [str(item) for item in (requirements if isinstance(requirements, list) else [requirements])]
    )
    return sorted(detect_tech(text), key=str.casefold)


def _top_text(cv: TailoredCV) -> str:
    bullets = [bullet for role in cv.experience[:TOP_ROLES] for bullet in role.get("bullets", [])[:TOP_BULLETS]]
    return " ".join([cv.summary, *bullets])


def cv_coverage(cv: TailoredCV, job: dict[str, Any]) -> dict[str, Any]:
    """Where each required technology shows up in the CV.

    ``prominent``: in the key skills line, the summary or the top bullets; ``buried``: only
    further down; ``gaps``: nowhere in the CV.
    """
    required = job_requirements(job)
    key = detect_tech(" ".join(cv.key_skills))
    top = detect_tech(_top_text(cv))
    evidence_top = top - key  # shown by a sentence, not only listed
    whole = detect_tech(cv.to_markdown())
    prominent = [term for term in required if term in key or term in top]
    buried = [term for term in required if term in whole and term not in prominent]
    gaps = [term for term in required if term not in whole]
    listed_only = [term for term in prominent if term not in evidence_top and term in key]
    return {
        "required": required,
        "prominent": prominent,
        "buried": buried,
        "gaps": gaps,
        "listed_without_top_evidence": listed_only,
        "coverage": round(len(prominent) / len(required), 2) if required else 1.0,
    }


def revise_for_coverage(cv: TailoredCV, profile: dict[str, Any], job: dict[str, Any]) -> tuple[TailoredCV, list[str]]:
    """Move existing evidence for buried technologies up. Returns (cv, notes); the input CV is
    returned unchanged when nothing is buried or the revision would fail the truth check."""
    coverage = cv_coverage(cv, job)
    wanted = set(coverage["buried"]) | set(coverage["listed_without_top_evidence"])
    if not wanted:
        return cv, []
    revised = copy.deepcopy(cv)
    notes: list[str] = []
    required = set(coverage["required"])
    for role in revised.experience[:TOP_ROLES]:
        bullets = list(role.get("bullets", []))
        if len(bullets) <= TOP_BULLETS:
            continue
        shown = detect_tech(" ".join(bullets[:TOP_BULLETS]))

        def gain(bullet: str, shown: set[str] = shown) -> int:
            return len((detect_tech(bullet) & wanted) - shown)

        best = sorted(range(len(bullets)), key=lambda index: (-gain(bullets[index]), index))
        movers = [index for index in best if index >= TOP_BULLETS and gain(bullets[index]) > 0][:1]
        for index in movers:
            # Swap in for the top bullet that shows the fewest required technologies.
            weakest = min(range(TOP_BULLETS), key=lambda slot: (len(detect_tech(bullets[slot]) & required), -slot))
            if len(detect_tech(bullets[weakest]) & required) >= len(detect_tech(bullets[index]) & required):
                continue
            moved = bullets.pop(index)
            bullets.insert(weakest, moved)
            notes.append(f"Moved a {role.get('title') or 'role'} bullet showing "
                         f"{', '.join(sorted(detect_tech(moved) & wanted))} into the top bullets.")
        role["bullets"] = bullets
    still = set(cv_coverage(revised, job)["buried"])
    cv_skills = [item for _, items in revised.skill_groups for item in items]
    promote = [skill for skill in cv_skills if detect_tech(skill) & still and skill not in revised.key_skills]
    if promote:
        revised.key_skills = (promote + revised.key_skills)[:MAX_KEY_SKILLS]
        notes.append("Added existing CV skills to the key skills line: " + ", ".join(promote) + ".")
    if not notes:
        return cv, []
    revised.changes = {
        **revised.changes,
        "operations": [*revised.changes.get("operations", []), *(f"Reviewer: {note}" for note in notes)],
        "key_skills": revised.key_skills,
        "reviewer": REVIEWER_VERSION,
    }
    if not verify_tailored_cv(revised, profile)["passed"]:
        return cv, ["The reviewer's revision failed the truth check; the tailor's version was kept."]
    return revised, notes


def build_tailored_cv(
    profile: dict[str, Any], job: dict[str, Any], match_details: dict[str, Any] | None = None
) -> tuple[TailoredCV, list[str]]:
    """The tailor's CV after the reviewer's revision: what is written to disk."""
    return revise_for_coverage(tailor_cv(profile, job, match_details), profile, job)


def reviewed_content_sha256(profile: dict[str, Any], job: dict[str, Any]) -> str:
    cv, _notes = build_tailored_cv(profile, job)
    return hashlib.sha256(cv.to_markdown().encode("utf-8")).hexdigest()


def review_cover_letter(
    text: str, job: dict[str, Any], profile: dict[str, Any], research: dict[str, Any] | None = None,
    hook: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Issues block (missing company or role, unsupported claims); warnings are for the owner."""
    issues: list[str] = []
    warnings: list[str] = []
    folded = " ".join((text or "").split()).casefold()
    company = " ".join(str(job.get("company") or "").split())
    title = " ".join(str(job.get("title") or "").split())
    if company and company.casefold() not in folded:
        issues.append("The letter does not name the company.")
    if title and title.casefold() not in folded:
        issues.append("The letter does not name the role.")
    issues += [f"Unsupported claim: {item}" for item in
               validate_cover_letter(text or "", profile=profile, job=job, research=research)]
    words = len(re.findall(r"\b\w+\b", text or ""))
    if words < LETTER_WORDS[0]:
        warnings.append(f"The letter is short ({words} words).")
    elif words > LETTER_WORDS[1]:
        warnings.append(f"The letter is long ({words} words); hiring managers skim.")
    if not hook:
        warnings.append("No verified company quote: the letter reads as generic.")
    required = set(job_requirements(job))
    shown = detect_tech(text or "") & required
    if required and not shown:
        warnings.append("The letter shows no CV evidence for the technologies the posting names.")
    phrases = [phrase for phrase in BOILERPLATE if phrase in folded]
    if phrases:
        warnings.append("Boilerplate phrases: " + ", ".join(phrases) + ".")
    return {"issues": issues, "warnings": warnings, "words": words, "technologies_shown": sorted(shown)}


def review_application(
    *,
    cv: TailoredCV,
    profile: dict[str, Any],
    job: dict[str, Any],
    cover_letter: str = "",
    research: dict[str, Any] | None = None,
    hook: dict[str, Any] | None = None,
    ats_readability: dict[str, Any] | None = None,
    revision_notes: list[str] | None = None,
) -> dict[str, Any]:
    """The reviewer's verdict: ``pass``, ``pass_with_notes`` or ``hold`` (with reasons)."""
    truth = verify_tailored_cv(cv, profile)
    coverage = cv_coverage(cv, job)
    issues: list[str] = [f"CV: {item}" for item in truth["violations"]]
    notes: list[str] = []
    readability = dict(ats_readability or {})
    if readability.get("status") == "fail":
        issues += [f"ATS readability: {item}" for item in readability.get("problems") or []]
    elif readability.get("status") == "unavailable":
        notes.append("ATS readability was not checked (no PDF).")
    notes += [f"ATS readability: {item}" for item in readability.get("warnings") or []]
    if coverage["buried"]:
        notes.append("Shown only low in the CV: " + ", ".join(coverage["buried"]) + ".")
    if coverage["gaps"]:
        notes.append("Not in the CV (prepare an honest answer): " + ", ".join(coverage["gaps"]) + ".")
    if not cv.key_skills:
        notes.append("The key skills line is empty: the CV shows none of the posting's technologies up front.")
    letter: dict[str, Any] = {}
    if cover_letter:
        letter = review_cover_letter(cover_letter, job, profile, research, hook)
        issues += [f"Cover letter: {item}" for item in letter["issues"]]
        notes += [f"Cover letter: {item}" for item in letter["warnings"]]
    verdict = "hold" if issues else ("pass_with_notes" if notes else "pass")
    return {
        "reviewer": REVIEWER_VERSION,
        "verdict": verdict,
        "issues": issues,
        "notes": notes,
        "coverage": coverage,
        "revisions": list(revision_notes or []),
        "cover_letter": letter,
        "cv_sha256": truth["rendered_sha256"],
        "cover_letter_sha256": hashlib.sha256((cover_letter or "").encode("utf-8")).hexdigest() if cover_letter else "",
    }
