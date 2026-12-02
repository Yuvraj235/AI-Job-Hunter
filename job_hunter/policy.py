from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from job_hunter.schemas import EligibilityStatus

INDIA_TERMS = (
    "based in india",
    "located in india",
    "work from india",
    "remote from india",
    "remote in india",
    "employment in india",
    "employees in india",
    "india-based",
    "india based",
    "india residents",
    "residents of india",
    "candidates in india",
    "applicants in india",
    "hiring in india",
    "open to india",
    "eligible in india",
    "india is supported",
)
GLOBAL_TERMS = (
    "work from anywhere",
    "anywhere in the world",
    "remote worldwide",
    "worldwide remote",
    "remote anywhere",
    "global remote role",
    "distributed team hiring worldwide",
)
CONTRACT_TERMS = (
    "independent contractor",
    "international contractor",
    "contractor worldwide",
    "global contractor",
)
EOR_TERMS = ("employer of record", "eor")
RELOCATION_TERMS = (
    "must relocate",
    "relocation required",
    "relocate to",
    "relocation assistance required",
)
COUNTRY_ONLY_TERMS = (
    "us only",
    "usa only",
    "united states only",
    "canada only",
    "uk only",
    "united kingdom only",
    "must be based in the us",
    "must be based in the united states",
    "must reside in the us",
    "must reside in the united states",
    "must be located in the us",
    "must be located in the united states",
    "remote within the us",
    "remote within the united states",
    "remote within europe",
    "europe only",
    "must be based in canada",
    "must be based in the uk",
    "must be based in germany",
)


def is_confirmed_eligible(status: str) -> bool:
    return status in {
        EligibilityStatus.CONFIRMED_REMOTE_INDIA.value,
        EligibilityStatus.CONFIRMED_INTERNATIONAL_CONTRACTOR.value,
        EligibilityStatus.CONFIRMED_INDIA_EOR.value,
    }


def classify_india_eligibility(
    job: dict[str, Any], company_evidence: list[dict[str, str]] | None = None
) -> dict[str, Any]:
    title = str(job.get("title") or "")
    description = str(job.get("description") or "")
    location = str(job.get("location") or "")
    remote_type = str(job.get("remote_type") or "unknown").casefold()
    posting_text = f"{title}\n{description}".casefold()
    location_text = location.casefold()
    text = f"{posting_text}\n{location_text}"
    evidence: list[dict[str, str]] = []
    source_url = str(job.get("source_url") or "")

    for phrase in RELOCATION_TERMS:
        if phrase in text:
            evidence.append(
                {"url": source_url, "claim": f"Posting states: {phrase}.", "source": "job_posting"}
            )
            return {
                "status": EligibilityStatus.REJECTED_RELOCATION.value,
                "reason": "The posting requires overseas relocation.",
                "evidence": evidence,
            }

    if any(phrase in text for phrase in COUNTRY_ONLY_TERMS):
        phrase = next(phrase for phrase in COUNTRY_ONLY_TERMS if phrase in text)
        evidence.append(
            {
                "url": source_url,
                "claim": f"Country restriction found: {phrase}.",
                "source": "job_posting",
            }
        )
        return {
            "status": EligibilityStatus.REJECTED_COUNTRY_RESTRICTION.value,
            "reason": "The posting explicitly limits eligibility to a country or region that excludes India.",
            "evidence": evidence,
        }

    india_mentioned = any(term in posting_text for term in INDIA_TERMS) or bool(
        re.search(r"\bindia\b", location_text)
    )
    global_mentioned = any(term in text for term in GLOBAL_TERMS)
    contractor_mentioned = any(term in text for term in CONTRACT_TERMS)
    eor_mentioned = any(term in text for term in EOR_TERMS)
    if company_evidence:
        for item in company_evidence:
            source = str(item.get("source", ""))
            if source not in {"company_website_job_eligibility", "employer_careers_page"}:
                continue
            claim = str(item.get("claim", "")).casefold()
            if any(term in claim for term in INDIA_TERMS):
                india_mentioned = True
                evidence.append(item)
            if any(term in claim for term in GLOBAL_TERMS):
                global_mentioned = True
                evidence.append(item)
            if any(term in claim for term in CONTRACT_TERMS):
                contractor_mentioned = True
                evidence.append(item)
            if any(term in claim for term in EOR_TERMS):
                eor_mentioned = True
                evidence.append(item)

    if india_mentioned or global_mentioned:
        proof = (
            "Posting or official company evidence explicitly includes India."
            if india_mentioned
            else "Posting or official company evidence explicitly permits work from anywhere worldwide."
        )
        if eor_mentioned and india_mentioned:
            status = EligibilityStatus.CONFIRMED_INDIA_EOR.value
        elif contractor_mentioned:
            status = EligibilityStatus.CONFIRMED_INTERNATIONAL_CONTRACTOR.value
        elif (
            remote_type in {"remote", "fully remote", "remote - worldwide", "worldwide"}
            or global_mentioned
        ):
            status = EligibilityStatus.CONFIRMED_REMOTE_INDIA.value
        else:
            return {
                "status": EligibilityStatus.UNKNOWN_REQUIRES_INVESTIGATION.value,
                "reason": "India is mentioned, but the work arrangement is not confirmed as remote, contractor, or India EOR.",
                "evidence": evidence,
            }
        evidence.append({"url": source_url, "claim": proof, "source": "job_posting"})
        return {"status": status, "reason": proof, "evidence": evidence}

    # A country-specific remote label is not enough to infer eligibility.
    overseas = bool(
        re.search(
            r"\b(usa?|united states|canada|uk|united kingdom|europe|germany|france|singapore|australia)\b",
            location.casefold(),
        )
    )
    if overseas and remote_type in {"on-site", "onsite", "office", "hybrid"}:
        evidence.append(
            {
                "url": source_url,
                "claim": f"Overseas office/hybrid location: {location}.",
                "source": "job_posting",
            }
        )
        return {
            "status": EligibilityStatus.REJECTED_RELOCATION.value,
            "reason": "The role is office-based or hybrid outside India.",
            "evidence": evidence,
        }

    if overseas and remote_type == "remote":
        evidence.append(
            {
                "url": source_url,
                "claim": f"Remote geography is limited/unclear: {location}.",
                "source": "job_posting",
            }
        )
        return {
            "status": EligibilityStatus.UNKNOWN_REQUIRES_INVESTIGATION.value,
            "reason": "The role is remote but its country eligibility does not confirm India.",
            "evidence": evidence,
        }

    reason = (
        "No explicit India, worldwide, contractor, or India EOR eligibility evidence was found."
    )
    return {
        "status": EligibilityStatus.UNKNOWN_REQUIRES_INVESTIGATION.value,
        "reason": reason,
        "evidence": evidence,
    }


def is_forbidden_application_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").casefold().rstrip(".")
    except ValueError:
        return False
    labels = set(host.split("."))
    return "linkedin" in labels or any(label.startswith("indeed") for label in labels)


def evaluate_application_gates(
    job: dict[str, Any], controls: dict[str, bool], min_score: int
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if controls.get("emergency_stop", False):
        reasons.append("Emergency stop is active.")
    if not is_confirmed_eligible(str(job.get("eligibility_status", ""))):
        reasons.append("India work eligibility is not explicitly confirmed.")
    if job.get("quality_status") != "pass":
        reasons.append("Quality assurance has not passed.")
    if int(job.get("score", 0)) < min_score:
        reasons.append(f"Match score is below the configured minimum ({min_score}).")
    if is_forbidden_application_url(str(job.get("application_url") or job.get("source_url") or "")):
        reasons.append("LinkedIn and Indeed application automation is permanently blocked.")
    if not job.get("application_url"):
        reasons.append("There is no verified application URL.")
    return (not reasons, reasons)
