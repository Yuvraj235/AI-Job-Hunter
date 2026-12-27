from __future__ import annotations

import ipaddress
import json
import re
import socket
from datetime import UTC, datetime
from urllib.parse import urljoin, urlparse, urlunparse
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from job_hunter.agents.base import AgentService
from job_hunter.config import get_settings
from job_hunter.forms import EXPLICIT_JOB_ENQUIRY, forms_in_html
from job_hunter.posting_integrity import visible_text
from job_hunter.provenance import (
    CAREERS_PATH_SEGMENTS,
    TRUSTED_ELIGIBILITY_PAGE_TYPES,
    classify_page_type,
    evidence_item,
    now_iso,
    url_domain,
)
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus
from job_hunter.sources.api_sources import USER_AGENT
from job_hunter.sources.ats import detect_ats
from job_hunter.taxonomy import detect_tech

GENERIC_EMAIL_PREFIXES = ("hr", "jobs", "careers", "talent", "recruiting", "people")
RECRUITMENT_EMAIL_PREFIXES = {
    "hr",
    "jobs",
    "job",
    "careers",
    "career",
    "talent",
    "recruiting",
    "recruitment",
    "recruiter",
    "hiring",
    "people",
    "apply",
    "applications",
    "joinus",
    "join",
    "work",
    "workwithus",
}
EXCLUDED_EMAIL_PREFIXES = {
    "noreply",
    "no-reply",
    "donotreply",
    "privacy",
    "legal",
    "security",
    "abuse",
    "press",
    "media",
    "sales",
    "billing",
    "invoice",
    "invoices",
    "dpo",
    "gdpr",
    "compliance",
    "accounts",
    "marketing",
    "partners",
    "partnerships",
}
PERSON_ROLE_RE = re.compile(
    r"\b(?:recruit(?:er|ing|ment)|talent|people (?:ops|operations|partner)|human resources|"
    r"founder|co-?founder|ceo|cto|chief technology officer|vp(?: of)? engineering|"
    r"head of (?:engineering|ai|ml|machine learning|talent|people))\b",
    re.I,
)
SPECULATIVE_POSITIVE_RE = re.compile(
    r"\b(?:don'?t see (?:a|the|an) (?:role|position|job|opening)[^.]{0,80}|"
    r"send (?:us )?your (?:cv|resume|r[ée]sum[ée])|open application|general application|"
    r"speculative application|always (?:looking|keen|happy) (?:for|to (?:hear|meet))|"
    r"talent (?:pool|community|network)|apply (?:anyway|in general)|even if there(?:'s| is) no)\b",
    re.I,
)
SPECULATIVE_NEGATIVE_RE = re.compile(
    r"\b(?:do not|don'?t|we no longer) accept (?:any )?(?:unsolicited|speculative) "
    r"(?:applications?|cvs?|resumes?)(?![^.]{0,60}\b(?:agenc|recruit(?:er|ment) firm|third[- ]part))",
    re.I,
)
REMOTE_POLICY_RE = re.compile(
    r"\b(?:remote[- ]first|fully remote|remote team|distributed team|work remotely|"
    r"hybrid|in[- ]office|office in|offices in|headquartered in|based in)\b",
    re.I,
)
MULTI_PART_TLDS = {
    "co.uk", "org.uk", "ac.uk", "com.au", "net.au", "co.in", "org.in", "co.jp", "co.kr",
    "com.sg", "com.br", "co.nz", "com.cn", "com.tw", "co.za", "com.mx", "com.tr",
}
EMAIL_RE = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.I)
MAX_PAGE_BYTES = 1_000_000
MAX_ROBOTS_BYTES = 256_000
MAX_EXTRA_PAGES = 5
MAX_REDIRECTS = 3
# Version 5: evidence carries the page type, domain, quote, retrieval time and role-level flag.
COMPANY_RESEARCH_VERSION = 5
__all__ = ["CAREERS_PATH_SEGMENTS", "COMPANY_RESEARCH_VERSION"]


def base_domain(host: str) -> str:
    labels = host.casefold().strip(".").split(".")
    if len(labels) >= 3 and ".".join(labels[-2:]) in MULTI_PART_TLDS:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])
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


def _is_careers_evidence_page(page_url: str, page_type: str = "") -> bool:
    """Careers evidence comes only from a page whose own URL/title is a careers or job page.

    The task that fetched the page (e.g. an eligibility follow-up) is irrelevant: a homepage,
    About or Products page is never relabelled as a careers page.
    """
    return (page_type or classify_page_type(page_url)) in TRUSTED_ELIGIBILITY_PAGE_TYPES


def _normalized_title(value: str) -> str:
    return re.sub(r"\W+", " ", (value or "").casefold()).strip()


def _role_level(facts: dict, job_title: str) -> bool:
    """The page is this role's own posting (not a generic careers or company page)."""
    wanted = _normalized_title(job_title)
    if not wanted or facts.get("page_type") != "job_posting":
        return False
    titles = [facts.get("title", "")] + [item.get("title", "") for item in facts.get("open_positions", [])]
    return any(wanted and wanted in _normalized_title(title) for title in titles)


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
    # Evidence is only ever taken from text a reader can see on the page.
    text = visible_text(page_html)[0][:30_000]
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
        "contact_forms": [],
        "ats_links": [],
        "tech_mentions": [],
        "speculative_positive": [],
        "speculative_negative": [],
        "remote_policy_evidence": [],
        "people": [],
        "headquarters": "",
        "is_product_page": bool(
            re.search(r"/(?:products?|platform|solutions?|services|features)(?:/|$)", urlparse(page_url).path, re.I)
        ),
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

    facts["contacts"] = _page_contacts(page_html, " ".join(sentences), page_url, host)
    facts["retrieved_at"] = now_iso()
    facts["contact_forms"] = forms_in_html(page_html, page_url)
    facts["ats_links"] = []
    for link in soup.find_all("a", href=True):
        destination = urljoin(page_url, str(link.get("href")))
        ats = detect_ats(destination)
        if ats:
            facts["ats_links"].append(
                {"provider": ats[0], "slug": ats[1], "url": destination, "evidence_url": page_url}
            )
    facts["tech_mentions"] = sorted(detect_tech(text))
    for sentence in sentences:
        shortened = sentence[:400]
        if SPECULATIVE_POSITIVE_RE.search(sentence) or EXPLICIT_JOB_ENQUIRY.search(sentence):
            facts["speculative_positive"].append(shortened)
        if SPECULATIVE_NEGATIVE_RE.search(sentence):
            facts["speculative_negative"].append(shortened)
        if REMOTE_POLICY_RE.search(sentence) and len(sentence) < 400:
            facts["remote_policy_evidence"].append(shortened)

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
        if "Person" in types and item.get("name") and PERSON_ROLE_RE.search(str(item.get("jobTitle") or "")):
            facts["people"].append(
                {
                    "name": str(item["name"])[:200],
                    "role": str(item.get("jobTitle"))[:200],
                    "email": str(item.get("email") or "").removeprefix("mailto:")[:320],
                    "evidence_url": page_url,
                    "source": "structured_data",
                }
            )
        if "Organization" in types:
            for founder in item.get("founder") or item.get("founders") or []:
                if isinstance(founder, dict) and founder.get("name"):
                    facts["people"].append(
                        {
                            "name": str(founder["name"])[:200],
                            "role": "Founder",
                            "email": "",
                            "evidence_url": page_url,
                            "source": "structured_data",
                        }
                    )
            address = item.get("address")
            if isinstance(address, list):
                address = address[0] if address else {}
            if isinstance(address, dict):
                place = ", ".join(
                    str(address.get(key))
                    for key in ("addressLocality", "addressRegion", "addressCountry")
                    if address.get(key) and isinstance(address.get(key), str)
                )
                if place:
                    facts["headquarters"] = place[:200]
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
    facts["page_type"] = classify_page_type(
        page_url, title, single_job_posting=len(facts["open_positions"]) == 1
    )
    return facts


def _page_contacts(page_html: str, page_text: str, page_url: str, host: str) -> list[dict]:
    """Recruitment emails published on an official page, classified by the contact hierarchy."""
    site_base = base_domain(host)
    careers_page = bool(re.search(r"career|jobs?|join|work-with-us|hiring", urlparse(page_url).path, re.I))
    found: dict[str, dict] = {}
    candidates = [m.split("?", 1)[0] for m in re.findall(r"mailto:([^\"'? >]+)", page_html, flags=re.I)]
    candidates += EMAIL_RE.findall(page_text)
    for raw in candidates:
        email = raw.strip().strip(".,;:").casefold()
        if email.count("@") != 1 or email in found:
            continue
        local, domain = email.split("@", 1)
        prefix = local.split("+", 1)[0]
        if prefix in EXCLUDED_EMAIL_PREFIXES or domain.endswith((".png", ".jpg", ".svg", ".webp")):
            continue
        context_match = re.search(rf".{{0,160}}{re.escape(email)}.{{0,80}}", page_text, re.I)
        context = context_match.group(0) if context_match else ""
        apply_context = bool(re.search(r"\b(?:cv|resume|apply|application|career|job|hiring|recruit)", context, re.I))
        domain_matches = base_domain(domain) == site_base
        if prefix in RECRUITMENT_EMAIL_PREFIXES:
            channel, rank, confidence = "official_recruitment_email", 1, 0.9 if domain_matches else 0.7
        elif careers_page and apply_context:
            channel, rank, confidence = "official_careers_contact", 2, 0.8 if domain_matches else 0.6
        else:
            continue
        found[email] = {
            "email": email,
            "evidence_url": page_url,
            "source_type": "generic_company_contact" if prefix in GENERIC_EMAIL_PREFIXES else "official_company_contact",
            "channel_type": channel,
            "rank": rank,
            "confidence": confidence,
            "domain_matches_site": domain_matches,
            "context": context[:240],
        }
    return list(found.values())


async def _fetch_public_html(
    client: httpx.AsyncClient, url: str, allowed_base: str | None = None
) -> tuple[str | None, str]:
    html, error, _final = await _fetch_public_html_final(client, url, allowed_base)
    return html, error


async def _fetch_public_html_final(
    client: httpx.AsyncClient, url: str, allowed_base: str | None = None
) -> tuple[str | None, str, str]:
    """GET a public HTML page, following at most three redirects inside the same site."""
    current = url
    allowed = allowed_base or base_domain(urlparse(url).hostname or "")
    for _hop in range(MAX_REDIRECTS + 1):
        async with client.stream("GET", current) as response:
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location", "")
                if not location:
                    return None, f"http_{response.status_code}", current
                target = urljoin(current, location)
                checked = _safe_official_url(target)
                if not checked or base_domain(checked[2]) != allowed:
                    return None, "redirect_off_site", current
                current = checked[0]
                continue
            if response.status_code != 200:
                return None, f"http_{response.status_code}", current
            if "html" not in response.headers.get("content-type", "").casefold():
                return None, "not_html", current
            page_bytes = await _read_limited(response, MAX_PAGE_BYTES)
            if page_bytes is None:
                return None, "page_too_large", current
            return page_bytes.decode(response.encoding or "utf-8", errors="replace"), "", current
    return None, "too_many_redirects", current


class CompanyWebsiteIntelligenceAgent(AgentService):
    agent_name = "CompanyWebsiteIntelligenceAgent"
    max_attempts = 2
    uses_network = True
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

                homepage_html, page_error, final_url = await _fetch_public_html_final(
                    client, target_url
                )
                if homepage_html is None:
                    return AgentOutcome(
                        status=TaskStatus.NEEDS_RESEARCH,
                        data={"status": page_error, "contacts": []},
                        reason="Official page could not be fetched as bounded HTML (only same-site redirects are followed).",
                    )
                final_host = (urlparse(final_url).hostname or host).casefold()
                if final_host != host:
                    # A same-site redirect (e.g. apex -> www): honour that host's robots.txt too.
                    final_robots_url = urljoin(f"{urlparse(final_url).scheme}://{final_host}/", "robots.txt")
                    async with client.stream("GET", final_robots_url) as final_robots_response:
                        if final_robots_response.status_code == 200:
                            body = await _read_limited(final_robots_response, MAX_ROBOTS_BYTES)
                            parser = RobotFileParser()
                            parser.set_url(final_robots_url)
                            parser.parse((body or b"").decode("utf-8", errors="replace").splitlines())
                            robots, robots_status = parser, 200
                            if not robots.can_fetch(USER_AGENT, final_url):
                                return AgentOutcome(
                                    status=TaskStatus.NEEDS_RESEARCH,
                                    data={"status": "robots_disallow", "contacts": []},
                                    reason="robots.txt disallows access; no page was fetched.",
                                )
                    host = final_host
                    target_url = final_url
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
                    page_html, page_error = await _fetch_public_html(
                        client, page_url, base_domain(host)
                    )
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
                            # The link was seen on this fetched page; its target was not fetched here.
                            "found_on": page_url,
                            "page_type": facts["page_type"],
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
                page_type = facts["page_type"]
                trusted = _is_careers_evidence_page(page_url, page_type)
                role_level = _role_level(facts, str(job.get("title") or ""))
                evidence.extend(
                    evidence_item(
                        url=page_url,
                        quote=claim,
                        claim=claim,
                        # Labelled by the page actually fetched, never by the task name.
                        source="employer_careers_page" if trusted else "company_website",
                        page_type=page_type,
                        role_level=role_level,
                        confidence=0.9 if role_level else 0.8 if trusted else 0.3,
                        retrieved_at=facts["retrieved_at"],
                        page_title=str(facts.get("title") or ""),
                    )
                    for claim in facts["india_eligibility_evidence"]
                )
                for contact in facts["contacts"]:
                    contacts_by_email.setdefault(contact["email"], contact)

            facts_by_url = {facts["page_url"]: facts for facts in page_facts}
            for item in evidence:
                page = facts_by_url.get(str(item.get("url") or ""))
                item.setdefault("domain", url_domain(str(item.get("url") or "")))
                item.setdefault(
                    "page_type", page["page_type"] if page else classify_page_type(str(item.get("url") or ""))
                )
                item.setdefault("retrieved_at", page["retrieved_at"] if page else now_iso())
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
            researched_at = datetime.now(UTC).isoformat(timespec="seconds")

            product_claims: list[dict[str, str]] = []
            for facts in page_facts:
                if facts["is_product_page"] or facts is home_facts:
                    if facts["summary"]:
                        product_claims.append({"url": facts["page_url"], "claim": facts["summary"][:600]})
            for claim in product_claims:
                evidence.append({**claim, "source": "company_website_products"})

            contact_forms: list[dict] = []
            seen_forms: set[str] = set()
            for facts in page_facts:
                for form in facts["contact_forms"]:
                    if form["url"] in seen_forms:
                        continue
                    seen_forms.add(form["url"])
                    contact_forms.append(form)
                    evidence.append(
                        {
                            "url": form["url"],
                            "claim": f"Official {form['purpose'].replace('_', ' ')} form found "
                            f"({'appropriate' if form['appropriate_for_recruitment'] else 'not appropriate'} for recruitment"
                            f"{'; CV upload supported' if form['supports_file_upload'] else ''}"
                            f"{'; CAPTCHA present' if form['captcha_detected'] else ''}).",
                            "source": "company_website_contact_form",
                        }
                    )
            ats_boards = list(
                {
                    (link["provider"], link["slug"]): link
                    for facts in page_facts
                    for link in facts["ats_links"]
                }.values()
            )
            for board in ats_boards:
                evidence.append(
                    {
                        "url": board["evidence_url"],
                        "claim": f"Official careers page links to the employer's {board['provider']} board ({board['url']}).",
                        "source": "company_website_ats_link",
                    }
                )
            speculative_positive = [c for facts in page_facts for c in facts["speculative_positive"]]
            speculative_negative = [c for facts in page_facts for c in facts["speculative_negative"]]
            if speculative_negative:
                speculative_status = "not_accepted"
            elif speculative_positive:
                speculative_status = "invited"
            else:
                speculative_status = "unknown"
            for claim in speculative_positive[:3] + speculative_negative[:3]:
                evidence.append(
                    {"url": careers_url or target_url, "claim": claim, "source": "company_website_speculative"}
                )
            people = list(
                {
                    (person["name"], person["role"]): person
                    for facts in page_facts
                    for person in facts["people"]
                }.values()
            )
            for person in people:
                if person.get("email") and "@" in person["email"]:
                    role = person["role"].casefold()
                    channel = (
                        "talent_acquisition"
                        if re.search(r"talent|people|human resources", role)
                        else "recruiter"
                        if "recruit" in role
                        else "founder_cto"
                    )
                    contacts_by_email.setdefault(
                        person["email"].casefold(),
                        {
                            "email": person["email"].casefold(),
                            "name": person["name"],
                            "role": person["role"],
                            "evidence_url": person["evidence_url"],
                            "source_type": "official_company_contact",
                            "channel_type": channel,
                            "rank": {"talent_acquisition": 3, "recruiter": 4}.get(channel, 5),
                            "confidence": 0.8,
                        },
                    )
            tech_mentions = sorted({tech for facts in page_facts for tech in facts["tech_mentions"]})
            remote_policy = list(dict.fromkeys(c for facts in page_facts for c in facts["remote_policy_evidence"]))[:6]
            headquarters = next((facts["headquarters"] for facts in page_facts if facts["headquarters"]), "")
            india_hiring_evidence = [
                item for facts in page_facts for item in facts["india_eligibility_evidence"]
            ]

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
                    "contacts": sorted(
                        contacts_by_email.values(), key=lambda item: item.get("rank", 99)
                    ),
                    "pages_researched": [row["url"] for row in pages],
                    "pages_skipped": skipped_pages,
                    # Phase 2 company intelligence. Unverified facts stay "unknown".
                    "official_url": target_url,
                    "researched_at": researched_at,
                    "about": home_facts["summary"] or "unknown",
                    "ai_ml_capabilities": technology_evidence[:8] or "unknown",
                    "tech_stack_mentions": tech_mentions or "unknown",
                    "tech_stack_note": "Technologies mentioned on the official site; not proof of internal use.",
                    "headquarters": headquarters or "unknown",
                    "remote_policy": remote_policy or "unknown",
                    "hiring_geography": india_hiring_evidence or "unknown",
                    "india_hiring": "evidence_found" if india_hiring_evidence else "unknown",
                    "contact_forms": contact_forms,
                    "ats_boards": ats_boards,
                    "speculative_status": speculative_status,
                    "speculative_evidence": (speculative_positive + speculative_negative)[:6],
                    "people": people,
                    "careers_email": next(
                        (c["email"] for c in contacts_by_email.values() if c.get("channel_type") == "official_recruitment_email"),
                        "unknown",
                    ),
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
