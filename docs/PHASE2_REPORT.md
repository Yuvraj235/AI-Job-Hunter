# Phase 2 — final implementation report

Date: 2 Dec 2026 · Branch: `claude-phase-2` (from `main` @ `ca9bfe8`) · Nothing pushed (no remote exists).

## 1. What was already working (verified, preserved)

FastAPI + SQLite + Streamlit + self-hosted n8n in Docker; resume import; deterministic matching; dedup and status history; robots-aware, SSRF-safe company research (when a URL existed); 11-sheet workbook; emergency stop and env safety switches; Gmail OAuth/draft code (unconnected); weekday 08:00 IST n8n run (fired on 2 Dec at 08:00 IST); OrbStack LaunchAgent; 39 passing tests.

## 2. What was wrong (from `CLAUDE_AUDIT.md`)

* One of the two "eligible" jobs was a **false positive** (hybrid Berlin role with a "work from anywhere" perk).
* 154 of 170 companies were never researched (no employer URL); research did not follow redirects.
* Discovery was mostly non-AI roles; HN parsing ingested "SEEKING WORK" posts.
* Eligibility was 25 % of the match score; "2 years" hard-coded; Senior/Staff roles scored high.
* No tailored CV, no application packets, generic outreach, follow-ups stubbed, no Playwright, no model abstraction, logs storing a full CV per task (~130 MB).

## 3. What was implemented

| Area | Implementation |
| --- | --- |
| Safety | `PermissionGuard`: separate actions (research, draft, prefill, submit, email, follow-up, contact form); dry run; per-action switches; DB + env emergency stop; daily cap; approvals bound to a content hash with expiry. New settings `RELOCATION_ENABLED`, `ENGLISH_ONLY`, `OUTBOUND_APPROVAL_REQUIRED` |
| Statuses | `PipelineStatus` (DISCOVERED … OFFER/CLOSED) and `ApplicationStatus` machines; every change in `status_transitions`; submitted jobs locked; one submission per job |
| Discovery | Himalayas (documented API, `country=India`), Remote OK, We Work Remotely, Working Nomads; HN/Startup Jobs parser fixes; AI/ML relevance filter before the cap; India-first priority; ≤3 per company; per-source run health with reliability; source registry and not-implemented list |
| Company first | ATS detection and board discovery; vacancy open/closed checks; exact-title lookup on employer Greenhouse/Lever/Ashby boards with the employer's text replacing the aggregator's; manual employer-URL entry; per-job recheck |
| Company intelligence | v3: same-site redirects, ≤6 pages, AI capabilities, tech mentioned, careers/ATS links, JSON-LD postings, HQ, remote policy, India hiring evidence, recruitment emails ranked by hierarchy, structured people, contact-form classification, speculative-application signals, `unknown` defaults, research date |
| Eligibility | New taxonomy with quote, URL, confidence, date, arrangement, countries, contractor/EOR, authorisation; work-authorisation and country-only detection; perk filter; structured restrictions; India state-level limits vs. candidate location |
| Matching | Scoring v2 (fit only), required vs. preferred skills, missing requirements, seniority/years, PhD/clearance/language/adjacent-language disqualifiers, bands, explanation |
| Preparation | Truth-checked tailored CV (MD/DOCX/PDF); claim-checked cover letter quoting the employer; truthful answers; packets withdrawn automatically when gates later fail; regenerated until first approval |
| Outreach | Contact hierarchy, company-specific drafts, speculative mode only when invited, never guessed addresses; optional LLM choosing among verified quotes |
| Gmail | Tailored CV attachment, draft IDs stored, guarded `drafts.send` (SENT label required), reply detection with optional read-only scope |
| Browser | Playwright form assistant: official pages only, verified values only, CV upload, screenshots/sidecars, CAPTCHA/login stop, guarded submit with confirmation detection; host CLI asks the API for permission |
| Follow-ups | One draft after 7 business days; never after reply/rejection/closure/outcome |
| Runtime | 11 agents with typed contracts, per-agent retry budgets, slim task logs, concurrent bounded research |
| Scheduling | n8n kept; idempotent `/scan/scheduled`; launchd recovery job (curl only); health check; overdue/failure banners |
| Reporting | Dashboard metrics and filters per the brief; workbook keeps 11 sheets with richer columns and bounded logs |
| Models | `job_hunter/llm.py`: none / Ollama / OpenAI-compatible |
| Migration | `20261202_03` additive and reversible; tested up/down/up on a copy of the live DB with all rows preserved |
| Dev subagents | `.claude/agents/`: safety-reviewer, source-adapter-builder, pipeline-qa, company-research-auditor |

## 4. Tests

`pytest`: **160 passed, 0 failed, 0 skipped** (no network; Playwright tests run on local pages with Chromium). `ruff check .`: clean. Covered: source adapters, dedup, official URL/ATS verification, company research v3, eligibility (incl. contractor, EOR, relocation, perks, state limits), experience/seniority, English-only, matching, tailoring truth checks, claims, speculative rules, contact detection and hierarchy, form classification, Gmail OAuth/scopes/MIME/send/replies, CV attachment, duplicate prevention, Playwright dry run/CAPTCHA/blocked submit/confirmation, emergency stop, permissions and approvals, daily limits, workbook, dashboard rendering, scheduler, migration reversibility, agent retries and contract failures, end-to-end pipeline.

## 5. Live verification (real public sources, nothing sent)

* Database backed up twice, migrated to `20261202_03`; CV re-imported (parser fixes); 252 stored jobs re-evaluated: the false positive is now `INELIGIBLE`; 229 old rows were non-AI or ineligible.
* Live scans: 100 AI/ML listings each in 22–70 s, **no source errors** across 9 sources. Database now: 365 jobs; 68 `ELIGIBLE_CONFIRMED`, 5 `ELIGIBLE_CONTRACTOR`, 3 `ELIGIBLE_EOR`, 55 `INELIGIBLE`, 234 unknown; 42 strong matches; 6 employer ATS boards discovered.
* Company-first check, live: aggregator listings were matched to the employers' own postings, and the ones whose text did not confirm India eligibility were withdrawn or held for manual review (employer names removed from the public copy).
* **1 application packet awaiting your approval**: tailored CV truth check passed, cover letter quotes the employer's own site, no claim violations, 5 personal questions left blank. Submission is blocked (DRY_RUN, AUTO_SUBMIT off, no approval).
* No outreach email drafts yet: the eligible employers did not publish a recruitment email that was found.

## 6. Answers to the required questions

| Question | Answer |
| --- | --- |
| Gmail connected? | **No** — needs your Google OAuth client (`docs/GMAIL_SETUP.md`) |
| Applications can be prepared? | **Yes** — verified live |
| Actual submission implemented? | **Yes, via the Playwright assistant, disabled** — tested only on local pages; never run against an employer |
| Contact-form assistance implemented? | **Yes** — dry-run pre-fill with evidence; submission disabled |
| Email drafts work? | Local drafts **yes** (tested); Gmail drafts implemented and unit-tested, **not live-tested** (Gmail not connected) |
| Email sending implemented but disabled? | **Yes** — guarded `drafts.send`, requires Gmail `SENT` confirmation |
| Scheduling works? | **Yes** — n8n weekday 08:00 IST verified; launchd recovery job installed and test-triggered (08:30 IST weekdays) |
| All outbound controls disabled? | **Yes** — `DRY_RUN=true`, all `*_ENABLED=false`, approvals required (confirmed via `/api/v1/health` and the health check) |
| Branch / commit | `claude-phase-2`; latest commit hash in the session summary (`git log -1`) |
| Pushed online? | **No** — the repository has no remote |

Remaining items: `PHASE2_REMAINING.md`.
