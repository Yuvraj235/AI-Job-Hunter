---
tags: [role]
---
# Role 4: Auto-applier

| Piece | Status |
|---|---|
| [[Resume Tailoring]] | built; automatic for strong matches (not deployed yet) |
| [[Application Packet Agent]] | built |
| [[ATS question adapters]] | Greenhouse built; Lever/Ashby merged, not deployed |
| [[Attempt Ledger]] | built (prevents duplicate applications) |
| [[Offline Form Assistant]] | built (fills an offline copy; you submit) |
| [[Policy Approver]] | planned |
| [[Auto-Submitter]] | planned, separate high-risk subsystem |
| [[Shadow mode]] | planned |

```mermaid
sequenceDiagram
  participant P as Application Packet
  participant PA as Policy Approver
  participant V as Independent Verifier
  participant L as Attempt Ledger
  participant S as Auto-Submitter
  participant A as Employer ATS
  participant G as Gmail (read-only)
  P->>PA: exact request built from the approved packet
  PA->>PA: all rules pass? (eligibility, score, identity, cap...)
  PA->>V: request hash
  V->>V: fresh, independent re-check
  V-->>L: passing record (valid 10 min)
  L->>L: reserve; no duplicate for this posting
  L->>S: go (only in live mode)
  S->>A: one request, exactly the approved bytes
  A-->>S: response
  G-->>L: confirmation email matches
  L->>L: submitted_confirmed or uncertain (then you)
```

Forms with a CAPTCHA, a login or a multi-step wizard always come to you.
