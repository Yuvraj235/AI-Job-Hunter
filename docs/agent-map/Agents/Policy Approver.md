---
tags: [agent, status/planned]
---
# Policy Approver

Part of [[Role 4 - Auto-applier]].

Replaces your approval click with a **recorded** rule-based approval (`approved_by =
policy:v1`). It approves only when every rule passes:
- ELIGIBLE_CONFIRMED with confidence ≥ 0.8;
- score ≥ 80;
- live identity;
- every question answered from verified facts;
- the vacancy is open;
- no application to that company in 30 days;
- the daily cap has room;
- the emergency stop is off;
- a passing verifier record.

- Code: `planned (job_hunter/permissions.py, job_hunter/policy.py)`
- Used by: [[Auto-Submitter]], [[Recruiter Outreach]]
- Extends: [[Permission Guard]]
