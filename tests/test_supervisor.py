"""Supervisor: per-agent health, circuit breakers (stop only, never resume) and the daily digest."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from job_hunter import orchestrator
from job_hunter.config import Settings
from job_hunter.models import (
    AgentTask,
    Application,
    ApplicationAttempt,
    AppSetting,
    AuditEvent,
    InboxMessage,
    Job,
    SourceRun,
)
from job_hunter.schemas import ScanRequest
from job_hunter.supervisor import (
    agent_health,
    breakers,
    daily_digest,
    record_workflow_error,
    supervise,
    write_digest,
)
from job_hunter.verification.records import record_verification
from tests.test_orchestrator_pipeline import env  # noqa: F401 - pytest fixture

SETTINGS = Settings(_env_file=None)


async def _packet(session) -> Application:
    await orchestrator.run_scan(session, ScanRequest(sources=["jobicy"]))
    job = session.query(Job).filter_by(title="LLM Engineer").one()
    return session.query(Application).filter_by(job_id=job.id, channel="official_application_url").one()


def _attempt(session, packet, state: str, number: int) -> None:
    now = datetime.now(UTC)
    session.add(ApplicationAttempt(application_id=packet.id, job_id=packet.job_id, attempt=number, state=state,
                                   reservation_token=uuid.uuid4().hex, reserved_at=now, lease_expires_at=now,
                                   handed_off_at=now))
    session.commit()


def _stop_on(session) -> bool:
    setting = session.get(AppSetting, "emergency_stop")
    return bool(setting and (setting.value or {}).get("enabled"))


def _tripped(session) -> set[str]:
    return {item["name"] for item in breakers(session) if item["tripped"]}


@pytest.mark.asyncio
async def test_a_quiet_system_trips_nothing_and_reports_agent_health(env):  # noqa: F811
    session = env
    await _packet(session)
    health = agent_health(session)
    assert health["agents"] and all(entry["status"] in {"ok", "idle", "degraded", "failing"}
                                    for entry in health["agents"].values())
    assert _tripped(session) == set()
    result = supervise(session, settings=SETTINGS)
    assert result["tripped"] == [] and not result["emergency_stop_turned_on"] and not _stop_on(session)


@pytest.mark.asyncio
async def test_two_failed_attempts_in_a_row_turn_the_emergency_stop_on(env):  # noqa: F811
    session = env
    packet = await _packet(session)
    _attempt(session, packet, "not_submitted", 1)
    assert "failed_attempts_in_a_row" not in _tripped(session)
    _attempt(session, packet, "not_submitted", 2)
    result = supervise(session, settings=SETTINGS)
    assert "failed_attempts_in_a_row" in result["tripped"]
    assert result["emergency_stop_turned_on"] and _stop_on(session)
    again = supervise(session, settings=SETTINGS)  # already on: nothing to do, and never turned off
    assert not again["emergency_stop_turned_on"] and _stop_on(session)


@pytest.mark.asyncio
async def test_a_confirmation_the_system_has_no_record_of_trips(env):  # noqa: F811
    session = env
    packet = await _packet(session)
    session.add(InboxMessage(gmail_message_id="c1", kind="application_confirmation", company="Example AI",
                             company_key="example ai", application_id=packet.id, received_at=datetime.now(UTC)))
    session.commit()
    assert "confirmation_mismatch" in _tripped(session)
    _attempt(session, packet, "submitted", 1)  # the hand-off and the owner's confirmation exist
    assert "confirmation_mismatch" not in _tripped(session)


def _verdicts(session, mode: str, count: int) -> None:
    hold = {"x": {"status": "not_established", "reason": "quote gone", "evidence": {}, "live_only": False}}
    for index in range(count):
        record_verification(session, entity_type="application", entity_id=index + 1, action="assisted_submit",
                            content_sha256="c" * 64, mode=mode, checks=hold, started_at=datetime.now(UTC))
    session.commit()


def test_a_live_hold_spike_trips_but_a_shadow_one_is_only_an_anomaly(env):  # noqa: F811
    session = env
    _verdicts(session, "shadow", 6)
    spike = next(item for item in breakers(session) if item["name"] == "verifier_hold_spike")
    assert not spike["tripped"] and spike["anomaly"]
    _verdicts(session, "live", 5)
    assert "verifier_hold_spike" in _tripped(session)


def test_two_empty_scans_in_a_row_trip(env):  # noqa: F811
    session = env
    now = datetime.now(UTC)
    for offset, discovered in ((3, 12), (2, 0)):
        session.add(SourceRun(run_id=uuid.uuid4().hex, source="jobicy", discovered=discovered,
                              started_at=now - timedelta(hours=offset)))
    session.commit()
    assert "no_jobs_found" not in _tripped(session)
    session.add(SourceRun(run_id=uuid.uuid4().hex, source="jobicy", discovered=0, started_at=now))
    session.commit()
    assert "no_jobs_found" in _tripped(session)


@pytest.mark.asyncio
async def test_failing_agents_and_workflow_errors_appear_in_health_and_digest(env, tmp_path):  # noqa: F811
    session = env
    await _packet(session)
    session.add(AgentTask(task_id=uuid.uuid4().hex, correlation_id=uuid.uuid4().hex, agent_name="BrokenAgent",
                          task_type="x", status="failed", error="boom"))
    session.commit()
    record_workflow_error(session, {"workflow": "Daily discovery", "node": "Scan", "message": "timeout"})
    health = agent_health(session)
    assert health["agents"]["BrokenAgent"]["status"] == "failing" and health["workflow_errors_24h"] == 1
    digest = daily_digest(session, settings=SETTINGS)
    assert digest["jobs_found"] >= 1 and "BrokenAgent" in digest["failing_agents"]
    assert "# Job Hunter daily digest" in digest["markdown"] and "Agent failing or degraded: BrokenAgent" in \
        digest["markdown"]
    path = write_digest(digest, tmp_path / "reports")
    assert path.read_text().startswith("# Job Hunter daily digest") and oct(path.stat().st_mode & 0o777) == "0o600"
    assert session.query(AuditEvent).filter_by(event_type="workflow_error").count() == 1


def test_supervisor_routes_never_need_an_owner_scope_and_cannot_resume():
    from job_hunter.auth import OWNER_ONLY_SCOPES, ROUTE_POLICY

    for route in (("GET", "/api/v1/health/agents"), ("POST", "/api/v1/supervisor/run"),
                  ("POST", "/api/v1/supervisor/workflow-error"), ("POST", "/api/v1/digest/daily")):
        assert ROUTE_POLICY[route] not in OWNER_ONLY_SCOPES
    import inspect

    import job_hunter.supervisor as supervisor

    source = inspect.getsource(supervisor)
    assert "set_emergency_stop(session, True" in source and "set_emergency_stop(session, False" not in source
