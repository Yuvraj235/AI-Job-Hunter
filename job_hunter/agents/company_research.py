from __future__ import annotations

import ipaddress
import json
import re
import socket
from urllib.parse import urljoin, urlparse, urlunparse
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from job_hunter.agents.base import AgentService
from job_hunter.config import get_settings
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus
from job_hunter.sources.api_sources import USER_AGENT

GENERIC_EMAIL_PREFIXES = ("hr", "jobs", "careers", "talent", "recruiting", "people")
MAX_PAGE_BYTES = 1_000_000
MAX_ROBOTS_BYTES = 256_000
MAX_EXTRA_PAGES = 3
COMPANY_RESEARCH_VERSION = 2
PAGE_PRIORITY = {
    "career": 0,
    "careers": 0,
    "job": 0,
    "jobs": 0,
    "open-positions": 0,
    "open-roles": 0,
    "work-with-us": 0,
    "about": 1,
    "company": 1,
    "who-we-are": 1,
    "product": 2,
    "products": 2,
    "solution": 2,
    "solutions": 2,
    "services": 2,
    "platform": 2,
    "team": 3,
    "people": 3,
    "leadership": 3,
    "contact": 4,
    "contact-us": 4,
}
PAGE_LABELS = {
    "career": 0,
    "careers": 0,
    "jobs": 0,
    "job openings": 0,
    "open positions": 0,
    "open roles": 0,
    "work with us": 0,
    "join us": 0,
    "about": 1,
    "about us": 1,
    "company": 1,
    "who we are": 1,
    "product": 2,
    "products": 2,
    "our products": 2,
    "solutions": 2,
    "services": 2,
    "platform": 2,
    "team": 3,
    "our team": 3,
    "people": 3,
    "leadership": 3,
    "contact": 4,
    "contact us": 4,
}
AI_TERMS = re.compile(
    r"\b(?:artificial intelligence|machine learning|\bAI\b|\bML\b|LLM|large language models?|RAG|NLP|computer vision|MLOps)\b",
    re.I,
)
FUNDING_TERMS = re.compile(
    r"\b(?:pre-seed|seed|series\s+[A-F]|venture round|funding|raised\s+\$|raised\s+USD)\b",
    re.I,
)
SIZE_PATTERNS = (
    re.compile(
        r"\b(?:company|workforce|headcount|employee count)\s+(?:of|is|:)\s*(\d{1,6})\b",
        re.I,
    ),
    re.compile(r"\b(\d{1,6})\s+(?:employees|people at (?:the|our) company|team members)\b", re.I),
)


def _safe_official_url(value: str) -> tuple[str, str, str] | None:
    """Validate a public HTTP(S) URL and return target, origin, and hostname."""
    try:
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None
        host = parsed.hostname.casefold().rstrip(".")
        if host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
            return None
        port = parsed.port
        if port and port not in {80, 443}:
            return None
        try:
            addresses = {ipaddress.ip_address(host)}
        except ValueError:
            addresses = {
                ipaddress.ip_address(row[4][0])
                for row in socket.getaddrinfo(
                    host,
                    port or (443 if parsed.scheme == "https" else 80),
                    type=socket.SOCK_STREAM,
                )
            }
        if not addresses or any(not address.is_global for address in addresses):
            return None
        netloc = host if not port else f"{host}:{port}"
        target = urlunparse((parsed.scheme, netloc, parsed.path or "/", "", parsed.query, ""))
        return target, f"{parsed.scheme}://{netloc}/", host
    except (OSError, ValueError):
        return None


async def _read_limited(response: httpx.Response, limit: int) -> bytes | None:
    if int(response.headers.get("content-length") or 0) > limit:
        return None
    content = bytearray()
    async for chunk in response.aiter_bytes():
        content.extend(chunk)
        if len(content) > limit:
            return None
    return bytes(content)


def _page_priority(label: str, path: str) -> int | None:
    normalized_label = re.sub(r"\s+", " ", label.casefold()).strip(" .-:")
    if normalized_label in PAGE_LABELS:
        return PAGE_LABELS[normalized_label]
    path_segments = {segment.casefold() for segment in path.split("/") if segment}
    priorities = [PAGE_PRIORITY[segment] for segment in path_segments & PAGE_PRIORITY.keys()]
    return min(priorities) if priorities else None


def _internal_research_links(soup: BeautifulSoup, page_url: str, host: str) -> list[str]:
    candidates: list[tuple[int, str]] = []
    seen: set[str] = set()
    for link in soup.find_all("a", href=True):
        label = link.get_text(" ", strip=True).casefold()
        destination = urljoin(page_url, str(link.get("href")))
        parsed = urlparse(destination)
        try:
            port = parsed.port
        except ValueError:
            continue
        priority = _page_priority(label, parsed.path)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.hostname.casefold().rstrip(".") != host
            or parsed.username
            or parsed.password
            or port not in {None, 80, 443}
            or priority is None
        ):
            continue
        normalized = urlunparse((parsed.scheme, parsed.netloc, parsed.path or "/", "", "", ""))
        if normalized in seen:
            continue
        seen.add(normalized)
        candidates.append((priority, normalized))
    candidates.sort(key=lambda item: (item[0], item[1]))
    return [url for _, url in candidates[:MAX_EXTRA_PAGES]]


def _iter_jsonld(value):
    if isinstance(value, list):
        for item in value:
            yield from _iter_jsonld(item)
    elif isinstance(value, dict):
        yield value
        for key, item in value.items():
            if key in {"@graph", "mainEntity", "mainEntityOfPage"}:
                yield from _iter_jsonld(item)


def _jsonld_objects(soup: BeautifulSoup) -> list[dict]:
    objects = []
    for script in soup.find_all("script", attrs={"type": re.compile("ld\\+json", re.I)}):
        try:
            objects.extend(_iter_jsonld(json.loads(script.string or script.get_text())))
        except (TypeError, json.JSONDecodeError):
            continue
    return objects


def _company_page_facts(page_html: str, page_url: str, host: str) -> dict:
    soup = BeautifulSoup(page_html, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    meta = soup.find("meta", attrs={"name": re.compile("description", re.I)})
    summary = str(meta.get("content") or "")[:1000] if meta else ""
    text = " ".join(soup.stripped_strings)[:30_000]
    sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+", text) if part.strip()]
    facts = {
        "page_url": page_url,
        "title": title[:300],
        "summary": summary,
        "ai_ml_evidence": [],
        "company_size_evidence": [],
        "company_stage_evidence": [],
        "engineering_team_evidence": [],
        "india_eligibility_evidence": [],
        "open_positions": [],
        "careers_links": [],
        "contacts": [],
    }
    for sentence in sentences:
        shortened = sentence[:600]
        if AI_TERMS.search(sentence):
            facts["ai_ml_evidence"].append(shortened)
        if FUNDING_TERMS.search(sentence):
            facts["company_stage_evidence"].append(shortened)
        if any(pattern.search(sentence) for pattern in SIZE_PATTERNS):
            facts["company_size_evidence"].append(shortened)
        if re.search(r"\b(?:engineering|software|platform) team\b", sentence, re.I):
            facts["engineering_team_evidence"].append(shortened)

        normalized = sentence.casefold()
        if any(
            phrase in normalized
            for phrase in (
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
                "work from anywhere",
                "anywhere in the world",
                "remote worldwide",
                "worldwide remote",
                "remote anywhere",
                "global remote role",
                "distributed team hiring worldwide",
            )
        ) and re.search(
            r"\b(?:remote|work|employee|candidate|applicant|hiring|employment|role|job|eligible)\b",
            normalized,
        ):
            facts["india_eligibility_evidence"].append(shortened)

    for link in soup.find_all("a", href=True):
        href = str(link.get("href"))
        label = link.get_text(" ", strip=True)
        destination = urljoin(page_url, href)
        parsed = urlparse(destination)
        path_segments = {segment.casefold() for segment in parsed.path.split("/") if segment}
        if (
            parsed.scheme in {"http", "https"}
            and parsed.hostname
            and parsed.hostname.casefold().rstrip(".") == host
            and (
                PAGE_LABELS.get(re.sub(r"\s+", " ", label.casefold()).strip(" .-:")) == 0
                or bool(
                    path_segments.intersection(
                        {"career", "careers", "job", "jobs", "open-positions", "open-roles"}
                    )
                )
            )
        ):
            facts["careers_links"].append(
                {"url": destination, "label": label[:200], "source_url": page_url}
            )

    for match in re.findall(r"mailto:([^\"? >]+)", page_html, flags=re.I):
        email = match.split("?", 1)[0].strip().casefold()
        prefix = email.split("@", 1)[0].split("+", 1)[0]
        if "@" in email and prefix in GENERIC_EMAIL_PREFIXES:
            facts["contacts"].append(
                {"email": email, "evidence_url": page_url, "source_type": "generic_company_contact"}
            )

    for item in _jsonld_objects(soup):
        item_type = item.get("@type", [])
        types = [item_type] if isinstance(item_type, str) else item_type
        if "JobPosting" in types and item.get("title"):
            facts["open_positions"].append(
                {
                    "title": str(item["title"])[:300],
                    "url": str(item.get("url") or page_url),
                    "evidence_url": page_url,
                }
            )
        if "Organization" in types and item.get("numberOfEmployees"):
            count = item["numberOfEmployees"]
            if isinstance(count, dict):
                count = count.get("value")
            try:
                count = int(count)
            except (TypeError, ValueError):
                continue
            if 1 <= count <= 1_000_000:
                facts["company_size_evidence"].append(f"Structured data lists {count} employees.")
    return facts


async def _fetch_public_html(client: httpx.AsyncClient, url: str) -> tuple[str | None, str]:
    async with client.stream("GET", url) as response:
        if response.status_code != 200:
            return None, f"http_{response.status_code}"
        if "html" not in response.headers.get("content-type", "").casefold():
            return None, "not_html"
        page_bytes = await _read_limited(response, MAX_PAGE_BYTES)
        if page_bytes is None:
            return None, "page_too_large"
        return page_bytes.decode(response.encoding or "utf-8", errors="replace"), ""


class CompanyWebsiteIntelligenceAgent(AgentService):
    agent_name = "CompanyWebsiteIntelligenceAgent"
    description = (
        "Reads a supplied official company page after robots.txt and public-address checks."
    )

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        job = self.job(message)
        website = str(job.get("company_url") or "")
        official = _safe_official_url(website)
        if not official:
            return AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data={
                    "status": "no_safe_official_url",
                    "company": job.get("company", ""),
                    "careers_url": "",
                    "contacts": [],
                },
                reason="No safe public company URL was provided; private hosts, nonstandard ports, and guessed domains are rejected.",
                request_agent="GlobalJobResearcher",
                request_payload={
                    "company": job.get("company", ""),
                    "job_url": job.get("source_url", ""),
                },
            )
        target_url, origin_url, host = official
        timeout = httpx.Timeout(get_settings().source_timeout_seconds)
        try:
            pages: list[dict[str, str]] = []
            skipped_pages: list[dict[str, str]] = []
            robots_url = urljoin(origin_url, "robots.txt")
            async with httpx.AsyncClient(
                follow_redirects=False,
                timeout=timeout,
                headers={"User-Agent": USER_AGENT},
            ) as client:
                async with client.stream("GET", robots_url) as robots_response:
                    if robots_response.status_code not in {200, 404}:
                        return AgentOutcome(
                            status=TaskStatus.NEEDS_RESEARCH,
                            data={"status": "robots_unavailable", "contacts": []},
                            reason="Could not verify robots.txt; company page fetch was skipped.",
                        )
                    robots_status = robots_response.status_code
                    robots_body = (
                        await _read_limited(robots_response, MAX_ROBOTS_BYTES)
                        if robots_status == 200
                        else b""
                    )
                    if robots_status == 200 and robots_body is None:
                        return AgentOutcome(
                            status=TaskStatus.NEEDS_RESEARCH,
                            data={"status": "robots_too_large", "contacts": []},
                            reason="robots.txt exceeded the bounded size limit; company page fetch was skipped.",
                        )
                robots = RobotFileParser()
                if robots_status == 200:
                    parser = RobotFileParser()
                    parser.set_url(robots_url)
                    parser.parse(
                        (robots_body or b"").decode("utf-8", errors="replace").splitlines()
                    )
                    robots = parser
                if robots_status == 200 and not robots.can_fetch(USER_AGENT, target_url):
                    return AgentOutcome(
                        status=TaskStatus.NEEDS_RESEARCH,
                        data={"status": "robots_disallow", "contacts": []},
                        reason="robots.txt disallows access; no page was fetched.",
                    )

                homepage_html, page_error = await _fetch_public_html(client, target_url)
                if homepage_html is None:
                    return AgentOutcome(
                        status=TaskStatus.NEEDS_RESEARCH,
                        data={"status": page_error, "contacts": []},
                        reason="Official page could not be fetched as bounded HTML; redirects are not followed.",
                    )
                pages.append({"url": target_url, "html": homepage_html})
                homepage_soup = BeautifulSoup(homepage_html, "html.parser")
                for candidate_url in _internal_research_links(homepage_soup, target_url, host):
                    candidate = _safe_official_url(candidate_url)
                    if not candidate or candidate[2] != host:
                        continue
                    page_url = candidate[0]
                    if robots_status == 200 and not robots.can_fetch(USER_AGENT, page_url):
                        skipped_pages.append({"url": page_url, "reason": "robots_disallow"})
                        continue
                    page_html, page_error = await _fetch_public_html(client, page_url)
                    if page_html is None:
                        skipped_pages.append({"url": page_url, "reason": page_error})
                        continue
                    pages.append({"url": page_url, "html": page_html})

            page_facts = [_company_page_facts(row["html"], row["url"], host) for row in pages]
            evidence: list[dict[str, str]] = []
            contacts_by_email: dict[str, dict[str, str]] = {}
            for facts in page_facts:
                page_url = facts["page_url"]
                if facts["title"]:
                    evidence.append(
                        {
                            "url": page_url,
                            "claim": f"Page title: {facts['title']}",
                            "source": "company_website",
                        }
                    )
                if facts["summary"]:
                    evidence.append(
                        {
                            "url": page_url,
                            "claim": facts["summary"][:600],
                            "source": "company_website_meta_description",
                        }
                    )
                for link in facts["careers_links"]:
                    evidence.append(
                        {
                            "url": link["url"],
                            "claim": f"Official careers/jobs link found: {link['label'] or urlparse(link['url']).path}.",
                            "source": "company_website",
                        }
                    )
                for key, source_name in (
                    ("ai_ml_evidence", "company_website_ai_ml"),
                    ("company_size_evidence", "company_website_company_size"),
                    ("company_stage_evidence", "company_website_company_stage"),
                    ("engineering_team_evidence", "company_website_engineering_team"),
                ):
                    evidence.extend(
                        {"url": page_url, "claim": claim, "source": source_name}
                        for claim in facts[key]
                    )
                evidence.extend(
                    {
                        "url": page_url,
                        "claim": claim,
                        "source": "employer_careers_page"
                        if message.task_type == "eligibility_followup_research"
                        else "company_website_job_eligibility",
                    }
                    for claim in facts["india_eligibility_evidence"]
                )
                for contact in facts["contacts"]:
                    contacts_by_email.setdefault(contact["email"], contact)

            career_urls = [link["url"] for facts in page_facts for link in facts["careers_links"]]
            initial_path = urlparse(target_url).path.casefold()
            careers_url = (
                career_urls[0]
                if career_urls
                else (
                    target_url if any(word in initial_path for word in ("career", "jobs")) else ""
                )
            )
            if careers_url and not career_urls:
                evidence.append(
                    {
                        "url": careers_url,
                        "claim": "The supplied official URL is a careers/jobs page.",
                        "source": "company_website",
                    }
                )

            company_size_claims = [
                claim for facts in page_facts for claim in facts["company_size_evidence"]
            ]
            size_values: set[int] = set()
            for claim in company_size_claims:
                for pattern in SIZE_PATTERNS:
                    size_values.update(
                        int(match.group(1))
                        for match in pattern.finditer(claim)
                        if 1 <= int(match.group(1)) <= 1_000_000
                    )
                structured = re.search(r"lists (\d{1,7}) employees", claim, re.I)
                if structured:
                    size_values.add(int(structured.group(1)))
            company_size = next(iter(size_values)) if len(size_values) == 1 else None

            stage_claims = [
                claim for facts in page_facts for claim in facts["company_stage_evidence"]
            ]
            stage_values: set[str] = set()
            for claim in stage_claims:
                match = re.search(r"\b(pre[-\s]?seed|seed|series\s+[A-F])\b", claim, re.I)
                if match:
                    value = re.sub(r"\s+", " ", match.group(1).casefold())
                    if value.startswith("pre"):
                        value = "pre-seed"
                    elif value.startswith("series"):
                        value = f"Series {value.split()[-1].upper()}"
                    else:
                        value = "seed"
                    stage_values.add(value)
            company_stage = next(iter(stage_values)) if len(stage_values) == 1 else "unknown"
            is_startup = (
                1 <= company_size <= 200
                if company_size is not None
                else company_stage in {"pre-seed", "seed", "Series A", "Series B"}
            )
            if company_size is None and company_stage == "unknown":
                is_startup = None

            open_positions = [
                position for facts in page_facts for position in facts["open_positions"]
            ]
            deduped_positions = list(
                {
                    position["title"] + "|" + position["url"]: position
                    for position in open_positions
                }.values()
            )
            for position in deduped_positions:
                evidence.append(
                    {
                        "url": position["evidence_url"],
                        "claim": f"Structured job posting found: {position['title']} ({position['url']}).",
                        "source": "company_website_job_posting",
                    }
                )

            technology_evidence = [
                claim for facts in page_facts for claim in facts["ai_ml_evidence"]
            ]
            engineering_evidence = [
                claim for facts in page_facts for claim in facts["engineering_team_evidence"]
            ]
            careers_links = [link for facts in page_facts for link in facts["careers_links"]]
            home_facts = page_facts[0]

            return AgentOutcome(
                status=TaskStatus.COMPLETED,
                data={
                    "status": "researched",
                    "research_version": COMPANY_RESEARCH_VERSION,
                    "company": job.get("company", ""),
                    "domain": host,
                    "homepage_title": home_facts["title"],
                    "summary": home_facts["summary"],
                    "products_services": [
                        {"url": facts["page_url"], "claim": facts["summary"]}
                        for facts in page_facts
                        if facts["summary"]
                    ],
                    "technology_evidence": technology_evidence,
                    "engineering_team_evidence": engineering_evidence,
                    "company_size": company_size,
                    "company_size_evidence": company_size_claims,
                    "company_stage": company_stage,
                    "company_stage_evidence": stage_claims,
                    "is_startup": is_startup,
                    "careers_url": careers_url,
                    "careers_links": careers_links,
                    "open_positions": deduped_positions,
                    "india_eligibility_evidence": [
                        item for facts in page_facts for item in facts["india_eligibility_evidence"]
                    ],
                    "contacts": list(contacts_by_email.values()),
                    "pages_researched": [row["url"] for row in pages],
                    "pages_skipped": skipped_pages,
                },
                evidence=evidence,
                reason=f"Fetched {len(pages)} same-origin public pages after robots.txt and address checks; redirects and protected pages are not followed.",
            )
        except (httpx.HTTPError, ValueError, OSError) as exc:
            return AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data={"status": "fetch_error", "contacts": []},
                reason=f"Official company page research stopped safely: {type(exc).__name__}.",
            )
