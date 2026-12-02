from __future__ import annotations

import ipaddress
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
        evidence: list[dict[str, str]] = []
        contacts: list[dict[str, str]] = []
        try:
            async with httpx.AsyncClient(
                follow_redirects=False,
                timeout=timeout,
                headers={"User-Agent": USER_AGENT},
            ) as client:
                robots_url = urljoin(origin_url, "robots.txt")
                async with client.stream("GET", robots_url) as robots_response:
                    if robots_response.status_code not in {200, 404}:
                        return AgentOutcome(
                            status=TaskStatus.NEEDS_RESEARCH,
                            data={"status": "robots_unavailable", "contacts": []},
                            reason="Could not verify robots.txt; company page fetch was skipped.",
                        )
                    robots_body = (
                        await _read_limited(robots_response, MAX_ROBOTS_BYTES)
                        if robots_response.status_code == 200
                        else b""
                    )
                    if robots_response.status_code == 200 and robots_body is None:
                        return AgentOutcome(
                            status=TaskStatus.NEEDS_RESEARCH,
                            data={"status": "robots_too_large", "contacts": []},
                            reason="robots.txt exceeded the bounded size limit; company page fetch was skipped.",
                        )
                if robots_response.status_code == 200:
                    parser = RobotFileParser()
                    parser.set_url(robots_url)
                    parser.parse(
                        (robots_body or b"").decode("utf-8", errors="replace").splitlines()
                    )
                    if not parser.can_fetch(USER_AGENT, target_url):
                        return AgentOutcome(
                            status=TaskStatus.NEEDS_RESEARCH,
                            data={"status": "robots_disallow", "contacts": []},
                            reason="robots.txt disallows access; no page was fetched.",
                        )

                async with client.stream("GET", target_url) as response:
                    if response.status_code != 200:
                        return AgentOutcome(
                            status=TaskStatus.NEEDS_RESEARCH,
                            data={"status": "fetch_unavailable", "contacts": []},
                            reason="Official page did not return HTTP 200; redirects are not followed.",
                        )
                    if "html" not in response.headers.get("content-type", "").casefold():
                        return AgentOutcome(
                            status=TaskStatus.NEEDS_RESEARCH,
                            data={"status": "not_html", "contacts": []},
                            reason="Official website response was not HTML.",
                        )
                    page_bytes = await _read_limited(response, MAX_PAGE_BYTES)
                    if page_bytes is None:
                        return AgentOutcome(
                            status=TaskStatus.NEEDS_RESEARCH,
                            data={"status": "page_too_large", "contacts": []},
                            reason="Official page exceeded the bounded research size limit.",
                        )
                    page_html = page_bytes.decode(response.encoding or "utf-8", errors="replace")
                    response_url = str(response.url)

            soup = BeautifulSoup(page_html, "html.parser")
            title = soup.title.get_text(" ", strip=True) if soup.title else ""
            meta = soup.find("meta", attrs={"name": re.compile("description", re.I)})
            summary = str(meta.get("content", ""))[:1000] if meta else ""
            page_text = " ".join(soup.stripped_strings)[:30_000]
            for link in soup.find_all("a", href=True):
                href = str(link.get("href"))
                label = link.get_text(" ", strip=True)
                destination = urljoin(response_url, href)
                parsed = urlparse(destination)
                label_path = f"{label} {parsed.path}".casefold()
                if (
                    parsed.hostname
                    and parsed.hostname.casefold() == host
                    and any(word in label_path for word in ("career", "jobs"))
                ):
                    evidence.append(
                        {
                            "url": destination,
                            "claim": f"Official careers/jobs link found: {label or parsed.path}.",
                            "source": "company_website",
                        }
                    )

            for match in re.findall(r"mailto:([^\"? >]+)", page_html, flags=re.I):
                email = match.split("?", 1)[0].strip().casefold()
                prefix = email.split("@", 1)[0].split("+", 1)[0]
                if "@" in email and prefix in GENERIC_EMAIL_PREFIXES:
                    contacts.append(
                        {
                            "email": email,
                            "evidence_url": response_url,
                            "source_type": "generic_company_contact",
                        }
                    )

            work_context = (
                "remote",
                "work",
                "employee",
                "candidate",
                "applicant",
                "hiring",
                "employment",
                "role",
                "job",
                "eligible",
            )
            for sentence in re.split(r"(?<=[.!?])\s+", page_text):
                claim = sentence.strip()
                normalized = claim.casefold()
                has_india_scope = any(
                    term in normalized
                    for term in (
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
                    )
                )
                has_worldwide_scope = any(
                    term in normalized
                    for term in (
                        "work from anywhere",
                        "anywhere in the world",
                        "remote worldwide",
                        "worldwide remote",
                        "remote anywhere",
                        "global remote role",
                        "distributed team hiring worldwide",
                    )
                )
                if (has_india_scope or has_worldwide_scope) and any(
                    word in normalized for word in work_context
                ):
                    source = (
                        "employer_careers_page"
                        if message.task_type == "eligibility_followup_research"
                        else "company_website_job_eligibility"
                    )
                    evidence.append({"url": response_url, "claim": claim[:600], "source": source})

            return AgentOutcome(
                status=TaskStatus.COMPLETED,
                data={
                    "status": "researched",
                    "company": job.get("company", ""),
                    "domain": host,
                    "homepage_title": title,
                    "summary": summary,
                    "careers_url": next(
                        (item["url"] for item in evidence if "careers/jobs link" in item["claim"]),
                        "",
                    ),
                    "contacts": contacts,
                },
                evidence=evidence,
                reason="Fetched one public company page after robots.txt and address checks; redirects and protected pages are not followed.",
            )
        except (httpx.HTTPError, ValueError, OSError) as exc:
            return AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data={"status": "fetch_error", "contacts": []},
                reason=f"Official company page research stopped safely: {type(exc).__name__}.",
            )
