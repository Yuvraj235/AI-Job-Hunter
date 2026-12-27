"""Verification records (append-only) and the mandatory gate in front of every external action."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from job_hunter.models import VerificationRecord

VERIFIER_VERSION = "verifier:v1"
FRESH_FOR = timedelta(minutes=10)
CLOCK_SKEW = timedelta(minutes=2)


def _aware(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


def verdict_for(checks: dict[str, dict[str, Any]], mode: str) -> tuple[str, list[dict[str, str]]]:
    """``reject`` if any required check is contradicted, ``hold`` if any is not established,
    else ``pass``. In shadow mode, live-only sub-checks are recorded but not required."""
    reasons: list[dict[str, str]] = []
    verdict = "pass"
    for name, check in checks.items():
        if mode == "shadow" and check.get("live_only") and check["status"] != "contradicted":
            continue
        if check["status"] == "contradicted":
            verdict = "reject"
        elif check["status"] != "established" and verdict == "pass":
            verdict = "hold"
        if check["status"] != "established":
            reasons.append({"check": name, "status": check["status"], "reason": check["reason"][:500]})
    return verdict, reasons


def record_verification(
    session: Session, *, entity_type: str, entity_id: str | int, action: str, content_sha256: str, mode: str,
    checks: dict[str, dict[str, Any]], started_at: datetime, now: datetime | None = None,
) -> VerificationRecord:
    now = now or datetime.now(UTC)
    verdict, reasons = verdict_for(checks, mode)
    row = VerificationRecord(
        entity_type=entity_type, entity_id=str(entity_id), action=str(action), mode=mode,
        content_sha256=content_sha256, verdict=verdict, reasons=reasons, checks=checks,
        verifier_version=VERIFIER_VERSION, started_at=started_at, completed_at=now, expires_at=now + FRESH_FOR,
        actor=VERIFIER_VERSION,
    )
    session.add(row)
    session.flush()
    return row


def latest_record(session: Session, entity_type: str, entity_id: str | int, action: str) -> VerificationRecord | None:
    return session.scalar(
        select(VerificationRecord).where(
            VerificationRecord.entity_type == entity_type, VerificationRecord.entity_id == str(entity_id),
            VerificationRecord.action == str(action),
        ).order_by(VerificationRecord.id.desc()).limit(1)
    )


def require_fresh_verification(
    session: Session | None, *, action: str, entity_type: str, entity_id: str | int, content_sha256: str,
    now: datetime | None = None,
) -> list[str]:
    """[] only when the latest record for (item, action) is a live pass for exactly this content,
    by the current verifier version, completed at most 10 minutes ago and not in the future, and
    the clock has not moved back behind any recorded verification (Codex P1-6)."""
    if session is None:
        return ["No database session, so the independent verification cannot be checked."]
    if not entity_type or entity_id in ("", None) or not content_sha256:
        return ["An external action needs an identified item and its content hash for independent verification."]
    now = _aware(now) or datetime.now(UTC)
    high_water = _aware(session.scalar(select(func.max(VerificationRecord.completed_at))))
    if high_water is not None and now < high_water - CLOCK_SKEW:
        return ["The clock is behind the latest recorded verification (clock moved back); refusing."]
    row = latest_record(session, entity_type, entity_id, action)
    if row is None:
        return ["No independent verification for this item and action; run the verifier immediately before."]
    reasons: list[str] = []
    completed = _aware(row.completed_at)
    if row.mode != "live":
        reasons.append("Only a shadow-mode verification exists; a live verification is required.")
    if row.verdict != "pass":
        reasons.append(f"The latest independent verification is '{row.verdict}': "
                       + "; ".join(item.get("reason", "") for item in (row.reasons or [])[:3]))
    if row.content_sha256 != content_sha256:
        reasons.append("The independent verification covers different content; verify again.")
    if row.verifier_version != VERIFIER_VERSION:
        reasons.append("The verification was made by an older verifier version.")
    if completed is None or completed > now + CLOCK_SKEW:
        reasons.append("The verification time is in the future.")
    elif now - completed > FRESH_FOR:
        reasons.append("The independent verification is older than 10 minutes; verify again.")
    return reasons
