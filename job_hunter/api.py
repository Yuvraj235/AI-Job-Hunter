from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from job_hunter.config import get_settings
from job_hunter.database import get_session, init_db
from job_hunter.models import (
    AgentTask,
    Application,
    AppSetting,
    AuditEvent,
    CandidateProfile,
    CompanyResearch,
    Contact,
    FollowUp,
    Job,
    JobHistory,
)
from job_hunter.orchestrator import _job_payload, run_scan
from job_hunter.resume_import import import_resume
from job_hunter.schemas import (
    ApplicationReviewRequest,
    JobSummary,
    SafetyControls,
    ScanRequest,
    ScanResponse,
)
from job_hunter.workbook import export_workbook


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(title="YUVRAJ AI JOB HUNTER API", version="0.1.0", lifespan=lifespan)
SessionDep = Annotated[Session, Depends(get_session)]


@app.get("/api/v1/health")
def health(session: SessionDep):
    settings = get_settings()
    profile = session.get(CandidateProfile, 1)
    return {
        "status": "ok",
        "app_env": settings.app_env,
        "profile_imported": bool(profile and profile.resume_hash),
        "dry_run": settings.dry_run,
        "auto_submit_enabled": settings.auto_submit_enabled,
        "email_send_enabled": settings.email_send_enabled,
        "contact_form_submit_enabled": settings.contact_form_submit_enabled,
        "follow_up_send_enabled": settings.follow_up_send_enabled,
        "min_application_score": settings.min_application_score,
        "emergency_stop": _emergency_stop(session, settings.emergency_stop),
        "linkedin_automation": False,
        "indeed_automation": False,
    }


def _emergency_stop(session: Session, fallback: bool = False) -> bool:
    setting = session.get(AppSetting, "emergency_stop")
    return bool(setting.value.get("enabled", fallback)) if setting else fallback


@app.get("/api/v1/stats")
def stats(session: SessionDep):
    settings = get_settings()
    total = session.scalar(select(func.count(Job.id))) or 0
    local_midnight = datetime.now(ZoneInfo(settings.timezone)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    today_cutoff = local_midnight.astimezone(UTC).replace(tzinfo=None)
    discovered_today = (
        session.scalar(select(func.count(Job.id)).where(Job.created_at >= today_cutoff)) or 0
    )
    eligible = (
        session.scalar(
            select(func.count(Job.id)).where(
                Job.eligibility_status.in_(
                    [
                        "CONFIRMED_REMOTE_INDIA",
                        "CONFIRMED_INTERNATIONAL_CONTRACTOR",
                        "CONFIRMED_INDIA_EOR",
                    ]
                )
            )
        )
        or 0
    )
    eligible_below_threshold = (
        session.scalar(
            select(func.count(Job.id)).where(
                Job.eligibility_status.in_(
                    [
                        "CONFIRMED_REMOTE_INDIA",
                        "CONFIRMED_INTERNATIONAL_CONTRACTOR",
                        "CONFIRMED_INDIA_EOR",
                    ]
                ),
                Job.score < settings.min_application_score,
            )
        )
        or 0
    )
    rejected = session.scalar(select(func.count(Job.id)).where(Job.status == "rejected")) or 0
    needs_review = (
        session.scalar(
            select(func.count(Job.id)).where(Job.status.in_(["needs_review", "needs_profile"]))
        )
        or 0
    )
    ready = session.scalar(select(func.count(Job.id)).where(Job.status == "application_ready")) or 0
    applications = (
        session.scalar(select(func.count(Application.id)).where(Application.status == "prepared"))
        or 0
    )
    submitted = (
        session.scalar(select(func.count(Application.id)).where(Application.status == "submitted"))
        or 0
    )
    replies = (
        session.scalar(
            select(func.count(Application.id)).where(Application.status == "reply_received")
        )
        or 0
    )
    interviews = (
        session.scalar(select(func.count(Application.id)).where(Application.status == "interview"))
        or 0
    )
    followups = (
        session.scalar(select(func.count(FollowUp.id)).where(FollowUp.status == "queued")) or 0
    )
    tasks = session.execute(
        select(AgentTask.agent_name, AgentTask.status, func.count(AgentTask.id)).group_by(
            AgentTask.agent_name, AgentTask.status
        )
    ).all()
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
    return {
        "jobs_discovered": total,
        "jobs_discovered_today": discovered_today,
        "international_jobs": session.scalar(
            select(func.count(Job.id)).where(
                Job.country != "", Job.eligibility_status.like("CONFIRMED_%")
            )
        )
        or 0,
        "startups_discovered": session.scalar(
            select(func.count(func.distinct(func.lower(Job.company)))).where(
                Job.is_startup.is_(True)
            )
        )
        or 0,
        "companies_investigated": session.scalar(
            select(func.count(CompanyResearch.id)).where(CompanyResearch.status == "researched")
        )
        or 0,
        "eligible_opportunities": eligible,
        "eligible_below_application_threshold": eligible_below_threshold,
        "min_application_score": settings.min_application_score,
        "rejected_opportunities": rejected,
        "needs_review": needs_review,
        "speculative_applications": session.scalar(
            select(func.count(Application.id)).where(Application.channel == "local_email_draft")
        )
        or 0,
        "direct_hr_emails": session.scalar(
            select(func.count(Contact.id)).where(Contact.source_type == "generic_company_contact")
        )
        or 0,
        "job_posting_contacts": session.scalar(
            select(func.count(Contact.id)).where(Contact.source_type == "job_posting_contact")
        )
        or 0,
        "contact_form_submissions": 0,
        "applications_completed": submitted,
        "applications_prepared": applications,
        "application_ready_jobs": ready,
        "replies_received": replies,
        "interviews": interviews,
        "follow_up_queue": followups,
        "source_counts": dict(source_rows),
        "source_health": source_health,
        "agent_execution_status": [
            {"agent": agent, "status": status, "count": count} for agent, status, count in tasks
        ],
        "emergency_stop": _emergency_stop(session, get_settings().emergency_stop),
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
    company_min_size: int | None = Query(default=None, ge=1),
    company_max_size: int | None = Query(default=None, ge=1),
    min_score: int = Query(default=0, ge=0, le=100),
    limit: int = Query(default=100, ge=1, le=500),
):
    query = select(Job).where(Job.score >= min_score)
    if status:
        query = query.where(Job.status == status)
    if eligibility:
        query = query.where(Job.eligibility_status == eligibility)
    if source:
        query = query.where(Job.source == source)
    if country:
        query = query.where(Job.country.ilike(f"%{country}%"))
    if title:
        query = query.where(Job.title.ilike(f"%{title}%"))
    if company_min_size is not None:
        query = query.where(Job.company_size >= company_min_size)
    if company_max_size is not None:
        query = query.where(Job.company_size <= company_max_size)
    query = query.order_by(Job.score.desc(), Job.posted_at.desc().nullslast()).limit(limit)
    return [JobSummary.model_validate(row) for row in session.scalars(query).all()]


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
            "channel": row.channel,
            "status": row.status,
            "subject": row.subject,
            "body": row.body,
            "application_url": row.application_url,
            "resume_variant": row.resume_variant,
            "result": row.result,
        }
        for row in rows
    ]


@app.post("/api/v1/applications/{application_id}/review")
def review_application(
    application_id: int,
    request: ApplicationReviewRequest,
    session: SessionDep,
):
    application = session.get(Application, application_id)
    if not application:
        raise HTTPException(status_code=404, detail="Application packet not found.")
    reviewable_statuses = {"prepared", "draft_only"}
    if application.status not in reviewable_statuses:
        raise HTTPException(
            status_code=409,
            detail="Only a prepared application packet or local draft can be reviewed here.",
        )

    reviewed_at = datetime.now(UTC).isoformat()
    result = dict(application.result or {})
    result["human_review"] = {
        "decision": request.decision,
        "reviewed_at": reviewed_at,
        "scope": "local review only; no message or application was transmitted",
    }
    application.result = result
    session.add(
        AuditEvent(
            event_type="application_packet_reviewed",
            entity_type="application",
            entity_id=str(application.id),
            details={"decision": request.decision, "scope": "local_review_only"},
        )
    )
    session.commit()
    return {"id": application.id, "human_review": result["human_review"]}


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


@app.get("/api/v1/safety", response_model=SafetyControls)
def safety_controls(session: SessionDep):
    settings = get_settings()
    return SafetyControls(
        dry_run=settings.dry_run,
        auto_submit_enabled=settings.auto_submit_enabled,
        email_send_enabled=settings.email_send_enabled,
        contact_form_submit_enabled=settings.contact_form_submit_enabled,
        follow_up_send_enabled=settings.follow_up_send_enabled,
        emergency_stop=_emergency_stop(session, settings.emergency_stop),
    )


@app.post("/api/v1/safety/emergency-stop")
def set_emergency_stop(enabled: bool, session: SessionDep):
    setting = session.get(AppSetting, "emergency_stop")
    if setting is None:
        setting = AppSetting(key="emergency_stop", value={"enabled": enabled})
        session.add(setting)
    else:
        setting.value = {"enabled": enabled}
    session.add(
        AuditEvent(
            event_type="emergency_stop_changed",
            entity_type="setting",
            entity_id="emergency_stop",
            details={"enabled": enabled},
        )
    )
    session.commit()
    return {"emergency_stop": enabled}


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
