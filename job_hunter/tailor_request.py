"""Tailor the CV for one job on the owner's request (``scripts/tailor_cv.py``).

The job comes from an official public posting URL (fetched with GET only, after robots.txt and
public-address checks) or from a job description the owner saved to a text file. LinkedIn and
Indeed pages are never fetched: the owner pastes their text into a file instead.

Job text is untrusted data. It only steers the *ordering and selection* of existing CV content
(``cv_tailor.tailor_cv``); ``verify_tailored_cv`` must pass or nothing is written. Skills the job
asks for that the CV does not show are reported and never added. Nothing is sent anywhere.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from job_hunter.agents.company_research import (
    MAX_PAGE_BYTES,
    MAX_ROBOTS_BYTES,
    _read_limited,
    _safe_official_url,
)
from job_hunter.config import Settings
from job_hunter.cv_export import ExportResult, export_for_owner, write_private_manifest
from job_hunter.cv_tailor import (
    TailoredCV,
    group_projects,
    merge_wrapped_lines,
    normalize_skill_groups,
    verify_tailored_cv,
    write_tailored_cv,
)
from job_hunter.cv_tailor import tailor_cv as build_tailored_cv
from job_hunter.policy import classify_india_eligibility, is_forbidden_application_url
from job_hunter.posting_integrity import remove_hidden_elements, visible_text
from job_hunter.resume_import import extract_profile, extract_text, sha256_file
from job_hunter.schemas import normalize_eligibility
from job_hunter.scoring import calculate_score
from job_hunter.sources.api_sources import USER_AGENT
from job_hunter.taxonomy import role_relevance

MAX_REDIRECTS = 5
MAX_TEXT_FILE_BYTES = 1_000_000
MAX_DESCRIPTION_CHARS = 40_000
MIN_DESCRIPTION_CHARS = 200
BLOCKED_SITE_MESSAGE = (
    "LinkedIn and Indeed pages are never fetched or automated. Copy the job description into a "
    "text file and run:\n"
    '  .venv/bin/python scripts/tailor_cv.py --text-file job.txt --company "Company" --title "Job title"'
)
_JOB_POSTING_TYPES = {"jobposting"}


class PostingUnavailable(RuntimeError):
    """The posting could not (or may not) be fetched; the message says what to do instead."""


@dataclass
class Posting:
    title: str
    company: str
    description: str
    url: str = ""


def is_blocked_job_site(url: str) -> bool:
    """LinkedIn (and its lnkd.in shortener) and Indeed, on any country domain."""
    if is_forbidden_application_url(url):
        return True
    try:
        host = (urlparse(url).hostname or "").casefold().rstrip(".")
    except ValueError:
        return False
    return host == "lnkd.in" or host.endswith(".lnkd.in")


# ---------------------------------------------------------------- parsing pages
def _clean_text(value: str) -> str:
    lines = [re.sub(r"[ \t ]+", " ", line).strip() for line in str(value or "").splitlines()]
    text = "\n".join(line for line in lines if line)
    return text[:MAX_DESCRIPTION_CHARS]


def _html_to_text(fragment: str) -> str:
    return _clean_text(visible_text(fragment or "", "\n")[0])


def _jsonld(soup: BeautifulSoup) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []

    def walk(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, dict):
            found.append(value)
            for key in ("@graph", "mainEntity", "mainEntityOfPage"):
                if key in value:
                    walk(value[key])

    for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        try:
            walk(json.loads(script.string or script.get_text() or ""))
        except (TypeError, ValueError):
            continue
    return found


def _is_job_posting(item: dict[str, Any]) -> bool:
    kinds = item.get("@type")
    kinds = kinds if isinstance(kinds, list) else [kinds]
    return any(str(kind or "").casefold() in _JOB_POSTING_TYPES for kind in kinds)


def _meta(soup: BeautifulSoup, *names: str) -> str:
    for name in names:
        tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
        if tag and tag.get("content"):
            return " ".join(str(tag["content"]).split())
    return ""


def posting_from_html(html: str, url: str = "") -> Posting:
    """Title, company and description from a posting page: schema.org JobPosting first, then
    the page's own headings and main text."""
    soup = BeautifulSoup(html or "", "html.parser")
    for item in _jsonld(soup):
        if not _is_job_posting(item):
            continue
        organization = item.get("hiringOrganization")
        company = organization.get("name") if isinstance(organization, dict) else organization
        description = _html_to_text(str(item.get("description") or ""))
        if description:
            return Posting(
                title=" ".join(str(item.get("title") or "").split()),
                company=" ".join(str(company or "").split()),
                description=description,
                url=url,
            )
    title = _meta(soup, "og:title", "twitter:title")
    if not title:
        heading = soup.find("h1")
        title = " ".join(heading.get_text(" ").split()) if heading else ""
    if not title and soup.title:
        title = " ".join(soup.title.get_text(" ").split())
    company = _meta(soup, "og:site_name", "application-name")
    for tag in soup(["script", "style", "noscript", "template", "svg", "nav", "header", "footer", "form"]):
        tag.decompose()
    remove_hidden_elements(soup)
    body = soup.find("main") or soup.find("article") or soup.body or soup
    return Posting(title=title, company=company, description=_clean_text(body.get_text("\n")), url=url)


def posting_from_text(text: str, *, title: str = "", company: str = "") -> Posting:
    description = _clean_text(text)
    if not title:
        first = next((line for line in description.splitlines() if line.strip()), "")
        title = first if len(first) <= 120 else ""
    return Posting(title=title, company=company, description=description)


def read_text_file(path: Path) -> str:
    if not path.is_file():
        raise PostingUnavailable(f"Text file not found: {path}")
    if path.stat().st_size > MAX_TEXT_FILE_BYTES:
        raise PostingUnavailable("The text file is larger than 1 MB; paste only the job description.")
    return path.read_bytes().decode("utf-8", errors="replace")


# ---------------------------------------------------------------- fetching
async def _robots_allows(client: httpx.AsyncClient, url: str, cache: dict[str, RobotFileParser | None]) -> bool:
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if origin not in cache:
        robots_url = urljoin(origin + "/", "robots.txt")
        async with client.stream("GET", robots_url) as response:
            if response.status_code in {404, 410}:
                cache[origin] = None  # no robots.txt: nothing is disallowed
            elif response.status_code == 200:
                body = await _read_limited(response, MAX_ROBOTS_BYTES)
                if body is None:
                    raise PostingUnavailable("robots.txt is too large to check; the page was not fetched.")
                parser = RobotFileParser()
                parser.set_url(robots_url)
                parser.parse(body.decode("utf-8", errors="replace").splitlines())
                cache[origin] = parser
            else:
                raise PostingUnavailable(
                    f"Could not check robots.txt (HTTP {response.status_code}); the page was not fetched. "
                    "Save the job description to a text file and use --text-file."
                )
    parser = cache[origin]
    return parser is None or parser.can_fetch(USER_AGENT, url)


async def fetch_posting(url: str, *, timeout: float = 20.0, transport: httpx.AsyncBaseTransport | None = None) -> Posting:
    """GET one public posting page. Every hop (redirects included) must be a public address,
    must not be LinkedIn/Indeed and must be allowed by that site's robots.txt."""
    if is_blocked_job_site(url):
        raise PostingUnavailable(BLOCKED_SITE_MESSAGE)
    robots: dict[str, RobotFileParser | None] = {}
    current = url
    async with httpx.AsyncClient(
        follow_redirects=False,
        timeout=httpx.Timeout(timeout),
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
        transport=transport,
    ) as client:
        for _hop in range(MAX_REDIRECTS + 1):
            if is_blocked_job_site(current):
                raise PostingUnavailable(BLOCKED_SITE_MESSAGE)
            checked = _safe_official_url(current)
            if not checked:
                raise PostingUnavailable(
                    "Only public http(s) pages on standard ports are fetched; this address was refused."
                )
            current = checked[0]
            if not await _robots_allows(client, current, robots):
                raise PostingUnavailable(
                    "The site's robots.txt does not allow fetching this page. Save the job description "
                    "to a text file and use --text-file."
                )
            async with client.stream("GET", current) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location", "")
                    if not location:
                        raise PostingUnavailable(f"HTTP {response.status_code} without a target.")
                    current = urljoin(current, location)
                    continue
                if response.status_code != 200:
                    raise PostingUnavailable(
                        f"The page answered HTTP {response.status_code}. If the posting needs a login, "
                        "save its text to a file and use --text-file."
                    )
                if "html" not in response.headers.get("content-type", "").casefold():
                    raise PostingUnavailable("The address is not an HTML page.")
                body = await _read_limited(response, MAX_PAGE_BYTES)
                if body is None:
                    raise PostingUnavailable("The page is larger than 1 MB; it was not read.")
                posting = posting_from_html(body.decode(response.encoding or "utf-8", errors="replace"), current)
                if len(posting.description) < MIN_DESCRIPTION_CHARS:
                    raise PostingUnavailable(
                        "Could not find the job description on that page (it may be built by JavaScript). "
                        "Save the job description to a text file and use --text-file."
                    )
                return posting
    raise PostingUnavailable("Too many redirects.")


# ---------------------------------------------------------------- the CV
def default_resume(settings: Settings) -> Path:
    preferred = settings.resume_dir / "yuvraj_resume_2026.pdf"
    if preferred.is_file():
        return preferred
    candidates = sorted(
        (path for path in settings.resume_dir.glob("*") if path.suffix.lower() in {".pdf", ".docx"}),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    ) if settings.resume_dir.is_dir() else []
    if not candidates:
        raise FileNotFoundError(f"No resume found in {settings.resume_dir}; pass --resume.")
    return candidates[0]


def profile_from_resume(path: Path, private_data_dir: Path) -> dict[str, Any]:
    """Read (never modify) the resume and extract the same profile the importer stores."""
    resolved = path.expanduser().resolve()
    try:
        relative = resolved.relative_to(private_data_dir.resolve()).as_posix()
    except ValueError:
        relative = resolved.name
    return extract_profile(extract_text(resolved), relative, sha256_file(resolved))


@dataclass
class TailorReport:
    posting: Posting
    score: int
    relevance: dict[str, Any]
    eligibility: dict[str, Any]
    match_details: dict[str, Any]
    truth: dict[str, Any]
    changes: list[str]
    private_files: dict[str, str] = field(default_factory=dict)
    export: ExportResult | None = None

    @property
    def passed(self) -> bool:
        return bool(self.truth.get("passed"))


def change_summary(cv: TailoredCV, profile: dict[str, Any]) -> list[str]:
    """What tailoring reordered or highlighted, in the owner's terms."""
    lines: list[str] = []
    original_groups = list(normalize_skill_groups(profile.get("skill_groups") or {}))
    tailored_groups = [name for name, _ in cv.skill_groups]
    if tailored_groups != original_groups:
        lines.append(f"Skill groups now in this order: {', '.join(tailored_groups)}.")
    if cv.key_skills:
        lines.append(f"Highlighted 'Key skills for this role' (all already in your CV): {', '.join(cv.key_skills)}.")
    originals = profile.get("experience") or []
    for original, role in zip(originals, cv.experience, strict=False):
        before = merge_wrapped_lines(original.get("bullets", []))
        if role["bullets"] and before and role["bullets"][0] != before[0]:
            where = " at ".join(item for item in (role.get("title"), role.get("company")) if item)
            lines.append(f"{where}: moved up “{role['bullets'][0][:110]}”.")
    original_projects = [item["header"] for item in group_projects(profile.get("projects") or [])]
    tailored_projects = [item["header"] for item in cv.projects]
    if tailored_projects and tailored_projects != original_projects:
        lines.append(f"Projects now lead with “{tailored_projects[0]}”.")
    if not lines:
        lines.append("Your CV's order already suited this job; nothing needed reordering.")
    return lines


def tailor_for_posting(
    posting: Posting,
    profile: dict[str, Any],
    settings: Settings,
    *,
    export: bool = True,
) -> TailorReport:
    """Match and tailor; write the private copy and the visible copy only if the truth check passes."""
    job: dict[str, Any] = {
        "id": None,
        "title": posting.title,
        "company": posting.company,
        "description": posting.description,
        "source_url": posting.url,
        "application_url": posting.url,
    }
    relevance = role_relevance(posting.title, posting.description)
    eligibility = classify_india_eligibility(
        job, [], relocation_enabled=settings.relocation_enabled,
        candidate_location=str(profile.get("location") or ""),
    )
    job["eligibility_status"] = normalize_eligibility(eligibility.get("status"))
    job["eligibility_details"] = dict(eligibility.get("details") or {})
    score, _breakdown, details = calculate_score(job, profile, english_only=settings.english_only)
    cv = build_tailored_cv(profile, job, details)
    truth = verify_tailored_cv(cv, profile)
    report = TailorReport(
        posting=posting, score=score, relevance=relevance, eligibility=eligibility,
        match_details=details, truth=truth, changes=change_summary(cv, profile),
    )
    if not truth["passed"]:
        return report  # nothing is written
    directory = settings.tailored_cv_dir / "adhoc"
    stem = f"cv_adhoc_{truth['rendered_sha256'][:10]}"
    report.private_files = write_tailored_cv(cv, directory, stem)
    write_private_manifest(directory, stem, {
        "job_id": None,
        "company": posting.company,
        "title": posting.title,
        "content_sha256": truth["rendered_sha256"],
        "tailored_at": _now_iso(),
        "source_url": posting.url,
        "key_skills": cv.key_skills,
        "missing_required_not_added": list(details.get("missing_required") or []),
    })
    if export:
        report.export = export_for_owner(
            report.private_files,
            company=posting.company,
            role=posting.title,
            content_sha256=truth["rendered_sha256"],
            export_setting=settings.tailored_cv_export_dir,
            private_data_dir=settings.private_data_dir,
            timezone=settings.timezone,
            force=True,  # asked for explicitly: re-create a copy the owner deleted
        )
    return report


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def format_report(report: TailorReport) -> str:
    posting = report.posting
    lines = [f"Job: {posting.title or 'Role'} at {posting.company or 'Unknown Company'}"]
    if not report.passed:
        lines.append("Truth check FAILED, so no file was written:")
        lines += [f"  - {item}" for item in report.truth.get("violations", [])[:10]]
        return "\n".join(lines)
    export = report.export
    if export and export.paths:
        lines.append("Tailored CV saved:")
        lines += [f"  {ext.upper()}: {path}" for ext, path in sorted(export.paths.items(), key=lambda kv: kv[0] != "pdf")]
        if export.status == "already_exported":
            lines.append("  (this exact version was already in your folder)")
    else:
        lines.append("Tailored CV saved (private copy only):")
        lines += [f"  {key.replace('_path', '').upper()}: {path}" for key, path in report.private_files.items() if path]
        if export and export.reason:
            lines.append(f"  Visible copy not made: {export.reason}")
    eligibility = report.eligibility
    lines.append(
        f"Match: {report.score}/100; {report.relevance.get('reason', '')} "
        f"India eligibility: {normalize_eligibility(eligibility.get('status'))}."
    )
    if normalize_eligibility(eligibility.get("status")) == "INELIGIBLE":
        lines.append(f"  Warning: {eligibility.get('reason', 'this posting appears closed to candidates in India.')}")
    lines.append("What changed (reordered and selected only; nothing was added):")
    lines += [f"  - {item}" for item in report.changes]
    required = list(report.match_details.get("missing_required") or [])
    preferred = list(report.match_details.get("missing_preferred") or [])
    if required or preferred:
        lines.append("Skills the job asks for that your CV does not show (reported, not added):")
        if required:
            lines.append(f"  - Required: {', '.join(required)}")
        if preferred:
            lines.append(f"  - Preferred: {', '.join(preferred)}")
    else:
        lines.append("Every technology the job names is already in your CV.")
    lines.append("Truth check: passed (every line traces back to your CV; the original file is unchanged).")
    return "\n".join(lines)
