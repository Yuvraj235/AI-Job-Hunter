---
tags: [agent, status/built]
---
# Application Packet Agent

Part of [[Role 4 - Auto-applier]].

For jobs that pass every [[Safety gates]] check, it prepares the packet: official channel, ATS
detection, a claim-checked cover letter and truthful answers. Unresolved questions are listed
for you. It never submits.

- Code: `job_hunter/agents/application.py`
- Uses: [[Resume Tailoring]], [[ATS question adapters]]
- Next: [[Offline Form Assistant]] (today), [[Policy Approver]] → [[Auto-Submitter]] (planned)
