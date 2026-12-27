---
tags: [system, status/built]
---
# Attempt Ledger

A durable record of every application attempt, `reserve → handoff → outcome`, so nothing is
ever submitted twice. There is one active claim per posting. An `uncertain` attempt blocks
retries until you resolve it.
- Code: `job_hunter/application_attempts.py`
- Used by: [[Offline Form Assistant]], [[Auto-Submitter]] (planned)
