# YUVRAJ AI JOB HUNTER

A local-first, company-first AI/ML recruitment assistant. It discovers AI/ML roles worldwide, verifies them on the employer's own pages, checks whether India-based candidates are explicitly eligible, scores fit against the real CV, prepares truth-checked tailored CVs, cover letters and recruiter emails, and tracks every step — while every external action (submitting, sending, contact forms, follow-ups) stays **off** until you enable it and approve the exact item.

It runs on your Mac (FastAPI + SQLite + Streamlit + self-hosted n8n in Docker/OrbStack) and does not depend on Claude Code or Codex being open.

## Safety defaults

* `DRY_RUN=true`; `AUTO_SUBMIT_ENABLED`, `ASSISTED_SUBMIT_ENABLED`, `EMAIL_SEND_ENABLED`, `CONTACT_FORM_SUBMIT_ENABLED`, `FOLLOW_UP_SEND_ENABLED`, `RELOCATION_ENABLED` are **false**; `ENGLISH_ONLY=true`; `OUTBOUND_APPROVAL_REQUIRED=true`.
* One central guard (`job_hunter/permissions.py`) decides every external action; emergency stop and a daily cap (20, max 100) apply everywhere.
* "Remote" never implies India eligibility. Unknown stays in manual review. Relocation roles are ineligible.
* LinkedIn/Indeed automation, CAPTCHA/MFA bypass and guessed email addresses are never used.
* CVs, tokens, database and evidence stay in git-ignored private storage. See `docs/SECURITY.md`.
* Every API route needs a credential and an action-level scope. Loopback binding is not
  authentication. The dashboard signs in with the owner password; automation uses scoped service
  tokens that can never approve, send, confirm an employer or lift the emergency stop.

## Quick start

```bash
python3.13 -m venv .venv && .venv/bin/pip install -e '.[dev,browser]'
./scripts/start.sh                         # builds and starts api (:8000), dashboard (:8501), n8n (:5678)
docker compose exec api python -m job_hunter.auth set-password   # once: the owner password for the dashboard
docker compose exec api python -m job_hunter.auth create-token --name n8n --scopes read,pipeline   # for n8n
```

Open <http://localhost:8501>, sign in, and upload the CV. `scripts/import_resume.py` imports it
directly only while the API is stopped. Set up the n8n credential as described in
`docs/SCHEDULER.md`. Database upgrades are explicit, after a verified backup; see
`docs/DEPLOYMENT.md`. Discovery runs weekdays at 08:00 IST through n8n; you can also click **Run discovery now**. Optional recovery scheduler for runs missed while the Mac slept: `.venv/bin/python scripts/launch_agent.py install-scheduler`.

## How it works

| Stage | What it does |
| --- | --- |
| Discovery | 9 public sources (Startup Jobs RSS, HN "Who is hiring", Jobicy, Remotive, Arbeitnow, Himalayas incl. `country=India`, Remote OK, We Work Remotely, Working Nomads) + employer ATS boards (Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Personio) configured or discovered automatically. AI/ML relevance filter before the 100-listing cap; ≤3 listings per company; per-source health |
| Company first | Finds the same vacancy on the employer's own ATS board (Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Personio; boards already known for the company first; title match plus employer-name check where the board reports one) and re-judges it on the employer's text; registers the board for future scans; researches official websites (about, products, AI capabilities, tech mentioned, careers, open roles, HQ, remote policy, India hiring evidence, ranked recruitment contacts, contact forms, speculative-application signals) with evidence URLs and dates; unknowns stay `unknown` |
| Eligibility | `ELIGIBLE_CONFIRMED`, `ELIGIBLE_CONTRACTOR`, `ELIGIBLE_EOR`, `INELIGIBLE`, `UNKNOWN_REQUIRES_REVIEW` with quote, URL, confidence, date; packets need confidence ≥ 0.8 |
| Matching | Fit-only score (role, required/preferred skills, experience & seniority, domain, education, arrangement, startup); missing requirements and disqualifiers; ≥70 to prepare. Eligibility is a separate hard gate |
| Preparation | Tailored CV (MD/DOCX/PDF, truth-checked, original untouched), cover letter, truthful answers, company-specific outreach draft → `AWAITING_APPROVAL` |
| Your action | Dashboard **Decision queue**: confirm employers, review eligibility, answer employer questions, approve packets; apply yourself or preview with the Playwright form assistant (its browser is offline before anything is filled and cannot submit; owner-assisted attempts are off by default and end with you submitting in your own browser); create Gmail drafts; record outcomes |
| Tracking | Pipeline statuses with full history, follow-up drafts, reply detection, dashboard, 11-sheet Excel workbook |

## Documentation

* `docs/ARCHITECTURE.md` — components, pipeline, data model, status machine
* `docs/AGENTS.md` — the 11 runtime agents, gates and contact hierarchy (`.claude/agents/` holds separate development-time subagents)
* `docs/APPLICATION_WORKFLOW.md` — packets, approvals, applying, outcomes
* `docs/CONTACT_FORM_AUTOMATION.md` — Playwright employer-form assistant
* `docs/GMAIL_SETUP.md` — OAuth, drafts, guarded sending, replies
* `docs/SCHEDULER.md` — n8n, launchd recovery, start/stop/health
* `docs/SECURITY.md` — controls, API authentication, privacy, backups
* `docs/DEPLOYMENT.md` — backups, explicit migrations, rollback and forward recovery
* `docs/TROUBLESHOOTING.md`
* `CLAUDE_AUDIT.md` — Phase 2 audit; `docs/PHASE2_REPORT.md` — final report; `PHASE2_REMAINING.md` — open items

## Development

```bash
.venv/bin/python -m pytest -q      # no network; never touches the live database
.venv/bin/ruff check .
# deploy code changes: follow docs/DEPLOYMENT.md (back up first; migrations need RUN_MIGRATIONS=1)
```

The repository is local only (no remote).
