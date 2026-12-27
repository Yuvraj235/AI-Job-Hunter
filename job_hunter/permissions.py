"""Central outbound-permission and emergency-stop enforcement.

Every agent, API endpoint and browser workflow that could reach the outside world asks
this module first. Research, draft preparation and local form pre-filling are separate
actions from submission, email sending, follow-up sending and contact-form submission,
and each has its own switch. Nothing here can be bypassed by an agent payload: settings
come from the environment and the emergency stop also lives in the database.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from job_hunter.config import Settings, get_settings


class OutboundAction(StrEnum):
    RESEARCH = "research"
    DRAFT_PREPARATION = "draft_preparation"
    FORM_PREFILL = "form_prefill"
    APPLICATION_SUBMIT = "application_submit"
    #: Owner-assisted submission: the assistant fills an offline reference copy (its browser cannot
    #: send anything) and hands the attempt to the owner, who submits in their own browser.
    ASSISTED_SUBMIT = "assisted_submit"
    EMAIL_SEND = "email_send"
    FOLLOW_UP_SEND = "follow_up_send"
    CONTACT_FORM_SUBMIT = "contact_form_submit"


#: Actions that transmit something to an employer or a third party.
EXTERNAL_ACTIONS = frozenset(
    {
        OutboundAction.APPLICATION_SUBMIT,
        OutboundAction.ASSISTED_SUBMIT,
        OutboundAction.EMAIL_SEND,
        OutboundAction.FOLLOW_UP_SEND,
        OutboundAction.CONTACT_FORM_SUBMIT,
    }
)

#: Actions counted against the daily application cap.
CAPPED_ACTIONS = frozenset(
    {
        OutboundAction.APPLICATION_SUBMIT,
        OutboundAction.ASSISTED_SUBMIT,
        OutboundAction.EMAIL_SEND,
        OutboundAction.FOLLOW_UP_SEND,
        OutboundAction.CONTACT_FORM_SUBMIT,
    }
)

#: The approval an action needs. The owner approves *submitting this exact packet*
#: ("application_submit"); whether the submit is owner-assisted is a system setting, not a
#: second approval.
APPROVAL_ACTION = {OutboundAction.ASSISTED_SUBMIT: OutboundAction.APPLICATION_SUBMIT}


@dataclass(frozen=True)
class PermissionDecision:
    action: OutboundAction
    allowed: bool
    reasons: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"action": self.action.value, "allowed": self.allowed, "reasons": self.reasons}


class PermissionDenied(RuntimeError):
    def __init__(self, decision: PermissionDecision):
        self.decision = decision
        super().__init__(f"{decision.action.value} blocked: {'; '.join(decision.reasons)}")


#: Approval decisions that cancel every earlier approval for the same item.
REVOKING_DECISIONS = frozenset({"revoked", "withdrawn", "invalidated"})
#: Application states from which an approved external action may still run. A dismissed,
#: withdrawn, failed or closed packet can never be sent or submitted, whatever approvals exist.
SENDABLE_APPLICATION_STATUSES = frozenset({"APPROVED", "MANUAL_ACTION_REQUIRED"})


def content_sha256(*parts: Any) -> str:
    """Stable hash of the exact content a human approved (subject, body, attachment, …)."""
    digest = hashlib.sha256()
    for part in parts:
        digest.update(str(part if part is not None else "").encode("utf-8"))
        digest.update(b"\x1f")
    return digest.hexdigest()


class PermissionGuard:
    """Decides whether an action may run right now."""

    def __init__(self, settings: Settings | None = None, session: Session | None = None):
        self.settings = settings or get_settings()
        self.session = session

    # ------------------------------------------------------------------ state
    def emergency_stop_active(self) -> bool:
        if self.settings.emergency_stop:
            return True
        if self.session is None:
            return False
        from job_hunter.models import AppSetting

        setting = self.session.get(AppSetting, "emergency_stop")
        return bool(setting and (setting.value or {}).get("enabled"))

    def _action_flag(self, action: OutboundAction) -> tuple[bool, str]:
        s = self.settings
        if action == OutboundAction.APPLICATION_SUBMIT:
            return s.auto_submit_enabled, "AUTO_SUBMIT_ENABLED is false."
        if action == OutboundAction.ASSISTED_SUBMIT:
            return s.assisted_submit_enabled, "ASSISTED_SUBMIT_ENABLED is false."
        if action == OutboundAction.EMAIL_SEND:
            return s.email_send_enabled, "EMAIL_SEND_ENABLED is false."
        if action == OutboundAction.FOLLOW_UP_SEND:
            enabled = s.follow_up_send_enabled and s.email_send_enabled
            return enabled, "FOLLOW_UP_SEND_ENABLED and EMAIL_SEND_ENABLED must both be true."
        if action == OutboundAction.CONTACT_FORM_SUBMIT:
            return s.contact_form_submit_enabled, "CONTACT_FORM_SUBMIT_ENABLED is false."
        return True, ""

    def external_actions_today(self) -> int:
        """Count external actions recorded since local midnight (submissions, sends, forms).

        An owner-assisted attempt that was handed to the owner counts as soon as it is handed
        over (it may have been submitted), unless it was later recorded as SUBMITTED, which is
        already counted by its transition.
        """
        if self.session is None:
            return 0
        from job_hunter.models import ApplicationAttempt, FollowUp, StatusTransition

        local_now = datetime.now(ZoneInfo(self.settings.timezone))
        cutoff = (
            local_now.replace(hour=0, minute=0, second=0, microsecond=0)
            .astimezone(UTC)
            .replace(tzinfo=None)
        )
        return int(
            self.session.scalar(
                select(func.count(StatusTransition.id)).where(
                    StatusTransition.entity_type == "application",
                    StatusTransition.to_status.in_(["SUBMITTED", "SENT"]),
                    StatusTransition.created_at >= cutoff,
                )
            )
            or 0
        ) + int(
            self.session.scalar(
                select(func.count(FollowUp.id)).where(FollowUp.sent_at >= cutoff)
            )
            or 0
        ) + int(
            self.session.scalar(
                select(func.count(ApplicationAttempt.id)).where(
                    ApplicationAttempt.handed_off_at >= cutoff, ApplicationAttempt.state != "submitted"
                )
            )
            or 0
        )

    def has_valid_approval(
        self, action: OutboundAction, entity_type: str, entity_id: str, content_hash: str
    ) -> bool:
        if self.session is None:
            return False
        from job_hunter.models import Approval

        approval_action = APPROVAL_ACTION.get(action, action)
        row = self.session.scalar(
            select(Approval)
            .where(
                Approval.action == approval_action.value,
                Approval.entity_type == entity_type,
                Approval.entity_id == str(entity_id),
            )
            .order_by(Approval.created_at.desc(), Approval.id.desc())
            .limit(1)
        )
        if row is None or row.decision != "approved":
            return False
        if not row.content_sha256 or not content_hash or row.content_sha256 != content_hash:
            return False  # Missing hashes are never treated as approval for exact content.
        if row.expires_at is not None:
            expires = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=UTC)
            if expires < datetime.now(UTC):
                return False
        # A revocation recorded for *any* action on this item (withdrawal, dismissal, failed
        # gate) cancels every approval given before it; old approvals never become usable again.
        revoked_after = self.session.scalar(
            select(func.count(Approval.id)).where(
                Approval.entity_type == entity_type,
                Approval.entity_id == str(entity_id),
                Approval.decision.in_(sorted(REVOKING_DECISIONS)),
                Approval.id > row.id,
            )
        )
        return not revoked_after

    def entity_state_reasons(self, entity_type: str, entity_id: str) -> list[str]:
        """Reasons the item itself may not be transmitted (withdrawn, dismissed, failed gate)."""
        if entity_type != "application" or self.session is None:
            return []
        from job_hunter.models import Application

        try:
            application = self.session.get(Application, int(entity_id))
        except (TypeError, ValueError):
            application = None
        if application is None:
            return ["The application packet does not exist."]
        reasons: list[str] = []
        result = dict(application.result or {})
        if application.status not in SENDABLE_APPLICATION_STATUSES:
            reasons.append(f"The packet is {application.status}, not approved for sending or submission.")
        if result.get("withdrawn_by_system"):
            reasons.append("The packet was withdrawn; its earlier approvals are revoked.")
        job = application.job
        gates = dict((job.metadata_json or {}).get("application_gates") or {}) if job is not None else {}
        if gates.get("decision") == "reject":
            reasons.append("The job now fails a hard application gate.")
        return list(dict.fromkeys(reasons))

    # --------------------------------------------------------------- decision
    def check(
        self,
        action: OutboundAction | str,
        *,
        entity_type: str = "",
        entity_id: str | int = "",
        content_hash: str = "",
    ) -> PermissionDecision:
        action = OutboundAction(action)
        reasons: list[str] = []
        if self.emergency_stop_active():
            reasons.append("Emergency stop is active.")
        if action in EXTERNAL_ACTIONS:
            if self.settings.dry_run:
                reasons.append("DRY_RUN is true; nothing may be transmitted.")
            enabled, why = self._action_flag(action)
            if not enabled:
                reasons.append(why)
            if entity_type:
                reasons.extend(self.entity_state_reasons(entity_type, str(entity_id)))
            if self.settings.outbound_approval_required and not self.has_valid_approval(
                action, entity_type, str(entity_id), content_hash
            ):
                reasons.append(
                    "No current human approval for this exact item and action "
                    "(approvals are invalidated when the content changes)."
                )
            # Mandatory independent verification, immediately before (docs/VERIFIER_DESIGN.md):
            # a live pass for exactly this item, action and content, at most 10 minutes old.
            from job_hunter.verification import require_fresh_verification

            reasons.extend(require_fresh_verification(
                self.session, action=action.value, entity_type=entity_type, entity_id=entity_id,
                content_sha256=content_hash,
            ))
            if action in CAPPED_ACTIONS:
                limit = self.settings.effective_daily_application_limit
                if self.external_actions_today() >= limit:
                    reasons.append(f"Daily outbound cap of {limit} reached.")
        return PermissionDecision(action=action, allowed=not reasons, reasons=reasons)

    def require(self, action: OutboundAction | str, **kwargs: Any) -> PermissionDecision:
        decision = self.check(action, **kwargs)
        if not decision.allowed:
            raise PermissionDenied(decision)
        return decision

    def snapshot(self) -> dict[str, Any]:
        """Read-only view used by the API, dashboard and n8n preflight."""
        s = self.settings
        return {
            "dry_run": s.dry_run,
            "auto_submit_enabled": s.auto_submit_enabled,
            "assisted_submit_enabled": s.assisted_submit_enabled,
            "email_send_enabled": s.email_send_enabled,
            "contact_form_submit_enabled": s.contact_form_submit_enabled,
            "follow_up_send_enabled": s.follow_up_send_enabled,
            "relocation_enabled": s.relocation_enabled,
            "english_only": s.english_only,
            "outbound_approval_required": s.outbound_approval_required,
            "emergency_stop": self.emergency_stop_active(),
            "daily_outbound_limit": s.effective_daily_application_limit,
            "external_actions_today": self.external_actions_today(),
            "actions": {
                action.value: self.check(action).as_dict() for action in OutboundAction
            },
        }


def active_approval_count(session: Session, entity_type: str, entity_id: str | int) -> int:
    """Approvals still in force for an item (given after its latest revocation)."""
    from job_hunter.models import Approval

    latest_revocation = session.scalar(
        select(func.max(Approval.id)).where(
            Approval.entity_type == entity_type,
            Approval.entity_id == str(entity_id),
            Approval.decision.in_(sorted(REVOKING_DECISIONS)),
        )
    ) or 0
    return int(
        session.scalar(
            select(func.count(Approval.id)).where(
                Approval.entity_type == entity_type,
                Approval.entity_id == str(entity_id),
                Approval.decision == "approved",
                Approval.id > latest_revocation,
            )
        )
        or 0
    )


def revoke_approvals(
    session: Session, *, entity_type: str, entity_id: str | int, reason: str, actor: str = "orchestrator"
) -> int:
    """Revoke every approval for an item (append-only: history is kept, never deleted).

    One ``revoked`` row is recorded for each external action, so ``has_valid_approval`` and
    any reader of the latest approval see the revocation, and an approval given earlier can
    never authorise a send or submission again — even if identical content is re-prepared.
    Returns the number of approvals that were still in force.
    """
    from job_hunter.models import Approval, AuditEvent

    active = active_approval_count(session, entity_type, entity_id)
    now = datetime.now(UTC)
    # One row per action an approval can be recorded for (assisted submission is approved as
    # application_submit, so revoking that revokes both).
    approval_actions = {APPROVAL_ACTION.get(action, action) for action in EXTERNAL_ACTIONS}
    for action in sorted(approval_actions, key=lambda item: item.value):
        session.add(
            Approval(
                entity_type=entity_type,
                entity_id=str(entity_id),
                action=action.value,
                decision="revoked",
                content_sha256="",
                actor=actor,
                note=f"Revoked automatically: {reason}"[:2000],
                created_at=now,
            )
        )
    session.add(
        AuditEvent(
            event_type="approvals_revoked",
            entity_type=entity_type,
            entity_id=str(entity_id),
            details={"reason": reason[:500], "approvals_in_force": active, "actor": actor},
        )
    )
    session.flush()
    return active
