"""India employment-eligibility classification and application gates.

Rules (from the candidate brief):
* The candidate stays in India. Relocation and overseas office/hybrid roles are ineligible.
* "Remote" alone never implies India eligibility; explicit evidence is required.
* Every decision carries a quotation, the source URL, a confidence and a verification date.
* Unknown never enters the automatic application queue.
* Negative India-specific evidence ("worldwide except India", "not hiring in India") beats
  generic worldwide wording unless a current, official, role-level source names India.
* Employee presence in India never proves that a role is open to India-based candidates.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

from job_hunter.candidate_policy import direct_employee_evidence, evaluate_candidate_policy
from job_hunter.provenance import (
    evidence_item,
    is_trusted_eligibility_evidence,
    page_type_of,
    url_domain,
)
from job_hunter.schemas import ELIGIBLE_STATUSES, EligibilityStatus, normalize_eligibility
from job_hunter.vacancy import (
    DEFAULT_MAX_AGE_HOURS,
    employer_identity_verified,
    evaluate_vacancy,
    freshness_problem,
    is_employer_owned_url,
    url_origin,
)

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
# A vendor name alone ("we use Deel for payroll") is not EOR evidence: the same sentence must
# say that people are hired/employed through it.
EOR_HIRE_RE = re.compile(
    r"\b(?:hire|hires|hiring|hired|employ|employs|employing|employed|engage|engages|engaging|onboard|"
    r"onboarding|offer employment|employment (?:is|will be) (?:provided|handled))\b",
    re.I,
)
EOR_TARGET_RE = re.compile(
    r"\b(?:india|indian|international|you|your|candidates?|employees?|team members?|this role|"
    r"this position|people|talent|abroad|countries|globally|worldwide|anywhere)\b",
    re.I,
)
# Negative India-specific evidence. Checked before any positive or worldwide wording.
_NOT_BUT = r"(?:(?!\b(?:but|however|although|though|welcome|whereas)\b)[^.\n;]){0,60}"
INDIA_EXCLUSION_RE = re.compile(
    r"\b(?:except|excluding|exclude[sd]?|other than|but not|not including|with the exception of|"
    r"apart from|save for)\s+(?:for\s+|in\s+|from\s+)?(?:[\w-]+,?\s+){0,4}?india\b"
    r"|\(\s*(?:not|excl\.?|excluding|except)\s+india\s*\)"
    r"|\bindia\b[^.\n;]{0,40}?\b(?:is |are )?(?:excluded|not (?:eligible|supported|included|available|"
    r"accepted|possible|an option))\b"
    r"|\b(?:not|unable to|cannot|can ?not|can't|do not|don't|does not|doesn't|won't|will not|"
    r"are not able to|is not able to)\s+(?:currently\s+|yet\s+|presently\s+|be\s+)?(?:able to\s+)?"
    r"(?:hire|hiring|recruit|recruiting|employ|employing|accept|accepting|consider|considering|support|"
    r"supporting|open|available|engage|engaging|onboard|onboarding|work with|located|based|residing)\b"
    + _NOT_BUT + r"\bindia\b"
    r"|\bno\s+(?:candidates|applicants|applications|hires|hiring|contractors|employees)\s+"
    r"(?:from|in|based in|located in)\s+india\b"
    r"|\bindia(?:n)?(?:[- ]based)?\s+(?:candidates|applicants|residents|nationals|citizens)\s+"
    r"(?:are\s+|will\s+)?(?:not|ineligible|unable)\b"
    r"|\b(?:remote|candidates|applicants|anywhere|worldwide|located|based|residing|living)\s+"
    r"outside\s+(?:of\s+)?india\b"
    r"|\bnot\s+(?:in\s+|from\s+)?india\b(?!\s*-?\s*(?:only|specific|exclusive))",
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
    rf"(?:remote|work(?:ing)?|hiring|hire|open)\s+only\s+(?:within|in|from|to candidates in)\s+({COUNTRIES})|"
    rf"(?:work from |remote )?anywhere (?:in|within|across) ({COUNTRIES})|"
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


#: Office or hybrid *work arrangement* wording ("hybrid search" or "a hybrid chatbot" is not).
OFFICE_WORDING_RE = re.compile(
    r"\b(?:work(?:ing)? from (?:the |our )?office|wfo|in[- ]office (?:role|position|work)|on[- ]?site (?:role|position)"
    r"|(?:role|position|job) is (?:on[- ]?site|office[- ]based|in[- ]office)"
    r"|hybrid (?:role|position|work(?:ing)?(?: model)?|model|set[- ]?up|arrangement|schedule|mode)"
    r"|(?:role|position|job) is hybrid|\d\s*(?:-\s*\d\s*)?days? (?:a|per) week (?:in|at|from) (?:the |our )?office)\b",
    re.I)


def _not_remote_in_india(arrangement: str, posting: str, location_text: str) -> str:
    """``hybrid``/``onsite`` when an India-located role is explicitly not remote, else ``""``.

    A location that says remote wins over a structured label (sources mislabel listings that
    mention "hybrid search"). With no label, office or hybrid *arrangement* wording in a
    posting that never says remote decides. Anything else is left to the normal rules."""
    if re.search(r"\bremote\b", location_text, re.I):
        return ""
    if arrangement in {"hybrid", "onsite"}:
        return arrangement
    if arrangement == "unknown" and not re.search(r"\bremote\b", posting, re.I):
        match = OFFICE_WORDING_RE.search(posting)
        if match:
            return "hybrid" if "hybrid" in match.group(0).casefold() or "week" in match.group(0).casefold() else "onsite"
    return ""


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
        if INDIA_EXCLUSION_RE.search(sentence):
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


def india_negative_evidence(text: str) -> list[str]:
    """Sentences that exclude India-based candidates (questions are not statements)."""
    return [
        sentence[:300]
        for sentence in _sentences(text)
        if not sentence.rstrip().endswith("?") and INDIA_EXCLUSION_RE.search(sentence)
    ]


def eor_evidence(text: str) -> str:
    """Role-level employer-of-record wording; a bare vendor mention does not count."""
    for sentence in _sentences(text):
        if EOR_RE.search(sentence) and EOR_HIRE_RE.search(sentence) and EOR_TARGET_RE.search(sentence):
            return sentence[:300]
    return ""


def employment_model(posting: str, contractor_term: str, eor_quote: str) -> tuple[str, str]:
    """(model, quote): ``eor`` / ``contractor`` / ``employee`` / ``unspecified``.

    Only the posting's own wording counts; a structured "Full-time" job type is not
    evidence that the employer directly employs the candidate.
    """
    if eor_quote:
        return "eor", eor_quote
    if contractor_term:
        return "contractor", _quote(posting, contractor_term)
    employee_quote = direct_employee_evidence(posting)
    if employee_quote:
        return "employee", employee_quote
    return "unspecified", ""


def _parse_iso(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        moment = value
    elif value:
        try:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


ROLE_LEVEL_EVIDENCE_MAX_AGE_DAYS = 30


def _comparable_url(url: str) -> str:
    try:
        parsed = urlparse(url or "")
    except ValueError:
        return ""
    host = (parsed.hostname or "").casefold().removeprefix("www.")
    return f"{host}{parsed.path.rstrip('/')}".casefold()


def _normalized_title(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9+#]+", (value or "").casefold()))


def evidence_ownership(item: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    """Who controls the page an evidence item came from: a domain or ATS board of the
    independently verified employer identity (``owned``), a domain the job source only claims,
    an aggregator, or an unrelated site."""
    url = str(item.get("url") or "")
    origin = url_origin(url, job)
    return {
        "url": url,
        "origin": origin,
        "owned": is_employer_owned_url(url, job),
        "employer_identity": "verified" if employer_identity_verified(job) else "unverified",
    }


def _role_relevant(item: dict[str, Any], job: dict[str, Any]) -> bool:
    """The evidence is this vacancy's own posting: its URL is the job's posting URL, or the
    fetched page's title names this role."""
    if not item.get("role_level") or page_type_of(item) != "job_posting":
        return False
    url = _comparable_url(str(item.get("url") or ""))
    job_urls = {
        _comparable_url(str(job.get(key) or ""))
        for key in ("official_vacancy_url", "application_url", "source_url")
    } - {""}
    if url and url in job_urls:
        return True
    wanted = _normalized_title(str(job.get("title") or ""))
    return bool(wanted) and wanted in _normalized_title(str(item.get("page_title") or ""))


def official_role_level_problems(item: dict[str, Any], job: dict[str, Any], *, now: datetime | None = None) -> list[str]:
    """Why an item cannot override negative India evidence ([] when it can).

    Requires: the employer's own domain or verified ATS board; this role's own posting; a
    valid retrieval timestamp that is not in the future and at most 30 days old; and an
    exact quotation that itself names India as eligible.
    """
    problems: list[str] = []
    ownership = evidence_ownership(item, job)
    if ownership["employer_identity"] != "verified":
        problems.append(
            "the employer's identity is not independently verified (the job source's company URL, name "
            "and links are only claims)"
        )
    if not ownership["owned"]:
        problems.append(f"page is not controlled by the employer ({ownership['origin']}: {ownership['url'][:120]})")
    if not _role_relevant(item, job):
        problems.append("page is not this role's own posting")
    stale = freshness_problem(
        item.get("retrieved_at"), max_age=timedelta(days=ROLE_LEVEL_EVIDENCE_MAX_AGE_DAYS), now=now,
        label="evidence",
    )
    if stale:
        problems.append(stale)
    quote = str(item.get("quote") or "")
    if not quote.strip():
        problems.append("no exact quotation")
    elif INDIA_EXCLUSION_RE.search(quote) or not _india_eligibility_term(quote):
        problems.append("the quotation does not itself name India as eligible")
    return problems


def _official_role_level_india(
    company_evidence: list[dict[str, Any]] | None, job: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """A current, employer-controlled, role-level source (this vacancy's own posting) naming India."""
    for item in company_evidence or []:
        if not official_role_level_problems(item, job or {}):
            return item
    return None


def is_confirmed_eligible(status: str) -> bool:
    return normalize_eligibility(status) in ELIGIBLE_STATUSES


def _result(
    status: EligibilityStatus,
    reason: str,
    *,
    confidence: float,
    source_url: str,
    quote: str = "",
    evidence: list[dict[str, Any]] | None = None,
    details: dict[str, Any] | None = None,
    page_type: str = "job_posting",
    role_level: bool = True,
    retrieved_at: str = "",
) -> dict[str, Any]:
    evidence = list(evidence or [])
    if quote or not evidence:
        evidence.append(
            evidence_item(
                url=source_url,
                quote=quote,
                claim=reason,
                source="job_posting",
                page_type=page_type,
                role_level=role_level,
                confidence=confidence,
                retrieved_at=retrieved_at,
            )
        )
    primary = evidence[0]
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
    # Provenance of the decisive evidence: the page actually fetched, not the task name.
    merged.update(
        {
            "evidence_url": str(primary.get("url") or source_url),
            "evidence_domain": str(primary.get("domain") or url_domain(str(primary.get("url") or source_url))),
            "evidence_page_type": str(primary.get("page_type") or page_type_of(primary)),
            "evidence_quote": str(primary.get("quote") or quote or merged.get("evidence_quote") or ""),
            "evidence_retrieved_at": str(primary.get("retrieved_at") or ""),
            "evidence_role_level": bool(primary.get("role_level", role_level)),
            "evidence_confidence": round(float(primary.get("confidence", confidence)), 2),
        }
    )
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
    # Provenance: which page the posting text actually came from.
    official_lookup = isinstance(metadata.get("official_posting_lookup"), dict)
    posting_url = (str(job.get("official_vacancy_url") or "") if official_lookup else "") or source_url
    posting_origin = url_origin(posting_url, job)
    posting_official = posting_origin in {"ats", "employer_domain"}
    posting_page_type = (
        "job_posting" if posting_official
        else "unverified_ats_job_posting" if posting_origin == "unverified_ats"
        else "unverified_employer_job_posting" if posting_origin == "unverified_employer_domain"
        else "aggregator_job_posting"
    )
    retrieved_at = str(job.get("official_verified_at") or "") if official_lookup else ""

    def result(status: EligibilityStatus, reason: str, **kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("source_url", posting_url)
        kwargs.setdefault("page_type", posting_page_type)
        kwargs.setdefault("retrieved_at", retrieved_at)
        return _result(status, reason, **kwargs)

    details: dict[str, Any] = {
        "work_arrangement": arrangement,
        "posting_origin": posting_origin,
        "posting_url": posting_url,
    }
    contractor_term = next((term for term in CONTRACT_TERMS if term in posting_lower), "")
    contractor = bool(contractor_term)
    eor_quote = eor_evidence(posting)
    eor = bool(eor_quote)
    model, model_quote = employment_model(posting, contractor_term, eor_quote)
    details["contractor_available"] = True if contractor else None
    details["eor_available"] = True if eor else None
    details["employment_model"] = model
    details["employment_model_evidence"] = model_quote
    sponsorship = SPONSORSHIP_RE.search(posting)
    if sponsorship:
        details["sponsorship_or_authorisation"] = _quote(posting, SPONSORSHIP_RE)

    # 1. Relocation (overseas move) is never accepted.
    relocation = RELOCATION_RE.search(all_text)
    if relocation and not _mentions_india(relocation.group(0)):
        quote = _quote(all_text, RELOCATION_RE)
        if relocation_enabled:
            return result(
                E.UNKNOWN_REQUIRES_REVIEW,
                "Posting mentions relocation; RELOCATION_ENABLED is on, so it needs manual review.",
                confidence=0.4,
                quote=quote,
                details=details,
            )
        return result(
            E.INELIGIBLE,
            "The posting requires relocation; the candidate remains in India.",
            confidence=0.9,
            quote=quote,
            details={**details, "sponsorship_or_authorisation": "relocation required"},
        )

    # 1b. Negative India-specific evidence takes precedence over positive and worldwide wording.
    negative_posting = india_negative_evidence(all_text)
    aggregator = metadata.get("aggregator_listing") if isinstance(metadata.get("aggregator_listing"), dict) else {}
    negative_aggregator = india_negative_evidence(
        f"{aggregator.get('description', '')}\n{aggregator.get('location', '')} {aggregator.get('country', '')}"
    ) if aggregator else []
    negative_company = [
        item
        for item in company_evidence or []
        if url_origin(str(item.get("url") or ""), job) != "aggregator"
        and india_negative_evidence(str(item.get("quote") or item.get("claim") or ""))
    ]
    # Employer-controlled negative evidence first; a page we cannot tie to the employer can
    # still block (review), but is never described as the employer's own statement.
    negative_company.sort(key=lambda item: not is_employer_owned_url(str(item.get("url") or ""), job))
    if negative_posting or negative_aggregator or negative_company:
        details["india_negative_evidence"] = [
            *negative_posting,
            *negative_aggregator,
            *[str(item.get("quote") or item.get("claim") or "")[:300] for item in negative_company],
        ][:6]
        posting_positive = _india_eligibility_term(posting) or (
            INDIA_LOCATION_RE.search(location_text) and not INDIA_EXCLUSION_RE.search(location_text)
        )
        role_level_positive = _official_role_level_india(company_evidence, job)
        rejected_overrides = [
            {"url": str(item.get("url") or ""), "problems": official_role_level_problems(item, job)}
            for item in company_evidence or []
            if item.get("role_level")
            and (_india_eligibility_term(str(item.get("quote") or "")) or _india_eligibility_term(str(item.get("claim") or "")))
            and item is not role_level_positive
        ]
        if rejected_overrides:
            details["rejected_positive_overrides"] = rejected_overrides[:5]
        if role_level_positive is not None:
            details["conflict_resolution"] = (
                "A current official role-level posting explicitly names India; it overrides the "
                "conflicting negative wording."
            )
            return result(
                E.ELIGIBLE_CONFIRMED,
                "Conflicting India wording was resolved by the employer's own current role posting, which names India.",
                confidence=0.8,
                evidence=[role_level_positive],
                details={**details, "india_evidence": str(role_level_positive.get("quote") or "")},
            )
        if negative_posting and posting_positive:
            return result(
                E.UNKNOWN_REQUIRES_REVIEW,
                "The posting both names India and excludes it; the conflict needs human review.",
                confidence=0.3,
                quote=negative_posting[0],
                details=details,
            )
        if negative_posting:
            return result(
                E.INELIGIBLE,
                "The posting explicitly excludes candidates in India; generic worldwide wording cannot override it.",
                confidence=0.9,
                quote=negative_posting[0],
                details={**details, "eligible_countries": []},
            )
        if negative_aggregator and not (posting_official and posting_positive):
            return result(
                E.INELIGIBLE,
                "The job-board listing excludes India and the employer's posting does not explicitly include India.",
                confidence=0.85,
                source_url=str(aggregator.get("source_url") or source_url),
                page_type="aggregator_job_posting",
                quote=negative_aggregator[0],
                details=details,
            )
        if negative_company and not (posting_official and posting_positive):
            item = negative_company[0]
            company_quote = india_negative_evidence(str(item.get("quote") or item.get("claim") or ""))[0]
            if not is_employer_owned_url(str(item.get("url") or ""), job):
                return result(
                    E.UNKNOWN_REQUIRES_REVIEW,
                    "A page not verified as the employer's own says India is excluded; confirm with the employer.",
                    confidence=0.3,
                    quote=company_quote,
                    source_url=str(item.get("url") or source_url),
                    page_type=page_type_of(item),
                    role_level=False,
                    retrieved_at=str(item.get("retrieved_at") or ""),
                    details={**details, "negative_evidence_owner": "unverified"},
                )
            if posting_positive:
                return result(
                    E.UNKNOWN_REQUIRES_REVIEW,
                    "The listing names India but the employer's site says it does not hire in India; review the conflict.",
                    confidence=0.3,
                    quote=company_quote,
                    source_url=str(item.get("url") or source_url),
                    page_type=page_type_of(item),
                    role_level=bool(item.get("role_level")),
                    details=details,
                )
            return result(
                E.INELIGIBLE,
                "The employer's own site excludes India-based hiring; generic worldwide wording cannot override it.",
                confidence=0.85,
                quote=company_quote,
                source_url=str(item.get("url") or source_url),
                page_type=page_type_of(item),
                role_level=bool(item.get("role_level")),
                retrieved_at=str(item.get("retrieved_at") or ""),
                details=details,
            )
        details["conflict_resolution"] = (
            "The employer's official posting explicitly names India, which overrides the "
            "conflicting negative wording found elsewhere."
        )

    # 2. Work-authorisation or residency restrictions that exclude India.
    for pattern, label in ((AUTHORIZATION_RE, "work authorisation"), (COUNTRY_ONLY_RE, "country restriction")):
        match = pattern.search(all_text)
        if match:
            region = next((group for group in match.groups() if group), "")
            sentence = _quote(all_text, pattern)
            if region and not _mentions_india(region) and not _mentions_india(sentence):
                quote = _quote(all_text, pattern)
                return result(
                    E.INELIGIBLE,
                    f"The posting requires {label} in {region.strip()}, which excludes India-based candidates.",
                    confidence=0.9,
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
            return result(
                E.INELIGIBLE,
                "The source's structured location restrictions do not include India.",
                confidence=0.85,
                quote="Location restrictions: " + ", ".join(names[:12]),
                details=details,
            )

    india_in_location = bool(INDIA_LOCATION_RE.search(location_text)) and not INDIA_EXCLUSION_RE.search(
        location_text
    )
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
        return result(
            E.INELIGIBLE,
            f"The role is {arrangement} outside India ({location_text.strip()}); it would require relocation.",
            confidence=0.85,
            quote=f"Location: {location_text.strip()}; arrangement: {arrangement}.",
            details=details,
        )

    restricted_india = isinstance(restrictions, list) and any(_mentions_india(item) for item in restrictions)

    # 5a. The owner's rule: a role located in India is taken only when it is fully remote.
    if india_in_location and (not_remote := _not_remote_in_india(arrangement, posting, location_text)):
        return result(
            E.INELIGIBLE,
            f"The role is {not_remote} in India; Indian roles are taken only when fully remote.",
            confidence=0.85,
            quote=f"Location: {location_text.strip()}; arrangement: {not_remote}.",
            details={**details, "work_arrangement": not_remote, "india_remote_only_rule": True},
        )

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
            return result(
                E.ELIGIBLE_EOR,
                "India is explicitly supported through an employer of record.",
                confidence=0.9,
                quote=quote or eor_quote,
                details=details,
            )
        if contractor and arrangement in {"remote", "unknown"}:
            return result(
                E.ELIGIBLE_CONTRACTOR,
                "Remote contractor arrangement that explicitly includes India.",
                confidence=0.9,
                quote=quote,
                details=details,
            )
        if arrangement == "remote" or (arrangement == "unknown" and "remote" in posting_lower):
            region_note = india_region_restriction(f"{location_text}. {posting}", candidate_location)
            if region_note:
                return result(
                    E.ELIGIBLE_CONFIRMED,
                    region_note,
                    confidence=0.7,
                    quote=_quote(f"{location_text}. {posting}", re.compile(r"\bindia\b", re.I)) or quote,
                    details={**details, "work_arrangement": "remote", "india_region_restriction": region_note},
                )
            return result(
                E.ELIGIBLE_CONFIRMED,
                "Remote role with explicit India eligibility.",
                confidence=0.95 if (india_in_location or restricted_india) else 0.9,
                quote=quote,
                details={**details, "work_arrangement": "remote"},
            )
        return result(
            E.UNKNOWN_REQUIRES_REVIEW,
            "India is named, but the role is not confirmed as remote (it may be on-site or hybrid in India).",
            confidence=0.5,
            quote=quote,
            details=details,
        )

    # 6. Explicit worldwide remote wording (not when the listing names a foreign geography).
    if global_phrase and arrangement in {"remote", "unknown"} and not overseas_location:
        quote = _quote(all_text, global_phrase)
        details["eligible_countries"] = ["Worldwide"]
        if contractor:
            return result(
                E.ELIGIBLE_CONTRACTOR,
                "Remote contractor role open worldwide.",
                confidence=0.85,
                quote=quote,
                details=details,
            )
        return result(
            E.ELIGIBLE_CONFIRMED,
            "The posting explicitly permits remote work from anywhere in the world.",
            confidence=0.85,
            quote=quote,
            details={**details, "work_arrangement": "remote"},
        )

    # 7. Source metadata says "no restriction" (worldwide) without posting wording.
    if (
        metadata.get("eligibility_hint") == "worldwide_no_restriction"
        and arrangement in {"remote", "unknown"}
        and not overseas_location
    ):
        return result(
            E.ELIGIBLE_CONFIRMED,
            "The source lists no location restriction (worldwide). Verify on the employer page before applying.",
            confidence=0.7,
            quote="Source location restrictions: none listed (worldwide).",
            details={**details, "eligible_countries": ["Worldwide (source metadata)"]},
        )

    # 8. Official company evidence collected by CompanyWebsiteIntelligenceAgent.
    company_hits: list[dict[str, str]] = []
    company_india = company_global = False
    for item in company_evidence or []:
        # Trust only the employer's own careers or job-posting pages, judged by the page actually
        # fetched (legacy items are re-derived from their URL), never by the task that fetched it.
        if not is_trusted_eligibility_evidence(item) or not is_employer_owned_url(str(item.get("url") or ""), job):
            continue  # Only the employer's own domain or verified ATS board; never an unrelated site.
        raw_claim = str(item.get("quote") or item.get("claim") or "")
        claim = raw_claim.casefold()
        hit = {
            **item,
            "quote": raw_claim[:300],
            "page_type": page_type_of(item),
            "domain": str(item.get("domain") or url_domain(str(item.get("url") or ""))),
            "role_level": bool(item.get("role_level")),
        }
        india_term = _india_eligibility_term(claim)
        if india_term:
            company_india = True
            company_hits.append(hit)
        elif any(term in claim for term in GLOBAL_TERMS) and not PERK_ANYWHERE_RE.search(claim):
            company_global = True
            company_hits.append(hit)
    if (company_india or company_global) and arrangement in {"remote", "unknown"} and not overseas_location:
        status = E.ELIGIBLE_CONTRACTOR if contractor else E.ELIGIBLE_CONFIRMED
        return result(
            status,
            "Official company careers evidence explicitly includes "
            + ("India." if company_india else "remote work from anywhere."),
            confidence=0.8 if company_india else 0.75,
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
        return result(
            E.UNKNOWN_REQUIRES_REVIEW,
            f"Remote, but the stated geography ({location_text.strip()}) does not confirm India.",
            confidence=0.3,
            quote=f"Location: {location_text.strip()}",
            details=details,
        )
    reason = "No explicit India, worldwide, contractor or India EOR eligibility evidence was found."
    if region_hint:
        reason += f" The posting mentions '{region_hint.group(0)}', which may include India — verify with the employer."
    return result(
        E.UNKNOWN_REQUIRES_REVIEW,
        reason,
        confidence=0.4 if region_hint else 0.0,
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


def application_gate_report(
    job: dict[str, Any],
    controls: dict[str, bool],
    min_score: int,
    min_confidence: float = 0.8,
    *,
    max_vacancy_age_hours: int = DEFAULT_MAX_AGE_HOURS,
    english_only: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Every gate a job must pass before a packet is prepared (never for sending).

    The candidate policy gate and the active-vacancy gate are evaluated independently of
    the match score, so a score of 100 can never override a failed hard gate.
    """
    reasons: list[str] = []
    if controls.get("emergency_stop", False):
        reasons.append("Emergency stop is active.")
    if not is_confirmed_eligible(str(job.get("eligibility_status", ""))):
        reasons.append("India work eligibility is not explicitly confirmed.")
    elif float(job.get("eligibility_confidence") or 0) < min_confidence:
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
    vacancy = evaluate_vacancy(job, max_age_hours=max_vacancy_age_hours, now=now)
    reasons.extend(
        reason for reason in vacancy["reasons"] if job.get("application_url") or "application link" not in reason
    )
    policy = evaluate_candidate_policy(job, min_eligibility_confidence=min_confidence, english_only=english_only)
    reasons.extend(f"Candidate policy: {reason}" for reason in policy.blocking_reasons())
    rejected = (
        policy.decision == "reject"
        or vacancy["decision"] == "reject"
        or normalize_eligibility(job.get("eligibility_status")) == E.INELIGIBLE.value
    )
    return {
        "ready": not reasons,
        "decision": "pass" if not reasons else "reject" if rejected else "review",
        "reasons": reasons,
        "candidate_policy": policy.model_dump(),
        "vacancy": vacancy,
    }


def evaluate_application_gates(
    job: dict[str, Any],
    controls: dict[str, bool],
    min_score: int,
    min_confidence: float = 0.8,
    **options: Any,
) -> tuple[bool, list[str]]:
    """Deterministic gate for preparing an application packet (never for sending)."""
    report = application_gate_report(job, controls, min_score, min_confidence, **options)
    return report["ready"], report["reasons"]
