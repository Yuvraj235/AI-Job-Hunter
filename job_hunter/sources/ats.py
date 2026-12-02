"""Employer ATS detection, official-vacancy verification and application questions.

Company-first discovery: when an aggregator listing points at an employer's ATS board
(Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Personio), the board identifies
the actual employer, the official vacancy can be re-checked on the ATS, and the board can
be added to future scans. Only documented public posting endpoints are used.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from job_hunter.sources.api_sources import _HttpSource

SLUG = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$")
SUBDOMAIN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)

GREENHOUSE_HOSTS = {
    "boards.greenhouse.io",
    "job-boards.greenhouse.io",
    "boards.eu.greenhouse.io",
    "job-boards.eu.greenhouse.io",
}
GREENHOUSE_API_HOST = "boards-api.greenhouse.io"
LEVER_HOSTS = {"jobs.lever.co": "global", "jobs.eu.lever.co": "eu"}
ASHBY_HOSTS = {"jobs.ashbyhq.com"}
SMARTRECRUITERS_HOSTS = {"jobs.smartrecruiters.com", "careers.smartrecruiters.com"}
WORKABLE_HOSTS = {"apply.workable.com"}
PERSONIO_SUFFIXES = (".jobs.personio.de", ".jobs.personio.com")
RESERVED_SEGMENTS = {"embed", "v1", "api", "jobs", "job", "careers", "static", "assets", "j"}


def _parse(url: str) -> tuple[str, list[str], dict[str, list[str]]] | None:
    try:
        parsed = urlparse(str(url or "").strip())
        host = (parsed.hostname or "").casefold().rstrip(".")
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
        return None
    if port not in {None, 80, 443}:
        return None
    segments = [segment for segment in parsed.path.split("/") if segment]
    return host, segments, parse_qs(parsed.query)


def _valid_slug(value: str) -> str | None:
    value = value.strip()
    if not value or value.casefold() in RESERVED_SEGMENTS or not SLUG.fullmatch(value):
        return None
    return value


def detect_ats_details(url: str) -> dict[str, str] | None:
    """Return {"provider", "slug", "region"} when ``url`` is on a known employer ATS host."""
    parsed = _parse(url)
    if parsed is None:
        return None
    host, segments, query = parsed
    if host in GREENHOUSE_HOSTS:
        embedded = (query.get("for") or [""])[0]
        if embedded:
            slug = _valid_slug(embedded)
        elif segments and segments[0] == "embed":
            slug = None
        else:
            slug = _valid_slug(segments[0]) if segments else None
        return {"provider": "greenhouse", "slug": slug, "region": ""} if slug else None
    if host == GREENHOUSE_API_HOST:
        # /v1/boards/<slug>/jobs[/<id>]
        if len(segments) >= 3 and segments[0] == "v1" and segments[1] == "boards":
            slug = _valid_slug(segments[2])
            return {"provider": "greenhouse", "slug": slug, "region": ""} if slug else None
        return None
    if host in LEVER_HOSTS:
        slug = _valid_slug(segments[0]) if segments else None
        return {"provider": "lever", "slug": slug, "region": LEVER_HOSTS[host]} if slug else None
    if host in ASHBY_HOSTS:
        slug = _valid_slug(segments[0]) if segments else None
        return {"provider": "ashby", "slug": slug, "region": ""} if slug else None
    if host in SMARTRECRUITERS_HOSTS:
        slug = _valid_slug(segments[0]) if segments else None
        return {"provider": "smartrecruiters", "slug": slug, "region": ""} if slug else None
    if host in WORKABLE_HOSTS:
        candidate = segments[0].casefold() if segments else ""
        slug = (
            candidate
            if SUBDOMAIN.fullmatch(candidate) and candidate not in RESERVED_SEGMENTS
            else None
        )
        return {"provider": "workable", "slug": slug, "region": ""} if slug else None
    for suffix in PERSONIO_SUFFIXES:
        if host.endswith(suffix):
            label = host[: -len(suffix)]
            if SUBDOMAIN.fullmatch(label):
                return {"provider": "personio", "slug": label, "region": ""}
            return None
    return None


def detect_ats(url: str) -> tuple[str, str] | None:
    """Return (provider, slug) when ``url`` is an employer ATS board or posting URL."""
    details = detect_ats_details(url)
    return (details["provider"], details["slug"]) if details else None


def extract_posting_id(provider: str, url: str) -> str:
    """Best-effort posting identifier from an ATS URL ("" when not present)."""
    parsed = _parse(url)
    if parsed is None:
        return ""
    _host, segments, query = parsed
    path = "/".join(segments)
    if provider == "greenhouse":
        for key in ("gh_jid", "token"):
            value = (query.get(key) or [""])[0]
            if value.isdigit():
                return value
        match = re.search(r"(?:^|/)jobs/(\d{4,})", path)
        return match.group(1) if match else ""
    if provider in {"lever", "ashby"}:
        match = UUID.search(path)
        return match.group(0).casefold() if match else ""
    if provider == "workable":
        match = re.search(r"(?:^|/)j/([A-Z0-9]{5,14})(?:/|$)", path, re.I)
        return match.group(1).upper() if match else ""
    if provider == "smartrecruiters":
        if len(segments) >= 2:
            match = re.match(r"(\d{6,})", segments[1])
            return match.group(1) if match else ""
        return ""
    if provider == "personio":
        match = re.search(r"(?:^|/)job/(\d+)", path)
        return match.group(1) if match else ""
    return ""


class _AtsClient(_HttpSource):
    name = "ats_verification"
    attribution = "Employer ATS public posting API"
    method = "public ATS posting API"


def _result(status: str, checked_url: str, evidence: str) -> dict[str, str]:
    return {
        "status": status,
        "checked_url": checked_url,
        "evidence": evidence,
        "checked_at": datetime.now(UTC).isoformat(),
    }


async def _status_of(
    client: _AtsClient, url: str, *, params: dict | None = None, text: bool = False
) -> tuple[int, Any]:
    """Return (http_status, payload). Network failures return (0, None)."""
    try:
        if text:
            return 200, await client._get_text(url, params=params)
        return 200, await client._get_json(url, params=params)
    except httpx.HTTPStatusError as exc:
        return exc.response.status_code, None
    except (httpx.HTTPError, ValueError, RuntimeError):
        return 0, None


async def verify_vacancy(
    provider: str, slug: str, url: str = "", posting_id: str = ""
) -> dict[str, str]:
    """Check whether an official ATS posting is still open.

    Returns ``{"status": "open"|"closed"|"unknown", "checked_url", "evidence", "checked_at"}``.
    A network or server failure is always "unknown", never "closed". "closed" is reported
    only for a 404 on a specific posting endpoint, or when the board list loaded and the
    known posting id is absent from it.
    """
    client = _AtsClient()
    posting_id = posting_id or extract_posting_id(provider, url)
    details = detect_ats_details(url) if url else None
    if provider == "greenhouse":
        if not posting_id:
            return _result("unknown", url, "No Greenhouse posting id in the URL.")
        endpoint = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{posting_id}"
        code, payload = await _status_of(client, endpoint)
        if code == 200 and isinstance(payload, dict) and payload.get("id"):
            return _result("open", endpoint, "Greenhouse Job Board API returned the posting.")
        if code == 404:
            return _result(
                "closed", endpoint, "Greenhouse Job Board API returned 404 for the posting."
            )
        return _result(
            "unknown", endpoint, f"Greenhouse check inconclusive (HTTP {code or 'error'})."
        )
    if provider == "lever":
        if not posting_id:
            return _result("unknown", url, "No Lever posting id in the URL.")
        region = (details or {}).get("region", "global")
        base = "https://api.eu.lever.co" if region == "eu" else "https://api.lever.co"
        endpoint = f"{base}/v0/postings/{slug}/{posting_id}"
        code, payload = await _status_of(client, endpoint)
        if code == 200 and isinstance(payload, dict) and payload.get("id"):
            return _result("open", endpoint, "Lever Postings API returned the posting.")
        if code == 404:
            return _result("closed", endpoint, "Lever Postings API returned 404 for the posting.")
        return _result("unknown", endpoint, f"Lever check inconclusive (HTTP {code or 'error'}).")
    if provider == "smartrecruiters":
        if not posting_id:
            return _result("unknown", url, "No SmartRecruiters posting id in the URL.")
        endpoint = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{posting_id}"
        code, payload = await _status_of(client, endpoint)
        if code == 200 and isinstance(payload, dict) and (payload.get("id") or payload.get("name")):
            return _result("open", endpoint, "SmartRecruiters Posting API returned the posting.")
        if code == 404:
            return _result("closed", endpoint, "SmartRecruiters Posting API returned 404.")
        return _result(
            "unknown", endpoint, f"SmartRecruiters check inconclusive (HTTP {code or 'error'})."
        )
    if provider == "ashby":
        endpoint = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
        code, payload = await _status_of(client, endpoint)
        if code != 200 or not isinstance(payload, dict):
            return _result(
                "unknown", endpoint, f"Ashby board unavailable (HTTP {code or 'error'})."
            )
        jobs = [row for row in payload.get("jobs", []) if isinstance(row, dict)]
        normalized_url = url.split("?", 1)[0].rstrip("/").casefold()
        for row in jobs:
            row_id = str(row.get("id") or "").casefold()
            row_urls = {
                str(row.get(key) or "").split("?", 1)[0].rstrip("/").casefold()
                for key in ("jobUrl", "applyUrl")
            }
            if (posting_id and row_id == posting_id) or (
                normalized_url and normalized_url in row_urls
            ):
                return _result("open", endpoint, "Posting is listed on the Ashby public job board.")
        if posting_id:
            return _result(
                "closed", endpoint, "Ashby board loaded and no longer lists this posting id."
            )
        return _result("unknown", endpoint, "No Ashby posting id to match against the board.")
    if provider == "workable":
        endpoint = f"https://www.workable.com/api/accounts/{slug}"
        code, payload = await _status_of(client, endpoint)
        if code != 200 or not isinstance(payload, dict):
            return _result(
                "unknown", endpoint, f"Workable account unavailable (HTTP {code or 'error'})."
            )
        codes = {
            str(row.get("shortcode") or "").upper()
            for row in payload.get("jobs", [])
            if isinstance(row, dict)
        }
        if posting_id and posting_id.upper() in codes:
            return _result("open", endpoint, "Shortcode is listed on the Workable account.")
        if posting_id:
            return _result(
                "closed", endpoint, "Workable account loaded and no longer lists this shortcode."
            )
        return _result("unknown", endpoint, "No Workable shortcode to match.")
    if provider == "personio":
        endpoint = f"https://{slug}.jobs.personio.de/xml"
        code, payload = await _status_of(client, endpoint, text=True)
        if code != 200 or not isinstance(payload, str):
            return _result(
                "unknown", endpoint, f"Personio feed unavailable (HTTP {code or 'error'})."
            )
        try:
            ids = {node.text.strip() for node in ET.fromstring(payload).iter("id") if node.text}
        except ET.ParseError:
            return _result("unknown", endpoint, "Personio feed could not be parsed.")
        if posting_id and posting_id in ids:
            return _result("open", endpoint, "Position id is listed in the Personio XML feed.")
        if posting_id:
            return _result(
                "closed", endpoint, "Personio feed loaded and no longer lists this position."
            )
        return _result("unknown", endpoint, "No Personio position id to match.")
    return _result("unknown", url, f"Unsupported ATS provider: {provider}.")


async def fetch_greenhouse_questions(slug: str, job_id: str) -> list[dict[str, Any]]:
    """Application questions for a Greenhouse posting via the documented Job Board API.

    Returns a list of ``{label, name, type, required, options}``; [] when unavailable.
    """
    if not _valid_slug(slug) or not str(job_id).isdigit():
        return []
    client = _AtsClient()
    endpoint = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job_id}"
    code, payload = await _status_of(client, endpoint, params={"questions": "true"})
    if code != 200 or not isinstance(payload, dict):
        return []
    questions: list[dict[str, Any]] = []
    for group in ("questions", "location_questions", "compliance"):
        for question in payload.get(group) or []:
            if not isinstance(question, dict):
                continue
            label = str(question.get("label") or question.get("description") or "")[:500]
            nested = question.get("questions") if group == "compliance" else None
            entries = nested if isinstance(nested, list) else [question]
            for entry in entries:
                for field in entry.get("fields") or []:
                    if not isinstance(field, dict):
                        continue
                    questions.append(
                        {
                            "label": str(entry.get("label") or label)[:500],
                            "name": str(field.get("name") or "")[:200],
                            "type": str(field.get("type") or "")[:60],
                            "required": bool(entry.get("required", question.get("required"))),
                            "options": [
                                str(value.get("label") or value.get("value") or "")[:200]
                                for value in (field.get("values") or [])
                                if isinstance(value, dict)
                            ],
                            "group": group,
                        }
                    )
    return questions


# ---------------------------------------------------------------------------
# Company-first verification of aggregator listings.
COMPANY_SUFFIXES = re.compile(
    r"\b(?:inc|llc|ltd|limited|gmbh|ag|sa|bv|pty|corp|corporation|co|company|plc|pvt|private|"
    r"technologies|technology|labs|operations|group|holdings|hq)\b\.?",
    re.I,
)


def _normalize_title(value: str) -> str:
    value = re.sub(r"\([^)]*\)|\|.*$", " ", value or "")
    return " ".join(re.findall(r"[a-z0-9+#]+", value.casefold()))


def candidate_board_slugs(company: str) -> list[str]:
    """Board names an employer would plausibly use. Only *verified* by an exact title match."""
    base = COMPANY_SUFFIXES.sub(" ", re.sub(r"\(.*?\)|https?://\S+", " ", company or ""))
    words = re.findall(r"[a-z0-9]+", base.casefold())
    if not words:
        return []
    slugs = ["".join(words), "-".join(words)]
    return [slug for slug in dict.fromkeys(slugs) if 2 <= len(slug) <= 60 and SLUG.fullmatch(slug)]


async def find_official_posting(company: str, title: str) -> dict[str, str] | None:
    """Look for the same vacancy on the employer's own public ATS board.

    A board is accepted only when its public posting API lists a job whose normalized
    title equals the aggregator listing's title. Returns the official posting URL, the
    apply URL, the board and evidence, or None. Never guesses beyond that check.
    """
    wanted = _normalize_title(title)
    if not wanted:
        return None
    client = _AtsClient()
    for slug in candidate_board_slugs(company):
        probes = (
            ("greenhouse", f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", {"content": "true"}),
            ("lever", f"https://api.lever.co/v0/postings/{slug}", {"mode": "json"}),
            ("ashby", f"https://api.ashbyhq.com/posting-api/job-board/{slug}", None),
        )
        for provider, endpoint, params in probes:
            code, payload = await _status_of(client, endpoint, params=params)
            if code != 200 or payload is None:
                continue
            from job_hunter.sources.base import strip_html

            if provider == "greenhouse":
                rows = payload.get("jobs", []) if isinstance(payload, dict) else []
                pairs = [
                    (row.get("title", ""), row.get("absolute_url", ""), row.get("absolute_url", ""),
                     (row.get("location") or {}).get("name", ""), strip_html(row.get("content")), "")
                    for row in rows
                ]
            elif provider == "lever":
                rows = payload if isinstance(payload, list) else []
                pairs = [
                    (row.get("text", ""), row.get("hostedUrl", ""), row.get("applyUrl") or row.get("hostedUrl", ""),
                     str((row.get("categories") or {}).get("location") or ""),
                     str(row.get("descriptionPlain") or strip_html(row.get("description"))),
                     str(row.get("workplaceType") or ""))
                    for row in rows
                ]
            else:
                rows = payload.get("jobs", []) if isinstance(payload, dict) else []
                pairs = [
                    (row.get("title", ""), row.get("jobUrl", ""), row.get("applyUrl") or row.get("jobUrl", ""),
                     str(row.get("location") or ""), str(row.get("descriptionPlain") or ""),
                     "remote" if row.get("isRemote") else str(row.get("workplaceType") or ""))
                    for row in rows
                    if row.get("isListed", True)
                ]
            for posting_title, posting_url, apply_url, location, content, workplace in pairs:
                if posting_url and _normalize_title(posting_title) == wanted:
                    return {
                        "provider": provider,
                        "slug": slug,
                        "posting_url": str(posting_url),
                        "application_url": str(apply_url or posting_url),
                        "title": str(posting_title),
                        "location": str(location)[:500],
                        "content": str(content)[:20000],
                        "workplace": str(workplace),
                        "evidence": f"{provider} board '{slug}' lists '{posting_title}' ({endpoint}).",
                        "checked_at": datetime.now(UTC).isoformat(),
                    }
    return None
