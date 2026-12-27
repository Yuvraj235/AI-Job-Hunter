from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Any, Literal
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import Body, Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from job_hunter.application_attempts import (
    OFFICIAL_CHANNELS,
    POST_HANDOFF_STATES,
    AttemptRefused,
    active_attempt,
    ats_blocking,
    attempt_events,
    attempt_payload,
    attempts_for,
    current_identity_problems,
    handoff_attempt,
    record_attempt_outcome,
    recover_stale_attempts,
    release_attempt,
    reserve_attempt,
    resolve_attempt,
)
from job_hunter.ats_adapters import match_option, refresh_ats_form, saved_answer_key
from job_hunter.auth import (
    HostOriginGuard,
    authorize,
    consume_ticket,
    current_principal,
    install_log_redaction,
    issue_ticket,
)
from job_hunter.auth import register_routes as register_auth_routes
from job_hunter.config import get_settings
from job_hunter.database import get_session, init_db
from job_hunter.decisions import build_decision_queue, build_funnel
from job_hunter.email_dispatch import (
    EMAIL_CHANNELS,
    PRE_DISPATCH_STATUSES,
    DispatchRefused,
    begin_dispatch,
    handoff,
    locked_application,
    reconcile_uncertain_dispatch,
    record_draft_cleanup,
    recover_stale_dispatches,
    release_reservation,
    reserve_email_dispatch,
    resolve_uncertain_dispatch,
    run_locked,
    withdraw_application,
)
from job_hunter.email_dispatch import set_emergency_stop as apply_emergency_stop
from job_hunter.employer_identity import (
    IdentityError,
    confirm_employer_board,
    confirm_employer_domain,
    identity_snapshot,
    revoke_employer_link,
)
from job_hunter.gmail import (
    GMAIL_COMPOSE_SCOPE,
    GmailDraftClient,
    GmailIntegrationError,
)
from job_hunter.inbox import GmailReadonlyClient, InboxError, ingest_inbox, naukri_lead_rows
from job_hunter.models import (
    AgentTask,
    Application,
    Approval,
    AppSetting,
    AtsBoard,
    AuditEvent,
    CandidateProfile,
    CompanyResearch,
    Contact,
    ContactForm,
    FollowUp,
    InboxMessage,
    Job,
    JobHistory,
    SourceRun,
    StatusTransition,
    TailoredCV,
    VerificationRecord,
)
from job_hunter.orchestrator import PersistentOrchestrator, _job_payload, reevaluate_jobs, run_scan
from job_hunter.outbound_email import OutboundMessage, build_message
from job_hunter.permissions import (
    OutboundAction,
    PermissionGuard,
    content_sha256,
)
from job_hunter.resume_import import import_resume
from job_hunter.schemas import (
    ELIGIBLE_STATUSES,
    ApplicationReviewRequest,
    ApprovalRequest,
    AttemptOutcomeRequest,
    AttemptReserveRequest,
    AttemptResolveRequest,
    AttemptTokenRequest,
    JobDecisionRequest,
    JobSummary,
    PacketAnswersUpdate,
    PipelineStatusUpdate,
    SafetyControls,
    ScanRequest,
    ScanResponse,
    ShadowReviewRequest,
    ShadowRunRequest,
    VerificationRequest,
    normalize_eligibility,
)
from job_hunter.sources import (
    NOT_IMPLEMENTED_SOURCES,
    SOURCE_REGISTRY,
    detect_ats,
    extract_posting_id,
    verify_vacancy,
)
from job_hunter.statuses import (
    ApplicationStatus,
    InvalidTransition,
    record_transition,
    transition_application,
    transition_job,
)
from job_hunter.vacancy import AGGREGATOR_HOSTS
from job_hunter.workbook import export_workbook

logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(_app: FastAPI):
    install_log_redaction()
    init_db()  # refuses to start on an un-migrated schema; never migrates implicitly
    yield


install_log_redaction()
# Every route is authenticated and authorized by ``job_hunter.auth.authorize`` against the
# reviewed ``ROUTE_POLICY`` (unmapped routes are refused). The interactive docs and the OpenAPI
# schema are disabled: they would be unauthenticated.
app = FastAPI(
    title="YUVRAJ AI JOB HUNTER API",
    version="0.3.0",
    lifespan=lifespan,
    dependencies=[Depends(authorize)],
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.add_middleware(HostOriginGuard)
register_auth_routes(app)
SessionDep = Annotated[Session, Depends(get_session)]


@app.get("/api/v1/health")
def health():
    """Unauthenticated liveness only; the configuration is at ``/api/v1/system/status``."""
    return {"status": "ok"}


@app.get("/api/v1/system/status")
def system_status(session: SessionDep):
    settings = get_settings()
    profile = session.get(CandidateProfile, 1)
    return {
        "status": "ok",
        "app_env": settings.app_env,
        "profile_imported": bool(profile and profile.resume_hash),
        "dry_run": settings.dry_run,
        "auto_submit_enabled": settings.auto_submit_enabled,
        "assisted_submit_enabled": settings.assisted_submit_enabled,
        "email_send_enabled": settings.email_send_enabled,
        "contact_form_submit_enabled": settings.contact_form_submit_enabled,
        "follow_up_send_enabled": settings.follow_up_send_enabled,
        "min_application_score": settings.min_application_score,
        "min_eligibility_confidence": settings.min_eligibility_confidence,
        "relocation_enabled": settings.relocation_enabled,
        "english_only": settings.english_only,
        "outbound_approval_required": settings.outbound_approval_required,
        "emergency_stop": _emergency_stop(session, settings.emergency_stop),
        "linkedin_automation": False,
        "indeed_automation": False,
        "scheduler": scheduler_status(session),
    }


def _emergency_stop(session: Session, fallback: bool = False) -> bool:
    setting = session.get(AppSetting, "emergency_stop")
    return bool(setting.value.get("enabled", fallback)) if setting else fallback


def _today_cutoff(settings) -> datetime:
    local_midnight = datetime.now(ZoneInfo(settings.timezone)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return local_midnight.astimezone(UTC).replace(tzinfo=None)


def _count(session: Session, query) -> int:
    return int(session.scalar(query) or 0)


def scheduler_status(session: Session) -> dict:
    """Last scan time and whether a weekday 08:00 IST run looks overdue."""
    settings = get_settings()
    last = session.scalar(
        select(AuditEvent.created_at)
        .where(AuditEvent.event_type == "scan_completed")
        .order_by(AuditEvent.created_at.desc())
        .limit(1)
    )
    tz = ZoneInfo(settings.timezone)
    now_local = datetime.now(tz)
    # Most recent weekday 08:00 local time that has already passed.
    expected = now_local.replace(hour=8, minute=0, second=0, microsecond=0)
    if expected > now_local:
        expected -= timedelta(days=1)
    while expected.weekday() >= 5:
        expected -= timedelta(days=1)
    next_run = now_local.replace(hour=8, minute=0, second=0, microsecond=0)
    if next_run <= now_local:
        next_run += timedelta(days=1)
    while next_run.weekday() >= 5:
        next_run += timedelta(days=1)
    last_local = (
        (last if last.tzinfo else last.replace(tzinfo=UTC)).astimezone(tz) if last else None
    )
    grace = expected + timedelta(hours=2)
    overdue = now_local > grace and (last_local is None or last_local < expected)
    failures = _count(
        session,
        select(func.count(AuditEvent.id)).where(
            AuditEvent.event_type == "scan_failed", AuditEvent.created_at >= _today_cutoff(settings)
        ),
    )
    return {
        "schedule": "Weekdays 08:00 Asia/Kolkata (n8n; optional launchd fallback)",
        "last_scan_at": last_local.isoformat() if last_local else None,
        "expected_last_run": expected.isoformat(),
        "next_run": next_run.isoformat(),
        "overdue": overdue,
        "scan_failures_today": failures,
        "note": "Runs only while the Mac is awake and Docker/OrbStack is running.",
    }


def source_health_summary(session: Session, runs_per_source: int = 20) -> list[dict]:
    rows = session.scalars(select(SourceRun).order_by(SourceRun.started_at.desc()).limit(2000)).all()
    grouped: dict[str, list[SourceRun]] = {}
    for row in rows:
        grouped.setdefault(row.source, []).append(row)
    summary = []
    for name, items in sorted(grouped.items()):
        recent = items[:runs_per_source]
        last_ok = next((item for item in recent if item.ok), None)
        last_fail = next((item for item in recent if not item.ok), None)
        family = name.split(":", 1)[0]
        summary.append(
            {
                "source": name,
                "retrieval_method": recent[0].method or SOURCE_REGISTRY.get(family, {}).get("method", ""),
                "last_run_at": recent[0].started_at.isoformat() if recent[0].started_at else None,
                "last_success_at": last_ok.started_at.isoformat() if last_ok else None,
                "last_failure_at": last_fail.started_at.isoformat() if last_fail else None,
                "last_error": last_fail.error if last_fail else "",
                "jobs_discovered": recent[0].discovered,
                "valid_jobs": recent[0].valid,
                "filtered_irrelevant": recent[0].filtered_irrelevant,
                "duplicates": recent[0].duplicates,
                "selected": recent[0].selected,
                "rate_limited": recent[0].rate_limited,
                "reliability": round(sum(1 for item in recent if item.ok) / len(recent), 2),
                "runs_considered": len(recent),
            }
        )
    return summary


@app.get("/api/v1/stats")
def stats(session: SessionDep):
    settings = get_settings()
    today = _today_cutoff(settings)
    total = _count(session, select(func.count(Job.id)))
    by_eligibility = dict(
        session.execute(select(Job.eligibility_status, func.count(Job.id)).group_by(Job.eligibility_status)).all()
    )
    normalized: dict[str, int] = {}
    for key, value in by_eligibility.items():
        normalized[normalize_eligibility(key)] = normalized.get(normalize_eligibility(key), 0) + value
    eligible = sum(normalized.get(key, 0) for key in ELIGIBLE_STATUSES)
    eligible_below_threshold = _count(
        session,
        select(func.count(Job.id)).where(
            Job.eligibility_status.in_(sorted(ELIGIBLE_STATUSES)),
            Job.score < settings.min_application_score,
        ),
    )
    app_status = dict(
        session.execute(select(Application.status, func.count(Application.id)).group_by(Application.status)).all()
    )
    pipeline = dict(
        session.execute(select(Job.pipeline_status, func.count(Job.id)).group_by(Job.pipeline_status)).all()
    )
    email_channels = ["local_email_draft", "speculative_email"]
    tasks = session.execute(
        select(AgentTask.agent_name, AgentTask.status, func.count(AgentTask.id)).group_by(
            AgentTask.agent_name, AgentTask.status
        )
    ).all()
    failed_recent = session.execute(
        select(AgentTask.agent_name, func.count(AgentTask.id))
        .where(AgentTask.status == "failed", AgentTask.created_at >= datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1))
        .group_by(AgentTask.agent_name)
    ).all()
    agent_health = {}
    for agent, status, count in tasks:
        row = agent_health.setdefault(agent, {"agent": agent, "total": 0, "failed": 0, "failed_24h": 0})
        row["total"] += count
        if status == "failed":
            row["failed"] += count
    for agent, count in failed_recent:
        agent_health.setdefault(agent, {"agent": agent, "total": 0, "failed": 0, "failed_24h": 0})["failed_24h"] = count
    source_rows = session.execute(select(Job.source, func.count(Job.id)).group_by(Job.source)).all()
    recent_scan = session.scalar(
        select(AgentTask)
        .where(AgentTask.agent_name == "GlobalJobResearcher")
        .order_by(AgentTask.created_at.desc())
        .limit(1)
    )
    source_health = {}
    if recent_scan:
        output = recent_scan.output_payload.get("data", {}) if recent_scan.output_payload else {}
        source_health = output.get("source_health", {})
    guard = PermissionGuard(settings, session)
    prepared_today = _count(
        session,
        select(func.count(func.distinct(Application.job_id))).where(Application.created_at >= today),
    )
    return {
        "jobs_discovered": total,
        "jobs_discovered_today": _count(session, select(func.count(Job.id)).where(Job.created_at >= today)),
        "international_jobs": _count(
            session,
            select(func.count(Job.id)).where(Job.country != "", Job.eligibility_status.in_(sorted(ELIGIBLE_STATUSES))),
        ),
        "startups_discovered": _count(
            session, select(func.count(func.distinct(func.lower(Job.company)))).where(Job.is_startup.is_(True))
        ),
        "companies_investigated": _count(
            session, select(func.count(CompanyResearch.id)).where(CompanyResearch.status == "researched")
        ),
        "eligible_opportunities": eligible,
        "eligible_confirmed": normalized.get("ELIGIBLE_CONFIRMED", 0),
        "eligible_contractor": normalized.get("ELIGIBLE_CONTRACTOR", 0),
        "eligible_eor": normalized.get("ELIGIBLE_EOR", 0),
        "ineligible": normalized.get("INELIGIBLE", 0),
        "unknown_eligibility": normalized.get("UNKNOWN_REQUIRES_REVIEW", 0),
        "eligible_below_application_threshold": eligible_below_threshold,
        "min_application_score": settings.min_application_score,
        "average_match_score": round(float(session.scalar(select(func.avg(Job.score))) or 0), 1),
        "average_relevant_match_score": round(
            float(session.scalar(select(func.avg(Job.score)).where(Job.is_relevant.is_(True))) or 0), 1
        ),
        "strong_matches": _count(session, select(func.count(Job.id)).where(Job.score >= 75)),
        "rejected_opportunities": _count(session, select(func.count(Job.id)).where(Job.status == "rejected")),
        "needs_review": _count(
            session, select(func.count(Job.id)).where(Job.status.in_(["needs_review", "needs_profile"]))
        ),
        "cvs_tailored": _count(session, select(func.count(TailoredCV.id))),
        "applications_prepared": _count(
            session,
            select(func.count(Application.id)).where(
                Application.channel == "official_application_url",
                Application.status.in_(["DRAFT_READY", "AWAITING_APPROVAL", "APPROVED", "prepared"]),
            ),
        ),
        "applications_awaiting_approval": app_status.get("AWAITING_APPROVAL", 0),
        "applications_submitted": _count(
            session,
            select(func.count(Application.id)).where(
                Application.channel == "official_application_url", Application.submitted_at.is_not(None)
            ),
        ),
        "emails_drafted": _count(
            session, select(func.count(Application.id)).where(Application.channel.in_(email_channels))
        ),
        "gmail_drafts": _count(session, select(func.count(Application.id)).where(Application.gmail_draft_id != "")),
        "emails_sent": _count(session, select(func.count(Application.id)).where(Application.sent_at.is_not(None))),
        "replies_received": _count(
            session, select(func.count(Application.id)).where(Application.reply_received_at.is_not(None))
        ),
        "interviews": pipeline.get("INTERVIEW", 0),
        "offers": pipeline.get("OFFER", 0),
        "pipeline_status_counts": pipeline,
        "application_status_counts": app_status,
        "speculative_applications": _count(
            session, select(func.count(Application.id)).where(Application.channel == "speculative_email")
        ),
        "direct_hr_emails": _count(
            session,
            select(func.count(Contact.id)).where(
                Contact.channel_type.in_(["official_recruitment_email", "official_careers_contact"])
            ),
        ),
        "job_posting_contacts": _count(
            session, select(func.count(Contact.id)).where(Contact.source_type == "job_posting_contact")
        ),
        "recruitment_contact_forms": _count(
            session, select(func.count(ContactForm.id)).where(ContactForm.appropriate_for_recruitment.is_(True))
        ),
        "ats_boards_known": _count(session, select(func.count(AtsBoard.id))),
        "contact_form_submissions": _count(
            session,
            select(func.count(StatusTransition.id)).where(
                StatusTransition.entity_type == "application",
                StatusTransition.to_status == "SUBMITTED",
                StatusTransition.actor == "contact_form",
            ),
        ),
        "applications_completed": _count(
            session, select(func.count(Application.id)).where(Application.submitted_at.is_not(None))
        ),
        "application_ready_jobs": _count(
            session, select(func.count(Job.id)).where(Job.status == "application_ready")
        ),
        "follow_up_queue": _count(
            session, select(func.count(FollowUp.id)).where(FollowUp.status.in_(["queued", "draft_only"]))
        ),
        "daily_quota": {
            "limit": settings.effective_daily_application_limit,
            "prepared_today": prepared_today,
            "external_actions_today": guard.external_actions_today(),
        },
        "failed_workflows": {
            "scan_failures_today": _count(
                session,
                select(func.count(AuditEvent.id)).where(
                    AuditEvent.event_type == "scan_failed", AuditEvent.created_at >= today
                ),
            ),
            "failed_agent_tasks_24h": sum(count for _, count in failed_recent),
        },
        "source_counts": dict(source_rows),
        "source_health": source_health,
        "source_health_history": source_health_summary(session),
        "agent_health": sorted(agent_health.values(), key=lambda row: row["agent"]),
        "agent_execution_status": [
            {"agent": agent, "status": status, "count": count} for agent, status, count in tasks
        ],
        "scheduler": scheduler_status(session),
        "emergency_stop": _emergency_stop(session, settings.emergency_stop),
        "generated_at": datetime.now(UTC).isoformat(),
    }


@app.get("/api/v1/profile")
def get_profile(session: SessionDep):
    profile = session.get(CandidateProfile, 1)
    if not profile:
        raise HTTPException(status_code=404, detail="No resume has been imported yet.")
    return {
        "full_name": profile.full_name,
        "email": profile.email,
        "location": profile.location,
        "resume_hash": profile.resume_hash,
        "resume_path": profile.resume_path,
        "payload": profile.payload,
    }


@app.post("/api/v1/profile/confirmed-facts")
def confirm_candidate_facts(session: SessionDep, payload: dict = Body(...)):  # noqa: B008
    """Record facts the candidate confirms personally (e.g. a city or a portfolio link that is
    not in the CV). Only confirmed or CV facts may appear in CVs, letters, emails and forms."""
    from urllib.parse import urlparse

    record = session.get(CandidateProfile, 1)
    if record is None:
        raise HTTPException(status_code=404, detail="No resume has been imported yet.")
    profile = dict(record.payload or {})
    confirmed = dict(profile.get("candidate_confirmed") or {})
    if "location" in payload:
        location = " ".join(str(payload.get("location") or "").split())
        if len(location) > 120:
            raise HTTPException(status_code=422, detail="Location is too long.")
        if location:
            confirmed["location"] = location
        else:
            confirmed.pop("location", None)
    links = dict(confirmed.get("links") or {})
    for key, value in dict(payload.get("links") or {}).items():
        if key not in {"linkedin", "github", "website", "portfolio"}:
            raise HTTPException(status_code=422, detail=f"Unknown link type: {key}.")
        url = str(value or "").strip()
        if not url:
            links.pop(key, None)
            continue
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or len(url) > 300:
            raise HTTPException(status_code=422, detail=f"The {key} link must be an https URL.")
        links[key] = url
    confirmed["links"] = links
    confirmed["confirmed_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    confirmed["confirmed_by"] = "local_user"
    profile["candidate_confirmed"] = confirmed
    record.payload = profile
    session.add(AuditEvent(event_type="candidate_facts_confirmed", entity_type="profile", entity_id="1",
                           details={"fields": sorted(k for k in confirmed if k not in {"confirmed_at", "confirmed_by"}),
                                    "transmitted": False}))
    session.commit()
    return {"candidate_confirmed": confirmed}


@app.post("/api/v1/profile/import", status_code=201)
async def upload_resume(file: Annotated[UploadFile, File()], session: SessionDep):
    allowed = {".pdf", ".docx", ".txt", ".md"}
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in allowed:
        raise HTTPException(status_code=415, detail="Upload a PDF, DOCX, TXT, or Markdown resume.")
    content = await file.read(15 * 1024 * 1024 + 1)
    if len(content) > 15 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Resume exceeds the 15 MB local import limit.")
    private_dir = get_settings().private_data_dir
    private_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp_path: Path | None = None
    try:
        with NamedTemporaryFile(dir=private_dir, suffix=suffix, delete=False) as temporary:
            temporary.write(content)
            temp_path = Path(temporary.name)
        record = import_resume(temp_path, session)
        return {
            "status": "imported",
            "full_name": record.full_name,
            "resume_hash": record.resume_hash,
            "resume_path": record.resume_path,
        }
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink(missing_ok=True)


@app.get("/api/v1/jobs", response_model=list[JobSummary])
def list_jobs(
    session: SessionDep,
    status: str | None = None,
    eligibility: str | None = None,
    source: str | None = None,
    country: str | None = None,
    title: str | None = None,
    company: str | None = None,
    remote_type: str | None = None,
    pipeline_status: str | None = None,
    seniority: str | None = None,
    max_years_required: int | None = Query(default=None, ge=0, le=30),
    company_stage: str | None = None,
    startup_only: bool = False,
    relevant_only: bool = False,
    company_min_size: int | None = Query(default=None, ge=1),
    company_max_size: int | None = Query(default=None, ge=1),
    min_score: int = Query(default=0, ge=0, le=100),
    limit: int = Query(default=100, ge=1, le=1000),
):
    query = select(Job).where(Job.score >= min_score)
    if status:
        query = query.where(Job.status == status)
    if eligibility:
        if eligibility == "ELIGIBLE_ANY":
            query = query.where(Job.eligibility_status.in_(sorted(ELIGIBLE_STATUSES)))
        else:
            query = query.where(Job.eligibility_status == normalize_eligibility(eligibility))
    if source:
        query = query.where(Job.source == source)
    if country:
        query = query.where((Job.country.ilike(f"%{country}%")) | (Job.location.ilike(f"%{country}%")))
    if title:
        query = query.where(Job.title.ilike(f"%{title}%"))
    if company:
        query = query.where(Job.company.ilike(f"%{company}%"))
    if remote_type:
        query = query.where(Job.remote_type.ilike(f"%{remote_type}%"))
    if pipeline_status:
        query = query.where(Job.pipeline_status == pipeline_status)
    if seniority:
        query = query.where(Job.seniority == seniority)
    if max_years_required is not None:
        query = query.where((Job.min_years_required.is_(None)) | (Job.min_years_required <= max_years_required))
    if company_stage:
        query = query.where(Job.company_stage.ilike(f"%{company_stage}%"))
    if startup_only:
        query = query.where(Job.is_startup.is_(True))
    if relevant_only:
        query = query.where(Job.is_relevant.is_(True))
    if company_min_size is not None:
        query = query.where(Job.company_size >= company_min_size)
    if company_max_size is not None:
        query = query.where(Job.company_size <= company_max_size)
    query = query.order_by(Job.score.desc(), Job.posted_at.desc().nullslast()).limit(limit)
    summaries = []
    for row in session.scalars(query).all():
        summary = JobSummary.model_validate(row)
        summary.source_attribution_url = str((row.metadata_json or {}).get("attribution_url") or "")
        summaries.append(summary)
    return summaries


@app.get("/api/v1/jobs/{job_id}")
def get_job(job_id: int, session: SessionDep):
    job = session.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    history = session.scalars(
        select(JobHistory)
        .where(JobHistory.job_id == job_id)
        .order_by(JobHistory.changed_at.desc())
        .limit(50)
    ).all()
    return {
        **_job_payload(job),
        "status_history": [
            {
                "run_id": row.run_id,
                "from_status": row.from_status,
                "to_status": row.to_status,
                "from_eligibility": row.from_eligibility,
                "to_eligibility": row.to_eligibility,
                "from_score": row.from_score,
                "to_score": row.to_score,
                "snapshot": row.snapshot,
                "changed_at": row.changed_at.isoformat(),
            }
            for row in history
        ],
        "pipeline_transitions": [
            {
                "from_status": row.from_status,
                "to_status": row.to_status,
                "reason": row.reason,
                "actor": row.actor,
                "created_at": row.created_at.isoformat(),
            }
            for row in session.scalars(
                select(StatusTransition)
                .where(StatusTransition.entity_type == "job", StatusTransition.entity_id == str(job_id))
                .order_by(StatusTransition.created_at.desc())
                .limit(50)
            ).all()
        ],
        "applications": [
            {"id": row.id, "channel": row.channel, "status": row.status} for row in job.applications
        ],
        "tailored_cvs": [
            {"id": row.id, "version": row.version, "review_status": row.review_status}
            for row in session.scalars(select(TailoredCV).where(TailoredCV.job_id == job_id)).all()
        ],
    }


@app.post("/api/v1/scan", response_model=ScanResponse)
async def scan(request: ScanRequest, session: SessionDep):
    if _emergency_stop(session, get_settings().emergency_stop):
        raise HTTPException(status_code=423, detail="Emergency stop is active.")
    try:
        return await run_scan(session, request)
    except Exception as exc:  # noqa: BLE001
        session.add(
            AuditEvent(
                event_type="scan_failed",
                entity_type="scan",
                details={"error": f"{type(exc).__name__}: {exc}"},
            )
        )
        session.commit()
        raise HTTPException(
            status_code=502, detail=f"Discovery run failed: {type(exc).__name__}."
        ) from exc


@app.get("/api/v1/agents")
def list_agents(session: SessionDep):
    result = session.execute(
        select(AgentTask.agent_name, AgentTask.status, func.count(AgentTask.id)).group_by(
            AgentTask.agent_name, AgentTask.status
        )
    ).all()
    return [{"agent": agent, "status": status, "count": count} for agent, status, count in result]


@app.get("/api/v1/tasks")
def list_tasks(session: SessionDep, limit: int = Query(default=200, ge=1, le=1000)):
    rows = session.scalars(
        select(AgentTask).order_by(AgentTask.created_at.desc()).limit(limit)
    ).all()
    return [
        {
            "task_id": row.task_id,
            "correlation_id": row.correlation_id,
            "job_id": row.job_id,
            "agent_name": row.agent_name,
            "task_type": row.task_type,
            "status": row.status,
            "attempt": row.attempt,
            "error": row.error,
            "created_at": row.created_at,
        }
        for row in rows
    ]


@app.get("/api/v1/company-research")
def company_research(session: SessionDep, limit: int = Query(default=100, ge=1, le=500)):
    rows = session.scalars(
        select(CompanyResearch).order_by(CompanyResearch.updated_at.desc()).limit(limit)
    ).all()
    return [
        {
            "company": row.company,
            "domain": row.domain,
            "careers_url": row.careers_url,
            "status": row.status,
            "research": row.research,
            "evidence": row.evidence,
        }
        for row in rows
    ]


@app.get("/api/v1/applications")
def list_applications(session: SessionDep, limit: int = Query(default=200, ge=1, le=500)):
    rows = session.scalars(
        select(Application).order_by(Application.created_at.desc()).limit(limit)
    ).all()
    return [
        {
            "id": row.id,
            "job_id": row.job_id,
            "company": row.job.company,
            "title": row.job.title,
            "score": row.job.score,
            "channel": row.channel,
            "status": row.status,
            "subject": row.subject,
            "body": row.body,
            "application_url": row.application_url,
            "resume_variant": row.resume_variant,
            "result": row.result,
            "recipient": row.recipient,
            "gmail_draft_id": row.gmail_draft_id or (row.result or {}).get("gmail_draft_id", ""),
            "sent_at": row.sent_at.isoformat() if row.sent_at else None,
            "submitted_at": row.submitted_at.isoformat() if row.submitted_at else None,
            "reply_received_at": row.reply_received_at.isoformat() if row.reply_received_at else None,
            "next_action": row.next_action,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


@app.get("/api/v1/gmail/status")
def gmail_status():
    client = GmailDraftClient(get_settings())
    settings = get_settings()
    return {
        "configured": client.configured,
        "connected": client.connected,
        "scope": GMAIL_COMPOSE_SCOPE,
        "scopes_requested": client.scopes,
        "reply_tracking_enabled": settings.gmail_reply_tracking_enabled,
        "reply_tracking_ready": client.reply_tracking_ready,
        "capability": "create_drafts; send only via PermissionGuard (currently "
        + ("allowed" if PermissionGuard(settings).check(OutboundAction.EMAIL_SEND).allowed else "blocked")
        + ")",
        "email_send_enabled": settings.email_send_enabled,
        "readonly_inbox_connected": GmailReadonlyClient(settings).connected,
    }


@app.post("/api/v1/gmail/connect-ticket")
def gmail_connect_ticket(request: Request, session: SessionDep):
    """A single-use, two-minute link for the browser to start the Gmail OAuth consent."""
    principal = current_principal(request)
    if principal is None:
        raise HTTPException(status_code=401, detail="Authentication required.")
    ticket = issue_ticket(session, principal, "gmail_connect")
    return {"path": f"/api/v1/gmail/connect?{urlencode({'ticket': ticket})}", "expires_in_seconds": 120}


@app.get("/api/v1/gmail/connect")
def gmail_connect(session: SessionDep, ticket: str | None = None):
    """Browser hop to Google's consent page. Needs a ticket from ``/gmail/connect-ticket``
    (browsers cannot send the bearer header on a navigation)."""
    if not consume_ticket(session, ticket, "gmail_connect"):
        raise HTTPException(status_code=401, detail="The Gmail connect link is missing, used or expired.")
    settings = get_settings()
    client = GmailDraftClient(settings)
    if not client.configured:
        raise HTTPException(
            status_code=503,
            detail="Set Google OAuth client ID and secret in the ignored .env file first.",
        )
    return _oauth_redirect(session, client.authorization_url, kind="compose")


def _oauth_redirect(session: Session, authorization_url, *, kind: str) -> RedirectResponse:
    """Save a fresh pending OAuth state (hash, expiry, which client) and redirect to Google."""
    state = secrets.token_urlsafe(32)
    state_hash = hashlib.sha256(state.encode("utf-8")).hexdigest()
    state_record = session.get(AppSetting, "gmail_oauth_state")
    value = {
        "sha256": state_hash,
        "expires_at": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
        "kind": kind,
    }
    if state_record is None:
        session.add(AppSetting(key="gmail_oauth_state", value=value))
    else:
        state_record.value = value
    session.commit()
    response = RedirectResponse(authorization_url(state), status_code=302)
    response.set_cookie(
        "gmail_oauth_state",
        state_hash,
        max_age=600,
        httponly=True,
        samesite="lax",
        path="/api/v1/gmail",
    )
    return response


def _consume_oauth_state(session: Session, supplied_sha256: str, consumed: dict | None = None) -> str:
    """Consume the pending Gmail OAuth state only when it matches and has not expired.

    One write-locked transaction: of two concurrent callbacks with the same valid state, exactly
    one consumes it. Returns ``consumed``, ``none`` (nothing pending), ``mismatch`` or
    ``expired``. Every result except ``consumed`` leaves the pending state untouched.
    """

    def work() -> str:
        record = session.get(AppSetting, "gmail_oauth_state", with_for_update=True, populate_existing=True)
        saved = dict(record.value or {}) if record is not None else {}
        expected = str(saved.get("sha256") or "")
        if not expected:
            return "none"
        if not hmac.compare_digest(expected.encode("utf-8"), supplied_sha256.encode("utf-8")):
            return "mismatch"
        try:
            expires_at = datetime.fromisoformat(str(saved.get("expires_at") or ""))
        except ValueError:
            return "expired"
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if expires_at <= datetime.now(UTC):
            return "expired"
        if consumed is not None:
            consumed["kind"] = str(saved.get("kind") or "compose")
        session.delete(record)
        return "consumed"

    return run_locked(session, work)


@app.get("/api/v1/gmail/callback")
def gmail_callback(
    request: Request,
    session: SessionDep,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    """Google's redirect back after consent.

    Everything is validated *before* anything is consumed: the ``state`` parameter, the browser
    cookie set by ``/gmail/connect``, the pending connection and its expiry. Only a callback
    that matches all of them consumes that pending state, atomically and exactly once. A wrong,
    missing, expired, replayed or cross-site callback changes nothing, so it cannot cancel the
    owner's legitimate pending connection.
    """
    dashboard = get_settings().dashboard_url.rstrip("/")
    supplied = hashlib.sha256(state.encode("utf-8")).hexdigest() if state else ""
    cookie = request.cookies.get("gmail_oauth_state") or ""
    if not supplied or not cookie or not hmac.compare_digest(cookie.encode("utf-8"), supplied.encode("utf-8")):
        raise HTTPException(status_code=400, detail="OAuth state is invalid or expired.")
    consumed: dict[str, str] = {}
    if _consume_oauth_state(session, supplied, consumed) != "consumed":
        raise HTTPException(status_code=400, detail="OAuth state is invalid or expired.")
    if error:
        response = RedirectResponse(f"{dashboard}/?{urlencode({'gmail': 'not_connected'})}")
        response.delete_cookie("gmail_oauth_state", path="/api/v1/gmail")
        return response
    if not code:
        raise HTTPException(status_code=400, detail="Google did not return an authorization code.")
    readonly = consumed.get("kind") == "readonly"
    try:
        if readonly:
            GmailReadonlyClient(get_settings()).exchange_code(code)
        else:
            GmailDraftClient(get_settings()).exchange_code(code)
    except (GmailIntegrationError, InboxError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    outcome = "inbox_connected" if readonly else "connected"
    response = RedirectResponse(f"{dashboard}/?{urlencode({'gmail': outcome})}")
    response.delete_cookie("gmail_oauth_state", path="/api/v1/gmail")
    return response


# ------------------------------------------------------------- read-only inbox (Gmail)
@app.post("/api/v1/gmail/readonly/connect-ticket")
def gmail_readonly_connect_ticket(request: Request, session: SessionDep):
    """A single-use link to connect the inbox with the ``gmail.readonly`` scope alone."""
    principal = current_principal(request)
    if principal is None:
        raise HTTPException(status_code=401, detail="Authentication required.")
    ticket = issue_ticket(session, principal, "gmail_connect_readonly")
    return {"path": f"/api/v1/gmail/readonly/connect?{urlencode({'ticket': ticket})}", "expires_in_seconds": 120}


@app.get("/api/v1/gmail/readonly/connect")
def gmail_readonly_connect(session: SessionDep, ticket: str | None = None):
    if not consume_ticket(session, ticket, "gmail_connect_readonly"):
        raise HTTPException(status_code=401, detail="The inbox connect link is missing, used or expired.")
    client = GmailReadonlyClient(get_settings())
    if not client.configured:
        raise HTTPException(status_code=503, detail="Set Google OAuth client ID and secret in the ignored .env file first.")
    return _oauth_redirect(session, client.authorization_url, kind="readonly")


@app.post("/api/v1/inbox/sync")
def inbox_sync(session: SessionDep, days: int = 14):
    """Read recent Naukri alerts, application confirmations and employer replies (read-only)."""
    try:
        return ingest_inbox(session, GmailReadonlyClient(get_settings()), days=days)
    except InboxError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/v1/inbox/messages")
def inbox_messages(session: SessionDep, kind: str | None = None, limit: int = 100):
    query = select(InboxMessage).order_by(InboxMessage.received_at.desc()).limit(max(1, min(limit, 500)))
    if kind:
        query = query.where(InboxMessage.kind == kind)
    return [
        {"id": row.id, "kind": row.kind, "sender_domain": row.sender_domain, "subject": row.subject,
         "company": row.company, "application_id": row.application_id, "job_id": row.job_id,
         "parsed": row.parsed, "received_at": str(row.received_at)}
        for row in session.scalars(query)
    ]


@app.get("/api/v1/inbox/naukri-leads")
def inbox_naukri_leads(session: SessionDep, days: int = 30):
    return naukri_lead_rows(session, days=max(1, min(days, 90)))


@app.post("/api/v1/applications/{application_id}/gmail-draft")
def create_application_gmail_draft(application_id: int, session: SessionDep):
    application = session.get(Application, application_id)
    if not application:
        raise HTTPException(status_code=404, detail="Application packet not found.")
    if application.channel not in {"local_email_draft", "speculative_email"} or application.status not in {
        "draft_only",
        "DRAFT_READY",
        "AWAITING_APPROVAL",
        "APPROVED",
    }:
        raise HTTPException(
            status_code=409,
            detail="Only a local outreach email draft can be copied to Gmail.",
        )
    if _emergency_stop(session, get_settings().emergency_stop):
        raise HTTPException(status_code=423, detail="Emergency stop is active.")
    result = dict(application.result or {})
    if result.get("human_review", {}).get("decision") != "reviewed":
        raise HTTPException(
            status_code=409,
            detail="Review this local draft before creating a Gmail draft.",
        )
    recipient = str(application.recipient or result.get("recipient") or "").strip()
    content_hash = _application_content_hash(application, session)
    if result.get("human_review", {}).get("content_sha256") != content_hash:
        raise HTTPException(
            status_code=409,
            detail="The reviewed packet changed; review the current recipient, content and attachment again.",
        )
    parsed_name, parsed_address = parseaddr(recipient, strict=True) if recipient else ("", "")
    if (
        not recipient
        or parsed_name
        or parsed_address != recipient
        or recipient.count("@") != 1
        or any(char.isspace() or char in ",;" for char in recipient)
    ):
        raise HTTPException(
            status_code=409,
            detail="The saved draft has no single verified email recipient.",
        )
    if not str(result.get("evidence_url") or "").startswith("https://"):
        raise HTTPException(status_code=409, detail="The recipient has no HTTPS evidence URL.")
    if not application.subject.strip() or not application.body.strip():
        raise HTTPException(
            status_code=409,
            detail="The saved local draft is missing its subject or body.",
        )
    private_dir = get_settings().private_data_dir.resolve()
    resume_path = _gmail_attachment_for(application, session, private_dir)
    if resume_path is None:
        raise HTTPException(
            status_code=409, detail="The approved private resume attachment is missing."
        )
    gmail = GmailDraftClient(get_settings())
    if result.get("gmail_draft_id"):
        try:
            existing_draft = gmail.get_draft_message(result["gmail_draft_id"])
        except GmailIntegrationError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if not _gmail_draft_matches_application(
            existing_draft, application, session, private_dir
        ):
            raise HTTPException(
                status_code=409,
                detail="The existing Gmail draft differs from the reviewed packet; replace it before continuing.",
            )
        return {
            "id": application.id,
            "gmail_draft_id": result["gmail_draft_id"],
            "created": False,
        }
    try:
        draft_id = gmail.create_draft(
            recipient, application.subject, application.body, attachment_path=resume_path
        )
    except GmailIntegrationError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    allowed_statuses = {"draft_only", "DRAFT_READY", "AWAITING_APPROVAL", "APPROVED"}

    def record_draft():
        # Re-read under the write lock: never overwrite a withdrawal, a reservation or a send
        # that happened while Gmail was creating the draft (no lost update of status/result).
        current = locked_application(session, application_id)
        current_result = dict(current.result or {})
        if current.status not in allowed_statuses or current_result.get("withdrawn_by_system"):
            session.add(AuditEvent(event_type="gmail_draft_orphaned", entity_type="application",
                                   entity_id=str(application_id),
                                   details={"gmail_draft_id": draft_id, "status": current.status, "sent": False}))
            return False
        current.result = {
            **current_result,
            "gmail_draft_id": draft_id,
            "gmail_draft_created_at": datetime.now(UTC).isoformat(),
            "gmail_draft_attachment": resume_path.name,
        }
        current.gmail_draft_id = draft_id
        current.recipient = recipient
        session.add(AuditEvent(event_type="gmail_draft_created", entity_type="application",
                               entity_id=str(application_id), details={"gmail_draft_id": draft_id, "sent": False}))
        return True

    if not run_locked(session, record_draft):
        raise HTTPException(
            status_code=409,
            detail="The packet changed state while the Gmail draft was created; the unsent draft was not attached.",
        )
    return {"id": application.id, "gmail_draft_id": draft_id, "created": True, "sent": False}


@app.post("/api/v1/applications/{application_id}/review")
def review_application(
    application_id: int,
    request: ApplicationReviewRequest,
    session: SessionDep,
):
    application = session.get(Application, application_id)
    if not application:
        raise HTTPException(status_code=404, detail="Application packet not found.")
    reviewable_statuses = {"prepared", "draft_only", "DRAFT_READY", "AWAITING_APPROVAL", "APPROVED"}
    if application.status not in reviewable_statuses:
        raise HTTPException(
            status_code=409,
            detail="Only a prepared application packet or local draft can be reviewed here.",
        )
    review = {
        "decision": request.decision,
        "reviewed_at": datetime.now(UTC).isoformat(),
        "scope": "local review only; no message or application was transmitted",
        "content_sha256": _application_content_hash(application, session),
    }
    if request.decision == "dismissed":
        # Serialized with send reservation: a dismissal either wins (nothing can be sent) or is
        # refused because a dispatch already started.
        outcome = withdraw_application(
            session, application_id, reason="Dismissed in local review.", actor="local_user",
            only_if_status=reviewable_statuses, result_update={"human_review": review},
        )
        if outcome.get("refused"):
            raise HTTPException(status_code=409, detail=outcome["detail"])
        session.add(AuditEvent(event_type="application_packet_reviewed", entity_type="application",
                               entity_id=str(application_id),
                               details={"decision": request.decision, "scope": "local_review_only"}))
        session.commit()
        return {"id": application_id, "human_review": review, "withdrawal": outcome}

    def work():
        current = locked_application(session, application_id)
        if current.status not in reviewable_statuses:
            return HTTPException(status_code=409, detail="Only a prepared application packet or local draft can be reviewed here.")
        current.result = {**(current.result or {}), "human_review": review}
        session.add(AuditEvent(event_type="application_packet_reviewed", entity_type="application",
                               entity_id=str(application_id),
                               details={"decision": request.decision, "scope": "local_review_only"}))
        return None

    error = run_locked(session, work)
    if error is not None:
        raise error
    return {"id": application_id, "human_review": review}


@app.get("/api/v1/contacts")
def list_contacts(session: SessionDep, limit: int = Query(default=200, ge=1, le=500)):
    rows = session.scalars(select(Contact).order_by(Contact.created_at.desc()).limit(limit)).all()
    return [
        {
            "company": row.company,
            "email": row.email,
            "role": row.role,
            "evidence_url": row.evidence_url,
            "source_type": row.source_type,
        }
        for row in rows
    ]


@app.get("/api/v1/follow-ups")
def list_followups(session: SessionDep, limit: int = Query(default=200, ge=1, le=500)):
    rows = session.scalars(select(FollowUp).order_by(FollowUp.due_at).limit(limit)).all()
    return [
        {
            "id": row.id,
            "application_id": row.application_id,
            "due_at": row.due_at,
            "draft": row.draft,
            "status": row.status,
        }
        for row in rows
    ]


# ------------------------------------------------------------------ independent verifier
@app.post("/api/v1/applications/{application_id}/verify")
async def verify_application_packet(application_id: int, request: VerificationRequest, session: SessionDep):
    """Independently re-establish this packet from fresh evidence and record the verdict.

    Every external action requires a live ``pass`` for exactly the packet's current content,
    at most 10 minutes old (PermissionGuard). Verification itself sends nothing."""
    from job_hunter.verification.service import action_for, record_summary
    from job_hunter.verification.verifier import verify_application

    application = _application_or_404(session, application_id)
    action = action_for(application)
    if not action:
        raise HTTPException(status_code=409, detail="This packet has no external action to verify.")
    record = await verify_application(
        session, application_id, action=action, content_sha256=_application_content_hash(application, session),
        mode=request.mode,
    )
    session.add(AuditEvent(event_type="verification_recorded", entity_type="application",
                           entity_id=str(application_id),
                           details={"actor": "verifier", "verification_id": record.id, "mode": record.mode, "verdict": record.verdict}))
    session.commit()
    return record_summary(record)


@app.get("/api/v1/applications/{application_id}/verifications")
def application_verifications(application_id: int, session: SessionDep):
    from job_hunter.verification.service import record_summary

    _application_or_404(session, application_id)
    rows = session.scalars(
        select(VerificationRecord).where(VerificationRecord.entity_type == "application",
                                         VerificationRecord.entity_id == str(application_id))
        .order_by(VerificationRecord.id.desc()).limit(20)
    ).all()
    return [record_summary(row) for row in rows]


@app.post("/api/v1/verification/shadow-run")
async def verification_shadow_run(request: ShadowRunRequest, session: SessionDep):
    """Verify prepared packets in shadow mode (n8n calls this; nothing is sent)."""
    from job_hunter.verification.service import shadow_run

    return await shadow_run(session, _application_content_hash, limit=request.limit)


@app.get("/api/v1/verification/shadow-report")
def verification_shadow_report(session: SessionDep):
    from job_hunter.verification.service import shadow_report

    return shadow_report(session)


@app.post("/api/v1/verification/shadow-review")
def review_shadow_decision(request: ShadowReviewRequest, session: SessionDep):
    """Record the owner's review of one shadow decision (counts toward the exit criteria)."""
    record = session.get(VerificationRecord, request.verification_id)
    if record is None or record.mode != "shadow":
        raise HTTPException(status_code=404, detail="Shadow verification not found.")
    session.add(AuditEvent(event_type="shadow_decision_reviewed", entity_type=record.entity_type,
                           entity_id=record.entity_id,
                           details={"actor": "local_user", **request.model_dump()}))
    session.commit()
    return {"recorded": True, "verification_id": record.id}


# ---------------------------------------------------------------------------- supervisor
@app.get("/api/v1/health/agents")
def health_agents(session: SessionDep):
    """Per-agent health: runs and failures in 24 hours, discovery, verifier, inbox and outbound state."""
    from job_hunter.supervisor import agent_health, breakers

    return {**agent_health(session), "breakers": breakers(session)}


@app.post("/api/v1/supervisor/run")
def supervisor_run(session: SessionDep):
    """Evaluate the circuit breakers; a tripped breaker turns the emergency stop ON (never off)."""
    from job_hunter.supervisor import supervise

    return supervise(session)


@app.post("/api/v1/supervisor/workflow-error")
def supervisor_workflow_error(payload: dict[str, Any], session: SessionDep):
    """n8n's Error Trigger reports a failed workflow here (bounded fields only)."""
    from job_hunter.supervisor import record_workflow_error

    return record_workflow_error(session, payload)


@app.post("/api/v1/digest/daily")
def write_daily_digest(session: SessionDep):
    """Build today's digest and save it as a private local report (nothing is emailed)."""
    from job_hunter.supervisor import daily_digest, write_digest

    digest = daily_digest(session)
    path = write_digest(digest, get_settings().private_data_dir / "reports")
    return {**digest, "saved_to": path.name}


@app.get("/api/v1/safety", response_model=SafetyControls)
def safety_controls(session: SessionDep):
    settings = get_settings()
    return SafetyControls(
        dry_run=settings.dry_run,
        auto_submit_enabled=settings.auto_submit_enabled,
        assisted_submit_enabled=settings.assisted_submit_enabled,
        email_send_enabled=settings.email_send_enabled,
        contact_form_submit_enabled=settings.contact_form_submit_enabled,
        follow_up_send_enabled=settings.follow_up_send_enabled,
        emergency_stop=_emergency_stop(session, settings.emergency_stop),
        relocation_enabled=settings.relocation_enabled,
        english_only=settings.english_only,
        outbound_approval_required=settings.outbound_approval_required,
    )


@app.post("/api/v1/safety/emergency-stop")
def set_emergency_stop(enabled: bool, request: Request, session: SessionDep):
    """Turn the emergency stop on (``safety:stop``) or off (owner-only ``safety:resume``).

    Applied under the dispatch write lock: dispatches not yet handed to Gmail are cancelled and
    listed under ``prevented``; a message already handed over is listed under ``not_prevented``.
    """
    principal = current_principal(request)
    actor = principal.actor if principal is not None else "local_user"
    return apply_emergency_stop(session, enabled, actor=actor)


@app.get("/api/v1/workbook")
def download_workbook(session: SessionDep):
    output = get_settings().private_data_dir / "reports" / "Yuvraj_AI_Job_Hunter.xlsx"
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    export_workbook(session, output)
    return FileResponse(
        output,
        filename=output.name,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


# --------------------------------------------------------------------------- Phase 2
def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _attachment_for(application: Application, session: Session, private_dir: Path) -> Path | None:
    """The job's tailored CV (PDF, else DOCX) when one exists inside private storage."""
    if not application.tailored_cv_id:
        return None
    tailored = session.get(TailoredCV, application.tailored_cv_id)
    if tailored is None:
        return None
    for relative in (tailored.pdf_path, tailored.docx_path):
        if not relative:
            continue
        candidate = (private_dir / relative).resolve()
        if candidate.is_relative_to(private_dir) and candidate.is_file():
            return candidate
    return None


def _gmail_attachment_for(
    application: Application, session: Session, private_dir: Path
) -> Path | None:
    """The exact private file that Gmail draft creation attaches for this packet."""
    tailored = _attachment_for(application, session, private_dir)
    if tailored is not None:
        return tailored
    profile = session.get(CandidateProfile, 1)
    if not profile or not profile.resume_path:
        return None
    candidate = (private_dir / profile.resume_path).resolve()
    return candidate if candidate.is_relative_to(private_dir) and candidate.is_file() else None


def _application_attachment_for(
    application: Application, session: Session, private_dir: Path
) -> Path | None:
    if application.channel in {"local_email_draft", "speculative_email"}:
        return _gmail_attachment_for(application, session, private_dir)
    return _attachment_for(application, session, private_dir)


def _application_content_hash(
    application: Application, session: Session, attachment_sha256: str | None = None
) -> str:
    """Hash of exactly what a human approves; any edit invalidates the approval."""
    tailored = session.get(TailoredCV, application.tailored_cv_id) if application.tailored_cv_id else None
    attachment_path = _application_attachment_for(
        application, session, get_settings().private_data_dir.resolve()
    )
    if attachment_sha256 is None:
        attachment_sha256 = _file_sha256(attachment_path) if attachment_path else ""
    return content_sha256(
        application.channel,
        application.application_url,
        application.recipient or (application.result or {}).get("recipient", ""),
        application.subject,
        application.body,
        application.cover_letter,
        json.dumps(application.answers or {}, sort_keys=True),
        json.dumps((application.result or {}).get("candidate_snapshot") or {}, sort_keys=True),
        application.tailored_cv_id or "",
        tailored.content_sha256 if tailored else "",
        attachment_sha256,
    )


def _outbound_message(
    application: Application, session: Session, message_id: str, date: datetime
) -> tuple[OutboundMessage, str]:
    """The exact message for an approved email and the content hash of exactly that content.

    The attachment is read once; its digest feeds the content hash, so the bytes that are sent
    are the bytes the approval covers (a file changed on disk changes the hash and is refused).
    """
    private_dir = get_settings().private_data_dir.resolve()
    path = _gmail_attachment_for(application, session, private_dir)
    data = path.read_bytes() if path is not None else None
    digest = hashlib.sha256(data).hexdigest() if data is not None else ""
    content_hash = _application_content_hash(application, session, attachment_sha256=digest)
    recipient = str(application.recipient or (application.result or {}).get("recipient", "")).strip()
    message = build_message(recipient=recipient, subject=application.subject, body=application.body,
                            message_id=message_id, date=date, attachment_name=path.name if path else "",
                            attachment=data)
    return message, content_hash


def _gmail_draft_matches_application(
    message: dict, application: Application, session: Session, private_dir: Path
) -> bool:
    """Return whether the remote Gmail draft is still the exact reviewed packet."""
    recipient = str(application.recipient or (application.result or {}).get("recipient", "")).strip()
    body = application.body.replace("\r\n", "\n").replace("\r", "\n")
    if not body.endswith("\n"):
        body += "\n"  # EmailMessage.set_content adds the MIME line ending when creating the draft.
    attachment_path = _gmail_attachment_for(application, session, private_dir)
    expected_attachments = []
    if attachment_path is not None:
        expected_attachments.append(
            {"filename": attachment_path.name, "sha256": _file_sha256(attachment_path)}
        )
    return (
        message.get("recipients") == [recipient]
        and message.get("to_header") == [recipient]
        and not message.get("cc")
        and not message.get("bcc")
        and not message.get("cc_headers")
        and not message.get("bcc_headers")
        and message.get("subject") == application.subject
        and message.get("body") == body
        and message.get("attachments") == expected_attachments
        and not message.get("unexpected_mime_parts")
    )


def _application_or_404(session: Session, application_id: int) -> Application:
    application = session.get(Application, application_id)
    if not application:
        raise HTTPException(status_code=404, detail="Application packet not found.")
    return application


@app.get("/api/v1/applications/{application_id}")
def get_application(application_id: int, session: SessionDep):
    application = _application_or_404(session, application_id)
    tailored = session.get(TailoredCV, application.tailored_cv_id) if application.tailored_cv_id else None
    approvals = session.scalars(
        select(Approval)
        .where(Approval.entity_type == "application", Approval.entity_id == str(application_id))
        .order_by(Approval.created_at.desc())
    ).all()
    transitions = session.scalars(
        select(StatusTransition)
        .where(StatusTransition.entity_type == "application", StatusTransition.entity_id == str(application_id))
        .order_by(StatusTransition.created_at.desc())
    ).all()
    guard = PermissionGuard(get_settings(), session)
    action = (
        OutboundAction.EMAIL_SEND
        if application.channel in {"local_email_draft", "speculative_email"}
        else OutboundAction.APPLICATION_SUBMIT
    )
    private_dir = get_settings().private_data_dir.resolve()
    tailored_attachment_path = _attachment_for(application, session, private_dir)
    outbound_attachment_path = _application_attachment_for(application, session, private_dir)
    outbound_attachment_sha256 = (
        _file_sha256(outbound_attachment_path) if outbound_attachment_path else ""
    )
    tailored_attachment_sha256 = (
        _file_sha256(tailored_attachment_path) if tailored_attachment_path else ""
    )
    content_hash = _application_content_hash(application, session, outbound_attachment_sha256)
    return {
        "id": application.id,
        "job_id": application.job_id,
        "job": _job_payload(application.job),
        "channel": application.channel,
        "status": application.status,
        "application_url": application.application_url,
        "recipient": application.recipient or (application.result or {}).get("recipient", ""),
        "subject": application.subject,
        "body": application.body,
        "cover_letter": application.cover_letter,
        "answers": application.answers or {},
        "result": application.result or {},
        "next_action": application.next_action,
        "gmail_draft_id": application.gmail_draft_id,
        "tailored_cv": (
            {
                "id": tailored.id,
                "version": tailored.version,
                "markdown_path": tailored.markdown_path,
                "docx_path": tailored.docx_path,
                "pdf_path": tailored.pdf_path,
                "changes": tailored.changes,
                "truth_check": tailored.truth_check,
                "material_change": tailored.material_change,
                "review_status": tailored.review_status,
                "attachment_sha256": tailored_attachment_sha256,
                "attachment_format": (
                    tailored_attachment_path.suffix.removeprefix(".")
                    if tailored_attachment_path
                    else ""
                ),
            }
            if tailored
            else None
        ),
        "content_sha256": content_hash,
        # Live from the identity registry (never the saved gates): non-empty means the packet cannot
        # be approved, reserved or handed off until the employer's identity is verified again.
        "identity_problems": (current_identity_problems(session, application)
                              if application.channel in OFFICIAL_CHANNELS else []),
        "ats_form": dict((application.answers or {}).get("_ats_form") or {}),
        "attempts": [attempt_payload(row, events=attempt_events(session, row.id))
                     for row in attempts_for(session, application.id)],
        "approvals": [
            {"action": row.action, "decision": row.decision, "created_at": row.created_at.isoformat(),
             "content_matches": row.content_sha256 == content_hash, "note": row.note}
            for row in approvals
        ],
        "transitions": [
            {"from": row.from_status, "to": row.to_status, "reason": row.reason, "actor": row.actor,
             "at": row.created_at.isoformat()}
            for row in transitions
        ],
        "permission": guard.check(
            action, entity_type="application", entity_id=application.id, content_hash=content_hash
        ).as_dict(),
    }


@app.get("/api/v1/applications/{application_id}/view")
def application_view(application_id: int, session: SessionDep):
    """The dashboard's packet view: job, CV and letter, second reviewer, ATS check, verifier,
    interview prep and the steps passed. Read-only (nothing is fetched, written or sent)."""
    from job_hunter.packet_view import packet_view

    settings = get_settings()
    return packet_view(session, _application_or_404(session, application_id),
                       private_dir=settings.private_data_dir, min_score=settings.min_application_score)


@app.get("/api/v1/applications/{application_id}/cv")
def download_tailored_cv(
    application_id: int, session: SessionDep, format: str = Query(default="pdf", pattern="^(pdf|docx|md)$")
):
    application = _application_or_404(session, application_id)
    tailored = session.get(TailoredCV, application.tailored_cv_id) if application.tailored_cv_id else None
    if tailored is None:
        raise HTTPException(status_code=404, detail="No tailored CV exists for this packet.")
    relative = {"pdf": tailored.pdf_path, "docx": tailored.docx_path, "md": tailored.markdown_path}[format]
    private_dir = get_settings().private_data_dir.resolve()
    path = (private_dir / relative).resolve() if relative else None
    if not path or not path.is_relative_to(private_dir) or not path.is_file():
        raise HTTPException(status_code=404, detail=f"The {format} file is not available.")
    return FileResponse(path, filename=path.name)


@app.post("/api/v1/applications/{application_id}/approve")
def approve_application(application_id: int, request: ApprovalRequest, session: SessionDep):
    """Record a human decision for one exact packet and one action. Nothing is transmitted.

    Runs in one write-locked transaction, so it cannot interleave with a withdrawal or a send
    reservation (an approval can never revive a packet withdrawn a moment earlier).
    """
    _application_or_404(session, application_id)
    in_flight_or_sent = {"SENDING", "SEND_UNCERTAIN", "SENT", "REPLY_RECEIVED"}

    def work():
        application = locked_application(session, application_id)
        result = dict(application.result or {})
        if request.decision != "approved" and application.status in in_flight_or_sent:
            return "withdraw"  # decided under the lock, so a racing reservation is never missed
        attempt = active_attempt(session, application_id)
        if attempt is not None and attempt.state in POST_HANDOFF_STATES:
            return HTTPException(status_code=409, detail=(
                f"The form was handed to you (attempt {attempt.state}); it may have been submitted. Record "
                "whether you submitted it in the decision queue first."))
        if attempt is not None and request.decision != "approved":
            return "withdraw"  # a reservation not yet handed over is cancelled by the withdrawal
        if attempt is not None:
            return HTTPException(status_code=409, detail="An application attempt is in progress for this packet.")
        if application.status == "DISMISSED" or result.get("withdrawn_by_system"):
            return HTTPException(
                status_code=409,
                detail="This packet was withdrawn or dismissed; its approvals are revoked. Wait for a re-prepared packet.",
            )
        if application.status in {"SENDING", "SEND_UNCERTAIN"}:
            return HTTPException(status_code=409, detail=f"The email is {application.status}; it cannot be re-approved now.")
        gates = dict((application.job.metadata_json or {}).get("application_gates") or {}) if application.job else {}
        if request.decision == "approved" and gates.get("decision") == "reject":
            return HTTPException(status_code=409, detail="The job now fails a hard application gate; it cannot be approved.")
        if (request.decision == "approved" and application.channel in OFFICIAL_CHANNELS
                and (identity := current_identity_problems(session, application))):
            return HTTPException(status_code=409, detail=(
                "The employer's identity is not verified now, so this packet cannot be approved: "
                + "; ".join(identity)))
        if request.decision == "approved" and (blocking := ats_blocking(application)):
            return HTTPException(status_code=409, detail=(
                "Answer the employer's required questions first (decision queue → missing answers): "
                + "; ".join(blocking[:10])))
        content_hash = _application_content_hash(application, session)
        try:
            if request.decision == "approved":
                transition_application(session, application, ApplicationStatus.APPROVED,
                                       reason=f"Approved for {request.action}.", actor="local_user")
                application.authorized_at = datetime.now(UTC)
                if application.tailored_cv_id:
                    tailored = session.get(TailoredCV, application.tailored_cv_id)
                    if tailored:
                        tailored.review_status = "approved"
            else:
                transition_application(session, application, ApplicationStatus.AWAITING_APPROVAL,
                                       reason="Approval revoked.", actor="local_user")
                application.authorized_at = None
        except InvalidTransition as exc:
            session.rollback()
            return HTTPException(status_code=409, detail=str(exc))
        session.add(
            Approval(
                entity_type="application",
                entity_id=str(application.id),
                action=request.action,
                decision=request.decision,
                content_sha256=content_hash,
                note=request.note,
                expires_at=datetime.now(UTC) + timedelta(days=14),
            )
        )
        session.add(AuditEvent(event_type="approval_recorded", entity_type="application", entity_id=str(application.id),
                               details={"action": request.action, "decision": request.decision, "transmitted": False}))
        return content_hash

    outcome = run_locked(session, work)
    if isinstance(outcome, HTTPException):
        raise outcome
    if outcome == "withdraw":
        # Revoking an email that is reserved, in flight or sent is a withdrawal (itself serialized):
        # a reservation not yet handed to Gmail is cancelled; anything later is reported truthfully.
        withdrawal = withdraw_application(session, application_id, reason="Approval revoked by the local user.",
                                          actor="local_user")
        return {"id": application_id, "status": withdrawal["state"], "withdrawal": withdrawal}
    application = session.get(Application, application_id)
    decision = PermissionGuard(get_settings(), session).check(
        request.action, entity_type="application", entity_id=application.id, content_hash=outcome
    )
    return {"id": application.id, "status": application.status, "permission_now": decision.as_dict()}


@app.post("/api/v1/applications/{application_id}/form-result")
def record_form_result(application_id: int, session: SessionDep, result: dict = Body(...)):  # noqa: B008
    """Store the Playwright assistant's outcome. SUBMITTED is recorded only on a confirmed
    submission that the central guard allowed."""
    application = _application_or_404(session, application_id)
    if application.channel in EMAIL_CHANNELS:
        raise HTTPException(status_code=409, detail="Email packets are sent only through the dispatch state machine.")
    status = str(result.get("status") or "")
    summary = {k: result.get(k) for k in (
        "status", "url", "final_url", "screenshot_path", "post_submit_screenshot_path", "unresolved_required",
        "captcha_detected", "submitted", "confirmation_evidence", "blocked_reasons", "manual_completion_url",
        "started_at", "completed_at",
    )}
    if status == "submitted_confirmed" or result.get("submitted"):
        # The assistant never submits, and a submission is never recorded from its report: the
        # owner records it through the attempt ledger (decision queue → resolve).
        raise HTTPException(status_code=409, detail=(
            "Submissions are recorded only by the owner (decision queue). The form assistant stops before Submit."))
    data = dict(application.result or {})
    data.setdefault("form_runs", []).append(summary)
    application.result = data
    try:
        if status in {"manual_action_required", "prefilled_awaiting_approval", "submit_unconfirmed"}:
            if application.status in {"AWAITING_APPROVAL", "APPROVED"} and status == "manual_action_required":
                transition_application(session, application, ApplicationStatus.MANUAL_ACTION_REQUIRED,
                                       reason="Form needs manual completion (CAPTCHA, login or unresolved fields).",
                                       actor="form_assistant")
            application.next_action = (
                "Finish the form manually at " + str(result.get("manual_completion_url") or result.get("url") or "")
                if status != "prefilled_awaiting_approval"
                else "Form pre-filled; approve submission or complete it yourself."
            )
    except InvalidTransition as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    session.add(AuditEvent(event_type="form_assistant_result", entity_type="application", entity_id=str(application.id),
                           details={"status": status, "submitted": bool(result.get("submitted"))}))
    session.commit()
    return {"id": application.id, "status": application.status, "next_action": application.next_action}


@app.post("/api/v1/applications/{application_id}/send-email")
def send_application_email(application_id: int, session: SessionDep):
    """Send an approved email through the serialized, content-bound dispatch state machine.

    1. Recover dispatches left behind by a stopped process.
    2. Reserve: ``APPROVED`` → ``SENDING`` under a write lock, re-checking every permission
       against the database for exactly the content that would be sent.
    3. Check the Gmail preview draft still shows the approved packet (fail closed if it was
       edited; the draft itself is never sent).
    4. Begin: render and fix the exact message bytes (recipient, subject, body, attachment,
       headers) from the approved content.
    5. Hand-off: in one write-locked transaction, re-check everything and durably commit the
       hand-off record; then send exactly those bytes with ``messages.send``; then record the
       outcome. A withdrawal or emergency stop that committed before the hand-off record prevents
       the request; one that comes later is told the message may already be with Gmail. Nothing
       is retried after the request may have reached Gmail, and an interrupted dispatch becomes
       SEND_UNCERTAIN, never APPROVED.
    """
    application = _application_or_404(session, application_id)
    if application.channel not in {"local_email_draft", "speculative_email"}:
        raise HTTPException(status_code=409, detail="Only outreach email packets can be sent.")
    recover_stale_dispatches(session)
    session.refresh(application)
    draft_id = application.gmail_draft_id or (application.result or {}).get("gmail_draft_id", "")
    if not draft_id:
        raise HTTPException(status_code=409, detail="Create and review the Gmail draft first.")
    if application.sent_at:
        return {"id": application.id, "sent": True, "already_sent": True}
    settings = get_settings()
    try:
        authorization = reserve_email_dispatch(
            session, application.id, message_fn=_outbound_message, settings=settings, actor="local_user"
        )
    except DispatchRefused as exc:
        if exc.code == "already_sent":
            return {"id": application.id, "sent": True, "already_sent": True}
        if exc.code == "denied":
            raise HTTPException(status_code=403, detail={"blocked": exc.reasons}) from exc
        detail = (
            f"The packet is {application.status}; only a currently approved, non-withdrawn email can be sent."
            if exc.code == "not_approved"
            else "; ".join(exc.reasons)
        )
        raise HTTPException(status_code=409, detail=detail) from exc
    client = GmailDraftClient(settings)
    try:
        access_token = client.access_token()
        remote_draft = client.get_draft_message(authorization.draft_id)
        current = session.get(Application, application.id)
        if not _gmail_draft_matches_application(remote_draft, current, session, settings.private_data_dir.resolve()):
            release_reservation(authorization, "The Gmail draft changed after review.")
            raise HTTPException(
                status_code=409,
                detail="The Gmail draft changed after review; update the local packet and approval before sending.",
            )
        begin_dispatch(authorization)
    except HTTPException:
        raise
    except DispatchRefused as exc:
        raise HTTPException(status_code=409 if exc.code == "not_reserved" else 403,
                            detail={"blocked": exc.reasons, "sent": False}) from exc
    except BaseException as exc:
        # Nothing has been handed to Gmail before the hand-off: release truthfully.
        release_reservation(authorization, f"{type(exc).__name__} before the hand-off")
        if isinstance(exc, GmailIntegrationError):
            raise HTTPException(status_code=502, detail={"error": str(exc), "sent": False}) from exc
        raise
    try:
        outcome = handoff(
            authorization,
            lambda raw, ticket: client.send_raw_message(raw, ticket=ticket, access_token=access_token),
        )
    except DispatchRefused as exc:
        if exc.code == "uncertain":
            raise HTTPException(status_code=409, detail={"blocked": exc.reasons, "sent": "unknown"}) from exc
        raise HTTPException(status_code=409 if exc.code == "not_dispatching" else 403,
                            detail={"blocked": exc.reasons, "sent": False}) from exc
    if outcome["outcome"] == "refused":
        raise HTTPException(status_code=502, detail={
            "error": outcome["error"], "sent": False,
            "next": "Gmail refused it, so it was not sent. Approve it again before retrying."})
    if outcome["outcome"] == "uncertain":
        raise HTTPException(
            status_code=502,
            detail={"error": outcome["error"], "sent": "unknown",
                    "next": "Not retried automatically. Reconcile with Gmail or check the Sent folder."},
        )
    cleanup = _cleanup_preview_draft(client, session, authorization, settings)
    return {"id": application.id, "sent": True, "gmail_message_id": outcome["message_id"],
            "rfc822_sha256": authorization.message.raw_sha256 if authorization.message else "",
            "preview_draft": cleanup}


def _cleanup_preview_draft(client: GmailDraftClient, session: Session, authorization, settings) -> str:
    """After a send, delete the Gmail preview draft only if it still shows exactly what was sent
    (otherwise sending it by hand would duplicate the email). An edited draft is kept and flagged:
    it was NOT sent."""
    try:
        remote = client.get_draft_message(authorization.draft_id)
        current = session.get(Application, authorization.application_id)
        if _gmail_draft_matches_application(remote, current, session, settings.private_data_dir.resolve()):
            result = "deleted" if client.delete_draft(authorization.draft_id) else "missing"
        else:
            result = "kept_changed"
    except GmailIntegrationError:
        result = "kept_unverified"
    record_draft_cleanup(session, authorization.dispatch_id, result)
    return result


@app.post("/api/v1/applications/{application_id}/withdraw")
def withdraw_application_packet(application_id: int, session: SessionDep, payload: dict = Body(default={})):  # noqa: B008
    """Withdraw a packet or email. Reports truthfully whether anything could still be prevented:
    an email already handed to Gmail cannot be recalled."""
    _application_or_404(session, application_id)
    reason = str((payload or {}).get("reason") or "Withdrawn by the local user.")[:500]
    return {"id": application_id, **withdraw_application(session, application_id, reason=reason, actor="local_user")}


@app.post("/api/v1/applications/{application_id}/reconcile-send")
def reconcile_application_send(application_id: int, session: SessionDep):
    """Resolve SEND_UNCERTAIN from Gmail (read-only lookups); never re-sends anything."""
    _application_or_404(session, application_id)
    recover_stale_dispatches(session)
    try:
        return {"id": application_id, **reconcile_uncertain_dispatch(session, application_id, GmailDraftClient(get_settings()))}
    except GmailIntegrationError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/v1/applications/{application_id}/resolve-send")
def resolve_application_send(application_id: int, session: SessionDep, payload: dict = Body(...)):  # noqa: B008
    """Your explicit resolution of SEND_UNCERTAIN after checking Gmail's Sent folder. "not_sent"
    revokes the approval, so a fresh approval is needed before any retry."""
    _application_or_404(session, application_id)
    outcome = str(payload.get("outcome") or "")
    if outcome not in {"sent", "not_sent"}:
        raise HTTPException(status_code=422, detail="outcome must be 'sent' or 'not_sent'.")
    return {"id": application_id, **resolve_uncertain_dispatch(
        session, application_id, outcome=outcome, note=str(payload.get("note") or "")[:500], actor="local_user"
    )}


@app.post("/api/v1/email-dispatches/recover")
def recover_email_dispatches(session: SessionDep):
    """Release reservations that never began; mark every other interrupted dispatch uncertain."""
    return recover_stale_dispatches(session)


@app.post("/api/v1/gmail/sync-replies")
def sync_gmail_replies(session: SessionDep):
    client = GmailDraftClient(get_settings())
    if not client.reply_tracking_ready:
        return {"checked": 0, "replies": 0, "note": "Reply tracking is off or Gmail lacks the read-only scope."}
    checked = replies = 0
    replied_jobs: set[int] = set()
    rows = session.scalars(
        select(Application).where(Application.gmail_thread_id != "", Application.reply_received_at.is_(None))
    ).all()
    for application in rows:
        checked += 1
        try:
            reply = client.thread_reply(application.gmail_thread_id)
        except GmailIntegrationError:
            continue
        if reply:
            replies += 1
            application.reply_received_at = datetime.now(UTC)
            application.result = {**(application.result or {}), "reply": reply}
            if application.status in {"SENT", "SUBMITTED"}:
                transition_application(session, application, ApplicationStatus.REPLY_RECEIVED,
                                       reason=f"Reply from {reply.get('from', '')}", actor="gmail")
            replied_jobs.add(application.job_id)
            for follow_up in session.scalars(select(FollowUp).where(FollowUp.application_id == application.id)).all():
                if follow_up.status in {"queued", "draft_only"}:
                    follow_up.status = "cancelled_reply_received"
    session.commit()
    for replied_job in (session.get(Job, job_id) for job_id in sorted(replied_jobs)):
        if replied_job is not None:
            _auto_interview_prep(session, replied_job, stage="screen")
    return {"checked": checked, "replies": replies}


@app.post("/api/v1/jobs/{job_id}/status")
def update_job_outcome(job_id: int, request: PipelineStatusUpdate, session: SessionDep):
    """Manual outcomes entered by the user (e.g. they applied themselves, or got an interview)."""
    job = session.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    if request.status == "SUBMITTED":
        duplicate = session.scalar(
            select(Application).where(Application.job_id == job_id, Application.submitted_at.is_not(None))
        )
        if duplicate:
            raise HTTPException(status_code=409, detail="This job is already recorded as submitted.")
    changed = transition_job(session, job, request.status, reason=request.note or "Updated by the user.",
                             actor="local_user")
    if request.status in {"REJECTED", "CLOSED"}:
        for application_id in [a.id for a in job.applications if a.channel in EMAIL_CHANNELS]:
            withdraw_application(session, application_id, reason=f"Job marked {request.status}.", actor="local_user",
                                 only_if_status=PRE_DISPATCH_STATUSES | {"SENDING", "SEND_UNCERTAIN"})
        session.refresh(job)
        for application in job.applications:
            if application.channel in EMAIL_CHANNELS:
                continue
            if application.status not in {"CLOSED", "DISMISSED"}:
                try:
                    transition_application(session, application, ApplicationStatus.CLOSED,
                                           reason=f"Job marked {request.status}.", actor="local_user")
                except InvalidTransition:
                    pass
            for follow_up in session.scalars(select(FollowUp).where(FollowUp.application_id == application.id)).all():
                if follow_up.status in {"queued", "draft_only"}:
                    follow_up.status = "cancelled_closed"
    if request.status == "SUBMITTED":
        packet = next((a for a in job.applications if a.channel == "official_application_url"), None)
        if packet is not None and packet.submitted_at is None:
            packet.submitted_at = datetime.now(UTC)
            try:
                transition_application(session, packet, ApplicationStatus.SUBMITTED,
                                       reason="User reported a manual submission.", actor="local_user")
            except InvalidTransition:
                record_transition(session, entity_type="application", entity_id=packet.id,
                                  from_status=packet.status, to_status="SUBMITTED",
                                  reason="User reported a manual submission.", actor="local_user")
                packet.status = "SUBMITTED"
    session.add(AuditEvent(event_type="job_outcome_recorded", entity_type="job", entity_id=str(job_id),
                           details={"status": request.status, "changed": changed}))
    session.commit()
    prep: dict[str, Any] = {}
    if request.status == "INTERVIEW":
        prep = _auto_interview_prep(session, job, stage="technical")
    return {"id": job.id, "pipeline_status": job.pipeline_status, "changed": changed,
            **({"interview_prep": prep} if prep else {})}


def _auto_interview_prep(session: Session, job: Job, *, stage: str) -> dict[str, Any]:
    """Write a prep pack after an interview or an employer reply; a failure never blocks the caller."""
    from job_hunter.interview_prep import prepare_for_job

    try:
        result = prepare_for_job(session, job, stage=stage)
    except Exception as exc:  # noqa: BLE001 - preparation is a convenience, never a gate
        logger.warning("Interview prep for job %s failed: %s", job.id, exc)
        return {"status": "failed", "reason": type(exc).__name__}
    session.add(AuditEvent(event_type="interview_prep_written", entity_type="job", entity_id=str(job.id),
                           details={"status": result["status"], "stage": stage, "trigger": "automatic"}))
    session.commit()
    return {key: value for key, value in result.items() if key not in {"pack", "markdown"}}


@app.post("/api/v1/jobs/{job_id}/interview-prep")
def interview_prep(job_id: int, session: SessionDep, stage: Literal["screen", "technical", "final"] = "screen"):
    """Write the interview prep pack for this job (owner-only files under data/private)."""
    from job_hunter.interview_prep import prepare_for_job

    job = session.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    result = prepare_for_job(session, job, stage=stage)
    session.add(AuditEvent(event_type="interview_prep_written", entity_type="job", entity_id=str(job_id),
                           details={"status": result["status"], "stage": stage}))
    session.commit()
    return result


@app.post("/api/v1/jobs/reevaluate")
def reevaluate(session: SessionDep, limit: int | None = Query(default=None, ge=1, le=100000)):
    if _emergency_stop(session, get_settings().emergency_stop):
        raise HTTPException(status_code=423, detail="Emergency stop is active.")
    return reevaluate_jobs(session, limit=limit)


@app.post("/api/v1/follow-ups/run")
async def run_follow_ups(session: SessionDep):
    from uuid import uuid4

    created = await PersistentOrchestrator(session).process_follow_ups(uuid4())
    return {"created": created}


@app.get("/api/v1/permissions")
def permissions(session: SessionDep):
    return PermissionGuard(get_settings(), session).snapshot()


@app.post("/api/v1/permissions/check")
def permission_check(session: SessionDep, payload: dict = Body(...)):  # noqa: B008
    """Used by the host-side form assistant so approvals in the API database apply."""
    action = str(payload.get("action") or "")
    try:
        OutboundAction(action)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Unknown action.") from exc
    application_id = payload.get("application_id")
    content_hash = ""
    if application_id:
        application = _application_or_404(session, int(application_id))
        content_hash = _application_content_hash(application, session)
    return PermissionGuard(get_settings(), session).check(
        action, entity_type="application", entity_id=str(application_id or ""), content_hash=content_hash
    ).as_dict()


@app.get("/api/v1/sources/health")
def sources_health(session: SessionDep):
    return {
        "sources": source_health_summary(session),
        "registry": SOURCE_REGISTRY,
        "not_implemented": NOT_IMPLEMENTED_SOURCES,
    }


@app.get("/api/v1/ats-boards")
def ats_boards(session: SessionDep):
    return [
        {"provider": row.provider, "slug": row.slug, "company": row.company, "company_url": row.company_url,
         "discovered_from_url": row.discovered_from_url, "status": row.status}
        for row in session.scalars(select(AtsBoard).order_by(AtsBoard.company)).all()
    ]


@app.get("/api/v1/contact-forms")
def contact_forms(session: SessionDep):
    return [
        {"company": row.company, "url": row.url, "purpose": row.purpose,
         "appropriate_for_recruitment": row.appropriate_for_recruitment,
         "supports_file_upload": row.supports_file_upload, "captcha_detected": row.captcha_detected,
         "fields": row.fields, "evidence": row.evidence}
        for row in session.scalars(select(ContactForm).order_by(ContactForm.company)).all()
    ]


@app.get("/api/v1/scheduler/status")
def scheduler(session: SessionDep):
    return scheduler_status(session)


@app.post("/api/v1/scan/scheduled")
async def scheduled_scan(
    session: SessionDep, min_interval_hours: float = Query(default=6.0, ge=0.5, le=72)
):
    """Idempotent entry point for the launchd recovery job: runs the default discovery scan
    unless one completed recently (so n8n and launchd never double-run)."""
    if _emergency_stop(session, get_settings().emergency_stop):
        raise HTTPException(status_code=423, detail="Emergency stop is active.")
    last = session.scalar(
        select(AuditEvent.created_at)
        .where(AuditEvent.event_type == "scan_completed")
        .order_by(AuditEvent.created_at.desc())
        .limit(1)
    )
    if last is not None:
        last_utc = last if last.tzinfo else last.replace(tzinfo=UTC)
        if datetime.now(UTC) - last_utc < timedelta(hours=min_interval_hours):
            return {"skipped": True, "reason": f"A scan completed at {last_utc.isoformat()}."}
    try:
        result = await run_scan(session, ScanRequest())
    except Exception as exc:  # noqa: BLE001
        session.add(AuditEvent(event_type="scan_failed", entity_type="scan",
                               details={"error": f"{type(exc).__name__}: {exc}", "trigger": "launchd"}))
        session.commit()
        raise HTTPException(status_code=502, detail=f"Discovery run failed: {type(exc).__name__}.") from exc
    return {"skipped": False, "result": result.model_dump(mode="json")}


@app.get("/api/v1/llm/status")
async def llm_status():
    from job_hunter.llm import ollama_status

    settings = get_settings()
    return {
        "provider": settings.llm_provider,
        "used_for": "Constrained choices among verified evidence only; core pipeline is deterministic.",
        "ollama": await ollama_status(settings) if settings.llm_provider == "ollama" else None,
        "openai_configured": bool(settings.openai_api_key and settings.openai_model),
    }




@app.post("/api/v1/jobs/{job_id}/official-url")
async def set_official_application_url(job_id: int, session: SessionDep, payload: dict = Body(...)):  # noqa: B008
    """Record the employer's own application page (found by you on the employer's site) and
    re-run the pipeline for this job. Aggregator, LinkedIn and Indeed URLs are refused."""
    from urllib.parse import urlparse
    from uuid import uuid4

    from job_hunter.policy import is_forbidden_application_url

    job = session.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    if _emergency_stop(session, get_settings().emergency_stop):
        raise HTTPException(status_code=423, detail="Emergency stop is active.")
    url = str(payload.get("url") or "").strip()
    parsed = urlparse(url)
    host = (parsed.hostname or "").casefold()
    if parsed.scheme != "https" or not host or parsed.username or parsed.password:
        raise HTTPException(status_code=422, detail="Provide the employer's https application URL.")
    if is_forbidden_application_url(url) or any(host == h or host.endswith(f".{h}") for h in AGGREGATOR_HOSTS):
        raise HTTPException(status_code=422, detail="That is a job board or a blocked platform, not the employer's page.")
    previous = job.application_url
    job.application_url = url[:1000]
    job.metadata_json = {
        **(job.metadata_json or {}),
        "official_url_source": {"set_by": "local_user", "previous": previous, "at": datetime.now(UTC).isoformat()},
    }
    identity_recorded = ""
    if payload.get("confirmed_employer_identity") is True:
        # Your explicit statement that this page or ATS board belongs to this employer. This is
        # the only way this endpoint changes employer identity; "confirmed_open" alone does not.
        from job_hunter.sources.ats import detect_ats_details

        try:
            if detect_ats_details(url):
                row = confirm_employer_board(session, job.company, url, actor="local_user",
                                             note=f"Confirmed with the application URL of job {job_id}.")
            else:
                row = confirm_employer_domain(session, job.company, url, actor="local_user",
                                              note=f"Confirmed with the application URL of job {job_id}.")
        except IdentityError as exc:
            session.rollback()
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        identity_recorded = f"{row.kind}:{row.value}" if row is not None else ""
    if payload.get("confirmed_open") is True:
        # The user checked the page and states it is open. This counts as an explicit OPEN
        # verification for VACANCY_VERIFICATION_MAX_AGE_HOURS, then ages out. It does NOT make
        # the page the employer's: vacancy verification still requires the page to be on the
        # independently verified employer identity (confirmed_employer_identity or registry).
        job.official_vacancy_url = url[:1000]
        job.official_vacancy_status = "open"
        job.official_verified_at = datetime.now(UTC).replace(tzinfo=None)
        job.metadata_json = {
            **(job.metadata_json or {}),
            "official_vacancy_check": {
                "status": "open",
                "checked_url": url[:1000],
                "evidence": "Confirmed open by the local user.",
                "verified_by": "local_user",
                "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
            },
        }
    session.add(AuditEvent(event_type="official_url_recorded", entity_type="job", entity_id=str(job_id),
                           details={"host": host, "identity_recorded": identity_recorded}))
    session.commit()
    await PersistentOrchestrator(session).process_job(job, uuid4())
    return {"id": job.id, "application_url": job.application_url, "pipeline_status": job.pipeline_status,
            "status": job.status, "reason": job.rejection_reason, "identity_recorded": identity_recorded,
            "employer_identity": identity_snapshot(session, job.company)}


@app.get("/api/v1/employers/identity")
def get_employer_identity(company: str, session: SessionDep):
    """The independently verified identity (domains and ATS boards) recorded for ``company``."""
    return identity_snapshot(session, company)


@app.post("/api/v1/employers/identity/confirm")
def confirm_employer_identity(session: SessionDep, payload: dict = Body(...)):  # noqa: B008
    """Your explicit confirmation that a domain or ATS board belongs to ``company``.

    Only call this after checking the employer yourself (for example from the employer's own
    site or a source you trust). A job listing's company URL is a claim, not a confirmation.
    """
    from job_hunter.sources.ats import detect_ats_details

    company = str(payload.get("company") or "").strip()
    url = str(payload.get("url") or payload.get("domain") or "").strip()
    if payload.get("confirmed") is not True:
        raise HTTPException(status_code=422, detail="Set confirmed=true to record your explicit confirmation.")
    try:
        if detect_ats_details(url):
            row = confirm_employer_board(session, company, url, actor="local_user", note=str(payload.get("note") or ""))
        else:
            # replace=true: this domain replaces every other verified domain of the company (their
            # boards are revoked too and every dependent packet is withdrawn).
            row = confirm_employer_domain(session, company, url, actor="local_user", note=str(payload.get("note") or ""),
                                          replace=payload.get("replace") is True)
    except IdentityError as exc:
        session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    session.commit()
    return {"recorded": f"{row.kind}:{row.value}" if row is not None else "", **identity_snapshot(session, company)}


@app.post("/api/v1/employers/identity/revoke")
def revoke_employer_identity(session: SessionDep, payload: dict = Body(...)):  # noqa: B008
    """Revoke a verified domain or board; boards derived from a revoked domain are revoked too."""
    company = str(payload.get("company") or "").strip()
    kind = str(payload.get("kind") or "")
    if kind not in {"domain", "ats_board"}:
        raise HTTPException(status_code=422, detail="kind must be 'domain' or 'ats_board'.")
    revoked = revoke_employer_link(session, company, kind, str(payload.get("value") or ""), actor="local_user",
                                   reason=str(payload.get("reason") or ""))
    session.commit()
    return {"revoked": revoked, **identity_snapshot(session, company)}


@app.post("/api/v1/jobs/{job_id}/recheck")
async def recheck_job(job_id: int, session: SessionDep):
    """Re-verify a job on the employer's own ATS posting and re-run every gate."""
    job = session.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    if _emergency_stop(session, get_settings().emergency_stop):
        raise HTTPException(status_code=423, detail="Emergency stop is active.")
    await PersistentOrchestrator(session).recheck_job(job)
    session.commit()
    return {
        "id": job.id,
        "location": job.location,
        "eligibility_status": job.eligibility_status,
        "eligibility_confidence": job.eligibility_confidence,
        "eligibility_reason": job.eligibility_reason,
        "pipeline_status": job.pipeline_status,
        "application_url": job.application_url,
        "applications": [{"id": a.id, "channel": a.channel, "status": a.status} for a in job.applications],
    }


# --------------------------------------------------------------------------- Phase B
def _actor(request: Request) -> str:
    principal = current_principal(request)
    return principal.actor if principal is not None else "local_user"


def _attempt_http(exc: AttemptRefused) -> HTTPException:
    status = 404 if exc.code == "not_found" else 409
    return HTTPException(status_code=status, detail={"code": exc.code, "reasons": exc.reasons})


@app.get("/api/v1/decisions")
def decision_queue(session: SessionDep):
    """Everything waiting for the owner, with evidence and blocking reasons (read-only)."""
    return build_decision_queue(session)


@app.get("/api/v1/funnel")
def eligibility_funnel(session: SessionDep, days: int | None = Query(default=None, ge=1, le=3650)):
    """Where discovered jobs stop, from the recorded gate evidence, plus decision counts only."""
    funnel = build_funnel(session, days=days)
    funnel["decisions"] = build_decision_queue(session)["counts"]
    return funnel


@app.post("/api/v1/jobs/{job_id}/decision")
def record_job_decision(job_id: int, request: JobDecisionRequest, session: SessionDep):
    """Dismiss or snooze a job in the decision queue. No gate, score or eligibility changes."""
    job = session.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    now = datetime.now(UTC)
    metadata = dict(job.metadata_json or {})
    if request.decision == "clear":
        metadata.pop("owner_decision", None)
    else:
        metadata["owner_decision"] = {
            "decision": request.decision, "note": request.note, "at": now.isoformat(timespec="seconds"),
            "until": (now + timedelta(days=request.days)).isoformat(timespec="seconds")
            if request.decision == "snooze" else "",
        }
    job.metadata_json = metadata
    session.add(AuditEvent(event_type="job_decision_recorded", entity_type="job", entity_id=str(job_id),
                           details={"decision": request.decision, "note": request.note[:200]}))
    session.commit()
    return {"id": job_id, "owner_decision": metadata.get("owner_decision") or {}}


@app.post("/api/v1/applications/{application_id}/answers")
def answer_packet_questions(application_id: int, request: PacketAnswersUpdate, session: SessionDep):
    """The owner answers a packet's employer questions (only questions the form actually asks).

    The answers become part of the packet's content hash: an approved packet whose answers change
    returns to AWAITING_APPROVAL and needs a fresh approval. ``remember`` also saves an answer for
    reuse on later packets (never for demographic or consent questions).
    """
    application = _application_or_404(session, application_id)
    if application.channel != "official_application_url":
        raise HTTPException(status_code=409, detail="Only official application packets have employer questions.")
    form = dict((application.answers or {}).get("_ats_form") or {})
    questions = {str(item.get("field")): item for item in form.get("questions") or [] if isinstance(item, dict)}
    if not questions:
        raise HTTPException(status_code=409, detail="This packet has no fetched employer questions to answer.")
    unknown = sorted(set(request.answers) - set(questions))
    if unknown:
        raise HTTPException(status_code=422, detail=f"Not questions on this form: {', '.join(unknown[:10])}.")
    if set(request.remember) - set(request.answers):
        raise HTTPException(status_code=422, detail="Only answers given in this request can be remembered.")
    cleaned: dict[str, str] = {}
    for field, value in request.answers.items():
        value = " ".join(str(value).split()) if questions[field].get("type") != "textarea" else str(value).strip()
        if len(value) > 4000:
            raise HTTPException(status_code=422, detail=f"The answer to {field} is too long.")
        options = list(questions[field].get("options") or [])
        if value and options:
            option = match_option(value, options)
            if option is None:
                raise HTTPException(status_code=422, detail=f"{field} must be one of: {', '.join(options[:20])}.")
            value = option
        cleaned[field] = value
    personal = sorted(field for field in cleaned if questions[field].get("concept") in {"demographic", "consent"})
    if personal:
        raise HTTPException(status_code=422, detail=(
            "Demographic and consent questions are answered only by you, on the employer's form: "
            + ", ".join(personal[:10])))

    def work():
        locked = locked_application(session, application_id)
        if locked.status not in {"AWAITING_APPROVAL", "APPROVED", "MANUAL_ACTION_REQUIRED"}:
            return HTTPException(status_code=409, detail=f"The packet is {locked.status}; its answers cannot change.")
        if active_attempt(session, application_id) is not None:
            return HTTPException(status_code=409, detail="An application attempt is in progress for this packet.")
        before = _application_content_hash(locked, session)
        answers = dict(locked.answers or {})
        owner = {**dict(answers.get("_ats_owner_answers") or {}), **cleaned}
        owner = {field: value for field, value in owner.items() if value}
        record = session.get(CandidateProfile, 1)
        profile = dict(record.payload or {}) if record else {}
        if request.remember and record is not None:
            confirmed = dict(profile.get("candidate_confirmed") or {})
            saved = dict(confirmed.get("answers") or {})
            for field in request.remember:
                key = saved_answer_key(str(questions[field].get("concept") or ""), str(questions[field].get("label") or ""))
                if cleaned[field]:
                    saved[key] = cleaned[field]
                else:
                    saved.pop(key, None)
            confirmed["answers"] = saved
            confirmed["confirmed_at"] = datetime.now(UTC).isoformat(timespec="seconds")
            confirmed["confirmed_by"] = "local_user"
            profile["candidate_confirmed"] = confirmed
            record.payload = profile
        if owner:
            answers["_ats_owner_answers"] = owner
        else:
            answers.pop("_ats_owner_answers", None)
        answers["_ats_form"] = refresh_ats_form(
            form, profile, url=locked.application_url, owner_answers=owner, cover_letter=locked.cover_letter,
            has_approved_cv=locked.tailored_cv_id is not None,
        )
        locked.answers = answers
        changed = _application_content_hash(locked, session) != before
        if changed and locked.status == "APPROVED":
            transition_application(session, locked, ApplicationStatus.AWAITING_APPROVAL,
                                   reason="Answers changed after approval; review and approve again.",
                                   actor="local_user")
            locked.authorized_at = None
        session.add(AuditEvent(event_type="packet_answers_recorded", entity_type="application",
                               entity_id=str(application_id),
                               details={"fields": sorted(cleaned), "remembered": sorted(request.remember),
                                        "content_changed": changed, "transmitted": False}))
        return {"id": application_id, "status": locked.status, "ats_form": answers["_ats_form"],
                "content_changed": changed}

    outcome = run_locked(session, work)
    if isinstance(outcome, HTTPException):
        raise outcome
    return outcome


async def _recheck_vacancy(url: str) -> dict[str, str]:
    """The posting's status from the provider's public API, immediately before an attempt."""
    ats = detect_ats(url) if url else None
    now = datetime.now(UTC).isoformat(timespec="seconds")
    if not ats:
        return {"status": "unknown", "checked_url": url, "checked_at": now,
                "evidence": "No public ATS API for this application URL; the vacancy cannot be re-checked."}
    try:
        result = await verify_vacancy(ats[0], ats[1], url, extract_posting_id(ats[0], url))
    except Exception as exc:  # noqa: BLE001 - an inconclusive check is "unknown", never "open"
        result = {"status": "unknown", "checked_url": url, "evidence": type(exc).__name__}
    return {**{key: str(value) for key, value in dict(result).items()}, "checked_at": now}


@app.post("/api/v1/applications/{application_id}/attempts")
async def reserve_application_attempt(application_id: int, request: AttemptReserveRequest, http: Request,
                                      session: SessionDep):
    """Reserve the packet's single owner-assisted attempt (form assistant, ``--assist``).

    The vacancy is re-checked on the provider's public API first; the reservation then verifies
    the approval of exactly ``content_sha256``, the switches and every ledger rule under a write
    lock. Nothing is filled, uploaded or submitted by this call.
    """
    application = _application_or_404(session, application_id)
    if application.channel != "official_application_url" or application.status != "APPROVED":
        raise HTTPException(status_code=409, detail={"code": "not_approved", "reasons": [
            f"The packet is {application.status}; only an approved official application can be filled."]})
    vacancy = await _recheck_vacancy(application.application_url)
    try:
        return reserve_attempt(session, application_id, content_sha256=request.content_sha256, vacancy=vacancy,
                               content_fn=_application_content_hash, actor=_actor(http))
    except AttemptRefused as exc:
        raise _attempt_http(exc) from exc


@app.post("/api/v1/applications/{application_id}/attempts/handoff")
async def handoff_application_attempt(application_id: int, request: AttemptTokenRequest, http: Request,
                                      session: SessionDep):
    """Commit the point of no return before the CV upload and the owner hand-off.

    The vacancy is re-checked again here, immediately before the owner can submit."""
    application = _application_or_404(session, application_id)
    vacancy = await _recheck_vacancy(application.application_url)
    try:
        return handoff_attempt(session, application_id, request.reservation_token,
                               content_sha256=request.content_sha256, vacancy=vacancy,
                               content_fn=_application_content_hash, actor=_actor(http))
    except AttemptRefused as exc:
        raise _attempt_http(exc) from exc


@app.post("/api/v1/applications/{application_id}/attempts/release")
def release_application_attempt(application_id: int, request: AttemptTokenRequest, http: Request,
                                session: SessionDep):
    """Cancel a reservation that was never handed off (the assistant stopped before filling)."""
    try:
        return release_attempt(session, application_id, request.reservation_token,
                               reason=request.reason or "Released by the form assistant.", actor=_actor(http))
    except AttemptRefused as exc:
        raise _attempt_http(exc) from exc


@app.post("/api/v1/applications/{application_id}/attempts/outcome")
def report_application_attempt_outcome(application_id: int, request: AttemptOutcomeRequest, http: Request,
                                       session: SessionDep):
    """What the assistant saw after the owner acted. Never records a submission."""
    evidence = request.model_dump(exclude={"reservation_token", "confirmation_detected"})
    try:
        return record_attempt_outcome(session, application_id, request.reservation_token,
                                      confirmation_detected=request.confirmation_detected,
                                      evidence={key: value for key, value in evidence.items() if value},
                                      actor=_actor(http))
    except AttemptRefused as exc:
        raise _attempt_http(exc) from exc


@app.post("/api/v1/applications/{application_id}/attempts/resolve")
def resolve_application_attempt(application_id: int, request: AttemptResolveRequest, http: Request,
                                session: SessionDep):
    """The owner records whether they submitted the handed-over form (owner-only)."""
    _application_or_404(session, application_id)
    try:
        return resolve_attempt(session, application_id, outcome=request.outcome, note=request.note,
                               actor=_actor(http))
    except AttemptRefused as exc:
        raise _attempt_http(exc) from exc


@app.post("/api/v1/application-attempts/recover")
def recover_application_attempts(session: SessionDep):
    """Expire stale reservations; mark stale hand-offs uncertain (never retried)."""
    return recover_stale_attempts(session)
