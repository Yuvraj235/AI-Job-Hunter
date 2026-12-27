---
tags: [system, status/built]
---
# Python API

FastAPI service in [[Docker]] (http://localhost:8000). It holds the typed agent logic,
policy enforcement, persistence and exports. In the new code, the [[Dashboard]] signs in with
the owner password, and automation uses scoped service tokens.
- Code: `job_hunter/api.py`
- Runs: [[Orchestrator]]; guarded by [[Permission Guard]]
