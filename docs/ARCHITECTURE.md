# Architecture

YUVRAJ AI JOB HUNTER is a local-first, company-first AI/ML recruitment assistant that runs on a Mac with Docker (OrbStack). Nothing runs in the cloud. Deterministic code decides; agents do bounded work; every external action passes one permission guard.

```
                 n8n (weekday 08:00 IST)        launchd recovery job (08:30, skips if already ran)
                          │                                   │ /usr/bin/curl
                          ▼                                   ▼
 Streamlit dashboard ──► FastAPI (job_hunter/api.py) ── PermissionGuard (job_hunter/permissions.py)
   (owner sign-in)        bearer auth + scopes (auth.py)
   :8501                  :8000        │                      ▲   ▲
                                       ▼                      │   │ approvals, switches, emergency stop, daily cap
                          PersistentOrchestrator (orchestrator.py)
                                       │  typed contracts (agents/contracts.py), retries, task log
     ┌──────────────┬──────────────────┼───────────────┬──────────────────┬────────────────┐
 GlobalJob-     StartupHunter   CompanyWebsite-     IndiaEligibility   CVMatching      QualityAssurance
 Researcher                     Intelligence                           (scoring v2)
     │                                                                                      │
     └──► ResumeTailoring ──► Application ──► RecruiterOutreach ──► FollowUp ──► Reporting ┘
                                       │
                               SQLite (Docker volume) ── Excel workbook (11 sheets)
 Host-only: Playwright form assistant (scripts/form_assist.py) → asks the API for permission
```

## Components

| Layer | Technology | Notes |
| --- | --- | --- |
| API | FastAPI + Pydantic | All writes and every external action. Every route is authenticated (bearer session/service token) and authorized per action (`job_hunter/auth.py`, `ROUTE_POLICY`); Host/Origin checks against DNS rebinding and cross-site requests (`docs/SECURITY.md`) |
| Storage | SQLite + SQLAlchemy 2, Alembic | Volume `jobagent_jobhunter_db`; never migrated implicitly: the API refuses a schema that is not `SCHEMA_HEAD`, and `RUN_MIGRATIONS=1` migrates once after a verified backup (`docs/DEPLOYMENT.md`) |
| Outbound email | `outbound_email.py`, `email_dispatch.py` | The app's own validated RFC 5322 bytes via `messages.send`, serialized with withdrawal and the emergency stop; the Gmail draft is only a preview (`docs/GMAIL_SETUP.md`) |
| Employer identity | `employer_identity.py`, `domains.py` | Collision-resistant company keys; Public Suffix List (private section included) domain validation; expiring, revocable trust with propagation |
| Dashboard | Streamlit | Read-mostly; approvals and outcome entry |
| Orchestration | n8n Community Edition (primary), launchd (recovery) | See `docs/SCHEDULER.md` |
| Browser | Playwright (host) | Pre-fill and evidence; submit only when permitted |
| Reporting | OpenPyXL | `GET /api/v1/workbook` |
| Optional models | Ollama / OpenAI-compatible via `job_hunter/llm.py` | Off by default (`LLM_PROVIDER=none`) |

## Pipeline per scan

1. **Discovery** (`GlobalJobResearcher`): fetch permitted sources concurrently plus employer ATS boards discovered earlier; filter to AI/ML target roles; prioritise India-listed and target-title roles; round-robin across sources up to `DAILY_JOB_TARGET` (100). Per-source health is stored in `source_runs`.
2. **Upsert and company-first linking**: canonical fingerprint deduplication; recruiting emails stated in postings are stored with evidence; ATS boards in application URLs are registered (`ats_boards`) so the employer's own board is fetched next time; the official website is resolved only from employer-named links (never guessed).
3. **Research phase**: unique companies researched concurrently (bounded, 45 s each, cached 7 days).
4. **Per job**: startup classification → official-vacancy check on the ATS → India eligibility (with a bounded careers-page follow-up) → fit score → QA → gates.
5. **Preparation** (only when every gate passes and the daily cap allows): tailored CV (truth-checked) → application packet (cover letter, truthful answers, unresolved questions) → company-specific outreach draft for the best published contact.
6. **Speculative enquiries**: at most 5 per scan, only where the employer publicly invites them, has India/remote hiring evidence and a published recruitment channel.
7. **Follow-ups** for confirmed submissions/sends; **reporting**; audit event.

## Status model

`jobs.pipeline_status`: DISCOVERED → COMPANY_VERIFIED → ELIGIBILITY_PENDING / ELIGIBLE / REJECTED → MATCHED → PREPARATION_PENDING → CV_TAILORED → DRAFT_READY → AWAITING_APPROVAL → SUBMITTED → INTERVIEW / OFFER / REJECTED / CLOSED (FAILED on errors). Every change is a row in `status_transitions`. Submitted jobs are never re-evaluated by later scans.

`applications.status`: DRAFT_READY → AWAITING_APPROVAL → APPROVED → SUBMITTED / SENT → REPLY_RECEIVED → CLOSED, plus MANUAL_ACTION_REQUIRED, FAILED, DISMISSED. Emails move APPROVED → SENDING → SENT (or back to APPROVED/DISMISSED, or SEND_UNCERTAIN) only through `job_hunter/email_dispatch.py`; the generic transition table cannot enter or leave SENDING / SEND_UNCERTAIN. `(job_id, channel)` is unique, and a job can be recorded as submitted only once.

## Data model additions (migration `20261204_04`, additive, reversible)

`employer_identity_links` (independently verified employer domains and ATS boards: basis, evidence URL, verifier, revocation) and `email_dispatches` (one row per send attempt: reservation token, content hash, draft, lease, state `reserved`/`dispatching`/`dispatched`/`failed`/`uncertain`/`cancelled`/`aborted`/`expired`, provider IDs, errors; at most one active row per email by partial unique index). The orchestrator attaches the verified identity to each job as `job["employer_identity"]`; source metadata cannot set it (protected keys are stripped on ingest and listed in `ignored_source_metadata_keys`).

The legacy `jobs.status` field (`application_ready`, `needs_review`, `rejected`, `not_relevant`, …) is kept for the n8n summary and older exports.

## Data model additions (migration `20261202_03`, reversible)

`status_transitions`, `approvals`, `source_runs`, `ats_boards`, `tailored_cvs`, `contact_forms`; new columns on `jobs` (pipeline status, eligibility details/confidence/date, seniority, years, relevance, official vacancy), `company_research` (official URL, speculative status, research date), `contacts` (channel type, rank, confidence, verification date), `applications` (tailored CV, cover letter, answers, Gmail IDs, sent/reply dates, next action), `follow_ups` (sequence, subject, reason).

## Design rules

* Deterministic code for scoring, eligibility, validation, permissions, deduplication and status transitions. Models only choose among verified options.
* Unknown stays unknown: eligibility, company facts and contacts are never inferred or guessed.
* Evidence (URL + quote + date) accompanies every eligibility decision and company claim.
* Task logs store a hash of the CV, not a copy, and truncate job text.
