from __future__ import annotations

from job_hunter.agents.base import AgentService
from job_hunter.config import get_settings
from job_hunter.policy import evaluate_application_gates
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus


class ApplicationAgent(AgentService):
    agent_name = "ApplicationAgent"
    description = "Prepares an application packet behind India, quality, score, emergency-stop, and platform gates."

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        job = self.job(message)
        settings = get_settings()
        controls = dict(message.payload.get("controls") or {})
        if controls.get("application_capacity_remaining") is False:
            return AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data={
                    "application_status": "daily_limit_reached",
                    "ready": False,
                    "blocked_reasons": ["Daily application preparation limit reached."],
                    "submission_attempted": False,
                },
                reason="Daily application preparation limit reached; no packet was created.",
            )
        controls.setdefault("emergency_stop", settings.emergency_stop)
        ready, reasons = evaluate_application_gates(job, controls, settings.min_application_score)
        if not ready:
            return AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data={
                    "application_status": "blocked",
                    "ready": False,
                    "blocked_reasons": reasons,
                    "submission_attempted": False,
                },
                reason="Application is not eligible for a prepared packet.",
            )
        controls_safe = {
            "dry_run": bool(controls.get("dry_run", settings.dry_run)),
            "auto_submit_enabled": bool(
                controls.get("auto_submit_enabled", settings.auto_submit_enabled)
            ),
        }
        return AgentOutcome(
            status=TaskStatus.COMPLETED,
            data={
                "application_status": "prepared",
                "ready": True,
                "blocked_reasons": [],
                "submission_attempted": False,
                "dry_run": controls_safe["dry_run"],
                "auto_submit_enabled": controls_safe["auto_submit_enabled"],
                "requires_human_review": True,
            },
            reason="Prepared-application queue only; this agent never submits to an employer.",
        )
