"""The owner's decision queue and the eligibility funnel (Phase B), read-only.

Both are built from what the pipeline already recorded: each job's
``metadata.application_gates`` (decision, blocked reasons, candidate-policy checks, vacancy
evidence), its eligibility evidence, the packets and the application-attempt ledger. Nothing
here changes a gate or loosens eligibility; the queue only shows the owner which decisions
unblock which jobs, with the evidence and the blocking reasons.

Queue sections:

* ``identity``            employers whose identity is not independently verified, for strong,
                          relevant jobs that fail nothing else that is hard, and official packets
                          whose employer identity no longer holds *now* (expired, revoked or
                          changed since the packet was gated or approved: ``stale_packets``);
* ``eligibility``         strong, relevant jobs whose India eligibility needs review;
* ``packets``             packets waiting for the owner's review and approval;
* ``missing_answers``     official packets with required employer questions not yet answered;
* ``awaiting_submission`` approved official packets with no attempt yet whose employer identity is
                          verified now (re-read from the registry, never from saved gates);
* ``attempts``            attempts the owner must reconcile (handed off, awaiting confirmation,
                          uncertain) and packets that need manual completion.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from job_hunter.application_attempts import (
    OFFICIAL_CHANNELS,
    active_attempt,
    attempt_events,
    attempt_payload,
    current_identity_problems,
    unresolved_attempts,
)
from job_hunter.config import Settings, get_settings
from job_hunter.employer_identity import company_key, identity_snapshot
from job_hunter.models import Application, Job, SourceRun
from job_hunter.schemas import EligibilityStatus, normalize_eligibility

IDENTITY_REASON = "The employer's identity is not independently verified"
EXPERIENCE_CHECKS = ("experience", "seniority")
SECTIONS = ("identity", "eligibility", "packets", "missing_answers", "awaiting_submission", "attempts")


def _gates(job: Job) -> dict[str, Any]:
    return dict((job.metadata_json or {}).get("application_gates") or {})


def _owner_decision(job: Job, now: datetime) -> str:
    """``dismissed`` / ``snoozed`` when the owner set the job aside (it leaves the queue only)."""
    decision = dict((job.metadata_json or {}).get("owner_decision") or {})
    kind = str(decision.get("decision") or "")
    if kind == "dismiss":
        return "dismissed"
    if kind == "snooze":
        try:
            until = datetime.fromisoformat(str(decision.get("until") or ""))
        except ValueError:
            return ""
        until = until if until.tzinfo else until.replace(tzinfo=UTC)
        return "snoozed" if until > now else ""
    return ""


def _identity_unverified(job: Job) -> bool:
    gates = _gates(job)
    evidence = dict((gates.get("vacancy") or {}).get("evidence") or {})
    if evidence.get("employer_identity"):
        return evidence["employer_identity"] != "verified"
    return any(str(reason).startswith(IDENTITY_REASON) for reason in gates.get("blocked_reasons") or [])


def _policy_checks(job: Job) -> dict[str, dict[str, Any]]:
    policy = dict(_gates(job).get("candidate_policy") or {})
    return {str(name): dict(check or {}) for name, check in dict(policy.get("checks") or {}).items()}


def _experience_failure(job: Job) -> str:
    """``hard`` / ``review`` / ``""`` for the experience and seniority policy checks."""
    decisions = {_policy_checks(job).get(name, {}).get("decision") for name in EXPERIENCE_CHECKS}
    return "hard" if "reject" in decisions else "review" if "review" in decisions else ""


def _strong(job: Job, settings: Settings) -> bool:
    return bool(job.is_relevant) and int(job.score or 0) >= settings.min_application_score


def _job_ref(job: Job) -> dict[str, Any]:
    return {
        "job_id": job.id, "company": job.company, "title": job.title, "score": job.score,
        "location": job.location, "source": job.source, "source_url": job.source_url,
        "application_url": job.application_url, "pipeline_status": job.pipeline_status, "status": job.status,
    }


def _blocked(job: Job) -> list[str]:
    return [str(reason) for reason in _gates(job).get("blocked_reasons") or []]


# --------------------------------------------------------------------------- queue
def _identity_section(jobs: list[Job], session: Session, settings: Settings,
                      stale_packets: list[tuple[Application, dict[str, Any]]]) -> list[dict[str, Any]]:
    by_company: dict[str, dict[str, Any]] = {}
    for job in jobs:
        gates = _gates(job)
        if gates.get("decision") != "review" or not _strong(job, settings) or not _identity_unverified(job):
            continue
        key = company_key(job.company)
        evidence = dict((gates.get("vacancy") or {}).get("evidence") or {})
        entry = by_company.setdefault(key, {
            "kind": "employer_identity", "company": job.company, "company_key": key, "jobs": [],
            "claimed_domains": set(), "candidate_urls": set(), "reasons": set(),
        })
        entry["jobs"].append(_job_ref(job))
        entry["claimed_domains"].update(evidence.get("claimed_employer_domains") or [])
        for url in (job.application_url, job.official_vacancy_url, job.company_url):
            if url:
                entry["candidate_urls"].add(url)
        entry["reasons"].update(reason for reason in _blocked(job) if reason.startswith(IDENTITY_REASON))
    for application, ref in stale_packets:
        # The packet was gated or approved while the identity held; it no longer does.
        job = application.job
        key = company_key(ref["company"])
        entry = by_company.setdefault(key, {
            "kind": "employer_identity", "company": ref["company"], "company_key": key, "jobs": [],
            "claimed_domains": set(), "candidate_urls": set(), "reasons": set(),
        })
        if job is not None and all(item["job_id"] != job.id for item in entry["jobs"]):
            entry["jobs"].append(_job_ref(job))
        if application.application_url:
            entry["candidate_urls"].add(application.application_url)
        entry["reasons"].update(ref["identity_problems"])
        entry.setdefault("stale_packets", []).append(ref)
    items = []
    for entry in by_company.values():
        items.append({
            **entry,
            "claimed_domains": sorted(entry["claimed_domains"]),
            "candidate_urls": sorted(entry["candidate_urls"]),
            "reasons": sorted(entry["reasons"]),
            "identity": identity_snapshot(session, entry["company"]),
            "other_blockers": sorted({reason for job in entry["jobs"] for reason in _blocked_for(jobs, job["job_id"])
                                      if not reason.startswith(IDENTITY_REASON)})[:10],
            "note": ("Confirm only after checking the employer yourself (its own website links this domain or "
                     "ATS board). A job listing's company URL is a claim, not proof."),
        })
    return sorted(items, key=lambda item: -max((job["score"] or 0 for job in item["jobs"]), default=0))


def _blocked_for(jobs: list[Job], job_id: int) -> list[str]:
    return next((_blocked(job) for job in jobs if job.id == job_id), [])


def _eligibility_section(jobs: list[Job], settings: Settings) -> list[dict[str, Any]]:
    items = []
    for job in jobs:
        status = normalize_eligibility(job.eligibility_status)
        low_confidence = (status != EligibilityStatus.INELIGIBLE.value
                          and float(job.eligibility_confidence or 0) < settings.min_eligibility_confidence)
        if _gates(job).get("decision") == "reject" or not _strong(job, settings):
            continue
        if status != EligibilityStatus.UNKNOWN_REQUIRES_REVIEW.value and not low_confidence:
            continue
        items.append({
            "kind": "eligibility_review", **_job_ref(job),
            "eligibility_status": status, "eligibility_confidence": job.eligibility_confidence,
            "eligibility_reason": job.eligibility_reason, "eligibility_evidence": job.eligibility_evidence or [],
            "india_check": _policy_checks(job).get("india", {}),
            "reasons": _blocked(job),
            "note": ("Eligibility is confirmed only from the employer's own posting or statement. Find the "
                     "employer's posting and re-check, or dismiss the job; it is never marked eligible by hand."),
        })
    return sorted(items, key=lambda item: -item["score"])


def _packet_ref(application: Application) -> dict[str, Any]:
    job = application.job
    form = dict((application.answers or {}).get("_ats_form") or {})
    return {
        "application_id": application.id, "job_id": application.job_id, "channel": application.channel,
        "status": application.status, "company": job.company if job else "", "title": job.title if job else "",
        "score": job.score if job else 0, "application_url": application.application_url,
        "recipient": application.recipient, "next_action": application.next_action,
        "ats_provider": form.get("provider", ""), "ats_fetch_status": form.get("fetch_status", ""),
        "blocking_questions": list(form.get("blocking") or []),
        "question_counts": dict(form.get("counts") or {}),
    }


def build_decision_queue(session: Session, settings: Settings | None = None,
                         now: datetime | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    now = now or datetime.now(UTC)
    jobs = [job for job in session.scalars(select(Job).order_by(Job.score.desc(), Job.id)).all()
            if not _owner_decision(job, now) and job.pipeline_status not in {"SUBMITTED", "INTERVIEW", "OFFER", "CLOSED"}]
    applications = session.scalars(select(Application).order_by(Application.id)).all()
    sections: dict[str, list[dict[str, Any]]] = {name: [] for name in SECTIONS}
    stale_packets: list[tuple[Application, dict[str, Any]]] = []
    refs: dict[int, dict[str, Any]] = {}
    for application in applications:
        ref = refs[application.id] = _packet_ref(application)
        ref["identity_problems"] = []
        if application.channel in OFFICIAL_CHANNELS and application.status in {"AWAITING_APPROVAL", "APPROVED"}:
            ref["identity_problems"] = current_identity_problems(session, application, now=now)
            if ref["identity_problems"]:
                stale_packets.append((application, ref))
    sections["identity"] = _identity_section(jobs, session, settings, stale_packets)
    sections["eligibility"] = _eligibility_section(jobs, settings)
    attempt_apps: set[int] = set()
    for attempt in unresolved_attempts(session):
        attempt_apps.add(attempt.application_id)
        application = session.get(Application, attempt.application_id)
        sections["attempts"].append({
            "kind": "application_attempt", **(_packet_ref(application) if application else {}),
            "attempt": attempt_payload(attempt, events=attempt_events(session, attempt.id)),
            "note": ("The form was handed to you; it may have been submitted. Check your email or the employer's "
                     "portal, then record whether you submitted it. Nothing is retried until you do."),
        })
    for application in applications:
        ref = refs[application.id]
        if application.status == "AWAITING_APPROVAL":
            sections["packets"].append({"kind": "packet_review", **ref})
        if application.channel not in OFFICIAL_CHANNELS:
            continue
        if application.status in {"AWAITING_APPROVAL", "APPROVED"} and ref["blocking_questions"]:
            sections["missing_answers"].append({"kind": "missing_answers", **ref})
        if (application.status == "APPROVED" and not ref["blocking_questions"] and not ref["identity_problems"]
                and application.id not in attempt_apps and active_attempt(session, application.id) is None):
            sections["awaiting_submission"].append({
                "kind": "awaiting_submission", **ref,
                "note": ("Approved. Run the form assistant on your computer: it re-checks the employer's identity "
                         "and the vacancy, fills an offline copy for reference (it cannot send anything) and hands "
                         "the attempt to you; you submit in your own browser and record it here."),
            })
        if application.status in {"MANUAL_ACTION_REQUIRED", "FAILED"} and application.id not in attempt_apps:
            sections["attempts"].append({
                "kind": "manual_completion", **ref,
                "form_runs": list((application.result or {}).get("form_runs") or [])[-3:],
            })
    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "counts": {name: len(items) for name, items in sections.items()},
        "sections": sections,
        "verified_employers": _verified_employers(session, applications),
    }


def _verified_employers(session: Session, applications: list[Application]) -> list[dict[str, Any]]:
    """Employers whose verified identity the owner's open packets rely on (for review or revocation)."""
    open_statuses = {"DRAFT_READY", "AWAITING_APPROVAL", "APPROVED", "MANUAL_ACTION_REQUIRED"}
    companies: dict[str, dict[str, Any]] = {}
    for application in applications:
        job = application.job
        if job is None or application.status not in open_statuses:
            continue
        key = company_key(job.company)
        entry = companies.setdefault(key, {"company": job.company, "company_key": key, "packets": []})
        entry["packets"].append({"application_id": application.id, "status": application.status,
                                 "title": job.title, "channel": application.channel})
    items = []
    for entry in companies.values():
        identity = identity_snapshot(session, entry["company"])
        if identity.get("status") == "verified":
            items.append({**entry, "identity": identity})
    return sorted(items, key=lambda item: item["company"].casefold())


def decision_counts(session: Session, settings: Settings | None = None) -> dict[str, int]:
    return build_decision_queue(session, settings)["counts"]


# --------------------------------------------------------------------------- funnel
def build_funnel(session: Session, settings: Settings | None = None, *, days: int | None = None,
                 now: datetime | None = None) -> dict[str, Any]:
    """Counts of where discovered jobs stop, from the recorded gate evidence (no re-evaluation)."""
    settings = settings or get_settings()
    now = now or datetime.now(UTC)
    query = select(Job)
    runs = select(func.coalesce(func.sum(SourceRun.duplicates), 0))
    if days:
        cutoff = (now - timedelta(days=days)).replace(tzinfo=None)
        query = query.where(Job.created_at >= cutoff)
        runs = runs.where(SourceRun.started_at >= cutoff) if hasattr(SourceRun, "started_at") else runs
    jobs = session.scalars(query).all()
    job_ids = {job.id for job in jobs}
    official = [application for application in session.scalars(
        select(Application).where(Application.channel.in_(sorted(OFFICIAL_CHANNELS)))).all()
        if application.job_id in job_ids]
    reasons: Counter[str] = Counter()
    counts = Counter()
    for job in jobs:
        gates = _gates(job)
        eligibility = normalize_eligibility(job.eligibility_status)
        if (job.metadata_json or {}).get("duplicate_posting"):
            counts["duplicate_posting"] += 1
        if job.official_vacancy_status == "closed" or job.pipeline_status == "CLOSED":
            counts["closed"] += 1
        if gates and _identity_unverified(job):
            counts["unverified_employer"] += 1
        if eligibility == EligibilityStatus.INELIGIBLE.value:
            counts["india_ineligible"] += 1
        elif eligibility == EligibilityStatus.UNKNOWN_REQUIRES_REVIEW.value:
            counts["unknown_eligibility"] += 1
        experience = _experience_failure(job)
        if experience:
            counts["experience_policy"] += 1
            counts[f"experience_policy_{experience}"] += 1
        if _strong(job, settings):
            counts["strong_match"] += 1
        if gates.get("decision"):
            counts[f"gate_{gates['decision']}"] += 1
        for reason in _blocked(job):
            reasons[reason.split(":", 1)[0][:80] if reason.startswith("Candidate policy") else reason[:80]] += 1
    merged = int(session.scalar(runs) or 0)
    statuses = Counter(application.status for application in official)
    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "window_days": days,
        "counts": {
            "discovered": len(jobs),
            "duplicate": counts["duplicate_posting"] + merged,
            "closed": counts["closed"],
            "unverified_employer": counts["unverified_employer"],
            "india_ineligible": counts["india_ineligible"],
            "unknown_eligibility": counts["unknown_eligibility"],
            "experience_policy_failure": counts["experience_policy"],
            "strong_match": counts["strong_match"],
            "packets_prepared": len(official),
            "packets_awaiting_approval": statuses.get("AWAITING_APPROVAL", 0),
        },
        "detail": {
            "duplicate_same_posting": counts["duplicate_posting"],
            "duplicate_listings_merged_at_ingestion": merged,
            "experience_policy_hard": counts["experience_policy_hard"],
            "experience_policy_review": counts["experience_policy_review"],
            "gate_pass": counts["gate_pass"], "gate_review": counts["gate_review"],
            "gate_reject": counts["gate_reject"],
            "packets_by_status": dict(sorted(statuses.items())),
            "top_blocked_reasons": reasons.most_common(15),
        },
        "note": ("Categories overlap: a job can fail several gates. Counts come from the recorded gate evidence; "
                 "no rule is relaxed to produce them."),
    }
