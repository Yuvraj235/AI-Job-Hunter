---
tags: [system, status/built]
---
# Permission Guard

Every external action goes through it: the safety switches (`DRY_RUN=true`, every send/submit
switch false), the **emergency stop**, the daily cap and a valid approval for the exact
content hash.
- Code: `job_hunter/permissions.py`
- Planned extension: [[Policy Approver]]
