---
tags: [agent, status/built]
---
# India Eligibility

Part of [[Role 2 - Filter]].

Classifies each job as ELIGIBLE_CONFIRMED / ELIGIBLE_CONTRACTOR / ELIGIBLE_EOR / INELIGIBLE /
UNKNOWN_REQUIRES_REVIEW, with the quote, URL, confidence and date. "India" is confirmed only
when the posting or the employer explicitly supports it. Unknown stays blocked.

- Code: `job_hunter/agents/eligibility.py`
- Uses evidence from: [[Company Website Intelligence]]
- Next: [[CV Matching]], [[Safety gates]]
