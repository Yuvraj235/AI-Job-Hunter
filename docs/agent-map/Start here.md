---
tags: [hub]
---
# Job Hunter: how the agents work together

Open **Graph view** (left ribbon, or Cmd+G) to see the whole network. Node colours:

| Colour | Meaning |
|---|---|
| purple | your six roles |
| red | needs your setup (a login or a key) |
| orange | planned, not built yet |
| blue | built and merged on a branch, not deployed yet |
| green | built and in the code |

Status as of 2026-12-08. See [[Deployment status]]: the live app still runs older code.

## Your six roles
1. [[Role 1 - Researcher]]: finds jobs and companies
2. [[Role 2 - Filter]]: fit and India eligibility
3. [[Role 3 - Verifier]]: independent second check
4. [[Role 4 - Auto-applier]]: tailored CV and application
5. [[Role 5 - HR emailer]]: emails when there is no portal
6. [[Role 6 - Supervisor]]: watches everything

## The daily flow

```mermaid
flowchart LR
  N8N["n8n schedule<br/>08:00 IST"] --> API["Python API"]
  API --> ORCH["Orchestrator"]
  SRC[("Job sources")] --> GJR["Global Job Researcher"]
  ORCH --> GJR
  GJR --> CWI["Company Website<br/>Intelligence"]
  GJR --> SH["Startup Hunter"]
  CWI --> ELIG["India Eligibility"]
  SH --> MATCH
  ELIG --> MATCH["CV Matching"]
  MATCH --> QA["Quality Assurance"]
  QA --> TAIL["Resume Tailoring"]
  TAIL --> CVS[/"Tailored CVs folder"/]
  QA --> GATES{"Application<br/>gates"}
  GATES --> PKT["Application Packet"]
  PKT --> YOU["You submit in<br/>your own browser"]
  PKT --> VER["Independent Verifier"]
  VER --> AUTO["Auto-Submitter"]
  AUTO --> ATS[("Employer ATS")]
  QA --> OUT["Recruiter Outreach"]
  OUT --> VER
  VER --> GMAIL[("Gmail")]
  GMAIL --> INBOX["Inbox Reader"]
  INBOX --> VER
  ORCH --> DB[("Database")]
  DB --> DASH["Dashboard"]
  DB --> XLS["Excel workbook"]
  SUP["Supervisor checks"] -.watches.-> ORCH

  classDef built fill:#2e7d32,color:#fff,stroke:#1b5e20
  classDef branch fill:#1565c0,color:#fff,stroke:#0d47a1
  classDef planned fill:#ef6c00,color:#fff,stroke:#e65100
  classDef setup fill:#c62828,color:#fff,stroke:#b71c1c
  class N8N,API,ORCH,SRC,GJR,CWI,SH,ELIG,MATCH,QA,GATES,PKT,YOU,DB,DASH,XLS built
  class TAIL,CVS branch
  class VER,AUTO,INBOX,SUP planned
  class GMAIL,OUT setup
```

Every arrow that leaves the computer (to an employer, to Gmail) passes the [[Permission Guard]].
Nothing is submitted or sent today: every outbound switch is off.

## Also
- [[Credentials checklist]]: every login and key, with links
- [[Job sources]], [[Safety gates]], [[Shadow mode]]
- Development helpers: [[Codex]], [[Claude Code dev agents]]
