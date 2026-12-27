---
tags: [source, status/branch]
---
# ATS question adapters

They read a job's application questions and map each one to a verified answer. Consent and
demographic questions are always left to you.
- Greenhouse: built (public Job Board API).
- Lever and Ashby: merged into `feature/autonomy-l4` (not deployed). Their public APIs do not publish the
  questions, so these adapters map questions read by the [[Offline Form Assistant]].
- Code: `job_hunter/ats_adapters/`
- Used by: [[Application Packet Agent]]
