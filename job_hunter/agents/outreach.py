from __future__ import annotations

from typing import Any

from job_hunter.agents.base import AgentService
from job_hunter.config import get_settings
from job_hunter.llm import LLMError, choose_index, get_provider
from job_hunter.outreach_policy import contact_on_verified_employer, outreach_block_reasons
from job_hunter.policy import is_confirmed_eligible
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus
from job_hunter.truth import validate_outreach
from job_hunter.writing import check_claims, company_hook_candidates, compose_outreach

#: Contact hierarchy from the brief (lower is preferred).
CHANNEL_RANK = {
    "job_posting_contact": 1,
    "official_recruitment_email": 1,
    "official_careers_contact": 2,
    "talent_acquisition": 3,
    "recruiter": 4,
    "founder_cto": 5,
    "contact_form": 6,
    "generic_company_contact": 1,  # pre-Phase-2 name for careers@/jobs@ addresses on the site
}


def rank_contacts(contacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ranked = []
    for contact in contacts:
        channel = str(contact.get("channel_type") or contact.get("source_type") or "")
        if channel not in CHANNEL_RANK:
            continue
        ranked.append({**contact, "channel_type": channel, "rank": CHANNEL_RANK[channel]})
    ranked.sort(key=lambda item: (item["rank"], -float(item.get("confidence") or 0)))
    return ranked


class RecruiterOutreachAgent(AgentService):
    agent_name = "RecruiterOutreachAgent"
    description = (
        "Drafts a company-specific recruitment email for the best verified channel in the contact "
        "hierarchy, quoting the employer's own site. Never guesses addresses and never sends."
    )

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        job = self.job(message)
        profile = self.profile(message)
        research = dict(message.payload.get("company_research") or {})
        mode = str(message.payload.get("mode") or "vacancy")
        metadata = dict(job.get("metadata") or {})
        company = str(job.get("company") or research.get("company") or "")

        if mode == "vacancy" and not is_confirmed_eligible(str(job.get("eligibility_status") or "")):
            return AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data={"draft_created": False, "status": "eligibility_unconfirmed"},
                reason="Outreach is blocked until India work eligibility is explicitly confirmed.",
            )
        if mode == "speculative" and research.get("speculative_status") not in {"accepted", "invited"}:
            return AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data={"draft_created": False, "status": "speculative_not_invited"},
                reason="The employer does not publicly invite speculative applications; nothing was drafted.",
            )

        settings = get_settings()
        blocked = outreach_block_reasons(
            job,
            mode=mode,
            min_eligibility_confidence=settings.min_eligibility_confidence,
            english_only=settings.english_only,
            max_vacancy_age_hours=settings.vacancy_verification_max_age_hours,
        )
        if blocked:
            # Hard-rejected, irrelevant, quality-rejected or review-only jobs get no draft at all.
            return AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data={"draft_created": False, "status": "outreach_gate_blocked", "blocked_reasons": blocked},
                reason="Outreach is not permitted for this job: " + "; ".join(blocked[:3]),
            )

        contacts = list(message.payload.get("contacts") or []) + list(research.get("contacts") or [])
        if metadata.get("recruiting_email"):
            contacts.append(
                {
                    "email": metadata["recruiting_email"],
                    "evidence_url": metadata.get("recruiting_email_evidence_url") or job.get("source_url", ""),
                    "source_type": "job_posting_contact",
                    "channel_type": "job_posting_contact",
                    "confidence": 0.9,
                }
            )
        # Only contacts the verified employer itself published: the evidence page is on the
        # verified employer domain or verified ATS board, or the address is on a verified domain.
        # A contact from research of a job source's claimed company URL is never used.
        ranked = [
            item for item in rank_contacts(contacts) if item.get("email") and contact_on_verified_employer(item, job)
        ]
        if not ranked:
            forms = [
                form for form in research.get("contact_forms") or [] if form.get("appropriate_for_recruitment")
            ]
            status = "contact_form_available" if forms else "no_verified_recruiting_contact"
            return AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data={
                    "draft_created": False,
                    "status": status,
                    "contact_form_url": forms[0]["url"] if forms else "",
                },
                reason=(
                    "No published recruiting email; an appropriate official form exists for the form assistant."
                    if forms
                    else "No recruiting email or appropriate form was published by the employer; no address was guessed. Saved for later."
                ),
            )
        contact = ranked[0]
        hook = None
        hook_choice = "deterministic"
        if get_settings().llm_provider != "none":
            candidates = company_hook_candidates(research, job, profile)
            try:
                index = await choose_index(
                    get_provider(),
                    f"Which sentence best shows what {company} builds, for a {job.get('title') or 'AI/ML'} candidate?",
                    [item["quote"] for item in candidates],
                )
            except LLMError:
                index = None
            if index is not None:
                hook, hook_choice = candidates[index], f"llm:{get_settings().llm_provider}"
        draft = compose_outreach(
            profile, company, research, contact, job=job if mode == "vacancy" else None, mode=mode, hook=hook
        )
        if draft is None:
            return AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data={"draft_created": False, "status": "no_verified_company_research"},
                reason="No verified sentence about the company's own work was found, so no tailored message was drafted.",
            )
        sources = [str(job.get("description") or ""), draft["hook"]["quote"]]
        violations = check_claims(draft["body"], profile=profile, sources=sources)
        hook_research = {**research, "evidence": [*list(research.get("evidence") or []), {
            "url": draft["hook"]["url"], "claim": draft["hook"]["quote"]}]} if draft["hook"]["source"] != "job_posting" else research
        violations += [
            item for item in validate_outreach(
                draft["body"], profile=profile, company=company, research=hook_research,
                job=job if mode == "vacancy" else None, mode=mode, contact_name=str(contact.get("name") or ""),
            ) if item not in violations
        ]
        if violations:
            return AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data={"draft_created": False, "status": "claim_check_failed", "violations": violations},
                reason="The draft contained statements not traceable to the CV or cited sources.",
            )
        evidence_source = "job_posting" if contact["channel_type"] == "job_posting_contact" else "company_website"
        return AgentOutcome(
            status=TaskStatus.COMPLETED,
            data={
                "draft_created": True,
                "status": "local_draft_ready",
                "mode": mode,
                "to": contact["email"],
                "contact_name": contact.get("name", ""),
                "channel_type": contact["channel_type"],
                "channel_rank": contact["rank"],
                "subject": draft["subject"],
                "body": draft["body"],
                "evidence_url": contact.get("evidence_url", ""),
                "evidence_used": draft["evidence_used"],
                "company_hook": draft["hook"],
                "hook_selected_by": hook_choice,
                "gmail_sent": False,
            },
            evidence=[
                {
                    "url": contact.get("evidence_url", ""),
                    "claim": (
                        "Recruiting contact was explicitly listed in the job posting."
                        if evidence_source == "job_posting"
                        else f"Recruiting contact ({contact['channel_type']}) was published on the official company website."
                    ),
                    "source": evidence_source,
                },
                {"url": draft["hook"]["url"], "claim": draft["hook"]["quote"], "source": draft["hook"]["source"]},
            ],
            reason="Created a company-specific local draft only. Sending requires EMAIL_SEND_ENABLED, no dry run and a human approval.",
        )
