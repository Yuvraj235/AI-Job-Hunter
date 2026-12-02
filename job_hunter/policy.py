"""India employment-eligibility classification and application gates.

Rules (from the candidate brief):
* The candidate stays in India. Relocation and overseas office/hybrid roles are ineligible.
* "Remote" alone never implies India eligibility; explicit evidence is required.
* Every decision carries a quotation, the source URL, a confidence and a verification date.
* Unknown never enters the automatic application queue.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from job_hunter.schemas import ELIGIBLE_STATUSES, EligibilityStatus, normalize_eligibility

E = EligibilityStatus

INDIA_TERMS = (
    "based in india",
    "located in india",
    "work from india",
    "remote from india",
    "remote in india",
    "remote (india)",
    "remote - india",
    "remote, india",
    "employment in india",
    "employees in india",
    "india-based",
    "india based",
    "india residents",
    "residents of india",
    "candidates in india",
    "candidates from india",
    "applicants in india",
    "applicants from india",
    "hiring in india",
    "open to india",
    "eligible in india",
    "india is supported",
    "including india",
)
GLOBAL_TERMS = (
    "work from anywhere in the world",
    "anywhere in the world",
    "remote worldwide",
    "worldwide remote",
    "remote - worldwide",
    "remote (worldwide)",
    "remote anywhere",
    "global remote role",
    "fully remote, worldwide",
    "hire anywhere in the world",
    "distributed team hiring worldwide",
    "open to candidates worldwide",
    "candidates from any country",
    "location: worldwide",
    "work from anywhere",
)
# "Work from anywhere" used as an employee perk of an office/hybrid job is not eligibility.
PERK_ANYWHERE_RE = re.compile(
    r"work(?:ing)? from anywhere(?:\s+(?:for|up to|about|around|over))*\s*"
    r"(?:\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|a few|several)\s*"
    r"(?:weeks?|days?|months?)|"
    r"(?:\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|a few|several)\s*"
    r"(?:weeks?|days?|months?)\s*(?:of\s*)?(?:work(?:ing)? from anywhere|workation)|"
    r"work from anywhere (?:weeks?|days?|program|programme|policy|budget|allowance)|workation",
    re.I,
)
CONTRACT_TERMS = (
    "independent contractor",
    "international contractor",
    "contractor worldwide",
    "global contractor",
    "contract basis",
    "b2b contract",
    "freelance contract",
    "as a contractor",
    "contractor role",
    "contract role",
    "contract position",
)
EOR_RE = re.compile(
    r"\b(?:employer of record|eor|via deel|through deel|deel|remote\.com|oyster hr|papaya global|"
    r"multiplier|rippling eor)\b",
    re.I,
)
RELOCATION_RE = re.compile(
    r"\b(?:must (?:be willing to )?relocate|relocation (?:is )?required|required to relocate|"
    r"relocate to|willing(?:ness)? to relocate (?:is required|required)|on-?site in (?!india)\w+ (?:is )?required|"
    r"visa sponsorship (?:and|&) relocation|relocation package (?:to|for)|we(?:'ll| will) relocate you)\b",
    re.I,
)
COUNTRIES = (
    r"the us|the usa|the u\.s\.|the united states|us|usa|u\.s\.|united states|canada|the uk|uk|"
    r"united kingdom|england|ireland|europe|the eu|eu|eea|germany|france|spain|netherlands|poland|"
    r"portugal|italy|sweden|switzerland|australia|new zealand|singapore|japan|south korea|korea|"
    r"taiwan|china|uae|united arab emirates|israel|brazil|mexico|latam|latin america|"
    r"north america|the americas|emea|cet|est|pst"
)
AUTHORIZATION_RE = re.compile(
    rf"\b(?:must|should|need to|required to|you(?:'re| are)?)\s+(?:be\s+)?(?:legally\s+)?"
    rf"(?:authori[sz]ed|eligible|permitted|able)\s+to\s+work\s+(?:in|within|for)\s+({COUNTRIES})\b|"
    rf"\b(?:right|authori[sz]ation|eligibility) to work in ({COUNTRIES})\b|"
    rf"\bwork authori[sz]ation (?:in|for) ({COUNTRIES})\b",
    re.I,
)
COUNTRY_ONLY_RE = re.compile(
    rf"\b(?:({COUNTRIES})[- ](?:only|based only|residents only|citizens only)|"
    rf"(?:only|exclusively) (?:open|available|hiring) (?:to|for|in) (?:candidates |applicants |residents |people )?"
    rf"(?:(?:based|located|living|residing) )?(?:in|of|from) ({COUNTRIES})|"
    rf"must (?:be )?(?:currently )?(?:based|located|living|reside|residing|live) (?:in|within) ({COUNTRIES})|"
    rf"(?:remote|work) (?:within|in) ({COUNTRIES}) only|remote within ({COUNTRIES})|"
    rf"({COUNTRIES})[- ]based (?:candidates|applicants|employees|role|position)|"
    rf"(?:candidates|applicants) (?:must|need to) (?:be )?(?:based|located|residing) in ({COUNTRIES}))\b",
    re.I,
)
SPONSORSHIP_RE = re.compile(
    r"\b(?:(?:unable|not able|cannot|can't|do not|don't|won't|will not)\s+(?:to\s+)?(?:offer|provide|sponsor)"
    r"[^.]{0,30}(?:visa|sponsorship|work permit)|no (?:visa )?sponsorship|sponsorship (?:is )?not available)\b",
    re.I,
)
INDIA_LOCATION_RE = re.compile(
    r"\b(?:india|bengaluru|bangalore|mumbai|new delhi|delhi|noida|gurgaon|gurugram|hyderabad|pune|"
    r"chennai|kolkata|ahmedabad|jaipur|kochi|chandigarh|indore|ncr)\b",
    re.I,
)
OVERSEAS_LOCATION_RE = re.compile(
    r"\b(?:usa?|united states|canada|uk|united kingdom|england|london|europe|germany|berlin|munich|"
    r"france|paris|spain|madrid|barcelona|netherlands|amsterdam|ireland|dublin|singapore|australia|"
    r"sydney|melbourne|japan|tokyo|korea|seoul|taiwan|taipei|china|beijing|shanghai|uae|dubai|"
    r"abu dhabi|israel|tel aviv|switzerland|zurich|sweden|stockholm|poland|warsaw|portugal|lisbon|"
    r"new york|san francisco|seattle|austin|boston|toronto|vancouver|latam|brazil|mexico|emea|"
    r"hong kong|vietnam|thailand|malaysia|indonesia|philippines|kuala lumpur|jakarta|manila|"
    r"bangkok|hanoi|ho chi minh|pakistan|bangladesh|sri lanka|nepal|nigeria|kenya|egypt|"
    r"south africa|turkey|argentina|colombia|chile|peru|new zealand|norway|denmark|finland|"
    r"belgium|austria|czech|romania|hungary|greece|ukraine|estonia|latvia|lithuania|americas|"
    r"north america|south america|u\.s\.|eu)\b",
    re.I,
)
REGION_MAY_INCLUDE_INDIA_RE = re.compile(
    r"\b(?:apac|asia[- ]pacific|asia|south asia|ist\b|utc\s*\+\s*5:?30|gmt\s*\+\s*5:?30)\b", re.I
)
REMOTE_TYPES = {"remote", "fully remote", "remote - worldwide", "worldwide", "remote-first"}
INDIA_REGIONS = (
    "karnataka", "tamil nadu", "telangana", "maharashtra", "new delhi", "delhi", "uttar pradesh",
    "haryana", "gujarat", "kerala", "west bengal", "rajasthan", "punjab", "andhra pradesh",
    "bengaluru", "bangalore", "hyderabad", "pune", "mumbai", "chennai", "kolkata", "gurugram",
    "gurgaon", "noida", "ahmedabad",
)
ANYWHERE_IN_INDIA_RE = re.compile(r"\b(?:anywhere in india|pan[- ]india|across india|all of india|remote,? india)\b", re.I)
CANDIDATE_REGION_ALIASES = {
    "noida": {"noida", "uttar pradesh", "delhi ncr", "ncr"},
    "delhi": {"delhi", "new delhi", "delhi ncr", "ncr"},
}


def india_region_restriction(text: str, candidate_location: str) -> str:
    """Return a note when a remote-India role is limited to regions excluding the candidate."""
    if not candidate_location or ANYWHERE_IN_INDIA_RE.search(text or ""):
        return ""
    match = re.search(r"\bindia\b\s*(?:[-–:(]|only in|in the states? of)\s*([^.\n]{5,200})", text or "", re.I)
    if not match:
        return ""
    scope = match.group(1).casefold()
    regions = [region for region in INDIA_REGIONS if re.search(rf"(?<!new ){re.escape(region)}", scope)]
    if len(regions) < 1:
        return ""
    candidate = candidate_location.casefold()
    aliases = set()
    for key, names in CANDIDATE_REGION_ALIASES.items():
        if key in candidate:
            aliases |= names
    aliases |= {part.strip() for part in candidate.split(",") if part.strip() and part.strip() != "india"}
    if any(region in aliases for region in regions):
        return ""
    return (
        f"Remote in India but limited to: {', '.join(regions)}. Candidate location is {candidate_location}; "
        "confirm with the employer."
    )


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _sentences(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"(?<=[.!?])\s+|\n+|•", text or "") if part.strip()]


EMPLOYEE_PRESENCE_RE = re.compile(
    r"\b(?:our\s+|current\s+|existing\s+|remote\s+|distributed\s+|global\s+)*"
    r"(?:employees?|team\s+members?|staff|workforce|colleagues?)\b"
    r".{0,120}\b(?:(?:based|located|work(?:ing)?|employed)\s+)?in\s+india\b",
    re.I,
)
EMPLOYEE_HIRING_INDIA_RE = re.compile(
    r"\b(?:hire|hiring|recruit|recruiting|employ|employing)\b.{0,80}"
    r"\b(?:candidates?|applicants?|employees?|team\s+members?|"
    r"staff|people|professionals?|talent)\b"
    r".{0,80}\b(?:in|from)\s+india\b",
    re.I,
)


def _india_eligibility_term(text: str) -> str:
    """Find India wording that describes candidate eligibility, not only team location."""
    for sentence in _sentences(text):
        if EMPLOYEE_PRESENCE_RE.search(sentence) and not EMPLOYEE_HIRING_INDIA_RE.search(sentence):
            continue
        lower = sentence.casefold()
        term = next((item for item in INDIA_TERMS if item in lower), "")
        if term:
            return term
    return ""


def _quote(text: str, needle: str | re.Pattern[str]) -> str:
    """Return the sentence containing ``needle`` (trimmed to 300 chars)."""
    for sentence in _sentences(text):
        hit = needle.search(sentence) if isinstance(needle, re.Pattern) else needle in sentence.casefold()
        if hit:
            return sentence[:300]
    return ""


def _mentions_india(value: str) -> bool:
    return bool(re.search(r"\bindia\b", value or "", re.I))


def is_confirmed_eligible(status: str) -> bool:
    return normalize_eligibility(status) in ELIGIBLE_STATUSES


def _result(
    status: EligibilityStatus,
    reason: str,
    *,
    confidence: float,
    source_url: str,
    quote: str = "",
    evidence: list[dict[str, str]] | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    evidence = list(evidence or [])
    if quote or not evidence:
        evidence.append(
            {
                "url": source_url,
                "claim": reason,
                "quote": quote,
                "source": "job_posting",
            }
        )
    merged = {
        "work_arrangement": "unknown",
        "eligible_countries": [],
        "india_evidence": "",
        "contractor_available": None,
        "eor_available": None,
        "sponsorship_or_authorisation": "",
        "region_hint": "",
        "source_url": source_url,
        "evidence_quote": quote,
        "confidence": round(confidence, 2),
        "verified_at": _now_iso(),
        **(details or {}),
    }
    merged["confidence"] = round(confidence, 2)
    return {
        "status": status.value,
        "reason": reason,
        "evidence": evidence,
        "confidence": round(confidence, 2),
        "details": merged,
    }


def classify_india_eligibility(
    job: dict[str, Any],
    company_evidence: list[dict[str, str]] | None = None,
    *,
    relocation_enabled: bool = False,
    candidate_location: str = "",
) -> dict[str, Any]:
    title = str(job.get("title") or "")
    description = str(job.get("description") or "")
    location = str(job.get("location") or "")
    country = str(job.get("country") or "")
    remote_type = str(job.get("remote_type") or "unknown").casefold().strip()
    metadata = dict(job.get("metadata") or {})
    source_url = str(job.get("source_url") or "")
    posting = f"{title}\n{description}"
    posting_lower = posting.casefold()
    location_text = f"{location} {country}".strip()
    all_text = f"{posting}\n{location_text}"

    arrangement = (
        "remote"
        if remote_type in REMOTE_TYPES or "remote" in remote_type
        else "hybrid"
        if "hybrid" in remote_type
        else "onsite"
        if remote_type in {"on-site", "onsite", "office", "in office", "in-office"}
        else "unknown"
    )
    if arrangement == "unknown" and re.search(r"\bremote\b", location_text, re.I):
        arrangement = "remote"
    details: dict[str, Any] = {"work_arrangement": arrangement}
    contractor = any(term in posting_lower for term in CONTRACT_TERMS)
    eor = bool(EOR_RE.search(posting))
    details["contractor_available"] = True if contractor else None
    details["eor_available"] = True if eor else None
    sponsorship = SPONSORSHIP_RE.search(posting)
    if sponsorship:
        details["sponsorship_or_authorisation"] = _quote(posting, SPONSORSHIP_RE)

    # 1. Relocation (overseas move) is never accepted.
    relocation = RELOCATION_RE.search(all_text)
    if relocation and not _mentions_india(relocation.group(0)):
        quote = _quote(all_text, RELOCATION_RE)
        if relocation_enabled:
            return _result(
                E.UNKNOWN_REQUIRES_REVIEW,
                "Posting mentions relocation; RELOCATION_ENABLED is on, so it needs manual review.",
                confidence=0.4,
                source_url=source_url,
                quote=quote,
                details=details,
            )
        return _result(
            E.INELIGIBLE,
            "The posting requires relocation; the candidate remains in India.",
            confidence=0.9,
            source_url=source_url,
            quote=quote,
            details={**details, "sponsorship_or_authorisation": "relocation required"},
        )

    # 2. Work-authorisation or residency restrictions that exclude India.
    for pattern, label in ((AUTHORIZATION_RE, "work authorisation"), (COUNTRY_ONLY_RE, "country restriction")):
        match = pattern.search(all_text)
        if match:
            region = next((group for group in match.groups() if group), "")
            if region and not _mentions_india(region):
                quote = _quote(all_text, pattern)
                return _result(
                    E.INELIGIBLE,
                    f"The posting requires {label} in {region.strip()}, which excludes India-based candidates.",
                    confidence=0.9,
                    source_url=source_url,
                    quote=quote,
                    details={
                        **details,
                        "eligible_countries": [region.strip()],
                        "sponsorship_or_authorisation": quote,
                    },
                )

    # 3. Structured location restrictions supplied by the source (e.g. Himalayas).
    restrictions = metadata.get("location_restrictions")
    if isinstance(restrictions, list) and restrictions:
        names = [str(item) for item in restrictions]
        details["eligible_countries"] = names[:60]
        if not any(_mentions_india(item) for item in names):
            return _result(
                E.INELIGIBLE,
                "The source's structured location restrictions do not include India.",
                confidence=0.85,
                source_url=source_url,
                quote="Location restrictions: " + ", ".join(names[:12]),
                details=details,
            )

    india_in_location = bool(INDIA_LOCATION_RE.search(location_text))
    india_phrase = _india_eligibility_term(posting)
    perk_only = bool(PERK_ANYWHERE_RE.search(posting))
    global_phrase = next(
        (
            term
            for term in GLOBAL_TERMS
            if term in all_text.casefold() and not (term == "work from anywhere" and perk_only)
        ),
        "",
    )
    overseas_location = bool(OVERSEAS_LOCATION_RE.search(location_text)) and not india_in_location

    # 4. Overseas office or hybrid roles need relocation regardless of remote perks.
    if overseas_location and arrangement in {"hybrid", "onsite"}:
        return _result(
            E.INELIGIBLE,
            f"The role is {arrangement} outside India ({location_text.strip()}); it would require relocation.",
            confidence=0.85,
            source_url=source_url,
            quote=f"Location: {location_text.strip()}; arrangement: {arrangement}.",
            details=details,
        )

    restricted_india = isinstance(restrictions, list) and any(_mentions_india(item) for item in restrictions)

    # 5. Explicit India evidence in the posting or its structured location.
    if india_in_location or india_phrase or restricted_india:
        if india_phrase:
            quote = _quote(posting, india_phrase)
        elif restricted_india:
            quote = "Location restrictions include India."
        else:
            quote = f"Location: {location_text.strip()}"
        details["india_evidence"] = quote
        details["eligible_countries"] = details.get("eligible_countries") or ["India"]
        if eor:
            return _result(
                E.ELIGIBLE_EOR,
                "India is explicitly supported through an employer of record.",
                confidence=0.9,
                source_url=source_url,
                quote=quote or _quote(posting, EOR_RE),
                details=details,
            )
        if contractor and arrangement in {"remote", "unknown"}:
            return _result(
                E.ELIGIBLE_CONTRACTOR,
                "Remote contractor arrangement that explicitly includes India.",
                confidence=0.9,
                source_url=source_url,
                quote=quote,
                details=details,
            )
        if arrangement == "remote" or (arrangement == "unknown" and "remote" in posting_lower):
            region_note = india_region_restriction(f"{location_text}. {posting}", candidate_location)
            if region_note:
                return _result(
                    E.ELIGIBLE_CONFIRMED,
                    region_note,
                    confidence=0.7,
                    source_url=source_url,
                    quote=_quote(f"{location_text}. {posting}", re.compile(r"\bindia\b", re.I)) or quote,
                    details={**details, "work_arrangement": "remote", "india_region_restriction": region_note},
                )
            return _result(
                E.ELIGIBLE_CONFIRMED,
                "Remote role with explicit India eligibility.",
                confidence=0.95 if (india_in_location or restricted_india) else 0.9,
                source_url=source_url,
                quote=quote,
                details={**details, "work_arrangement": "remote"},
            )
        return _result(
            E.UNKNOWN_REQUIRES_REVIEW,
            "India is named, but the role is not confirmed as remote (it may be on-site or hybrid in India).",
            confidence=0.5,
            source_url=source_url,
            quote=quote,
            details=details,
        )

    # 6. Explicit worldwide remote wording (not when the listing names a foreign geography).
    if global_phrase and arrangement in {"remote", "unknown"} and not overseas_location:
        quote = _quote(all_text, global_phrase)
        details["eligible_countries"] = ["Worldwide"]
        if contractor:
            return _result(
                E.ELIGIBLE_CONTRACTOR,
                "Remote contractor role open worldwide.",
                confidence=0.85,
                source_url=source_url,
                quote=quote,
                details=details,
            )
        return _result(
            E.ELIGIBLE_CONFIRMED,
            "The posting explicitly permits remote work from anywhere in the world.",
            confidence=0.85,
            source_url=source_url,
            quote=quote,
            details={**details, "work_arrangement": "remote"},
        )

    # 7. Source metadata says "no restriction" (worldwide) without posting wording.
    if (
        metadata.get("eligibility_hint") == "worldwide_no_restriction"
        and arrangement in {"remote", "unknown"}
        and not overseas_location
    ):
        return _result(
            E.ELIGIBLE_CONFIRMED,
            "The source lists no location restriction (worldwide). Verify on the employer page before applying.",
            confidence=0.7,
            source_url=source_url,
            quote="Source location restrictions: none listed (worldwide).",
            details={**details, "eligible_countries": ["Worldwide (source metadata)"]},
        )

    # 8. Official company evidence collected by CompanyWebsiteIntelligenceAgent.
    company_hits: list[dict[str, str]] = []
    company_india = company_global = False
    for item in company_evidence or []:
        if str(item.get("source", "")) != "employer_careers_page":
            continue
        claim = str(item.get("claim", "")).casefold()
        india_term = _india_eligibility_term(claim)
        if india_term:
            company_india = True
            company_hits.append({**item, "quote": str(item.get("claim", ""))[:300]})
        elif any(term in claim for term in GLOBAL_TERMS) and not PERK_ANYWHERE_RE.search(claim):
            company_global = True
            company_hits.append({**item, "quote": str(item.get("claim", ""))[:300]})
    if (company_india or company_global) and arrangement in {"remote", "unknown"} and not overseas_location:
        status = E.ELIGIBLE_CONTRACTOR if contractor else E.ELIGIBLE_CONFIRMED
        return _result(
            status,
            "Official company careers evidence explicitly includes "
            + ("India." if company_india else "remote work from anywhere."),
            confidence=0.8 if company_india else 0.75,
            source_url=source_url,
            evidence=company_hits,
            details={
                **details,
                "india_evidence": company_hits[0].get("quote", "") if company_india else "",
                "eligible_countries": ["India"] if company_india else ["Worldwide (company site)"],
            },
        )

    # 9. Remote but geography restricted or unclear.
    region_hint = REGION_MAY_INCLUDE_INDIA_RE.search(all_text)
    if region_hint:
        details["region_hint"] = region_hint.group(0)
    if overseas_location and arrangement == "remote":
        return _result(
            E.UNKNOWN_REQUIRES_REVIEW,
            f"Remote, but the stated geography ({location_text.strip()}) does not confirm India.",
            confidence=0.3,
            source_url=source_url,
            quote=f"Location: {location_text.strip()}",
            details=details,
        )
    reason = "No explicit India, worldwide, contractor or India EOR eligibility evidence was found."
    if region_hint:
        reason += f" The posting mentions '{region_hint.group(0)}', which may include India — verify with the employer."
    return _result(
        E.UNKNOWN_REQUIRES_REVIEW,
        reason,
        confidence=0.4 if region_hint else 0.0,
        source_url=source_url,
        quote=_quote(all_text, REGION_MAY_INCLUDE_INDIA_RE) if region_hint else "",
        details=details,
    )


def is_forbidden_application_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").casefold().rstrip(".")
    except ValueError:
        return False
    labels = set(host.split("."))
    return "linkedin" in labels or any(label.startswith("indeed") for label in labels)


def evaluate_application_gates(
    job: dict[str, Any],
    controls: dict[str, bool],
    min_score: int,
    min_confidence: float = 0.8,
) -> tuple[bool, list[str]]:
    """Deterministic gate for preparing an application packet (never for sending)."""
    reasons: list[str] = []
    if controls.get("emergency_stop", False):
        reasons.append("Emergency stop is active.")
    if not is_confirmed_eligible(str(job.get("eligibility_status", ""))):
        reasons.append("India work eligibility is not explicitly confirmed.")
    elif "eligibility_confidence" in job and float(job.get("eligibility_confidence") or 0) < min_confidence:
        reasons.append(
            f"Eligibility confidence {float(job.get('eligibility_confidence') or 0):.2f} is below {min_confidence:.2f}; verify on the employer page."
        )
    if job.get("quality_status") != "pass":
        reasons.append("Quality assurance has not passed.")
    if int(job.get("score", 0)) < min_score:
        reasons.append(f"Match score is below the configured minimum ({min_score}).")
    if job.get("is_relevant") is False:
        reasons.append("The role is not an AI/ML target role.")
    disqualifiers = (job.get("match_details") or {}).get("disqualifiers") or []
    if disqualifiers:
        reasons.append("Disqualifier: " + "; ".join(disqualifiers))
    if is_forbidden_application_url(str(job.get("application_url") or job.get("source_url") or "")):
        reasons.append("LinkedIn and Indeed application automation is permanently blocked.")
    if not job.get("application_url"):
        reasons.append("There is no verified application URL.")
    if str(job.get("official_vacancy_status") or "unknown") == "closed":
        reasons.append("The employer's official posting is closed.")
    return (not reasons, reasons)
