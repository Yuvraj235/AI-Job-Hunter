"""API tests for approvals, guarded submission/sending, downloads, outcomes and reporting."""

import base64
import hashlib
import json
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session, sessionmaker

from job_hunter import api
from job_hunter.config import Settings
from job_hunter.database import Base, build_engine
from job_hunter.email_dispatch import HandoffTicket
from job_hunter.employer_identity import confirm_employer_board, confirm_employer_domain
from job_hunter.gmail import (
    GMAIL_COMPOSE_SCOPE,
    GMAIL_READONLY_SCOPE,
    GmailDraftClient,
    GmailIntegrationError,
)
from job_hunter.models import Application, Approval, Job, SourceRun, TailoredCV
from job_hunter.schemas import ApprovalRequest, PipelineStatusUpdate

# These tests exercise the send and hand-off machinery; the verifier gate is tested in test_verifier.py.
pytestmark = pytest.mark.usefixtures("verifier_passes")


@pytest.fixture()
def db(tmp_path: Path, monkeypatch):
    engine = build_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
    settings = Settings(_env_file=None, private_data_dir=tmp_path)
    monkeypatch.setattr(api, "get_settings", lambda: settings)
    with factory() as session:
        job = Job(fingerprint="api", source="greenhouse", title="AI Engineer", company="Example AI",
                  eligibility_status="ELIGIBLE_CONFIRMED", score=88, pipeline_status="AWAITING_APPROVAL",
                  application_url="https://boards.greenhouse.io/exampleai/jobs/1")
        session.add(job)
        session.flush()
        cv_dir = tmp_path / "tailored_cvs" / f"job_{job.id}"
        cv_dir.mkdir(parents=True)
        (cv_dir / "cv.pdf").write_bytes(b"%PDF-tailored")
        tailored = TailoredCV(job_id=job.id, content_sha256="x", pdf_path=f"tailored_cvs/job_{job.id}/cv.pdf")
        session.add(tailored)
        session.flush()
        packet = Application(job_id=job.id, channel="official_application_url", status="AWAITING_APPROVAL",
                             application_url=job.application_url, cover_letter="Dear team", tailored_cv_id=tailored.id)
        email = Application(job_id=job.id, channel="local_email_draft", status="AWAITING_APPROVAL",
                            subject="Hello", body="Body", recipient="careers@example.ai",
                            result={"recipient": "careers@example.ai", "evidence_url": "https://example.ai/careers"})
        session.add_all([packet, email])
        # The user confirmed Example AI's domain, so careers@example.ai is the verified employer's,
        # and its Greenhouse board, which the official packet's URL is on (identity is re-read live
        # at approval).
        confirm_employer_domain(session, "Example AI", "https://example.ai")
        confirm_employer_board(session, "Example AI", "https://boards.greenhouse.io/exampleai")
        session.commit()
        yield session, settings, job, packet, email
    engine.dispose()


def test_application_detail_and_tailored_cv_download(db):
    session, _settings, job, packet, _email = db
    detail = api.get_application(packet.id, session)
    assert detail["tailored_cv"]["pdf_path"].endswith("cv.pdf")
    assert detail["tailored_cv"]["attachment_sha256"]
    assert detail["tailored_cv"]["attachment_format"] == "pdf"
    assert detail["permission"]["allowed"] is False
    response = api.download_tailored_cv(packet.id, session, format="pdf")
    assert Path(response.path).read_bytes() == b"%PDF-tailored"
    with pytest.raises(HTTPException):
        api.download_tailored_cv(packet.id, session, format="docx")


def test_job_list_exposes_adzuna_attribution_link(db):
    session, _settings, job, _packet, _email = db
    job.source = "adzuna"
    job.source_url = "https://www.adzuna.com/jobs/land/ad/9001"
    job.metadata_json = {"attribution": "Jobs by Adzuna", "attribution_url": job.source_url}
    session.commit()

    rows = api.list_jobs(
        session,
        status=None,
        eligibility=None,
        source="adzuna",
        country=None,
        title=None,
        company=None,
        remote_type=None,
        pipeline_status=None,
        seniority=None,
        max_years_required=None,
        company_stage=None,
        startup_only=False,
        relevant_only=False,
        company_min_size=None,
        company_max_size=None,
        min_score=0,
        limit=100,
    )

    assert len(rows) == 1
    assert rows[0].source_attribution_url == job.source_url


def test_approval_is_invalidated_when_the_tailored_attachment_changes(db):
    session, settings, _job, packet, _email = db
    api.approve_application(packet.id, ApprovalRequest(action="application_submit"), session)
    approval = session.query(Approval).filter_by(entity_id=str(packet.id)).one()
    old_hash = approval.content_sha256
    cv_path = settings.private_data_dir / "tailored_cvs" / f"job_{packet.job_id}" / "cv.pdf"
    cv_path.write_bytes(b"changed tailored CV")

    detail = api.get_application(packet.id, session)
    assert detail["content_sha256"] != old_hash
    assert detail["approvals"][0]["content_matches"] is False


def test_candidate_snapshot_is_part_of_the_approved_application_hash(db):
    session, _settings, _job, _packet, email = db
    email.result = {
        **email.result,
        "candidate_snapshot": {
            "full_name": "Approved Candidate",
            "email": "candidate@example.test",
            "phone": "+91 99999 00000",
            "location": "Noida, India",
            "links": {"github": "https://github.com/candidate"},
        },
    }
    session.commit()
    api.approve_application(email.id, ApprovalRequest(action="email_send"), session)
    original = api.get_application(email.id, session)["content_sha256"]

    email.result = {
        **email.result,
        "candidate_snapshot": {
            **email.result["candidate_snapshot"],
            "email": "changed@example.test",
        },
    }
    session.commit()
    changed = api.get_application(email.id, session)

    assert changed["content_sha256"] != original
    assert changed["approvals"][0]["content_matches"] is False


def test_approval_records_decision_but_submission_stays_blocked(db):
    session, _settings, _job, packet, _email = db
    result = api.approve_application(packet.id, ApprovalRequest(action="application_submit"), session)
    assert result["status"] == "APPROVED"
    assert result["permission_now"]["allowed"] is False  # DRY_RUN / AUTO_SUBMIT still off
    assert any("DRY_RUN" in reason for reason in result["permission_now"]["reasons"])
    # The form assistant can never record a submission (only the owner, through the attempt ledger).
    with pytest.raises(HTTPException) as error:
        api.record_form_result(packet.id, session, {"status": "submitted_confirmed", "submitted": True})
    assert error.value.status_code == 409
    session.refresh(packet)
    assert packet.submitted_at is None and packet.status == "APPROVED"


def test_manual_action_result_and_user_reported_submission(db):
    session, _settings, job, packet, _email = db
    api.approve_application(packet.id, ApprovalRequest(action="application_submit"), session)
    result = api.record_form_result(packet.id, session, {
        "status": "manual_action_required", "captcha_detected": True,
        "manual_completion_url": "https://boards.greenhouse.io/exampleai/jobs/1",
    })
    assert result["status"] == "MANUAL_ACTION_REQUIRED"
    assert "Finish the form manually" in result["next_action"]
    outcome = api.update_job_outcome(job.id, PipelineStatusUpdate(status="SUBMITTED", note="Applied myself"), session)
    assert outcome["pipeline_status"] == "SUBMITTED"
    session.refresh(packet)
    assert packet.submitted_at is not None
    with pytest.raises(HTTPException) as error:  # duplicate submission prevention
        api.update_job_outcome(job.id, PipelineStatusUpdate(status="SUBMITTED"), session)
    assert error.value.status_code == 409
    assert api.update_job_outcome(job.id, PipelineStatusUpdate(status="INTERVIEW"), session)["pipeline_status"] == "INTERVIEW"


def test_email_send_is_blocked_by_default_and_never_calls_gmail(db, monkeypatch):
    session, _settings, _job, _packet, email = db
    email.gmail_draft_id = "draft-1"
    session.commit()
    api.approve_application(email.id, ApprovalRequest(action="email_send"), session)

    class ExplodingClient:
        def __init__(self, _settings):
            raise AssertionError("Gmail must not be contacted while sending is blocked")

    monkeypatch.setattr(api, "GmailDraftClient", ExplodingClient)
    with pytest.raises(HTTPException) as error:
        api.send_application_email(email.id, session)
    assert error.value.status_code == 403
    assert any("EMAIL_SEND_ENABLED" in reason for reason in error.value.detail["blocked"])
    session.refresh(email)
    assert email.sent_at is None


def _draft(body: str = "Body\n", message_id: str = "message-1") -> dict:
    return {
        "message_id": message_id,
        "recipients": ["careers@example.ai"],
        "cc": [],
        "bcc": [],
        "to_header": ["careers@example.ai"],
        "cc_headers": [],
        "bcc_headers": [],
        "subject": "Hello",
        "body": body,
        "attachments": [],
        "unexpected_mime_parts": [],
    }


def test_email_send_succeeds_only_when_everything_is_enabled_and_gmail_confirms(db, monkeypatch, tmp_path):
    session, _settings, _job, _packet, email = db
    open_settings = Settings(_env_file=None, private_data_dir=tmp_path, dry_run=False, email_send_enabled=True)
    monkeypatch.setattr(api, "get_settings", lambda: open_settings)
    email.gmail_draft_id = "draft-1"
    session.commit()
    api.approve_application(email.id, ApprovalRequest(action="email_send"), session)
    sent: list[bytes] = []

    class FakeClient:
        def __init__(self, _settings):
            pass

        def access_token(self):
            return "token"

        def get_draft_message(self, draft_id):
            assert draft_id == "draft-1"
            return _draft()

        def send_raw_message(self, raw, *, ticket, access_token):
            # Only the hand-off's active ticket for exactly these bytes authorises a send.
            assert isinstance(ticket, HandoffTicket) and ticket.active
            assert hashlib.sha256(raw).hexdigest() == ticket.raw_sha256 and access_token == "token"
            sent.append(raw)
            return {"message_id": "m-1", "thread_id": "t-1"}

        def delete_draft(self, draft_id):
            return True

    monkeypatch.setattr(api, "GmailDraftClient", FakeClient)
    result = api.send_application_email(email.id, session)
    assert result["sent"] is True and result["gmail_message_id"] == "m-1"
    assert result["rfc822_sha256"] == hashlib.sha256(sent[0]).hexdigest()
    assert result["preview_draft"] == "deleted"
    assert len(sent) == 1 and b"To: careers@example.ai" in sent[0] and b"Subject: Hello" in sent[0]
    session.refresh(email)
    assert email.status == "SENT" and email.gmail_thread_id == "t-1"

    # Editing the email after approval invalidates the approval.
    other = Application(job_id=email.job_id, channel="speculative_email", status="AWAITING_APPROVAL",
                        subject="S", body="B", recipient="careers@example.ai", gmail_draft_id="d2")
    session.add(other)
    session.commit()
    api.approve_application(other.id, ApprovalRequest(action="email_send"), session)
    other.body = "Changed after approval"
    session.commit()
    with pytest.raises(HTTPException) as error:
        api.send_application_email(other.id, session)
    assert error.value.status_code == 403
    assert len(sent) == 1


def test_email_send_refuses_a_changed_remote_gmail_draft(db, monkeypatch, tmp_path):
    session, _settings, _job, _packet, email = db
    open_settings = Settings(_env_file=None, private_data_dir=tmp_path, dry_run=False, email_send_enabled=True)
    monkeypatch.setattr(api, "get_settings", lambda: open_settings)
    email.gmail_draft_id = "draft-edited"
    session.commit()
    api.approve_application(email.id, ApprovalRequest(action="email_send"), session)
    calls = []

    class FakeClient:
        def __init__(self, _settings):
            pass

        def access_token(self):
            return "token"

        def get_draft_message(self, draft_id):
            calls.append(("get", draft_id))
            return _draft("Changed after review\n", "message-edited")

        def send_raw_message(self, raw, *, ticket, access_token):
            calls.append(("send", raw))
            raise AssertionError("Nothing may be sent when the preview draft changed")

    monkeypatch.setattr(api, "GmailDraftClient", FakeClient)
    with pytest.raises(HTTPException) as error:
        api.send_application_email(email.id, session)

    assert error.value.status_code == 409
    assert calls == [("get", "draft-edited")]
    session.refresh(email)
    assert email.sent_at is None and email.status == "APPROVED"


def test_real_gmail_client_sends_exact_bytes_once_and_needs_the_sent_label(db, monkeypatch, tmp_path):
    session, _settings, _job, _packet, email = db
    open_settings = Settings(_env_file=None, private_data_dir=tmp_path, dry_run=False, email_send_enabled=True,
                             google_oauth_client_id="c", google_oauth_client_secret="s")
    monkeypatch.setattr(api, "get_settings", lambda: open_settings)
    email.gmail_draft_id = "d"
    session.commit()
    api.approve_application(email.id, ApprovalRequest(action="email_send"), session)
    calls: list[tuple[str, str]] = []
    raws: list[bytes] = []
    labels = {"value": ["SENT"]}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/messages/send"):
            raw = json.loads(request.content)["raw"]
            raws.append(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
            return httpx.Response(200, json={"id": "m", "threadId": "t", "labelIds": labels["value"]})
        if request.url.path.endswith("/drafts/send"):
            raise AssertionError("The mutable Gmail draft is never sent")
        return httpx.Response(200, json={"access_token": "a", "expires_in": 3600})

    class Client(GmailDraftClient):
        def __init__(self, settings):
            super().__init__(settings, client=httpx.Client(transport=httpx.MockTransport(handler)))
            self._save_token({"refresh_token": "r", "scope": GMAIL_COMPOSE_SCOPE, "access_token": "a",
                              "expires_at": 9999999999})

        def get_draft_message(self, draft_id):
            return _draft()

    monkeypatch.setattr(api, "GmailDraftClient", Client)
    result = api.send_application_email(email.id, session)
    assert result["sent"] is True and result["gmail_message_id"] == "m"
    assert sum(path.endswith("/messages/send") for _method, path in calls) == 1
    assert hashlib.sha256(raws[0]).hexdigest() == result["rfc822_sha256"]
    # A second request reports the existing send; it never sends again.
    assert api.send_application_email(email.id, session)["already_sent"] is True
    assert sum(path.endswith("/messages/send") for _method, path in calls) == 1

    # Gmail answering without the SENT label is an unknown outcome, never "sent", never retried.
    other = Application(job_id=email.job_id, channel="speculative_email", status="AWAITING_APPROVAL",
                        subject="Hello", body="Body", recipient="careers@example.ai", gmail_draft_id="d2")
    session.add(other)
    session.commit()
    api.approve_application(other.id, ApprovalRequest(action="email_send"), session)
    labels["value"] = ["DRAFT"]
    with pytest.raises(HTTPException) as error:
        api.send_application_email(other.id, session)
    assert error.value.status_code == 502 and error.value.detail["sent"] == "unknown"
    session.refresh(other)
    assert other.status == "SEND_UNCERTAIN" and other.sent_at is None
    assert sum(path.endswith("/messages/send") for _method, path in calls) == 2


def test_reply_detection_requires_readonly_scope(tmp_path):
    settings = Settings(_env_file=None, private_data_dir=tmp_path, google_oauth_client_id="c",
                        google_oauth_client_secret="s", gmail_reply_tracking_enabled=True)
    client = GmailDraftClient(settings)
    from urllib.parse import parse_qs, urlparse

    scopes = parse_qs(urlparse(client.authorization_url("state")).query)["scope"][0].split()
    assert scopes == [GMAIL_COMPOSE_SCOPE, GMAIL_READONLY_SCOPE]
    client._save_token({"refresh_token": "r", "scope": GMAIL_COMPOSE_SCOPE, "access_token": "a",
                        "expires_at": 9999999999})
    with pytest.raises(GmailIntegrationError):
        client.thread_reply("t")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": "me@example.com"})
        return httpx.Response(200, json={"messages": [
            {"id": "1", "labelIds": ["SENT"], "payload": {"headers": [{"name": "From", "value": "Me <me@example.com>"}]}},
            {"id": "2", "labelIds": ["INBOX"], "payload": {"headers": [{"name": "From", "value": "Recruiter <hr@example.ai>"}]}},
        ]})

    client.client = httpx.Client(transport=httpx.MockTransport(handler))
    client._save_token({"refresh_token": "r", "scope": f"{GMAIL_COMPOSE_SCOPE} {GMAIL_READONLY_SCOPE}",
                        "access_token": "a", "expires_at": 9999999999})
    reply = client.thread_reply("t")
    assert reply and reply["message_id"] == "2" and "hr@example.ai" in reply["from"]


def test_stats_permissions_sources_and_scheduler_endpoints(db):
    session, _settings, _job, _packet, _email = db
    session.add(SourceRun(run_id="r1", source="himalayas", ok=True, discovered=10, valid=8, selected=5))
    session.add(SourceRun(run_id="r2", source="himalayas", ok=False, error="HTTP 503"))
    session.commit()
    stats = api.stats(session)
    for key in ("eligible_confirmed", "eligible_contractor", "eligible_eor", "ineligible", "unknown_eligibility",
                "average_match_score", "strong_matches", "cvs_tailored", "applications_awaiting_approval",
                "emails_drafted", "emails_sent", "replies_received", "interviews", "offers", "daily_quota",
                "failed_workflows", "agent_health", "source_health_history", "scheduler"):
        assert key in stats, key
    assert stats["cvs_tailored"] == 1 and stats["applications_awaiting_approval"] == 2
    health = api.sources_health(session)
    himalayas = next(row for row in health["sources"] if row["source"] == "himalayas")
    assert himalayas["reliability"] == 0.5 and himalayas["last_failure_at"]
    assert "wellfound" in health["not_implemented"]
    permissions = api.permissions(session)
    assert permissions["dry_run"] is True
    assert permissions["actions"]["application_submit"]["allowed"] is False
    assert permissions["actions"]["research"]["allowed"] is True
    scheduler = api.scheduler(session)
    assert "next_run" in scheduler and scheduler["last_scan_at"] is None
    assert json.dumps(stats, default=str)


@pytest.mark.asyncio
async def test_official_url_endpoint_rejects_aggregators_and_blocked_platforms(db, monkeypatch):
    session, _settings, job, _packet, _email = db
    for bad in ("http://example.ai/apply", "https://himalayas.app/companies/x/jobs/y",
                "https://www.linkedin.com/jobs/view/1", "https://in.indeed.com/viewjob?jk=1"):
        with pytest.raises(HTTPException) as error:
            await api.set_official_application_url(job.id, session, {"url": bad})
        assert error.value.status_code == 422
    calls = []

    class FakeOrchestrator:
        def __init__(self, _session):
            pass

        async def process_job(self, job, _run):
            calls.append(job.application_url)

    monkeypatch.setattr(api, "PersistentOrchestrator", FakeOrchestrator)
    result = await api.set_official_application_url(job.id, session, {"url": "https://jobs.ashbyhq.com/exampleai/123"})
    assert result["application_url"] == "https://jobs.ashbyhq.com/exampleai/123"
    assert calls == ["https://jobs.ashbyhq.com/exampleai/123"]


@pytest.mark.asyncio
async def test_official_url_confirmed_open_only_with_explicit_user_flag(db, monkeypatch):
    session, _settings, job, _packet, _email = db

    class FakeOrchestrator:
        def __init__(self, _session):
            pass

        async def process_job(self, job, _run):
            return None

    monkeypatch.setattr(api, "PersistentOrchestrator", FakeOrchestrator)
    job.official_vacancy_status = "unknown"
    session.commit()
    await api.set_official_application_url(job.id, session, {"url": "https://careers.example.ai/jobs/1"})
    assert job.official_vacancy_status == "unknown"  # pasting a URL is not an OPEN verification
    await api.set_official_application_url(
        job.id, session, {"url": "https://careers.example.ai/jobs/1", "confirmed_open": True}
    )
    assert job.official_vacancy_status == "open" and job.official_verified_at is not None
    assert job.official_vacancy_url == "https://careers.example.ai/jobs/1"
    assert job.metadata_json["official_vacancy_check"]["verified_by"] == "local_user"
