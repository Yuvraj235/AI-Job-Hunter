"""Evidence provenance: label evidence by the page actually fetched (P0 audit item 4).

A page's type comes from its own URL path, title and structured data, never from the
task that fetched it. A homepage, About or Products page is never a careers page, even
when it was fetched during an eligibility follow-up.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

CAREERS_PATH_SEGMENTS = {
    "career",
    "careers",
    "job",
    "jobs",
    "open-positions",
    "open-roles",
    "work-with-us",
    "join-us",
    "join-our-team",
    "vacancies",
    "hiring",
}
PAGE_TYPE_SEGMENTS: tuple[tuple[str, set[str]], ...] = (
    ("about", {"about", "about-us", "company", "team", "our-team", "mission", "story", "our-story",
               "who-we-are", "culture", "values", "leadership", "investors"}),
    ("products", {"product", "products", "platform", "solutions", "solution", "features", "services",
                  "pricing", "use-cases", "technology", "customers", "integrations"}),
    ("blog", {"blog", "news", "press", "insights", "articles", "resources", "stories", "newsroom"}),
    ("legal", {"privacy", "privacy-policy", "terms", "legal", "cookies", "cookie-policy", "gdpr", "imprint"}),
    ("contact", {"contact", "contact-us", "support", "help"}),
)
CAREERS_TITLE_RE = re.compile(
    r"^(?:careers?|jobs|join us|join our team|open (?:positions|roles)|work with us)\b|"
    r"\b(?:careers?|jobs|open (?:positions|roles)) (?:at|@|with)\b",
    re.I,
)
TRUSTED_ELIGIBILITY_PAGE_TYPES = {"careers", "job_posting"}


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def url_domain(url: str) -> str:
    try:
        return (urlparse(url or "").hostname or "").casefold().rstrip(".")
    except ValueError:
        return ""


def _segments(url: str) -> list[str]:
    try:
        path = urlparse(url or "").path
    except ValueError:
        return []
    return [segment.casefold() for segment in path.split("/") if segment]


def classify_page_type(url: str, title: str = "", *, single_job_posting: bool = False) -> str:
    """Return ``homepage`` / ``careers`` / ``job_posting`` / ``about`` / ``products`` /
    ``blog`` / ``legal`` / ``contact`` / ``other`` for the page actually fetched."""
    segments = _segments(url)
    if not segments:
        return "homepage"
    careers_index = next((i for i, segment in enumerate(segments) if segment in CAREERS_PATH_SEGMENTS), None)
    content_index = next(
        (i for i, segment in enumerate(segments) for name, names in PAGE_TYPE_SEGMENTS
         if name in {"blog", "legal"} and segment in names),
        None,
    )
    if content_index is not None and (careers_index is None or content_index < careers_index):
        # "/blog/hiring" is an article about hiring, not a careers page.
        return next(name for name, names in PAGE_TYPE_SEGMENTS if segments[content_index] in names)
    if careers_index is not None:
        if single_job_posting and careers_index < len(segments) - 1:
            return "job_posting"
        return "careers"
    segment_set = set(segments)
    for page_type, names in PAGE_TYPE_SEGMENTS:
        if segment_set & names:
            return page_type
    if title and CAREERS_TITLE_RE.search(title.strip()):
        return "careers"
    return "other"


def page_type_of(item: dict[str, Any]) -> str:
    """Page type of a stored evidence item; legacy items are re-derived from their URL only."""
    stored = str(item.get("page_type") or "")
    return stored or classify_page_type(str(item.get("url") or ""))


def is_trusted_eligibility_evidence(item: dict[str, Any]) -> bool:
    """Official careers or job-posting page evidence (never homepage/About/Products)."""
    return page_type_of(item) in TRUSTED_ELIGIBILITY_PAGE_TYPES


def evidence_item(
    *,
    url: str,
    quote: str,
    claim: str = "",
    source: str,
    page_type: str,
    role_level: bool,
    confidence: float,
    retrieved_at: str = "",
    page_title: str = "",
) -> dict[str, Any]:
    item = {
        "url": url,
        "domain": url_domain(url),
        "page_type": page_type,
        "quote": quote[:300],
        "claim": claim or quote[:600],
        "source": source,
        "retrieved_at": retrieved_at or now_iso(),
        "role_level": role_level,
        "confidence": round(float(confidence), 2),
    }
    if page_title:
        item["page_title"] = " ".join(page_title.split())[:200]
    return item
