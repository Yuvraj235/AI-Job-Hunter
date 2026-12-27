from __future__ import annotations

from job_hunter.agents.base import AgentService
from job_hunter.candidate_facts import (
    candidate_confirmed,
    link_source,
    verified_links,
    verified_value,
)
from job_hunter.config import get_settings
from job_hunter.policy import application_gate_report, is_forbidden_application_url
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus
from job_hunter.truth import candidate_confirmed_answers, validate_application_truth
from job_hunter.writing import compose_cover_letter

try:  # The ATS helpers live in the sources package.
    from job_hunter.sources.ats import detect_ats
except ImportError:  # pragma: no cover - defensive
    def detect_ats(url: str):  # type: ignore[no-redef]
        return None


def _fact_answer(profile: dict, field: str) -> dict[str, str]:
    value, source = verified_value(profile, field)
    if source in {"cv", "candidate_confirmed"}:
        return {"value": value, "source": source}
    return {
        "value": "",
        "source": "manual_required",
        "note": f"The {field.replace('_', ' ')} was not read from the CV or confirmed by you; answer personally.",
    }


def standard_answers(profile: dict, job: dict) -> dict[str, dict[str, str]]:
    """Truthful answers from the CV and the candidate's stated policy; unknowns stay manual.

    A value is labelled ``cv`` only when the import recorded that it was read from the CV
    text (``field_provenance``), or ``candidate_confirmed`` when the candidate confirmed it.
    Configured fallbacks (a default city or profile link) are never used.
    """
    confirmed = candidate_confirmed_answers(profile)
    location_value, location_source = verified_value(profile, "location")
    answers: dict[str, dict[str, str]] = {
        "full_name": _fact_answer(profile, "full_name"),
        "email": _fact_answer(profile, "email"),
        "phone": _fact_answer(profile, "phone"),
        "location": (
            {"value": location_value, "source": location_source}
            if location_source in {"cv", "candidate_confirmed"}
            else {"value": confirmed["location"], "source": "candidate_policy"}
        ),
        "current_country": {"value": confirmed["current_country"], "source": "candidate_policy"},
        "work_arrangement": {"value": confirmed["work_arrangement"], "source": "candidate_policy"},
        "highest_education": {
            "value": str((profile.get("education") or [""])[0]).split("|", 1)[0].strip(),
            "source": "cv",
        },
    }
    if "willing_to_relocate" in confirmed:
        answers["willing_to_relocate"] = {"value": confirmed["willing_to_relocate"], "source": "candidate_policy"}
    for key in ("linkedin", "github", "website"):
        source = link_source(profile, key)
        if source in {"cv", "candidate_confirmed"}:
            answers[key] = {"value": verified_links(profile)[key], "source": source}
        elif source == "unverified":
            answers[key] = {
                "value": "",
                "source": "manual_required",
                "note": "This link was not read from the CV text; confirm it personally or re-import the CV.",
            }
    # Answers the owner saved for reuse in the dashboard (decision queue); otherwise manual.
    saved = dict(candidate_confirmed(profile).get("answers") or {})
    for key in (
        "visa_sponsorship",
        "salary_expectation",
        "notice_period",
        "start_date",
        "years_of_experience",
    ):
        value = str(saved.get(key) or "").strip()
        answers[key] = (
            {"value": value, "source": "candidate_confirmed"}
            if value
            else {"value": "", "source": "manual_required", "note": "Not stated in the CV; answer personally."}
        )
    return answers


class ApplicationAgent(AgentService):
    agent_name = "ApplicationAgent"
    description = (
        "Prepares a complete application packet (official channel, tailored CV, cover letter, "
        "truthful answers, unresolved questions) behind eligibility, QA, score and platform gates. "
        "It never submits; submission is a separate, permission-guarded action."
    )

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        job = self.job(message)
        profile = self.profile(message)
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
        report = application_gate_report(
            job,
            controls,
            settings.min_application_score,
            settings.min_eligibility_confidence,
            max_vacancy_age_hours=settings.vacancy_verification_max_age_hours,
            english_only=settings.english_only,
        )
        gate_data = {
            "gate_decision": report["decision"],
            "candidate_policy": report["candidate_policy"],
            "vacancy": report["vacancy"],
        }
        if not report["ready"]:
            return AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data={
                    "application_status": "blocked",
                    "ready": False,
                    "blocked_reasons": report["reasons"],
                    "submission_attempted": False,
                    **gate_data,
                },
                reason="Application is not eligible for a prepared packet.",
            )
        application_url = str(job.get("application_url") or "")
        ats = detect_ats(application_url) if application_url else None
        tailoring = dict(message.payload.get("tailoring") or {})
        research = dict(message.payload.get("company_research") or {})
        letter = compose_cover_letter(profile, job, research)
        answers = standard_answers(profile, job)
        claim_violations = validate_application_truth(
            cover_letter=letter["text"], answers=answers, profile=profile, job=job, research=research
        )
        tailored_truth = dict(tailoring.get("truth_check") or {})
        if tailoring.get("files") and not tailored_truth.get("passed", False):
            claim_violations += [
                f"Tailored CV: {item}" for item in tailored_truth.get("violations") or ["truth check did not pass"]
            ]
        if claim_violations:
            # Any unsupported candidate claim blocks readiness; nothing is prepared or stored.
            return AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data={
                    "application_status": "blocked_truth_check",
                    "ready": False,
                    "blocked_reasons": [f"Unsupported claim: {item}" for item in claim_violations],
                    "claim_violations": claim_violations,
                    "submission_attempted": False,
                    **{**gate_data, "gate_decision": "review"},
                },
                reason="The packet contains statements that are not supported by the CV.",
            )
        unresolved = [key for key, value in answers.items() if value["source"] == "manual_required"]
        return AgentOutcome(
            status=TaskStatus.COMPLETED,
            data={
                "application_status": "prepared",
                "ready": True,
                "blocked_reasons": [],
                "submission_attempted": False,
                "dry_run": bool(controls.get("dry_run", settings.dry_run)),
                "auto_submit_enabled": bool(
                    controls.get("auto_submit_enabled", settings.auto_submit_enabled)
                ),
                "requires_human_review": True,
                "channel": "official_application_url",
                "application_url": application_url,
                "application_method": f"ats:{ats[0]}" if ats else "employer_site",
                "ats": {"provider": ats[0], "slug": ats[1]} if ats else None,
                "forbidden_platform": is_forbidden_application_url(application_url),
                "cover_letter": letter["text"],
                "cover_letter_hook": letter.get("hook"),
                "highlights": letter.get("highlights", []),
                "answers": answers,
                "unresolved_questions": unresolved,
                "claim_violations": claim_violations,
                "truth_check": {"passed": True, "violations": []},
                **gate_data,
                "tailored_cv": tailoring.get("files") or {},
                "tailored_cv_sha256": tailoring.get("content_sha256", ""),
                # Whether an applicant-tracking system can read the CV PDF; shown with the packet.
                "ats_readability": tailoring.get("ats_readability") or {},
            },
            reason="Prepared an application packet for human review; this agent never submits.",
        )
