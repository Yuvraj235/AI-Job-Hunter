from __future__ import annotations

import asyncio
import functools
import json
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import (
    parse_qsl,
    quote,
    quote_plus,
    urlencode,
    urlparse,
    urlsplit,
    urlunparse,
    urlunsplit,
)

import httpx
from bs4 import BeautifulSoup

from job_hunter.config import get_settings
from job_hunter.posting_integrity import remove_hidden_elements
from job_hunter.posting_integrity import visible_text as visible_page_text
from job_hunter.schemas import JobInput
from job_hunter.sources.base import SourceFetchResult, strip_html

USER_AGENT = "YuvrajAIJobHunter/0.1 (+local personal job research; source attribution preserved)"
AI_ROLE_TERMS = re.compile(
    r"\b(ai|artificial intelligence|machine learning|ml|deep learning|llm|large language models?|nlp|computer vision|data scientist|mlops|generative ai|rag)\b",
    re.I,
)
POSTING_EMAIL = re.compile(
    r"\b(?:apply|email|send (?:your )?(?:cv|resume)|contact)\b[^@\n]{0,160}?([A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,})",
    re.I,
)
PUBLIC_URL = re.compile(r"https?://[^\s<>\"']+", re.I)
HIRING_LINK_CONTEXT = re.compile(r"\b(?:apply|application|careers?|job|role)\b", re.I)
NON_EMPLOYER_HOSTS = (
    "linkedin.com",
    "indeed.com",
    "wellfound.com",
    "remotive.com",
    "adzuna.com",
    "adzuna.co.uk",
    "jobicy.com",
    "arbeitnow.com",
    "startup.jobs",
    "ycombinator.com",
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "smartrecruiters.com",
    "workable.com",
    "personio.de",
    "myworkdayjobs.com",
    "workdayjobs.com",
    "himalayas.app",
    "remoteok.com",
    "remoteok.io",
    "weworkremotely.com",
    "workingnomads.com",
    "news.ycombinator.com",
    "glassdoor.com",
    "ziprecruiter.com",
    "monster.com",
    "naukri.com",
)
HN_SEEKING = re.compile(
    r"^\s*(?:seeking\s+(?:work|freelanc\w*|contract\w*|employment)|wants\s+to\s+be\s+hired|"
    r"looking\s+for\s+work)\b",
    re.I,
)
HN_ROLE_WORDS = re.compile(
    r"\b(?:engineers?|scientists?|developers?|researchers?|lead|manager|architect|founding|"
    r"head of|intern(?:ship)?|analyst|specialist|programmer|sre|devops|mlops)\b",
    re.I,
)
HN_LOCATION_WORDS = re.compile(
    r"\b(?:remote|onsite|on-site|on site|hybrid|in-office|in office|worldwide|anywhere|global|"
    r"relocation|visa|india|usa?|united states|uk|united kingdom|europe|eu|emea|apac|latam|"
    r"americas|canada|toronto|vancouver|montreal|london|berlin|munich|paris|amsterdam|"
    r"netherlands|germany|france|spain|madrid|barcelona|lisbon|portugal|dublin|ireland|zurich|"
    r"switzerland|stockholm|sweden|denmark|copenhagen|norway|oslo|finland|helsinki|poland|warsaw|"
    r"singapore|tokyo|japan|seoul|korea|taiwan|taipei|china|shanghai|beijing|hong kong|sydney|"
    r"melbourne|australia|new zealand|dubai|uae|israel|tel aviv|bangalore|bengaluru|mumbai|"
    r"delhi|hyderabad|pune|chennai|noida|gurgaon|gurugram|nyc|new york|sf|san francisco|"
    r"bay area|seattle|boston|austin|chicago|los angeles|la|denver|atlanta|miami|utc|est|pst|"
    r"cet|timezone|time zone)\b",
    re.I,
)
HN_TECH_WORDS = re.compile(
    r"\b(?:python|pytorch|tensorflow|jax|aws|gcp|azure|react|typescript|javascript|golang|go|"
    r"rust|kubernetes|k8s|docker|sql|postgres(?:ql)?|java|kotlin|swift|c\+\+|c#|node(?:\.js)?|"
    r"ruby|rails|django|fastapi|spark|kafka|terraform|llms?|rag|langchain|cuda|scala|elixir|"
    r"php|vue|angular|next\.js|graphql|redis|mongodb|snowflake|airflow|dbt)\b",
    re.I,
)
HN_URL_IN_COMPANY = re.compile(r"\(\s*https?://[^)]*\)|https?://\S+", re.I)


def _published(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, UTC)
        except (ValueError, OSError):
            return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
    except ValueError:
        return None


def _ats_subdomain(value: str) -> str:
    subdomain = value.strip().casefold()
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", subdomain):
        raise ValueError("ATS account slug must be a plain subdomain without URL characters.")
    return subdomain


def _remote_hint(*values: Any) -> str:
    text = " ".join(str(value or "") for value in values).casefold()
    if any(word in text for word in ("hybrid", "remote-first")):
        return "hybrid" if "hybrid" in text else "remote"
    if any(word in text for word in ("remote", "work from anywhere", "distributed")):
        return "remote"
    return "unknown"


def _company_tokens(company: str) -> set[str]:
    return {
        token
        for token in re.findall(r"[a-z0-9]+", company.casefold())
        if len(token) >= 4 and token not in {"company", "group", "software", "technology"}
    }


def _is_non_employer_host(host: str) -> bool:
    host = host.casefold().rstrip(".")
    return any(host == domain or host.endswith(f".{domain}") for domain in NON_EMPLOYER_HOSTS)


def employer_homepage(url: str, company: str) -> str:
    """Return the employer homepage for ``url`` only when its host matches the company name.

    Used for employer-supplied website links on aggregator listings. Job boards, ATS hosts,
    credentials, non-standard ports and hosts unrelated to the employer name are rejected.
    """
    try:
        parsed = urlparse(str(url or "").strip())
        host = (parsed.hostname or "").casefold().rstrip(".")
        port = parsed.port
    except ValueError:
        return ""
    if (
        parsed.scheme not in {"http", "https"}
        or not host
        or parsed.username
        or parsed.password
        or port not in {None, 80, 443}
        or _is_non_employer_host(host)
    ):
        return ""
    host_labels = re.findall(r"[a-z0-9]+", host.removeprefix("www."))
    if not _company_tokens(company).intersection(host_labels):
        return ""
    return urlunparse((parsed.scheme, host, "/", "", "", ""))


def _startupjobs_location(raw_description: str) -> tuple[str, str, str]:
    """Parse the trailing "Remote, India · $X – $Y per year" line of a Startup Jobs item.

    Returns (location, country, salary_text); empty strings when the last line is not a
    recognisable location line. The country is the text after the last comma.
    """
    text = raw_description or ""
    if "<" in text and ">" in text:
        text = visible_page_text(text, "\n")[0]
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return "", "", ""
    last = lines[-1]
    location, _, salary = (part.strip() for part in last.partition(" · "))
    if not location or len(location) > 60:
        return "", "", ""
    is_remote_line = bool(re.fullmatch(r"Remote(?:,\s*[^.!?]+)?", location, re.I))
    is_place_line = bool(
        re.fullmatch(r"[A-Z][\w .'’()-]*(?:,\s*[\w .'’()-]+)+", location)
    ) and not re.search(r"[.!?]$", location.removesuffix("U.S.").removesuffix("U.K."))
    if not (is_remote_line or is_place_line):
        return "", "", ""
    country = location.rsplit(",", 1)[1].strip() if "," in location else ""
    return location, country, salary


def _hn_header(raw_comment: str) -> str:
    """The first line/paragraph of an HN comment: the conventional `Company | Role | …` header."""
    for chunk in re.split(r"<p>|</p>|<br\s*/?>|\n", raw_comment, flags=re.I):
        text = strip_html(chunk).strip()
        if text:
            return text
    return ""


def _clean_hn_company(value: str) -> str:
    cleaned = HN_URL_IN_COMPANY.sub(" ", value)
    cleaned = re.sub(r"\(\s*\)", " ", cleaned)
    return re.sub(r"\s{2,}", " ", cleaned).strip(" -–—:,")


def _looks_like_tech_stack(value: str) -> bool:
    return value.count(",") >= 2 and len(HN_TECH_WORDS.findall(value)) >= 2


def _hn_is_location(value: str) -> bool:
    return bool(
        HN_LOCATION_WORDS.search(value) or re.search(r"\([A-Za-z ,/:]+\)", value)
    ) and not _looks_like_tech_stack(value)


def _hn_fields(header: str) -> tuple[str, str, str, bool] | None:
    """Return (company, title, location, title_from_role_field) from an HN header.

    Returns None for non-job posts such as "SEEKING WORK" comments.
    """
    fields = [field.strip() for field in header.split("|")]
    fields = [field for field in fields if field]
    if len(fields) < 2 or HN_SEEKING.search(fields[0]):
        return None
    company = _clean_hn_company(fields[0])
    rest = fields[1:]
    plain = [field for field in rest if not _looks_like_tech_stack(field)]
    role_field = next((field for field in plain if HN_ROLE_WORDS.search(field)), "")
    title = (
        role_field
        or next(
            (
                field
                for field in plain
                if AI_ROLE_TERMS.search(field) and not _hn_is_location(field)
            ),
            "",
        )
        or next((field for field in plain if not _hn_is_location(field)), "")
        or rest[0]
    )
    location = next((field for field in rest if field != title and _hn_is_location(field)), "")
    return company, title, location, bool(role_field)


def _explicit_employer_hiring_link(raw_comment: str, company: str) -> tuple[str, str]:
    """Keep direct hiring links only when their public host matches the employer name."""
    soup = BeautifulSoup(raw_comment, "html.parser")
    remove_hidden_elements(soup)  # a hidden link is never treated as the employer's
    visible_text = soup.get_text(" ", strip=True)
    company_tokens = _company_tokens(company)
    candidates: list[tuple[str, str]] = []
    for match in PUBLIC_URL.finditer(visible_text):
        context = visible_text[max(0, match.start() - 120) : match.start()]
        if HIRING_LINK_CONTEXT.search(context):
            candidates.append((match.group(0).rstrip(".,;:!)]}"), context))
    for link in soup.find_all("a", href=True):
        href = str(link.get("href") or "").strip()
        label = link.get_text(" ", strip=True)
        parent_text = link.parent.get_text(" ", strip=True) if link.parent else label
        context = f"{parent_text} {label}"
        if href.startswith(("https://", "http://")) and HIRING_LINK_CONTEXT.search(context):
            candidates.append((href.rstrip(".,;:!)]}"), context))

    for value, _context in candidates:
        try:
            parsed = urlparse(value)
            host = (parsed.hostname or "").casefold().rstrip(".")
            port = parsed.port
        except ValueError:
            continue
        if (
            parsed.scheme not in {"http", "https"}
            or not host
            or parsed.username
            or parsed.password
            or port not in {None, 80, 443}
            or any(host == domain or host.endswith(f".{domain}") for domain in NON_EMPLOYER_HOSTS)
        ):
            continue
        host_labels = re.findall(r"[a-z0-9]+", host.removeprefix("www."))
        if not company_tokens.intersection(host_labels):
            continue
        company_url = urlunparse((parsed.scheme, host, "/", "", "", ""))
        application_url = ""
        if not any(marker in value for marker in ("...", "…")):
            application_url = urlunparse(
                (parsed.scheme, parsed.netloc, parsed.path or "/", "", parsed.query, "")
            )
        return company_url, application_url
    return "", ""


def _jobicy(raw: dict[str, Any]) -> JobInput | None:
    title = raw.get("jobTitle") or raw.get("title")
    company = raw.get("companyName") or raw.get("company")
    url = raw.get("url") or raw.get("jobUrl")
    if not title or not company or not url:
        return None
    return JobInput(
        source="jobicy",
        source_job_id=str(raw.get("id") or url),
        title=str(title),
        company=str(company),
        location=str(raw.get("jobGeo") or raw.get("location") or "Remote; geography unspecified"),
        country=str(raw.get("jobGeo") or ""),
        remote_type="remote",
        job_type=", ".join(raw.get("jobType") or [])
        if isinstance(raw.get("jobType"), list)
        else str(raw.get("jobType") or ""),
        language=str(raw.get("language") or ""),
        description=strip_html(raw.get("jobDescription") or raw.get("description")),
        source_url=str(url),
        application_url=str(raw.get("applyUrl") or ""),
        company_url=str(raw.get("companyWebsite") or raw.get("companyUrl") or ""),
        posted_at=_published(raw.get("pubDate") or raw.get("publishedAt")),
        industry=", ".join(raw.get("jobIndustry") or [])
        if isinstance(raw.get("jobIndustry"), list)
        else str(raw.get("jobIndustry") or ""),
        metadata={
            "attribution": "Jobicy",
            "salary_min": raw.get("annualSalaryMin"),
            "salary_max": raw.get("annualSalaryMax"),
            "salary_currency": raw.get("salaryCurrency"),
            "source_api": "public",
        },
    )


def _remotive(raw: dict[str, Any]) -> JobInput | None:
    title = raw.get("title")
    company = raw.get("company_name")
    source_url = raw.get("url")
    if not title or not company or not source_url:
        return None
    tags = raw.get("tags") or []
    return JobInput(
        source="remotive",
        source_job_id=str(raw.get("id") or source_url),
        title=str(title),
        company=str(company),
        location=str(raw.get("candidate_required_location") or "Remote; geography unspecified"),
        country=str(raw.get("candidate_required_location") or ""),
        remote_type="remote",
        job_type=str(raw.get("job_type") or ""),
        language=str(raw.get("language") or ""),
        description=strip_html(raw.get("description")),
        source_url=str(source_url),
        # This is Remotive's listing page, not a verified employer application URL.
        application_url="",
        company_url=str(raw.get("company_url") or ""),
        posted_at=_published(raw.get("publication_date")),
        industry=str(raw.get("category") or ""),
        metadata={
            "attribution": "Remotive",
            "tags": tags,
            "salary": raw.get("salary") or "",
            "notice": "Remotive API listings may be delayed by 24 hours.",
        },
    )


ADZUNA_COUNTRIES = {
    "in": "India",
    "gb": "United Kingdom",
    "us": "United States",
    "de": "Germany",
    "nl": "Netherlands",
    "ca": "Canada",
    "au": "Australia",
    "sg": "Singapore",
}


def _redact_adzuna_text(value: Any, app_id: str, app_key: str) -> str:
    """Remove API credentials from exception text and URLs before they can be persisted."""
    text = str(value or "")
    for secret in (app_id, app_key):
        if not secret:
            continue
        for variant in {secret, quote(secret, safe=""), quote_plus(secret)}:
            if variant:
                text = text.replace(variant, "[REDACTED]")
    # HTTP client exceptions commonly include the full request URL, including the credential
    # query parameters required by Adzuna's documented API.
    return re.sub(r"(?i)([?&](?:app_id|app_key)=)[^&#\s\"']+", r"\1[REDACTED]", text)


def _adzuna_redirect_url(value: Any, app_id: str, app_key: str) -> str:
    """Keep Adzuna's credited redirect listing URL, without credentials or URL user-info."""
    try:
        parsed = urlsplit(str(value or "").strip())
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            return ""
        # A listing URL must not carry API credentials even if a malformed/mock response echoes them.
        query = urlencode([
            (key, item) for key, item in parse_qsl(parsed.query, keep_blank_values=True)
            if key.casefold() not in {"app_id", "app_key"}
        ], doseq=True)
        safe_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, parsed.fragment))
    except ValueError:
        return ""
    return _redact_adzuna_text(safe_url, app_id, app_key)


def _adzuna(raw: dict[str, Any], country_code: str, *, app_id: str, app_key: str) -> JobInput | None:
    title = str(raw.get("title") or "").strip()[:300]
    company_data = raw.get("company")
    company = company_data.get("display_name") if isinstance(company_data, dict) else company_data
    company = str(company or "").strip()[:300]
    source_url = _adzuna_redirect_url(raw.get("redirect_url"), app_id, app_key)
    source_job_id = str(raw.get("id") or "").strip()
    if not title or not company or not source_url or not source_job_id:
        return None

    location_data = raw.get("location") if isinstance(raw.get("location"), dict) else {}
    location = str(location_data.get("display_name") or "").strip()
    area = location_data.get("area") or []
    country = str(area[0]).strip() if isinstance(area, list) and area and area[0] else ADZUNA_COUNTRIES[country_code]
    description = strip_html(raw.get("description"))
    category_data = raw.get("category")
    category = category_data.get("label") if isinstance(category_data, dict) else category_data
    job_type = ", ".join(
        str(value).strip() for value in (raw.get("contract_type"), raw.get("contract_time")) if value
    )
    return JobInput(
        source="adzuna",
        source_job_id=source_job_id,
        title=title,
        company=company,
        location=location,
        country=country,
        # Do not classify eligibility here; preserve the location and description for the
        # eligibility agent to assess from source evidence.
        remote_type="unknown",
        job_type=job_type,
        description=description,
        source_url=source_url,
        # Adzuna redirects are aggregator links, never employer application URLs.
        application_url="",
        posted_at=_published(raw.get("created")),
        industry=str(category or ""),
        metadata={
            "attribution": "Jobs by Adzuna",
            "attribution_url": source_url,
            "country_code": country_code,
            "category_tag": category_data.get("tag", "") if isinstance(category_data, dict) else "",
            "salary_min": raw.get("salary_min"),
            "salary_max": raw.get("salary_max"),
            "salary_is_predicted": raw.get("salary_is_predicted"),
        },
    )


def _arbeitnow(raw: dict[str, Any]) -> JobInput | None:
    title = raw.get("title")
    company = raw.get("company_name") or raw.get("company")
    source_url = raw.get("url") or raw.get("job_url")
    if not title or not company or not source_url:
        return None
    tags = raw.get("tags") or []
    remote_flag = bool(raw.get("remote"))
    location = str(raw.get("location") or "")
    return JobInput(
        source="arbeitnow",
        source_job_id=str(raw.get("slug") or source_url),
        title=str(title),
        company=str(company),
        location=location,
        country=location,
        remote_type="remote"
        if remote_flag
        else _remote_hint(title, location, raw.get("description")),
        job_type=str(raw.get("job_types") or raw.get("job_type") or ""),
        language=str(raw.get("language") or ""),
        description=strip_html(raw.get("description")),
        source_url=str(source_url),
        application_url=str(raw.get("apply_url") or ""),
        company_url=str(raw.get("company_url") or ""),
        posted_at=_published(raw.get("created_at") or raw.get("createdAt")),
        industry=", ".join(tags) if isinstance(tags, list) else str(tags),
        metadata={
            "attribution": "Arbeitnow",
            "remote_flag": remote_flag,
            "visa_sponsorship": raw.get("visa_sponsorship"),
        },
    )


class _HttpSource:
    name = "source"
    attribution = ""
    method = "public JSON API"
    rate_limited = False

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Wrap each adapter's fetch so every result carries method/rate-limit health data."""
        super().__init_subclass__(**kwargs)
        fetch = cls.__dict__.get("fetch")
        if fetch is None or getattr(fetch, "_health_wrapped", False):
            return

        @functools.wraps(fetch)
        async def wrapped(self, limit: int = 100) -> SourceFetchResult:
            self.rate_limited = False
            result = await fetch(self, limit)
            if not result.method:
                result.method = self.method
            result.rate_limited = bool(result.rate_limited or self.rate_limited)
            if not result.raw_count:
                result.raw_count = len(result.jobs)
            return result

        wrapped._health_wrapped = True  # type: ignore[attr-defined]
        cls.fetch = wrapped  # type: ignore[method-assign]

    async def _get_response(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        accept: str = "application/json",
    ) -> httpx.Response:
        settings = get_settings()
        attempts = max(1, settings.source_retry_attempts)
        for attempt in range(attempts):
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(settings.source_timeout_seconds),
                    follow_redirects=True,
                    headers={"User-Agent": USER_AGENT, "Accept": accept},
                ) as client:
                    response = await client.get(url, params=params)
                if response.status_code == 429:
                    self.rate_limited = True
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt + 1 < attempts:
                        retry_after = response.headers.get("Retry-After", "")
                        try:
                            delay = min(max(float(retry_after), 0), 8)
                        except ValueError:
                            delay = min(2**attempt, 8)
                        await asyncio.sleep(delay)
                        continue
                response.raise_for_status()
                return response
            except httpx.RequestError:
                if attempt + 1 >= attempts:
                    raise
                await asyncio.sleep(min(2**attempt, 8))
            except httpx.HTTPStatusError:
                raise
        raise RuntimeError("Source request failed after bounded retries.")

    async def _get_json(self, url: str, *, params: dict[str, Any] | None = None) -> Any:
        response = await self._get_response(url, params=params)
        return response.json()

    async def _get_text(self, url: str, *, params: dict[str, Any] | None = None) -> str:
        response = await self._get_response(
            url, params=params, accept="application/rss+xml, application/xml, text/xml"
        )
        return response.text


class StartupJobsSource(_HttpSource):
    name = "startupjobs"
    attribution = "Startup Jobs (RSS attribution required)"
    method = "public RSS feed"

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        try:
            feed = await self._get_text(
                "https://startup.jobs/feeds/jobs",
                params={"role": "engineering", "workplace": "remote"},
            )
            root = ET.fromstring(feed)
            results: list[JobInput] = []
            items = root.findall(".//item")[: min(limit, 50)]
            for item in items:
                title_text = item.findtext("title") or ""
                if " at " not in title_text:
                    continue
                title, company = title_text.rsplit(" at ", 1)
                url = item.findtext("link") or ""
                if (
                    not title.strip()
                    or not company.strip()
                    or not url.startswith("https://startup.jobs/")
                ):
                    continue
                raw_description = item.findtext("description") or ""
                description = strip_html(raw_description)
                if not AI_ROLE_TERMS.search(f"{title} {description}"):
                    continue
                categories = [node.text or "" for node in item.findall("category")]
                location, country, salary_text = _startupjobs_location(raw_description)
                results.append(
                    JobInput(
                        source=self.name,
                        source_job_id=item.findtext("guid") or url,
                        title=title.strip(),
                        company=company.strip(),
                        location=location or "Remote; geography unspecified",
                        country=country,
                        remote_type="remote",
                        description=description,
                        source_url=url,
                        application_url="",
                        posted_at=_published(item.findtext("pubDate")),
                        industry=", ".join(filter(None, categories)),
                        metadata={
                            "attribution": self.attribution,
                            "source_feed": "Startup Jobs RSS",
                            "location_line": location,
                            "salary_text": salary_text,
                        },
                    )
                )
            return SourceFetchResult(
                self.name,
                results,
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
                page_count=1,
                raw_count=len(items),
            )
        except Exception as exc:  # noqa: BLE001
            return SourceFetchResult(
                self.name,
                error=f"{type(exc).__name__}: {exc}",
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
            )


class HackerNewsHiringSource(_HttpSource):
    name = "hackernews"
    attribution = "Hacker News public hiring comments"
    method = "public Algolia HN Search API"
    ai_terms = AI_ROLE_TERMS

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        try:
            hiring_month = datetime.now(UTC).strftime("%B %Y")
            thread_title = f"Ask HN: Who is hiring? ({hiring_month})"
            stories = await self._get_json(
                "https://hn.algolia.com/api/v1/search_by_date",
                params={
                    "query": thread_title,
                    "tags": "story",
                    "hitsPerPage": 10,
                },
            )
            hit = next(
                (
                    row
                    for row in stories.get("hits", [])
                    if str(row.get("title") or "").casefold() == thread_title.casefold()
                ),
                None,
            )
            if not hit:
                return SourceFetchResult(
                    self.name, fetched_at=datetime.now(UTC), attribution=self.attribution
                )
            story_id = str(hit.get("objectID") or "")
            comments = await self._get_json(
                "https://hn.algolia.com/api/v1/search_by_date",
                params={"tags": f"comment,story_{story_id}", "hitsPerPage": min(limit * 3, 1000)},
            )
            results: list[JobInput] = []
            top_level = 0
            for row in comments.get("hits", []):
                if str(row.get("parent_id") or "") != story_id:
                    continue
                top_level += 1
                raw_comment = str(row.get("comment_text") or "")
                body = strip_html(raw_comment)
                header = _hn_header(raw_comment)
                parsed_fields = _hn_fields(header if "|" in header else body)
                if parsed_fields is None or not self.ai_terms.search(body):
                    continue
                company, title, location, title_from_role_field = parsed_fields
                if not company or not title or len(company) > 160 or len(title) > 240:
                    continue
                comment_id = str(row.get("objectID") or "")
                if not comment_id.isdigit():
                    continue
                source_url = f"https://news.ycombinator.com/item?id={comment_id}"
                company_url, application_url = _explicit_employer_hiring_link(raw_comment, company)
                recruiting_email_match = POSTING_EMAIL.search(body)
                results.append(
                    JobInput(
                        source=self.name,
                        source_job_id=comment_id,
                        title=title,
                        company=company,
                        location=location,
                        country=location,
                        remote_type=_remote_hint(body),
                        description=body,
                        source_url=source_url,
                        application_url=application_url,
                        company_url=company_url,
                        posted_at=_published(row.get("created_at")),
                        metadata={
                            "attribution": self.attribution,
                            "thread_title": hit.get("title", ""),
                            "title_confidence": "role_field"
                            if title_from_role_field
                            else "inferred",
                            "thread_url": f"https://news.ycombinator.com/item?id={story_id}",
                            "comment_id": comment_id,
                            "recruiting_email": (
                                recruiting_email_match.group(1).casefold()
                                if recruiting_email_match
                                else ""
                            ),
                            "recruiting_email_evidence_url": source_url,
                            "company_url_evidence_url": source_url if company_url else "",
                            "company_url_evidence_type": "employer_named_hiring_link"
                            if company_url
                            else "",
                        },
                    )
                )
                if len(results) >= min(limit, 100):
                    break
            return SourceFetchResult(
                self.name,
                results,
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
                page_count=2,
                raw_count=top_level,
            )
        except Exception as exc:  # noqa: BLE001
            return SourceFetchResult(
                self.name,
                error=f"{type(exc).__name__}: {exc}",
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
            )


class JobicySource(_HttpSource):
    name = "jobicy"
    attribution = "Jobicy"

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        try:
            payload = await self._get_json(
                "https://jobicy.com/api/jobs", params={"count": min(limit, 100)}
            )
            jobs = [_jobicy(row) for row in payload.get("jobs", []) if isinstance(row, dict)]
            return SourceFetchResult(
                self.name,
                [job for job in jobs if job],
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
            )
        except Exception as exc:  # noqa: BLE001
            return SourceFetchResult(
                self.name,
                error=f"{type(exc).__name__}: {exc}",
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
            )


class RemotiveSource(_HttpSource):
    name = "remotive"
    attribution = "Remotive"

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        try:
            payload = await self._get_json(
                "https://remotive.com/api/remote-jobs", params={"limit": min(limit, 100)}
            )
            jobs = [_remotive(row) for row in payload.get("jobs", []) if isinstance(row, dict)]
            return SourceFetchResult(
                self.name,
                [job for job in jobs if job],
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
            )
        except Exception as exc:  # noqa: BLE001
            return SourceFetchResult(
                self.name,
                error=f"{type(exc).__name__}: {exc}",
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
            )


class AdzunaSource(_HttpSource):
    """Low-volume Adzuna search, limited to one documented page per target country."""

    name = "adzuna"
    attribution = "Jobs by Adzuna"
    method = "Adzuna public Jobs Search API"
    endpoint = "https://api.adzuna.com/v1/api/jobs/{country}/search/{page}"
    query = "AI machine learning LLM remote"
    page_size = 20
    max_pages_per_country = 1
    countries = tuple(ADZUNA_COUNTRIES)

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        settings = get_settings()
        app_id = str(settings.adzuna_app_id or "").strip()
        app_key = str(settings.adzuna_app_key or "").strip()
        fetched_at = datetime.now(UTC)
        if not app_id or not app_key:
            return SourceFetchResult(
                source=self.name,
                fetched_at=fetched_at,
                attribution=self.attribution,
                method=self.method,
                skip_reason="requires key",
            )

        requested_limit = min(max(int(limit), 1), 100)
        results_per_page = min(requested_limit, self.page_size)
        country_jobs: list[list[JobInput]] = []
        errors: list[str] = []
        page_count = 0
        raw_count = 0
        for country_code in self.countries:
            page = 1
            jobs_for_country: list[JobInput] = []
            for _ in range(self.max_pages_per_country):
                endpoint = self.endpoint.format(country=country_code, page=page)
                try:
                    payload = await self._get_json(
                        endpoint,
                        params={
                            "app_id": app_id,
                            "app_key": app_key,
                            "results_per_page": results_per_page,
                            "what": self.query,
                        },
                    )
                except Exception as exc:  # noqa: BLE001 - one country's failure must not cancel the others
                    detail = _redact_adzuna_text(exc, app_id, app_key)
                    errors.append(f"{country_code}: {type(exc).__name__}: {detail}")
                    break
                page_count += 1
                rows = payload.get("results", []) if isinstance(payload, dict) else []
                if not isinstance(rows, list):
                    rows = []
                raw_count += len(rows)
                for row in rows:
                    if isinstance(row, dict):
                        job = _adzuna(row, country_code, app_id=app_id, app_key=app_key)
                        if job:
                            jobs_for_country.append(job)
                if len(rows) < results_per_page:
                    break
                page += 1
            country_jobs.append(jobs_for_country)

        # Interleave countries so the India query cannot crowd out international remote roles.
        jobs: list[JobInput] = []
        seen: set[str] = set()
        max_rows = max((len(rows) for rows in country_jobs), default=0)
        for position in range(max_rows):
            for rows in country_jobs:
                if position >= len(rows):
                    continue
                job = rows[position]
                if job.source_job_id in seen:
                    continue
                seen.add(job.source_job_id)
                jobs.append(job)
                if len(jobs) >= requested_limit:
                    break
            if len(jobs) >= requested_limit:
                break

        return SourceFetchResult(
            source=self.name,
            jobs=jobs,
            error="; ".join(errors)[:1000],
            fetched_at=fetched_at,
            attribution=self.attribution,
            page_count=page_count,
            raw_count=raw_count,
        )


class ArbeitnowSource(_HttpSource):
    name = "arbeitnow"
    attribution = "Arbeitnow"
    endpoint = "https://www.arbeitnow.com/api/job-board-api"

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        results: list[JobInput] = []
        page_count = 0
        url = self.endpoint
        params: dict[str, Any] | None = {"page": 1}
        try:
            while url and len(results) < min(limit, 100) and page_count < 10:
                payload = await self._get_json(url, params=params)
                params = None
                page_count += 1
                for row in payload.get("data", []):
                    if isinstance(row, dict):
                        job = _arbeitnow(row)
                        if job:
                            results.append(job)
                            if len(results) >= min(limit, 100):
                                break
                next_url = payload.get("links", {}).get("next") or payload.get("next_page_url")
                if next_url and urlparse(str(next_url)).netloc == "www.arbeitnow.com":
                    url = str(next_url)
                    await asyncio.sleep(0.25)
                else:
                    url = ""
            return SourceFetchResult(
                self.name,
                results,
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
                page_count=page_count,
            )
        except Exception as exc:  # noqa: BLE001
            return SourceFetchResult(
                self.name,
                results,
                error=f"{type(exc).__name__}: {exc}",
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
                page_count=page_count,
            )


class GreenhouseBoardSource(_HttpSource):
    name = "greenhouse"
    attribution = "Greenhouse job board"
    method = "public ATS posting API"

    def __init__(self, board_token: str, company_name: str = "", company_url: str = ""):
        self.board_token = board_token
        self.company_name = company_name or board_token
        self.company_url = company_url

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        try:
            payload = await self._get_json(
                f"https://boards-api.greenhouse.io/v1/boards/{self.board_token}/jobs",
                params={"content": "true"},
            )
            results = []
            for row in payload.get("jobs", [])[:limit]:
                location = row.get("location", {}).get("name", "")
                results.append(
                    JobInput(
                        source=self.name,
                        source_job_id=str(row.get("id", "")),
                        title=str(row.get("title") or ""),
                        company=self.company_name,
                        location=str(location),
                        remote_type=_remote_hint(row.get("title"), location, row.get("content")),
                        description=strip_html(row.get("content")),
                        source_url=str(row.get("absolute_url") or ""),
                        application_url=str(row.get("absolute_url") or ""),
                        company_url=self.company_url,
                        metadata={
                            "attribution": self.attribution,
                            "board_token": self.board_token,
                            "department": row.get("departments", []),
                        },
                    )
                )
            return SourceFetchResult(
                self.name, results, fetched_at=datetime.now(UTC), attribution=self.attribution
            )
        except Exception as exc:  # noqa: BLE001
            return SourceFetchResult(
                self.name,
                error=f"{type(exc).__name__}: {exc}",
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
            )


class LeverBoardSource(_HttpSource):
    name = "lever"
    attribution = "Lever job board"
    method = "public ATS posting API"

    def __init__(
        self,
        site: str,
        company_name: str = "",
        region: str = "global",
        company_url: str = "",
    ):
        self.site = site
        self.company_name = company_name or site
        self.region = "eu" if region.casefold() == "eu" else "global"
        self.company_url = company_url

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        base = "https://api.eu.lever.co" if self.region == "eu" else "https://api.lever.co"
        try:
            payload = await self._get_json(
                f"{base}/v0/postings/{self.site}", params={"mode": "json", "limit": min(limit, 100)}
            )
            results = []
            for row in payload[:limit] if isinstance(payload, list) else []:
                categories = row.get("categories") or {}
                location = str(
                    categories.get("location") or ", ".join(categories.get("allLocations") or [])
                )
                results.append(
                    JobInput(
                        source=self.name,
                        source_job_id=str(row.get("id") or ""),
                        title=str(row.get("text") or ""),
                        company=self.company_name,
                        location=location,
                        country=str(row.get("country") or ""),
                        remote_type=str(
                            row.get("workplaceType")
                            or _remote_hint(row.get("text"), location, row.get("descriptionPlain"))
                        ),
                        job_type=str(categories.get("commitment") or ""),
                        description=str(
                            row.get("descriptionPlain") or strip_html(row.get("description"))
                        ),
                        source_url=str(row.get("hostedUrl") or ""),
                        application_url=str(row.get("applyUrl") or row.get("hostedUrl") or ""),
                        company_url=self.company_url,
                        posted_at=_published(row.get("createdAt")),
                        metadata={
                            "attribution": self.attribution,
                            "team": categories.get("team"),
                            "department": categories.get("department"),
                            "level": categories.get("level"),
                            "salary": row.get("salaryRange"),
                        },
                    )
                )
            return SourceFetchResult(
                self.name, results, fetched_at=datetime.now(UTC), attribution=self.attribution
            )
        except Exception as exc:  # noqa: BLE001
            return SourceFetchResult(
                self.name,
                error=f"{type(exc).__name__}: {exc}",
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
            )


class AshbyBoardSource(_HttpSource):
    name = "ashby"
    attribution = "Ashby job board"
    method = "public ATS posting API"

    def __init__(self, board_name: str, company_name: str = "", company_url: str = ""):
        self.board_name = board_name
        self.company_name = company_name or board_name
        self.company_url = company_url

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        try:
            payload = await self._get_json(
                f"https://api.ashbyhq.com/posting-api/job-board/{self.board_name}",
                params={"includeCompensation": "true"},
            )
            results = []
            for row in payload.get("jobs", [])[:limit]:
                if row.get("isListed") is False:
                    continue
                location = str(row.get("location") or "")
                results.append(
                    JobInput(
                        source=self.name,
                        source_job_id=str(row.get("id") or row.get("jobUrl") or ""),
                        title=str(row.get("title") or ""),
                        company=self.company_name,
                        location=location,
                        remote_type="remote"
                        if row.get("isRemote")
                        else _remote_hint(
                            row.get("workplaceType"), location, row.get("descriptionPlain")
                        ),
                        job_type=str(row.get("employmentType") or ""),
                        language=str(row.get("language") or ""),
                        description=str(
                            row.get("descriptionPlain") or strip_html(row.get("descriptionHtml"))
                        ),
                        source_url=str(row.get("jobUrl") or ""),
                        application_url=str(row.get("applyUrl") or row.get("jobUrl") or ""),
                        company_url=self.company_url,
                        posted_at=_published(row.get("publishedAt")),
                        industry=", ".join(row.get("team") or [])
                        if isinstance(row.get("team"), list)
                        else str(row.get("team") or ""),
                        metadata={
                            "attribution": self.attribution,
                            "is_listed": row.get("isListed"),
                            "compensation": row.get("compensation"),
                        },
                    )
                )
            return SourceFetchResult(
                self.name, results, fetched_at=datetime.now(UTC), attribution=self.attribution
            )
        except Exception as exc:  # noqa: BLE001
            return SourceFetchResult(
                self.name,
                error=f"{type(exc).__name__}: {exc}",
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
            )


class SmartRecruitersBoardSource(_HttpSource):
    name = "smartrecruiters"
    attribution = "SmartRecruiters public Posting API"
    method = "public ATS posting API"

    def __init__(self, company_identifier: str, company_name: str = "", company_url: str = ""):
        self.company_identifier = company_identifier
        self.company_name = company_name or company_identifier
        self.company_url = company_url

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        try:
            payload = await self._get_json(
                f"https://api.smartrecruiters.com/v1/companies/{self.company_identifier}/postings",
                params={"limit": min(limit, 100)},
            )
            results: list[JobInput] = []
            for row in payload.get("content", [])[: min(limit, 100)]:
                location_data = row.get("location") or {}
                location = ", ".join(
                    str(value)
                    for value in (
                        location_data.get("city"),
                        location_data.get("region"),
                        location_data.get("country"),
                    )
                    if value
                )
                ref = str(row.get("ref") or row.get("id") or "")
                if not row.get("name") or not ref:
                    continue
                job_url = str(
                    row.get("postingUrl")
                    or f"https://jobs.smartrecruiters.com/{self.company_identifier}/{ref}"
                )
                results.append(
                    JobInput(
                        source=self.name,
                        source_job_id=ref,
                        title=str(row["name"]),
                        company=self.company_name,
                        location=location,
                        country=str(location_data.get("country") or ""),
                        remote_type=_remote_hint(row.get("name"), location),
                        job_type=str((row.get("typeOfEmployment") or {}).get("label") or ""),
                        source_url=job_url,
                        application_url=job_url,
                        company_url=self.company_url,
                        posted_at=_published(row.get("releasedDate")),
                        industry=str((row.get("industry") or {}).get("label") or ""),
                        metadata={
                            "attribution": self.attribution,
                            "board": self.company_identifier,
                        },
                    )
                )
            return SourceFetchResult(
                self.name,
                results,
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
                page_count=1,
            )
        except Exception as exc:  # noqa: BLE001
            return SourceFetchResult(
                self.name,
                error=f"{type(exc).__name__}: {exc}",
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
            )


WORKABLE_UNPUBLISHED = {"draft", "closed", "archived", "unpublished"}


def workable_location(row: dict[str, Any]) -> str:
    """Location text from a Workable widget job (top-level city/state/country or locations)."""
    legacy = row.get("location")
    if isinstance(legacy, dict) and (legacy.get("location_str") or legacy.get("country")):
        return str(legacy.get("location_str") or legacy.get("country") or "")
    places = []
    for place in row.get("locations") or [{"city": row.get("city"), "region": row.get("state"), "country": row.get("country")}]:
        if isinstance(place, dict) and not place.get("hidden"):
            parts = [str(place.get(key) or "") for key in ("city", "region", "country")]
            text = ", ".join(dict.fromkeys(part for part in parts if part))
            if text:
                places.append(text)
    return "; ".join(dict.fromkeys(places))


class WorkableBoardSource(_HttpSource):
    name = "workable"
    attribution = "Workable public careers endpoint"
    method = "public ATS careers endpoint"

    def __init__(self, subdomain: str, company_name: str, company_url: str = ""):
        self.subdomain = _ats_subdomain(subdomain)
        self.company_name = company_name
        self.company_url = company_url

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        try:
            payload = await self._get_json(
                f"https://www.workable.com/api/accounts/{self.subdomain}",
                params={"details": "true"},
            )
            rows = payload.get("jobs", []) if isinstance(payload, dict) else []
            jobs: list[JobInput] = []
            for row in rows[:limit]:
                # In the public widget API "state" is the region (e.g. "Karnataka"); only an
                # explicit publication state excludes a job.
                if str(row.get("state") or "").casefold() in WORKABLE_UNPUBLISHED:
                    continue
                location_data = row.get("location") or {}
                if not isinstance(location_data, dict):
                    location_data = {}
                source_url = str(row.get("url") or row.get("shortlink") or "")
                if not row.get("title") or not source_url:
                    continue
                telecommuting = row.get("telecommuting", location_data.get("telecommuting"))
                remote_value = str(
                    location_data.get("workplace_type") or ("remote" if telecommuting else "")
                )
                location = workable_location(row)
                jobs.append(
                    JobInput(
                        source=self.name,
                        source_job_id=str(row.get("id") or row.get("shortcode") or source_url),
                        title=str(row["title"]),
                        company=self.company_name,
                        location=location,
                        country=str(location_data.get("country") or row.get("country") or ""),
                        remote_type=_remote_hint(remote_value, location, row.get("description")),
                        job_type=str(row.get("employment_type") or ""),
                        description=strip_html(
                            row.get("description") or row.get("full_description") or ""
                        ),
                        source_url=source_url,
                        application_url=str(row.get("application_url") or ""),
                        company_url=self.company_url,
                        posted_at=_published(row.get("created_at")),
                        industry=str(row.get("department") or ""),
                        metadata={
                            "attribution": self.attribution,
                            "shortcode": row.get("shortcode"),
                            "salary": row.get("salary"),
                            "workable_account": self.subdomain,
                        },
                    )
                )
            return SourceFetchResult(
                self.name, jobs, fetched_at=datetime.now(UTC), attribution=self.attribution
            )
        except Exception as exc:  # noqa: BLE001
            return SourceFetchResult(
                self.name,
                error=f"{type(exc).__name__}: {exc}",
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
            )


class PersonioBoardSource(_HttpSource):
    name = "personio"
    attribution = "Personio public XML job feed"
    method = "public ATS XML feed"

    def __init__(self, subdomain: str, company_name: str, company_url: str = ""):
        self.subdomain = _ats_subdomain(subdomain)
        self.company_name = company_name
        self.company_url = company_url

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        try:
            feed = await self._get_text(f"https://{self.subdomain}.jobs.personio.de/xml")
            root = ET.fromstring(feed)
            jobs: list[JobInput] = []
            for row in root.findall(".//position")[:limit]:
                title = row.findtext("name") or ""
                position_id = row.findtext("id") or ""
                if not title or not position_id:
                    continue
                office = row.findtext("office") or ""
                descriptions = [
                    node.findtext("value") or ""
                    for node in row.findall("./jobDescriptions/jobDescription")
                ]
                source_url = f"https://{self.subdomain}.jobs.personio.de"
                jobs.append(
                    JobInput(
                        source=self.name,
                        source_job_id=position_id,
                        title=title,
                        company=self.company_name,
                        location=office,
                        remote_type=_remote_hint(title, office, *descriptions),
                        job_type=row.findtext("employmentType") or "",
                        language="",
                        description=strip_html(" ".join(descriptions)),
                        source_url=source_url,
                        application_url="",
                        company_url=self.company_url,
                        posted_at=_published(row.findtext("createdAt")),
                        industry=row.findtext("department") or "",
                        metadata={
                            "attribution": self.attribution,
                            "personio_account": self.subdomain,
                            "seniority": row.findtext("seniority") or "",
                            "schedule": row.findtext("schedule") or "",
                            "years_of_experience": row.findtext("yearsOfExperience") or "",
                        },
                    )
                )
            return SourceFetchResult(
                self.name, jobs, fetched_at=datetime.now(UTC), attribution=self.attribution
            )
        except Exception as exc:  # noqa: BLE001
            return SourceFetchResult(
                self.name,
                error=f"{type(exc).__name__}: {exc}",
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
            )


def _load_board_registry(value: str | Path) -> dict[str, list[dict[str, str]]]:
    try:
        if isinstance(value, Path):
            if not value.exists():
                return {}
            raw = value.read_text(encoding="utf-8")
        else:
            raw = value
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _merge_boards(
    configured: dict[str, list[dict[str, str]]],
    discovered: dict[str, list[dict[str, str]]] | None,
) -> dict[str, list[dict[str, str]]]:
    """Merge discovered ATS boards into the configured registry; configured entries win."""
    merged: dict[str, list[dict[str, str]]] = {
        provider: [dict(item) for item in items if isinstance(item, dict)]
        for provider, items in configured.items()
        if isinstance(items, list)
    }
    for provider, items in (discovered or {}).items():
        if not isinstance(items, list):
            continue
        existing = {str(item.get("slug", "")).casefold() for item in merged.get(provider, [])}
        for item in items:
            if not isinstance(item, dict) or not item.get("slug"):
                continue
            if str(item["slug"]).casefold() in existing:
                continue
            merged.setdefault(provider, []).append(dict(item))
            existing.add(str(item["slug"]).casefold())
    return merged


def load_user_board_registry() -> dict[str, list[dict[str, str]]]:
    """The user's own board registry only (``SOURCE_BOARDS_JSON`` or ``source_boards.json``)."""
    settings = get_settings()
    board_source = (
        settings.source_boards_json
        if settings.source_boards_json.strip()
        else settings.private_data_dir / "source_boards.json"
    )
    return _load_board_registry(board_source)


def configured_sources(
    names: list[str], discovered_boards: dict[str, list[dict[str, str]]] | None = None
) -> list[Any]:
    from job_hunter.sources.extra_sources import (
        HimalayasSource,
        RemoteOKSource,
        WeWorkRemotelySource,
        WorkingNomadsSource,
    )

    sources: dict[str, Any] = {
        "startupjobs": StartupJobsSource(),
        "hackernews": HackerNewsHiringSource(),
        "jobicy": JobicySource(),
        "remotive": RemotiveSource(),
        "adzuna": AdzunaSource(),
        "arbeitnow": ArbeitnowSource(),
        "himalayas": HimalayasSource(),
        "remoteok": RemoteOKSource(),
        "weworkremotely": WeWorkRemotelySource(),
        "workingnomads": WorkingNomadsSource(),
    }
    settings = get_settings()
    board_source = (
        settings.source_boards_json
        if settings.source_boards_json.strip()
        else settings.private_data_dir / "source_boards.json"
    )
    boards = _merge_boards(_load_board_registry(board_source), discovered_boards)
    for board in boards.get("greenhouse", []):
        if board.get("slug"):
            sources[f"greenhouse:{board['slug']}"] = GreenhouseBoardSource(
                board["slug"], board.get("company", ""), board.get("company_url", "")
            )
    for board in boards.get("lever", []):
        if board.get("slug"):
            sources[f"lever:{board['slug']}"] = LeverBoardSource(
                board["slug"],
                board.get("company", ""),
                board.get("region", "global"),
                board.get("company_url", ""),
            )
    for board in boards.get("ashby", []):
        if board.get("slug"):
            sources[f"ashby:{board['slug']}"] = AshbyBoardSource(
                board["slug"], board.get("company", ""), board.get("company_url", "")
            )
    for board in boards.get("smartrecruiters", []):
        if board.get("slug"):
            sources[f"smartrecruiters:{board['slug']}"] = SmartRecruitersBoardSource(
                board["slug"], board.get("company", ""), board.get("company_url", "")
            )
    for board in boards.get("workable", []):
        if board.get("slug") and board.get("company"):
            try:
                sources[f"workable:{board['slug']}"] = WorkableBoardSource(
                    board["slug"], board["company"], board.get("company_url", "")
                )
            except ValueError:
                continue
    for board in boards.get("personio", []):
        if board.get("slug") and board.get("company"):
            try:
                sources[f"personio:{board['slug']}"] = PersonioBoardSource(
                    board["slug"], board["company"], board.get("company_url", "")
                )
            except ValueError:
                continue
    return [
        source
        for name, source in sources.items()
        if name in names or getattr(source, "name", "") in names
    ]
