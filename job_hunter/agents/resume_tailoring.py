from __future__ import annotations

from job_hunter.agents.base import AgentService
from job_hunter.config import get_settings
from job_hunter.cv_tailor import (
    merge_wrapped_lines,
    tailor_cv,
    verify_tailored_cv,
    write_tailored_cv,
)
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus


class ResumeTailoringAgent(AgentService):
    agent_name = "ResumeTailoringAgent"
    description = (
        "Builds a job-specific CV (Markdown/DOCX/PDF) by reordering and prioritising verified CV "
        "content only; the original CV is never modified and every line is traced back to it."
    )

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        job = self.job(message)
        profile = self.profile(message)
        match = dict(job.get("match_details") or {})
        matched = [str(item) for item in match.get("matched_skills", [])]
        write_files = bool(message.payload.get("write_files", False))
        cv = tailor_cv(profile, job, match)
        truth = verify_tailored_cv(cv, profile)
        selected = [
            bullet for role in cv.experience for bullet in role["bullets"][:2]
        ][:5] or merge_wrapped_lines(
            [b for role in profile.get("experience") or [] for b in role.get("bullets", [])]
        )[:3]
        data = {
            "resume_variant": "tailored" if write_files else "selection_only",
            "source_resume_path": (profile.get("profile_sources") or [{}])[0].get("relative_path", ""),
            "source_resume_sha256": (profile.get("profile_sources") or [{}])[0].get("sha256", ""),
            "matched_skills": matched,
            "key_skills": cv.key_skills,
            "selected_verified_bullets": selected,
            "changes": cv.changes,
            "truth_check": truth,
            "material_change": bool(truth["content_removed"] or cv.changes.get("content_added")),
            "variant_created": False,
            "files": {},
            "content_sha256": truth["rendered_sha256"],
        }
        if not truth["passed"]:
            return AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data=data,
                reason="Tailored CV failed the truthfulness check; no file was written.",
            )
        if write_files:
            job_id = job.get("id") or "adhoc"
            directory = get_settings().tailored_cv_dir / f"job_{job_id}"
            stem = f"cv_job{job_id}_{truth['rendered_sha256'][:10]}"
            files = write_tailored_cv(cv, directory, stem)
            data["files"] = files
            data["variant_created"] = True
        return AgentOutcome(
            status=TaskStatus.COMPLETED,
            data=data,
            reason=(
                "Tailored CV written (reordered verified content only)."
                if write_files
                else "Selected verified CV evidence for this role; no file written."
            ),
        )
