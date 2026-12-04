from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.formatting.rule import ColorScaleRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from job_hunter.models import (
    AgentTask,
    Application,
    CompanyResearch,
    Contact,
    FollowUp,
    Job,
    JobHistory,
    SourceRun,
    StatusTransition,
    TailoredCV,
)
from job_hunter.schemas import ELIGIBLE_STATUSES, normalize_eligibility

AGENT_LOG_LIMIT = 3000

SHEETS = [
    "Dashboard",
    "All Jobs",
    "Company Research",
    "Eligibility",
    "CV Matching",
    "Applications",
    "HR Contacts",
    "Follow-ups",
    "Rejected Jobs",
    "Company Outreach",
    "Agent Logs",
]
NAVY = "16324F"
BLUE = "246B8E"
LIGHT_BLUE = "DCEAF2"
WHITE = "FFFFFF"
GRAY = "F3F6F8"


def _json(value: Any) -> str:
    return json.dumps(
        value if value is not None else {}, ensure_ascii=False, sort_keys=True, default=str
    )


def _date(value: datetime | None) -> str:
    return value.isoformat() if value else ""


def _init_sheet(workbook: Workbook, title: str, headers: list[str] | None = None):
    sheet = workbook.create_sheet(title)
    sheet.sheet_view.showGridLines = False
    if headers:
        sheet.append(headers)
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(headers))}1"
        for cell in sheet[1]:
            cell.fill = PatternFill("solid", fgColor=NAVY)
            cell.font = Font(name="Aptos", color=WHITE, bold=True, size=10)
            cell.alignment = Alignment(vertical="center", wrap_text=True)
        sheet.row_dimensions[1].height = 32
    return sheet


def _format_sheet(sheet, max_width: int = 46) -> None:
    thin_gray = Side(style="hair", color="D8E0E5")
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.font = Font(name="Aptos", size=10, color="183042")
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border = Border(bottom=thin_gray)
            if cell.row % 2 == 0:
                cell.fill = PatternFill("solid", fgColor=GRAY)
    for column in sheet.columns:
        letter = get_column_letter(column[0].column)
        values = [str(cell.value or "") for cell in column[: min(sheet.max_row, 70)]]
        width = min(max(len(value) for value in values) + 2 if values else 12, max_width)
        sheet.column_dimensions[letter].width = max(width, 13)
    if sheet.max_row > 1 and sheet.max_column > 0:
        sheet.auto_filter.ref = f"A1:{get_column_letter(sheet.max_column)}{sheet.max_row}"


def _set_hyperlink(cell, value: str) -> None:
    if value.startswith(("https://", "http://")):
        cell.hyperlink = value
        cell.style = "Hyperlink"


def export_workbook(session: Session, path: Path | str) -> Path:
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    workbook = Workbook()
    dashboard = workbook.active
    dashboard.title = "Dashboard"
    dashboard.sheet_view.showGridLines = False
    dashboard.append(["YUVRAJ AI JOB HUNTER", "Local research snapshot"])
    dashboard.merge_cells("A1:B1")
    dashboard["A1"].fill = PatternFill("solid", fgColor=NAVY)
    dashboard["A1"].font = Font(name="Aptos Display", size=18, bold=True, color=WHITE)
    dashboard["A1"].alignment = Alignment(vertical="center")
    dashboard.row_dimensions[1].height = 34
    dashboard.append(["Metric", "Value"])
    for cell in dashboard[2]:
        cell.fill = PatternFill("solid", fgColor=BLUE)
        cell.font = Font(color=WHITE, bold=True)
    eligibility_counts: dict[str, int] = {}
    for status, count in session.execute(
        select(Job.eligibility_status, func.count(Job.id)).group_by(Job.eligibility_status)
    ).all():
        key = normalize_eligibility(status)
        eligibility_counts[key] = eligibility_counts.get(key, 0) + count
    counts = {
        "Jobs discovered": session.scalar(select(func.count(Job.id))) or 0,
        "Eligible opportunities": sum(eligibility_counts.get(key, 0) for key in ELIGIBLE_STATUSES),
        "  India eligible (confirmed)": eligibility_counts.get("ELIGIBLE_CONFIRMED", 0),
        "  Contractor eligible": eligibility_counts.get("ELIGIBLE_CONTRACTOR", 0),
        "  EOR eligible": eligibility_counts.get("ELIGIBLE_EOR", 0),
        "  Ineligible": eligibility_counts.get("INELIGIBLE", 0),
        "  Unknown — requires review": eligibility_counts.get("UNKNOWN_REQUIRES_REVIEW", 0),
        "Average score (AI/ML roles)": round(
            float(session.scalar(select(func.avg(Job.score)).where(Job.is_relevant.is_(True))) or 0), 1
        ),
        "Strong matches (score ≥ 75)": session.scalar(select(func.count(Job.id)).where(Job.score >= 75)) or 0,
        "CVs tailored": session.scalar(select(func.count(TailoredCV.id))) or 0,
        "Awaiting approval": session.scalar(
            select(func.count(Application.id)).where(Application.status == "AWAITING_APPROVAL")
        )
        or 0,
        "Applications submitted": session.scalar(
            select(func.count(Application.id)).where(Application.submitted_at.is_not(None))
        )
        or 0,
        "Emails sent (Gmail-confirmed)": session.scalar(
            select(func.count(Application.id)).where(Application.sent_at.is_not(None))
        )
        or 0,
        "Replies received": session.scalar(
            select(func.count(Application.id)).where(Application.reply_received_at.is_not(None))
        )
        or 0,
        "Interviews": session.scalar(select(func.count(Job.id)).where(Job.pipeline_status == "INTERVIEW")) or 0,
        "Offers": session.scalar(select(func.count(Job.id)).where(Job.pipeline_status == "OFFER")) or 0,
        "Rejected opportunities": session.scalar(
            select(func.count(Job.id)).where(Job.status == "rejected")
        )
        or 0,
        "Needs review": session.scalar(
            select(func.count(Job.id)).where(Job.status == "needs_review")
        )
        or 0,
        "Application ready": session.scalar(
            select(func.count(Job.id)).where(Job.status == "application_ready")
        )
        or 0,
        "Applications prepared": session.scalar(
            select(func.count(Application.id)).where(Application.status == "prepared")
        )
        or 0,
        "Local outreach drafts": session.scalar(
            select(func.count(Application.id)).where(
                Application.channel.in_(["local_email_draft", "speculative_email"])
            )
        )
        or 0,
        "Generic HR contacts": session.scalar(select(func.count(Contact.id))) or 0,
        "Follow-ups queued": session.scalar(
            select(func.count(FollowUp.id)).where(FollowUp.status == "queued")
        )
        or 0,
        "Generated at (UTC)": datetime.now(UTC).isoformat(timespec="seconds"),
        "Safety defaults": "DRY_RUN=true; submission, email, contact-form and follow-up sending off; "
        "relocation off; English only; LinkedIn/Indeed blocked; per-item approval required",
    }
    for key, value in counts.items():
        dashboard.append([key, value])
    dashboard.column_dimensions["A"].width = 34
    dashboard.column_dimensions["B"].width = 92
    for row in dashboard.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
    for sheet in list(workbook.worksheets):
        if sheet.title != "Dashboard":
            workbook.remove(sheet)

    jobs = session.scalars(select(Job).order_by(Job.score.desc(), Job.created_at.desc())).all()
    headers = [
        "ID",
        "Title",
        "Company",
        "Country/Location",
        "Source",
        "Posted",
        "Remote",
        "Type",
        "Eligibility",
        "Eligibility Reason",
        "Score",
        "Score Breakdown",
        "Matched Skills",
        "Quality",
        "Status",
        "Application URL",
        "Source URL",
        "Company URL (source claim, unverified)",
        "Rejection Reason",
        "Pipeline Status",
        "Eligibility Confidence",
        "Seniority",
        "Min Years Required",
        "Official Vacancy",
        "Company Size",
        "Funding Stage",
        "Startup",
        "AI/ML Role",
        "Discovered",
    ]
    all_jobs = _init_sheet(workbook, "All Jobs", headers)
    eligibility = _init_sheet(
        workbook,
        "Eligibility",
        [
            "Job ID",
            "Title",
            "Company",
            "Eligibility",
            "Reason",
            "Evidence",
            "Remote Type",
            "Location",
            "Source URL",
            "Confidence",
            "Evidence Quote",
            "Work Arrangement",
            "Eligible Countries",
            "Contractor",
            "EOR",
            "Sponsorship / Authorisation",
            "Verified At",
        ],
    )
    matching = _init_sheet(
        workbook,
        "CV Matching",
        [
            "Job ID",
            "Title",
            "Company",
            "Score",
            "Breakdown",
            "Matched Skills",
            "Role Terms",
            "Experience Reason",
            "Quality Status",
            "Band",
            "Missing Required",
            "Disqualifiers",
            "Explanation",
        ],
    )
    rejected = _init_sheet(
        workbook,
        "Rejected Jobs",
        ["Job ID", "Title", "Company", "Eligibility", "Score", "Reason", "Source URL"],
    )
    for job in jobs:
        all_jobs.append(
            [
                job.id,
                job.title,
                job.company,
                job.country or job.location,
                job.source,
                _date(job.posted_at),
                job.remote_type,
                job.job_type,
                job.eligibility_status,
                job.eligibility_reason,
                job.score,
                _json(job.score_breakdown),
                ", ".join((job.match_details or {}).get("matched_skills", [])),
                job.quality_status,
                job.status,
                job.application_url,
                job.source_url,
                job.company_url,
                job.rejection_reason,
                job.pipeline_status,
                job.eligibility_confidence,
                job.seniority,
                job.min_years_required,
                job.official_vacancy_status,
                job.company_size,
                job.company_stage,
                job.is_startup,
                job.is_relevant,
                _date(job.created_at),
            ]
        )
        details = job.eligibility_details or {}
        eligibility.append(
            [
                job.id,
                job.title,
                job.company,
                job.eligibility_status,
                job.eligibility_reason,
                _json(job.eligibility_evidence),
                job.remote_type,
                job.country or job.location,
                job.source_url,
                job.eligibility_confidence,
                details.get("evidence_quote", ""),
                details.get("work_arrangement", ""),
                ", ".join(details.get("eligible_countries") or []),
                details.get("contractor_available"),
                details.get("eor_available"),
                details.get("sponsorship_or_authorisation", ""),
                details.get("verified_at", ""),
            ]
        )
        matching.append(
            [
                job.id,
                job.title,
                job.company,
                job.score,
                _json(job.score_breakdown),
                ", ".join((job.match_details or {}).get("matched_skills", [])),
                ", ".join((job.match_details or {}).get("role_terms_found", [])),
                (job.match_details or {}).get("experience_reason", ""),
                job.quality_status,
                (job.match_details or {}).get("band", ""),
                ", ".join((job.match_details or {}).get("missing_required", [])),
                "; ".join((job.match_details or {}).get("disqualifiers", [])),
                (job.match_details or {}).get("explanation", ""),
            ]
        )
        if job.status == "rejected" or normalize_eligibility(job.eligibility_status) == "INELIGIBLE":
            rejected.append(
                [
                    job.id,
                    job.title,
                    job.company,
                    job.eligibility_status,
                    job.score,
                    job.rejection_reason or job.eligibility_reason,
                    job.source_url,
                ]
            )

    companies = _init_sheet(
        workbook,
        "Company Research",
        [
            "Company",
            "Domain",
            "Careers URL",
            "Status",
            "Research",
            "Evidence",
            "Updated",
            "Official URL",
            "About",
            "Headquarters",
            "Remote Policy",
            "India Hiring",
            "Speculative Applications",
            "Careers Email",
            "Researched At",
        ],
    )
    for row in session.scalars(select(CompanyResearch).order_by(CompanyResearch.company)).all():
        research = row.research or {}

        def text(value):
            return "; ".join(value) if isinstance(value, list) else str(value or "")

        companies.append(
            [
                row.company,
                row.domain,
                row.careers_url,
                row.status,
                _json(research)[:30000],
                _json(row.evidence)[:30000],
                _date(row.updated_at),
                row.official_url,
                text(research.get("about", "")),
                text(research.get("headquarters", "")),
                text(research.get("remote_policy", ""))[:2000],
                text(research.get("india_hiring", "")),
                row.speculative_status,
                text(research.get("careers_email", "")),
                _date(row.researched_at),
            ]
        )

    applications = _init_sheet(
        workbook,
        "Applications",
        [
            "ID",
            "Job ID",
            "Company",
            "Title",
            "Channel",
            "Status",
            "Subject",
            "Body",
            "Resume Variant",
            "Application URL",
            "Created",
            "Submitted",
            "Recipient",
            "Tailored CV",
            "Cover Letter",
            "Gmail Draft",
            "Sent (Gmail-confirmed)",
            "Reply Received",
            "Next Action",
        ],
    )
    outreach = _init_sheet(
        workbook,
        "Company Outreach",
        [
            "ID",
            "Job ID",
            "Company",
            "Title",
            "To",
            "Subject",
            "Draft",
            "Evidence URL",
            "Status",
            "Sent",
        ],
    )
    for row in session.scalars(select(Application).order_by(Application.created_at.desc())).all():
        applications.append(
            [
                row.id,
                row.job_id,
                row.job.company,
                row.job.title,
                row.channel,
                row.status,
                row.subject,
                row.body,
                row.resume_variant,
                row.application_url,
                _date(row.created_at),
                _date(row.submitted_at),
                row.recipient,
                row.resume_variant,
                row.cover_letter,
                row.gmail_draft_id,
                _date(row.sent_at),
                _date(row.reply_received_at),
                row.next_action,
            ]
        )
        if row.channel in {"local_email_draft", "speculative_email"}:
            outreach.append(
                [
                    row.id,
                    row.job_id,
                    row.job.company,
                    row.job.title,
                    (row.result or {}).get("recipient", ""),
                    row.subject,
                    row.body,
                    (row.result or {}).get("evidence_url", ""),
                    row.status,
                    "Yes" if row.sent_at else "No",
                ]
            )

    contacts = _init_sheet(
        workbook,
        "HR Contacts",
        ["Company", "Name", "Email", "Role", "Evidence URL", "Type", "Created", "Channel", "Rank",
         "Confidence", "Verified At"],
    )
    for row in session.scalars(select(Contact).order_by(Contact.company, Contact.rank)).all():
        contacts.append(
            [
                row.company,
                row.name,
                row.email,
                row.role,
                row.evidence_url,
                row.source_type,
                _date(row.created_at),
                row.channel_type,
                row.rank,
                row.confidence,
                _date(row.verified_at),
            ]
        )

    followups = _init_sheet(
        workbook,
        "Follow-ups",
        ["ID", "Application ID", "Due", "Draft", "Status", "Sent", "Sequence", "Subject", "Reason"],
    )
    for row in session.scalars(select(FollowUp).order_by(FollowUp.due_at)).all():
        followups.append(
            [
                row.id,
                row.application_id,
                _date(row.due_at),
                row.draft,
                row.status,
                _date(row.sent_at),
                row.sequence,
                row.subject,
                row.reason,
            ]
        )

    logs = _init_sheet(
        workbook,
        "Agent Logs",
        [
            "Task ID",
            "Correlation ID",
            "Job ID",
            "Agent",
            "Task Type",
            "Status",
            "Attempt",
            "Error",
            "Created",
            "Completed",
            "Output",
        ],
    )
    for row in session.scalars(
        select(AgentTask).order_by(AgentTask.created_at.desc()).limit(AGENT_LOG_LIMIT)
    ).all():
        logs.append(
            [
                row.task_id,
                row.correlation_id,
                row.job_id,
                row.agent_name,
                row.task_type,
                row.status,
                row.attempt,
                row.error,
                _date(row.created_at),
                _date(row.completed_at),
                _json(row.output_payload)[:2000],
            ]
        )
    for row in session.scalars(
        select(StatusTransition).order_by(StatusTransition.created_at.desc()).limit(AGENT_LOG_LIMIT)
    ).all():
        logs.append(
            [
                "",
                row.run_id,
                row.entity_id if row.entity_type == "job" else "",
                "PipelineStatus",
                f"{row.entity_type}_transition",
                row.to_status,
                "",
                f"{row.from_status} → {row.to_status}: {row.reason}"[:2000],
                _date(row.created_at),
                _date(row.created_at),
                _json({"actor": row.actor, "entity_type": row.entity_type, "entity_id": row.entity_id}),
            ]
        )
    for row in session.scalars(select(SourceRun).order_by(SourceRun.started_at.desc()).limit(500)).all():
        logs.append(
            [
                "",
                row.run_id,
                "",
                "SourceHealth",
                row.source,
                "ok" if row.ok else "failed",
                "",
                row.error,
                _date(row.started_at),
                _date(row.completed_at),
                _json({"discovered": row.discovered, "valid": row.valid, "filtered_irrelevant": row.filtered_irrelevant,
                       "duplicates": row.duplicates, "selected": row.selected, "rate_limited": row.rate_limited}),
            ]
        )
    for row in session.scalars(select(JobHistory).order_by(JobHistory.changed_at.desc())).all():
        logs.append(
            [
                "",
                row.run_id,
                row.job_id,
                "JobStatusHistory",
                "status_transition",
                row.to_status,
                "",
                f"{row.from_status} → {row.to_status}; {row.from_eligibility} → {row.to_eligibility}; score {row.from_score} → {row.to_score}",
                _date(row.changed_at),
                _date(row.changed_at),
                _json(row.snapshot),
            ]
        )

    for sheet in workbook.worksheets:
        if sheet.title != "Dashboard":
            _format_sheet(sheet)
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                if isinstance(cell.value, str) and cell.value.startswith(("https://", "http://")):
                    _set_hyperlink(cell, cell.value)
    all_jobs.conditional_formatting.add(
        f"K2:K{max(2, all_jobs.max_row)}",
        ColorScaleRule(
            start_type="num",
            start_value=0,
            start_color="F4B4B4",
            mid_type="num",
            mid_value=60,
            mid_color="FFF1B8",
            end_type="num",
            end_value=100,
            end_color="9BD6B3",
        ),
    )
    workbook._sheets.sort(key=lambda sheet: SHEETS.index(sheet.title))
    workbook.save(output)
    try:
        output.chmod(0o600)
    except OSError:
        pass
    return output
