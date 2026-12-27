---
tags: [hub, status/needs-setup]
---
# Deployment status

| Where | What runs |
|---|---|
| **Live app (Docker)** | Older Phase 2 code (containers up for about 5–6 days). It has none of the API sign-in, the Phase B decision queue, the network-isolated form assistant or the live identity checks. |
| Branch `feature/p0-autonomy-hardening` | All hardening and Phase B, committed (`2f1b364`). |
| Branch `feature/autonomy-l4` | The autonomy work: resume auto-tailoring (`9c52d01`), Lever/Ashby adapters and Adzuna (merged from Codex). Tested together, not deployed. |

Deploying the new code needs a database backup and a migration (see `docs/DEPLOYMENT.md`).
It also needs the sign-in steps in [[Credentials checklist]]. Until then, [[Dashboard]] and
[[n8n]] run the old code.

Related: [[Docker]], [[Database]], [[Start here]]
