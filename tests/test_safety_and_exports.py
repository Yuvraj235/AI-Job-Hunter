from pathlib import Path

from sqlalchemy.orm import Session, sessionmaker

from job_hunter.agents.application import ApplicationAgent
from job_hunter.agents.company_research import _safe_official_url
from job_hunter.database import Base, build_engine
from job_hunter.models import Job, JobHistory
from job_hunter.schemas import AgentTaskMessage, TaskStatus
from job_hunter.workbook import SHEETS, export_workbook


def test_company_site_url_rejects_local_and_nonstandard_addresses():
    assert _safe_official_url("http://127.0.0.1/") is None
    assert _safe_official_url("http://192.168.1.1/") is None
    assert _safe_official_url("http://localhost:8000/") is None
    assert _safe_official_url("https://8.8.8.8/") is not None


def test_application_agent_never_submits():
    import asyncio

    from tests.p0_fixtures import ready_job, verified_profile

    message = AgentTaskMessage(
        target_agent="ApplicationAgent",
        task_type="prepare_application_packet",
        payload={
            "job": ready_job(score=99),
            "profile": verified_profile(),
            "controls": {"auto_submit_enabled": True, "dry_run": False},
        },
    )
    result = asyncio.run(ApplicationAgent().execute(message))
    assert result.status == TaskStatus.COMPLETED
    assert result.data["ready"] is True
    assert result.data["submission_attempted"] is False
    assert result.data["requires_human_review"] is True
    # A minimal job with only a high score is blocked, and nothing is submitted either way.
    blocked = asyncio.run(ApplicationAgent().execute(AgentTaskMessage(
        target_agent="ApplicationAgent",
        task_type="prepare_application_packet",
        payload={
            "job": {
                "eligibility_status": "CONFIRMED_REMOTE_INDIA",
                "quality_status": "pass",
                "score": 99,
                "application_url": "https://careers.example/jobs/1",
            },
            "controls": {"auto_submit_enabled": True, "dry_run": False},
        },
    )))
    assert blocked.data["ready"] is False and blocked.data["submission_attempted"] is False


def test_workbook_exports_all_eleven_sheets_to_private_path(tmp_path: Path):
    engine = build_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
    output = tmp_path / "report.xlsx"
    with session_factory() as session:
        job = Job(
            fingerprint="test-fingerprint",
            source="jobicy",
            title="AI Engineer",
            company="Example AI",
        )
        session.add(job)
        session.flush()
        session.add(
            JobHistory(
                job_id=job.id,
                run_id="test-run",
                from_status="new",
                to_status="needs_review",
                from_eligibility="",
                to_eligibility="UNKNOWN_REQUIRES_INVESTIGATION",
                from_score=0,
                to_score=42,
                snapshot={"company": "Example AI"},
            )
        )
        session.commit()
        export_workbook(session, output)
    from openpyxl import load_workbook

    workbook = load_workbook(output, read_only=True)
    assert workbook.sheetnames == SHEETS
    assert workbook["Agent Logs"].cell(row=2, column=4).value == "JobStatusHistory"
    workbook.close()
    engine.dispose()
