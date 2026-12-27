---
tags: [system, status/built]
---
# Safety gates

All must pass before a packet is prepared:
- confirmed India eligibility (confidence ≥ 0.8);
- QA pass;
- score ≥ 70;
- an AI/ML target role;
- no disqualifiers;
- a verified application URL that is not LinkedIn/Indeed;
- the vacancy is not closed;
- the emergency stop is off;
- daily capacity remains.

A high score never overrides eligibility.
- Code: `job_hunter/policy.py` (`evaluate_application_gates`)
- Checked by: [[Application Packet Agent]]; re-checked by [[Independent Verifier]]
