"""Employer ATS detection, official-vacancy verification and application questions.

Company-first discovery: when an aggregator listing points at an employer's ATS board
(Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Personio), the board identifies
the actual employer, the official vacancy can be re-checked on the ATS, and the board can
be added to future scans. Only documented public posting endpoints are used.
"""

from __future__ import annotations

import asyncio
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from job_hunter.sources.api_sources import WORKABLE_UNPUBLISHED, _HttpSource, workable_location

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
#
# An aggregator listing is linked to an employer board only when that board's public
# posting API lists a job with the same title. Board names are either already known for the
# company (registered from its website or an earlier match) or derived from the company name;
# a derived name is never trusted on its own: the title must match, and where the board
# reports an employer name that name must match too.
OFFICIAL_LOOKUP_VERSION = 2
LOOKUP_PROVIDERS = ("greenhouse", "lever", "ashby", "smartrecruiters", "workable", "personio")
LEGAL_SUFFIXES = re.compile(
    r"\b(?:inc|llc|ltd|limited|gmbh|ag|sa|bv|pty|corp|corporation|co|company|plc|pvt|private)\b\.?",
    re.I,
)
COMPANY_SUFFIXES = re.compile(
    r"\b(?:inc|llc|ltd|limited|gmbh|ag|sa|bv|pty|corp|corporation|co|company|plc|pvt|private|"
    r"technologies|technology|labs|operations|group|holdings|hq)\b\.?",
    re.I,
)
SALARY_FRAGMENT = re.compile(
    r"(?:\bup\s*to\b|\bupto\b)?\s*[$€£₹]\s*\d[\d,.]*\s*[km]?\b(?:\s*/\s*(?:hr|hour|h|yr|year|month|mo)\b)?",
    re.I,
)
# Words that describe the arrangement rather than the role. Dropped only for the relaxed
# comparison, which must also be unambiguous on the board. Places are never dropped.
ARRANGEMENT_WORDS = {"remote", "fully", "hybrid", "worldwide", "anywhere", "global", "wfh", "100"}
BoardCache = dict[tuple[str, str], "dict[str, Any] | None"]


def _normalize_title(value: str) -> str:
    value = re.sub(r"\([^)]*\)|\|.*$", " ", value or "")
    return " ".join(re.findall(r"[a-z0-9+#]+", value.casefold()))


def _relaxed_title(value: str) -> str:
    value = SALARY_FRAGMENT.sub(" ", re.sub(r"\|.*$", " ", value or ""))
    return " ".join(token for token in _normalize_title(value).split() if token not in ARRANGEMENT_WORDS)


def _company_words(value: str, pattern: re.Pattern[str] = COMPANY_SUFFIXES) -> list[str]:
    cleaned = re.sub(r"\(.*?\)|https?://\S+", " ", value or "")
    return re.findall(r"[a-z0-9]+", pattern.sub(" ", cleaned).casefold())


def same_employer(company: str, board_name: str) -> bool:
    """True when a board's reported employer name is the listing's company."""
    a, b = "".join(_company_words(company)), "".join(_company_words(board_name))
    if not a or not b:
        return False
    if a == b:
        return True
    shorter, longer = sorted((a, b), key=len)
    return len(shorter) >= 4 and longer.startswith(shorter)


def candidate_board_slugs(company: str) -> list[str]:
    """Board names an employer would plausibly use. Only *verified* by an exact title match."""
    slugs: list[str] = []
    for words in (_company_words(company), _company_words(company, LEGAL_SUFFIXES)):
        if words:
            slugs.extend(("".join(words), "-".join(words)))
    return [slug for slug in dict.fromkeys(slugs) if 2 <= len(slug) <= 60 and SLUG.fullmatch(slug)]


def _posting(
    title: Any, posting_url: Any, application_url: Any = "", location: Any = "",
    content: Any = "", workplace: Any = "", ref: Any = "",
) -> dict[str, str]:
    return {
        "title": str(title or ""),
        "posting_url": str(posting_url or ""),
        "application_url": str(application_url or posting_url or ""),
        "location": str(location or "")[:500],
        "content": str(content or "")[:20000],
        "workplace": str(workplace or ""),
        "ref": str(ref or ""),
    }


TRANSIENT_BOARD: dict[str, Any] = {"endpoint": "", "board_name": "", "postings": [], "transient": True}


def _unavailable(code: int) -> dict[str, Any] | None:
    """None when the board does not exist; a transient marker for errors worth retrying."""
    return TRANSIENT_BOARD if code == 0 or code == 429 or code >= 500 else None


async def _load_board(client: _AtsClient, provider: str, slug: str, title: str) -> dict[str, Any] | None:
    """Fetch one public board as {"endpoint", "board_name", "postings"}; None if unavailable."""
    from job_hunter.sources.base import strip_html

    if provider == "greenhouse":
        endpoint = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
        code, payload = await _status_of(client, endpoint, params={"content": "true"})
        if code != 200 or not isinstance(payload, dict):
            return _unavailable(code)
        postings = [
            _posting(row.get("title"), row.get("absolute_url"), row.get("absolute_url"),
                     (row.get("location") or {}).get("name", ""), strip_html(row.get("content")))
            for row in payload.get("jobs", []) if isinstance(row, dict)
        ]
        return {"endpoint": endpoint, "board_name": "", "postings": postings}
    if provider == "lever":
        endpoint = f"https://api.lever.co/v0/postings/{slug}"
        code, payload = await _status_of(client, endpoint, params={"mode": "json"})
        if code != 200 or not isinstance(payload, list):
            return _unavailable(code)
        postings = [
            _posting(row.get("text"), row.get("hostedUrl"), row.get("applyUrl") or row.get("hostedUrl"),
                     (row.get("categories") or {}).get("location") or "",
                     row.get("descriptionPlain") or strip_html(row.get("description")),
                     row.get("workplaceType") or "")
            for row in payload if isinstance(row, dict)
        ]
        return {"endpoint": endpoint, "board_name": "", "postings": postings}
    if provider == "ashby":
        endpoint = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
        code, payload = await _status_of(client, endpoint)
        if code != 200 or not isinstance(payload, dict):
            return _unavailable(code)
        postings = [
            _posting(row.get("title"), row.get("jobUrl"), row.get("applyUrl") or row.get("jobUrl"),
                     row.get("location") or "", row.get("descriptionPlain") or "",
                     "remote" if row.get("isRemote") else row.get("workplaceType") or "")
            for row in payload.get("jobs", []) if isinstance(row, dict) and row.get("isListed", True)
        ]
        return {"endpoint": endpoint, "board_name": "", "postings": postings}
    if provider == "smartrecruiters":
        endpoint = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
        query = _relaxed_title(title) or _normalize_title(title)
        code, payload = await _status_of(client, endpoint, params={"q": query[:200], "limit": 100})
        if code != 200 or not isinstance(payload, dict):
            return _unavailable(code)
        rows = [row for row in payload.get("content", []) if isinstance(row, dict)]
        names = {str((row.get("company") or {}).get("name") or "") for row in rows} - {""}
        postings = []
        for row in rows:
            location = row.get("location") or {}
            posting_id = str(row.get("id") or "")
            if not posting_id.isdigit():
                continue
            workplace = "remote" if location.get("remote") else "hybrid" if location.get("hybrid") else ""
            postings.append(
                _posting(row.get("name"), f"https://jobs.smartrecruiters.com/{slug}/{posting_id}", "",
                         location.get("fullLocation") or "", "", workplace, posting_id)
            )
        return {"endpoint": endpoint, "board_name": next(iter(names)) if len(names) == 1 else "", "postings": postings}
    if provider == "workable":
        # The list without descriptions is small; descriptions are fetched only after a match.
        endpoint = f"https://www.workable.com/api/accounts/{slug}"
        code, payload = await _status_of(client, endpoint)
        if code != 200 or not isinstance(payload, dict):
            return _unavailable(code)
        postings = []
        for row in payload.get("jobs", []):
            if not isinstance(row, dict) or str(row.get("state") or "").casefold() in WORKABLE_UNPUBLISHED:
                continue
            postings.append(
                _posting(row.get("title"), row.get("url") or row.get("shortlink"), row.get("application_url"),
                         workable_location(row), "", "remote" if row.get("telecommuting") else "",
                         row.get("shortcode"))
            )
        return {"endpoint": endpoint, "board_name": str(payload.get("name") or ""), "postings": postings}
    if provider == "personio":
        endpoint = f"https://{slug}.jobs.personio.de/xml"
        code, payload = await _status_of(client, endpoint, params={"language": "en"}, text=True)
        if code != 200 or not isinstance(payload, str):
            return _unavailable(code)
        try:
            root = ET.fromstring(payload)
        except ET.ParseError:
            return None  # not a Personio feed (e.g. a redirect to a marketing page)
        postings, names = [], set()
        for row in root.iter("position"):
            position_id = (row.findtext("id") or "").strip()
            if not position_id.isdigit():
                continue
            names.add((row.findtext("subcompany") or "").strip())
            offices = [row.findtext("office") or ""] + [
                node.text or "" for node in row.findall("./additionalOffices/office")
            ]
            text = "\n\n".join(
                strip_html(node.findtext("value")) for node in row.findall("./jobDescriptions/jobDescription")
            )
            location = "; ".join(office.strip() for office in offices if office.strip())
            postings.append(
                _posting(row.findtext("name"), f"https://{slug}.jobs.personio.de/job/{position_id}?language=en",
                         "", location, text, "remote" if "remote" in location.casefold() else "")
            )
        names.discard("")
        return {"endpoint": endpoint, "board_name": next(iter(names)) if len(names) == 1 else "", "postings": postings}
    return None


DETAILS_TIMEOUT_SECONDS = 60.0


async def _workable_descriptions(client: _AtsClient, slug: str) -> dict[str, str] | None:
    """Shortcode -> description for one Workable account (the widget API has no per-job call)."""
    from job_hunter.sources.base import strip_html

    endpoint = f"https://www.workable.com/api/accounts/{slug}"
    code, payload = await _status_of(client, endpoint, params={"details": "true"})
    if code != 200 or not isinstance(payload, dict):
        return None
    return {
        str(row.get("shortcode")).upper(): strip_html(row.get("description"))[:20000]
        for row in payload.get("jobs", [])
        if isinstance(row, dict) and row.get("shortcode")
    }


async def _workable_details(
    client: _AtsClient, slug: str, posting: dict[str, str], cache: BoardCache
) -> dict[str, str] | None:
    if not posting["ref"]:
        return None
    key = ("workable_descriptions", slug)
    if key not in cache:
        cache[key] = await _workable_descriptions(client, slug)
    descriptions = cache[key]
    text = (descriptions or {}).get(posting["ref"].upper())
    return {**posting, "content": text} if text else None


async def _smartrecruiters_details(
    client: _AtsClient, slug: str, posting: dict[str, str], cache: BoardCache
) -> dict[str, str] | None:
    """Fill in a SmartRecruiters match from the posting endpoint (text, URLs, location)."""
    from job_hunter.sources.base import strip_html

    endpoint = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{posting['ref']}"
    code, payload = await _status_of(client, endpoint)
    if code != 200 or not isinstance(payload, dict):
        return None
    sections = ((payload.get("jobAd") or {}).get("sections") or {})
    text = "\n\n".join(
        strip_html(section.get("text")) for section in sections.values() if isinstance(section, dict)
    )
    location = payload.get("location") or {}
    posting_url = str(payload.get("postingUrl") or posting["posting_url"])
    return {
        **posting,
        "posting_url": posting_url,
        "application_url": str(payload.get("applyUrl") or posting_url),
        "location": str(location.get("fullLocation") or posting["location"])[:500],
        "content": text[:20000],
    }


BOARD_TIMEOUT_SECONDS = 20.0


async def _load_board_bounded(client: _AtsClient, provider: str, slug: str, title: str) -> dict[str, Any] | None:
    """A slow or hanging board host counts as unavailable instead of stalling the scan."""
    try:
        return await asyncio.wait_for(_load_board(client, provider, slug, title), BOARD_TIMEOUT_SECONDS)
    except TimeoutError:
        return TRANSIENT_BOARD


DETAIL_FETCHERS = {"smartrecruiters": _smartrecruiters_details, "workable": _workable_details}


def _choose(postings: list[dict[str, str]], title: str) -> tuple[dict[str, str], str] | None:
    wanted, relaxed = _normalize_title(title), _relaxed_title(title)
    exact = [row for row in postings if row["posting_url"] and _normalize_title(row["title"]) == wanted]
    if len(exact) == 1:
        return exact[0], "exact"
    if exact:
        # Same title in several places: only an unambiguous India posting is preferred; otherwise
        # the first is used and eligibility is judged on its own text (never assumed).
        india = [row for row in exact if "india" in row["location"].casefold()]
        return (india[0], "exact") if len(india) == 1 else (exact[0], f"exact_first_of_{len(exact)}")
    loose = [row for row in postings if row["posting_url"] and relaxed and _relaxed_title(row["title"]) == relaxed]
    if len(loose) == 1:
        return loose[0], "relaxed"
    return None


async def find_official_posting(
    company: str,
    title: str,
    *,
    known_boards: list[tuple[str, str]] | None = None,
    cache: BoardCache | None = None,
    report: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Look for the same vacancy on the employer's own public ATS board.

    Boards already known for this company are checked first, then boards named after the
    company on Greenhouse, Lever, Ashby, SmartRecruiters, Workable and Personio. A board is
    accepted only when its public posting API lists a job with the same normalized title
    (or, unambiguously, the same title without arrangement words or pay) and, where the
    board reports an employer name, that name matches. Returns the official posting URL,
    apply URL, the employer's location and text, the board and evidence; otherwise None.
    ``report`` (optional) receives ``boards_checked`` and ``transient_failures`` so a miss
    caused by network errors is not treated as a confirmed absence.
    """
    if not _normalize_title(title):
        return None
    client = _AtsClient()
    cache = cache if cache is not None else {}
    known = [(p, s) for p, s in (known_boards or []) if p in LOOKUP_PROVIDERS and _valid_slug(s)]
    rounds: list[list[tuple[str, str]]] = [known] if known else []
    rounds += [[(provider, slug) for provider in LOOKUP_PROVIDERS] for slug in candidate_board_slugs(company)]
    query = _relaxed_title(title) or _normalize_title(title)

    def key(provider: str, slug: str) -> tuple[str, str]:
        # SmartRecruiters is searched by title, so its result is cached per query.
        return (provider, f"{slug}?q={query}") if provider == "smartrecruiters" else (provider, slug)

    seen: set[tuple[str, str]] = set()
    for probes in rounds:
        probes = [probe for probe in probes if probe not in seen]
        seen.update(probes)
        missing = [probe for probe in probes if key(*probe) not in cache]
        if missing:
            loaded = await asyncio.gather(*(_load_board_bounded(client, p, s, title) for p, s in missing))
            cache.update(zip((key(*probe) for probe in missing), loaded, strict=True))
        for provider, slug in probes:
            board = cache.get(key(provider, slug))
            if report is not None:
                report["boards_checked"] = report.get("boards_checked", 0) + 1
                if board and board.get("transient"):
                    report["transient_failures"] = report.get("transient_failures", 0) + 1
            if not board or board.get("transient"):
                continue
            choice = _choose(board["postings"], title)
            if choice is None:
                continue
            posting, match = choice
            board_name = board.get("board_name") or ""
            if board_name and not same_employer(company, board_name):
                continue
            if provider in DETAIL_FETCHERS:
                # The employer's own text is required: without it the listing would be judged on a
                # mix of official location and aggregator text. A failure here is retryable.
                try:
                    detailed = await asyncio.wait_for(
                        DETAIL_FETCHERS[provider](client, slug, posting, cache), DETAILS_TIMEOUT_SECONDS
                    )
                except TimeoutError:
                    detailed = None
                if detailed is None:
                    if report is not None:
                        report["transient_failures"] = report.get("transient_failures", 0) + 1
                    return None
                posting = detailed
            named = f" (board employer: {board_name})" if board_name else ""
            return {
                "provider": provider,
                "slug": slug,
                "posting_url": posting["posting_url"],
                "application_url": posting["application_url"] or posting["posting_url"],
                "title": posting["title"],
                "location": posting["location"],
                "content": posting["content"],
                "workplace": posting["workplace"],
                "match": match,
                "board_source": "known" if (provider, slug) in known else "company_name",
                # The employer name the board's own API reports ("" when it reports none); used
                # later to verify that the board belongs to this employer.
                "board_name": board_name,
                "board_size": len(board["postings"]),
                "evidence": f"{provider} board '{slug}' lists '{posting['title']}' "
                f"({match} title match{named}; {board['endpoint']}).",
                "checked_at": datetime.now(UTC).isoformat(),
            }
    return None
