from __future__ import annotations

import asyncio
import hashlib
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from job_hunter.agents import AGENT_SERVICES
from job_hunter.agents.company_research import COMPANY_RESEARCH_VERSION
from job_hunter.config import get_settings
from job_hunter.models import (
    AgentTask,
    Application,
    AppSetting,
    AuditEvent,
    CandidateProfile,
    CompanyResearch,
    Contact,
    Job,
    JobHistory,
)
from job_hunter.policy import is_confirmed_eligible
from job_hunter.schemas import (
    AgentOutcome,
    AgentTaskMessage,
    JobInput,
    ScanRequest,
    ScanResponse,
    TaskStatus,
)

AGENT_RETRY_LIMIT = 3


def _utc_naive(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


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
        "quality_status": job.quality_status,
        "score": job.score,
        "score_breakdown": job.score_breakdown or {},
        "match_details": job.match_details or {},
        "rejection_reason": job.rejection_reason,
        "status": job.status,
        "metadata": job.metadata_json or {},
    }


def _profile_payload(profile: CandidateProfile | None) -> dict[str, Any]:
    return dict(profile.payload or {}) if profile else {}


class PersistentOrchestrator:
    """Persists typed agent requests/results and routes bounded feedback between specialists."""

    def __init__(self, session: Session):
        self.session = session
        self.settings = get_settings()
        self.company_research_remaining = max(0, self.settings.company_research_budget)

    async def run_agent(
        self,
        agent_name: str,
        payload: dict[str, Any],
        *,
        job_id: int | None,
        correlation_id: UUID,
        task_type: str,
        source_agent: str = "orchestrator",
        max_attempts: int = AGENT_RETRY_LIMIT,
    ) -> AgentOutcome:
        agent = AGENT_SERVICES.get(agent_name)
        if agent is None:
            raise ValueError(f"Unknown agent service: {agent_name}")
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
        row = AgentTask(
            task_id=str(task_id),
            correlation_id=str(correlation_id),
            job_id=job_id,
            agent_name=agent_name,
            task_type=task_type,
            status="queued",
            input_payload=message.model_dump(mode="json"),
        )
        self.session.add(row)
        self.session.commit()
        last_error = ""
        for attempt in range(1, max_attempts + 1):
            row.attempt = attempt
            row.status = "running"
            row.started_at = datetime.now(UTC).replace(tzinfo=None)
            self.session.commit()
            try:
                outcome = await agent.execute(message.model_copy(update={"attempt": attempt - 1}))
                row.output_payload = outcome.model_dump(mode="json")
                row.status = outcome.status.value
                row.completed_at = datetime.now(UTC).replace(tzinfo=None)
                self.session.commit()
                return outcome
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__}: {exc}"
                row.error = last_error[:4000]
                row.status = "retrying" if attempt < max_attempts else "failed"
                self.session.commit()
                if attempt < max_attempts:
                    await asyncio.sleep(min(2**attempt, 8))
        row.completed_at = datetime.now(UTC).replace(tzinfo=None)
        self.session.commit()
        return AgentOutcome(status=TaskStatus.FAILED, reason=last_error)

    async def _research_company(
        self, job: Job, profile: dict[str, Any], correlation_id: UUID
    ) -> dict[str, Any]:
        company_key = re.sub(r"\W+", "", job.company.casefold())
        cached = self.session.scalar(
            select(CompanyResearch).where(CompanyResearch.company_key == company_key)
        )
        if (
            cached
            and cached.status == "researched"
            and cached.updated_at
            and (cached.research or {}).get("research_version") == COMPANY_RESEARCH_VERSION
        ):
            age = datetime.now(UTC).replace(tzinfo=None) - _utc_naive(cached.updated_at)
            if age <= timedelta(days=7):
                return {**(cached.research or {}), "evidence": cached.evidence or []}
        if self.company_research_remaining <= 0:
            return {
                "status": "scan_research_budget_exhausted",
                "careers_url": "",
                "contacts": [],
                "evidence": [],
            }
        self.company_research_remaining -= 1
        outcome = await self.run_agent(
            "CompanyWebsiteIntelligenceAgent",
            {"job": _job_payload(job), "profile": profile},
            job_id=job.id,
            correlation_id=correlation_id,
            task_type="official_company_homepage_research",
        )
        result = dict(outcome.data)
        evidence = list(outcome.evidence)
        record = self.session.scalar(
            select(CompanyResearch).where(CompanyResearch.company_key == company_key)
        )
        if record is None:
            record = CompanyResearch(company_key=company_key, company=job.company)
            self.session.add(record)
        record.domain = str(result.get("domain") or record.domain or "")
        record.careers_url = str(result.get("careers_url") or record.careers_url or "")
        record.research = result
        record.evidence = evidence
        record.status = str(result.get("status") or outcome.status.value)
        for contact in result.get("contacts", []):
            if not contact.get("email"):
                continue
            exists = self.session.scalar(
                select(Contact).where(
                    Contact.company_key == company_key, Contact.email == contact["email"]
                )
            )
            if exists is None:
                self.session.add(
                    Contact(
                        company_key=company_key,
                        company=job.company,
                        email=contact["email"],
                        evidence_url=contact.get("evidence_url", ""),
                        source_type=contact.get("source_type", "generic_company_contact"),
                    )
                )
        self.session.commit()
        return {**result, "evidence": evidence}

    async def process_job(self, job: Job, correlation_id: UUID) -> None:
        profile_record = self.session.get(CandidateProfile, 1)
        profile = _profile_payload(profile_record)
        if not profile:
            job.status = "needs_profile"
            job.rejection_reason = "Import a candidate resume before matching jobs."
            self.session.commit()
            return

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
        researched_size = research.get("company_size")
        if researched_size is not None:
            try:
                job.company_size = int(researched_size)
            except (TypeError, ValueError):
                pass
        researched_stage = str(research.get("company_stage") or "unknown")
        if researched_stage != "unknown":
            job.company_stage = researched_stage
        researched_startup = research.get("is_startup")
        if researched_startup is not None:
            job.is_startup = bool(researched_startup)
        job.metadata_json = {
            **(job.metadata_json or {}),
            "company_research": {
                "status": research.get("status", ""),
                "evidence": research.get("evidence", []),
                "pages_researched": research.get("pages_researched", []),
            },
        }
        self.session.commit()
        eligibility_payload = {
            "job": _job_payload(job),
            "profile": profile,
            "company_research": research,
        }
        eligibility = await self.run_agent(
            "IndiaEligibilityAgent",
            eligibility_payload,
            job_id=job.id,
            correlation_id=correlation_id,
            task_type="verify_india_work_eligibility",
        )
        if eligibility.data.get("status", "").startswith("UNKNOWN") and research.get("careers_url"):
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
            merged_evidence = research.get("evidence", []) + second.evidence
            research["evidence"] = merged_evidence
            research["careers_page_evidence"] = second.data
            eligibility = await self.run_agent(
                "IndiaEligibilityAgent",
                {"job": _job_payload(job), "profile": profile, "company_research": research},
                job_id=job.id,
                correlation_id=correlation_id,
                task_type="recheck_india_work_eligibility",
                source_agent="CompanyWebsiteIntelligenceAgent",
                max_attempts=1,
            )

        job.eligibility_status = str(
            eligibility.data.get("status") or "UNKNOWN_REQUIRES_INVESTIGATION"
        )
        job.eligibility_reason = str(eligibility.data.get("reason") or "")
        job.eligibility_evidence = list(eligibility.data.get("evidence") or [])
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

        tailor = await self.run_agent(
            "ResumeTailoringAgent",
            {"job": _job_payload(job), "profile": profile},
            job_id=job.id,
            correlation_id=correlation_id,
            task_type="select_verified_resume_evidence",
        )
        app = await self.run_agent(
            "ApplicationAgent",
            {
                "job": _job_payload(job),
                "profile": profile,
                "controls": {
                    **self._controls(),
                    "application_capacity_remaining": self._application_slots_remaining(),
                },
            },
            job_id=job.id,
            correlation_id=correlation_id,
            task_type="prepare_application_packet",
        )
        if app.data.get("ready"):
            existing = self.session.scalar(
                select(Application).where(
                    Application.job_id == job.id, Application.channel == "official_application_url"
                )
            )
            if existing is None:
                existing = Application(
                    job_id=job.id,
                    channel="official_application_url",
                    status="prepared",
                    application_url=job.application_url,
                    result={"tailoring": tailor.data, "submission_attempted": False},
                )
                self.session.add(existing)
            job.status = "application_ready"
            job.rejection_reason = ""
        elif job.eligibility_status.startswith("REJECTED_"):
            job.status = "rejected"
            job.rejection_reason = job.eligibility_reason
        elif job.quality_status == "reject":
            job.status = "rejected"
            job.rejection_reason = "; ".join(qa.data.get("issues", []))
        elif app.data.get("application_status") == "daily_limit_reached":
            job.status = "qualified_waiting"
            job.rejection_reason = (
                "Daily application preparation limit reached; queued for a later day."
            )
        elif not is_confirmed_eligible(job.eligibility_status) or job.quality_status != "pass":
            job.status = "needs_review"
            job.rejection_reason = (
                "Eligibility or language/quality evidence needs human investigation."
            )
        else:
            job.status = "not_selected"
            job.rejection_reason = (
                f"Score below minimum threshold ({self.settings.min_application_score})."
            )
        self.session.commit()

        # Outreach and follow-up agents run only when their preconditions are met.
        if (
            is_confirmed_eligible(job.eligibility_status)
            and app.data.get("application_status") != "daily_limit_reached"
        ):
            outreach = await self.run_agent(
                "RecruiterOutreachAgent",
                {"job": _job_payload(job), "profile": profile, "company_research": research},
                job_id=job.id,
                correlation_id=correlation_id,
                task_type="prepare_company_recruiting_draft",
            )
            if outreach.data.get("draft_created"):
                existing_draft = self.session.scalar(
                    select(Application).where(
                        Application.job_id == job.id, Application.channel == "local_email_draft"
                    )
                )
                if existing_draft is None:
                    self.session.add(
                        Application(
                            job_id=job.id,
                            channel="local_email_draft",
                            status="draft_only",
                            subject=outreach.data.get("subject", ""),
                            body=outreach.data.get("body", ""),
                            application_url=job.application_url,
                            result={
                                "recipient": outreach.data.get("to"),
                                "evidence_url": outreach.data.get("evidence_url"),
                                "gmail_sent": False,
                            },
                        )
                    )
                    self.session.commit()
        await self.run_agent(
            "FollowUpAgent",
            {
                "job": _job_payload(job),
                "profile": profile,
                "application": {"status": "not_submitted"},
            },
            job_id=job.id,
            correlation_id=correlation_id,
            task_type="check_followup_eligibility",
        )

    def _controls(self) -> dict[str, Any]:
        return {
            "dry_run": self.settings.dry_run,
            "auto_submit_enabled": self.settings.auto_submit_enabled,
            "email_send_enabled": self.settings.email_send_enabled,
            "contact_form_submit_enabled": self.settings.contact_form_submit_enabled,
            "follow_up_send_enabled": self.settings.follow_up_send_enabled,
            "emergency_stop": self.settings.emergency_stop,
        }

    def _application_slots_remaining(self) -> bool:
        local_now = datetime.now(ZoneInfo(self.settings.timezone))
        local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        cutoff = local_midnight.astimezone(UTC).replace(tzinfo=None)
        applications_today = (
            self.session.scalar(
                select(func.count(func.distinct(Application.job_id))).where(
                    Application.channel.in_(["official_application_url", "local_email_draft"]),
                    Application.created_at >= cutoff,
                )
            )
            or 0
        )
        daily_limit = min(
            self.settings.applications_per_day, self.settings.max_applications_per_day
        )
        return applications_today < daily_limit

    async def run_scan(self, request: ScanRequest) -> ScanResponse:
        started_at = datetime.now(UTC)
        correlation_id = uuid4()
        discovery = await self.run_agent(
            "GlobalJobResearcher",
            request.model_dump(mode="json"),
            job_id=None,
            correlation_id=correlation_id,
            task_type="fetch_permitted_public_job_sources",
        )
        if discovery.status == TaskStatus.FAILED:
            raise RuntimeError(discovery.reason or "All configured sources failed.")
        raw_jobs = discovery.data.get("jobs", [])
        inserted = 0
        updated = 0
        scan_status_counts: dict[str, int] = {}
        for raw in raw_jobs:
            setting = self.session.get(AppSetting, "emergency_stop")
            if setting and setting.value.get("enabled"):
                break
            data = JobInput.model_validate(raw)
            fingerprint = fingerprint_job(data)
            row = self.session.scalar(select(Job).where(Job.fingerprint == fingerprint))
            is_new = row is None
            if row is None:
                previous_status = "new"
                previous_eligibility = ""
                previous_score = 0
                row = Job(
                    fingerprint=fingerprint,
                    source=data.source,
                    source_job_id=data.source_job_id,
                    title=data.title,
                    company=data.company,
                )
                self.session.add(row)
                inserted += 1
            else:
                previous_status = row.status
                previous_eligibility = row.eligibility_status
                previous_score = row.score
                updated += 1
            previous_sources = list((row.metadata_json or {}).get("sources_seen", []))
            if data.source not in previous_sources:
                previous_sources.append(data.source)
            row.source_job_id = data.source_job_id or row.source_job_id
            row.title = data.title
            row.company = data.company
            row.location = data.location
            row.country = data.country
            row.remote_type = data.remote_type
            row.job_type = data.job_type
            row.language = data.language
            row.description = data.description
            row.source_url = str(data.source_url)
            row.application_url = str(data.application_url or "")
            incoming_company_url = str(data.company_url or "").strip()
            if incoming_company_url:
                row.company_url = incoming_company_url
            row.posted_at = _utc_naive(data.posted_at)
            row.industry = data.industry
            row.metadata_json = {
                **(row.metadata_json or {}),
                **data.metadata,
                "sources_seen": previous_sources,
            }
            posting_email = str(data.metadata.get("recruiting_email") or "").casefold().strip()
            if "@" in posting_email and data.metadata.get("recruiting_email_evidence_url"):
                company_key = re.sub(r"\W+", "", data.company.casefold())
                existing_contact = self.session.scalar(
                    select(Contact).where(
                        Contact.company_key == company_key, Contact.email == posting_email
                    )
                )
                if existing_contact is None:
                    self.session.add(
                        Contact(
                            company_key=company_key,
                            company=data.company,
                            email=posting_email,
                            evidence_url=str(data.metadata["recruiting_email_evidence_url"]),
                            source_type="job_posting_contact",
                        )
                    )
            self.session.flush()
            self.session.commit()
            await self.process_job(row, correlation_id)
            if (
                is_new
                or row.status != previous_status
                or row.eligibility_status != previous_eligibility
                or row.score != previous_score
            ):
                self.session.add(
                    JobHistory(
                        job_id=row.id,
                        run_id=str(correlation_id),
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
                            "eligibility_reason": row.eligibility_reason,
                            "rejection_reason": row.rejection_reason,
                        },
                    )
                )
                self.session.commit()
            scan_status_counts[row.eligibility_status] = (
                scan_status_counts.get(row.eligibility_status, 0) + 1
            )

        await self.run_agent(
            "ReportingAgent",
            {
                "stats": {
                    "jobs_discovered": sum(scan_status_counts.values()),
                    "jobs_inserted": inserted,
                    "jobs_updated": updated,
                    "eligibility": scan_status_counts,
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
                entity_id=str(correlation_id),
                details={
                    "sources": request.sources,
                    "discovered": sum(scan_status_counts.values()),
                    "inserted": inserted,
                    "updated": updated,
                },
            )
        )
        self.session.commit()
        completed_at = datetime.now(UTC)
        return ScanResponse(
            run_id=correlation_id,
            discovered=sum(scan_status_counts.values()),
            inserted=inserted,
            updated=updated,
            eligible=scan_status_counts.get("CONFIRMED_REMOTE_INDIA", 0)
            + scan_status_counts.get("CONFIRMED_INTERNATIONAL_CONTRACTOR", 0)
            + scan_status_counts.get("CONFIRMED_INDIA_EOR", 0),
            rejected=scan_status_counts.get("REJECTED_COUNTRY_RESTRICTION", 0)
            + scan_status_counts.get("REJECTED_RELOCATION", 0),
            needs_review=scan_status_counts.get("UNKNOWN_REQUIRES_INVESTIGATION", 0),
            source_errors={
                name: str(info["error"])
                for name, info in discovery.data.get("source_health", {}).items()
                if info.get("error")
            },
            started_at=started_at,
            completed_at=completed_at,
        )


async def run_scan(session: Session, request: ScanRequest) -> ScanResponse:
    return await PersistentOrchestrator(session).run_scan(request)
