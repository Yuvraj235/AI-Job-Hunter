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
    from bs4 import BeautifulSoup

    return " ".join(BeautifulSoup(str(value), "html.parser").stripped_strings)
