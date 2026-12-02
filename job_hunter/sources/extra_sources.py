"""Additional documented, no-key public job sources (Phase 2).

Each adapter keeps the source's attribution and the aggregator listing URL as
``source_url``. Aggregator links are never treated as employer application URLs.
"""

from __future__ import annotations

import asyncio
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from job_hunter.schemas import JobInput
from job_hunter.sources.api_sources import (
    AI_ROLE_TERMS,
    _HttpSource,
    _is_non_employer_host,
    _published,
    employer_homepage,
)
from job_hunter.sources.base import SourceFetchResult, strip_html

# Descriptions on general boards often mention "AI" or "ML" tools in passing, so a listing
# qualifies on description alone only with two distinct, specific ML/AI terms.
STRONG_AI_TERMS = re.compile(
    r"\b(?:machine learning|deep learning|llms?|large language models?|nlp|"
    r"natural language processing|computer vision|mlops|pytorch|tensorflow|generative ai|"
    r"retrieval[- ]augmented|rag pipelines?|model training|fine[- ]tuning|data scientists?)\b",
    re.I,
)


def is_ai_listing(title: str, description: str = "", tags: str = "") -> bool:
    """AI/ML relevance for broad boards: title/tags match, or two specific description terms."""
    if AI_ROLE_TERMS.search(f"{title} {tags}"):
        return True
    distinct = {
        re.sub(r"[\s-]+", " ", match.casefold()).removesuffix("s")
        for match in STRONG_AI_TERMS.findall(description or "")
    }
    return len(distinct) >= 2


HIMALAYAS_QUERIES = (
    "machine learning",
    "AI engineer",
    "LLM",
    "computer vision",
    "NLP",
    "MLOps",
)
# Category feeds verified to return RSS (HTTP 200) on 2026-12-02. The machine-learning
# category URL answered 301 without a usable target, so it is not used.
WWR_FEEDS = (
    "https://weworkremotely.com/categories/remote-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss",
)


def _published_any(value: Any) -> datetime | None:
    """Parse ISO strings, epoch seconds (int or numeric string) and RFC 822 dates."""
    if value is None or value == "":
        return None
    if isinstance(value, str) and value.strip().isdigit():
        return _published(int(value.strip()))
    parsed = _published(value)
    if parsed:
        return parsed
    try:
        from email.utils import parsedate_to_datetime

        result = parsedate_to_datetime(str(value))
        return result if result.tzinfo else result.replace(tzinfo=UTC)
    except (TypeError, ValueError, IndexError):
        return None


def _employer_application_url(url: Any) -> str:
    """Keep an apply URL only when it points away from job boards/aggregators."""
    try:
        parsed = urlparse(str(url or "").strip())
        host = (parsed.hostname or "").casefold()
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not host or _is_non_employer_host(host):
        return ""
    if parsed.username or parsed.password:
        return ""
    return str(url).strip()


def _try_build(builder: Any, raw: Any) -> JobInput | None:
    """Build one listing; a malformed row is skipped instead of failing the whole source."""
    try:
        return builder(raw)
    except (ValueError, TypeError, AttributeError):
        return None


def _error_result(
    source: _HttpSource,
    exc: Exception,
    jobs: list[JobInput] | None = None,
    raw_count: int = 0,
    page_count: int = 1,
) -> SourceFetchResult:
    return SourceFetchResult(
        source.name,
        jobs or [],
        error=f"{type(exc).__name__}: {exc}",
        fetched_at=datetime.now(UTC),
        attribution=source.attribution,
        raw_count=raw_count,
        page_count=page_count,
    )


def himalayas_job(raw: dict[str, Any]) -> JobInput | None:
    title = raw.get("title")
    company = raw.get("companyName")
    listing = raw.get("applicationLink") or raw.get("guid")
    if not title or not company or not listing:
        return None
    restrictions = [str(item) for item in (raw.get("locationRestrictions") or []) if item]
    if any(item.casefold() == "india" for item in restrictions):
        hint, location, country = "india_listed", "Remote (India)", "India"
    elif not restrictions:
        hint, location, country = (
            "worldwide_no_restriction",
            "Remote (worldwide per Himalayas)",
            "Worldwide",
        )
    else:
        hint = "restricted_excludes_india"
        location = ", ".join(restrictions[:6]) + (" …" if len(restrictions) > 6 else "")
        country = restrictions[0]
    seniority = raw.get("seniority") or []
    if isinstance(seniority, str):
        seniority = [seniority]
    return JobInput(
        source="himalayas",
        source_job_id=str(raw.get("guid") or listing),
        title=str(title),
        company=str(company),
        location=location,
        country=country,
        remote_type="remote",
        job_type=str(raw.get("employmentType") or ""),
        description=strip_html(raw.get("description") or raw.get("excerpt")),
        source_url=str(listing),
        application_url="",
        posted_at=_published_any(raw.get("pubDate")),
        industry=", ".join(str(item) for item in (raw.get("categories") or [])[:6]),
        metadata={
            "attribution": "Himalayas",
            "retrieval_method": "Himalayas Jobs API search (country=India)",
            "location_restrictions": restrictions,
            "timezone_restrictions": list(raw.get("timezoneRestrictions") or []),
            "seniority": [str(item) for item in seniority],
            "company_slug": str(raw.get("companySlug") or ""),
            "eligibility_hint": hint,
            "expires_at": str(raw.get("expiryDate") or ""),
            "salary_min": raw.get("minSalary"),
            "salary_max": raw.get("maxSalary"),
            "salary_currency": raw.get("currency"),
        },
    )


class HimalayasSource(_HttpSource):
    name = "himalayas"
    attribution = "Himalayas (attribution kept; listings are not passed to other job boards)"
    method = "public JSON API (documented search endpoint)"
    endpoint = "https://himalayas.app/jobs/api/search"

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        jobs: list[JobInput] = []
        seen: set[str] = set()
        raw_count = 0
        pages = 0
        try:
            for index, query in enumerate(HIMALAYAS_QUERIES):
                if len(jobs) >= min(limit, 100):
                    break
                if index:
                    await asyncio.sleep(0.5)
                payload = await self._get_json(
                    self.endpoint, params={"q": query, "country": "India"}
                )
                pages += 1
                rows = payload.get("jobs", []) if isinstance(payload, dict) else []
                raw_count += len(rows)
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    key = str(row.get("guid") or row.get("applicationLink") or "")
                    if not key or key in seen:
                        continue
                    seen.add(key)
                    job = _try_build(himalayas_job, row)
                    if job:
                        jobs.append(job)
                        if len(jobs) >= min(limit, 100):
                            break
            return SourceFetchResult(
                self.name,
                jobs,
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
                page_count=pages,
                raw_count=raw_count,
            )
        except Exception as exc:  # noqa: BLE001
            return _error_result(self, exc, jobs, raw_count, pages)


def remoteok_job(raw: dict[str, Any]) -> JobInput | None:
    title = raw.get("position")
    company = raw.get("company")
    listing = raw.get("url")
    if not title or not company or not listing:
        return None
    tags = raw.get("tags") or []
    if isinstance(tags, str):
        tags = [tags]
    if not AI_ROLE_TERMS.search(f"{title} {' '.join(str(tag) for tag in tags)}"):
        return None
    location = str(raw.get("location") or "Remote; geography unspecified")
    return JobInput(
        source="remoteok",
        source_job_id=str(raw.get("id") or raw.get("slug") or listing),
        title=str(title),
        company=str(company),
        location=location,
        country=location,
        remote_type="remote",
        description=strip_html(raw.get("description")),
        source_url=str(listing),
        application_url=_employer_application_url(raw.get("apply_url")),
        posted_at=_published_any(raw.get("date") or raw.get("epoch")),
        industry=", ".join(str(tag) for tag in tags[:8]),
        metadata={
            "attribution": "Remote OK",
            "attribution_link": str(listing),
            "retrieval_method": "Remote OK public API",
            "tags": [str(tag) for tag in tags],
            "salary_min": raw.get("salary_min"),
            "salary_max": raw.get("salary_max"),
        },
    )


class RemoteOKSource(_HttpSource):
    name = "remoteok"
    attribution = "Remote OK (link back to the Remote OK listing and name Remote OK as source)"
    method = "public JSON API"
    endpoint = "https://remoteok.com/api"

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        try:
            payload = await self._get_json(self.endpoint)
            rows = payload if isinstance(payload, list) else []
            # The first element is the API's legal/terms notice, not a job.
            listings = [row for row in rows if isinstance(row, dict) and row.get("position")]
            jobs = [job for job in (_try_build(remoteok_job, row) for row in listings) if job][
                : min(limit, 100)
            ]
            return SourceFetchResult(
                self.name,
                jobs,
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
                raw_count=len(listings),
            )
        except Exception as exc:  # noqa: BLE001
            return _error_result(self, exc)


def _wwr_company_url(description_html: str, company: str) -> str:
    soup = BeautifulSoup(description_html or "", "html.parser")
    for strong in soup.find_all("strong"):
        if strong.get_text(" ", strip=True).rstrip(":").casefold() == "url":
            link = strong.find_next("a", href=True)
            if link:
                return employer_homepage(str(link["href"]), company)
    return ""


def wwr_job(item: ET.Element) -> JobInput | None:
    title_text = (item.findtext("title") or "").strip()
    link = (item.findtext("link") or item.findtext("guid") or "").strip()
    if ":" not in title_text or not link.startswith("https://weworkremotely.com/"):
        return None
    company, title = (part.strip() for part in title_text.split(":", 1))
    if not company or not title:
        return None
    description_html = item.findtext("description") or ""
    description = strip_html(description_html)
    if not is_ai_listing(title, description, item.findtext("category") or ""):
        return None
    region = (item.findtext("region") or "").strip()
    company_url = _wwr_company_url(description_html, company)
    return JobInput(
        source="weworkremotely",
        source_job_id=(item.findtext("guid") or link).strip(),
        title=title,
        company=company,
        location=region or "Remote; geography unspecified",
        country=region,
        remote_type="remote",
        description=description,
        source_url=link,
        application_url="",
        company_url=company_url,
        posted_at=_published_any(item.findtext("pubDate")),
        industry=(item.findtext("category") or "").strip(),
        metadata={
            "attribution": "We Work Remotely",
            "retrieval_method": "We Work Remotely public category RSS",
            "region": region,
            "company_url_evidence_url": link if company_url else "",
            "company_url_evidence_type": "employer_website_listed_on_aggregator"
            if company_url
            else "",
        },
    )


class WeWorkRemotelySource(_HttpSource):
    name = "weworkremotely"
    attribution = "We Work Remotely (public RSS; attribution kept)"
    method = "public RSS feed"
    feeds = WWR_FEEDS

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        jobs: list[JobInput] = []
        seen: set[str] = set()
        raw_count = 0
        pages = 0
        errors: list[str] = []
        for index, feed_url in enumerate(self.feeds):
            if len(jobs) >= min(limit, 100):
                break
            try:
                if index:
                    await asyncio.sleep(0.25)
                root = ET.fromstring(await self._get_text(feed_url))
                pages += 1
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")
                continue
            for item in root.findall(".//item"):
                raw_count += 1
                key = (item.findtext("guid") or item.findtext("link") or "").strip()
                if not key or key in seen:
                    continue
                seen.add(key)
                job = _try_build(wwr_job, item)
                if job:
                    jobs.append(job)
                    if len(jobs) >= min(limit, 100):
                        break
        return SourceFetchResult(
            self.name,
            jobs,
            # Report an error only when every feed failed.
            error="; ".join(errors) if errors and pages == 0 else "",
            fetched_at=datetime.now(UTC),
            attribution=self.attribution,
            page_count=pages,
            raw_count=raw_count,
        )


def workingnomads_job(raw: dict[str, Any]) -> JobInput | None:
    title = raw.get("title")
    company = raw.get("company_name")
    listing = raw.get("url")
    if not title or not company or not listing:
        return None
    tags = raw.get("tags") or ""
    tag_text = ", ".join(tags) if isinstance(tags, list) else str(tags)
    description = strip_html(raw.get("description"))
    if not AI_ROLE_TERMS.search(f"{title} {tag_text} {raw.get('category_name') or ''}"):
        return None
    location = str(raw.get("location") or "")
    return JobInput(
        source="workingnomads",
        source_job_id=str(listing),
        title=str(title),
        company=str(company),
        location=location or "Remote; geography unspecified",
        country=location,
        remote_type="remote",  # Working Nomads lists remote roles only
        description=description,
        source_url=str(listing),
        application_url="",
        posted_at=_published_any(raw.get("pub_date")),
        industry=str(raw.get("category_name") or ""),
        metadata={
            "attribution": "Working Nomads",
            "retrieval_method": "Working Nomads public exposed_jobs API",
            "tags": [item.strip() for item in re.split(r",", tag_text) if item.strip()],
        },
    )


class WorkingNomadsSource(_HttpSource):
    name = "workingnomads"
    attribution = "Working Nomads (attribution kept)"
    method = "public JSON API"
    endpoint = "https://www.workingnomads.com/api/exposed_jobs/"

    async def fetch(self, limit: int = 100) -> SourceFetchResult:
        try:
            payload = await self._get_json(self.endpoint)
            rows = (
                [row for row in payload if isinstance(row, dict)]
                if isinstance(payload, list)
                else []
            )
            jobs = [job for job in (_try_build(workingnomads_job, row) for row in rows) if job][
                : min(limit, 100)
            ]
            return SourceFetchResult(
                self.name,
                jobs,
                fetched_at=datetime.now(UTC),
                attribution=self.attribution,
                raw_count=len(rows),
            )
        except Exception as exc:  # noqa: BLE001
            return _error_result(self, exc)
