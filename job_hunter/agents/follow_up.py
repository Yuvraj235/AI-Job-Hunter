from __future__ import annotations

from datetime import UTC, datetime, timedelta

from job_hunter.agents.base import AgentService
from job_hunter.config import get_settings
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus

STOP_STATUSES = {"REPLY_RECEIVED", "CLOSED", "DISMISSED", "FAILED"}
STOP_JOB_STATUSES = {"REJECTED", "CLOSED", "OFFER", "INTERVIEW"}


def _parse(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def add_business_days(start: datetime, days: int) -> datetime:
    current = start
    added = 0
    while added < days:
        current += timedelta(days=1)
        if current.weekday() < 5:
            added += 1
    return current


class FollowUpAgent(AgentService):
    agent_name = "FollowUpAgent"
    description = (
        "Schedules at most the configured number of polite follow-up drafts after a confirmed "
        "submission or sent email; never when the employer replied, the job closed or was rejected."
    )

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        settings = get_settings()
        application = dict(message.payload.get("application") or {})
        job = self.job(message)
        profile = self.profile(message)
        status = str(application.get("status") or "")
        sent_at = _parse(application.get("submitted_at") or application.get("sent_at"))
        prior = int(application.get("follow_ups_created") or 0)
        if status not in {"SUBMITTED", "SENT", "submitted"} or sent_at is None:
            return AgentOutcome(
                status=TaskStatus.COMPLETED,
                data={"follow_up_created": False, "status": "not_submitted"},
                reason="No follow-up is scheduled for a draft or prepared application.",
            )
        if status in STOP_STATUSES or application.get("reply_received_at"):
            return AgentOutcome(
                status=TaskStatus.COMPLETED,
                data={"follow_up_created": False, "status": "reply_or_closed"},
                reason="The employer replied or the application is closed; no follow-up.",
            )
        if str(job.get("pipeline_status") or "") in STOP_JOB_STATUSES:
            return AgentOutcome(
                status=TaskStatus.COMPLETED,
                data={"follow_up_created": False, "status": "job_outcome_recorded"},
                reason="An outcome (interview, offer, rejection or closure) is recorded; no follow-up.",
            )
        if prior >= settings.max_follow_ups:
            return AgentOutcome(
                status=TaskStatus.COMPLETED,
                data={"follow_up_created": False, "status": "follow_up_limit_reached"},
                reason=f"Follow-up limit of {settings.max_follow_ups} reached.",
            )
        due_at = add_business_days(sent_at, settings.follow_up_after_days * (prior + 1))
        name = str(profile.get("full_name") or "").strip()
        title = str(job.get("title") or "the role")
        subject = f"Following up: {title}"
        body = (
            f"Dear {job.get('company', '')} team,\n\n"
            f"I am following up on my application for {title}, sent on "
            f"{sent_at.date().isoformat()}. I remain very interested and would be glad to provide "
            "anything else you need.\n\nKind regards,\n"
            f"{name}\n{profile.get('email', '')}"
        )
        return AgentOutcome(
            status=TaskStatus.COMPLETED,
            data={
                "follow_up_created": True,
                "status": "draft_only",
                "due_at": due_at.isoformat(),
                "sequence": prior + 1,
                "subject": subject,
                "body": body,
                "sent": False,
            },
            reason="Prepared a local follow-up draft; sending requires FOLLOW_UP_SEND_ENABLED and approval.",
        )
