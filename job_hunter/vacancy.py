"""Active-vacancy verification gate (P0 audit item 5, hardened after two Codex reviews).

A packet may be marked ready only when the vacancy is an employer-origin posting whose
status was explicitly verified as OPEN recently:

* employer origin means a domain or an ATS board that belongs to an **independently verified
  employer identity** (``job["employer_identity"]``, built from ``employer_identity_links`` by
  the orchestrator). A job source's own company URL, company name, ATS URL or fetched page is
  only a *claim* and never establishes the employer: anyone can publish a listing that names a
  company and links any website or board;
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

from job_hunter.domains import board_slug_key, is_private_hosting_tenant
from job_hunter.domains import registrable_domain as _public_registrable_domain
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
#: Hosting, ATS and social domains shared by many organisations: never an employer's own domain.
SHARED_HOST_DOMAINS = frozenset({
    "greenhouse.io", "lever.co", "ashbyhq.com", "smartrecruiters.com", "workable.com", "personio.de",
    "personio.com", "bamboohr.com", "recruitee.com", "breezy.hr", "jobvite.com", "icims.com",
    "myworkdayjobs.com", "workday.com", "teamtailor.com", "rippling.com", "dover.com", "applytojob.com",
    "github.io", "github.com", "gitlab.io", "notion.site", "notion.so", "medium.com", "substack.com",
    "wixsite.com", "webflow.io", "vercel.app", "netlify.app", "herokuapp.com", "pages.dev", "google.com",
    "wordpress.com", "blogspot.com", "squarespace.com", "carrd.co", "linkedin.com", "facebook.com",
    "twitter.com", "x.com", "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com",
    "yahoo.com", "icloud.com", "proton.me", "protonmail.com", "zoho.com", "aol.com",
})
#: Independent bases that may establish an employer domain or board by themselves.
IDENTITY_ROOT_BASES = frozenset({"user_confirmed", "trusted_configuration"})
#: A board linked from a page on an employer domain that is itself independently verified.
IDENTITY_DERIVED_BASES = frozenset({"linked_from_verified_domain"})
IDENTITY_VERIFIED_BASES = IDENTITY_ROOT_BASES | IDENTITY_DERIVED_BASES
#: Kept for callers of the first remediation; only independent bases verify a board now.
TRUSTED_BOARD_BASES = IDENTITY_VERIFIED_BASES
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
    """Registrable domain under the full Public Suffix List (private section included), or ""
    for IP literals, local/reserved names and anything that is not a public domain. One
    implementation (``job_hunter.domains``) serves confirmation, the registry, evidence, ATS
    relationships and vacancy verification."""
    return _public_registrable_domain(url_or_host)


def is_aggregator_url(url: str) -> bool:
    host = _host(url)
    return bool(host) and any(host == item or host.endswith(f".{item}") for item in AGGREGATOR_HOSTS)


def _usable_employer_domain(domain: str) -> bool:
    """A normalized public registrable domain that can belong to one employer: not shared
    hosting, ATS, social, webmail or job-board infrastructure, and not a tenant of a private
    (hosting) public suffix such as ``*.appspot.com`` or ``*.github.io``."""
    domain = str(domain or "")
    return (
        bool(domain)
        and registrable_domain(domain) == domain
        and domain not in SHARED_HOST_DOMAINS
        and not is_private_hosting_tenant(domain)
        and not is_aggregator_url(f"https://{domain}/")
    )


def _domain_of(value: str) -> str:
    return registrable_domain(str(value or "").strip())


def _unexpired(entry: dict[str, Any], now: datetime) -> bool:
    """Trust is never open-ended: an entry without a parseable future ``expires_at`` (for
    example a snapshot stored before expiry existed, or one kept past its time) is ignored."""
    try:
        expires = datetime.fromisoformat(str(entry.get("expires_at") or ""))
    except ValueError:
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    return expires > now


def verified_identity(job: dict[str, Any]) -> dict[str, Any]:
    """The independently verified employer identity carried by ``job["employer_identity"]``.

    Every entry is re-validated: a domain needs an independent root basis (user confirmation
    or trusted configuration) and must not be a shared, ATS or aggregator host; a board needs a
    root basis, or a link found on one of those verified domains. Nothing else is read: not the
    job's ``company_url``, not research results, not anything in source metadata.
    """
    identity = job.get("employer_identity")
    domains: dict[str, dict[str, Any]] = {}
    boards: dict[tuple[str, str], dict[str, Any]] = {}
    current = datetime.now(UTC)
    if isinstance(identity, dict):
        for entry in identity.get("domains") or []:
            if not isinstance(entry, dict) or str(entry.get("basis") or "") not in IDENTITY_ROOT_BASES:
                continue
            if not _unexpired(entry, current):
                continue
            domain = _domain_of(str(entry.get("domain") or ""))
            if _usable_employer_domain(domain):
                domains[domain] = dict(entry)
        for entry in identity.get("boards") or []:
            if not isinstance(entry, dict):
                continue
            provider = str(entry.get("provider") or "").casefold()
            slug = board_slug_key(str(entry.get("slug") or ""))
            basis = str(entry.get("basis") or "")
            if not provider or not slug or not _unexpired(entry, current):
                continue
            linked = basis in IDENTITY_DERIVED_BASES and _domain_of(str(entry.get("evidence_url") or "")) in domains
            if basis in IDENTITY_ROOT_BASES or linked:
                boards[(provider, slug)] = dict(entry)
    return {
        "status": "verified" if (domains or boards) else "unverified",
        "domains": domains,
        "boards": boards,
    }


def employer_identity_verified(job: dict[str, Any]) -> bool:
    return verified_identity(job)["status"] == "verified"


def employer_domains(job: dict[str, Any]) -> set[str]:
    """Employer domains of the *independently verified* identity only (see ``verified_identity``)."""
    return set(verified_identity(job)["domains"])


def claimed_employer_domains(job: dict[str, Any]) -> set[str]:
    """Domains the job source or a research lead *claims* for the employer. Never trusted."""
    metadata = dict(job.get("metadata") or {})
    research = dict(metadata.get("company_research") or {})
    domains = {
        _domain_of(item)
        for item in (
            str(job.get("company_url") or ""),
            str(research.get("official_url") or ""),
            str(research.get("domain") or ""),
            str(metadata.get("company_domain") or ""),
        )
    }
    return {domain for domain in domains if _usable_employer_domain(domain)}


def _alnum(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def same_company_name(company: str, other: str) -> bool:
    """Strict name identity (legal/descriptive suffixes ignored); "Meta" is not "Metabase"."""
    a, b = "".join(_company_words(company)), "".join(_company_words(other))
    return bool(a) and a == b


def slug_matches_company(slug: str, company: str) -> bool:
    """The board slug equals the company's name (a claim: both come from the job source)."""
    wanted = _alnum(slug)
    return len(wanted) >= 2 and any(_alnum(candidate) == wanted for candidate in candidate_board_slugs(company))


def ats_board_identity(url: str, job: dict[str, Any]) -> dict[str, Any]:
    """``{provider, slug, verified, basis, evidence, claims}`` for an ATS URL; ``{}`` otherwise.

    ``verified`` only when the board belongs to the independently verified employer identity.
    A slug that spells the company name, or a board whose own API reports that name, is
    recorded under ``claims``: the listing supplies both the name and the link, and anyone can
    open a board, so neither proves who controls it.
    """
    details = detect_ats_details(url) if url else None
    if not details:
        return {}
    provider, slug = details["provider"], details["slug"]
    company = str(job.get("company") or "")
    lookup = (job.get("metadata") or {}).get("official_posting_lookup")
    board_name = str(lookup.get("board_name") or "") if isinstance(lookup, dict) else ""
    claims = {
        "slug_matches_company": slug_matches_company(slug, company),
        "board_reports_company_name": bool(board_name) and same_company_name(company, board_name),
    }
    identity = {"provider": provider, "slug": slug, "verified": False, "basis": "", "evidence": "", "claims": claims}
    entry = verified_identity(job)["boards"].get((provider.casefold(), board_slug_key(slug)))
    if entry is not None:
        evidence = str(entry.get("evidence_url") or entry.get("evidence") or "")
        return {**identity, "verified": True, "basis": str(entry.get("basis") or ""),
                "evidence": f"Verified for {company or 'the employer'} ({entry.get('basis')}) {evidence}".strip()}
    identity["evidence"] = (
        f"The {provider} board '{slug}' is not independently verified as {company or 'the employer'}'s own "
        "(not confirmed by you, not in your verified board registry, not linked from a verified employer domain)."
    )
    return identity


def url_origin(url: str, job: dict[str, Any]) -> str:
    """``ats`` / ``unverified_ats`` / ``employer_domain`` / ``unverified_employer_domain`` /
    ``aggregator`` / ``other`` / ``missing``.

    ``ats`` and ``employer_domain`` require the independently verified employer identity;
    ``unverified_employer_domain`` is a domain only the job source (or research of it) claims.
    """
    if not url:
        return "missing"
    if not _host(url):
        return "other"
    if is_aggregator_url(url):
        return "aggregator"
    if detect_ats(url):
        return "ats" if ats_board_identity(url, job).get("verified") else "unverified_ats"
    domain = registrable_domain(url)
    if domain in employer_domains(job):
        return "employer_domain"
    if domain in claimed_employer_domains(job):
        return "unverified_employer_domain"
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
    if vacancy["provider"] != application["provider"] or (
        board_slug_key(vacancy["slug"]) != board_slug_key(application["slug"])
    ):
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
    identity = verified_identity(job)
    evidence = {
        "status": status,
        "employer_identity": identity["status"],
        "verified_employer_domains": sorted(identity["domains"]),
        "claimed_employer_domains": sorted(claimed_employer_domains(job) - set(identity["domains"])),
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
    if identity["status"] != "verified":
        reasons.append(
            "The employer's identity is not independently verified: a job source's company URL, name or "
            "ATS link is only a claim. Confirm the employer's domain or board, or add it to your verified "
            "board registry."
        )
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
    elif evidence["official_vacancy_origin"] == "unverified_employer_domain":
        reasons.append(
            "The posting is on a website the job source claims is the employer's, but the employer's "
            "identity is not independently verified (confirm the employer's domain first)."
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
