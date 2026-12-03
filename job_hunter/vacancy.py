"""Active-vacancy verification gate (P0 audit item 5, hardened after the Codex review).

A packet may be marked ready only when the vacancy is an employer-origin posting whose
status was explicitly verified as OPEN recently:

* employer origin means the employer's own domain, or an ATS board whose identity is
  verified for this employer (board named after the company, linked from the employer's
  own website, reported by the board's API under the employer's name, or confirmed by the
  candidate). A recognised ATS host alone proves nothing: anyone can open a board;
* the application link must belong to the same verified board and the same posting;
* the OPEN verification needs a valid timestamp that is neither in the future nor older
  than the allowed age. Missing, malformed and future timestamps never pass.

Unknown, unreachable, closed and stale vacancies are blocked, and an aggregator
application link never stands in for the employer's posting.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

from job_hunter.sources.ats import (
    _company_words,
    candidate_board_slugs,
    detect_ats,
    detect_ats_details,
    extract_posting_id,
)

AGGREGATOR_HOSTS = (
    "himalayas.app", "remotive.com", "jobicy.com", "arbeitnow.com", "startup.jobs", "remoteok.com",
    "remoteok.io", "weworkremotely.com", "workingnomads.com", "wellfound.com", "angel.co",
    "news.ycombinator.com", "workatastartup.com", "glassdoor.com", "ziprecruiter.com", "monster.com",
    "naukri.com", "linkedin.com", "indeed.com", "builtin.com", "remote.co", "dice.com",
    "simplyhired.com", "jooble.org", "adzuna.com", "jobspresso.co", "nodesk.co", "4dayweek.io",
    "otta.com", "welcometothejungle.com", "cutshort.io", "instahyre.com", "foundit.in",
    "hirist.tech", "iimjobs.com", "ycombinator.com",
)
DEFAULT_MAX_AGE_HOURS = 72
_SECOND_LEVEL = {"co", "com", "org", "net", "ac", "gov", "edu"}
#: Hosting, ATS and social domains shared by many organisations: never an employer's own domain.
SHARED_HOST_DOMAINS = frozenset({
    "greenhouse.io", "lever.co", "ashbyhq.com", "smartrecruiters.com", "workable.com", "personio.de",
    "personio.com", "bamboohr.com", "recruitee.com", "breezy.hr", "jobvite.com", "icims.com",
    "myworkdayjobs.com", "workday.com", "teamtailor.com", "rippling.com", "dover.com", "applytojob.com",
    "github.io", "github.com", "gitlab.io", "notion.site", "notion.so", "medium.com", "substack.com",
    "wixsite.com", "webflow.io", "vercel.app", "netlify.app", "herokuapp.com", "pages.dev", "google.com",
    "wordpress.com", "blogspot.com", "squarespace.com", "carrd.co", "linkedin.com", "facebook.com",
    "twitter.com", "x.com",
})
#: How an ATS board's identity was verified for the employer.
TRUSTED_BOARD_BASES = frozenset(
    {"slug_matches_company", "employer_website_link", "board_employer_name", "user_confirmed"}
)
_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")


def _host(url: str) -> str:
    try:
        parsed = urlparse(url or "")
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password:
        return ""
    return (parsed.hostname or "").casefold().rstrip(".")


def registrable_domain(url_or_host: str) -> str:
    host = _host(url_or_host) if "://" in (url_or_host or "") else (url_or_host or "").casefold().rstrip(".")
    labels = [label for label in host.split(".") if label]
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def is_aggregator_url(url: str) -> bool:
    host = _host(url)
    return bool(host) and any(host == item or host.endswith(f".{item}") for item in AGGREGATOR_HOSTS)


def _usable_employer_domain(domain: str) -> bool:
    return bool(domain) and "." in domain and domain not in SHARED_HOST_DOMAINS and not is_aggregator_url(
        f"https://{domain}/"
    )


def employer_domains(job: dict[str, Any]) -> set[str]:
    """Official employer domains known for this job.

    The company URL, the researched official domain, and pages the candidate personally
    confirmed as the employer's own. Shared hosting, ATS and social domains never count.
    """
    metadata = dict(job.get("metadata") or {})
    research = dict(metadata.get("company_research") or {})
    candidates = [
        str(job.get("company_url") or ""),
        str(research.get("official_url") or ""),
        str(research.get("domain") or ""),
        str(metadata.get("company_domain") or ""),
        *[str(item.get("url") or "") for item in metadata.get("user_confirmed_employer_pages") or []
          if isinstance(item, dict)],
    ]
    domains: set[str] = set()
    for item in candidates:
        if not item:
            continue
        domain = registrable_domain(item if "://" in item else item.split("/", 1)[0])
        if _usable_employer_domain(domain):
            domains.add(domain)
    return domains


def _alnum(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def same_company_name(company: str, other: str) -> bool:
    """Strict name identity (legal/descriptive suffixes ignored); "Meta" is not "Metabase"."""
    a, b = "".join(_company_words(company)), "".join(_company_words(other))
    return bool(a) and a == b


def slug_matches_company(slug: str, company: str) -> bool:
    """The board slug is the employer's own name (e.g. ``exampleai`` for "Example AI Inc")."""
    wanted = _alnum(slug)
    return len(wanted) >= 2 and any(_alnum(candidate) == wanted for candidate in candidate_board_slugs(company))


def _board_claims(job: dict[str, Any]) -> list[dict[str, str]]:
    """Every recorded claim that a (provider, slug) board belongs to this employer, with its basis.

    Claims are re-validated here; a stored ``basis`` alone is never trusted.
    """
    metadata = dict(job.get("metadata") or {})
    company = str(job.get("company") or "")
    domains = employer_domains(job)
    claims: list[dict[str, str]] = []
    research = dict(metadata.get("company_research") or {})
    for item in research.get("ats_boards") or []:
        if not isinstance(item, dict):
            continue
        evidence_url = str(item.get("evidence_url") or "")
        if evidence_url and registrable_domain(evidence_url) in domains:
            claims.append({
                "provider": str(item.get("provider") or ""), "slug": str(item.get("slug") or ""),
                "basis": "employer_website_link",
                "evidence": f"Linked from the employer's own page {evidence_url}.",
            })
    lookup = metadata.get("official_posting_lookup")
    if isinstance(lookup, dict):
        board_name = str(lookup.get("board_name") or "")
        if board_name and same_company_name(company, board_name):
            claims.append({
                "provider": str(lookup.get("provider") or ""), "slug": str(lookup.get("slug") or ""),
                "basis": "board_employer_name",
                "evidence": f"The board's own API names its employer '{board_name}'.",
            })
    for item in metadata.get("verified_ats_boards") or []:
        if not isinstance(item, dict):
            continue
        basis = str(item.get("basis") or "")
        evidence_url = str(item.get("evidence_url") or "")
        valid = (
            (basis == "employer_website_link" and bool(evidence_url) and registrable_domain(evidence_url) in domains)
            or (basis == "board_employer_name" and same_company_name(company, str(item.get("board_name") or "")))
            or (basis == "user_confirmed" and str(item.get("confirmed_by") or "") == "local_user")
        )
        if valid:
            claims.append({
                "provider": str(item.get("provider") or ""), "slug": str(item.get("slug") or ""),
                "basis": basis, "evidence": str(item.get("evidence") or evidence_url),
            })
    return claims


def ats_board_identity(url: str, job: dict[str, Any]) -> dict[str, Any]:
    """``{provider, slug, verified, basis, evidence}`` for an ATS URL; ``{}`` when not an ATS URL."""
    details = detect_ats_details(url) if url else None
    if not details:
        return {}
    provider, slug = details["provider"], details["slug"]
    company = str(job.get("company") or "")
    identity = {"provider": provider, "slug": slug, "verified": False, "basis": "", "evidence": ""}
    if slug_matches_company(slug, company):
        return {**identity, "verified": True, "basis": "slug_matches_company",
                "evidence": f"The {provider} board '{slug}' is named after {company}."}
    for claim in _board_claims(job):
        if claim["provider"] == provider and _alnum(claim["slug"]) == _alnum(slug) and claim["basis"] in TRUSTED_BOARD_BASES:
            return {**identity, "verified": True, "basis": claim["basis"], "evidence": claim["evidence"]}
    identity["evidence"] = (
        f"The {provider} board '{slug}' is not verified as {company or 'the employer'}'s own board "
        "(not named after it, not linked from its website, not confirmed)."
    )
    return identity


def url_origin(url: str, job: dict[str, Any]) -> str:
    """``ats`` / ``unverified_ats`` / ``employer_domain`` / ``aggregator`` / ``other`` / ``missing``."""
    if not url:
        return "missing"
    if not _host(url):
        return "other"
    if is_aggregator_url(url):
        return "aggregator"
    if detect_ats(url):
        return "ats" if ats_board_identity(url, job).get("verified") else "unverified_ats"
    if registrable_domain(url) in employer_domains(job):
        return "employer_domain"
    return "other"


def is_employer_origin_url(url: str, job: dict[str, Any]) -> bool:
    """The employer's own domain, or an ATS board verified as the employer's."""
    return url_origin(url, job) in {"ats", "employer_domain"}


#: Evidence ownership uses the same rule: the employer's domain or its verified ATS board.
is_employer_owned_url = is_employer_origin_url


def vacancy_relationship_reasons(job: dict[str, Any]) -> list[str]:
    """The application link must lead to the same verified posting, not another board or job."""
    vacancy_url = str(job.get("official_vacancy_url") or "")
    application_url = str(job.get("application_url") or "")
    vacancy = detect_ats_details(vacancy_url) if vacancy_url else None
    application = detect_ats_details(application_url) if application_url else None
    if not (vacancy and application):
        return []
    if vacancy["provider"] != application["provider"] or _alnum(vacancy["slug"]) != _alnum(application["slug"]):
        return [
            "The application link is on a different ATS board "
            f"({application['provider']}:{application['slug']}) than the verified posting "
            f"({vacancy['provider']}:{vacancy['slug']})."
        ]
    vacancy_id = extract_posting_id(vacancy["provider"], vacancy_url)
    application_id = extract_posting_id(application["provider"], application_url)
    if vacancy_id and application_id and vacancy_id.casefold() != application_id.casefold():
        return [
            f"The application link points to a different posting ({application_id}) than the "
            f"verified vacancy ({vacancy_id})."
        ]
    return []


def parse_timestamp(value: Any) -> tuple[datetime | None, str]:
    """``(moment, "")`` or ``(None, "missing" | "invalid")``. Naive values are UTC.

    Only a full ISO-8601 date and time is accepted; a bare date, a number or free text is
    invalid, so it can never satisfy a freshness rule.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, "missing"
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str):
        text = value.strip()
        if not _TIMESTAMP_RE.match(text):
            return None, "invalid"
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None, "invalid"
    else:
        return None, "invalid"
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)), ""


def _parse_time(value: Any) -> datetime | None:
    return parse_timestamp(value)[0]


def trusted_now(now: datetime | None = None) -> datetime:
    """The comparison clock: the system's UTC time (a naive override is read as UTC)."""
    if now is None:
        return datetime.now(UTC)
    return now if now.tzinfo else now.replace(tzinfo=UTC)


def freshness_problem(value: Any, *, max_age: timedelta, now: datetime | None = None, label: str) -> str:
    """Why a verification timestamp cannot be trusted ("" when it is valid and fresh).

    Missing, malformed and future timestamps fail; so does anything older than ``max_age``.
    A timestamp exactly ``max_age`` old still passes; one second older fails.
    """
    moment, error = parse_timestamp(value)
    current = trusted_now(now)
    if error == "missing":
        return f"The {label} has no verification timestamp."
    if error == "invalid" or moment is None:
        return f"The {label} has an invalid verification timestamp ({str(value)[:40]!r})."
    if moment > current:
        return (
            f"The {label} verification timestamp ({moment.isoformat(timespec='seconds')}) is in the future; "
            "a future time cannot prove a current check."
        )
    if current - moment > max_age:
        hours = int((current - moment).total_seconds() // 3600)
        return f"The {label} is stale (verified {hours} hours ago; limit {int(max_age.total_seconds() // 3600)})."
    return ""


def evaluate_vacancy(
    job: dict[str, Any], *, max_age_hours: int = DEFAULT_MAX_AGE_HOURS, now: datetime | None = None
) -> dict[str, Any]:
    """Return ``{"decision": "pass"|"review"|"reject", "reasons", "evidence"}``.

    ``reject`` for a closed posting; ``review`` for anything not explicitly verified open,
    stale, future-dated, not on the employer's own site or verified board, or whose
    application link leads elsewhere; ``pass`` only for a fresh, explicitly open,
    employer-origin posting whose application link is the same employer-origin posting.
    """
    current = trusted_now(now)
    status = str(job.get("official_vacancy_status") or "unknown").casefold()
    vacancy_url = str(job.get("official_vacancy_url") or "")
    application_url = str(job.get("application_url") or "")
    verified_at, timestamp_error = parse_timestamp(job.get("official_verified_at"))
    check = dict((job.get("metadata") or {}).get("official_vacancy_check") or {})
    vacancy_board = ats_board_identity(vacancy_url, job)
    application_board = ats_board_identity(application_url, job)
    evidence = {
        "status": status,
        "official_vacancy_url": vacancy_url,
        "official_vacancy_origin": url_origin(vacancy_url, job),
        "application_url_origin": url_origin(application_url, job),
        "official_vacancy_board": vacancy_board,
        "application_board": application_board,
        "verified_at": verified_at.isoformat(timespec="seconds") if verified_at else "",
        "verified_at_problem": timestamp_error,
        "checked_against": current.isoformat(timespec="seconds"),
        "check_evidence": str(check.get("evidence") or ""),
        "verified_by": str(check.get("verified_by") or ("ats_api" if check else "")),
    }
    reasons: list[str] = []
    if status == "closed":
        return {
            "decision": "reject",
            "reasons": ["The employer's official posting is closed."],
            "evidence": evidence,
        }
    if status != "open":
        reasons.append(
            "The vacancy is not explicitly verified as open on the employer's own posting "
            f"(status: {status or 'unknown'})."
        )
    if evidence["official_vacancy_origin"] == "unverified_ats":
        reasons.append(
            "The posting is on an ATS board not verified as the employer's own: " + vacancy_board["evidence"]
        )
    elif evidence["official_vacancy_origin"] not in {"ats", "employer_domain"}:
        reasons.append(
            "No employer-origin posting URL is recorded (only "
            f"{evidence['official_vacancy_origin']}); aggregator copies cannot verify a vacancy."
        )
    if evidence["application_url_origin"] == "aggregator":
        reasons.append("The application link is an aggregator page, not the employer's own application page.")
    elif evidence["application_url_origin"] == "unverified_ats":
        reasons.append(
            "The application link is on an ATS board not verified as the employer's own: "
            + application_board["evidence"]
        )
    elif evidence["application_url_origin"] not in {"ats", "employer_domain"}:
        reasons.append(
            "The application link is not on the employer's ATS or the employer's own domain "
            f"({evidence['application_url_origin']})."
        )
    reasons.extend(vacancy_relationship_reasons(job))
    if status == "open":
        problem = freshness_problem(
            job.get("official_verified_at"), max_age=timedelta(hours=max_age_hours), now=current,
            label="open status",
        )
        if problem:
            reasons.append(problem)
    return {"decision": "review" if reasons else "pass", "reasons": reasons, "evidence": evidence}
