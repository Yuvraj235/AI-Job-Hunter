"""Run every check for one application packet and record the verdict (append-only)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from job_hunter.config import Settings, get_settings
from job_hunter.models import Application, CandidateProfile, VerificationRecord
from job_hunter.verification import checks
from job_hunter.verification.fetch import VerifierFetcher
from job_hunter.verification.postings import fetch_raw_posting
from job_hunter.verification.records import record_verification


async def verify_application(
    session: Session, application_id: int, *, action: str, content_sha256: str, mode: str = "shadow",
    fetcher: VerifierFetcher | None = None, settings: Settings | None = None, now: datetime | None = None,
) -> VerificationRecord:
    """Independently re-establish the packet's vacancy, eligibility, status, destination,
    duplicates and candidate facts, then record ``pass``/``hold``/``reject`` for exactly
    ``content_sha256``. Never sends anything; fetches only public employer ATS pages."""
    if mode not in {"shadow", "live"}:
        raise ValueError("mode must be 'shadow' or 'live'")
    settings = settings or get_settings()
    fetcher = fetcher or VerifierFetcher()
    started = datetime.now(UTC)
    application = session.get(Application, application_id)
    results: dict[str, Any] = {}
    if application is None or application.job is None:
        results["packet"] = checks.result(checks.NOT_ESTABLISHED, "The packet or its job does not exist.")
    else:
        profile_row = session.get(CandidateProfile, 1)
        profile = dict(profile_row.payload or {}) if profile_row else {}
        raw = await fetch_raw_posting(str(application.application_url or ""), fetcher)
        results["official_vacancy"] = checks.official_vacancy(raw, application.job)
        results["india_eligibility"] = checks.india_eligibility(application.job, raw)
        results["vacancy_status"] = checks.vacancy_status(raw)
        results["destination"] = checks.destination(session, application, raw)
        ledger, inbox = checks.duplicates(session, application, settings, now or datetime.now(UTC))
        results["duplicates"] = ledger
        results["gmail_history"] = inbox
        results["candidate_facts"] = await checks.candidate_facts(session, application, profile, raw, settings,
                                                                   fetcher)
    return record_verification(
        session, entity_type="application", entity_id=application_id, action=action,
        content_sha256=content_sha256, mode=mode, checks=results, started_at=started, now=now,
    )
