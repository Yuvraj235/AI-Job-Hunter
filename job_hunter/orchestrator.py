"""Central orchestrator for the runtime agents.

Flow per scan (deterministic code decides; agents do bounded work):

1. GlobalJobResearcher fetches permitted sources (+ discovered employer ATS boards),
   filters to AI/ML target roles and selects up to DAILY_JOB_TARGET listings.
2. Each listing is upserted (deduplicated by canonical identity) and employer ATS boards
   found in application URLs are registered for company-first discovery next time.
3. Companies are researched concurrently (bounded, cached for 7 days).
4. Per job: startup classification → eligibility → match → QA → official-vacancy check →
   (only when every gate passes and capacity remains) tailored CV → application packet →
   outreach draft. Statuses move through the PipelineStatus machine with an audit trail.
5. Follow-ups are scheduled for confirmed submissions/sends; reporting runs last.

No step here transmits anything to an employer. External actions live behind
job_hunter.permissions.PermissionGuard in the API layer.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session, object_session

from job_hunter.agents import AGENT_SERVICES
from job_hunter.agents.company_research import COMPANY_RESEARCH_VERSION
from job_hunter.agents.contracts import CONTRACTS
from job_hunter.application_attempts import active_claim, ensure_posting_claim
from job_hunter.application_review import reviewed_content_sha256
from job_hunter.ats_adapters import (
    adapter_for,
    build_ats_form,
    fetch_application_questions,
    questions_from_form,
)
from job_hunter.candidate_facts import verified_candidate_snapshot
from job_hunter.config import get_settings
from job_hunter.domains import employer_key
from job_hunter.email_dispatch import withdraw_application
from job_hunter.employer_identity import (
    expire_identity_links,
    identity_snapshot,
    record_linked_boards,
    record_trusted_configuration,
)
from job_hunter.models import (
    AgentTask,
    Application,
    AppSetting,
    AtsBoard,
    AuditEvent,
    CandidateProfile,
    CompanyResearch,
    Contact,
    ContactForm,
    FollowUp,
    Job,
    JobHistory,
    SourceRun,
    TailoredCV,
)
from job_hunter.outreach_policy import outreach_block_reasons
from job_hunter.permissions import PermissionGuard, active_approval_count
from job_hunter.policy import is_confirmed_eligible
from job_hunter.posting_integrity import scan_text
from job_hunter.postings import canonical_posting_key
from job_hunter.schemas import (
    AgentOutcome,
    AgentTaskMessage,
    JobInput,
    ScanRequest,
    ScanResponse,
    TaskStatus,
    normalize_eligibility,
)
from job_hunter.sources import (
    detect_ats,
    employer_homepage,
    extract_posting_id,
    find_official_posting,
    verify_vacancy,
)
from job_hunter.sources.api_sources import load_user_board_registry
from job_hunter.sources.ats import OFFICIAL_LOOKUP_VERSION
from job_hunter.statuses import (
    ApplicationStatus,
    PipelineStatus,
    is_locked_after_submission,
    record_transition,
    transition_job,
)
from job_hunter.taxonomy import role_relevance
from job_hunter.vacancy import employer_identity_verified, is_employer_origin_url

logger = logging.getLogger("job_hunter.orchestrator")
AGENT_RETRY_LIMIT = 3
APPLICATION_CHANNELS = ("official_application_url", "local_email_draft", "speculative_email")
ATS_PROVIDERS = {"greenhouse", "lever", "ashby", "smartrecruiters", "workable", "personio"}
# Boards this large (e.g. staffing agencies) are used for lookups only, never scanned daily.
LARGE_BOARD_POSTINGS = 500


def _is_api_url(url: str) -> bool:
    """True for machine endpoints (ATS APIs, feeds) that should not be shown or cited as pages."""
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").casefold()
    return (
        host.startswith("api.")
        or host == "boards-api.greenhouse.io"
        or "/api/" in parsed.path
        or parsed.path.endswith("/xml")
    )
SPECULATIVE_DRAFTS_PER_SCAN = 5


def _utc_naive(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def company_key(name: str) -> str:
    """The collision-resistant employer key (``job_hunter.domains.employer_key``): ``"A B"`` and
    ``"AB"`` are different employers for research, contacts, forms and ATS boards."""
    return employer_key(name)


def fingerprint_job(data: JobInput) -> str:
    company = re.sub(r"\s+", " ", data.company.casefold()).strip()
    title = re.sub(r"\s+", " ", data.title.casefold()).strip()
    location = re.sub(r"\s+", " ", (data.country or data.location).casefold()).strip()
    identity = f"{company}|{title}|{location}|{data.job_type.casefold().strip()}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _job_payload(job: Job) -> dict[str, Any]:
    return {
        "id": job.id,
        "source": job.source,
        "source_job_id": job.source_job_id,
        "title": job.title,
        "company": job.company,
        "location": job.location,
        "country": job.country,
        "remote_type": job.remote_type,
        "job_type": job.job_type,
        "language": job.language,
        "description": job.description,
        "source_url": job.source_url,
        "application_url": job.application_url,
        "company_url": job.company_url,
        "posted_at": job.posted_at.isoformat() if job.posted_at else None,
        "industry": job.industry,
        "company_size": job.company_size,
        "company_stage": job.company_stage,
        "is_startup": job.is_startup,
        "eligibility_status": job.eligibility_status,
        "eligibility_reason": job.eligibility_reason,
        "eligibility_evidence": job.eligibility_evidence or [],
        "eligibility_details": job.eligibility_details or {},
        "eligibility_confidence": job.eligibility_confidence or 0.0,
        "quality_status": job.quality_status,
        "score": job.score,
        "score_breakdown": job.score_breakdown or {},
        "match_details": job.match_details or {},
        "rejection_reason": job.rejection_reason,
        "status": job.status,
        "pipeline_status": job.pipeline_status,
        "is_relevant": job.is_relevant,
        "seniority": job.seniority,
        "min_years_required": job.min_years_required,
        "official_vacancy_status": job.official_vacancy_status,
        "official_vacancy_url": job.official_vacancy_url,
        "official_verified_at": job.official_verified_at.isoformat() if job.official_verified_at else None,
        "metadata": job.metadata_json or {},
        # Built from employer_identity_links only; never from the job source's claims.
        "employer_identity": identity_snapshot(object_session(job), job.company),
    }


#: Metadata keys owned by the pipeline or the local user. A job source can never set them:
#: they carry trust decisions (employer identity, vacancy checks, gates).
PROTECTED_METADATA_KEYS = frozenset({
    "employer_identity", "verified_ats_boards", "user_confirmed_employer_pages", "company_research",
    "company_domain", "official_posting_lookup", "official_posting_lookup_meta", "official_posting_match",
    "official_vacancy_check", "official_vacancy_last_inconclusive", "official_url_source", "application_gates",
    "aggregator_listing", "startup_evidence", "sources_seen", "posting_integrity", "company_url_evidence", "ignored_source_metadata_keys",
})


def strong_match_skip_reason(job: dict[str, Any], min_score: int) -> str:
    """Why a job does not get an automatic tailored CV ("" for a strong match).

    A strong match is an AI/ML target role scoring at least ``min_score`` whose eligibility is
    not INELIGIBLE: confirmed, contractor, EOR and unknown eligibility are all tailored, because
    tailoring is only a local file write. Eligibility still gates every packet and action.
    """
    if normalize_eligibility(job.get("eligibility_status")) == "INELIGIBLE":
        return "India eligibility is INELIGIBLE."
    if not job.get("is_relevant"):
        return "Not an AI/ML target role."
    if int(job.get("score") or 0) < min_score:
        return f"Score {int(job.get('score') or 0)} is below {min_score}."
    return ""


def _profile_payload(profile: CandidateProfile | None) -> dict[str, Any]:
    return dict(profile.payload or {}) if profile else {}


def _slim_payload(payload: dict[str, Any], description_chars: int) -> dict[str, Any]:
    """Avoid storing a full CV copy and full job text in every task log row."""
    slim = dict(payload)
    profile = slim.get("profile")
    if isinstance(profile, dict) and profile:
        digest = hashlib.sha256(json.dumps(profile, sort_keys=True, default=str).encode()).hexdigest()
        slim["profile"] = {"omitted": True, "profile_sha256": digest}
    job = slim.get("job")
    if isinstance(job, dict) and len(str(job.get("description") or "")) > description_chars:
        slim["job"] = {**job, "description": str(job["description"])[:description_chars] + " …[truncated]"}
    research = slim.get("company_research")
    if isinstance(research, dict) and research:
        slim["company_research"] = {
            "status": research.get("status"),
            "domain": research.get("domain"),
            "evidence_count": len(research.get("evidence") or []),
        }
    return slim


class PersistentOrchestrator:
    """Persists typed agent requests/results and routes bounded feedback between specialists."""

    def __init__(self, session: Session):
        self.session = session
        self.settings = get_settings()
        self.guard = PermissionGuard(self.settings, session)
        self.company_research_remaining = max(0, self.settings.company_research_budget)
        self._research_cache: dict[str, dict[str, Any]] = {}
        self.speculative_remaining = SPECULATIVE_DRAFTS_PER_SCAN
        self.official_lookups_remaining = max(0, self.settings.official_lookup_budget)
        self.last_lookup_outcome = ""
        self._board_cache: dict[tuple[str, str], Any] = {}
        self.cvs_tailored = 0

    # ------------------------------------------------------------------ agents
    async def run_agent(
        self,
        agent_name: str,
        payload: dict[str, Any],
        *,
        job_id: int | None,
        correlation_id: UUID,
        task_type: str,
        source_agent: str = "orchestrator",
        max_attempts: int | None = None,
    ) -> AgentOutcome:
        agent = AGENT_SERVICES.get(agent_name)
        if agent is None:
            raise ValueError(f"Unknown agent service: {agent_name}")
        attempts = max_attempts or getattr(agent, "max_attempts", 1) or 1
        task_id = uuid4()
        message = AgentTaskMessage(
            task_id=task_id,
            correlation_id=correlation_id,
            job_id=job_id,
            source_agent=source_agent,
            target_agent=agent_name,
            task_type=task_type,
            payload=payload,
        )
        stored = message.model_dump(mode="json")
        stored["payload"] = _slim_payload(stored["payload"], self.settings.agent_task_description_chars)
        row = AgentTask(
            task_id=str(task_id),
            correlation_id=str(correlation_id),
            job_id=job_id,
            agent_name=agent_name,
            task_type=task_type,
            status="queued",
            input_payload=stored,
        )
        self.session.add(row)
        self.session.commit()
        input_model, output_model = CONTRACTS.get(agent_name, (None, None))
        if input_model is not None:
            try:
                input_model.model_validate(payload)
            except ValidationError as exc:
                row.status = "failed"
                row.error = f"Input contract violation: {exc.errors()[:3]}"[:4000]
                row.completed_at = datetime.now(UTC).replace(tzinfo=None)
                self.session.commit()
                return AgentOutcome(status=TaskStatus.FAILED, reason=row.error)
        last_error = ""
        for attempt in range(1, attempts + 1):
            row.attempt = attempt
            row.status = "running"
            row.started_at = datetime.now(UTC).replace(tzinfo=None)
            self.session.commit()
            try:
                outcome = await agent.execute(message.model_copy(update={"attempt": attempt - 1}))
                if output_model is not None and outcome.status != TaskStatus.FAILED:
                    output_model.model_validate(outcome.data)
                row.output_payload = outcome.model_dump(mode="json")
                row.status = outcome.status.value
                row.completed_at = datetime.now(UTC).replace(tzinfo=None)
                self.session.commit()
                return outcome
            except ValidationError as exc:
                last_error = f"Output contract violation: {exc.errors()[:3]}"
                row.error = last_error[:4000]
                row.status = "failed"
                self.session.commit()
                break  # A deterministic contract failure will not change on retry.
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__}: {exc}"
                logger.warning("Agent %s attempt %s failed: %s", agent_name, attempt, last_error)
                row.error = last_error[:4000]
                row.status = "retrying" if attempt < attempts else "failed"
                self.session.commit()
                if attempt < attempts:
                    await asyncio.sleep(min(2**attempt, 8))
        row.status = "failed"
        row.completed_at = datetime.now(UTC).replace(tzinfo=None)
        self.session.commit()
        return AgentOutcome(status=TaskStatus.FAILED, reason=last_error)

    # ------------------------------------------------------- company research
    def _cached_research(self, key: str) -> dict[str, Any] | None:
        if key in self._research_cache:
            return self._research_cache[key]
        cached = self.session.scalar(select(CompanyResearch).where(CompanyResearch.company_key == key))
        if (
            cached
            and cached.status == "researched"
            and cached.updated_at
            and (cached.research or {}).get("research_version") == COMPANY_RESEARCH_VERSION
        ):
            age = datetime.now(UTC).replace(tzinfo=None) - _utc_naive(cached.updated_at)
            if age <= timedelta(days=7):
                result = {**(cached.research or {}), "evidence": cached.evidence or []}
                self._research_cache[key] = result
                return result
        return None

    def _persist_research(self, job: Job, result: dict[str, Any], evidence: list[dict], status: str) -> None:
        key = company_key(job.company)
        record = self.session.scalar(select(CompanyResearch).where(CompanyResearch.company_key == key))
        if record is None:
            record = CompanyResearch(company_key=key, company=job.company)
            self.session.add(record)
        record.domain = str(result.get("domain") or record.domain or "")
        record.careers_url = str(result.get("careers_url") or record.careers_url or "")
        record.official_url = str(result.get("official_url") or record.official_url or "")
        record.speculative_status = str(result.get("speculative_status") or "unknown")
        if result.get("researched_at"):
            record.researched_at = datetime.fromisoformat(result["researched_at"]).replace(tzinfo=None)
        record.research = result
        record.evidence = evidence
        record.status = status
        now = datetime.now(UTC).replace(tzinfo=None)
        for contact in result.get("contacts", []):
            email = str(contact.get("email") or "").casefold()
            if not email:
                continue
            existing = self.session.scalar(
                select(Contact).where(Contact.company_key == key, Contact.email == email)
            )
            if existing is None:
                existing = Contact(company_key=key, company=job.company, email=email)
                self.session.add(existing)
            existing.name = str(contact.get("name") or existing.name or "")
            existing.role = str(contact.get("role") or existing.role or "")
            existing.evidence_url = str(contact.get("evidence_url") or existing.evidence_url or "")
            existing.source_type = str(contact.get("source_type") or existing.source_type or "generic_company_contact")
            existing.channel_type = str(contact.get("channel_type") or existing.channel_type or "")
            existing.rank = int(contact.get("rank") or existing.rank or 99)
            existing.confidence = float(contact.get("confidence") or existing.confidence or 0)
            existing.verified_at = now
        for form in result.get("contact_forms", []):
            existing_form = self.session.scalar(
                select(ContactForm).where(ContactForm.company_key == key, ContactForm.url == form["url"])
            )
            if existing_form is None:
                existing_form = ContactForm(company_key=key, company=job.company, url=form["url"])
                self.session.add(existing_form)
            existing_form.purpose = form.get("purpose", "unknown")
            existing_form.appropriate_for_recruitment = bool(form.get("appropriate_for_recruitment"))
            existing_form.supports_file_upload = bool(form.get("supports_file_upload"))
            existing_form.captcha_detected = bool(form.get("captcha_detected"))
            existing_form.fields = form.get("fields", [])
            existing_form.evidence = "; ".join(form.get("reasons", []))[:2000]
            existing_form.verified_at = now
        for board in result.get("ats_boards", []):
            self._register_board(board["provider"], board["slug"], job.company, record.official_url, board.get("evidence_url", ""))
        self.session.commit()

    async def _research_company(
        self, job: Job, profile: dict[str, Any], correlation_id: UUID
    ) -> dict[str, Any]:
        key = company_key(job.company)
        cached = self._cached_research(key)
        if cached is not None:
            return cached
        if not job.company_url:
            result = {"status": "no_safe_official_url", "careers_url": "", "contacts": [], "evidence": []}
            existing = self.session.scalar(select(CompanyResearch).where(CompanyResearch.company_key == key))
            if existing is None:
                self.session.add(
                    CompanyResearch(company_key=key, company=job.company, status="no_safe_official_url", research=result)
                )
                self.session.commit()
            self._research_cache[key] = result
            return result
        if self.company_research_remaining <= 0:
            return {"status": "scan_research_budget_exhausted", "careers_url": "", "contacts": [], "evidence": []}
        self.company_research_remaining -= 1
        try:
            outcome = await asyncio.wait_for(
                self.run_agent(
                    "CompanyWebsiteIntelligenceAgent",
                    {"job": _job_payload(job), "profile": profile},
                    job_id=job.id,
                    correlation_id=correlation_id,
                    task_type="official_company_website_research",
                ),
                timeout=self.settings.company_research_timeout_seconds,
            )
        except TimeoutError:
            outcome = AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data={"status": "research_timeout", "contacts": []},
                reason="Company research exceeded its time budget.",
            )
        result = dict(outcome.data)
        evidence = list(outcome.evidence)
        self._persist_research(job, result, evidence, str(result.get("status") or outcome.status.value))
        merged = {**result, "evidence": evidence}
        self._research_cache[key] = merged
        return merged

    async def research_phase(self, jobs: list[Job], profile: dict[str, Any], correlation_id: UUID) -> None:
        """Research unique companies concurrently before per-job processing."""
        semaphore = asyncio.Semaphore(self.settings.company_research_concurrency)
        unique: dict[str, Job] = {}
        for job in jobs:
            key = company_key(job.company)
            if key not in unique and job.company_url:
                unique[key] = job

        async def research(job: Job) -> None:
            async with semaphore:
                await self._research_company(job, profile, correlation_id)

        await asyncio.gather(*(research(job) for job in unique.values()))

    # ---------------------------------------------------------------- ATS
    def _register_board(
        self, provider: str, slug: str, company: str, company_url: str = "", evidence_url: str = "",
        *, job_count: int = 0,
    ) -> None:
        if provider not in ATS_PROVIDERS or not slug:
            return
        board = self.session.scalar(select(AtsBoard).where(AtsBoard.provider == provider, AtsBoard.slug == slug))
        if board is None:
            board = AtsBoard(
                provider=provider,
                slug=slug,
                company=company,
                company_key=company_key(company),
                company_url=company_url,
                discovered_from_url=evidence_url[:1000],
            )
            self.session.add(board)
        elif company_url and not board.company_url:
            board.company_url = company_url
        if job_count:
            board.last_job_count = job_count
            board.last_checked_at = datetime.now(UTC).replace(tzinfo=None)
            if job_count > LARGE_BOARD_POSTINGS and board.status in {None, "", "active"}:
                board.status = "lookup_only"

    def discovered_boards(self) -> dict[str, list[dict[str, str]]]:
        boards: dict[str, list[dict[str, str]]] = {}
        for board in self.session.scalars(select(AtsBoard).where(AtsBoard.status == "active")).all():
            boards.setdefault(board.provider, []).append(
                {"slug": board.slug, "company": board.company, "company_url": board.company_url}
            )
        return boards

    def _resolve_company_url(self, job: Job) -> None:
        """Identify the employer's official website without guessing domains."""
        if job.company_url:
            return
        metadata = job.metadata_json or {}
        for candidate in (job.application_url, metadata.get("company_url_candidate", "")):
            homepage = employer_homepage(str(candidate or ""), job.company) if candidate else ""
            if homepage:
                job.company_url = homepage
                job.metadata_json = {
                    **metadata,
                    "company_url_evidence": {"url": candidate, "rule": "employer-named host in application link"},
                }
                return
        board = self.session.scalar(
            select(AtsBoard).where(AtsBoard.company_key == company_key(job.company), AtsBoard.company_url != "")
        )
        if board is not None:
            job.company_url = board.company_url

    def _link_official_posting(self, job: Job) -> None:
        """For aggregator listings, find the same vacancy on the employer's own ATS board."""
        if job.source in ATS_PROVIDERS or detect_ats(job.application_url or ""):
            return
        normalized = re.sub(r"\W+", " ", job.title.casefold()).strip()
        candidates = self.session.scalars(
            select(Job).where(
                Job.id != job.id,
                Job.source.in_(sorted(ATS_PROVIDERS)),
                func.lower(Job.company) == job.company.casefold(),
            )
        ).all()
        for candidate in candidates:
            if re.sub(r"\W+", " ", candidate.title.casefold()).strip() == normalized:
                job.application_url = candidate.application_url or candidate.source_url
                job.official_vacancy_url = candidate.source_url
                job.metadata_json = {
                    **(job.metadata_json or {}),
                    "official_posting_match": {"job_id": candidate.id, "source": candidate.source},
                }
                return

    def _known_boards(self, job: Job) -> list[tuple[str, str]]:
        """ATS boards already tied to this company (from its website or an earlier match)."""
        rows = self.session.scalars(
            select(AtsBoard).where(
                AtsBoard.company_key == company_key(job.company), AtsBoard.status.in_(["active", "lookup_only"])
            )
        ).all()
        return [(row.provider, row.slug) for row in rows]

    def _recently_not_found(self, job: Job) -> bool:
        metadata = job.metadata_json or {}
        meta = metadata.get("official_posting_lookup_meta") or {}
        if metadata.get("official_posting_lookup") != "not_found" or meta.get("version") != OFFICIAL_LOOKUP_VERSION:
            return False
        try:
            checked = datetime.fromisoformat(str(meta.get("checked_at")))
        except ValueError:
            return False
        if checked.tzinfo is None:
            checked = checked.replace(tzinfo=UTC)
        return datetime.now(UTC) - checked < timedelta(days=self.settings.official_lookup_retry_days)

    async def _find_official_posting(self, job: Job, *, force: bool = False) -> bool:
        """Company-first: confirm an aggregator listing on the employer's own ATS board.

        When found, the employer's own location and text replace the aggregator's (the
        aggregator copy is kept in metadata) so eligibility is re-judged on official data.
        A miss is not retried for ``OFFICIAL_LOOKUP_RETRY_DAYS`` unless forced (recheck).
        """
        self.last_lookup_outcome = "skipped"
        if not force and self._recently_not_found(job):
            return False
        if self.official_lookups_remaining <= 0:
            return False
        self.last_lookup_outcome = "incomplete"
        self.official_lookups_remaining -= 1
        known = self._known_boards(job)
        report: dict[str, Any] = {}
        try:
            found = await find_official_posting(
                job.company, job.title, known_boards=known, cache=self._board_cache, report=report
            )
        except Exception as exc:  # noqa: BLE001
            logger.info("Official posting lookup failed for %s: %s", job.company, type(exc).__name__)
            return False
        if not found and report.get("transient_failures"):
            # Some boards could not be reached: not a confirmed miss, so the next scan retries.
            logger.info("Official posting lookup for %s incomplete (%s boards unreachable).",
                        job.company, report["transient_failures"])
            return False
        if not found:
            self.last_lookup_outcome = "not_found"
            job.metadata_json = {
                **(job.metadata_json or {}),
                "official_posting_lookup": "not_found",
                "official_posting_lookup_meta": {
                    "version": OFFICIAL_LOOKUP_VERSION,
                    "checked_at": datetime.now(UTC).isoformat(),
                    "known_boards": [f"{provider}:{slug}" for provider, slug in known],
                    "boards_checked": report.get("boards_checked", 0),
                },
            }
            self.session.commit()
            return False
        job.metadata_json = {
            **(job.metadata_json or {}),
            "official_posting_lookup": {k: v for k, v in found.items() if k != "content"},
            "aggregator_listing": {
                "location": job.location,
                "country": job.country,
                "remote_type": job.remote_type,
                "description": (job.description or "")[:4000],
                "source_url": job.source_url,
            },
            # Structured hints from the aggregator no longer apply to the official posting.
            "location_restrictions": None,
            "eligibility_hint": None,
        }
        job.application_url = found["application_url"][:1000]
        job.official_vacancy_url = found["posting_url"][:1000]
        job.official_vacancy_status = "open"
        job.official_verified_at = datetime.now(UTC).replace(tzinfo=None)
        if found.get("location"):
            job.location = found["location"]
            job.country = ""
        if found.get("content"):
            job.description = found["content"]
        workplace = str(found.get("workplace") or "").casefold()
        if "remote" in workplace or "remote" in str(found.get("location") or "").casefold():
            job.remote_type = "remote"
        elif "hybrid" in workplace:
            job.remote_type = "hybrid"
        elif workplace in {"onsite", "on-site"}:
            job.remote_type = "onsite"
        self._register_board(
            found["provider"], found["slug"], job.company, job.company_url or "", found["posting_url"],
            job_count=int(found.get("board_size") or 0),
        )
        self.last_lookup_outcome = "found"
        self.session.commit()
        return True

    async def _verify_official_vacancy(self, job: Job) -> None:
        url = job.application_url or (job.source_url if job.source in ATS_PROVIDERS else "")
        ats = detect_ats(url) if url else None
        if not ats:
            return
        try:
            result = await verify_vacancy(ats[0], ats[1], url, extract_posting_id(ats[0], url))
        except Exception as exc:  # noqa: BLE001
            result = {"status": "unknown", "evidence": f"{type(exc).__name__}", "checked_url": url}
        status = str(result.get("status") or "unknown")
        if status == "unknown" and job.official_vacancy_status == "open" and job.official_verified_at:
            # An inconclusive re-check keeps the earlier explicit "open" with its original
            # timestamp, so it ages out (stale -> review) instead of flapping on a timeout.
            job.metadata_json = {**(job.metadata_json or {}), "official_vacancy_last_inconclusive": result}
            return
        job.official_vacancy_status = status
        # Keep the human-readable posting page; the API endpoint that was checked is evidence.
        if not job.official_vacancy_url or _is_api_url(job.official_vacancy_url):
            job.official_vacancy_url = url[:1000]
        job.official_verified_at = datetime.now(UTC).replace(tzinfo=None)
        job.metadata_json = {**(job.metadata_json or {}), "official_vacancy_check": result}

    # ------------------------------------------------------------- per job
    def _contacts_for(self, job: Job) -> list[dict[str, Any]]:
        rows = self.session.scalars(select(Contact).where(Contact.company_key == company_key(job.company))).all()
        return [
            {
                "email": row.email,
                "name": row.name,
                "role": row.role,
                "evidence_url": row.evidence_url,
                "source_type": row.source_type,
                "channel_type": row.channel_type or row.source_type,
                "rank": row.rank,
                "confidence": row.confidence,
            }
            for row in rows
        ]

    def _set_pipeline(self, job: Job, target: PipelineStatus, reason: str, run_id: str) -> None:
        if is_locked_after_submission(job.pipeline_status or ""):
            return
        transition_job(self.session, job, target, reason=reason, run_id=run_id)

    async def process_job(self, job: Job, correlation_id: UUID, *, official_lookup_done: bool = False) -> None:
        run_id = str(correlation_id)
        profile_record = self.session.get(CandidateProfile, 1)
        profile = _profile_payload(profile_record)
        if not profile:
            job.status = "needs_profile"
            job.rejection_reason = "Import a candidate resume before matching jobs."
            self.session.commit()
            return
        if is_locked_after_submission(job.pipeline_status or ""):
            return  # Never re-evaluate a job that has already been submitted.

        relevance = role_relevance(job.title, job.description)
        job.is_relevant = bool(relevance["relevant"])

        startup = await self.run_agent(
            "StartupHunterAgent",
            {"job": _job_payload(job), "profile": profile},
            job_id=job.id,
            correlation_id=correlation_id,
            task_type="classify_company_stage",
        )
        job.company_size = startup.data.get("company_size")
        job.company_stage = str(startup.data.get("company_stage") or "unknown")
        job.is_startup = startup.data.get("is_startup")
        job.metadata_json = {**(job.metadata_json or {}), "startup_evidence": startup.evidence}
        self.session.commit()

        research = await self._research_company(job, profile, correlation_id)
        if research.get("company_size") is not None:
            try:
                job.company_size = int(research["company_size"])
            except (TypeError, ValueError):
                pass
        if str(research.get("company_stage") or "unknown") != "unknown":
            job.company_stage = str(research["company_stage"])
        if research.get("is_startup") is not None:
            job.is_startup = bool(research["is_startup"])
        job.metadata_json = {
            **(job.metadata_json or {}),
            "company_research": {
                "status": research.get("status", ""),
                "domain": research.get("domain", ""),
                "official_url": research.get("official_url", ""),
                # ATS boards linked from the employer's own pages (board identity evidence).
                "ats_boards": [
                    {key: str(board.get(key) or "") for key in ("provider", "slug", "url", "evidence_url")}
                    for board in research.get("ats_boards", [])[:20]
                    if isinstance(board, dict)
                ],
                "evidence": research.get("evidence", [])[:25],
                "pages_researched": research.get("pages_researched", []),
                "researched_at": research.get("researched_at", ""),
            },
        }
        linked = record_linked_boards(self.session, job.company, list(research.get("ats_boards") or []))
        if linked:
            self.session.commit()
        if research.get("status") == "researched" and employer_identity_verified(_job_payload(job)):
            self._set_pipeline(
                job, PipelineStatus.COMPANY_VERIFIED, "Employer identity independently verified; website researched.",
                run_id,
            )
        self._link_official_posting(job)
        await self._verify_official_vacancy(job)
        self.session.commit()

        eligibility = await self.run_agent(
            "IndiaEligibilityAgent",
            {"job": _job_payload(job), "profile": profile, "company_research": research},
            job_id=job.id,
            correlation_id=correlation_id,
            task_type="verify_india_work_eligibility",
        )
        if str(eligibility.data.get("status", "")).startswith("UNKNOWN") and research.get("careers_url"):
            # Bounded feedback loop: revisit only the same official domain's careers page, then re-check.
            careers_job = _job_payload(job)
            careers_job["company_url"] = research["careers_url"]
            second = await self.run_agent(
                "CompanyWebsiteIntelligenceAgent",
                {"job": careers_job, "profile": profile},
                job_id=job.id,
                correlation_id=correlation_id,
                task_type="eligibility_followup_research",
                source_agent="IndiaEligibilityAgent",
                max_attempts=1,
            )
            research = {
                **research,
                "evidence": list(research.get("evidence", [])) + list(second.evidence),
                "careers_page_evidence": {k: second.data.get(k) for k in ("status", "india_eligibility_evidence")},
            }
            eligibility = await self.run_agent(
                "IndiaEligibilityAgent",
                {"job": _job_payload(job), "profile": profile, "company_research": research},
                job_id=job.id,
                correlation_id=correlation_id,
                task_type="recheck_india_work_eligibility",
                source_agent="CompanyWebsiteIntelligenceAgent",
                max_attempts=1,
            )
        if eligibility.status == TaskStatus.FAILED:
            job.eligibility_status = "UNKNOWN_REQUIRES_REVIEW"
            job.eligibility_reason = f"Eligibility check failed: {eligibility.reason}"[:2000]
            job.eligibility_evidence = []
            job.eligibility_details = {}
            job.eligibility_confidence = 0.0
        else:
            job.eligibility_status = normalize_eligibility(eligibility.data.get("status"))
            job.eligibility_reason = str(eligibility.data.get("reason") or "")
            job.eligibility_evidence = list(eligibility.data.get("evidence") or [])
            job.eligibility_details = dict(eligibility.data.get("details") or {})
            job.eligibility_confidence = float(eligibility.data.get("confidence") or 0.0)
        job.eligibility_verified_at = datetime.now(UTC).replace(tzinfo=None)
        if job.eligibility_status == "INELIGIBLE":
            self._set_pipeline(job, PipelineStatus.REJECTED, job.eligibility_reason, run_id)
        elif is_confirmed_eligible(job.eligibility_status):
            self._set_pipeline(job, PipelineStatus.ELIGIBLE, job.eligibility_reason, run_id)
        else:
            self._set_pipeline(job, PipelineStatus.ELIGIBILITY_PENDING, job.eligibility_reason, run_id)
        self.session.commit()

        match = await self.run_agent(
            "CVMatchingAgent",
            {"job": _job_payload(job), "profile": profile},
            job_id=job.id,
            correlation_id=correlation_id,
            task_type="score_cv_compatibility",
        )
        job.score = int(match.data.get("score", 0))
        job.score_breakdown = dict(match.data.get("score_breakdown") or {})
        job.match_details = dict(match.data.get("match_details") or {})
        job.seniority = str(job.match_details.get("seniority") or "unknown")
        job.min_years_required = job.match_details.get("required_years")
        self.session.commit()

        qa = await self.run_agent(
            "QualityAssuranceAgent",
            {"job": _job_payload(job), "profile": profile},
            job_id=job.id,
            correlation_id=correlation_id,
            task_type="quality_check_listing",
        )
        job.quality_status = str(qa.data.get("quality_status") or "manual_review")
        self.session.commit()

        eligible = is_confirmed_eligible(job.eligibility_status)
        if eligible and job.score >= self.settings.min_application_score and job.is_relevant:
            self._set_pipeline(job, PipelineStatus.MATCHED, f"Score {job.score}/100.", run_id)
            if (
                not official_lookup_done
                and not is_employer_origin_url(job.application_url, _job_payload(job))
                and await self._find_official_posting(job)
            ):
                # No link, an aggregator link or an unverified ATS board: confirm the vacancy on the
                # employer's own board and re-judge everything on that posting (exactly once).
                return await self.process_job(job, correlation_id, official_lookup_done=True)

        # Strong matches get a tailored CV now, on the final posting text (a local file write;
        # no gate, status or packet depends on it, and the packet stage reuses this version).
        await self._auto_tailor_strong_match(job, profile, correlation_id)

        capacity = self._application_slots_remaining()
        app = await self.run_agent(
            "ApplicationAgent",
            {
                "job": _job_payload(job),
                "profile": profile,
                "controls": {**self._controls(), "application_capacity_remaining": capacity},
            },
            job_id=job.id,
            correlation_id=correlation_id,
            task_type="gate_application_packet",
        )
        job.metadata_json = {
            **(job.metadata_json or {}),
            "application_gates": {
                "decision": app.data.get("gate_decision") or ("pass" if app.data.get("ready") else "review"),
                "blocked_reasons": list(app.data.get("blocked_reasons") or [])[:20],
                "candidate_policy": app.data.get("candidate_policy") or {},
                "vacancy": app.data.get("vacancy") or {},
                "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
            },
        }
        duplicate_posting = False
        if app.data.get("ready"):
            packet = await self._prepare_packet(job, profile, research, correlation_id)
            duplicate_posting = packet.get("kept") == "duplicate_posting"
            if not packet.get("ready"):
                # The packet itself failed (e.g. an unsupported claim): never leave one approvable.
                app = AgentOutcome(status=TaskStatus.NEEDS_RESEARCH, data=packet, reason="Packet blocked.")
                self._withdraw_stale_packets(job, list(packet.get("blocked_reasons") or ["Packet blocked."]))
        else:
            self._withdraw_stale_packets(job, app.data.get("blocked_reasons") or [])
        if app.data.get("ready") or duplicate_posting:
            pass
        elif job.eligibility_status == "INELIGIBLE":
            job.status = "rejected"
            job.rejection_reason = job.eligibility_reason
        elif not job.is_relevant:
            job.status = "not_relevant"
            job.rejection_reason = relevance["reason"]
            self._set_pipeline(job, PipelineStatus.REJECTED, f"Not an AI/ML target role: {relevance['reason']}", run_id)
        elif job.quality_status == "reject":
            job.status = "rejected"
            job.rejection_reason = "; ".join(qa.data.get("issues", []))
            self._set_pipeline(job, PipelineStatus.REJECTED, job.rejection_reason, run_id)
        elif app.data.get("application_status") == "daily_limit_reached":
            job.status = "qualified_waiting"
            job.rejection_reason = "Daily application preparation limit reached; queued for a later day."
            self._set_pipeline(job, PipelineStatus.PREPARATION_PENDING, job.rejection_reason, run_id)
        elif app.data.get("gate_decision") == "reject":
            # A hard candidate-policy or vacancy failure: no score can override it.
            policy = app.data.get("candidate_policy") or {}
            hard = list(policy.get("hard_failures") or []) or list(app.data.get("blocked_reasons") or [])
            job.status = "rejected"
            job.rejection_reason = "; ".join(hard)[:2000]
            self._set_pipeline(job, PipelineStatus.REJECTED, job.rejection_reason, run_id)
        elif not eligible or job.quality_status != "pass":
            job.status = "needs_review"
            job.rejection_reason = "; ".join(app.data.get("blocked_reasons", [])) or (
                "Eligibility or language/quality evidence needs human investigation."
            )
        elif job.score < self.settings.min_application_score:
            job.status = "not_selected"
            job.rejection_reason = "; ".join(app.data.get("blocked_reasons", [])) or (
                f"Score below minimum threshold ({self.settings.min_application_score})."
            )
        else:
            # Unknown or ambiguous conditions (vacancy status, seniority, engagement type,
            # unsupported packet claims) go to manual review, never to a packet.
            job.status = "needs_review"
            job.rejection_reason = "; ".join(app.data.get("blocked_reasons", [])) or (
                "Some application gates need human review."
            )
        self.session.commit()

        # Outreach: a company-specific email only for a vacancy whose packet passed every gate. A
        # hard-rejected, irrelevant, quality-rejected or review-only job never gets a draft.
        if (
            eligible
            and app.data.get("ready")
            and not duplicate_posting
            and app.data.get("application_status") != "daily_limit_reached"
            and capacity
            and not self._outreach_block_reasons(job, mode="vacancy")
        ):
            await self._prepare_outreach(job, profile, research, correlation_id, mode="vacancy")

    def _outreach_block_reasons(self, job: Job, *, mode: str) -> list[str]:
        return outreach_block_reasons(
            _job_payload(job),
            mode=mode,
            min_eligibility_confidence=self.settings.min_eligibility_confidence,
            english_only=self.settings.english_only,
            max_vacancy_age_hours=self.settings.vacancy_verification_max_age_hours,
        )

    def _withdraw_stale_packets(self, job: Job, reasons: list[str]) -> None:
        """A packet or email prepared earlier must not stay approvable once its gates fail.

        Withdrawal revokes every earlier approval (append-only revocation rows), clears the
        authorisation time and the recorded human review, so neither the API nor
        PermissionGuard can send or submit it, and a re-prepared packet needs a fresh review
        and approval even if its content is identical.
        """
        if not reasons or any("Daily application preparation limit" in reason for reason in reasons):
            return
        withdrawable = {
            "DRAFT_READY", "AWAITING_APPROVAL", "APPROVED", "MANUAL_ACTION_REQUIRED", "prepared", "draft_only",
            ApplicationStatus.SENDING.value, ApplicationStatus.SEND_UNCERTAIN.value,
        }
        targets = [application.id for application in job.applications if application.status in withdrawable]
        reason = "Gates no longer pass: " + "; ".join(reasons)
        for application_id in targets:
            # Serialized with send reservation and dispatch (email_dispatch): a reserved email is
            # cancelled before Gmail is called; one already handed to Gmail is only recorded as a
            # withdrawal request and its approvals revoked, never reported as prevented.
            withdraw_application(self.session, application_id, reason=reason[:1000], actor="orchestrator",
                                 only_if_status=withdrawable)

    async def recheck_job(self, job: Job, *, force_official_lookup: bool = True) -> Job:
        """Re-verify one job against the employer's own posting, then re-run the pipeline."""
        metadata = dict(job.metadata_json or {})
        lookup = metadata.get("official_posting_lookup")
        previous_url = ""
        if force_official_lookup and isinstance(lookup, dict):
            # The URL came from a company-first lookup: fetch the employer's posting again so its
            # current location and text (not an aggregator copy) are judged.
            previous_url, job.application_url = job.application_url, ""
        if force_official_lookup and not job.application_url:
            self.official_lookups_remaining = max(self.official_lookups_remaining, 1)
            await self._find_official_posting(job, force=True)
            if previous_url and not job.application_url and self.last_lookup_outcome != "not_found":
                # The board could not be read this time: keep the link verified earlier. Only a
                # confirmed absence from the employer's board removes it.
                job.application_url = previous_url
        await self.process_job(job, uuid4())
        return job

    def _record_tailored_cv(self, job: Job, tailor_data: dict[str, Any]) -> TailoredCV:
        """The TailoredCV row for a written, truth-checked version (one row per job and content hash)."""
        files = tailor_data.get("files", {})
        private_root = self.settings.private_data_dir.resolve()

        def rel(path: str) -> str:
            if not path:
                return ""
            try:
                return Path(path).resolve().relative_to(private_root).as_posix()
            except ValueError:
                return path

        tailored_row = self.session.scalar(
            select(TailoredCV).where(
                TailoredCV.job_id == job.id, TailoredCV.content_sha256 == tailor_data["content_sha256"]
            )
        )
        if tailored_row is None:
            version = (
                self.session.scalar(select(func.count(TailoredCV.id)).where(TailoredCV.job_id == job.id)) or 0
            ) + 1
            tailored_row = TailoredCV(
                job_id=job.id,
                version=version,
                source_resume_sha256=str(tailor_data.get("source_resume_sha256") or ""),
                content_sha256=tailor_data["content_sha256"],
                markdown_path=rel(files.get("markdown_path", "")),
                docx_path=rel(files.get("docx_path", "")),
                pdf_path=rel(files.get("pdf_path", "")),
                changes=tailor_data.get("changes", {}),
                truth_check=tailor_data.get("truth_check", {}),
                material_change=bool(tailor_data.get("material_change")),
                review_status="pending",
            )
            self.session.add(tailored_row)
            self.session.flush()
        return tailored_row

    async def _auto_tailor_strong_match(self, job: Job, profile: dict[str, Any], correlation_id: UUID) -> str:
        """Tailor a CV for a strong match (``strong_match_skip_reason``) and copy it to the owner's
        visible folder. A local file write only: it sends nothing, changes no gate, packet or
        pipeline status, and is idempotent (a version already recorded for this job is skipped).

        Returns ``"tailored"``, ``"exists"``, ``"skipped"`` or ``"failed"``; never raises.
        """
        # Persist the job's pipeline state first: a rollback below may only undo tailoring.
        self.session.commit()
        try:
            payload = _job_payload(job)
            if strong_match_skip_reason(payload, self.settings.min_application_score):
                return "skipped"
            content_sha256 = reviewed_content_sha256(profile, payload)
            already = self.session.scalar(
                select(TailoredCV.id).where(
                    TailoredCV.job_id == job.id, TailoredCV.content_sha256 == content_sha256
                )
            )
            if already is not None:
                return "exists"
            tailor = await self.run_agent(
                "ResumeTailoringAgent",
                {"job": payload, "profile": profile, "write_files": True, "export_visible": True},
                job_id=job.id,
                correlation_id=correlation_id,
                task_type="tailor_cv_for_strong_match",
            )
            if not tailor.data.get("variant_created"):
                return "failed"  # e.g. the truth check failed: nothing was written
            self._record_tailored_cv(job, tailor.data)
            self.session.commit()
            self.cvs_tailored += 1
            return "tailored"
        except Exception as exc:  # noqa: BLE001 - tailoring must never break the scan
            logger.warning("Automatic CV tailoring failed for job %s: %s", job.id, exc)
            self.session.rollback()
            return "failed"

    async def _prepare_packet(
        self, job: Job, profile: dict[str, Any], research: dict[str, Any], correlation_id: UUID
    ) -> dict[str, Any]:
        """Prepare (or keep) the packet. Returns ``{"ready": bool, ...}``; not ready stores nothing."""
        run_id = str(correlation_id)
        existing = self.session.scalar(
            select(Application).where(Application.job_id == job.id, Application.channel == "official_application_url")
        )
        posting_key = canonical_posting_key(job.application_url)
        holder = active_claim(self.session, posting_key)
        if holder is not None and (existing is None or holder.application_id != existing.id):
            return self._mark_duplicate_posting(job, existing, holder, posting_key)
        if existing is not None and job.metadata_json and (job.metadata_json or {}).get("duplicate_posting"):
            job.metadata_json = {k: v for k, v in (job.metadata_json or {}).items() if k != "duplicate_posting"}
        system_withdrawn = existing is not None and existing.status == "DISMISSED" and bool(
            (existing.result or {}).get("withdrawn_by_system")
        )
        if existing is not None and existing.status == "DISMISSED" and not system_withdrawn:
            job.status = "dismissed_by_user"
            job.rejection_reason = "You dismissed this packet; it will not be re-prepared automatically."
            return {"ready": True, "kept": "dismissed_by_user"}
        never_approved = existing is not None and existing.status == "AWAITING_APPROVAL" and not (
            active_approval_count(self.session, "application", existing.id)
        )
        if existing is not None and not never_approved and existing.status not in {
            "DRAFT_READY", "prepared", "FAILED", "DISMISSED"
        }:
            job.status = "application_ready"
            if existing.status in {"AWAITING_APPROVAL", "APPROVED", "MANUAL_ACTION_REQUIRED"}:
                self._set_pipeline(job, PipelineStatus.AWAITING_APPROVAL, "Packet still awaiting approval.", run_id)
            if posting_key and existing.application_url == job.application_url:
                ensure_posting_claim(self.session, existing, posting_key)  # packets prepared before claims existed
            return {"ready": True, "kept": existing.status}  # Never overwrite a packet awaiting approval.
        self._set_pipeline(job, PipelineStatus.PREPARATION_PENDING, "All preparation gates passed.", run_id)
        tailor = await self.run_agent(
            "ResumeTailoringAgent",
            {"job": _job_payload(job), "profile": profile, "write_files": True},
            job_id=job.id,
            correlation_id=correlation_id,
            task_type="tailor_cv_for_job",
        )
        tailored_row: TailoredCV | None = None
        if tailor.data.get("variant_created"):
            tailored_row = self._record_tailored_cv(job, tailor.data)
            self._set_pipeline(job, PipelineStatus.CV_TAILORED, "Tailored CV created and truth-checked.", run_id)
        packet = await self.run_agent(
            "ApplicationAgent",
            {
                "job": _job_payload(job),
                "profile": profile,
                "controls": {**self._controls(), "application_capacity_remaining": True},
                "tailoring": tailor.data,
                "company_research": research,
            },
            job_id=job.id,
            correlation_id=correlation_id,
            task_type="prepare_application_packet",
        )
        if not packet.data.get("ready"):
            return dict(packet.data)
        # Second reviewer: the CV and letter as a hiring manager reads them. Recorded with the
        # packet; a "hold" verdict keeps the packet from any automatic step (none is enabled).
        review = await self.run_agent(
            "ApplicationReviewAgent",
            {"job": _job_payload(job), "profile": profile, "tailoring": tailor.data,
             "packet": packet.data, "company_research": research},
            job_id=job.id,
            correlation_id=correlation_id,
            task_type="review_application_packet",
        )
        if existing is None:
            existing = Application(job_id=job.id, channel="official_application_url", status="DRAFT_READY")
            self.session.add(existing)
            self.session.flush()
            record_transition(
                self.session, entity_type="application", entity_id=existing.id, from_status="",
                to_status="DRAFT_READY", reason="Packet prepared.", actor="ApplicationAgent",
            )
        previous_answers = dict(existing.answers or {})
        existing.application_url = job.application_url
        existing.cover_letter = str(packet.data.get("cover_letter") or "")
        answers = dict(packet.data.get("answers") or {})
        owner_answers = dict(previous_answers.get("_ats_owner_answers") or {})
        if owner_answers:
            answers["_ats_owner_answers"] = owner_answers  # the owner's answers survive re-preparation
        ats_form = await self._ats_form(job, profile, previous_answers, owner_answers=owner_answers,
                                        cover_letter=existing.cover_letter, has_approved_cv=tailored_row is not None)
        if ats_form:
            answers["_ats_form"] = ats_form
        existing.answers = answers
        if posting_key:
            ensure_posting_claim(self.session, existing, posting_key)
        existing.tailored_cv_id = tailored_row.id if tailored_row else None
        existing.resume_variant = (tailored_row.pdf_path or tailored_row.docx_path) if tailored_row else "original_cv"
        existing.next_action = "Review the packet, then approve submission or complete it manually."
        existing.result = {
            "withdrawn_by_system": False,
            # Facts the form assistant may type: read from the CV or confirmed by the
            # candidate, each with its provenance. Configured fallbacks are never included.
            "candidate_snapshot": verified_candidate_snapshot(profile),
            "tailoring": {k: tailor.data.get(k) for k in (
                "key_skills", "changes", "truth_check", "material_change", "ats_readability", "review_revisions"
            )},
            "review": dict(review.data),
            "packet": {k: packet.data.get(k) for k in (
                "application_method", "ats", "unresolved_questions", "claim_violations", "cover_letter_hook", "highlights"
            )},
            "submission_attempted": False,
        }
        if existing.status in {"DRAFT_READY", "prepared", "DISMISSED"}:
            previous_status = existing.status
            existing.status = ApplicationStatus.AWAITING_APPROVAL.value
            record_transition(
                self.session, entity_type="application", entity_id=existing.id, from_status=previous_status,
                to_status="AWAITING_APPROVAL", reason="Packet complete; waiting for human review.",
                actor="ApplicationAgent",
            )
        self._set_pipeline(job, PipelineStatus.DRAFT_READY, "Application packet prepared.", run_id)
        self._set_pipeline(job, PipelineStatus.AWAITING_APPROVAL, "Waiting for human approval.", run_id)
        job.status = "application_ready"
        job.rejection_reason = ""
        self.session.commit()
        return {"ready": True}

    def _mark_duplicate_posting(
        self, job: Job, existing: Application | None, holder: Any, posting_key: str
    ) -> dict[str, Any]:
        """Another packet already owns this employer posting: never prepare a second one."""
        job.status = "duplicate"
        job.rejection_reason = (
            f"Same employer posting as job {holder.job_id} (packet {holder.application_id}); "
            "only one application per posting."
        )[:2000]
        job.metadata_json = {
            **(job.metadata_json or {}),
            "duplicate_posting": {"posting_key": posting_key, "application_id": holder.application_id,
                                  "job_id": holder.job_id},
        }
        if existing is not None:
            withdraw_application(self.session, existing.id, reason=job.rejection_reason, actor="orchestrator",
                                 only_if_status={"DRAFT_READY", "AWAITING_APPROVAL", "prepared", "draft_only"})
        self.session.commit()
        return {"ready": True, "kept": "duplicate_posting", "duplicate_of": holder.application_id}

    async def _ats_form(self, job: Job, profile: dict[str, Any], previous_answers: dict[str, Any], *,
                        owner_answers: dict[str, str], cover_letter: str, has_approved_cv: bool) -> dict[str, Any]:
        """The employer's application questions (provider API) mapped to verified answers."""
        url = job.application_url or ""
        if adapter_for(url) is None:
            return {}
        previous = dict(previous_answers.get("_ats_form") or {})
        try:
            fetched = await fetch_application_questions(url)
            status, questions, detail = fetched.status, fetched.questions, fetched.detail
        except Exception as exc:  # noqa: BLE001 - a fetch failure must never break the scan
            status, questions, detail = "unavailable", [], type(exc).__name__
        fetched_at = ""
        if status != "fetched" and previous.get("fetch_status") == "fetched":
            # Keep the questions fetched earlier rather than forgetting them on a transient failure.
            status, questions, fetched_at = "fetched", questions_from_form(previous), str(previous.get("fetched_at"))
        form = build_ats_form(url, questions, profile, fetch_status=status, fetched_at=fetched_at,
                              owner_answers=owner_answers, cover_letter=cover_letter,
                              has_approved_cv=has_approved_cv)
        if status != "fetched":
            form["detail"] = detail or "The application questions could not be fetched; the form is checked live."
        return form

    async def _prepare_outreach(
        self, job: Job, profile: dict[str, Any], research: dict[str, Any], correlation_id: UUID, *, mode: str
    ) -> None:
        channel = "local_email_draft" if mode == "vacancy" else "speculative_email"
        existing = self.session.scalar(
            select(Application).where(Application.job_id == job.id, Application.channel == channel)
        )
        if existing is not None:
            return
        outreach = await self.run_agent(
            "RecruiterOutreachAgent",
            {
                "job": _job_payload(job),
                "profile": profile,
                "company_research": research,
                "contacts": self._contacts_for(job),
                "mode": mode,
            },
            job_id=job.id,
            correlation_id=correlation_id,
            task_type=f"prepare_{mode}_recruiting_draft",
        )
        if not outreach.data.get("draft_created"):
            return
        application = Application(
            job_id=job.id,
            channel=channel,
            status=ApplicationStatus.AWAITING_APPROVAL.value,
            subject=str(outreach.data.get("subject") or ""),
            body=str(outreach.data.get("body") or ""),
            recipient=str(outreach.data.get("to") or ""),
            application_url=job.application_url,
            next_action="Review the email; then create an unsent Gmail draft or approve sending.",
            result={
                "recipient": outreach.data.get("to"),
                "evidence_url": outreach.data.get("evidence_url"),
                "channel_type": outreach.data.get("channel_type"),
                "channel_rank": outreach.data.get("channel_rank"),
                "evidence_used": outreach.data.get("evidence_used"),
                "mode": mode,
                "gmail_sent": False,
            },
        )
        self.session.add(application)
        self.session.flush()
        record_transition(
            self.session, entity_type="application", entity_id=application.id, from_status="",
            to_status="AWAITING_APPROVAL", reason=f"{mode} outreach draft prepared.", actor="RecruiterOutreachAgent",
        )
        self.session.commit()

    async def speculative_phase(self, jobs: list[Job], profile: dict[str, Any], correlation_id: UUID) -> int:
        """Talent enquiries only where the employer invites them and a channel is published."""
        created = 0
        seen: set[str] = set()
        for job in jobs:
            if self.speculative_remaining <= 0:
                break
            key = company_key(job.company)
            if key in seen or is_confirmed_eligible(job.eligibility_status):
                continue
            seen.add(key)
            research = self._cached_research(key) or {}
            if research.get("speculative_status") != "invited" or research.get("india_hiring") != "evidence_found":
                continue
            if not research.get("ai_ml_capabilities") or research.get("ai_ml_capabilities") == "unknown":
                continue
            if self._outreach_block_reasons(job, mode="speculative"):
                continue  # Irrelevant, quality-rejected or hard-rejected anchor roles get no enquiry.
            before = self.session.scalar(select(func.count(Application.id)).where(Application.channel == "speculative_email")) or 0
            await self._prepare_outreach(job, profile, research, correlation_id, mode="speculative")
            after = self.session.scalar(select(func.count(Application.id)).where(Application.channel == "speculative_email")) or 0
            if after > before:
                created += 1
                self.speculative_remaining -= 1
        return created

    # ------------------------------------------------------------- follow-ups
    async def process_follow_ups(self, correlation_id: UUID) -> int:
        profile = _profile_payload(self.session.get(CandidateProfile, 1))
        created = 0
        rows = self.session.scalars(
            select(Application).where(Application.status.in_(["SUBMITTED", "SENT"]))
        ).all()
        for application in rows:
            prior = self.session.scalar(select(func.count(FollowUp.id)).where(FollowUp.application_id == application.id)) or 0
            outcome = await self.run_agent(
                "FollowUpAgent",
                {
                    "job": _job_payload(application.job),
                    "profile": profile,
                    "application": {
                        "status": application.status,
                        "submitted_at": application.submitted_at.isoformat() if application.submitted_at else None,
                        "sent_at": application.sent_at.isoformat() if application.sent_at else None,
                        "reply_received_at": application.reply_received_at.isoformat() if application.reply_received_at else None,
                        "follow_ups_created": prior,
                    },
                },
                job_id=application.job_id,
                correlation_id=correlation_id,
                task_type="schedule_follow_up",
            )
            if outcome.data.get("follow_up_created"):
                self.session.add(
                    FollowUp(
                        application_id=application.id,
                        due_at=datetime.fromisoformat(outcome.data["due_at"]).astimezone(UTC).replace(tzinfo=None),
                        draft=outcome.data.get("body", ""),
                        subject=outcome.data.get("subject", ""),
                        sequence=int(outcome.data.get("sequence") or 1),
                        status="draft_only",
                        reason=outcome.reason,
                    )
                )
                created += 1
        self.session.commit()
        return created

    # ----------------------------------------------------------------- misc
    def _controls(self) -> dict[str, Any]:
        return {
            "dry_run": self.settings.dry_run,
            "auto_submit_enabled": self.settings.auto_submit_enabled,
            "email_send_enabled": self.settings.email_send_enabled,
            "contact_form_submit_enabled": self.settings.contact_form_submit_enabled,
            "follow_up_send_enabled": self.settings.follow_up_send_enabled,
            "emergency_stop": self.guard.emergency_stop_active(),
        }

    def _application_slots_remaining(self) -> bool:
        local_now = datetime.now(ZoneInfo(self.settings.timezone))
        local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        cutoff = local_midnight.astimezone(UTC).replace(tzinfo=None)
        applications_today = (
            self.session.scalar(
                select(func.count(func.distinct(Application.job_id))).where(
                    Application.channel.in_(APPLICATION_CHANNELS),
                    Application.created_at >= cutoff,
                )
            )
            or 0
        )
        return applications_today < self.settings.effective_daily_application_limit

    def _record_source_runs(self, run_id: str, health: dict[str, dict[str, Any]]) -> None:
        for name, info in health.items():
            started = info.get("started_at")
            completed = info.get("fetched_at")
            self.session.add(
                SourceRun(
                    run_id=run_id,
                    source=name,
                    method=str(info.get("method") or ""),
                    ok=not info.get("error"),
                    error=str(info.get("error") or "")[:2000],
                    rate_limited=bool(info.get("rate_limited")),
                    discovered=int(info.get("raw_count") or info.get("count") or 0),
                    valid=int(info.get("count") or 0),
                    filtered_irrelevant=int(info.get("filtered_irrelevant") or 0),
                    duplicates=int(info.get("duplicates") or 0),
                    selected=int(info.get("selected") or 0),
                    started_at=datetime.fromisoformat(started).astimezone(UTC).replace(tzinfo=None) if started else datetime.now(UTC).replace(tzinfo=None),
                    completed_at=datetime.fromisoformat(completed).astimezone(UTC).replace(tzinfo=None) if completed else None,
                )
            )
        self.session.commit()

    def _upsert_job(self, data: JobInput) -> tuple[Job, bool, str, str, int]:
        fingerprint = fingerprint_job(data)
        row = self.session.scalar(select(Job).where(Job.fingerprint == fingerprint))
        is_new = row is None
        # Third-party text: invisible characters are removed, and hidden or instruction-shaped
        # content is recorded; QualityAssuranceAgent holds a posting whose scan raises an alarm.
        integrity = scan_text(data.description or "")
        if row is None:
            previous = ("new", "", 0)
            row = Job(
                fingerprint=fingerprint,
                source=data.source,
                source_job_id=data.source_job_id,
                title=data.title,
                company=data.company,
                pipeline_status=PipelineStatus.DISCOVERED.value,
            )
            self.session.add(row)
        else:
            previous = (row.status, row.eligibility_status, row.score)
        previous_sources = list((row.metadata_json or {}).get("sources_seen", []))
        if data.source not in previous_sources:
            previous_sources.append(data.source)
        row.source_job_id = data.source_job_id or row.source_job_id
        row.title = data.title
        row.company = data.company
        official_in_place = "aggregator_listing" in (row.metadata_json or {}) and data.source not in ATS_PROVIDERS
        if official_in_place:
            # The employer's own posting is the source of truth; refresh only the aggregator copy.
            row.metadata_json = {
                **(row.metadata_json or {}),
                "aggregator_listing": {
                    "location": data.location,
                    "country": data.country,
                    "remote_type": data.remote_type,
                    "description": integrity.text[:4000],
                    "posting_integrity": integrity.summary(),
                    "source_url": str(data.source_url),
                },
            }
        else:
            row.location = data.location
            row.country = data.country
            row.remote_type = data.remote_type
            row.description = integrity.text
        row.job_type = data.job_type
        row.language = data.language
        row.source_url = str(data.source_url)
        incoming_application = str(data.application_url or "")
        if incoming_application or not (row.metadata_json or {}).get("official_posting_match"):
            row.application_url = incoming_application or row.application_url or ""
        incoming_company_url = str(data.company_url or "").strip()
        if incoming_company_url:
            row.company_url = incoming_company_url
        row.posted_at = _utc_naive(data.posted_at)
        row.industry = data.industry
        incoming_metadata = dict(data.metadata)
        ignored = sorted(key for key in incoming_metadata if key in PROTECTED_METADATA_KEYS)
        for key in ignored:
            incoming_metadata.pop(key, None)
        if ignored:
            incoming_metadata["ignored_source_metadata_keys"] = ignored
        if official_in_place:
            for key in ("location_restrictions", "eligibility_hint", "timezone_restrictions"):
                incoming_metadata.pop(key, None)
        row.metadata_json = {**(row.metadata_json or {}), **incoming_metadata, "sources_seen": previous_sources}
        if not official_in_place:
            row.metadata_json = {**row.metadata_json, "posting_integrity": integrity.summary()}
        posting_email = str(data.metadata.get("recruiting_email") or "").casefold().strip()
        if "@" in posting_email and data.metadata.get("recruiting_email_evidence_url"):
            key = company_key(data.company)
            if self.session.scalar(select(Contact).where(Contact.company_key == key, Contact.email == posting_email)) is None:
                self.session.add(
                    Contact(
                        company_key=key,
                        company=data.company,
                        email=posting_email,
                        evidence_url=str(data.metadata["recruiting_email_evidence_url"]),
                        source_type="job_posting_contact",
                        channel_type="job_posting_contact",
                        rank=1,
                        confidence=0.9,
                        verified_at=datetime.now(UTC).replace(tzinfo=None),
                    )
                )
        for url in (row.application_url, row.source_url):
            ats = detect_ats(url or "")
            if ats:
                self._register_board(ats[0], ats[1], data.company, row.company_url or "", url)
                break
        self._resolve_company_url(row)
        self.session.flush()
        self.session.commit()
        return row, is_new, *previous

    def _history(self, row: Job, run_id: str, is_new: bool, previous: tuple[str, str, int]) -> None:
        previous_status, previous_eligibility, previous_score = previous
        if is_new or row.status != previous_status or row.eligibility_status != previous_eligibility or row.score != previous_score:
            self.session.add(
                JobHistory(
                    job_id=row.id,
                    run_id=run_id,
                    from_status=previous_status,
                    to_status=row.status,
                    from_eligibility=previous_eligibility,
                    to_eligibility=row.eligibility_status,
                    from_score=previous_score,
                    to_score=row.score,
                    snapshot={
                        "title": row.title,
                        "company": row.company,
                        "source": row.source,
                        "source_url": row.source_url,
                        "company_url": row.company_url,
                        "application_url": row.application_url,
                        "location": row.location,
                        "quality_status": row.quality_status,
                        "pipeline_status": row.pipeline_status,
                        "eligibility_reason": row.eligibility_reason,
                        "rejection_reason": row.rejection_reason,
                    },
                )
            )
            self.session.commit()

    def _emergency_stopped(self) -> bool:
        setting = self.session.get(AppSetting, "emergency_stop")
        return bool(self.settings.emergency_stop or (setting and (setting.value or {}).get("enabled")))

    async def run_scan(self, request: ScanRequest) -> ScanResponse:
        started_at = datetime.now(UTC)
        correlation_id = uuid4()
        run_id = str(correlation_id)
        sources = list(request.sources)
        if request.include_default_sources:
            sources = list(dict.fromkeys(sources + self.settings.default_sources))
        # Only entries the user marked "identity_verified": true in their own registry; boards
        # discovered at runtime are merged into the source list but never trusted.
        # The registry is re-read every scan: removed or unflagged entries are revoked, and links
        # whose time ran out are recorded as expired; both propagate to jobs and packets.
        changed = record_trusted_configuration(self.session, load_user_board_registry())
        changed += expire_identity_links(self.session)
        if changed:
            self.session.commit()
        payload = {
            **request.model_dump(mode="json"),
            "sources": sources,
            "discovered_boards": self.discovered_boards(),
        }
        discovery = await self.run_agent(
            "GlobalJobResearcher",
            payload,
            job_id=None,
            correlation_id=correlation_id,
            task_type="fetch_permitted_public_job_sources",
        )
        if discovery.status == TaskStatus.FAILED:
            raise RuntimeError(discovery.reason or "All configured sources failed.")
        health = dict(discovery.data.get("source_health") or {})
        self._record_source_runs(run_id, health)
        raw_jobs = discovery.data.get("jobs", [])
        inserted = updated = 0
        scan_status_counts: dict[str, int] = {}
        rows: list[tuple[Job, bool, tuple[str, str, int]]] = []
        for raw in raw_jobs:
            if self._emergency_stopped():
                break
            data = JobInput.model_validate(raw)
            row, is_new, *previous = self._upsert_job(data)
            inserted += int(is_new)
            updated += int(not is_new)
            rows.append((row, is_new, tuple(previous)))  # type: ignore[arg-type]
        self.session.commit()

        profile = _profile_payload(self.session.get(CandidateProfile, 1))
        if profile and not self._emergency_stopped():
            await self.research_phase([row for row, _, _ in rows], profile, correlation_id)
        for row, is_new, previous in rows:
            if self._emergency_stopped():
                break
            await self.process_job(row, correlation_id)
            self._history(row, run_id, is_new, previous)
            scan_status_counts[row.eligibility_status] = scan_status_counts.get(row.eligibility_status, 0) + 1
        speculative = 0
        if profile and not self._emergency_stopped():
            speculative = await self.speculative_phase([row for row, _, _ in rows], profile, correlation_id)
        follow_ups = await self.process_follow_ups(correlation_id)

        await self.run_agent(
            "ReportingAgent",
            {
                "stats": {
                    "jobs_discovered": sum(scan_status_counts.values()),
                    "jobs_inserted": inserted,
                    "jobs_updated": updated,
                    "eligibility": scan_status_counts,
                    "speculative_drafts": speculative,
                    "follow_ups_created": follow_ups,
                    "cvs_tailored": self.cvs_tailored,
                }
            },
            job_id=None,
            correlation_id=correlation_id,
            task_type="summarize_scan_results",
        )
        self.session.add(
            AuditEvent(
                event_type="scan_completed",
                entity_type="scan",
                entity_id=run_id,
                details={
                    "sources": sources,
                    "discovered": sum(scan_status_counts.values()),
                    "inserted": inserted,
                    "updated": updated,
                    "speculative_drafts": speculative,
                    "follow_ups_created": follow_ups,
                    "cvs_tailored": self.cvs_tailored,
                },
            )
        )
        self.session.commit()
        eligible = sum(count for status, count in scan_status_counts.items() if is_confirmed_eligible(status))
        return ScanResponse(
            run_id=correlation_id,
            discovered=sum(scan_status_counts.values()),
            inserted=inserted,
            updated=updated,
            eligible=eligible,
            rejected=scan_status_counts.get("INELIGIBLE", 0),
            needs_review=scan_status_counts.get("UNKNOWN_REQUIRES_REVIEW", 0),
            source_errors={name: str(info["error"]) for name, info in health.items() if info.get("error")},
            started_at=started_at,
            completed_at=datetime.now(UTC),
        )


async def run_scan(session: Session, request: ScanRequest) -> ScanResponse:
    return await PersistentOrchestrator(session).run_scan(request)


def reevaluate_jobs(session: Session, *, limit: int | None = None) -> dict[str, int]:
    """Re-run deterministic eligibility, scoring and QA on stored jobs (no network).

    Used after a rules upgrade so existing records use the current taxonomy. Jobs that were
    already submitted are never changed. Every change is recorded in job history.
    """
    from job_hunter.agents.quality import QualityAssuranceAgent  # noqa: F401
    from job_hunter.policy import classify_india_eligibility
    from job_hunter.scoring import calculate_score

    settings = get_settings()
    profile = _profile_payload(session.get(CandidateProfile, 1))
    counts = {"evaluated": 0, "changed": 0, "skipped_submitted": 0}
    query = select(Job).order_by(Job.id)
    if limit:
        query = query.limit(limit)
    run_id = f"reeval-{uuid4()}"[:36]
    for job in session.scalars(query).all():
        if is_locked_after_submission(job.pipeline_status or ""):
            counts["skipped_submitted"] += 1
            continue
        previous = (job.status, job.eligibility_status, job.score)
        research = session.scalar(select(CompanyResearch).where(CompanyResearch.company_key == company_key(job.company)))
        evidence = list(research.evidence or []) if research else []
        payload = _job_payload(job)
        result = classify_india_eligibility(
            payload, evidence, relocation_enabled=settings.relocation_enabled,
            candidate_location=str(profile.get("location") or ""),
        )
        job.eligibility_status = normalize_eligibility(result["status"])
        job.eligibility_reason = result["reason"]
        job.eligibility_evidence = result["evidence"]
        job.eligibility_details = result["details"]
        job.eligibility_confidence = float(result["confidence"])
        job.eligibility_verified_at = datetime.now(UTC).replace(tzinfo=None)
        relevance = role_relevance(job.title, job.description)
        job.is_relevant = bool(relevance["relevant"])
        if profile:
            score, breakdown, details = calculate_score(_job_payload(job), profile, english_only=settings.english_only)
            job.score, job.score_breakdown, job.match_details = score, breakdown, details
            job.seniority = str(details.get("seniority") or "unknown")
            job.min_years_required = details.get("required_years")
        if job.eligibility_status == "INELIGIBLE":
            job.status, job.rejection_reason = "rejected", job.eligibility_reason
            transition_job(session, job, PipelineStatus.REJECTED, reason=job.eligibility_reason, actor="reevaluation", run_id=run_id)
        elif not job.is_relevant:
            job.status, job.rejection_reason = "not_relevant", relevance["reason"]
            transition_job(session, job, PipelineStatus.REJECTED, reason=f"Not an AI/ML target role: {relevance['reason']}",
                           actor="reevaluation", run_id=run_id)
        elif is_confirmed_eligible(job.eligibility_status):
            transition_job(session, job, PipelineStatus.ELIGIBLE, reason=job.eligibility_reason, actor="reevaluation", run_id=run_id)
            if job.status not in {"application_ready"}:
                job.status = "needs_review" if job.score >= settings.min_application_score else "not_selected"
                job.rejection_reason = (
                    "Re-evaluated; run discovery to prepare a packet." if job.status == "needs_review"
                    else f"Score below minimum threshold ({settings.min_application_score})."
                )
        else:
            transition_job(session, job, PipelineStatus.ELIGIBILITY_PENDING, reason=job.eligibility_reason, actor="reevaluation", run_id=run_id)
            if job.status not in {"application_ready"}:
                job.status, job.rejection_reason = "needs_review", job.eligibility_reason
        counts["evaluated"] += 1
        if (job.status, job.eligibility_status, job.score) != previous:
            counts["changed"] += 1
            session.add(
                JobHistory(
                    job_id=job.id, run_id=run_id, from_status=previous[0], to_status=job.status,
                    from_eligibility=previous[1], to_eligibility=job.eligibility_status,
                    from_score=previous[2], to_score=job.score,
                    snapshot={"reason": "rules_reevaluation", "pipeline_status": job.pipeline_status},
                )
            )
    session.add(AuditEvent(event_type="jobs_reevaluated", entity_type="scan", entity_id=run_id, details=counts))
    session.commit()
    return counts
