from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from job_hunter.schemas import JobInput


@dataclass
class SourceFetchResult:
    source: str
    jobs: list[JobInput] = field(default_factory=list)
    error: str = ""
    fetched_at: datetime | None = None
    attribution: str = ""
    page_count: int = 1
    # Phase 2 health fields.
    rate_limited: bool = False
    method: str = ""
    raw_count: int = 0  # raw items seen before adapter-level parsing/filtering
    skip_reason: str = ""  # e.g. an optional API source is missing credentials


class JobSource(Protocol):
    name: str

    async def fetch(self, limit: int = 100) -> SourceFetchResult: ...


def strip_html(value: Any) -> str:
    if not value:
        return ""
    from job_hunter.posting_integrity import html_to_clean_text

    # Hidden elements (CSS, `hidden`, aria-hidden), scripts and comments are removed first, so
    # text a reader cannot see never becomes part of a job description.
    return html_to_clean_text(value)
