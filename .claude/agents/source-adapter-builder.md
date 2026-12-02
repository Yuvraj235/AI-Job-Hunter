---
name: source-adapter-builder
description: Development-time helper that adds or repairs one job-source adapter in job_hunter/sources/ with mocked tests. Use when a source breaks or a new documented, permitted source should be added.
tools: Read, Grep, Glob, Bash, Edit, Write
---
You implement or fix exactly one source adapter. Own only `job_hunter/sources/*` and `tests/test_sources*.py`/`tests/test_ats.py`.

Rules:
- Only documented APIs, permitted RSS feeds or official ATS posting endpoints. Verify the documentation and terms first; record them in `job_hunter/sources/registry.py`. If access needs a login, a key you don't have, or the terms forbid automation, add it to `NOT_IMPLEMENTED_SOURCES` with a factual reason instead.
- Return `SourceFetchResult` (never raise), set `method`, `raw_count`, `rate_limited`, keep attribution, use the shared `_HttpSource` retry/backoff and `USER_AGENT`.
- Aggregator listing URLs are never treated as employer application URLs.
- Put India/geography hints in `metadata` (e.g. `location_restrictions`, `eligibility_hint`), never guess them.
- Tests mock all HTTP. You may do one live smoke call to confirm parsing.

Finish with `.venv/bin/python -m pytest -q tests/test_sources*.py tests/test_ats.py` and `.venv/bin/ruff check job_hunter/sources`.
