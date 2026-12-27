---
tags: [system, status/planned]
---
# Supervisor checks

Built: the [[Missed-scan catch-up]] (runs a scan the Mac slept through and alerts you).

Planned for [[Role 6 - Supervisor]]:
- `GET /api/v1/health/agents`: per-agent last run, failures and anomalies;
- **circuit breakers**: 2 failed submits, a confirmation mismatch, a verifier hold spike or
  0 jobs found → automatic emergency stop;
- one [[n8n]] workflow per role, plus an error workflow;
- a daily digest: found, applied, held and why.
