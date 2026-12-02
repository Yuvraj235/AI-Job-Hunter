# CLAUDE_AUDIT.md — Independent Phase 2 audit

Audit date: 2026-12-02. Auditor: Claude Code (Opus 5.5), working on branch `claude-phase-2`.

## 0. Repository and environment facts (verified)

| Item | Finding |
| --- | --- |
| Project location | `~/Documents/ChatGPT/job agent` (the Claude Code session was opened in an unrelated empty repo, `~/AI-Job-Hunter`, which has no commits; it was left untouched) |
| Git | `main` at `ca9bfe8` "Add approval-gated Gmail draft integration"; 4 commits; working tree clean; **no remote** |
| Branch | `claude-phase-2` created from `ca9bfe8`; `main` not modified |
| Runtime | Docker Compose on OrbStack: `api` (FastAPI, healthy), `dashboard` (Streamlit), `n8n` (2.49.9). All bound to `127.0.0.1` |
| Live database | SQLite in Docker volume `jobagent_jobhunter_db` (148 MB). A consistent online backup was taken before any change: `data/private/backups/job_hunter-pre-phase2-20261202-131050.sqlite3` (git-ignored, mode 600). A second, older SQLite file exists on the host at `data/private/job_hunter.sqlite3` (used only by host-side scripts) |
| Alembic head | `20261202_02` |
| Host Python | `.venv` Python 3.13.1 |
| Hardware | Apple M3 Pro, 18 GB RAM |
| Ollama | Installed, models present: `qwen3:8b` (5.2 GB), `gemma3:4b`, `llama3.2:3b`, embeddings. An 8B Q4 model fits comfortably in 18 GB alongside Docker; nothing in the code used Ollama |
| Playwright | Python package **not installed**; Chromium builds are cached in `~/Library/Caches/ms-playwright` |

## 1. Test and lint baseline

`pytest`: **39 passed**. `ruff check`: clean. Tests cover policy, scoring, sources (mocked), company research (mocked), Gmail OAuth/MIME, review gates, n8n workflow contract and the workbook.

## 2. Verification of the features Codex reported

| Reported feature | Verified state |
| --- | --- |
| ~252 jobs in the DB | **True** — 252 jobs, 8,657 agent tasks, 256 history rows |
| ~14 researched companies | **True but misleading** — 170 company records, only 14 `researched`; **154 are `no_safe_official_url`** because aggregators do not provide an employer website, so the company-first research almost never ran |
| Two India-eligible jobs | **One is a false positive.** Job 25 "Senior Executive Recruiter — GetYourGuide, *hybrid, Berlin*" was classified `CONFIRMED_REMOTE_INDIA` because the description mentions a "work from anywhere" perk. The other (InterviewSparrow, "REMOTE (India)") is plausible but is a *Staff* role |
| Deterministic CV matching | Works, but (a) 25 of 100 points come from India eligibility, so eligibility is double-counted inside the "match" score; (b) "CV states 2 years" is hard-coded; (c) seniority terms miss "Staff Software Engineer", "Senior …", "Lead …"; (d) no required-vs-preferred split, missing requirements or disqualifiers |
| Resume import | Works. Parser bugs: skills split inside parentheses (`"RAGAS (faithfulness"`), project titles and descriptions split into separate items. `resume_import.py` also **hard-codes** a LinkedIn headline, GitHub portfolio and URLs in source code |
| India eligibility classification | Works for explicit phrases; misses work-authorisation wording ("must be authorized to work in the US", "US-based", "right to work in the UK"), perk-style "work from anywhere for 4 weeks", and records only a generic claim instead of the quoted evidence. No confidence, no verification date, no contractor/EOR detail fields |
| Company website research | Works when a URL exists, robots-aware and SSRF-safe. **Does not follow redirects at all**, so `http→https` / apex→`www` sites fail. No contact-form detection, no speculative-application detection, no ATS-link detection, no hiring-geography/remote-policy extraction, no public people |
| Dedup and status history | Works (SHA-256 of company/title/location/type) |
| Dashboard with filters | Works; missing many Phase 2 metrics and filters (remote arrangement, experience, funding stage, application status) |
| Agent activity and source health | Source health is read from the latest discovery task's JSON only; no per-source history, last failure, valid/duplicate counts or reliability |
| 11-sheet workbook | Works; Agent Logs sheet dumps every task payload (will grow without bound) |
| Local application/outreach records | Code exists, **0 applications and 0 drafts in the DB** — no job ever cleared all gates |
| Emergency stop / outbound controls | Present (env + DB toggle). Not centralised: each code path re-implements checks; `RELOCATION_ENABLED` and `ENGLISH_ONLY` do not exist |
| Weekday 8:00 IST n8n discovery | **Works** — the scheduled run executed today at 02:30 UTC (= 08:00 IST) |
| LaunchAgent | Installed (`com.yuvraj.ai-job-hunter`, opens OrbStack at login). An older version failed with macOS TCC "Operation not permitted" because launchd cannot execute scripts inside `~/Documents`; the current plist avoids that |

## 3. Reported gaps — verified

| Gap | Verified state |
| --- | --- |
| Actual employer application submission | Not implemented (no code path) |
| Employer contact-form automation | Not implemented |
| Recruitment email sending | Not implemented (by design) |
| Gmail OAuth | Code implemented and unit-tested; **not connected** (no OAuth client in `.env`) |
| CV attached to Gmail drafts | Implemented (original CV only); untested live |
| Follow-up processing | Stub: `FollowUpAgent` only returns `not_submitted`; nothing creates `follow_ups` rows |
| Employer-form browser assistance | Not implemented; Playwright not installed |
| Google Sheets sync | Not implemented |
| Ollama / model provider | Not implemented; settings reserved only |
| Autonomous application/outreach | Not implemented |

## 4. Additional problems found

1. **Discovery is mostly irrelevant.** Jobicy/Arbeitnow/Remotive return all categories; there is no AI/ML title filter, so the 100-job cap is consumed by recruiters, React developers and security engineers (most scores are 10–30). Arbeitnow listings are largely German-market.
2. **Hacker News parsing bugs.** "SEEKING WORK" posts are ingested as jobs (company "SEEKING WORK", title "Remote"); company names keep `( https://… )`; tech-stack fields are taken as the location.
3. **Unbounded log growth.** `agent_tasks` stores the full candidate profile and full job description in every task input (~133 MB for 8,657 tasks).
4. **Sequential, unbounded research.** Company research runs inline per job with 20 s timeouts and no overall per-company deadline.
5. **No canonical pipeline status** (DISCOVERED … OFFER/CLOSED) and no transition log for applications.
6. **No tailored CV** is produced; `ResumeTailoringAgent` only selects bullets.
7. **Outreach drafts are generic** (no company-specific evidence) and accept only `hr/jobs/careers/talent/recruiting/people@` mailto links.
8. Hard-coded candidate facts in `FollowUpAgent` ("Yuvraj Pratap Singh") and `RecruiterOutreachAgent` fallbacks.
9. The `.env` is correctly git-ignored, tokens are stored mode 600 under `data/private/google/`, services bind to localhost — **security posture is good**.

## 5. Candidate facts verified against the imported CV

Verified present: education, skills, projects and publications match the imported CV (details removed from the public copy).

**Not in the CV** (must never be claimed): list removed from the public copy.

## 6. Implementation plan (executed on `claude-phase-2`)

Priority order follows the brief. Every item keeps existing behaviour working.

1. **Foundation**: central `PermissionGuard` (research / draft / prefill / submit / email send / follow-up send / contact-form submit, emergency stop, dry run, daily caps, per-item human approval); canonical `PipelineStatus` state machine with a transition table; new settings (`RELOCATION_ENABLED`, `ENGLISH_ONLY`, LLM provider, thresholds); additive Alembic migration with a reversible eligibility-value mapping.
2. **Discovery**: AI/ML relevance filter before the 100-job cap; HN parser fixes; new documented no-key sources (Himalayas incl. `country=India` search, Remote OK, We Work Remotely RSS, Working Nomads); ATS board auto-discovery from apply URLs (company-first); official-vacancy verification on the ATS; persistent per-source run health with reliability.
3. **Company intelligence**: safe redirect following, careers/ATS links, contact-form detection and classification, speculative-application signals, recruitment emails ranked by the contact hierarchy, public people only from structured data, hiring geography and remote policy, tech stack mentioned on the site, `unknown` for unverified facts, research date; concurrent bounded research phase.
4. **Eligibility and matching**: new taxonomy (`ELIGIBLE_CONFIRMED`, `ELIGIBLE_CONTRACTOR`, `ELIGIBLE_EOR`, `INELIGIBLE`, `UNKNOWN_REQUIRES_REVIEW`) with quoted evidence, confidence and date; transparent v2 scoring that no longer counts eligibility inside the match score, with required/preferred skills, missing requirements, seniority and disqualifiers.
5. **Applications and outreach**: tailored CV (Markdown/DOCX/PDF, truthfulness-checked, original untouched), cover letter and answers, application packets with approval flow, contact hierarchy outreach and speculative drafts, Gmail drafts with tailored CV, guarded Gmail send and reply detection, Playwright employer-form assistant (dry-run by default, CAPTCHA stop, screenshot evidence).
6. **Scheduling and reporting**: keep n8n; add a launchd calendar-job fallback that does not touch `~/Documents`, health-check script, dashboard warnings, new metrics/filters, richer workbook, real follow-up processing.
7. **QA and docs**: tests for every listed area, migration tested on a copy of the live DB, docs, final report.

Anything not finished is recorded in `PHASE2_REMAINING.md`.
