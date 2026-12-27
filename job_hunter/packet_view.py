"""One packet, laid out for the dashboard's packet view: the job, the CV and letter, the second
reviewer, the ATS check, the verifier and interview prep, and the steps it has passed.

Read-only: it reads stored results and owner-only files under the private data directory and never
fetches, writes or sends anything. Text from postings and company sites stays untrusted data; the
dashboard renders it escaped.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from job_hunter.models import Application, TailoredCV, VerificationRecord

ELIGIBLE = {"ELIGIBLE_CONFIRMED", "ELIGIBLE_CONTRACTOR", "ELIGIBLE_EOR"}
EMAIL_CHANNELS = {"local_email_draft", "speculative_email"}
APPROVED_OR_LATER = {"APPROVED", "SENDING", "SEND_UNCERTAIN", "SENT", "SUBMITTED", "INTERVIEW", "OFFER"}
SUBMITTED = {"SENT", "SUBMITTED", "INTERVIEW", "OFFER"}
MAX_TEXT = 60_000


def _private_text(private_dir: Path, relative: str | Path | None, limit: int = MAX_TEXT) -> str:
    """An owner file's text, only if it resolves inside the private directory ("" otherwise)."""
    if not relative:
        return ""
    root = private_dir.resolve()
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")[:limit]


def _step(key: str, label: str, state: str, detail: str = "") -> dict[str, str]:
    return {"key": key, "label": label, "state": state, "detail": detail}


def _interview_prep(private_dir: Path, job_id: int) -> dict[str, Any] | None:
    folder = Path("interview_prep") / f"job_{job_id}"
    raw = _private_text(private_dir, folder / "prep.json", limit=2_000_000)
    if not raw:
        return None
    try:
        pack = json.loads(raw)
    except ValueError:
        return None
    return {
        "created_at": pack.get("created_at", ""), "stage": pack.get("stage", ""),
        "questions": len(pack.get("questions") or []), "gaps": list(pack.get("gaps") or []),
        "questions_to_ask": list(pack.get("questions_to_ask") or [])[:6],
        "markdown": _private_text(private_dir, folder / "prep.md"),
    }


def _verification(session: Session, application_id: int) -> dict[str, Any] | None:
    from job_hunter.verification.service import record_summary

    record = session.scalar(select(VerificationRecord).where(
        VerificationRecord.entity_type == "application", VerificationRecord.entity_id == str(application_id),
    ).order_by(VerificationRecord.id.desc()).limit(1))
    return record_summary(record) if record is not None else None


def packet_view(session: Session, application: Application, *, private_dir: Path,
                min_score: int = 70) -> dict[str, Any]:
    job = application.job
    result = dict(application.result or {})
    review = dict(result.get("review") or {})
    tailoring = dict(result.get("tailoring") or {})
    readability = dict(tailoring.get("ats_readability") or {})
    coverage = dict(review.get("coverage") or {})
    tailored = session.get(TailoredCV, application.tailored_cv_id) if application.tailored_cv_id else None
    verification = _verification(session, application.id)
    is_email = application.channel in EMAIL_CHANNELS
    match = dict(job.match_details or {})

    cv_markdown = _private_text(private_dir, tailored.markdown_path) if tailored else ""
    truth = dict((tailored.truth_check if tailored else None) or tailoring.get("truth_check") or {})
    letter_text = (application.body if is_email else application.cover_letter) or ""

    verdict = str(review.get("verdict") or "")
    ats_status = str(readability.get("status") or "")
    verified = (verification or {}).get("verdict", "")
    eligible = job.eligibility_status in ELIGIBLE
    if is_email:
        tailored_state = "done" if letter_text else "waiting"
    elif tailored is None:
        tailored_state = "waiting"
    else:
        tailored_state = "done" if truth.get("passed") and letter_text else "blocked" if not truth.get("passed") else "waiting"
    steps = [
        _step("found", "Found", "done", job.source or ""),
        _step("fit", "Fit and India check",
              "done" if eligible and (job.score or 0) >= min_score else "blocked",
              f"{job.score}/100 · {job.eligibility_status}"),
        _step("tailored", "Email written" if is_email else "CV and letter tailored", tailored_state,
              "truth check passed" if truth.get("passed") else ""),
        _step("review", "Second review",
              {"pass": "done", "pass_with_notes": "done", "hold": "blocked"}.get(verdict, "waiting"),
              verdict.replace("_", " ")),
        _step("ats", "ATS check",
              "done" if ats_status == "pass" else "blocked" if ats_status == "fail" else
              "done" if is_email else "waiting",
              "not needed for an email" if is_email else ats_status),
        _step("verified", "Verifier",
              "done" if verified == "pass" else "blocked" if verified in {"hold", "reject"} else "waiting",
              f"{verified} ({verification['mode']})" if verification else "not run yet"),
        _step("approved", "Your approval", "done" if application.status in APPROVED_OR_LATER else "waiting",
              application.status),
        _step("submitted", "Sent" if is_email else "Submitted",
              "done" if application.status in SUBMITTED or application.submitted_at or application.sent_at
              else "waiting"),
        _step("interview", "Interview",
              "done" if job.pipeline_status in {"INTERVIEW", "OFFER"} else "waiting", job.pipeline_status),
    ]
    return {
        "application_id": application.id,
        "channel": application.channel,
        "status": application.status,
        "job": {
            "id": job.id, "title": job.title, "company": job.company, "location": job.location,
            "score": job.score, "band": match.get("band", ""), "explanation": match.get("explanation", ""),
            "eligibility_status": job.eligibility_status,
            "eligibility_confidence": job.eligibility_confidence,
            "eligibility_quote": (job.eligibility_details or {}).get("evidence_quote", ""),
            "application_url": application.application_url or job.application_url,
            "pipeline_status": job.pipeline_status,
        },
        "documents": {
            "cv": {"available": bool(cv_markdown), "markdown": cv_markdown,
                   "version": tailored.version if tailored else None,
                   "truth_check_passed": bool(truth.get("passed")),
                   "pdf_available": bool(tailored and tailored.pdf_path)},
            "letter": {"kind": "email" if is_email else "cover_letter", "text": letter_text,
                       "subject": application.subject or "", "recipient": application.recipient or ""},
        },
        "review": {"verdict": verdict, "issues": list(review.get("issues") or []),
                   "notes": list(review.get("notes") or []), "revisions": list(review.get("revisions") or []),
                   "reviewer": review.get("reviewer", "")},
        "ats": {key: readability.get(key) for key in
                ("status", "extractor", "pages", "characters", "checked", "missing", "problems", "warnings")},
        "experience": {
            "prominent": list(coverage.get("prominent") or []),
            "lower_down": list(coverage.get("buried") or []),
            "left_out": list(coverage.get("gaps") or []),
            "coverage": coverage.get("coverage"),
        },
        "verification": verification,
        "interview_prep": _interview_prep(private_dir, job.id),
        "steps": steps,
        "steps_done": sum(1 for step in steps if step["state"] == "done"),
    }
