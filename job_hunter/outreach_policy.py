"""When a recruiter outreach draft may be prepared (Codex review item 7).

No draft is prepared for a job that is hard-rejected, irrelevant, quality-rejected or that
fails a required candidate-policy gate. A *review* decision never authorises outreach:

* ``vacancy`` mode (an email about this specific opening) needs every gate to pass:
  confirmed India eligibility, a passing candidate policy (no review items), and a
  verified-open employer posting.
* ``speculative`` mode (a talent enquiry where the employer publicly invites one) is not
  about this opening's eligibility or engagement, so only those two checks may be
  unresolved; remote, seniority, experience and language must still pass.

Drafts are never sent from here; sending stays behind PermissionGuard and approval.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from job_hunter.candidate_policy import evaluate_candidate_policy
from job_hunter.schemas import ELIGIBLE_STATUSES, EligibilityStatus, normalize_eligibility
from job_hunter.vacancy import DEFAULT_MAX_AGE_HOURS, evaluate_vacancy

BLOCKED_JOB_STATUSES = {"rejected", "not_relevant", "dismissed_by_user", "not_selected", "needs_profile"}
#: Checks that may stay unresolved for a speculative enquiry (it is not about this opening).
SPECULATIVE_TOLERATED_REVIEWS = {"india", "employment_model"}


def outreach_block_reasons(
    job: dict[str, Any],
    *,
    mode: str = "vacancy",
    min_eligibility_confidence: float = 0.8,
    english_only: bool = True,
    max_vacancy_age_hours: int = DEFAULT_MAX_AGE_HOURS,
    now: datetime | None = None,
) -> list[str]:
    """Why no outreach draft may be prepared for ``job`` ([] when it may)."""
    reasons: list[str] = []
    if job.get("is_relevant") is not True:
        reasons.append("Outreach blocked: the role is not confirmed as a relevant AI/ML target role.")
    quality = str(job.get("quality_status") or "")
    if quality != "pass":
        reasons.append(f"Outreach blocked: the listing did not pass quality checks ({quality or 'unchecked'}).")
    status = str(job.get("status") or "")
    if status in BLOCKED_JOB_STATUSES:
        reasons.append(f"Outreach blocked: the job is {status.replace('_', ' ')}.")
    eligibility = normalize_eligibility(job.get("eligibility_status"))
    if eligibility == EligibilityStatus.INELIGIBLE.value:
        reasons.append("Outreach blocked: the role is not open to candidates in India.")
    policy = evaluate_candidate_policy(
        job, min_eligibility_confidence=min_eligibility_confidence, english_only=english_only
    )
    if policy.decision == "reject":
        reasons.extend(f"Outreach blocked by a hard gate: {item}" for item in policy.hard_failures)
    if mode == "vacancy":
        if eligibility not in ELIGIBLE_STATUSES:
            reasons.append("Outreach blocked: India eligibility is not explicitly confirmed.")
        if policy.decision == "review":
            reasons.extend(
                f"Outreach blocked: a review decision does not authorise outreach ({item})."
                for item in policy.review_reasons
            )
        vacancy = evaluate_vacancy(job, max_age_hours=max_vacancy_age_hours, now=now)
        if vacancy["decision"] != "pass":
            reasons.extend(f"Outreach blocked: {item}" for item in vacancy["reasons"])
        stored = dict((job.get("metadata") or {}).get("application_gates") or {})
        if stored and stored.get("decision") != "pass":
            reasons.append(f"Outreach blocked: the application gates decided '{stored.get('decision')}'.")
    else:
        for name, check in policy.checks.items():
            if check.decision == "review" and name not in SPECULATIVE_TOLERATED_REVIEWS:
                reasons.append(f"Outreach blocked: a review decision does not authorise outreach ({name}: {check.reason}).")
    return list(dict.fromkeys(reasons))
