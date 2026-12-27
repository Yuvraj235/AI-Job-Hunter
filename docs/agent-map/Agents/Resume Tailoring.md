---
tags: [agent, status/branch]
---
# Resume Tailoring

Part of [[Role 4 - Auto-applier]].

Builds a job-specific CV (PDF, DOCX, Markdown) by **reordering and selecting** your existing
CV content only. Every line is traced back to your CV, and the original is never changed.

New (committed on `feature/autonomy-l4`, not deployed yet): it runs automatically for every strong match (score ≥ 70, AI/ML
role, not ineligible). A copy lands in [[Tailored CVs folder]]. `scripts/tailor_cv.py` tailors
for any single job you give it.

- Code: `job_hunter/agents/resume_tailoring.py, job_hunter/cv_tailor.py`
- Next: [[Application Packet Agent]]
