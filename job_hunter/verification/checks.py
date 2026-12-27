"""The six verifier checks (docs/VERIFIER_DESIGN.md section 4).

Each returns ``{"status": "established" | "not_established" | "contradicted", "reason", "evidence",
"live_only"}``. ``live_only`` marks a sub-check that holds a live action but is not required in
shadow mode (Gmail history until read-only ingestion runs).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from job_hunter.application_attempts import active_claim, current_identity_problems
from job_hunter.application_review import build_tailored_cv
from job_hunter.candidate_facts import verified_links, verified_value
from job_hunter.config import Settings
from job_hunter.cv_tailor import verify_tailored_cv
from job_hunter.employer_identity import company_key
from job_hunter.models import (
    Application,
    ApplicationAttempt,
    AuditEvent,
    InboxMessage,
    Job,
    TailoredCV,
)
from job_hunter.postings import canonical_posting_key
from job_hunter.sources.ats import ASHBY_HOSTS, GREENHOUSE_HOSTS, LEVER_HOSTS, detect_ats_details
from job_hunter.truth import candidate_confirmed_answers, validate_answers, validate_cover_letter
from job_hunter.verification import eligibility_rules as rules
from job_hunter.verification.fetch import VerifierFetcher
from job_hunter.verification.postings import RawPosting

ESTABLISHED, NOT_ESTABLISHED, CONTRADICTED = "established", "not_established", "contradicted"
DUPLICATE_WINDOW = timedelta(days=30)
INBOX_FRESH = timedelta(hours=48)
ATS_HOSTS = set(GREENHOUSE_HOSTS) | set(LEVER_HOSTS) | set(ASHBY_HOSTS)
#: Attempt states that mean the application may already have reached the employer (P0-3:
#: an uncertain attempt stays blocked without authoritative proof).
REACHED_STATES = ("submitted", "handed_off", "awaiting_owner_confirmation", "uncertain")
HEADER_FIELDS = ("full_name", "email", "phone", "location")
LINK_FIELDS = ("linkedin", "github", "website")


def result(status: str, reason: str, evidence: dict[str, Any] | None = None, *, live_only: bool = False) -> dict:
    return {"status": status, "reason": reason, "evidence": evidence or {}, "live_only": live_only}


def _title_key(value: str) -> str:
    return " ".join(re.sub(r"[^\w+#]+", " ", (value or "").casefold()).split())


# ------------------------------------------------------------------ 4.1 / 4.3 / 4.4
def official_vacancy(raw: RawPosting, job: Job) -> dict:
    if raw.status in {"unsupported", "unknown"}:
        return result(NOT_ESTABLISHED, f"The posting could not be retrieved from the employer's ATS: {raw.detail}",
                      raw.evidence())
    if raw.status == "mismatch":
        return result(CONTRADICTED, f"The ATS returned a different posting: {raw.detail}", raw.evidence())
    if raw.status == "closed":
        return result(ESTABLISHED, "The ATS knows this posting id (now closed).", raw.evidence())
    wanted, found = _title_key(job.title), _title_key(raw.title)
    if not found or not wanted or (wanted != found and wanted not in found and found not in wanted):
        return result(CONTRADICTED, f"The posting's title ({raw.title!r}) differs from the job's ({job.title!r}).",
                      raw.evidence())
    return result(ESTABLISHED, "The employer's ATS returned exactly this posting id with the same title.",
                  raw.evidence())


def vacancy_status(raw: RawPosting) -> dict:
    if raw.status == "open":
        return result(ESTABLISHED, "Open, checked in this run.", {"endpoint": raw.endpoint})
    if raw.status == "closed":
        return result(CONTRADICTED, f"Closed: {raw.detail}", {"endpoint": raw.endpoint})
    return result(NOT_ESTABLISHED, "Open status could not be established; unknown is never treated as open.",
                  {"endpoint": raw.endpoint, "detail": raw.detail})


def destination(session: Session, application: Application, raw: RawPosting) -> dict:
    url = str(application.application_url or "")
    host = (urlparse(url).hostname or "").casefold()
    details = detect_ats_details(url) or {}
    evidence = {"host": host, "board": details.get("slug", ""), "provider": details.get("provider", "")}
    if host not in ATS_HOSTS:
        return result(NOT_ESTABLISHED if not raw.provider else CONTRADICTED,
                      f"The application host {host or '(none)'} is not on the ATS allowlist.", evidence)
    if raw.board and details.get("slug") != raw.board:
        return result(CONTRADICTED, "The application URL's board differs from the posting's board.", evidence)
    if problems := current_identity_problems(session, application):
        return result(NOT_ESTABLISHED, "; ".join(problems), evidence)
    return result(ESTABLISHED, "The destination is the employer's ATS board, verified for the employer now.", evidence)


# ------------------------------------------------------------------------------ 4.2
def india_eligibility(job: Job, raw: RawPosting) -> dict:
    details = dict(job.eligibility_details or {})
    quote = str(details.get("evidence_quote") or "")
    evidence = {"claimed_status": job.eligibility_status, "claimed_url": str(details.get("evidence_url") or ""),
                "quote": quote[:500]}
    if raw.status != "open":
        return result(NOT_ESTABLISHED, "No open posting was retrieved to re-establish eligibility from.", evidence)
    # Negative evidence on the role's own posting always wins (Codex P0-2).
    if excluded := rules.exclusions(raw.text):
        return result(CONTRADICTED, "The posting excludes candidates in India: " + " | ".join(excluded[:2]),
                      {**evidence, "exclusions": excluded})
    if rules.location_excludes_india(raw.location):
        return result(CONTRADICTED, f"The posting's location ({raw.location}) does not include India.", evidence)
    if job.eligibility_status != "ELIGIBLE_CONFIRMED":
        return result(NOT_ESTABLISHED, f"Only ELIGIBLE_CONFIRMED can pass; the job is {job.eligibility_status}.",
                      evidence)
    in_text = rules.quote_present(quote, raw.text)
    in_location = bool(quote) and rules.normalise(quote) in rules.normalise(raw.location)
    if not (in_text or in_location):
        return result(NOT_ESTABLISHED, "The stored eligibility quote is not on the role's own posting now "
                      "(a generic careers page never counts).", evidence)
    if not rules.supports_india(quote):
        return result(NOT_ESTABLISHED, "The quote does not clearly open the role to candidates in India.", evidence)
    return result(ESTABLISHED, "The quote is on the posting now and names India or a worldwide scope; "
                  "no exclusion on the page.", evidence)


# ------------------------------------------------------------------------------ 4.5
def duplicates(session: Session, application: Application, settings: Settings, now: datetime) -> list[dict]:
    job = application.job
    key = company_key(job.company if job is not None else "")
    posting_key = canonical_posting_key(application.application_url or "")
    found: list[str] = []
    if job is not None and job.pipeline_status in {"SUBMITTED", "INTERVIEW", "OFFER"}:
        found.append(f"The job is already {job.pipeline_status}.")
    if application.submitted_at or application.status in {"SUBMITTED", "SENT", "REPLY_RECEIVED"}:
        found.append(f"This packet is already {application.status}.")
    reached = session.scalars(select(ApplicationAttempt).where(
        ApplicationAttempt.state.in_(REACHED_STATES),
        or_(ApplicationAttempt.application_id == application.id,
            (ApplicationAttempt.posting_key == posting_key) if posting_key else False),
    )).all()
    found += [f"Attempt {row.id} for this posting is {row.state}." for row in reached]
    claim = active_claim(session, posting_key)
    if claim is not None and claim.application_id != application.id:
        found.append(f"Packet {claim.application_id} holds this posting.")
    since = now - DUPLICATE_WINDOW
    if key:
        siblings = session.scalars(select(Application).join(Job, Application.job_id == Job.id).where(
            Application.id != application.id,
            or_(Application.status.in_(("SUBMITTED", "SENT", "REPLY_RECEIVED")), Application.submitted_at.is_not(None)),
        )).all()
        for other in siblings:
            stamp = other.submitted_at or other.updated_at
            stamp = stamp.replace(tzinfo=UTC) if stamp is not None and stamp.tzinfo is None else stamp
            if other.job is not None and company_key(other.job.company) == key and (stamp is None or stamp >= since):
                found.append(f"Packet {other.id} to the same employer is {other.status} within 30 days.")
        inbox_hits = session.scalar(select(func.count(InboxMessage.id)).where(
            InboxMessage.company_key == key, InboxMessage.kind.in_(("application_confirmation", "employer_reply")),
            InboxMessage.received_at >= since.replace(tzinfo=None),
        )) or 0
        if inbox_hits:
            found.append(f"{inbox_hits} confirmation or reply email(s) from this employer in 30 days.")
    ledger = (result(CONTRADICTED, " ".join(found[:4]), {"posting_key": posting_key, "company_key": key})
              if found else result(ESTABLISHED, "No earlier attempt, claim, submission or email for this posting "
                                   "or employer in 30 days.", {"posting_key": posting_key, "company_key": key}))
    synced = session.scalar(select(func.max(AuditEvent.created_at)).where(AuditEvent.event_type == "inbox_synced"))
    synced = synced.replace(tzinfo=UTC) if synced is not None and synced.tzinfo is None else synced
    inbox = (result(ESTABLISHED, "The read-only inbox was read within 48 hours.", {"synced_at": str(synced)},
                    live_only=True)
             if synced is not None and now - synced <= INBOX_FRESH
             else result(NOT_ESTABLISHED, "Gmail confirmations and replies have not been read recently "
                         "(read-only inbox not connected or not synced in 48 hours).", live_only=True))
    return [ledger, inbox]


# ------------------------------------------------------------------------------ 4.6
def _norm(value: Any) -> str:
    return " ".join(str(value or "").split())


def exact_answer_problems(answers: dict[str, Any], profile: dict[str, Any]) -> list[str]:
    """Every identity, contact, link and policy answer must equal exactly what its stated source
    gives now (Codex P1-4: no substring or "close enough" matches; an unverified profile value is
    never what a verified source gives)."""
    problems: list[str] = []
    links = verified_links(profile)
    policy = candidate_confirmed_answers(profile)
    for key, entry in (answers or {}).items():
        if key.startswith("_") or not isinstance(entry, dict):
            continue
        source, value = str(entry.get("source") or ""), _norm(entry.get("value"))
        if not value:
            continue
        if source in {"cv", "candidate_confirmed"} and key in HEADER_FIELDS:
            expected, expected_source = verified_value(profile, key)
            expected = _norm(expected)
            if key == "phone":
                same = bool(expected) and re.sub(r"\D", "", value) == re.sub(r"\D", "", expected)
            else:
                same = value == expected
            if not same or expected_source != source:
                problems.append(f"Answer '{key}' is not exactly the {source} value.")
        elif source in {"cv", "candidate_confirmed"} and key in LINK_FIELDS:
            if value.rstrip("/") != _norm(links.get(key)).rstrip("/"):
                problems.append(f"Answer '{key}' is not exactly the verified link.")
        elif source == "candidate_policy" and value != _norm(policy.get(key)):
            problems.append(f"Answer '{key}' is not the candidate's own stated policy.")
    return problems


async def candidate_facts(
    session: Session, application: Application, profile: dict[str, Any], raw: RawPosting, settings: Settings,
    fetcher: VerifierFetcher,
) -> dict:
    job = application.job
    answers = {k: v for k, v in dict(application.answers or {}).items() if not k.startswith("_")}
    result_data = dict(application.result or {})
    problems = exact_answer_problems(answers, profile) + validate_answers(answers, profile=profile)
    evidence: dict[str, Any] = {}
    hook = dict((result_data.get("packet") or {}).get("cover_letter_hook") or {})
    research: dict[str, Any] = {"evidence": []}
    if hook.get("quote"):
        quote = str(hook["quote"])
        found = rules.quote_present(quote, raw.text) if raw.status == "open" else False
        if not found and str(hook.get("url") or "").startswith("https://"):
            fetched = await fetcher.get(str(hook["url"]))
            found = fetched.status == 200 and rules.quote_present(quote, fetched.text())
        evidence["company_quote_refound"] = found
        if not found:
            problems.append("The company quote in the cover letter was not found again on a page fetched now.")
        else:
            research["evidence"].append({"claim": quote, "url": str(hook.get("url") or ""),
                                         "source": "company_website_ai_ml"})
    if application.cover_letter and job is not None:
        payload = {"title": job.title, "company": job.company, "description": raw.text or job.description or ""}
        problems += [f"Cover letter: {item}" for item in
                     validate_cover_letter(application.cover_letter, profile=profile, job=payload, research=research)]
    if application.tailored_cv_id:
        row = session.get(TailoredCV, application.tailored_cv_id)
        payload = {"title": job.title if job else "", "company": job.company if job else "",
                   "description": job.description if job else "", "requirements": []}
        cv, _notes = build_tailored_cv(profile, {**payload, **_job_fields(job)})
        truth = verify_tailored_cv(cv, profile)
        evidence["tailored_cv_rebuilt_sha256"] = truth["rendered_sha256"]
        if row is None or not truth["passed"]:
            problems.append("The tailored CV does not pass the truth check when rebuilt now.")
        elif truth["rendered_sha256"] != row.content_sha256:
            problems.append("The tailored CV on record differs from the CV rebuilt now from the source CV.")
    review = dict(result_data.get("review") or {})
    if review.get("verdict") == "hold":
        problems.append("The second reviewer held this packet: " + "; ".join(review.get("issues") or [])[:300])
    if settings.relocation_enabled or not settings.english_only:
        problems.append("RELOCATION_ENABLED must be false and ENGLISH_ONLY true.")
    if problems:
        return result(NOT_ESTABLISHED, " ".join(problems[:5]), {**evidence, "problems": problems[:10]})
    return result(ESTABLISHED, "Every answer equals a verified fact, the letter's claims and quote hold, and the "
                  "CV rebuilds identically and truthfully.", evidence)


def _job_fields(job: Job | None) -> dict[str, Any]:
    """The job fields the tailor reads, exactly as the orchestrator passes them."""
    if job is None:
        return {}
    return {"id": job.id, "title": job.title, "company": job.company, "description": job.description or "",
            "location": job.location, "country": job.country}
