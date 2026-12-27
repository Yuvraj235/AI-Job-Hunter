"""Shadow runs and the shadow-mode report (the measured exit criteria).

Shadow mode verifies every prepared packet exactly as a live action would be verified, records
the verdict, and sends nothing. The report counts what can be measured automatically and marks
what needs the owner's (or an independent reviewer's) recorded review.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from job_hunter.config import Settings
from job_hunter.models import Application, AuditEvent, VerificationRecord
from job_hunter.verification.fetch import VerifierFetcher
from job_hunter.verification.verifier import verify_application

ContentFn = Callable[[Application, Session], str]
#: Packets worth verifying: prepared for, or awaiting, an external action.
SHADOW_STATUSES = ("DRAFT_READY", "AWAITING_APPROVAL", "APPROVED")
ACTION_FOR_CHANNEL = {
    "official_application_url": "assisted_submit",
    "local_email_draft": "email_send",
    "speculative_email": "email_send",
}
REVERIFY_AFTER = timedelta(hours=24)
#: Shadow-mode exit criteria (docs/VERIFIER_DESIGN.md section 8; the owner's measured criteria).
MIN_EVALUATED = 50


def action_for(application: Application) -> str:
    return ACTION_FOR_CHANNEL.get(str(application.channel or ""), "")


async def shadow_run(
    session: Session, content_fn: ContentFn, *, limit: int = 20, settings: Settings | None = None,
    fetcher: VerifierFetcher | None = None, now: datetime | None = None,
) -> dict[str, Any]:
    """Verify up to ``limit`` prepared packets not verified in the last 24 hours (shadow mode)."""
    now = now or datetime.now(UTC)
    recent = {
        (row.entity_id, row.action)
        for row in session.scalars(select(VerificationRecord).where(
            VerificationRecord.entity_type == "application",
            VerificationRecord.completed_at >= (now - REVERIFY_AFTER).replace(tzinfo=None),
        ))
    }
    candidates = [
        row for row in session.scalars(
            select(Application).where(Application.status.in_(SHADOW_STATUSES)).order_by(Application.id)
        )
        if action_for(row) and (str(row.id), action_for(row)) not in recent
    ][:max(0, min(limit, 100))]
    verdicts: Counter[str] = Counter()
    results = []
    for application in candidates:
        record = await verify_application(
            session, application.id, action=action_for(application),
            content_sha256=content_fn(application, session), mode="shadow", fetcher=fetcher, settings=settings,
        )
        verdicts[record.verdict] += 1
        results.append({"application_id": application.id, "verification_id": record.id, "verdict": record.verdict,
                        "reasons": [item["reason"][:200] for item in record.reasons[:3]]})
    session.add(AuditEvent(event_type="verification_shadow_run", entity_type="verification", entity_id="shadow",
                           details={"actor": "verifier", "verified": len(results), "verdicts": dict(verdicts)}))
    session.commit()
    return {"mode": "shadow", "verified": len(results), "verdicts": dict(verdicts), "results": results,
            "note": "Shadow mode: nothing was sent or submitted."}


def record_summary(record: VerificationRecord) -> dict[str, Any]:
    return {
        "id": record.id, "entity_type": record.entity_type, "entity_id": record.entity_id, "action": record.action,
        "mode": record.mode, "verdict": record.verdict, "content_sha256": record.content_sha256,
        "verifier_version": record.verifier_version, "completed_at": str(record.completed_at),
        "expires_at": str(record.expires_at), "reasons": record.reasons,
        "checks": {name: {"status": check.get("status"), "reason": check.get("reason"),
                          "live_only": check.get("live_only", False)} for name, check in (record.checks or {}).items()},
    }


def shadow_report(session: Session) -> dict[str, Any]:
    """Progress against the measured shadow-mode exit criteria (latest record per packet/action)."""
    latest: dict[tuple[str, str, str], VerificationRecord] = {}
    for row in session.scalars(select(VerificationRecord).where(VerificationRecord.mode == "shadow")
                               .order_by(VerificationRecord.id)):
        latest[(row.entity_type, row.entity_id, row.action)] = row
    rows = list(latest.values())
    verdicts = Counter(row.verdict for row in rows)
    held_by = Counter(item.get("check", "") for row in rows for item in (row.reasons or []))
    duplicates = sum(1 for row in rows if (row.checks or {}).get("duplicates", {}).get("status") == "contradicted")
    claims = sum(1 for row in rows if (row.checks or {}).get("candidate_facts", {}).get("status") != "established")
    reviewed = session.scalars(select(AuditEvent).where(AuditEvent.event_type == "shadow_decision_reviewed")).all()
    reviewed_ids = {str((event.details or {}).get("verification_id")) for event in reviewed}
    false_positive = sum(1 for event in reviewed if (event.details or {}).get("india_false_positive"))
    unsupported = sum(1 for event in reviewed if (event.details or {}).get("unsupported_claim"))
    drills = {kind: session.scalar(select(AuditEvent.id).where(AuditEvent.event_type == kind).limit(1)) is not None
              for kind in ("drill_crash_recovery_passed", "drill_emergency_stop_passed")}
    criteria = {
        "evaluated_at_least_50": {"met": len(rows) >= MIN_EVALUATED, "value": len(rows)},
        "zero_india_false_positives": {"met": bool(reviewed) and false_positive == 0, "value": false_positive,
                                       "note": "From recorded owner reviews; unreviewed decisions do not count."},
        "zero_unsupported_claims": {"met": bool(reviewed) and unsupported == 0, "value": unsupported,
                                    "verifier_flagged": claims},
        "zero_duplicate_attempts": {"met": duplicates == 0, "value": duplicates},
        "every_proposal_reviewed": {"met": bool(rows) and all(str(row.id) in reviewed_ids for row in rows),
                                    "value": f"{sum(1 for row in rows if str(row.id) in reviewed_ids)}/{len(rows)}"},
        "drills_passed": {"met": all(drills.values()), "value": drills},
    }
    return {
        "evaluated": len(rows), "verdicts": dict(verdicts), "held_by_check": dict(held_by.most_common()),
        "criteria": criteria, "shadow_exit_ready": all(item["met"] for item in criteria.values()),
        "note": "Live mode stays off until every criterion is met and the auto-submitter has its independent review.",
    }
