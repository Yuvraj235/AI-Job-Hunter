"""Active-vacancy verification gate (P0 audit item 5).

A packet may be marked ready only when the vacancy is an employer-origin posting (the
employer's own ATS board or the employer's own domain) whose status was explicitly
verified as OPEN recently. Unknown, unreachable, closed and stale vacancies are blocked,
and an aggregator application link never stands in for the employer's posting.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

from job_hunter.sources.ats import detect_ats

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


def employer_domains(job: dict[str, Any]) -> set[str]:
    """Official employer domains known for this job (company URL and researched domain)."""
    metadata = dict(job.get("metadata") or {})
    research = dict(metadata.get("company_research") or {})
    candidates = [
        str(job.get("company_url") or ""),
        str(research.get("official_url") or ""),
        str(research.get("domain") or ""),
        str(metadata.get("company_domain") or ""),
    ]
    domains: set[str] = set()
    for item in candidates:
        if not item:
            continue
        domain = registrable_domain(item if "://" in item else item.split("/", 1)[0])
        if domain and not is_aggregator_url(f"https://{domain}/"):
            domains.add(domain)
    return domains


def url_origin(url: str, job: dict[str, Any]) -> str:
    """Classify a URL as ``ats`` / ``employer_domain`` / ``aggregator`` / ``other`` / ``missing``."""
    if not url:
        return "missing"
    if not _host(url):
        return "other"
    if is_aggregator_url(url):
        return "aggregator"
    if detect_ats(url):
        return "ats"
    if registrable_domain(url) in employer_domains(job):
        return "employer_domain"
    return "other"


def is_employer_origin_url(url: str, job: dict[str, Any]) -> bool:
    return url_origin(url, job) in {"ats", "employer_domain"}


def _parse_time(value: Any) -> datetime | None:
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


def evaluate_vacancy(
    job: dict[str, Any], *, max_age_hours: int = DEFAULT_MAX_AGE_HOURS, now: datetime | None = None
) -> dict[str, Any]:
    """Return ``{"decision": "pass"|"review"|"reject", "reasons", "evidence"}``.

    ``reject`` for a closed posting; ``review`` for anything not explicitly verified open,
    stale, or not on the employer's own site; ``pass`` only for a fresh, explicitly open,
    employer-origin posting whose application link is also employer-origin.
    """
    now = now or datetime.now(UTC)
    status = str(job.get("official_vacancy_status") or "unknown").casefold()
    vacancy_url = str(job.get("official_vacancy_url") or "")
    application_url = str(job.get("application_url") or "")
    verified_at = _parse_time(job.get("official_verified_at"))
    check = dict((job.get("metadata") or {}).get("official_vacancy_check") or {})
    evidence = {
        "status": status,
        "official_vacancy_url": vacancy_url,
        "official_vacancy_origin": url_origin(vacancy_url, job),
        "application_url_origin": url_origin(application_url, job),
        "verified_at": verified_at.isoformat(timespec="seconds") if verified_at else "",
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
    if evidence["official_vacancy_origin"] not in {"ats", "employer_domain"}:
        reasons.append(
            "No employer-origin posting URL is recorded (only "
            f"{evidence['official_vacancy_origin']}); aggregator copies cannot verify a vacancy."
        )
    if evidence["application_url_origin"] == "aggregator":
        reasons.append("The application link is an aggregator page, not the employer's own application page.")
    elif evidence["application_url_origin"] not in {"ats", "employer_domain"}:
        reasons.append(
            "The application link is not on the employer's ATS or the employer's own domain "
            f"({evidence['application_url_origin']})."
        )
    if status == "open":
        if verified_at is None:
            reasons.append("The open status has no verification timestamp.")
        elif now - verified_at > timedelta(hours=max_age_hours):
            hours = int((now - verified_at).total_seconds() // 3600)
            reasons.append(f"The open status is stale (verified {hours} hours ago; limit {max_age_hours}).")
    return {"decision": "review" if reasons else "pass", "reasons": reasons, "evidence": evidence}
