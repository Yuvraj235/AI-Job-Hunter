from __future__ import annotations

from datetime import UTC, datetime

from job_hunter.agents.base import AgentService
from job_hunter.application_review import build_tailored_cv
from job_hunter.config import get_settings
from job_hunter.cv_export import export_for_owner, write_private_manifest
from job_hunter.cv_readability import check_cv_pdf
from job_hunter.cv_tailor import (
    merge_wrapped_lines,
    verify_tailored_cv,
    write_tailored_cv,
)
from job_hunter.schemas import AgentOutcome, AgentTaskMessage, TaskStatus


class ResumeTailoringAgent(AgentService):
    agent_name = "ResumeTailoringAgent"
    description = (
        "Builds a job-specific CV (Markdown/DOCX/PDF) by reordering and prioritising verified CV "
        "content only; the original CV is never modified and every line is traced back to it. "
        "Strong matches also get a copy in the owner's visible folder (a local file copy only)."
    )

    async def execute(self, message: AgentTaskMessage) -> AgentOutcome:
        job = self.job(message)
        profile = self.profile(message)
        match = dict(job.get("match_details") or {})
        matched = [str(item) for item in match.get("matched_skills", [])]
        write_files = bool(message.payload.get("write_files", False))
        # The tailor's ranking, then the second reviewer's revision (still reorder/select only).
        cv, review_revisions = build_tailored_cv(profile, job, match)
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
            "review_revisions": review_revisions,
        }
        if not truth["passed"]:
            return AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data=data,
                reason="Tailored CV failed the truthfulness check; no file was written.",
            )
        if write_files:
            settings = get_settings()
            job_id = job.get("id") or "adhoc"
            directory = settings.tailored_cv_dir / f"job_{job_id}"
            stem = f"cv_job{job_id}_{truth['rendered_sha256'][:10]}"
            files = write_tailored_cv(cv, directory, stem)
            # Company, role and date for naming copies on the host without the database.
            write_private_manifest(directory, stem, {
                "job_id": job.get("id"),
                "company": str(job.get("company") or ""),
                "title": str(job.get("title") or ""),
                "content_sha256": truth["rendered_sha256"],
                "tailored_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "source_url": str(job.get("source_url") or ""),
                "application_url": str(job.get("application_url") or ""),
                "key_skills": cv.key_skills,
                "missing_required_not_added": list(match.get("missing_required") or []),
            })
            data["files"] = files
            data["variant_created"] = True
            # What an applicant-tracking system can read from the PDF (recorded, never edited).
            data["ats_readability"] = check_cv_pdf(files.get("pdf_path"), cv)
            data["truth_check"] = {**truth, "ats_readability": data["ats_readability"]}
            if message.payload.get("export_visible"):
                # A local copy for the owner (never a transmission); failures leave the private
                # copy and the outcome unchanged.
                data["visible_export"] = export_for_owner(
                    files,
                    company=job.get("company"),
                    role=job.get("title"),
                    content_sha256=truth["rendered_sha256"],
                    export_setting=settings.tailored_cv_export_dir,
                    private_data_dir=settings.private_data_dir,
                    job_id=job.get("id"),
                    timezone=settings.timezone,
                ).as_dict()
        readability = data.get("ats_readability") or {}
        if readability.get("status") == "fail":
            # The CV is truthful but an ATS would not read it fully: keep it, hold it for the owner.
            return AgentOutcome(
                status=TaskStatus.NEEDS_RESEARCH,
                data=data,
                reason="Tailored CV written, but its PDF failed the ATS readability check: "
                + "; ".join(readability.get("problems") or []),
            )
        return AgentOutcome(
            status=TaskStatus.COMPLETED,
            data=data,
            reason=(
                "Tailored CV written (reordered verified content only)."
                if write_files
                else "Selected verified CV evidence for this role; no file written."
            ),
        )
