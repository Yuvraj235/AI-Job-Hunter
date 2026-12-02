from __future__ import annotations

import re
from typing import Any

WEIGHTS = {
    "technical_skill_match": 35,
    "experience_and_seniority": 15,
    "india_eligibility": 25,
    "remote_compatibility": 10,
    "role_relevance": 10,
    "startup_preference": 5,
}

ROLE_TERMS = (
    "artificial intelligence",
    "machine learning",
    "ai engineer",
    "ml engineer",
    "llm",
    "language model",
    "rag",
    "agentic",
    "ai agent",
    "data scientist",
    "computer vision",
    "clinical nlp",
    "mlops",
    "ai quality",
    "llm evaluation",
    "ai evaluation",
    "test automation",
    "quality engineer",
)
SENIOR_TERMS = (
    "staff engineer",
    "principal engineer",
    "director",
    "head of",
    "10+ years",
    "8+ years",
    "7+ years",
    "6+ years",
    "5+ years",
)


def _has_phrase(haystack: str, phrase: str) -> bool:
    pattern = rf"(?<![a-z0-9]){re.escape(phrase.casefold())}(?![a-z0-9])"
    return bool(re.search(pattern, haystack.casefold()))


def calculate_score(
    job: dict[str, Any], profile: dict[str, Any]
) -> tuple[int, dict[str, Any], dict[str, Any]]:
    text = f"{job.get('title', '')}\n{job.get('description', '')}".casefold()
    raw_skills = profile.get("skills") or []
    matched = sorted(
        {str(skill) for skill in raw_skills if _has_phrase(text, str(skill))}, key=str.casefold
    )
    relevant_skill_count = max(1, min(len(raw_skills), 12))
    technical_points = round(
        WEIGHTS["technical_skill_match"] * min(len(matched) / relevant_skill_count, 1.0), 2
    )

    years_required = [
        int(item) for item in re.findall(r"(?:at least|minimum of|\b)([1-9])\+?\s+years?", text)
    ]
    seniority_penalty = any(term in text for term in SENIOR_TERMS)
    if seniority_penalty:
        experience_points = 0.0
        experience_reason = (
            "Role explicitly requests substantially more experience or senior leadership."
        )
    elif years_required:
        max_required = max(years_required)
        experience_points = round(
            WEIGHTS["experience_and_seniority"] * max(0.0, min(2.0 / max_required, 1.0)), 2
        )
        experience_reason = f"CV states 2 years; role mentions {max_required}+ years."
    elif any(term in text for term in ("intern", "internship", "graduate trainee")):
        experience_points = 8.0
        experience_reason = "Internship/graduate level role; candidate has professional experience."
    else:
        experience_points = 12.0
        experience_reason = (
            "No explicit years requirement; resume states 2 years of AI engineering experience."
        )

    eligible_status = str(job.get("eligibility_status") or "")
    india_points = float(
        WEIGHTS["india_eligibility"] if eligible_status.startswith("CONFIRMED_") else 0
    )
    remote_type = str(job.get("remote_type") or "unknown").casefold()
    if remote_type in {"remote", "fully remote", "worldwide", "remote - worldwide"}:
        remote_points = float(WEIGHTS["remote_compatibility"])
    elif "remote" in remote_type:
        remote_points = 7.0
    elif remote_type == "unknown":
        remote_points = 2.0
    else:
        remote_points = 0.0

    role_hits = [term for term in ROLE_TERMS if term in text]
    role_points = float(WEIGHTS["role_relevance"] if role_hits else 0)

    company_size = job.get("company_size")
    is_startup = job.get("is_startup")
    if is_startup is True or (company_size is not None and 1 <= int(company_size) <= 200):
        startup_points = float(WEIGHTS["startup_preference"])
    elif is_startup is False or (company_size is not None and int(company_size) > 200):
        startup_points = 0.0
    else:
        startup_points = 2.0

    breakdown: dict[str, Any] = {
        "weights": WEIGHTS,
        "earned": {
            "technical_skill_match": technical_points,
            "experience_and_seniority": experience_points,
            "india_eligibility": india_points,
            "remote_compatibility": remote_points,
            "role_relevance": role_points,
            "startup_preference": startup_points,
        },
        "maximum": sum(WEIGHTS.values()),
    }
    total = round(sum(breakdown["earned"].values()))
    details = {
        "matched_skills": matched,
        "candidate_skill_count": len(raw_skills),
        "role_terms_found": role_hits,
        "experience_reason": experience_reason,
        "hard_eligible": eligible_status.startswith("CONFIRMED_"),
    }
    return max(0, min(total, 100)), breakdown, details
