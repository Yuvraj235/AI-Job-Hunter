"""Transparent, deterministic CV-to-job match scoring (version 2).

The score measures *fit* only. India eligibility is a separate hard gate and is no
longer part of the score, so a high score can never compensate for an eligibility
failure. Disqualifiers cap the score below the preparation threshold.
"""

from __future__ import annotations

import re
from typing import Any

from job_hunter.policy import is_confirmed_eligible
from job_hunter.taxonomy import (
    CLEARANCE_RE,
    PHD_REQUIRED_RE,
    candidate_tech,
    candidate_years,
    detect_tech,
    non_english_language_requirement,
    required_years,
    role_relevance,
    seniority_of,
    split_requirements,
)

SCORING_VERSION = 2
WEIGHTS = {
    "role_relevance": 20,
    "technical_skills": 35,
    "experience_and_seniority": 20,
    "domain_and_projects": 10,
    "education": 5,
    "work_arrangement": 5,
    "startup_preference": 5,
}
DISQUALIFIER_CAP = 60
CORE_LANGUAGES = {"Ruby", "Rust", "Java", "Scala", "Kotlin", "Swift", "PHP", "Elixir", "C#", "Go", "C++", "JavaScript", "TypeScript"}
NON_TARGET_CAP = 30
BANDS = ((85, "excellent"), (75, "strong"), (70, "review_carefully"), (0, "below_threshold"))
DOMAINS = {
    "healthcare/medical AI": r"\b(?:health ?care|medical|clinical|hospital|patient|radiology|biomedical)\b",
    "LLM / RAG": r"\b(?:llms?|large language models?|rag|retrieval[- ]augmented|vector (?:db|database|search))\b",
    "AI agents": r"\b(?:ai agents?|agentic|multi[- ]agent|autonomous agents?|tool use)\b",
    "computer vision": r"\b(?:computer vision|object detection|image|video|yolo|opencv|segmentation)\b",
    "NLP / OCR": r"\b(?:nlp|natural language|ocr|named entity|ner|text classification|speech)\b",
    "AI evaluation / QA": r"\b(?:evaluation|evals?|benchmark|test automation|quality assurance|qa|red[- ]team)\b",
    "MLOps / deployment": r"\b(?:mlops|deploy(?:ment|ing)?|serving|inference|pipelines?|kubernetes|docker)\b",
    "legal tech": r"\b(?:legal|law|contracts?|compliance)\b",
}


def _has_phrase(haystack: str, phrase: str) -> bool:
    pattern = rf"(?<![a-z0-9]){re.escape(phrase.casefold())}(?![a-z0-9])"
    return bool(re.search(pattern, haystack.casefold()))


def _candidate_domains(profile: dict[str, Any]) -> set[str]:
    text = " ".join(
        [str(profile.get("summary") or "")]
        + [str(item) for item in profile.get("projects") or []]
        + [str(b) for e in profile.get("experience") or [] for b in e.get("bullets", [])]
        + [str(item) for item in profile.get("publications") or []]
    )
    return {name for name, pattern in DOMAINS.items() if re.search(pattern, text, re.I)}


def band_for(score: int) -> str:
    return next(label for threshold, label in BANDS if score >= threshold)


def calculate_score(
    job: dict[str, Any], profile: dict[str, Any], *, english_only: bool = True
) -> tuple[int, dict[str, Any], dict[str, Any]]:
    title = str(job.get("title") or "")
    description = str(job.get("description") or "")
    text = f"{title}\n{description}"
    disqualifiers: list[str] = []

    # Role relevance -------------------------------------------------------
    relevance = role_relevance(title, description)
    role_points = {"target": 20.0, "adjacent": 12.0}.get(relevance["tier"], 0.0)

    # Technical skills -----------------------------------------------------
    cand = candidate_tech(profile)
    raw_skills = [str(skill) for skill in profile.get("skills") or []]
    required_text, preferred_text = split_requirements(text)
    required = detect_tech(required_text)
    preferred = detect_tech(preferred_text) - required
    matched_required = sorted(required & cand, key=str.casefold)
    matched_preferred = sorted(preferred & cand, key=str.casefold)
    missing_required = sorted(required - cand, key=str.casefold)
    missing_preferred = sorted(preferred - cand, key=str.casefold)
    if required or preferred:
        required_cov = len(matched_required) / len(required) if required else 1.0
        preferred_cov = len(matched_preferred) / len(preferred) if preferred else required_cov
        technical_points = round(WEIGHTS["technical_skills"] * (0.8 * required_cov + 0.2 * preferred_cov), 2)
        technical_reason = (
            f"{len(matched_required)}/{len(required)} required and "
            f"{len(matched_preferred)}/{len(preferred)} preferred technologies are evidenced in the CV."
        )
    elif description.strip():
        technical_points = 12.0
        technical_reason = "No recognisable technology requirements in the posting; neutral credit."
    else:
        technical_points = 6.0
        technical_reason = "The listing has no description; minimal credit."
    # Legacy explicit-skill matches (kept for the dashboard and older exports).
    matched_skill_names = sorted(
        {skill for skill in raw_skills if _has_phrase(text, skill)}, key=str.casefold
    )

    # Experience and seniority --------------------------------------------
    cand_years = candidate_years(profile)
    cand_years_value = cand_years if cand_years is not None else 0.0
    req_years = required_years(text)
    level = seniority_of(title, description)
    title_points = {
        "intern": 16.0,
        "junior": 20.0,
        "mid": 16.0,
        "unknown": 15.0,
        "senior": 6.0,
        "lead": 3.0,
        "staff": 1.0,
        "principal": 0.0,
        "director": 0.0,
    }[level]
    if req_years is None:
        years_points = title_points
        experience_reason = f"Title seniority '{level}'; no explicit years requirement."
    else:
        gap = req_years - cand_years_value
        years_points = 20.0 if gap <= 0 else 12.0 if gap <= 1 else 5.0 if gap <= 2 else 0.0
        experience_reason = (
            f"CV states {cand_years_value:g} years; posting asks for {req_years}+ years; "
            f"title seniority '{level}'."
        )
        years_points = min(years_points, title_points) if level not in {"unknown", "mid"} else years_points
    experience_points = years_points
    if level in {"staff", "principal", "director", "lead"}:
        disqualifiers.append(f"{level.capitalize()}-level role (target is entry/junior/early-career).")
    elif level == "senior" and (req_years is None or req_years - cand_years_value > 1):
        disqualifiers.append(
            "Senior-level title without a flexible (≤3 years) experience requirement; "
            f"the CV states {cand_years_value:g} years."
        )
    if req_years is not None and req_years - cand_years_value >= 3:
        disqualifiers.append(f"Requires {req_years}+ years; the CV states {cand_years_value:g}.")

    # Domain and projects --------------------------------------------------
    cand_domains = _candidate_domains(profile)
    job_domains = {name for name, pattern in DOMAINS.items() if re.search(pattern, text, re.I)}
    domain_matches = sorted(cand_domains & job_domains)
    domain_points = float(min(WEIGHTS["domain_and_projects"], 4 * len(domain_matches)))

    # Education ------------------------------------------------------------
    if PHD_REQUIRED_RE.search(text):
        education_points = 0.0
        education_reason = "A PhD is required; the CV lists an M.Tech."
        disqualifiers.append("PhD required.")
    else:
        education_points = float(WEIGHTS["education"])
        education_reason = "Degree requirements (if any) are met by the CV's M.Tech/B.Tech."

    # Work arrangement -----------------------------------------------------
    remote_type = str(job.get("remote_type") or "unknown").casefold()
    arrangement = str((job.get("eligibility_details") or {}).get("work_arrangement") or "")
    if "remote" in remote_type or arrangement == "remote" or remote_type == "worldwide":
        arrangement_points = 5.0
    elif remote_type == "unknown" and arrangement in {"", "unknown"}:
        arrangement_points = 2.0
    else:
        arrangement_points = 0.0

    # Startup preference ---------------------------------------------------
    company_size = job.get("company_size")
    is_startup = job.get("is_startup")
    if is_startup is True or (company_size is not None and 1 <= int(company_size) <= 200):
        startup_points = 5.0
    elif is_startup is False or (company_size is not None and int(company_size) > 200):
        startup_points = 1.0
    else:
        startup_points = 2.0

    # Other disqualifiers ----------------------------------------------------
    if CLEARANCE_RE.search(text):
        disqualifiers.append("Security clearance or citizenship requirement.")
    language = non_english_language_requirement(text)
    if language and english_only:
        disqualifiers.append(f"Requires {language} language proficiency.")
    if relevance["tier"] in {"non_target", "unrelated"}:
        disqualifiers.append("Not an AI/ML target role.")
    missing_languages = sorted(set(missing_required) & CORE_LANGUAGES)
    if relevance["tier"] == "adjacent" and missing_languages:
        disqualifiers.append(
            "Adjacent (non-AI) role requires " + ", ".join(missing_languages) + ", which the CV does not list."
        )

    earned = {
        "role_relevance": role_points,
        "technical_skills": technical_points,
        "experience_and_seniority": experience_points,
        "domain_and_projects": domain_points,
        "education": education_points,
        "work_arrangement": arrangement_points,
        "startup_preference": startup_points,
    }
    raw_total = round(sum(earned.values()))
    total = max(0, min(raw_total, 100))
    if disqualifiers:
        total = min(total, DISQUALIFIER_CAP)
    if relevance["tier"] in {"non_target", "unrelated"}:
        total = min(total, NON_TARGET_CAP)
    breakdown: dict[str, Any] = {
        "version": SCORING_VERSION,
        "weights": WEIGHTS,
        "earned": earned,
        "maximum": sum(WEIGHTS.values()),
        "raw_total": raw_total,
        "capped_by_disqualifier": bool(disqualifiers) and raw_total > DISQUALIFIER_CAP,
    }
    eligible = is_confirmed_eligible(str(job.get("eligibility_status") or ""))
    band = band_for(total)
    explanation = (
        f"{band.replace('_', ' ').capitalize()} ({total}/100). {relevance['reason']} {technical_reason} "
        f"{experience_reason}"
        + (f" Domain overlap: {', '.join(domain_matches)}." if domain_matches else "")
        + (f" Missing required: {', '.join(missing_required[:8])}." if missing_required else "")
        + (f" Disqualifiers: {'; '.join(disqualifiers)}" if disqualifiers else "")
        + ("" if eligible else " India eligibility is not confirmed, so the job cannot be prepared regardless of score.")
    )
    details = {
        "scoring_version": SCORING_VERSION,
        "band": band,
        "explanation": explanation.strip(),
        "matched_skills": sorted(set(matched_required) | set(matched_preferred) | set(matched_skill_names), key=str.casefold),
        "matched_required": matched_required,
        "matched_preferred": matched_preferred,
        "missing_required": missing_required,
        "missing_preferred": missing_preferred,
        "candidate_skill_count": len(raw_skills),
        "role_relevance": relevance,
        "role_terms_found": [relevance["tier"]],
        "seniority": level,
        "required_years": req_years,
        "candidate_years": cand_years,
        "experience_reason": experience_reason,
        "technical_reason": technical_reason,
        "education_reason": education_reason,
        "domain_matches": domain_matches,
        "language_requirement": language,
        "disqualifiers": disqualifiers,
        "hard_eligible": eligible,
    }
    return total, breakdown, details
