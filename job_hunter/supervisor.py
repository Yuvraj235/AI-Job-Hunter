"""Supervisor (agent 6): per-agent health, circuit breakers and the daily digest.

The supervisor can only make the system safer: a tripped breaker turns the emergency stop ON
(``email_dispatch.set_emergency_stop``); lifting it stays the owner's decision
(``safety:resume``). It reads the database; it never sends, submits or changes a packet itself.

Breakers (the approved plan):
- two failed or uncertain application attempts in a row;
- a confirmation mismatch: the employer confirms an application the system has no record of
  being handed off or submitted (state drift, so a duplicate could follow);
- a verifier hold spike on live verifications (anomaly only in shadow mode);
- discovery found no jobs in two consecutive scans.
"""

from __future__ import annotations

import os
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from job_hunter.config import Settings, get_settings
from job_hunter.employer_identity import company_key
from job_hunter.models import (
    AgentTask,
    Application,
    ApplicationAttempt,
    AppSetting,
    AuditEvent,
    InboxMessage,
    Job,
    SourceRun,
    VerificationRecord,
)

WINDOW = timedelta(hours=24)
HOLD_SPIKE_MIN = 5
HOLD_SPIKE_RATE = 0.8
FAILED_ATTEMPT_STATES = ("not_submitted", "uncertain")
REACHED_ATTEMPT_STATES = ("handed_off", "awaiting_owner_confirmation", "uncertain", "submitted")


def _aware(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


def _naive(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None)


def emergency_stop_on(session: Session, settings: Settings) -> bool:
    setting = session.get(AppSetting, "emergency_stop")
    return bool(settings.emergency_stop or (setting and (setting.value or {}).get("enabled")))


# ------------------------------------------------------------------------------ health
def agent_health(session: Session, *, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    since = _naive(now - WINDOW)
    agents: dict[str, dict[str, Any]] = {}
    rows = session.execute(select(AgentTask.agent_name, AgentTask.status, func.count(AgentTask.id),
                                  func.max(AgentTask.created_at))
                           .where(AgentTask.created_at >= since).group_by(AgentTask.agent_name, AgentTask.status))
    for name, status, count, last in rows:
        entry = agents.setdefault(name, {"runs_24h": 0, "by_status": {}, "last_run": None})
        entry["runs_24h"] += count
        entry["by_status"][status] = count
        if entry["last_run"] is None or str(last) > entry["last_run"]:
            entry["last_run"] = str(last)
    for name, last in session.execute(select(AgentTask.agent_name, func.max(AgentTask.created_at))
                                      .group_by(AgentTask.agent_name)):
        agents.setdefault(name, {"runs_24h": 0, "by_status": {}, "last_run": str(last)})
    for name, entry in agents.items():
        failed = sum(count for status, count in entry["by_status"].items() if status in {"failed", "error"})
        entry["failed_24h"] = failed
        entry["status"] = ("idle" if not entry["runs_24h"] else
                           "failing" if failed and failed == entry["runs_24h"] else
                           "degraded" if failed else "ok")
        last_error = session.scalar(select(AgentTask.error).where(
            AgentTask.agent_name == name, AgentTask.status.in_(("failed", "error")), AgentTask.created_at >= since,
        ).order_by(AgentTask.id.desc()).limit(1))
        if last_error:
            entry["last_error"] = str(last_error)[:300]

    sources = session.execute(select(SourceRun.source, SourceRun.ok, SourceRun.error, SourceRun.discovered)
                              .where(SourceRun.started_at >= since)).all()
    failing_sources = sorted({row.source for row in sources if not row.ok})
    verdicts = Counter(session.scalars(select(VerificationRecord.verdict)
                                       .where(VerificationRecord.completed_at >= since)))
    last_inbox = session.scalar(select(func.max(AuditEvent.created_at)).where(AuditEvent.event_type == "inbox_synced"))
    uncertain = session.scalar(select(func.count(ApplicationAttempt.id))
                               .where(ApplicationAttempt.state == "uncertain")) or 0
    send_uncertain = session.scalar(select(func.count(Application.id))
                                    .where(Application.status == "SEND_UNCERTAIN")) or 0
    workflow_errors = session.scalar(select(func.count(AuditEvent.id)).where(
        AuditEvent.event_type == "workflow_error", AuditEvent.created_at >= since)) or 0
    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "agents": dict(sorted(agents.items())),
        "discovery": {"source_runs_24h": len(sources), "failing_sources": failing_sources,
                      "discovered_24h": sum(int(row.discovered or 0) for row in sources)},
        "verifier": {"verdicts_24h": dict(verdicts)},
        "inbox": {"last_sync": str(last_inbox) if last_inbox else None},
        "outbound": {"uncertain_attempts": uncertain, "send_uncertain_packets": send_uncertain},
        "workflow_errors_24h": workflow_errors,
    }


# ----------------------------------------------------------------------------- breakers
def _scan_totals(session: Session, limit: int = 2) -> list[int]:
    """Jobs discovered per scan (``run_id``), most recent first."""
    rows = session.execute(select(SourceRun.run_id, func.sum(SourceRun.discovered), func.max(SourceRun.started_at))
                           .group_by(SourceRun.run_id).order_by(func.max(SourceRun.started_at).desc()).limit(limit))
    return [int(total or 0) for _run, total, _at in rows]


def breakers(session: Session, *, now: datetime | None = None) -> list[dict[str, Any]]:
    now = now or datetime.now(UTC)
    since = _naive(now - WINDOW)
    found: list[dict[str, Any]] = []

    finished = session.scalars(select(ApplicationAttempt).where(
        ApplicationAttempt.state.in_(("submitted", *FAILED_ATTEMPT_STATES)))
        .order_by(ApplicationAttempt.id.desc()).limit(2)).all()
    tripped = len(finished) == 2 and all(row.state in FAILED_ATTEMPT_STATES for row in finished)
    found.append({"name": "failed_attempts_in_a_row", "tripped": tripped,
                  "reason": f"The last two application attempts ended {finished[0].state} and {finished[1].state}."
                  if tripped else ""})

    reached: dict[str, list] = defaultdict(list)
    for attempt, job in session.execute(select(ApplicationAttempt, Job).join(Job, ApplicationAttempt.job_id == Job.id)
                                        .where(ApplicationAttempt.state.in_(REACHED_ATTEMPT_STATES))):
        reached[company_key(job.company)].append(attempt)
    submitted_packets = {company_key(job.company) for application, job in session.execute(
        select(Application, Job).join(Job, Application.job_id == Job.id).where(
            (Application.submitted_at.is_not(None)) | Application.status.in_(("SUBMITTED", "SENT", "REPLY_RECEIVED"))))}
    unmatched = [row for row in session.scalars(select(InboxMessage).where(
        InboxMessage.kind == "application_confirmation", InboxMessage.received_at >= since))
        if row.company_key and row.application_id is not None
        and row.company_key not in reached and row.company_key not in submitted_packets]
    found.append({"name": "confirmation_mismatch", "tripped": bool(unmatched),
                  "reason": ("The employer confirmed an application the system has no hand-off or submission for: "
                             + ", ".join(sorted({row.company for row in unmatched})[:3])) if unmatched else ""})

    live = Counter(session.scalars(select(VerificationRecord.verdict).where(
        VerificationRecord.mode == "live", VerificationRecord.completed_at >= since)))
    shadow = Counter(session.scalars(select(VerificationRecord.verdict).where(
        VerificationRecord.mode == "shadow", VerificationRecord.completed_at >= since)))

    def spike(counts: Counter) -> bool:
        total = sum(counts.values())
        return total >= HOLD_SPIKE_MIN and (counts["hold"] + counts["reject"]) / total >= HOLD_SPIKE_RATE

    found.append({"name": "verifier_hold_spike", "tripped": spike(live),
                  "reason": f"{live['hold'] + live['reject']} of {sum(live.values())} live verifications held "
                            "in 24 hours." if spike(live) else "",
                  "anomaly": "Shadow verifications mostly held in 24 hours; check the verifier's reasons."
                  if spike(shadow) else ""})

    totals = _scan_totals(session)
    empty = len(totals) == 2 and all(total == 0 for total in totals)
    found.append({"name": "no_jobs_found", "tripped": empty,
                  "reason": "The last two discovery scans found no jobs." if empty else ""})
    return found


def supervise(session: Session, *, settings: Settings | None = None, apply: bool = True,
              now: datetime | None = None) -> dict[str, Any]:
    """Evaluate the breakers; when one trips (and ``apply``), turn the emergency stop ON."""
    from job_hunter.email_dispatch import set_emergency_stop

    settings = settings or get_settings()
    now = now or datetime.now(UTC)
    found = breakers(session, now=now)
    tripped = [item for item in found if item["tripped"]]
    already = emergency_stop_on(session, settings)
    stopped = False
    if tripped and apply and not already:
        set_emergency_stop(session, True, actor="supervisor", settings=settings)
        stopped = True
    session.add(AuditEvent(event_type="supervisor_tripped" if tripped else "supervisor_checked",
                           entity_type="supervisor", entity_id="breakers",
                           details={"actor": "supervisor", "tripped": [item["name"] for item in tripped],
                                    "reasons": [item["reason"] for item in tripped], "stopped": stopped}))
    session.commit()
    return {"breakers": found, "tripped": [item["name"] for item in tripped], "emergency_stop_turned_on": stopped,
            "emergency_stop_active": already or stopped,
            "note": "Only the owner can lift the emergency stop (safety:resume)."}


def record_workflow_error(session: Session, payload: dict[str, Any]) -> dict[str, Any]:
    """An n8n Error Trigger report (bounded fields only)."""
    details = {key: str(payload.get(key) or "")[:300] for key in ("workflow", "node", "message", "execution_id")}
    session.add(AuditEvent(event_type="workflow_error", entity_type="n8n", entity_id=details["workflow"][:100],
                           details={"actor": "n8n", **details}))
    session.commit()
    return {"recorded": True}


# ------------------------------------------------------------------------------ digest
def daily_digest(session: Session, *, settings: Settings | None = None, now: datetime | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    now = now or datetime.now(UTC)
    since = _naive(now - WINDOW)
    jobs = session.scalars(select(Job).where(Job.created_at >= since)).all()
    eligibility = Counter(job.eligibility_status for job in jobs)
    packets = Counter(session.scalars(select(Application.status).where(Application.created_at >= since)))
    submitted = session.scalar(select(func.count(Application.id)).where(Application.submitted_at >= since)) or 0
    verdicts = Counter(session.scalars(select(VerificationRecord.verdict).where(
        VerificationRecord.completed_at >= since)))
    held: Counter[str] = Counter()
    for record in session.scalars(select(VerificationRecord).where(
            VerificationRecord.completed_at >= since, VerificationRecord.verdict != "pass")):
        for item in record.reasons or []:
            held[f"{item.get('check')}: {str(item.get('reason') or '')[:90]}"] += 1
    inbox = Counter(session.scalars(select(InboxMessage.kind).where(InboxMessage.ingested_at >= since)))
    leads = sum(len((row.parsed or {}).get("leads") or []) for row in session.scalars(
        select(InboxMessage).where(InboxMessage.kind == "naukri_alert", InboxMessage.ingested_at >= since)))
    found = breakers(session, now=now)
    health = agent_health(session, now=now)
    digest = {
        "date": now.astimezone().date().isoformat(), "jobs_found": len(jobs), "eligibility": dict(eligibility),
        "packets_prepared": dict(packets), "submitted_confirmed_by_owner": submitted,
        "verifier": dict(verdicts), "top_hold_reasons": held.most_common(5),
        "inbox": dict(inbox), "naukri_leads": leads,
        "breakers_tripped": [item["name"] for item in found if item["tripped"]],
        "anomalies": [item["anomaly"] for item in found if item.get("anomaly")],
        "failing_agents": [name for name, entry in health["agents"].items() if entry["status"] in {"failing", "degraded"}],
        "emergency_stop": emergency_stop_on(session, settings),
        "safety": {"dry_run": settings.dry_run, "auto_submit_enabled": settings.auto_submit_enabled,
                   "email_send_enabled": settings.email_send_enabled},
    }
    digest["markdown"] = render_digest(digest)
    return digest


def render_digest(digest: dict[str, Any]) -> str:
    lines = [f"# Job Hunter daily digest — {digest['date']}", "",
             f"- Jobs found: **{digest['jobs_found']}** "
             f"({', '.join(f'{k}: {v}' for k, v in sorted(digest['eligibility'].items())) or 'none'})",
             f"- Packets prepared: {sum(digest['packets_prepared'].values())} "
             f"({', '.join(f'{k}: {v}' for k, v in sorted(digest['packets_prepared'].items())) or 'none'})",
             f"- Submitted (confirmed by you): {digest['submitted_confirmed_by_owner']}",
             f"- Verifier: {', '.join(f'{k}: {v}' for k, v in sorted(digest['verifier'].items())) or 'no runs'}",
             f"- Inbox: {', '.join(f'{k}: {v}' for k, v in sorted(digest['inbox'].items())) or 'not read'}; "
             f"Naukri leads: {digest['naukri_leads']}",
             f"- Emergency stop: {'ON' if digest['emergency_stop'] else 'off'}; dry run: {digest['safety']['dry_run']}; "
             f"auto-submit: {digest['safety']['auto_submit_enabled']}; email sending: "
             f"{digest['safety']['email_send_enabled']}", ""]
    if digest["top_hold_reasons"]:
        lines += ["## Why packets were held", ""] + [f"- {count}× {reason}" for reason, count in
                                                      digest["top_hold_reasons"]] + [""]
    if digest["breakers_tripped"] or digest["anomalies"] or digest["failing_agents"]:
        lines += ["## Needs attention", ""]
        lines += [f"- Breaker tripped: {name}" for name in digest["breakers_tripped"]]
        lines += [f"- {text}" for text in digest["anomalies"]]
        lines += [f"- Agent failing or degraded: {name}" for name in digest["failing_agents"]] + [""]
    return "\n".join(lines)


def write_digest(digest: dict[str, Any], directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / f"digest-{digest['date']}.md"
    path.write_text(digest["markdown"], encoding="utf-8")
    os.chmod(path, 0o600)
    return path
