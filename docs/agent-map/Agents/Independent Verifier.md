---
tags: [agent, status/planned]
---
# Independent Verifier

Part of [[Role 3 - Verifier]].

Fetches fresh evidence itself, without reusing the checked agent's data, and checks:
- the official vacancy;
- the exact eligibility quote, verbatim on the live page;
- that the vacancy is still open;
- the ATS destination against the [[Employer Identity Registry]];
- duplicates, via the [[Attempt Ledger]] and Gmail confirmations;
- every candidate fact used in the CV and answers.

Anything it cannot establish is **held** for you. Its passing record (same content hash, under
10 minutes old) is required by [[Auto-Submitter]] and by [[Gmail]] sending.

- Code: `job_hunter/agents/verification.py (planned)`
- Design: `docs/VERIFIER_DESIGN.md` (next), reviewed by [[Codex]]
