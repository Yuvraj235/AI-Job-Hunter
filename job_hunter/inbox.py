"""Read-only Gmail ingestion: Naukri job alerts, application confirmations and employer replies.

Separate from the compose client (``job_hunter.gmail``) on purpose:

- its own token file, granted **only** ``gmail.readonly``; a grant that includes any scope able
  to send, draft, change or delete mail is refused and never saved;
- it only ever issues ``GET`` requests to the Gmail API (plus the token refresh);
- it never opens a link from an email (Naukri leads are kept as title and company only);
- email content is untrusted data: only bounded fields are kept, never instructions.

Ingestion is idempotent on the Gmail message id and records an ``inbox_synced`` audit event,
which the verifier's duplicate check reads ("Gmail history read within 48 hours").
"""

from __future__ import annotations

import base64
import json
import os
import re
import tempfile
import time
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import select
from sqlalchemy.orm import Session

from job_hunter.config import Settings
from job_hunter.employer_identity import company_key
from job_hunter.gmail import (
    GMAIL_MESSAGES_URL,
    GMAIL_READONLY_SCOPE,
    GOOGLE_AUTH_URL,
    GOOGLE_TOKEN_URL,
)
from job_hunter.models import Application, AuditEvent, CompanyResearch, InboxMessage, Job
from job_hunter.posting_integrity import remove_hidden_elements, visible_text

#: Any of these in a grant means the token could send, draft, change or delete mail.
WRITE_CAPABLE_SCOPES = (
    "https://mail.google.com/", "gmail.compose", "gmail.send", "gmail.modify", "gmail.insert",
    "gmail.settings", "gmail.labels",
)
GMAIL_API_HOST = "gmail.googleapis.com"
MAX_BODY_CHARS = 200_000
MAX_LEADS = 50
LOOKBACK_DAYS = 14

ATS_SENDER_DOMAINS = (
    "greenhouse.io", "greenhouse-mail.io", "lever.co", "hire.lever.co", "ashbyhq.com", "workablemail.com",
    "workable.com", "smartrecruiters.com", "myworkday.com", "personio.de", "personio.com", "icims.com",
)
CONFIRMATION = re.compile(
    r"\b(?:thank(?:s| you) for (?:applying|your application|your interest in)|application (?:has been )?"
    r"(?:received|submitted)|we(?:'ve| have) received your application|your application (?:to|for|at)\b"
    r"|we received your application)", re.I)
REPLY_INTERVIEW = re.compile(r"\b(?:interview|next steps?|schedule (?:a|some) time|availability|phone screen"
                             r"|technical (?:round|assessment)|take[- ]home)\b", re.I)
REPLY_REJECTION = re.compile(r"\b(?:unfortunately|not (?:be )?moving forward|regret to|decided to (?:move|pursue)"
                             r"|other candidates|position has been filled|not selected)\b", re.I)
NAUKRI_ALERT = re.compile(r"\b(?:job alert|jobs? (?:matching|for you|based on)|recommended jobs?|new jobs?)\b", re.I)
_COMPANY_IN_SUBJECT = (
    re.compile(r"(?:applying|application|interest)\s+(?:to|at|with|for a role at)\s+(?P<company>[A-Z][\w&.\- ]{1,60}?)"
               r"(?:[!.,:|]|\s+-|\s+for\b|$)"),
    re.compile(r"^(?P<company>[A-Z][\w&.\- ]{1,60}?)\s*[-|:]\s*(?:application|thank|your application)", re.I),
)
_NOT_COMPANY = re.compile(
    r"^\s*(?:\d[\d\s.\-–]*(?:yrs?|years?)|₹|rs\.?|inr|\d+(?:\.\d+)?\s*(?:lpa|lacs?|lakhs?)|apply|view|save|"
    r"remote|hybrid|work from home|bengaluru|bangalore|mumbai|pune|hyderabad|chennai|delhi|noida|gurgaon|gurugram|"
    r"kolkata|ahmedabad|india|\d+(?:\.\d+)?\s*(?:★|stars?|reviews?)|posted|\d+\s*days? ago|today|new)(?!\w)", re.I)


class InboxError(RuntimeError):
    pass


def _write_capable(scope: str) -> list[str]:
    granted = scope.split()
    return [item for item in granted if any(marker in item for marker in WRITE_CAPABLE_SCOPES)]


class GmailReadonlyClient:
    """OAuth client for ``gmail.readonly`` only. It cannot send: no send scope is requested or
    accepted, and :meth:`_get` refuses anything but a GET to the Gmail API."""

    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        self.settings = settings
        self.client = client or httpx.Client(timeout=20.0)
        self.token_path = settings.private_data_dir / "google" / "gmail-readonly-token.json"

    @property
    def configured(self) -> bool:
        return bool(self.settings.google_oauth_client_id and self.settings.google_oauth_client_secret)

    @property
    def connected(self) -> bool:
        token = self._load_token() or {}
        scope = str(token.get("scope") or "")
        return bool(self.configured and token.get("refresh_token") and GMAIL_READONLY_SCOPE in scope.split()
                    and not _write_capable(scope))

    def authorization_url(self, state: str) -> str:
        if not self.configured:
            raise InboxError("Set GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET first.")
        query = urlencode({
            "client_id": self.settings.google_oauth_client_id, "redirect_uri": self.settings.google_oauth_redirect_uri,
            "response_type": "code", "scope": GMAIL_READONLY_SCOPE, "access_type": "offline", "prompt": "consent",
            "include_granted_scopes": "false", "state": state,
        })
        return f"{GOOGLE_AUTH_URL}?{query}"

    def exchange_code(self, code: str) -> None:
        response = self.client.post(GOOGLE_TOKEN_URL, data={
            "code": code, "client_id": self.settings.google_oauth_client_id,
            "client_secret": self.settings.google_oauth_client_secret,
            "redirect_uri": self.settings.google_oauth_redirect_uri, "grant_type": "authorization_code",
        })
        if response.is_error:
            raise InboxError(f"Google token exchange failed (HTTP {response.status_code}).")
        payload = response.json()
        scope = str(payload.get("scope") or "")
        if GMAIL_READONLY_SCOPE not in scope.split():
            raise InboxError("Google did not grant the Gmail read-only scope.")
        if extra := _write_capable(scope):
            raise InboxError("Refused: this grant could also send or change mail (" + ", ".join(extra)
                             + "). Connect the read-only inbox with the read-only scope alone.")
        if not payload.get("refresh_token"):
            raise InboxError("Google did not return an offline refresh token; reconnect and consent.")
        payload["expires_at"] = int(time.time()) + int(payload.get("expires_in", 3600))
        self._save_token(payload)

    def _access_token(self) -> str:
        token = self._load_token()
        if not self.configured or not token or not token.get("refresh_token"):
            raise InboxError("Connect the read-only inbox first.")
        if _write_capable(str(token.get("scope") or "")):
            raise InboxError("The saved read-only token has a scope that could send or change mail; refusing.")
        if int(token.get("expires_at", 0)) > int(time.time()) + 60 and token.get("access_token"):
            return str(token["access_token"])
        response = self.client.post(GOOGLE_TOKEN_URL, data={
            "client_id": self.settings.google_oauth_client_id, "client_secret": self.settings.google_oauth_client_secret,
            "refresh_token": token["refresh_token"], "grant_type": "refresh_token",
        })
        if response.is_error:
            raise InboxError(f"Google token refresh failed (HTTP {response.status_code}).")
        refreshed = response.json()
        if _write_capable(str(refreshed.get("scope") or "")):
            raise InboxError("The refreshed token has a scope that could send or change mail; refusing.")
        token.update(refreshed)
        token["expires_at"] = int(time.time()) + int(refreshed.get("expires_in", 3600))
        self._save_token(token)
        return str(token["access_token"])

    def _get(self, url: str, params: dict[str, Any] | None = None) -> dict:
        if urlparse(url).hostname != GMAIL_API_HOST:
            raise InboxError("The read-only inbox only reads from the Gmail API.")
        response = self.client.get(url, params=params, headers={"Authorization": f"Bearer {self._access_token()}"})
        if response.is_error:
            raise InboxError(f"Gmail read failed (HTTP {response.status_code}).")
        return response.json()

    def list_message_ids(self, query: str, max_results: int = 100) -> list[str]:
        payload = self._get(GMAIL_MESSAGES_URL, {"q": query, "maxResults": max(1, min(max_results, 500))})
        return [str(item.get("id")) for item in payload.get("messages") or [] if item.get("id")]

    def get_message(self, message_id: str) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", message_id or ""):
            raise InboxError("Invalid Gmail message id.")
        return self._get(f"{GMAIL_MESSAGES_URL}/{message_id}", {"format": "full"})

    def _load_token(self) -> dict | None:
        try:
            return json.loads(self.token_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return None

    def _save_token(self, token: dict) -> None:
        self.token_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.token_path.parent, 0o700)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.token_path.parent, delete=False) as handle:
            json.dump(token, handle)
            temporary = Path(handle.name)
        os.chmod(temporary, 0o600)
        temporary.replace(self.token_path)


# --------------------------------------------------------------------------- parsing
def _decode(data: str) -> str:
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")
    except (ValueError, TypeError):
        return ""


def _parts(payload: dict) -> list[dict]:
    stack, found = [payload], []
    while stack and len(found) < 50:
        part = stack.pop()
        found.append(part)
        stack.extend(part.get("parts") or [])
    return found


def message_fields(message: dict) -> dict[str, Any]:
    """Headers, sender domain, received time, plain text and raw HTML (bounded) of a Gmail message."""
    payload = dict(message.get("payload") or {})
    headers = {str(item.get("name", "")).casefold(): str(item.get("value", ""))
               for item in payload.get("headers") or []}
    display, address = parseaddr(headers.get("from", ""))
    html_parts, text_parts = [], []
    for part in _parts(payload):
        data = (part.get("body") or {}).get("data")
        if not data:
            continue
        if part.get("mimeType") == "text/html":
            html_parts.append(_decode(data))
        elif part.get("mimeType") == "text/plain":
            text_parts.append(_decode(data))
    html = "\n".join(html_parts)[:MAX_BODY_CHARS]
    text = "\n".join(text_parts)[:MAX_BODY_CHARS] or (visible_text(html, "\n")[0] if html else "")
    try:
        received = datetime.fromtimestamp(int(message.get("internalDate") or 0) / 1000, tz=UTC)
    except (TypeError, ValueError):
        received = datetime.now(UTC)
    return {
        "id": str(message.get("id") or ""), "thread_id": str(message.get("threadId") or ""),
        "labels": list(message.get("labelIds") or []), "subject": " ".join(headers.get("subject", "").split())[:300],
        "sender_name": display[:200], "sender_domain": address.rpartition("@")[2].casefold()[:300],
        "received_at": received, "text": text, "html": html,
    }


def _domain_is(domain: str, candidates: tuple[str, ...]) -> bool:
    return any(domain == item or domain.endswith("." + item) for item in candidates)


def naukri_leads(html: str, text: str = "") -> list[dict[str, str]]:
    """Job title and company only, from a Naukri alert's job cards. Links are never opened or kept."""
    leads: list[dict[str, str]] = []
    if not html:
        return leads
    soup = BeautifulSoup(html, "html.parser")
    remove_hidden_elements(soup)
    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href") or "")
        host = (urlparse(href).hostname or "").casefold()
        if not (host == "naukri.com" or host.endswith(".naukri.com")) or "job-listings" not in href:
            continue
        title = " ".join(anchor.get_text(" ").split())
        if not (3 <= len(title) <= 120) or not re.search(r"[A-Za-z]{2}", title) or _NOT_COMPANY.match(title):
            continue
        company = ""
        for string in anchor.find_all_next(string=True, limit=12):
            value = " ".join(str(string).split())
            if value and value != title and not _NOT_COMPANY.match(value) and 2 <= len(value) <= 100:
                company = value
                break
        lead = {"title": title[:200], "company": company[:200]}
        if company and lead not in leads:
            leads.append(lead)
        if len(leads) >= MAX_LEADS:
            break
    return leads


def company_from_confirmation(subject: str, sender_name: str) -> str:
    for pattern in _COMPANY_IN_SUBJECT:
        if match := pattern.search(subject or ""):
            return match.group("company").strip(" -|:")
    name = re.sub(r"\b(?:hiring|recruiting|recruitment|talent(?: acquisition)?|careers?|jobs?|team|hr|"
                  r"people|no-?reply)\b", "", sender_name or "", flags=re.I)
    name = " ".join(name.replace("@", " ").split()).strip(" -|:,")
    return name if 2 <= len(name) <= 80 else ""


def classify(fields: dict[str, Any], known_domains: dict[str, str]) -> tuple[str, dict[str, Any], str]:
    """(kind, parsed, company). ``known_domains`` maps employer email domains to company names."""
    domain, subject, text = fields["sender_domain"], fields["subject"], fields["text"][:20_000]
    if "SENT" in fields["labels"] or "DRAFT" in fields["labels"]:
        return "other", {}, ""
    if _domain_is(domain, ("naukri.com",)):
        if NAUKRI_ALERT.search(subject) or NAUKRI_ALERT.search(text[:3000]):
            return "naukri_alert", {"leads": naukri_leads(fields["html"], text)}, ""
        return "other", {}, ""
    sample = f"{subject}\n{text[:3000]}"
    known = next((name for key, name in known_domains.items() if _domain_is(domain, (key,))), "")
    if CONFIRMATION.search(sample) and (known or _domain_is(domain, ATS_SENDER_DOMAINS)):
        company = known or company_from_confirmation(subject, fields["sender_name"])
        return "application_confirmation", {"via_ats": _domain_is(domain, ATS_SENDER_DOMAINS)}, company
    if known or _domain_is(domain, ATS_SENDER_DOMAINS):
        outcome = ("rejection" if REPLY_REJECTION.search(sample) else
                   "interview" if REPLY_INTERVIEW.search(sample) else "other")
        company = known or company_from_confirmation(subject, fields["sender_name"])
        if company:
            return "employer_reply", {"outcome": outcome}, company
    return "other", {}, ""


def known_employer_domains(session: Session) -> dict[str, str]:
    """Email domains of employers the candidate has a packet for (recipient or researched domain)."""
    domains: dict[str, str] = {}
    for application, job in session.execute(select(Application, Job).join(Job, Application.job_id == Job.id)):
        recipient = str(application.recipient or "")
        if "@" in recipient:
            domains.setdefault(recipient.rpartition("@")[2].casefold(), job.company)
    keys = {company_key(job.company): job.company for job in session.scalars(
        select(Job).join(Application, Application.job_id == Job.id))}
    for research in session.scalars(select(CompanyResearch).where(CompanyResearch.company_key.in_(list(keys)))):
        domain = str(research.domain or "").casefold().removeprefix("www.")
        if domain and "." in domain:
            domains.setdefault(domain, keys.get(research.company_key, research.company))
    return domains


def _link(session: Session, company: str) -> tuple[int | None, int | None]:
    key = company_key(company)
    if not key:
        return None, None
    rows = session.execute(select(Application, Job).join(Job, Application.job_id == Job.id)
                           .order_by(Application.id.desc())).all()
    for application, job in rows:
        if company_key(job.company) == key:
            return application.id, job.id
    return None, None


def ingest_inbox(
    session: Session, client: GmailReadonlyClient, *, days: int = LOOKBACK_DAYS, max_messages: int = 100,
) -> dict[str, Any]:
    """Read recent alerts, confirmations and replies once each; never sends or changes mail."""
    if not client.connected:
        return {"connected": False, "ingested": 0,
                "note": "The read-only inbox is not connected; nothing was read."}
    days = max(1, min(days, 60))
    queries = (
        f"from:naukri.com newer_than:{days}d",
        f"newer_than:{days}d -from:me -in:sent -in:drafts (subject:application OR subject:applying OR "
        f"subject:interview OR subject:candidacy OR subject:\"next steps\" OR from:greenhouse.io OR from:lever.co "
        f"OR from:ashbyhq.com OR from:workablemail.com OR from:smartrecruiters.com)",
    )
    ids: list[str] = []
    for query in queries:
        for message_id in client.list_message_ids(query, max_messages):
            if message_id not in ids:
                ids.append(message_id)
    seen = set(session.scalars(select(InboxMessage.gmail_message_id).where(
        InboxMessage.gmail_message_id.in_(ids)))) if ids else set()
    domains = known_employer_domains(session)
    counts: dict[str, int] = {}
    for message_id in [item for item in ids if item not in seen][:max_messages]:
        fields = message_fields(client.get_message(message_id))
        kind, parsed, company = classify(fields, domains)
        application_id, job_id = _link(session, company) if company else (None, None)
        session.add(InboxMessage(
            gmail_message_id=fields["id"] or message_id, thread_id=fields["thread_id"][:64], kind=kind,
            sender_domain=fields["sender_domain"], subject=fields["subject"], company=company[:300],
            company_key=company_key(company)[:300], application_id=application_id, job_id=job_id, parsed=parsed,
            received_at=fields["received_at"],
        ))
        counts[kind] = counts.get(kind, 0) + 1
    session.add(AuditEvent(event_type="inbox_synced", entity_type="inbox", entity_id="gmail_readonly",
                           details={"actor": "inbox", "listed": len(ids), "new": sum(counts.values()),
                                    "kinds": counts, "lookback_days": days}))
    session.commit()
    return {"connected": True, "listed": len(ids), "ingested": sum(counts.values()), "kinds": counts}


def naukri_lead_rows(session: Session, *, days: int = 30) -> list[dict[str, Any]]:
    """Leads from Naukri alerts (title and company only). They become jobs only once an official
    employer posting is found by the normal pipeline; nothing is applied to on Naukri."""
    since = datetime.now(UTC) - timedelta(days=days)
    rows = []
    for message in session.scalars(select(InboxMessage).where(
            InboxMessage.kind == "naukri_alert", InboxMessage.received_at >= since.replace(tzinfo=None))
            .order_by(InboxMessage.received_at.desc())):
        for lead in (message.parsed or {}).get("leads") or []:
            rows.append({"title": lead.get("title", ""), "company": lead.get("company", ""),
                         "received_at": str(message.received_at), "message_id": message.id})
    return rows
