from __future__ import annotations

from job_hunter.agents.base import AgentService
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus


class ResumeTailoringAgent(AgentService):
    agent_name = "ResumeTailoringAgent"
    description = (
        "Selects verified resume evidence for a role; never fabricates or edits source claims."
    )

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        job = self.job(message)
        profile = self.profile(message)
        match = dict(job.get("match_details") or {})
        matched = [str(item) for item in match.get("matched_skills", [])]
        skill_groups = profile.get("skill_groups") or {}
        relevant_groups = []
        for group, skills in skill_groups.items():
            if any(skill.casefold() in {item.casefold() for item in matched} for skill in skills):
                relevant_groups.append(group)
        experiences = profile.get("experience") or []
        projects = profile.get("projects") or []
        evidence_bullets: list[str] = []
        preferred_tokens = [item.casefold() for item in matched]
        for entry in experiences:
            for bullet in entry.get("bullets", []):
                if (
                    any(token in bullet.casefold() for token in preferred_tokens[:8])
                    and bullet not in evidence_bullets
                ):
                    evidence_bullets.append(bullet)
        project_evidence = [
            str(item)
            for item in projects
            if any(token in str(item).casefold() for token in preferred_tokens[:8])
        ]
        if not evidence_bullets and experiences:
            evidence_bullets = [
                bullet for item in experiences[:2] for bullet in item.get("bullets", [])[:1]
            ]
        chosen = (evidence_bullets + project_evidence)[:5]
        data = {
            "resume_variant": "base_resume",
            "source_resume_path": profile.get("profile_sources", [{}])[0].get("relative_path", ""),
            "matched_skills": matched,
            "relevant_skill_groups": relevant_groups,
            "selected_verified_bullets": chosen,
            "variant_created": False,
            "reason": "Only existing resume wording was selected; no resume file was changed.",
        }
        return AgentOutcome(status=TaskStatus.COMPLETED, data=data, reason=data["reason"])
