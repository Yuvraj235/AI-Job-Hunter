> **Historical (Phase 1, Codex).** Superseded by `CLAUDE_AUDIT.md`, `docs/ARCHITECTURE.md` and `docs/PHASE2_REPORT.md`. Several statements below (e.g. eligibility values, no Playwright, no sending code) no longer describe the current system.

# YUVRAJ AI JOB HUNTER — Implementation Status

## Product scope

Build a local-first job research tool based on the supplied brief. The resume remains the source of candidate facts. Public profile information was reviewed as supplementary context; no LinkedIn automation or profile changes are included.

## Architecture

- **n8n Community Edition** for manual and scheduled job discovery.
- **FastAPI + Pydantic + SQLAlchemy + SQLite** for public-source ingestion, persistent records, eligibility, scoring, research, task history, and workbook export.
- **Streamlit** for local review, filters, manual scans, safety status, and exports.
- **Docker Compose** for local services. SQLite and imported private resume data live in named Docker volumes. The original resume copy stays in ignored host storage at `data/private/resumes/`.
- **Free public feeds**: Startup Jobs RSS, Hacker News hiring comments, Jobicy, Remotive, Arbeitnow, plus optional public ATS boards (Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Personio).
- **No paid model API required.** Matching is deterministic; Ollama integration is not active.

## Safety and privacy rules

- Bind service ports to localhost.
- LinkedIn and Indeed are rejected by source validation and excluded from workflows.
- Require evidence that a role accepts candidates in India; otherwise keep it in review.
- Keep applications and outreach as local drafts only. Submission, email sending, and contact-form actions remain disabled.
- Cap discovery at 100 unique jobs per run, use bounded source concurrency and retries, and cap prepared applications at 20/day by default (configurable to at most 100).
- Do not commit resumes, database files, `.env`, or generated reports.

## Delivery status

| Area | Status |
| --- | --- |
| Repository instructions, environment examples, Docker Compose, startup and stop scripts | Complete |
| Resume parser, private profile import and provenance | Complete; imported locally |
| Five public feed adapters and six optional ATS adapters | Implemented; 100-listing feed scan verified with no source errors |
| Persistent database models and initial migration | Complete |
| Job status/eligibility history migration and export | Implemented; runtime migration verified |
| Eleven specialist agent modules, typed task records, retry orchestration | Implemented; modules share the Python service |
| India eligibility, QA, duplicate checks, scoring and review gates | Complete |
| Local application/outreach/follow-up records with outbound actions disabled | Complete; packets now have a local, audited review/dismiss step |
| Streamlit dashboard and eleven-sheet XLSX exporter | Complete |
| Manual and weekday 8:00 AM IST n8n workflow | Published with API health, safety preflight, public-feed discovery, live metrics and execution summary; latest manual end-to-end run succeeded in 11.96 seconds |
| n8n owner setup and workflow publication | Complete on local self-hosted Community Edition; Cloud sign-in is separate and not connected to this local API |
| macOS start-at-login LaunchAgent | Installed; starts OrbStack, whose restart policy restores the local services |
| Automated submissions or outbound messages | Disabled by design |

## Partial integrations and known limits

- CompanyWebsiteIntelligenceAgent checks robots.txt and can inspect the supplied official homepage plus up to three prioritized same-origin careers, about, product, team or contact pages. The Hacker News adapter captures explicit hiring links only when they are in hiring context, the hostname matches the employer name, and the host is not a known job board or ATS. The agent records page-level evidence for AI/ML products, structured job postings, India eligibility, generic recruiting contacts, employee counts and funding stage; public-address checks, bounded page size, no redirects and same-origin limits are enforced. The refreshed database has 14 researched companies; unsupported headcount and funding facts remain unknown instead of being guessed.
- Gmail OAuth and Gmail draft creation are implemented locally, including one-time state validation, private token storage, refresh, duplicate prevention, and adding the imported resume after a per-draft review click. No OAuth client is configured or authenticated yet. Google testing-mode tokens may expire after seven days. Playwright employer-form assistance remains unimplemented. No send, form-submit, or application-submit endpoint exists.
- Ollama model-provider abstraction is not active; matching uses deterministic local rules.
- Active default feeds are Startup Jobs RSS, Hacker News hiring comments, Jobicy, Remotive, and Arbeitnow. Optional no-key ATS adapters cover Greenhouse, Lever, Ashby, SmartRecruiters, Workable, and Personio when a board identifier is supplied. Workable's published-jobs endpoint and Personio's XML feed are documented by their vendors. Recruitee is not enabled because the Careers Site API requires a user token and the vendor says calls without one will be rejected starting 10 February 2027; Wellfound, Y Combinator, JobPin and SeoulStart were not found to offer verified, permitted no-key feeds for this build.
- The scheduled workflow runs in local n8n Community Edition. The signed-in n8n Cloud account is not connected to the local API; Cloud is a separate trial and would require exposing a local service to access it.

## Verification performed

- Ruff: passed.
- Pytest: 39 passed; Ruff checks pass, including source, policy, export, employer-link validation, bounded company-research, local review audit, Gmail OAuth-state/MIME and reviewed-attachment gates, and n8n workflow checks.
- Docker Compose: API healthy; dashboard and n8n start locally.
- API health confirms local profile imported and all outbound controls remain disabled.
- Expanded discovery scan: the local database holds 252 unique jobs, 14 investigated companies, one startup classified from explicit evidence, and two confirmed eligible opportunities. Those two eligible jobs are below the configured 70/100 application preparation threshold, so the current prepared application count is zero. The latest full-source scan reported no feed errors. Feed selection is round-robin, and the database deduplicates across feeds and scans.
- The import parser test originally checked that the location was normalized to `Noida, India`. Since the December 2026 remediation a city is used only when the CV states it or the candidate confirms it; nothing is filled in by default.

## Remaining work

Remaining integrations are Google OAuth setup, authenticated employer-form assistance, and optional Google Sheets synchronization. The Gmail setup requires an OAuth Web client ID/secret in the ignored `.env` and the user's Google consent; only reviewed local outreach drafts can then be copied to Gmail. The system runs on this Mac while OrbStack is available, rather than as a 24/7 cloud service.

## Git state

The repository is on `main` with two existing local commits and no remote. Sensitive personal files and runtime data are ignored. The current workflow and review-gate changes are prepared for the next local commit.
