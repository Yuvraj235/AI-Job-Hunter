import asyncio
import importlib.util
import plistlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy.orm import Session, sessionmaker

from job_hunter import api
from job_hunter.database import Base, build_engine
from job_hunter.models import AuditEvent
from job_hunter.permissions import OutboundAction, PermissionDenied

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_launchd_scheduler_plist_is_weekday_8_and_never_runs_files_in_documents():
    launch = _load("launch_agent", ROOT / "scripts" / "launch_agent.py")
    plist = launch.scheduler_plist(8, 30)
    plistlib.dumps(plist)
    assert plist["ProgramArguments"][0] == "/usr/bin/curl"
    assert all("Documents" not in str(arg) for arg in plist["ProgramArguments"])
    assert plist["ProgramArguments"][-1].endswith("/api/v1/scan/scheduled?min_interval_hours=6")
    # The credential is read by curl from an owner-only header file outside ~/Documents; the plist
    # (and therefore the process list) only names that file.
    header = plist["ProgramArguments"][plist["ProgramArguments"].index("-H") + 1]
    assert header == f"@{launch.AUTH_HEADER_PATH}" and "Application Support" in header
    assert "jht_" not in plistlib.dumps(plist).decode()
    assert [entry["Weekday"] for entry in plist["StartCalendarInterval"]] == [1, 2, 3, 4, 5]
    assert {entry["Hour"] for entry in plist["StartCalendarInterval"]} == {8}
    assert "Library/Logs" in plist["StandardOutPath"]


def test_scheduled_scan_skips_when_a_recent_scan_exists(monkeypatch):
    engine = build_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
    calls = []

    async def fake_run_scan(session, request):
        calls.append(request)
        raise RuntimeError("should not run")

    monkeypatch.setattr(api, "run_scan", fake_run_scan)
    with factory() as session:
        session.add(AuditEvent(event_type="scan_completed", created_at=datetime.now(UTC) - timedelta(hours=1)))
        session.commit()
        result = asyncio.run(api.scheduled_scan(session, min_interval_hours=6))
        assert result["skipped"] is True and calls == []
        status = api.scheduler_status(session)
        assert status["last_scan_at"] and status["overdue"] is False
    engine.dispose()


def test_form_assist_remote_guard_denies_on_any_error(monkeypatch):
    form_assist = _load("form_assist_cli", ROOT / "scripts" / "form_assist.py")
    guard = form_assist.RemotePermissionGuard("http://127.0.0.1:9", 1)

    def refuse(*_args, **_kwargs):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "post", refuse)
    decision = guard.check(OutboundAction.APPLICATION_SUBMIT)
    assert decision.allowed is False
    with pytest.raises(PermissionDenied):
        guard.require(OutboundAction.APPLICATION_SUBMIT)

    def allow(url, json=None, timeout=None, headers=None):
        assert json == {"action": "application_submit", "application_id": 1}
        return httpx.Response(200, json={"allowed": True, "reasons": []}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", allow)
    assert guard.require(OutboundAction.APPLICATION_SUBMIT).allowed
    flat = form_assist._flatten_answers(
        {"email": {"value": "a@b.c", "source": "cv"}, "salary_expectation": {"value": "", "source": "manual_required"}}
    )
    assert flat == {"email": "a@b.c"}


def test_launchd_scheduler_credential_is_scoped_owner_only_and_never_inline(tmp_path):
    launch = _load("launch_agent", ROOT / "scripts" / "launch_agent.py")
    with pytest.raises(SystemExit, match="pipeline"):
        launch.read_token(None, environ={})
    with pytest.raises(SystemExit):
        launch.read_token(None, environ={"JOB_HUNTER_API_TOKEN": "jhs_owner-session"})  # not a service token
    token_file = tmp_path / "token"
    token_file.write_text("jht_service-token\n")
    token_file.chmod(0o640)
    with pytest.raises(SystemExit, match="chmod 600"):
        launch.read_token(str(token_file))
    token_file.chmod(0o600)
    token = launch.read_token(str(token_file))
    header = launch.write_auth_header(token, tmp_path / "support" / "scheduler-auth.header")
    assert header.read_text() == "Authorization: Bearer jht_service-token\n"
    assert header.stat().st_mode & 0o777 == 0o600 and header.parent.stat().st_mode & 0o777 == 0o700
    plist = launch.scheduler_plist(8, 30, header_path=header)
    assert f"@{header}" in plist["ProgramArguments"] and token not in str(plist)
