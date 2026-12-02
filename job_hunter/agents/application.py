from __future__ import annotations

from job_hunter.agents.base import AgentService
from job_hunter.config import get_settings
from job_hunter.policy import evaluate_application_gates, is_forbidden_application_url
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus
from job_hunter.writing import check_claims, compose_cover_letter

try:  # The ATS helpers live in the sources package.
    from job_hunter.sources.ats import detect_ats
except ImportError:  # pragma: no cover - defensive
    def detect_ats(url: str):  # type: ignore[no-redef]
        return None


def standard_answers(profile: dict, job: dict) -> dict[str, dict[str, str]]:
    """Truthful answers from the CV and the candidate's stated policy; unknowns stay manual."""
    links = profile.get("links") or {}
    answers: dict[str, dict[str, str]] = {
        "full_name": {"value": str(profile.get("full_name") or ""), "source": "cv"},
        "email": {"value": str(profile.get("email") or ""), "source": "cv"},
        "phone": {"value": str(profile.get("phone") or ""), "source": "cv"},
        "location": {"value": str(profile.get("location") or ""), "source": "cv"},
        "current_country": {"value": "India", "source": "candidate_policy"},
        "willing_to_relocate": {"value": "No", "source": "candidate_policy"},
        "work_arrangement": {"value": "Remote from India", "source": "candidate_policy"},
        "highest_education": {
            "value": str((profile.get("education") or [""])[0]).split("|", 1)[0].strip(),
            "source": "cv",
        },
    }
    for key in ("linkedin", "github", "website"):
        if links.get(key):
            answers[key] = {"value": str(links[key]), "source": "cv"}
    for key in (
        "visa_sponsorship",
        "salary_expectation",
        "notice_period",
        "start_date",
        "years_of_experience",
    ):
        answers[key] = {
            "value": "",
            "source": "manual_required",
            "note": "Not stated in the CV; answer personally.",
        }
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
        ready, reasons = evaluate_application_gates(
            job, controls, settings.min_application_score, settings.min_eligibility_confidence
        )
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
        application_url = str(job.get("application_url") or "")
        ats = detect_ats(application_url) if application_url else None
        tailoring = dict(message.payload.get("tailoring") or {})
        research = dict(message.payload.get("company_research") or {})
        letter = compose_cover_letter(profile, job, research)
        sources = [str(job.get("description") or "")]
        if letter.get("hook"):
            sources.append(letter["hook"]["quote"])
        claim_violations = check_claims(letter["text"], profile=profile, sources=sources)
        answers = standard_answers(profile, job)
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
                "tailored_cv": tailoring.get("files") or {},
                "tailored_cv_sha256": tailoring.get("content_sha256", ""),
            },
            reason="Prepared an application packet for human review; this agent never submits.",
        )
