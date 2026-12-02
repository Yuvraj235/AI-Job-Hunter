# YUVRAJ AI JOB HUNTER — Implementation Status

## Product scope

Build a local-first job research tool based on the supplied brief. The resume remains the source of candidate facts. Public profile information was reviewed as supplementary context; no LinkedIn automation or profile changes are included.

## Architecture

- **n8n Community Edition** for manual and scheduled job discovery.
- **FastAPI + Pydantic + SQLAlchemy + SQLite** for public-source ingestion, persistent records, eligibility, scoring, research, task history, and workbook export.
- **Streamlit** for local review, filters, manual scans, safety status, and exports.
- **Docker Compose** for local services. SQLite and imported private resume data live in named Docker volumes. The original resume copy stays in ignored host storage at `data/private/resumes/`.
- **Free public feeds**: Startup Jobs RSS, Hacker News hiring comments, Jobicy, Remotive, Arbeitnow, plus optional public ATS boards (Greenhouse, Lever, Ashby, SmartRecruiters).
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
| Eleven specialist agent modules, typed task records, retry orchestration | Complete; modules share the Python service |
| India eligibility, QA, duplicate checks, scoring and review gates | Complete |
| Local application/outreach/follow-up records with outbound actions disabled | Complete |
| Streamlit dashboard and eleven-sheet XLSX exporter | Complete |
| Manual and weekday 8:00 AM IST n8n workflow JSON | Published and manually executed; schedules 100 unique listings per run |
| n8n owner setup and workflow publication | Complete on local self-hosted Community Edition |
| macOS start-at-login LaunchAgent | Installed; starts OrbStack, whose restart policy restores the local services |
| Automated submissions or outbound messages | Disabled by design |

## Partial integrations and known limits

- CompanyWebsiteIntelligenceAgent only investigates an explicit employer URL. Current feed results did not contain verified employer URLs at useful scale, so company investigation, company size, funding stage and startup counts remain unknown rather than inferred.
- Gmail OAuth and Playwright employer-form assistance are not implemented or authenticated. The app creates local preparation/outreach records only. It does not create Gmail drafts, attach a CV, submit a form, or send a message.
- Ollama model-provider abstraction is not active; matching uses deterministic local rules.
- Active default feeds are Startup Jobs RSS, Hacker News hiring comments, Jobicy, Remotive, and Arbeitnow. Optional no-key ATS adapters cover Greenhouse, Lever, Ashby, SmartRecruiters, Workable, and Personio when a board identifier is supplied. Workable's published-jobs endpoint and Personio's XML feed are documented by their vendors. Recruitee is not enabled because the Careers Site API requires a user token and the vendor says calls without one will be rejected starting 10 February 2027; Wellfound, Y Combinator, JobPin and SeoulStart were not found to offer verified, permitted no-key feeds for this build.
- The scheduled workflow runs in local n8n Community Edition. The signed-in n8n Cloud account is not connected to the local API; Cloud is a separate trial and would require exposing a local service to access it.

## Verification performed

- Ruff: passed.
- Pytest: 28 passed; Ruff checks pass, including source, policy and export checks.
- Docker Compose: API healthy; dashboard and n8n start locally.
- API health confirms local profile imported and all outbound controls remain disabled.
- Expanded discovery scan: 100 unique listings processed with no feed errors; the local database holds 188 unique jobs. Feed selection is round-robin, and the database deduplicates across feeds and scans.
- The import parser test checks that the location is normalized to `Noida, India`.

## Remaining work

To extend coverage, add permitted no-cost sources with documented access and improve verified company URL discovery. Gmail OAuth or browser-form assistance would require separate implementation and authentication; outbound actions must stay disabled until explicitly authorized. The system currently runs on this Mac while OrbStack is available, rather than as a 24/7 cloud service.

## Git state

The repository is on `main` with an initial local commit and no remote. Sensitive personal files and runtime data are ignored.
