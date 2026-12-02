import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session, sessionmaker

from job_hunter import api
from job_hunter.config import Settings
from job_hunter.database import Base, build_engine
from job_hunter.models import Application, AppSetting, AuditEvent, CandidateProfile, Job


def _session_factory():
    engine = build_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, class_=Session, expire_on_commit=False)


def test_gmail_copy_requires_per_draft_review():
    engine, session_factory = _session_factory()
    with session_factory() as session:
        job = Job(
            fingerprint="gmail-review-gate",
            source="hackernews",
            title="AI Engineer",
            company="Example AI",
        )
        session.add(job)
        session.flush()
        application = Application(
            job_id=job.id,
            channel="local_email_draft",
            status="draft_only",
            subject="Intro",
            body="Hello",
            result={"recipient": "jobs@example.com", "evidence_url": "https://example.com/careers"},
        )
        session.add(application)
        session.commit()

        with pytest.raises(HTTPException) as error:
            api.create_application_gmail_draft(application.id, session)

        assert error.value.status_code == 409
        assert session.query(AuditEvent).count() == 0
    engine.dispose()


def test_reviewed_gmail_draft_attaches_private_resume_and_is_audited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    engine, session_factory = _session_factory()
    resume_dir = tmp_path / "resumes"
    resume_dir.mkdir()
    resume_path = resume_dir / "source.pdf"
    resume_path.write_bytes(b"%PDF-private-resume")
    settings = Settings(_env_file=None, private_data_dir=tmp_path)
    observed: dict = {}

    class FakeGmailDraftClient:
        def __init__(self, _settings):
            observed["call_count"] = observed.get("call_count", 0)

        def create_draft(self, recipient, subject, body, attachment_path):
            observed["call_count"] += 1
            observed.update(
                recipient=recipient,
                subject=subject,
                body=body,
                attachment=attachment_path.read_bytes(),
            )
            return "gmail-draft-abc"

        def get_draft_message(self, draft_id):
            assert draft_id == "gmail-draft-abc"
            return {
                "recipients": ["jobs@example.com"],
                "cc": [],
                "bcc": [],
                "to_header": ["jobs@example.com"],
                "cc_headers": [],
                "bcc_headers": [],
                "subject": "Role-specific introduction",
                "body": "Hello recruiting team\n",
                "attachments": [
                    {
                        "filename": "source.pdf",
                        "sha256": hashlib.sha256(b"%PDF-private-resume").hexdigest(),
                    }
                ],
                "unexpected_mime_parts": [],
            }

    monkeypatch.setattr(api, "get_settings", lambda: settings)
    monkeypatch.setattr(api, "GmailDraftClient", FakeGmailDraftClient)
    with session_factory() as session:
        job = Job(
            fingerprint="gmail-reviewed-draft",
            source="hackernews",
            title="AI Engineer",
            company="Example AI",
        )
        session.add(job)
        session.flush()
        session.add(
            CandidateProfile(
                id=1,
                full_name="Candidate",
                resume_hash="resume-hash",
                resume_path="resumes/source.pdf",
            )
        )
        application = Application(
            job_id=job.id,
            channel="local_email_draft",
            status="draft_only",
            subject="Role-specific introduction",
            body="Hello recruiting team",
            result={
                "recipient": "jobs@example.com",
                "evidence_url": "https://example.com/careers",
            },
        )
        session.add(application)
        session.commit()

        review = api.review_application(
            application.id,
            api.ApplicationReviewRequest(decision="reviewed"),
            session,
        )
        assert review["human_review"]["content_sha256"]

        result = api.create_application_gmail_draft(application.id, session)

        session.refresh(application)
        audits = session.query(AuditEvent).order_by(AuditEvent.id).all()
        assert result == {
            "id": application.id,
            "gmail_draft_id": "gmail-draft-abc",
            "created": True,
            "sent": False,
        }
        assert observed == {
            "recipient": "jobs@example.com",
            "subject": "Role-specific introduction",
            "body": "Hello recruiting team",
            "attachment": b"%PDF-private-resume",
            "call_count": 1,
        }
        assert application.result["gmail_draft_id"] == "gmail-draft-abc"
        assert [audit.event_type for audit in audits] == [
            "application_packet_reviewed",
            "gmail_draft_created",
        ]
        assert audits[-1].details["sent"] is False

        repeated_result = api.create_application_gmail_draft(application.id, session)
        assert repeated_result["created"] is False
        assert observed["call_count"] == 1
        assert session.query(AuditEvent).count() == 2
    engine.dispose()


def test_gmail_draft_review_is_invalidated_when_attachment_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    engine, session_factory = _session_factory()
    resume_dir = tmp_path / "resumes"
    resume_dir.mkdir()
    resume_path = resume_dir / "source.pdf"
    resume_path.write_bytes(b"reviewed resume")
    settings = Settings(_env_file=None, private_data_dir=tmp_path)
    calls = []

    class FakeGmailDraftClient:
        def __init__(self, _settings):
            pass

        def create_draft(self, *args, **kwargs):
            calls.append((args, kwargs))
            return "should-not-be-created"

    monkeypatch.setattr(api, "get_settings", lambda: settings)
    monkeypatch.setattr(api, "GmailDraftClient", FakeGmailDraftClient)
    with session_factory() as session:
        job = Job(fingerprint="gmail-changed-resume", source="hackernews", title="AI Engineer", company="Example AI")
        session.add(job)
        session.flush()
        session.add(CandidateProfile(id=1, full_name="Candidate", resume_hash="h", resume_path="resumes/source.pdf"))
        application = Application(
            job_id=job.id,
            channel="local_email_draft",
            status="draft_only",
            subject="Intro",
            body="Hello",
            recipient="jobs@example.com",
            result={"evidence_url": "https://example.com/careers"},
        )
        session.add(application)
        session.commit()
        api.review_application(application.id, api.ApplicationReviewRequest(decision="reviewed"), session)
        resume_path.write_bytes(b"changed after review")

        with pytest.raises(HTTPException) as error:
            api.create_application_gmail_draft(application.id, session)

        assert error.value.status_code == 409
        assert calls == []
    engine.dispose()


def test_gmail_oauth_callback_requires_one_time_cookie_bound_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    engine, session_factory = _session_factory()
    settings = Settings(
        _env_file=None,
        private_data_dir=tmp_path,
        google_oauth_client_id="client-id",
        google_oauth_client_secret="client-secret",
    )
    state = "opaque-random-state"
    state_hash = hashlib.sha256(state.encode()).hexdigest()
    received: list[str] = []

    class FakeGmailDraftClient:
        def __init__(self, _settings):
            pass

        def exchange_code(self, code):
            received.append(code)

    monkeypatch.setattr(api, "get_settings", lambda: settings)
    monkeypatch.setattr(api, "GmailDraftClient", FakeGmailDraftClient)
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/gmail/callback",
        "query_string": b"",
        "headers": [(b"cookie", f"gmail_oauth_state={state_hash}".encode())],
    }
    from starlette.requests import Request

    with session_factory() as session:
        session.add(
            AppSetting(
                key="gmail_oauth_state",
                value={
                    "sha256": state_hash,
                    "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
                },
            )
        )
        session.commit()

        response = api.gmail_callback(
            Request(scope), session, code="authorization-code", state=state
        )

        assert response.status_code == 307
        assert response.headers["location"] == "http://localhost:8501/?gmail=connected"
        assert received == ["authorization-code"]
        assert session.get(AppSetting, "gmail_oauth_state") is None
        with pytest.raises(HTTPException) as error:
            api.gmail_callback(Request(scope), session, code="authorization-code", state=state)
        assert error.value.status_code == 400
        assert received == ["authorization-code"]
    engine.dispose()
