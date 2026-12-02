from __future__ import annotations

import hashlib
import hmac
import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from job_hunter.config import get_settings
from job_hunter.database import get_session, init_db
from job_hunter.gmail import GMAIL_COMPOSE_SCOPE, GmailDraftClient, GmailIntegrationError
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


@app.get("/api/v1/gmail/status")
def gmail_status():
    client = GmailDraftClient(get_settings())
    return {
        "configured": client.configured,
        "connected": client.connected,
        "scope": GMAIL_COMPOSE_SCOPE,
        "capability": "create_drafts_only",
    }


@app.get("/api/v1/gmail/connect")
def gmail_connect(session: SessionDep):
    settings = get_settings()
    client = GmailDraftClient(settings)
    if not client.configured:
        raise HTTPException(
            status_code=503,
            detail="Set Google OAuth client ID and secret in the ignored .env file first.",
        )
    state = secrets.token_urlsafe(32)
    state_hash = hashlib.sha256(state.encode("utf-8")).hexdigest()
    state_record = session.get(AppSetting, "gmail_oauth_state")
    value = {
        "sha256": state_hash,
        "expires_at": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
    }
    if state_record is None:
        session.add(AppSetting(key="gmail_oauth_state", value=value))
    else:
        state_record.value = value
    session.commit()
    response = RedirectResponse(client.authorization_url(state), status_code=302)
    response.set_cookie(
        "gmail_oauth_state",
        state_hash,
        max_age=600,
        httponly=True,
        samesite="lax",
        path="/api/v1/gmail",
    )
    return response


@app.get("/api/v1/gmail/callback")
def gmail_callback(
    request: Request,
    session: SessionDep,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    dashboard = get_settings().dashboard_url.rstrip("/")
    state_record = session.get(AppSetting, "gmail_oauth_state")
    saved = state_record.value if state_record else {}
    if state_record:
        session.delete(state_record)
        session.commit()
    state_matches = bool(
        state
        and saved.get("sha256")
        and request.cookies.get("gmail_oauth_state")
        and hmac.compare_digest(request.cookies["gmail_oauth_state"], saved["sha256"])
        and hmac.compare_digest(hashlib.sha256(state.encode("utf-8")).hexdigest(), saved["sha256"])
        and saved.get("expires_at", "") > datetime.now(UTC).isoformat()
    )
    if not state_matches:
        raise HTTPException(status_code=400, detail="OAuth state is invalid or expired.")
    if error:
        response = RedirectResponse(f"{dashboard}/?{urlencode({'gmail': 'not_connected'})}")
        response.delete_cookie("gmail_oauth_state", path="/api/v1/gmail")
        return response
    if not code:
        raise HTTPException(status_code=400, detail="Google did not return an authorization code.")
    try:
        GmailDraftClient(get_settings()).exchange_code(code)
    except GmailIntegrationError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    response = RedirectResponse(f"{dashboard}/?{urlencode({'gmail': 'connected'})}")
    response.delete_cookie("gmail_oauth_state", path="/api/v1/gmail")
    return response


@app.post("/api/v1/applications/{application_id}/gmail-draft")
def create_application_gmail_draft(application_id: int, session: SessionDep):
    application = session.get(Application, application_id)
    if not application:
        raise HTTPException(status_code=404, detail="Application packet not found.")
    if application.channel != "local_email_draft" or application.status != "draft_only":
        raise HTTPException(
            status_code=409,
            detail="Only a local outreach email draft can be copied to Gmail.",
        )
    result = dict(application.result or {})
    if result.get("gmail_draft_id"):
        return {
            "id": application.id,
            "gmail_draft_id": result["gmail_draft_id"],
            "created": False,
        }
    if result.get("human_review", {}).get("decision") != "reviewed":
        raise HTTPException(
            status_code=409,
            detail="Review this local draft before creating a Gmail draft.",
        )
    recipient = str(result.get("recipient") or "").strip()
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
    profile = session.get(CandidateProfile, 1)
    if not profile or not profile.resume_path:
        raise HTTPException(
            status_code=409, detail="Import the candidate resume before drafting outreach."
        )
    private_dir = get_settings().private_data_dir.resolve()
    resume_path = (private_dir / profile.resume_path).resolve()
    if not resume_path.is_relative_to(private_dir) or not resume_path.is_file():
        raise HTTPException(
            status_code=409, detail="The private resume file is missing or outside private storage."
        )
    try:
        draft_id = GmailDraftClient(get_settings()).create_draft(
            recipient, application.subject, application.body, attachment_path=resume_path
        )
    except GmailIntegrationError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    result["gmail_draft_id"] = draft_id
    result["gmail_draft_created_at"] = datetime.now(UTC).isoformat()
    application.result = result
    session.add(
        AuditEvent(
            event_type="gmail_draft_created",
            entity_type="application",
            entity_id=str(application.id),
            details={"gmail_draft_id": draft_id, "sent": False},
        )
    )
    session.commit()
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
