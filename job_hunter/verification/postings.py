"""Fetch the raw posting from the employer's ATS public API and validate it exactly (Codex P1-5).

The board and posting id come from the packet's application URL. The returned posting must have
exactly that id (an API that answers with another posting is a contradiction, not a pass), and
its title, location and visible text are returned for the eligibility and title checks.
Supported: Greenhouse, Lever, Ashby. Anything else is "not established" (held).
"""

from __future__ import annotations

import html
from dataclasses import dataclass, field

from job_hunter.posting_integrity import visible_text
from job_hunter.sources.ats import detect_ats_details, extract_posting_id
from job_hunter.verification.fetch import Fetched, VerifierFetcher

SUPPORTED = ("greenhouse", "lever", "ashby")


@dataclass
class RawPosting:
    status: str  # open | closed | mismatch | unknown | unsupported
    provider: str = ""
    board: str = ""
    posting_id: str = ""
    endpoint: str = ""
    http_status: int = 0
    response_sha256: str = ""
    title: str = ""
    location: str = ""
    text: str = ""
    detail: str = ""
    extra: dict = field(default_factory=dict)

    def evidence(self) -> dict:
        return {"provider": self.provider, "board": self.board, "posting_id": self.posting_id,
                "endpoint": self.endpoint, "http_status": self.http_status,
                "response_sha256": self.response_sha256, "title": self.title[:200], "location": self.location[:200],
                "detail": self.detail[:300]}


def _plain(html_text: str) -> str:
    return visible_text(html.unescape(html_text or ""))[0]


def _base(fetched: Fetched, **values) -> RawPosting:
    return RawPosting(endpoint=fetched.url, http_status=fetched.status, response_sha256=fetched.sha256, **values)


async def fetch_raw_posting(url: str, fetcher: VerifierFetcher) -> RawPosting:
    details = detect_ats_details(url or "")
    if not details or details["provider"] not in SUPPORTED:
        return RawPosting("unsupported", detail="Not a Greenhouse, Lever or Ashby posting URL.")
    provider, board = details["provider"], details["slug"]
    posting_id = extract_posting_id(provider, url)
    if not posting_id:
        return RawPosting("unknown", provider, board, detail="No posting id in the application URL.")
    common = {"provider": provider, "board": board, "posting_id": posting_id}
    if provider == "greenhouse":
        fetched = await fetcher.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{posting_id}")
        if fetched.status == 404:
            return _base(fetched, status="closed", detail="The Greenhouse API returned 404.", **common)
        payload = fetched.json() if fetched.status == 200 else None
        if not isinstance(payload, dict):
            return _base(fetched, status="unknown", detail=fetched.error or f"HTTP {fetched.status}.", **common)
        if str(payload.get("id") or "") != posting_id:
            return _base(fetched, status="mismatch", detail=f"The API returned posting {payload.get('id')!r}.", **common)
        location = str((payload.get("location") or {}).get("name") or "")
        return _base(fetched, status="open", title=str(payload.get("title") or ""), location=location,
                     text=_plain(str(payload.get("content") or "")), **common)
    if provider == "lever":
        host = "api.eu.lever.co" if details.get("region") == "eu" else "api.lever.co"
        fetched = await fetcher.get(f"https://{host}/v0/postings/{board}/{posting_id}")
        if fetched.status == 404:
            return _base(fetched, status="closed", detail="The Lever API returned 404.", **common)
        payload = fetched.json() if fetched.status == 200 else None
        if not isinstance(payload, dict):
            return _base(fetched, status="unknown", detail=fetched.error or f"HTTP {fetched.status}.", **common)
        if str(payload.get("id") or "").casefold() != posting_id:
            return _base(fetched, status="mismatch", detail=f"The API returned posting {payload.get('id')!r}.", **common)
        categories = payload.get("categories") or {}
        lists = " ".join(f"{item.get('text', '')} {_plain(str(item.get('content') or ''))}"
                         for item in payload.get("lists") or [] if isinstance(item, dict))
        text = " ".join([str(payload.get("descriptionPlain") or ""), lists, str(payload.get("additionalPlain") or "")])
        location = " · ".join(str(item) for item in [categories.get("location"), payload.get("workplaceType")] if item)
        return _base(fetched, status="open", title=str(payload.get("text") or ""), location=location, text=text,
                     **common)
    fetched = await fetcher.get(f"https://api.ashbyhq.com/posting-api/job-board/{board}")
    payload = fetched.json() if fetched.status == 200 else None
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
        return _base(fetched, status="unknown", detail=fetched.error or f"HTTP {fetched.status}.", **common)
    row = next((item for item in payload["jobs"] if isinstance(item, dict)
                and str(item.get("id") or "").casefold() == posting_id), None)
    if row is None or row.get("isListed") is False:
        return _base(fetched, status="closed", detail="The Ashby board no longer lists this posting id.", **common)
    location = " · ".join(str(item) for item in [row.get("location"), "Remote" if row.get("isRemote") else ""] if item)
    text = str(row.get("descriptionPlain") or "") or _plain(str(row.get("descriptionHtml") or ""))
    return _base(fetched, status="open", title=str(row.get("title") or ""), location=location, text=text, **common)
