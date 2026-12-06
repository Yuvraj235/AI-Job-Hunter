"""Canonical identifiers for employer postings (Phase B duplicate prevention).

The same vacancy often reaches the pipeline from several sources as separate jobs (different
location text, job type or aggregator). Job fingerprints keep them apart; the *posting key*
joins them again on the employer's own posting:

* an ATS posting with an identifier: ``ats:<provider>:<board>:<posting-id>``
  (``ats:greenhouse:exampleai:4012345``), whichever host or URL shape the link uses
  (``boards.greenhouse.io``, ``job-boards.greenhouse.io``, ``?gh_jid=``, the API URL);
* any other https page: ``url:<host><path>`` with ``www.``, the fragment, a trailing slash and
  every query parameter dropped, except parameters that identify a posting (``gh_jid``,
  ``jobid`` …), which are kept sorted.

``""`` means there is no usable employer URL; such jobs never get a packet anyway.
"""

from __future__ import annotations

from urllib.parse import parse_qsl, urlparse

from job_hunter.domains import board_slug_key
from job_hunter.sources.ats import detect_ats_details, extract_posting_id

#: Query parameters that identify a posting on an employer's own site.
POSTING_QUERY_KEYS = frozenset({"gh_jid", "jobid", "job_id", "jid", "id", "posting_id", "req", "reqid", "jobreqid"})


def canonical_posting_key(url: str) -> str:
    url = str(url or "").strip()
    if not url:
        return ""
    details = detect_ats_details(url)
    if details:
        posting_id = extract_posting_id(details["provider"], url)
        if posting_id:
            return f"ats:{details['provider']}:{board_slug_key(details['slug'])}:{posting_id}"[:300]
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").casefold().rstrip(".")
        port = parsed.port
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
        return ""
    if port not in {None, 80, 443}:
        return ""
    host = host.removeprefix("www.")
    path = "/".join(segment for segment in parsed.path.split("/") if segment)
    kept = sorted(
        (key.casefold(), value) for key, value in parse_qsl(parsed.query, keep_blank_values=False)
        if key.casefold() in POSTING_QUERY_KEYS
    )
    query = "&".join(f"{key}={value}" for key, value in kept)
    return f"url:{host}/{path}{'?' + query if query else ''}"[:300]
