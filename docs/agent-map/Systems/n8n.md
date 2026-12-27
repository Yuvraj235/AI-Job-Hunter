---
tags: [system, status/needs-setup]
---
# n8n

The conductor (Community Edition, in [[Docker]]), at http://localhost:5678. Today it runs one
workflow, `n8n/workflows/daily-discovery.json`, at 08:00 IST on weekdays:
1. health check;
2. **safety preflight** (stops the run if any outbound switch is on);
3. scan;
4. summary;
5. decision funnel.

It calls the [[Python API]]; the decisions stay in Python. A run missed while the Mac slept is
made up by the [[Missed-scan catch-up]]. Planned: one workflow per role, an
error workflow and a daily digest (see [[Supervisor checks]]).
Setup: the "Job Hunter API token" credential at the next deployment ([[Credentials checklist]]).
