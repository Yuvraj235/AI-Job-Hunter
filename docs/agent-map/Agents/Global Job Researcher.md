---
tags: [agent, status/built]
---
# Global Job Researcher

Part of [[Role 1 - Researcher]].

Fetches the permitted [[Job sources]] and discovered ATS boards. It keeps AI/ML roles,
prioritises them and takes up to 100 per scan in round-robin across sources, recording each
source's health. Network agent, 2 attempts.

- Code: `job_hunter/agents/global_research.py`
- Next: [[Company Website Intelligence]], [[Startup Hunter]]
- Writes to: [[Database]]
